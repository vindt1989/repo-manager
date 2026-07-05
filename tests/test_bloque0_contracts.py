"""Bloque 0 — Contract and module tests.

Tests that:
1. All 8 JSON schemas parse and are structurally sound.
2. Valid fixtures pass schema validation.
3. Invalid fixtures are rejected with identifiable errors.
4. understanding.py enforces factual-evidence invariant.
5. investigation.py validates strategy catalog and targets.
6. explorer.py and analyst.py prompts are self-contained (no vertical-specific terms).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, ValidationError

from mars_docagent.contracts import load_contract, validate_contract, CONTRACT_NAMES
from mars_docagent.understanding import (
    validate_understanding,
    assert_valid_understanding,
    get_factual_claims,
    get_claims_by_id,
    merge_understanding,
    format_evidence_summary,
    FACTUAL_STATUSES,
    NON_FACTUAL_STATUSES,
)
from mars_docagent.investigation import (
    ALLOWED_STRATEGIES,
    validate_investigation_plan,
    classify_subgraph_result,
    format_results_for_analyst,
    build_empty_result,
    ValidatedInvestigation,
    InvestigationResult,
)
from mars_docagent.explorer import _EXPLORER_HYPOTHESES_SYSTEM, _EXPLORER_INVESTIGATION_SYSTEM
from mars_docagent.analyst import (
    _ANALYST_UNDERSTANDING_SYSTEM,
    _ANALYST_CHECKPOINT_SYSTEM,
    _ANALYST_SLICING_SYSTEM,
    _validate_slicing,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "bloque0"


# -------------------------------------------------------------------------
# 1. Schema parsing
# -------------------------------------------------------------------------


def test_all_schemas_load():
    for name in CONTRACT_NAMES:
        schema = load_contract(name)
        assert schema.get("$schema"), f"{name} missing $schema"
        assert schema.get("$id"), f"{name} missing $id"


def test_all_schemas_are_valid_json_schema():
    for name in CONTRACT_NAMES:
        schema = load_contract(name)
        Draft202012Validator.check_schema(schema)


# -------------------------------------------------------------------------
# 2. Valid fixtures pass schema validation
# -------------------------------------------------------------------------


VALID_FIXTURE_MAP = {
    "explorer_hypotheses": [
        "explorer_hypotheses_valid_01.json",
        "explorer_hypotheses_valid_02.json",
    ],
    "investigation_plan": [
        "investigation_plan_valid_01.json",
    ],
    "system_understanding": [
        "system_understanding_valid_01.json",
    ],
    "analyst_checkpoint": [
        "analyst_checkpoint_valid_01.json",
        "analyst_checkpoint_valid_02_ready.json",
    ],
    "reviewer_report": [
        "reviewer_report_valid_01.json",
        "reviewer_report_valid_02_coherence_fail.json",
    ],
}


@pytest.mark.parametrize(
    "contract,filename",
    [
        (contract, filename)
        for contract, filenames in VALID_FIXTURE_MAP.items()
        for filename in filenames
    ],
)
def test_valid_fixture_passes_schema(contract: str, filename: str):
    path = FIXTURES_DIR / filename
    data = json.loads(path.read_text(encoding="utf-8"))
    data.pop("_valid_note", None)  # remove any annotation keys
    validate_contract(contract, data)


# -------------------------------------------------------------------------
# 3. Invalid fixtures are rejected
# -------------------------------------------------------------------------


INVALID_FIXTURE_MAP = {
    "explorer_hypotheses": [
        "explorer_hypotheses_invalid_01_no_evidence.json",
        "explorer_hypotheses_invalid_02_missing_field.json",
    ],
    "investigation_plan": [
        "investigation_plan_invalid_01_bad_strategy.json",
    ],
    "analyst_checkpoint": [
        "analyst_checkpoint_invalid_01_invented_target.json",
    ],
    "reviewer_report": [
        "reviewer_report_invalid_01_bad_category.json",
    ],
}


@pytest.mark.parametrize(
    "contract,filename",
    [
        (contract, filename)
        for contract, filenames in INVALID_FIXTURE_MAP.items()
        for filename in filenames
    ],
)
def test_invalid_fixture_fails_schema(contract: str, filename: str):
    path = FIXTURES_DIR / filename
    data = json.loads(path.read_text(encoding="utf-8"))
    data.pop("_invalid_reason", None)
    with pytest.raises((ValidationError, Exception)):
        validate_contract(contract, data)


# -------------------------------------------------------------------------
# 4. understanding.py — invariant enforcement
# -------------------------------------------------------------------------


def test_understanding_valid_fixture_passes():
    path = FIXTURES_DIR / "system_understanding_valid_01.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    errors = validate_understanding(data)
    assert errors == [], f"Expected no errors, got: {errors}"


def test_understanding_observed_no_evidence_fails():
    path = FIXTURES_DIR / "system_understanding_invalid_01_observed_no_evidence.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data.pop("_invalid_reason", None)
    errors = validate_understanding(data)
    assert any("no evidence" in e for e in errors), f"Expected evidence error, got: {errors}"


def test_understanding_get_factual_claims():
    path = FIXTURES_DIR / "system_understanding_valid_01.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    factual = get_factual_claims(data)
    statuses = {c["status"] for c in factual}
    assert statuses <= FACTUAL_STATUSES, f"Non-factual claim in factual list: {statuses}"
    # hypothesis claim must not appear
    assert all(c["status"] != "hypothesis" for c in factual)


def test_understanding_hypothesis_not_in_factual():
    path = FIXTURES_DIR / "system_understanding_valid_01.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    factual_ids = {c["claim_id"] for c in get_factual_claims(data)}
    # claim-savings-hypothesis is status=hypothesis
    assert "claim-savings-hypothesis" not in factual_ids


def test_understanding_format_evidence_summary_no_crash():
    path = FIXTURES_DIR / "system_understanding_valid_01.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    summary = format_evidence_summary(data)
    assert isinstance(summary, str)
    assert "Loan Management" in summary


def test_merge_understanding_drops_claim_raises():
    path = FIXTURES_DIR / "system_understanding_valid_01.json"
    previous = json.loads(path.read_text(encoding="utf-8"))
    # Remove a claim from the updated version without marking contradicted
    updated = json.loads(json.dumps(previous))
    updated["components"] = [c for c in updated["components"] if c["claim_id"] != "claim-loan-lifecycle"]
    with pytest.raises(ValueError, match="dropped existing claim IDs"):
        merge_understanding(previous, updated)


def test_merge_understanding_valid():
    path = FIXTURES_DIR / "system_understanding_valid_01.json"
    previous = json.loads(path.read_text(encoding="utf-8"))
    # Add a new claim — should be accepted
    updated = json.loads(json.dumps(previous))
    updated["components"].append({
        "claim_id": "claim-new-component",
        "name": "New Component",
        "statement": "A new component discovered in iteration 2",
        "status": "hypothesis",
        "confidence": 0.40,
        "evidence": ["some_file.java:10"],
    })
    result = merge_understanding(previous, updated)
    assert len(result["components"]) == len(previous["components"]) + 1


# -------------------------------------------------------------------------
# 5. investigation.py — strategy catalog and validation
# -------------------------------------------------------------------------


def test_allowed_strategies_are_consistent_with_schema():
    """Strategies in ALLOWED_STRATEGIES must match the analyst_checkpoint action enum."""
    schema = load_contract("analyst_checkpoint")
    action_enum = schema["properties"]["next_actions"]["items"]["properties"]["action"]["enum"]
    assert set(action_enum) == ALLOWED_STRATEGIES, (
        f"ALLOWED_STRATEGIES {ALLOWED_STRATEGIES} does not match schema enum {action_enum}"
    )


def test_validate_investigation_plan_valid():
    path = FIXTURES_DIR / "investigation_plan_valid_01.json"
    plan = json.loads(path.read_text(encoding="utf-8"))
    valid, errors = validate_investigation_plan(plan)
    assert errors == []
    assert len(valid) == 3
    assert all(v.strategy in ALLOWED_STRATEGIES for v in valid)


def test_validate_investigation_plan_bad_strategy():
    path = FIXTURES_DIR / "investigation_plan_invalid_01_bad_strategy.json"
    plan = json.loads(path.read_text(encoding="utf-8"))
    plan.pop("_invalid_reason", None)
    valid, errors = validate_investigation_plan(plan)
    assert valid == []
    assert any("unknown strategy" in e for e in errors)


def test_validate_investigation_plan_file_target_not_found():
    plan = {
        "schema_version": "1.0",
        "iteration": 1,
        "investigations": [
            {
                "investigation_id": "inv-missing",
                "question": "What is in this file?",
                "strategy": "inspect_files",
                "targets": ["/nonexistent/path/Secret.java"],
                "depth": 1,
            }
        ],
    }
    known_paths = {"src/main/java/Real.java"}
    valid, errors = validate_investigation_plan(plan, known_file_paths=known_paths)
    assert valid == []
    assert any("not in repo index" in e for e in errors)


def test_classify_subgraph_result_ok():
    result = {"nodes": [{"id": "node1", "type": "endpoint"}], "links": [], "truncated": False, "warnings": []}
    assert classify_subgraph_result(result) == "ok"


def test_classify_subgraph_result_empty():
    result = {"nodes": [], "links": [], "truncated": False, "warnings": []}
    assert classify_subgraph_result(result) == "empty"


def test_classify_subgraph_result_truncated():
    result = {"nodes": [{"id": "n1", "type": "file"}], "links": [], "truncated": True, "warnings": ["hit node limit"]}
    assert classify_subgraph_result(result) == "truncated"


def test_format_results_for_analyst_empty_becomes_open_question():
    inv = ValidatedInvestigation(
        investigation_id="inv-missing",
        strategy="subgraph_query",
        question="Where is the auth validator?",
        targets=["endpoint:auth"],
    )
    result = build_empty_result(inv, "No nodes found for this endpoint ID")
    evidence = format_results_for_analyst([result])
    assert evidence["evidence_items"] == []
    assert len(evidence["open_questions"]) == 1
    assert "inv-missing" in evidence["open_questions"][0]


def test_format_results_for_analyst_ok_goes_to_evidence():
    result = InvestigationResult(
        investigation_id="inv-auth",
        strategy="subgraph_query",
        status="ok",
        payload={"nodes": [{"id": "AuthFilter", "type": "file"}], "links": []},
    )
    evidence = format_results_for_analyst([result])
    assert len(evidence["evidence_items"]) == 1
    assert evidence["open_questions"] == []


# -------------------------------------------------------------------------
# 6. Prompt quality checks — no vertical-specific terms
# -------------------------------------------------------------------------

VERTICAL_TERMS = {
    "fineract", "Fineract", "loan", "Loan", "mortgage", "savings",
    "banking", "credit", "payment", "invoice",
}


def _contains_vertical_term(text: str) -> list[str]:
    return [term for term in VERTICAL_TERMS if term in text]


def test_explorer_hypotheses_prompt_is_agnistic():
    hits = _contains_vertical_term(_EXPLORER_HYPOTHESES_SYSTEM)
    assert hits == [], f"Explorer hypotheses system prompt contains vertical terms: {hits}"


def test_explorer_investigation_prompt_is_agnostic():
    hits = _contains_vertical_term(_EXPLORER_INVESTIGATION_SYSTEM)
    assert hits == [], f"Explorer investigation system prompt contains vertical terms: {hits}"


def test_analyst_understanding_prompt_is_agnostic():
    hits = _contains_vertical_term(_ANALYST_UNDERSTANDING_SYSTEM)
    assert hits == [], f"Analyst understanding system prompt contains vertical terms: {hits}"


def test_analyst_checkpoint_prompt_is_agnostic():
    hits = _contains_vertical_term(_ANALYST_CHECKPOINT_SYSTEM)
    assert hits == [], f"Analyst checkpoint system prompt contains vertical terms: {hits}"


def test_analyst_slicing_prompt_is_agnostic():
    hits = _contains_vertical_term(_ANALYST_SLICING_SYSTEM)
    assert hits == [], f"Analyst slicing system prompt contains vertical terms: {hits}"


# -------------------------------------------------------------------------
# 7. Analyst slicing validation
# -------------------------------------------------------------------------


def test_validate_slicing_duplicate_raises():
    units_doc = {
        "schema_version": "1.0",
        "units": [
            {
                "unit_id": "unit-a",
                "name": "Unit A",
                "purpose": "...",
                "ready_endpoint_ids": ["ep1", "ep2"],
                "partial_endpoint_ids": [],
                "components": [],
                "flows": [],
                "schemas_used": [],
                "open_questions": [],
                "readiness": "ready",
                "evidence_claim_ids": ["claim-loan-lifecycle"],
            },
            {
                "unit_id": "unit-b",
                "name": "Unit B",
                "purpose": "...",
                "ready_endpoint_ids": ["ep2"],  # duplicate
                "partial_endpoint_ids": [],
                "components": [],
                "flows": [],
                "schemas_used": [],
                "open_questions": [],
                "readiness": "ready",
                "evidence_claim_ids": ["claim-auth-jwt"],
            },
        ],
    }
    matrix_summary = {"ready_endpoint_ids": ["ep1", "ep2"]}
    with pytest.raises(ValueError, match="multiple units"):
        _validate_slicing(units_doc, matrix_summary)


def test_validate_slicing_missing_endpoint_raises():
    units_doc = {
        "schema_version": "1.0",
        "units": [
            {
                "unit_id": "unit-a",
                "name": "Unit A",
                "purpose": "...",
                "ready_endpoint_ids": ["ep1"],
                "partial_endpoint_ids": [],
                "components": [],
                "flows": [],
                "schemas_used": [],
                "open_questions": [],
                "readiness": "ready",
                "evidence_claim_ids": ["claim-loan-lifecycle"],
            }
        ],
    }
    matrix_summary = {"ready_endpoint_ids": ["ep1", "ep2", "ep3"]}
    with pytest.raises(ValueError, match="not assigned"):
        _validate_slicing(units_doc, matrix_summary)


def test_validate_slicing_valid():
    units_doc = {
        "schema_version": "1.0",
        "units": [
            {
                "unit_id": "unit-a",
                "name": "Unit A",
                "purpose": "Handles auth",
                "ready_endpoint_ids": ["ep1"],
                "partial_endpoint_ids": ["ep3"],
                "components": ["AuthController"],
                "flows": [],
                "schemas_used": ["TokenResponse"],
                "open_questions": [],
                "readiness": "ready",
                "evidence_claim_ids": ["claim-auth-jwt"],
            },
            {
                "unit_id": "unit-b",
                "name": "Unit B",
                "purpose": "Handles loans",
                "ready_endpoint_ids": ["ep2"],
                "partial_endpoint_ids": [],
                "components": ["LoanController"],
                "flows": ["create → approve"],
                "schemas_used": ["LoanRequest"],
                "open_questions": [],
                "readiness": "ready",
                "evidence_claim_ids": ["claim-loan-lifecycle"],
            },
        ],
    }
    matrix_summary = {"ready_endpoint_ids": ["ep1", "ep2"]}
    # Should not raise
    _validate_slicing(units_doc, matrix_summary)
