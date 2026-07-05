from __future__ import annotations

from mars_docagent.quality_v24 import (
    HARD_GATE_FAIL_CAP,
    PASS_TOTAL,
    compute_scorecard,
)


def _perfect_metrics() -> dict[str, float]:
    return {
        "public_endpoint_detection_recall": 1.0,
        "method_path_correctness": 1.0,
        "security_requirement_coverage": 1.0,
        "request_useful_coverage": 1.0,
        "response_useful_coverage": 1.0,
        "success_status_coverage": 1.0,
        "functional_error_coverage": 1.0,
        "error_payload_coverage": 1.0,
        "contractual_evidence_resolvable": 1.0,
        "contractual_inference": 0.0,
        "narrative_inference": 0.0,
        "functional_unit_flow_coverage": 1.0,
        "fallback_public_units": 0.0,
        "invalid_examples": 0.0,
        "contractual_contradictions": 0.0,
        # rubric extras
        "capability_assignment_coverage": 1.0,
        "example_coverage": 1.0,
        "reproducibility": 1.0,
        "editorial_quality_ratio": 1.0,
    }


def test_perfect_metrics_pass_at_100():
    card = compute_scorecard(_perfect_metrics())
    assert card.hard_gates_passed is True
    assert card.total == 100.0
    assert card.passed is True
    assert card.reasons == []


def test_failed_hard_gate_caps_total_at_79():
    metrics = _perfect_metrics()
    metrics["security_requirement_coverage"] = 0.5  # below 0.99 hard gate
    card = compute_scorecard(metrics)
    assert card.hard_gates_passed is False
    assert card.total <= HARD_GATE_FAIL_CAP
    assert card.passed is False
    assert any("hard gate" in r for r in card.reasons)


def test_missing_flows_fails_functional_category():
    metrics = _perfect_metrics()
    metrics["functional_unit_flow_coverage"] = 0.0  # also a hard gate
    metrics["capability_assignment_coverage"] = 0.0
    card = compute_scorecard(metrics)
    assert card.passed is False
    assert card.rubric["functional_comprehension"] < 20


def test_no_examples_lowers_integration_usefulness():
    metrics = _perfect_metrics()
    metrics["example_coverage"] = 0.0
    card = compute_scorecard(metrics)
    # integration_usefulness = mean(example_coverage, flow_coverage) * 15
    assert card.rubric["integration_usefulness"] < 15
    assert card.passed is False


def test_scorecard_serializes():
    card = compute_scorecard(_perfect_metrics())
    data = card.to_dict()
    assert data["schema_version"] == "1.0"
    assert data["total"] == 100.0
    assert len(data["hard_gates"]) == 15
    assert PASS_TOTAL == 95.0
