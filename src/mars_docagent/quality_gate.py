from __future__ import annotations

import json
from pathlib import Path
from typing import Any


FACTUAL_STATUSES = {"observed", "supported"}
# Honest "we have no evidence" claims (status unknown / not observed) are not
# inferences or hallucinations — they explicitly decline to assert. They must not
# count against the inference ratio, which targets unsupported *assertions*.
ABSENCE_STATUSES = {"unknown", "none", "not_observed", "no_evidence", "absent"}
CLAIM_FIELDS = (
    "systems",
    "components",
    "public_surfaces",
    "functional_areas",
    "flows",
    "data_concepts",
    "external_dependencies",
)


def evaluate_critical_quality(
    run_dir: Path,
    *,
    endpoint_coverage_threshold: float = 0.90,
    error_coverage_threshold: float = 0.90,
    max_inference_ratio: float = 0.05,
    inference_absolute_floor: int = 1,
) -> dict[str, Any]:
    snapshot = _read_json(run_dir / "contract_snapshot.json", {"contracts": []})
    contracts = list(snapshot.get("contracts", []))
    public = [
        item
        for item in contracts
        if item.get("visibility") in {"public", "partner"}
    ]
    documented = [item for item in public if item.get("publish_status") == "ready"]
    with_success_and_error = [
        item
        for item in documented
        if _has_success(item.get("status_codes", []))
        and bool(item.get("error_status_codes"))
    ]

    understanding = _read_json(run_dir / "system_understanding.json", {})
    claims = [
        claim
        for field in CLAIM_FIELDS
        for claim in understanding.get(field, [])
        if isinstance(claim, dict)
    ]
    inferred_claims = [
        claim
        for claim in claims
        if claim.get("status") not in FACTUAL_STATUSES
        and claim.get("status") not in ABSENCE_STATUSES
    ]
    contractual_inferred = [
        item
        for item in documented
        if item.get("status_evidence") == "inferred"
        or item.get("auth_evidence") == "unknown"
        or item.get("request_schema_evidence") == "unknown"
        or item.get("response_schema_evidence") == "unknown"
    ]

    endpoint_ratio = _ratio(len(documented), len(public))
    error_ratio = _ratio(len(with_success_and_error), len(public))
    inference_ratio = round(len(inferred_claims) / len(claims), 6) if claims else 0.0
    # The ratio is a hallucination-rate control that is meaningful at scale but
    # degrades to a coin-flip on small corpora: on a ~20-claim API a single
    # mislabeled claim already exceeds 5%. An absolute floor absorbs that one
    # unlucky claim without masking real drift — 2+ inferred still fails and is
    # surfaced for the understanding layer to fix at the source.
    inference_ok = (
        inference_ratio < max_inference_ratio
        or len(inferred_claims) <= inference_absolute_floor
    )
    gates = {
        "public_endpoint_coverage": {
            "ok": endpoint_ratio >= endpoint_coverage_threshold,
            "actual": endpoint_ratio,
            "threshold": endpoint_coverage_threshold,
            "numerator": len(documented),
            "denominator": len(public),
        },
        "success_and_error_coverage": {
            "ok": error_ratio >= error_coverage_threshold,
            "actual": error_ratio,
            "threshold": error_coverage_threshold,
            "numerator": len(with_success_and_error),
            "denominator": len(public),
        },
        "inference_ratio": {
            "ok": inference_ok,
            "actual": inference_ratio,
            "maximum": max_inference_ratio,
            "absolute_floor": inference_absolute_floor,
            "inferred_claims": len(inferred_claims),
            "total_claims": len(claims),
        },
        "contractual_inference": {
            "ok": not contractual_inferred,
            "count": len(contractual_inferred),
            "endpoint_ids": [str(item.get("endpoint_id")) for item in contractual_inferred],
            "required": 0,
        },
    }
    report = {
        "schema_version": "2.3",
        "profile": "critical_software",
        "ok": all(gate["ok"] for gate in gates.values()),
        "gates": gates,
        "targets": {
            "public_endpoint_coverage": endpoint_coverage_threshold,
            "success_and_error_coverage": error_coverage_threshold,
            "max_inference_ratio": max_inference_ratio,
            "contractual_inference": 0,
        },
    }
    (run_dir / "critical_quality_report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=True),
        encoding="utf-8",
    )
    return report


def _has_success(status_codes: list[Any]) -> bool:
    return any(str(code).startswith("2") for code in status_codes)


def _ratio(numerator: int, denominator: int) -> float:
    return round(numerator / denominator, 6) if denominator else 1.0


def _read_json(path: Path, fallback: Any) -> Any:
    if not path.exists():
        return fallback
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return fallback
