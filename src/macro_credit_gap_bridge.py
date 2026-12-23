"""Evidence-aware macro credit-gap bridge for the SYNERGY Eurasian research stack.

This module diagnoses term-matched, sector-level credit gaps and produces a
non-binding funding envelope. It does not approve loans, create money, mint
tokens, route payments, or recognize model output as cash or profit.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any


SCHEMA_VERSION = "macro-credit-bridge/v1"
OUTPUT_SCHEMA_VERSION = "macro-credit-funding-envelope/v1"


def _mapping(value: Any, path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{path} must be an object")
    return value


def _number(value: Any, path: str, *, minimum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{path} must be a number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{path} must be finite")
    if minimum is not None and result < minimum:
        raise ValueError(f"{path} must be at least {minimum}")
    return result


def _text(value: Any, path: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{path} must be a non-empty string")
    return value.strip()


def _boolean(value: Any, path: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{path} must be a boolean")
    return value


def _text_list(value: Any, path: str) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{path} must be an array")
    result = [_text(item, f"{path}[{index}]") for index, item in enumerate(value)]
    if len(result) != len(set(result)):
        raise ValueError(f"{path} must not contain duplicates")
    return result


def _money(value: float) -> float:
    """Round serialized currency values without changing the calculation path."""
    return round(float(value), 6)


def _binding_constraints(limits: dict[str, float]) -> list[str]:
    floor = min(limits.values())
    tolerance = max(1e-7, abs(floor) * 1e-9)
    return [name for name, value in limits.items() if abs(value - floor) <= tolerance]


def assess(payload: dict[str, Any]) -> dict[str, Any]:
    """Build a non-binding credit-gap assessment from one-currency evidence.

    Amounts are expressed in the currency and unit declared at the top level.
    Each bucket is an already deduplicated country/sector/term slice. Accessible
    supply must already match the bucket's currency, maturity, and affordability
    criteria.
    """
    payload = _mapping(payload, "payload")
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"schema_version must equal {SCHEMA_VERSION}")

    assessment_id = _text(payload.get("assessment_id"), "assessment_id")
    as_of = _text(payload.get("as_of"), "as_of")
    mode = payload.get("assessment_mode")
    if mode not in {"OBSERVED", "SCENARIO"}:
        raise ValueError("assessment_mode must be OBSERVED or SCENARIO")
    data_classification = payload.get("data_classification")
    if data_classification not in {"MODEL_ASSUMPTION", "EXTERNAL_FACT", "MIXED"}:
        raise ValueError("data_classification must be MODEL_ASSUMPTION, EXTERNAL_FACT, or MIXED")
    currency = _text(payload.get("currency"), "currency").upper()
    amount_unit = _text(payload.get("amount_unit"), "amount_unit")
    policy_version = _text(payload.get("policy_version"), "policy_version")
    source_refs = _text_list(payload.get("source_refs"), "source_refs")

    macro = _mapping(payload.get("macro"), "macro")
    nominal_gdp = _number(macro.get("nominal_gdp"), "macro.nominal_gdp", minimum=1e-12)
    m2_stock = _number(macro.get("m2_stock"), "macro.m2_stock", minimum=0)
    credit_stock = _number(macro.get("credit_stock"), "macro.credit_stock", minimum=0)
    target_ratio_raw = macro.get("target_m2_to_gdp_ratio")
    target_ratio = None if target_ratio_raw is None else _number(
        target_ratio_raw, "macro.target_m2_to_gdp_ratio", minimum=0
    )

    core_inflation = _number(macro.get("core_inflation_rate"), "macro.core_inflation_rate")
    core_ceiling = _number(macro.get("core_inflation_ceiling"), "macro.core_inflation_ceiling")
    food_inflation = _number(macro.get("food_inflation_rate"), "macro.food_inflation_rate")
    food_ceiling = _number(macro.get("food_inflation_ceiling"), "macro.food_inflation_ceiling")
    fx_stress = _number(macro.get("fx_stress_index"), "macro.fx_stress_index", minimum=0)
    fx_stress_ceiling = _number(macro.get("fx_stress_ceiling"), "macro.fx_stress_ceiling", minimum=0)
    liquidity_buffer = _number(
        macro.get("liquidity_buffer_months"), "macro.liquidity_buffer_months", minimum=0
    )
    liquidity_floor = _number(
        macro.get("minimum_liquidity_buffer_months"),
        "macro.minimum_liquidity_buffer_months",
        minimum=0,
    )

    policy = _mapping(payload.get("policy"), "policy")
    total_policy_cap = _number(
        policy.get("total_incremental_credit_cap"),
        "policy.total_incremental_credit_cap",
        minimum=0,
    )
    authorization_status = policy.get("authorization_status")
    if authorization_status not in {"SCENARIO", "DRAFT", "APPROVED"}:
        raise ValueError("policy.authorization_status must be SCENARIO, DRAFT, or APPROVED")
    authorization_ref = policy.get("authorization_ref")
    if authorization_ref is not None:
        authorization_ref = _text(authorization_ref, "policy.authorization_ref")
    legal_route_cleared = _boolean(policy.get("legal_route_cleared"), "policy.legal_route_cleared")
    evidence_freshness_pass = _boolean(
        policy.get("evidence_freshness_pass"), "policy.evidence_freshness_pass"
    )

    financial_os = _mapping(payload.get("financial_os"), "financial_os")
    financial_os_capacity = _number(
        financial_os.get("aggregate_available_capacity"),
        "financial_os.aggregate_available_capacity",
        minimum=0,
    )
    financial_os_snapshot_id = _text(
        financial_os.get("snapshot_id"), "financial_os.snapshot_id"
    )

    buckets = payload.get("buckets")
    if not isinstance(buckets, list) or not buckets:
        raise ValueError("buckets must be a non-empty array")

    seen: set[tuple[str, str, int]] = set()
    prepared: list[dict[str, Any]] = []
    evidence_complete = bool(source_refs)
    for index, raw in enumerate(buckets):
        path = f"buckets[{index}]"
        bucket = _mapping(raw, path)
        country = _text(bucket.get("country"), f"{path}.country").upper()
        sector = _text(bucket.get("sector"), f"{path}.sector")
        term_raw = bucket.get("term_months")
        if isinstance(term_raw, bool) or not isinstance(term_raw, int) or term_raw <= 0:
            raise ValueError(f"{path}.term_months must be a positive integer")
        key = (country, sector, term_raw)
        if key in seen:
            raise ValueError(f"duplicate country/sector/term bucket: {key}")
        seen.add(key)

        project_ids = _text_list(bucket.get("project_ids"), f"{path}.project_ids")
        request_ids = _text_list(bucket.get("request_ids", []), f"{path}.request_ids")
        beneficiary_ids = _text_list(
            bucket.get("beneficiary_ids", []), f"{path}.beneficiary_ids"
        )
        evidence_refs = _text_list(bucket.get("evidence_refs"), f"{path}.evidence_refs")
        demand = _number(
            bucket.get("eligible_financing_demand"),
            f"{path}.eligible_financing_demand",
            minimum=0,
        )
        if demand > 0 and (not request_ids or not beneficiary_ids):
            raise ValueError(
                f"{path} requires request_ids and beneficiary_ids for positive demand"
            )
        committed = _number(
            bucket.get("committed_funding"), f"{path}.committed_funding", minimum=0
        )
        if committed > demand:
            raise ValueError(f"{path}.committed_funding exceeds eligible demand")
        accessible = _number(
            bucket.get("accessible_uncommitted_supply"),
            f"{path}.accessible_uncommitted_supply",
            minimum=0,
        )
        absorption = _number(
            bucket.get("verified_physical_absorption_capacity"),
            f"{path}.verified_physical_absorption_capacity",
            minimum=0,
        )
        bucket_financial_cap = _number(
            bucket.get("financial_os_bucket_capacity"),
            f"{path}.financial_os_bucket_capacity",
            minimum=0,
        )
        bucket_policy_cap = _number(
            bucket.get("policy_bucket_ceiling"),
            f"{path}.policy_bucket_ceiling",
            minimum=0,
        )
        if demand > 0 and not evidence_refs:
            evidence_complete = False

        gap = max(0.0, demand - committed - accessible)
        limits = {
            "UNFUNDED_ELIGIBLE_DEMAND": gap,
            "VERIFIED_PHYSICAL_ABSORPTION": absorption,
            "FINANCIAL_OS_BUCKET_CAPACITY": bucket_financial_cap,
            "POLICY_BUCKET_CEILING": bucket_policy_cap,
        }
        candidate = min(limits.values())
        prepared.append(
            {
                "country": country,
                "sector": sector,
                "term_months": term_raw,
                "project_ids": project_ids,
                "request_ids": request_ids,
                "beneficiary_ids": beneficiary_ids,
                "evidence_refs": evidence_refs,
                "eligible_financing_demand": demand,
                "committed_funding": committed,
                "accessible_uncommitted_supply": accessible,
                "unfunded_credit_gap": gap,
                "verified_physical_absorption_capacity": absorption,
                "financial_os_bucket_capacity": bucket_financial_cap,
                "policy_bucket_ceiling": bucket_policy_cap,
                "candidate_before_aggregate_caps": candidate,
                "binding_constraints": _binding_constraints(limits),
            }
        )

    gates = {
        "core_and_food_inflation": core_inflation <= core_ceiling and food_inflation <= food_ceiling,
        "fx_stress": fx_stress <= fx_stress_ceiling,
        "liquidity_buffer": liquidity_buffer >= liquidity_floor,
        "evidence_complete_and_fresh": evidence_complete and evidence_freshness_pass,
        "legal_route_cleared": legal_route_cleared,
    }
    macro_gate_pass = all(gates.values())

    raw_candidate_total = sum(item["candidate_before_aggregate_caps"] for item in prepared)
    aggregate_cap = min(total_policy_cap, financial_os_capacity)
    scale = 0.0
    if macro_gate_pass and raw_candidate_total > 0:
        scale = min(1.0, aggregate_cap / raw_candidate_total)

    allocations: list[dict[str, Any]] = []
    for item in prepared:
        proposed = item["candidate_before_aggregate_caps"] * scale
        constraints = list(item["binding_constraints"])
        if not macro_gate_pass:
            proposed = 0.0
            constraints = ["MACRO_GATE_BLOCKED"]
        elif scale < 1.0 and item["candidate_before_aggregate_caps"] > 0:
            constraints.append(
                "POLICY_TOTAL_CEILING"
                if total_policy_cap <= financial_os_capacity
                else "FINANCIAL_OS_AGGREGATE_CAPACITY"
            )
        allocations.append(
            {
                "country": item["country"],
                "sector": item["sector"],
                "term_months": item["term_months"],
                "project_ids": item["project_ids"],
                "request_ids": item["request_ids"],
                "beneficiary_ids": item["beneficiary_ids"],
                "eligible_financing_demand": _money(item["eligible_financing_demand"]),
                "committed_funding": _money(item["committed_funding"]),
                "accessible_uncommitted_supply": _money(item["accessible_uncommitted_supply"]),
                "unfunded_credit_gap": _money(item["unfunded_credit_gap"]),
                "physical_absorption_cap": _money(item["verified_physical_absorption_capacity"]),
                "financial_os_bucket_cap": _money(item["financial_os_bucket_capacity"]),
                "policy_bucket_cap": _money(item["policy_bucket_ceiling"]),
                "proposed_funding_envelope": _money(proposed),
                "unfunded_gap_after_proposal": _money(
                    max(0.0, item["unfunded_credit_gap"] - proposed)
                ),
                "binding_constraints": sorted(set(constraints)),
                "evidence_refs": item["evidence_refs"],
            }
        )

    total_gap = sum(item["unfunded_credit_gap"] for item in prepared)
    total_proposed = sum(item["proposed_funding_envelope"] for item in allocations)
    target_m2 = None if target_ratio is None else target_ratio * nominal_gdp
    if not macro_gate_pass:
        decision_status = "BLOCKED_BY_MACRO_GATES"
    elif mode == "SCENARIO":
        decision_status = "SCENARIO_ONLY"
    elif authorization_status != "APPROVED" or not authorization_ref:
        decision_status = "REQUIRES_AUTHORIZATION"
    else:
        decision_status = "READY_FOR_FINANCIAL_OS_REVIEW"

    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "assessment_id": assessment_id,
        "as_of": as_of,
        "assessment_mode": mode,
        "data_classification": data_classification,
        "currency": currency,
        "amount_unit": amount_unit,
        "policy_version": policy_version,
        "source_refs": source_refs,
        "financial_os_snapshot_id": financial_os_snapshot_id,
        "monetization_diagnostics": {
            "nominal_gdp": _money(nominal_gdp),
            "m2_stock": _money(m2_stock),
            "credit_stock": _money(credit_stock),
            "m2_to_gdp_ratio": _money(m2_stock / nominal_gdp),
            "credit_to_gdp_ratio": _money(credit_stock / nominal_gdp),
            "target_m2_to_gdp_ratio": target_ratio,
            "m2_gap_to_reference": (
                None if target_m2 is None else _money(max(0.0, target_m2 - m2_stock))
            ),
            "reference_gap_is_diagnostic_only": True,
        },
        "macro_indicators": {
            "core_inflation_rate": core_inflation,
            "core_inflation_ceiling": core_ceiling,
            "food_inflation_rate": food_inflation,
            "food_inflation_ceiling": food_ceiling,
            "fx_stress_index": fx_stress,
            "fx_stress_ceiling": fx_stress_ceiling,
            "liquidity_buffer_months": liquidity_buffer,
            "minimum_liquidity_buffer_months": liquidity_floor,
        },
        "gates": gates,
        "aggregate": {
            "eligible_financing_demand": _money(
                sum(item["eligible_financing_demand"] for item in prepared)
            ),
            "committed_funding": _money(sum(item["committed_funding"] for item in prepared)),
            "accessible_uncommitted_supply": _money(
                sum(item["accessible_uncommitted_supply"] for item in prepared)
            ),
            "unfunded_credit_gap": _money(total_gap),
            "candidate_envelope_before_aggregate_caps": _money(raw_candidate_total),
            "policy_total_ceiling": _money(total_policy_cap),
            "financial_os_aggregate_capacity": _money(financial_os_capacity),
            "proposed_funding_envelope": _money(total_proposed),
            "unfunded_gap_after_proposal": _money(max(0.0, total_gap - total_proposed)),
        },
        "allocations": allocations,
        "decision_status": decision_status,
        "policy_authorization_status": authorization_status,
        "policy_authorization_ref": authorization_ref,
        "financial_os_review_required": True,
        "execution_authority": "NONE",
        "monetary_issuance_permitted": False,
        "accounting_recognition": "NONE",
    }


def calculate(payload: dict[str, Any]) -> dict[str, Any]:
    """Accept either a normalized project feed or a pre-aggregated assessment."""
    if isinstance(payload, dict) and payload.get("schema_version") == "macro-credit-feed/v1":
        if __package__:
            from .macro_credit_feed_v1 import assemble_macro_credit_input
        else:
            from macro_credit_feed_v1 import assemble_macro_credit_input
        payload = assemble_macro_credit_input(payload)
    return assess(payload)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Build a non-binding, evidence-aware macro credit-gap envelope."
    )
    parser.add_argument(
        "input",
        type=Path,
        help="Normalized project credit feed or pre-aggregated assessment JSON",
    )
    parser.add_argument("--output", type=Path, help="Write JSON output to this path")
    args = parser.parse_args()

    payload = json.loads(args.input.read_text(encoding="utf-8"))
    result = calculate(payload)
    rendered = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.write_text(rendered + "\n", encoding="utf-8")
    else:
        print(rendered)


if __name__ == "__main__":
    main()
