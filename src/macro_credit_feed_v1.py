"""Assemble project and enterprise credit records into macro credit buckets.

The assembler never infers a debt share from project CAPEX. Each demand record
must carry an explicit requested credit amount, term, status, and evidence.
"""
from __future__ import annotations

from copy import deepcopy
import math
from typing import Any


FEED_SCHEMA_VERSION = "macro-credit-feed/v1"
ASSESSMENT_SCHEMA_VERSION = "macro-credit-bridge/v1"
ACTIVE_STATUSES = {"ELIGIBLE", "UNDERWRITTEN", "COMMITTED"}
INACTIVE_STATUSES = {"REJECTED", "CANCELLED"}
SUBJECT_TYPES = {"PROJECT", "ENTERPRISE", "COOPERATIVE"}


def _mapping(value: Any, path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{path} must be an object")
    return value


def _text(value: Any, path: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{path} must be a non-empty string")
    return value.strip()


def _amount(value: Any, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{path} must be a number")
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise ValueError(f"{path} must be finite and non-negative")
    return result


def _string_list(value: Any, path: str) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{path} must be an array")
    result = [_text(item, f"{path}[{index}]") for index, item in enumerate(value)]
    return sorted(set(result))


def _term(value: Any, path: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{path} must be a positive integer")
    return value


def assemble_macro_credit_input(feed: dict[str, Any]) -> dict[str, Any]:
    """Return the bucketed input accepted by macro_credit_gap_bridge.assess."""
    feed = _mapping(feed, "feed")
    if feed.get("schema_version") != FEED_SCHEMA_VERSION:
        raise ValueError(f"schema_version must equal {FEED_SCHEMA_VERSION}")

    assessment = deepcopy(_mapping(feed.get("assessment"), "assessment"))
    if assessment.get("schema_version") != ASSESSMENT_SCHEMA_VERSION:
        raise ValueError("assessment has an unsupported schema version")
    if "buckets" in assessment:
        raise ValueError("assessment template must not contain pre-aggregated buckets")
    mode = assessment.get("assessment_mode")
    if mode not in {"OBSERVED", "SCENARIO"}:
        raise ValueError("assessment_mode must be OBSERVED or SCENARIO")
    currency = _text(assessment.get("currency"), "assessment.currency").upper()
    if len(currency) != 3 or not currency.isalpha():
        raise ValueError("assessment.currency must be a three-letter currency code")

    requests = feed.get("requests")
    limits = feed.get("bucket_limits")
    if not isinstance(requests, list):
        raise ValueError("requests must be an array")
    if not isinstance(limits, list) or not limits:
        raise ValueError("bucket_limits must be a non-empty array")

    source_refs = set(_string_list(assessment.get("source_refs"), "assessment.source_refs"))
    request_ids_seen: set[str] = set()
    grouped: dict[tuple[str, str, str, int], dict[str, Any]] = {}

    for index, raw in enumerate(requests):
        path = f"requests[{index}]"
        request = _mapping(raw, path)
        request_id = _text(request.get("request_id"), f"{path}.request_id")
        if request_id in request_ids_seen:
            raise ValueError(f"duplicate request_id: {request_id}")
        request_ids_seen.add(request_id)

        subject_type = request.get("subject_type")
        if subject_type not in SUBJECT_TYPES:
            raise ValueError(f"{path}.subject_type is unsupported")
        subject_id = _text(request.get("subject_id"), f"{path}.subject_id")
        country = _text(request.get("country"), f"{path}.country").upper()
        sector = _text(request.get("sector"), f"{path}.sector")
        request_currency = _text(request.get("currency"), f"{path}.currency").upper()
        if request_currency != currency:
            raise ValueError(f"{path}.currency does not match assessment currency")
        term_months = _term(request.get("term_months"), f"{path}.term_months")
        status = request.get("eligibility_status")
        if status not in ACTIVE_STATUSES | INACTIVE_STATUSES | {"SCENARIO"}:
            raise ValueError(f"{path}.eligibility_status is unsupported")
        if status == "SCENARIO" and mode != "SCENARIO":
            raise ValueError("scenario demand cannot enter an observed assessment")

        requested = _amount(
            request.get("requested_credit_amount"),
            f"{path}.requested_credit_amount",
        )
        committed = _amount(
            request.get("committed_credit_amount"),
            f"{path}.committed_credit_amount",
        )
        if committed > requested:
            raise ValueError(f"{path}.committed_credit_amount exceeds request")
        evidence_refs = _string_list(request.get("evidence_refs"), f"{path}.evidence_refs")

        if status in ACTIVE_STATUSES or status == "SCENARIO":
            if requested > 0 and not evidence_refs:
                raise ValueError(f"{path} requires evidence_refs for included demand")
            key = (country, sector, request_currency, term_months)
            group = grouped.setdefault(
                key,
                {
                    "eligible_financing_demand": 0.0,
                    "committed_funding": 0.0,
                    "request_ids": [],
                    "project_ids": [],
                    "beneficiary_ids": [],
                    "evidence_refs": [],
                },
            )
            group["eligible_financing_demand"] += requested
            group["committed_funding"] += committed
            group["request_ids"].append(request_id)
            group["beneficiary_ids"].append(subject_id)
            if subject_type == "PROJECT":
                group["project_ids"].append(subject_id)
            group["evidence_refs"].extend(evidence_refs)
            source_refs.update(evidence_refs)

    limits_by_key: dict[tuple[str, str, str, int], dict[str, Any]] = {}
    for index, raw in enumerate(limits):
        path = f"bucket_limits[{index}]"
        limit = _mapping(raw, path)
        country = _text(limit.get("country"), f"{path}.country").upper()
        sector = _text(limit.get("sector"), f"{path}.sector")
        limit_currency = _text(limit.get("currency"), f"{path}.currency").upper()
        if limit_currency != currency:
            raise ValueError(f"{path}.currency does not match assessment currency")
        term_months = _term(limit.get("term_months"), f"{path}.term_months")
        key = (country, sector, limit_currency, term_months)
        if key in limits_by_key:
            raise ValueError(f"duplicate bucket limit: {key}")
        evidence_refs = _string_list(limit.get("evidence_refs"), f"{path}.evidence_refs")
        if not evidence_refs:
            raise ValueError(f"{path}.evidence_refs must not be empty")
        limits_by_key[key] = {
            "accessible_uncommitted_supply": _amount(
                limit.get("accessible_uncommitted_supply"),
                f"{path}.accessible_uncommitted_supply",
            ),
            "verified_physical_absorption_capacity": _amount(
                limit.get("verified_physical_absorption_capacity"),
                f"{path}.verified_physical_absorption_capacity",
            ),
            "financial_os_bucket_capacity": _amount(
                limit.get("financial_os_bucket_capacity"),
                f"{path}.financial_os_bucket_capacity",
            ),
            "policy_bucket_ceiling": _amount(
                limit.get("policy_bucket_ceiling"),
                f"{path}.policy_bucket_ceiling",
            ),
            "evidence_refs": evidence_refs,
        }
        source_refs.update(evidence_refs)

    missing_limits = sorted(set(grouped) - set(limits_by_key))
    if missing_limits:
        raise ValueError(f"missing bucket limits for eligible requests: {missing_limits}")

    buckets: list[dict[str, Any]] = []
    for key in sorted(limits_by_key):
        country, sector, bucket_currency, term_months = key
        limit = limits_by_key[key]
        group = grouped.get(
            key,
            {
                "eligible_financing_demand": 0.0,
                "committed_funding": 0.0,
                "request_ids": [],
                "project_ids": [],
                "beneficiary_ids": [],
                "evidence_refs": [],
            },
        )
        buckets.append(
            {
                "country": country,
                "sector": sector,
                "currency": bucket_currency,
                "term_months": term_months,
                "request_ids": sorted(set(group["request_ids"])),
                "project_ids": sorted(set(group["project_ids"])),
                "beneficiary_ids": sorted(set(group["beneficiary_ids"])),
                "eligible_financing_demand": group["eligible_financing_demand"],
                "committed_funding": group["committed_funding"],
                "accessible_uncommitted_supply": limit["accessible_uncommitted_supply"],
                "verified_physical_absorption_capacity": limit[
                    "verified_physical_absorption_capacity"
                ],
                "financial_os_bucket_capacity": limit["financial_os_bucket_capacity"],
                "policy_bucket_ceiling": limit["policy_bucket_ceiling"],
                "evidence_refs": sorted(
                    set(group["evidence_refs"]) | set(limit["evidence_refs"])
                ),
            }
        )

    assessment["source_refs"] = sorted(source_refs)
    assessment["buckets"] = buckets
    return assessment
