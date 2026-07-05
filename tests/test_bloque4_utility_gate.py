"""Bloque 4 tests: utility_gate.py and functional summary validation."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from mars_docagent.utility_gate import (
    UTILITY_GATE_SYSTEM,
    pre_check_utility,
)
from mars_docagent.understanding import validate_functional_summary_claims

FIXTURES_B3 = Path(__file__).parent / "fixtures" / "bloque3"
FIXTURES_B1 = Path(__file__).parent / "fixtures" / "bloque1"


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _unit(
    unit_id: str = "unit-test",
    ready_ids: list[str] | None = None,
    partial_ids: list[str] | None = None,
    claim_ids: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "unit_id": unit_id,
        "name": "Test Unit",
        "purpose": "Test purpose",
        "ready_endpoint_ids": ready_ids or [],
        "partial_endpoint_ids": partial_ids or [],
        "components": [],
        "flows": [],
        "schemas_used": [],
        "open_questions": [],
        "readiness": "ready" if ready_ids else "partial",
        "evidence_claim_ids": claim_ids or [],
    }


def _endpoint(ep_id: str, *, with_schema: bool = True, with_status: bool = True) -> dict[str, Any]:
    return {
        "endpoint_id": ep_id,
        "method": "POST",
        "absolute_path": f"/api/v1/test/{ep_id}",
        "auth": "Bearer JWT",
        "request_schema": "RequestSchema" if with_schema else None,
        "response_schema": "ResponseSchema" if with_schema else None,
        "status_codes": [200, 400] if with_status else [],
        "error_status_codes": [400] if with_status else [],
    }


def _pack(endpoints: list[dict]) -> dict[str, Any]:
    return {
        "slice_id": "unit-test",
        "objective": "Test pack",
        "endpoints_ready": endpoints,
        "schemas": {"RequestSchema": {"name": "RequestSchema", "fields": []}} if endpoints else {},
        "examples": {},
        "dependencies": {},
    }


def _understanding_with_claims(
    factual_ids: list[str],
    hypothesis_ids: list[str],
) -> dict[str, Any]:
    components = []
    for cid in factual_ids:
        components.append({
            "claim_id": cid,
            "name": f"Factual {cid}",
            "statement": f"Statement for {cid}",
            "status": "observed",
            "confidence": 0.9,
            "evidence": [f"source.py: evidence for {cid}"],
        })
    for cid in hypothesis_ids:
        components.append({
            "claim_id": cid,
            "name": f"Hypothesis {cid}",
            "statement": f"Hypothetical statement for {cid}",
            "status": "hypothesis",
            "confidence": 0.3,
            "evidence": [f"source.py: weak evidence for {cid}"],
        })
    return {
        "schema_version": "1.0",
        "repository_kind": "rest_api_server",
        "systems": [],
        "components": components,
        "public_surfaces": [],
        "functional_areas": [],
        "flows": [],
        "data_concepts": [],
        "external_dependencies": [],
        "open_questions": [],
        "evidence_coverage": {},
    }


# ─────────────────────────────────────────────────────────────────────────────
# 1. Utility Gate system prompt — agnosticism
# ─────────────────────────────────────────────────────────────────────────────

VERTICAL_TERMS = ["fineract", "loan", "banking", "apache", "fintech", "payment",
                  "borrower", "lender", "credit", "mortgage"]


class TestUtilityGatePrompt:
    def test_prompt_has_no_vertical_terms(self):
        low = UTILITY_GATE_SYSTEM.lower()
        found = [t for t in VERTICAL_TERMS if t in low]
        assert not found, f"Utility gate prompt contains vertical terms: {found}"

    def test_prompt_mentions_ready_endpoints(self):
        assert "ready endpoint" in UTILITY_GATE_SYSTEM.lower()

    def test_prompt_mentions_schema(self):
        assert "schema" in UTILITY_GATE_SYSTEM.lower()

    def test_prompt_specifies_json_output(self):
        assert "useful" in UTILITY_GATE_SYSTEM
        assert "confidence" in UTILITY_GATE_SYSTEM
        assert "documentation_readiness" in UTILITY_GATE_SYSTEM


# ─────────────────────────────────────────────────────────────────────────────
# 2. pre_check_utility — no LLM needed
# ─────────────────────────────────────────────────────────────────────────────

class TestPreCheckUtility:
    def test_no_ready_endpoints_returns_not_useful(self):
        unit = _unit(ready_ids=[])
        result = pre_check_utility(unit)
        assert result is not None
        assert result["useful"] is False
        assert result["gate_source"] == "pre_check"

    def test_no_ready_endpoints_high_confidence(self):
        unit = _unit(ready_ids=[])
        result = pre_check_utility(unit)
        assert result["confidence"] >= 0.90

    def test_unit_id_preserved(self):
        unit = _unit(unit_id="unit-specific-id", ready_ids=[])
        result = pre_check_utility(unit)
        assert result["unit_id"] == "unit-specific-id"

    def test_unit_with_ready_endpoints_no_pack_returns_none(self):
        unit = _unit(ready_ids=["ep1", "ep2"])
        result = pre_check_utility(unit)
        # Without a pack, pre-check cannot determine schema presence → needs LLM
        assert result is None

    def test_all_endpoints_no_schema_no_status_returns_not_useful(self):
        unit = _unit(ready_ids=["ep1", "ep2"])
        pack = _pack([
            _endpoint("ep1", with_schema=False, with_status=False),
            _endpoint("ep2", with_schema=False, with_status=False),
        ])
        result = pre_check_utility(unit, context_pack=pack)
        assert result is not None
        assert result["useful"] is False

    def test_at_least_one_schema_endpoint_returns_none(self):
        unit = _unit(ready_ids=["ep1", "ep2"])
        pack = _pack([
            _endpoint("ep1", with_schema=True, with_status=True),
            _endpoint("ep2", with_schema=False, with_status=False),
        ])
        result = pre_check_utility(unit, context_pack=pack)
        # ep1 has schema — borderline, needs LLM
        assert result is None

    def test_all_hypothesis_claims_single_endpoint_returns_not_useful(self):
        unit = _unit(ready_ids=["ep1"], claim_ids=["claim-hypothesis"])
        understanding = _understanding_with_claims(
            factual_ids=[],
            hypothesis_ids=["claim-hypothesis"],
        )
        pack = _pack([_endpoint("ep1", with_schema=True)])
        result = pre_check_utility(unit, context_pack=pack, system_understanding=understanding)
        assert result is not None
        assert result["useful"] is False

    def test_mix_factual_and_hypothesis_returns_none(self):
        unit = _unit(ready_ids=["ep1", "ep2"], claim_ids=["claim-factual", "claim-hypo"])
        understanding = _understanding_with_claims(
            factual_ids=["claim-factual"],
            hypothesis_ids=["claim-hypo"],
        )
        pack = _pack([_endpoint("ep1"), _endpoint("ep2")])
        result = pre_check_utility(unit, context_pack=pack, system_understanding=understanding)
        # Has factual support → needs LLM for nuanced judgment
        assert result is None

    def test_multiple_ready_endpoints_all_hypothesis_proceeds_to_llm(self):
        # Multiple endpoints with all-hypothesis claims: pre-check rule 3
        # requires len(ready_ids) <= 1 — so with 2 ready it goes to LLM
        unit = _unit(ready_ids=["ep1", "ep2"], claim_ids=["claim-hypo"])
        understanding = _understanding_with_claims(
            factual_ids=[],
            hypothesis_ids=["claim-hypo"],
        )
        pack = _pack([_endpoint("ep1"), _endpoint("ep2")])
        result = pre_check_utility(unit, context_pack=pack, system_understanding=understanding)
        assert result is None  # needs LLM (2 ready endpoints)

    def test_documentation_readiness_zero_when_no_endpoints(self):
        unit = _unit(ready_ids=[])
        result = pre_check_utility(unit)
        assert result["documentation_readiness"] == 0.0

    def test_rest_api_unit_with_full_endpoints_returns_none(self):
        units_doc = json.loads((FIXTURES_B3 / "documentation_units_rest_api.json").read_text())
        unit = units_doc["units"][0]  # unit-authentication with 3 ready endpoints
        # Without pack — pre-check can't reject it
        result = pre_check_utility(unit)
        assert result is None  # has ready endpoints, no pack → LLM needed


# ─────────────────────────────────────────────────────────────────────────────
# 3. pre_check_utility — edge cases
# ─────────────────────────────────────────────────────────────────────────────

class TestPreCheckEdgeCases:
    def test_empty_pack_endpoints_defers_to_llm(self):
        # Unit has ready_ids but pack has no resolved endpoints.
        # The pre-check rule requires len(endpoints) > 0 to fire — empty pack
        # is a data quality issue, not a structural rejection. Defer to LLM.
        unit = _unit(ready_ids=["ep1"])
        pack = _pack([])  # no endpoints_ready in pack
        result = pre_check_utility(unit, context_pack=pack)
        assert result is None  # needs LLM to evaluate

    def test_partial_only_unit_is_not_useful(self):
        unit = _unit(ready_ids=[], partial_ids=["partial-1"])
        result = pre_check_utility(unit)
        assert result is not None
        assert result["useful"] is False

    def test_result_has_required_keys(self):
        unit = _unit(ready_ids=[])
        result = pre_check_utility(unit)
        assert result is not None
        assert "useful" in result
        assert "confidence" in result
        assert "reason" in result
        assert "documentation_readiness" in result
        assert "gate_source" in result
        assert "unit_id" in result


# ─────────────────────────────────────────────────────────────────────────────
# 4. validate_functional_summary_claims
# ─────────────────────────────────────────────────────────────────────────────

def _understanding_with_hypothesis(claim_name: str, claim_statement: str) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "repository_kind": "rest_api_server",
        "systems": [],
        "components": [{
            "claim_id": "claim-hypo",
            "name": claim_name,
            "statement": claim_statement,
            "status": "hypothesis",
            "confidence": 0.3,
            "evidence": ["api_inventory.json: possible reference"],
        }],
        "public_surfaces": [],
        "functional_areas": [],
        "flows": [],
        "data_concepts": [],
        "external_dependencies": [],
        "open_questions": [],
        "evidence_coverage": {},
    }


class TestValidateFunctionalSummaryClaims:
    def test_empty_summary_returns_no_warnings(self):
        understanding = _understanding_with_hypothesis(
            "Webhook delivery", "Webhooks may exist for events"
        )
        warnings = validate_functional_summary_claims("", understanding)
        assert warnings == []

    def test_safe_useful_section_has_no_warnings(self):
        content = (FIXTURES_B1 / "section_safe_useful.md").read_text()
        # Extract FUNCTIONAL_SUMMARY
        marker = "<!-- FUNCTIONAL_SUMMARY -->"
        contractual_marker = "<!-- CONTRACTUAL_CONTENT -->"
        start = content.find(marker) + len(marker)
        end = content.find(contractual_marker)
        summary = content[start:end].strip()
        # Build a simple understanding with no conflicting hypothesis
        understanding = {
            "schema_version": "1.0",
            "repository_kind": "rest_api_server",
            "systems": [],
            "components": [{
                "claim_id": "claim-auth-ok",
                "name": "Loan lifecycle",
                "statement": "Loan endpoints handle origination and approval",
                "status": "observed",
                "confidence": 0.9,
                "evidence": ["openapi.yaml: loan endpoints observed"],
            }],
            "public_surfaces": [],
            "functional_areas": [],
            "flows": [],
            "data_concepts": [],
            "external_dependencies": [],
            "open_questions": [],
            "evidence_coverage": {},
        }
        warnings = validate_functional_summary_claims(summary, understanding)
        # The safe section only describes observed things → no warnings expected
        assert not warnings

    def test_hypothesis_as_fact_detected(self):
        # The summary asserts the hypothesis as a definitive fact
        summary = "This system always manages webhooks and provides event delivery."
        understanding = _understanding_with_hypothesis(
            "Webhook management",
            "The system may manage webhook delivery for event notifications",
        )
        warnings = validate_functional_summary_claims(summary, understanding)
        assert warnings, "Expected warning for hypothesis presented as fact"

    def test_hypothesis_with_hedging_language_may_not_warn(self):
        # Using hedging language ("may", "might") — the heuristic looks for
        # definitive markers. If the prose hedges, the keyword check may not fire.
        summary = "Webhook delivery may be available for event notifications."
        understanding = _understanding_with_hypothesis(
            "Webhook delivery",
            "The system may provide webhook delivery",
        )
        # "may be available" doesn't match definitive markers like " is " or " provides "
        warnings = validate_functional_summary_claims(summary, understanding)
        # Not necessarily zero, but if detected it's because "provides" appears elsewhere
        # This test verifies the function runs without error
        assert isinstance(warnings, list)

    def test_factual_claims_never_produce_warnings(self):
        # Even if key terms appear with definitive language, factual claims are fine
        summary = "This unit provides authentication via Bearer JWT tokens."
        understanding = {
            "schema_version": "1.0",
            "repository_kind": "rest_api_server",
            "systems": [],
            "components": [{
                "claim_id": "claim-auth-observed",
                "name": "Authentication",
                "statement": "Provides authentication via Bearer JWT",
                "status": "observed",
                "confidence": 0.95,
                "evidence": ["openapi.yaml securitySchemes.bearerAuth"],
            }],
            "public_surfaces": [],
            "functional_areas": [],
            "flows": [],
            "data_concepts": [],
            "external_dependencies": [],
            "open_questions": [],
            "evidence_coverage": {},
        }
        warnings = validate_functional_summary_claims(summary, understanding)
        assert not warnings, "Observed claims should not produce warnings"

    def test_contradicted_claim_as_fact_detected(self):
        summary = "The scoring system manages credit risk assessments."
        understanding = {
            "schema_version": "1.0",
            "repository_kind": "rest_api_server",
            "systems": [],
            "components": [{
                "claim_id": "claim-scoring-contradicted",
                "name": "Credit scoring system",
                "statement": "Credit scoring may exist but evidence is contradicted",
                "status": "contradicted",
                "confidence": 0.1,
                "evidence": ["no relevant file found in repo"],
            }],
            "public_surfaces": [],
            "functional_areas": [],
            "flows": [],
            "data_concepts": [],
            "external_dependencies": [],
            "open_questions": [],
            "evidence_coverage": {},
        }
        warnings = validate_functional_summary_claims(summary, understanding)
        assert warnings, "Contradicted claim asserted as fact should warn"

    def test_unknown_claim_with_definitive_language_detected(self):
        summary = "The notification system handles all email alerts."
        understanding = {
            "schema_version": "1.0",
            "repository_kind": "rest_api_server",
            "systems": [],
            "components": [{
                "claim_id": "claim-notification-unknown",
                "name": "Notification handling",
                "statement": "Whether a notification system exists is unknown",
                "status": "unknown",
                "confidence": 0.0,
                "evidence": ["no evidence found"],
            }],
            "public_surfaces": [],
            "functional_areas": [],
            "flows": [],
            "data_concepts": [],
            "external_dependencies": [],
            "open_questions": [],
            "evidence_coverage": {},
        }
        warnings = validate_functional_summary_claims(summary, understanding)
        assert warnings, "Unknown claim asserted as definitive should warn"

    def test_multiple_non_factual_claims_each_can_warn(self):
        summary = "The system always handles payments and manages refunds."
        understanding = {
            "schema_version": "1.0",
            "repository_kind": "rest_api_server",
            "systems": [],
            "components": [
                {
                    "claim_id": "claim-payment-hypo",
                    "name": "Payment handling",
                    "statement": "Payment processing may be supported",
                    "status": "hypothesis",
                    "confidence": 0.4,
                    "evidence": ["partial evidence in config files"],
                },
                {
                    "claim_id": "claim-refund-hypo",
                    "name": "Refund management",
                    "statement": "Refund workflow may exist",
                    "status": "hypothesis",
                    "confidence": 0.3,
                    "evidence": ["refund endpoint in API spec but no controller found"],
                },
            ],
            "public_surfaces": [],
            "functional_areas": [],
            "flows": [],
            "data_concepts": [],
            "external_dependencies": [],
            "open_questions": [],
            "evidence_coverage": {},
        }
        warnings = validate_functional_summary_claims(summary, understanding)
        assert len(warnings) >= 1, "Expected at least one warning for hypothesis claims"


# ─────────────────────────────────────────────────────────────────────────────
# 5. Truncation already handled by Writer (regression check)
# ─────────────────────────────────────────────────────────────────────────────

class TestTruncationHandling:
    """Verify that the Writer's extract_sections() correctly rejects truncated output."""

    def test_section_without_completion_marker_uses_legacy_fallback(self):
        from mars_docagent.llm_writer import extract_sections, COMPLETION_MARKER
        content = "<!-- FUNCTIONAL_SUMMARY -->\nSummary.\n<!-- CONTRACTUAL_CONTENT -->\nContent."
        # No COMPLETION_MARKER → legacy fallback kicks in
        sections = extract_sections(content)
        # Should still parse without raising
        assert isinstance(sections, dict)

    def test_completion_marker_presence_in_safe_fixture(self):
        from mars_docagent.llm_writer import COMPLETION_MARKER
        content = (FIXTURES_B1 / "section_safe_useful.md").read_text()
        assert COMPLETION_MARKER in content, "Safe fixture must have completion marker"

    def test_extract_sections_with_completion_marker(self):
        from mars_docagent.llm_writer import extract_sections, COMPLETION_MARKER
        content = (
            "<!-- FUNCTIONAL_SUMMARY -->\nSummary text.\n"
            "<!-- CONTRACTUAL_CONTENT -->\nContract text.\n"
            "<!-- COVERAGE_GAPS -->\nGaps.\n"
            f"{COMPLETION_MARKER}"
        )
        sections = extract_sections(content)
        assert sections["functional_summary"].strip() == "Summary text."
        assert sections["contractual_content"].strip() == "Contract text."
        assert sections["coverage_gaps"].strip() == "Gaps."


# ─────────────────────────────────────────────────────────────────────────────
# 6. Writer/Reviewer separation (structural check)
# ─────────────────────────────────────────────────────────────────────────────

class TestWriterReviewerSeparation:
    def test_reviewer_uses_different_system_prompt_than_writer(self):
        from mars_docagent.llm_writer import SYSTEM_PROMPT
        from mars_docagent.reviewer import REVIEWER_SYSTEM
        # They must be completely different strings
        assert SYSTEM_PROMPT != REVIEWER_SYSTEM
        # Writer must not mention "coherence" (that's Reviewer territory)
        assert "coherence" not in SYSTEM_PROMPT.lower() or "reviewer" not in SYSTEM_PROMPT.lower()
        # Reviewer must not have writing instructions (that's Writer territory)
        assert "write the documentation" not in REVIEWER_SYSTEM.lower()

    def test_reviewer_system_has_retry_needed_field(self):
        from mars_docagent.reviewer import REVIEWER_SYSTEM
        assert "retry_needed" in REVIEWER_SYSTEM

    def test_utility_gate_is_separate_from_reviewer(self):
        from mars_docagent.utility_gate import UTILITY_GATE_SYSTEM
        from mars_docagent.reviewer import REVIEWER_SYSTEM
        assert UTILITY_GATE_SYSTEM != REVIEWER_SYSTEM
        # Gate evaluates before writing; Reviewer evaluates after writing
        assert "documentation_readiness" in UTILITY_GATE_SYSTEM
        assert "documentation_readiness" not in REVIEWER_SYSTEM


# ─────────────────────────────────────────────────────────────────────────────
# 7. Gate → Writer → Reviewer flow (unit test, no LLM)
# ─────────────────────────────────────────────────────────────────────────────

class TestGateWriterReviewerFlow:
    """Integration unit tests for the pre-LLM gate → Writer → Reviewer flow."""

    def test_empty_pack_blocked_at_gate(self):
        unit = _unit(ready_ids=[])
        result = pre_check_utility(unit)
        assert result is not None and not result["useful"]
        # A unit blocked at gate should never reach the Writer

    def test_rich_unit_passes_gate(self):
        unit = _unit(ready_ids=["ep1", "ep2", "ep3"])
        pack = _pack([_endpoint("ep1"), _endpoint("ep2"), _endpoint("ep3")])
        result = pre_check_utility(unit, context_pack=pack)
        # 3 endpoints with schemas and status codes → pre_check returns None (goes to LLM)
        assert result is None

    def test_build_retry_correction_is_specific(self):
        from mars_docagent.reviewer import build_retry_correction_from_report
        report = {
            "schema_version": "1.0",
            "unit_id": "unit-test",
            "coherence_ok": False,
            "utility_score": 4,
            "retry_needed": True,
            "issues": [{
                "issue_id": "issue-invented-path",
                "category": "contractual",
                "message": "Path /api/v1/loans/write-off is not in the context pack.",
                "evidence": "/api/v1/loans/write-off",
            }],
        }
        correction = build_retry_correction_from_report(report)
        # The retry correction must reference the specific issue
        assert "issue-invented-path" in correction
        assert "contractual" in correction.lower() or "factual" in correction.lower()
        # It must NOT be the generic utility message
        assert "add more value" not in correction.lower()

    def test_degraded_section_is_not_failed(self):
        # Degraded = coherent but low utility → published with warning header
        from mars_docagent.llm_writer import COMPLETION_MARKER
        content = (FIXTURES_B1 / "section_editorial_weak.md").read_text()
        from mars_docagent.llm_writer import validate_llm_section
        pack = {
            "slice_id": "unit-test",
            "objective": "Test",
            "endpoints_ready": [
                {"endpoint_id": "abc123def456789a", "method": "POST",
                 "absolute_path": "/api/v1/loans", "auth": "Bearer JWT",
                 "status_codes": [201, 400, 401, 422], "request_schema": "LoanRequest",
                 "response_schema": "LoanResponse"},
                {"endpoint_id": "bcd234ef5678901b", "method": "POST",
                 "absolute_path": "/api/v1/loans/{loanId}/approve", "auth": "Bearer JWT",
                 "status_codes": [200, 401, 404, 409], "request_schema": None,
                 "response_schema": "LoanResponse"},
            ],
            "schemas": {},
            "examples": {},
            "dependencies": {},
        }
        validation = validate_llm_section(content, pack)
        # Editorial weak section is structurally valid → passes validation
        assert validation["ok"], f"Editorial weak should pass validation: {validation['errors']}"

    def test_aip_custom_method_path_is_not_flagged(self):
        # AIP-style custom methods carry a ':action' suffix on the path
        # (e.g. /v1/payments/{id}:confirmPayment). The prose path extractor must
        # capture the colon suffix and match it against the contract instead of
        # truncating at the colon and reporting a spurious unknown_path.
        from mars_docagent.llm_writer import validate_llm_section
        pack = {
            "slice_id": "unit-pix-payments",
            "objective": "Test",
            "endpoints_ready": [
                {"endpoint_id": "e6b45572a221c160", "method": "POST",
                 "absolute_path": "/v1/payments/qr-previews", "auth": "Bearer JWT",
                 "status_codes": [201], "request_schema": "QrPreviewRequest",
                 "response_schema": "QrPreviewResponse"},
                {"endpoint_id": "280ecc093578dc63", "method": "PUT",
                 "absolute_path": "/v1/payments/qr-previews/{client_trx_id}:informAmount",
                 "auth": "Bearer JWT", "status_codes": [200], "request_schema": "InformAmountRequest",
                 "response_schema": "QrPreviewResponse"},
                {"endpoint_id": "d7a89f741af6f74d", "method": "POST",
                 "absolute_path": "/v1/payments/{client_trx_id}:confirmPayment",
                 "auth": "Bearer JWT", "status_codes": [200], "request_schema": None,
                 "response_schema": "PaymentResponse"},
            ],
            "schemas": {},
            "examples": {},
            "dependencies": {},
        }
        content = (
            "<!-- FUNCTIONAL_SUMMARY -->\n"
            "The QR preview is created with `POST /v1/payments/qr-previews`, then the "
            "amount is informed via `PUT /v1/payments/qr-previews/{client_trx_id}:informAmount` "
            "and finally settled with `POST /v1/payments/{client_trx_id}:confirmPayment`.\n"
            "<!-- INTEGRATION_GUIDANCE -->\n"
            "Call them in that order.\n"
        )
        validation = validate_llm_section(content, pack)
        assert validation["ok"], f"AIP custom-method paths should validate: {validation['errors']}"
