"""Bloque 1 tests: three-section Writer format, per-section validation, Reviewer integration."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

# ─────────────────────────────────────────────────────────────────────────────
# Fixtures directory
# ─────────────────────────────────────────────────────────────────────────────

FIXTURES = Path(__file__).parent / "fixtures" / "bloque1"

# ─────────────────────────────────────────────────────────────────────────────
# Minimal test context pack
# ─────────────────────────────────────────────────────────────────────────────

_EP1 = {
    "endpoint_id": "abc123def456789a",
    "method": "POST",
    "absolute_path": "/api/v1/loans",
    "auth": "Bearer JWT",
    "parameters": [],
    "request_schema": "LoanRequest",
    "response_schema": "LoanResponse",
    "status_codes": [201, 400, 401, 422],
    "error_status_codes": [400, 401, 422],
    "test_evidence": None,
    "source_file": "src/loans/create.py",
}

_EP2 = {
    "endpoint_id": "bcd234ef5678901b",
    "method": "POST",
    "absolute_path": "/api/v1/loans/{loanId}/approve",
    "auth": "Bearer JWT",
    "parameters": [{"name": "loanId", "in": "path", "required": True}],
    "request_schema": None,
    "response_schema": "LoanResponse",
    "status_codes": [200, 401, 404, 409],
    "error_status_codes": [401, 404, 409],
    "test_evidence": None,
    "source_file": "src/loans/approve.py",
}

_CONTEXT_PACK: dict[str, Any] = {
    "slice_id": "loans-lifecycle-001",
    "objective": "Document the loan lifecycle endpoints for integrators.",
    "endpoints_ready": [_EP1, _EP2],
    "schemas": {
        "LoanRequest": {"name": "LoanRequest", "fields": [
            {"name": "amount", "type": "decimal", "required": True},
            {"name": "currency", "type": "string", "required": True},
            {"name": "term_months", "type": "integer", "required": True},
        ]},
        "LoanResponse": {"name": "LoanResponse", "fields": [
            {"name": "loan_id", "type": "string", "required": True},
            {"name": "status", "type": "string", "required": True},
        ]},
    },
    "examples": {},
    "dependencies": {},
}


# ─────────────────────────────────────────────────────────────────────────────
# Imports under test
# ─────────────────────────────────────────────────────────────────────────────

from mars_docagent.llm_writer import (
    COMPLETION_MARKER,
    CONTRACTUAL_CONTENT_MARKER,
    COVERAGE_GAPS_MARKER,
    FUNCTIONAL_SUMMARY_MARKER,
    extract_sections,
    validate_llm_section,
)
from mars_docagent.reviewer import (
    REVIEWER_SYSTEM,
    build_retry_correction_from_report,
)


# ─────────────────────────────────────────────────────────────────────────────
# 1. Section markers exist and are importable
# ─────────────────────────────────────────────────────────────────────────────

class TestSectionMarkers:
    def test_markers_are_html_comments(self):
        for marker in (
            FUNCTIONAL_SUMMARY_MARKER,
            CONTRACTUAL_CONTENT_MARKER,
            COVERAGE_GAPS_MARKER,
            COMPLETION_MARKER,
        ):
            assert marker.startswith("<!--"), f"{marker!r} should be an HTML comment"
            assert marker.endswith("-->"), f"{marker!r} should close the HTML comment"

    def test_markers_are_distinct(self):
        markers = [
            FUNCTIONAL_SUMMARY_MARKER,
            CONTRACTUAL_CONTENT_MARKER,
            COVERAGE_GAPS_MARKER,
            COMPLETION_MARKER,
        ]
        assert len(set(markers)) == len(markers), "All section markers must be unique"


# ─────────────────────────────────────────────────────────────────────────────
# 2. extract_sections
# ─────────────────────────────────────────────────────────────────────────────

class TestExtractSections:
    def _load(self, name: str) -> str:
        return (FIXTURES / name).read_text(encoding="utf-8")

    def test_parses_safe_useful_fixture(self):
        content = self._load("section_safe_useful.md")
        sections = extract_sections(content)
        assert "functional_summary" in sections
        assert "contractual_content" in sections
        assert "coverage_gaps" in sections

    def test_functional_summary_not_empty(self):
        content = self._load("section_safe_useful.md")
        sections = extract_sections(content)
        assert sections["functional_summary"].strip(), "FUNCTIONAL_SUMMARY must have text"

    def test_contractual_content_contains_endpoint_ids(self):
        content = self._load("section_safe_useful.md")
        sections = extract_sections(content)
        assert "abc123def456789a" in sections["contractual_content"]
        assert "bcd234ef5678901b" in sections["contractual_content"]

    def test_coverage_gaps_mentions_partial(self):
        content = self._load("section_safe_useful.md")
        sections = extract_sections(content)
        assert "cde345fg6789012c" in sections["coverage_gaps"]

    def test_legacy_fallback_no_markers(self):
        legacy = "## Endpoints\n\nSome content without markers.\n<!-- MARS_COMPLETE -->"
        sections = extract_sections(legacy)
        assert "contractual_content" in sections
        assert sections["contractual_content"].strip()

    def test_editorial_weak_fixture_parses(self):
        content = self._load("section_editorial_weak.md")
        sections = extract_sections(content)
        assert sections["contractual_content"].strip()

    def test_contractual_error_fixture_parses(self):
        content = self._load("section_contractual_error.md")
        sections = extract_sections(content)
        assert sections["contractual_content"].strip()


# ─────────────────────────────────────────────────────────────────────────────
# 3. validate_llm_section — safe section passes
# ─────────────────────────────────────────────────────────────────────────────

class TestValidateLlmSectionSafe:
    def _load(self, name: str) -> str:
        return (FIXTURES / name).read_text(encoding="utf-8")

    def test_safe_useful_passes_validation(self):
        content = self._load("section_safe_useful.md")
        result = validate_llm_section(content, _CONTEXT_PACK)
        assert result["ok"], f"Safe section should pass validation, errors: {result['errors']}"

    def test_editorial_weak_passes_validation(self):
        # Editorial weakness is a Reviewer concern, not a structural validator concern
        content = self._load("section_editorial_weak.md")
        result = validate_llm_section(content, _CONTEXT_PACK)
        assert result["ok"], f"Editorially weak but correct section should pass, errors: {result['errors']}"


# ─────────────────────────────────────────────────────────────────────────────
# 4. validate_llm_section — contractual errors are caught
# ─────────────────────────────────────────────────────────────────────────────

class TestValidateLlmSectionErrors:
    def _load(self, name: str) -> str:
        return (FIXTURES / name).read_text(encoding="utf-8")

    def test_contractual_error_fixture_fails(self):
        content = self._load("section_contractual_error.md")
        result = validate_llm_section(content, _CONTEXT_PACK)
        assert not result["ok"], "Section with invented path should fail validation"

    def test_invented_path_in_contractual_content_is_caught(self):
        content = self._load("section_contractual_error.md")
        result = validate_llm_section(content, _CONTEXT_PACK)
        error_types = {e["type"] for e in result["errors"]}
        assert "unknown_path" in error_types or "unknown_endpoint_pair" in error_types, (
            f"Should flag unknown path/pair, got: {error_types}"
        )

    def test_prose_without_endpoint_ids_passes(self):
        # Repo Manager 1.0: contract tables are rendered deterministically, so the writer is
        # no longer required to cite endpoint_ids. Grounded prose that invents no
        # paths/status passes validation.
        bare_content = (
            f"{FUNCTIONAL_SUMMARY_MARKER}\nThis unit manages resources for integrators.\n"
            f"{CONTRACTUAL_CONTENT_MARKER}\nUse the create and retrieve operations in sequence.\n"
            f"{COVERAGE_GAPS_MARKER}\nNone.\n"
            f"{COMPLETION_MARKER}"
        )
        result = validate_llm_section(bare_content, _CONTEXT_PACK)
        assert result["ok"], result["errors"]

    def test_unknown_status_code_in_contractual_caught(self):
        # Status 500 is not in the allowed set for these endpoints.
        # _mentioned_status_codes catches "status: NNN" / "status code: NNN" patterns.
        content = (
            f"{FUNCTIONAL_SUMMARY_MARKER}\nSummary.\n"
            f"{CONTRACTUAL_CONTENT_MARKER}\n"
            "abc123def456789a bcd234ef5678901b\n"
            "POST /api/v1/loans, status: 201 on success, status: 500 on unexpected error.\n"
            f"{COVERAGE_GAPS_MARKER}\nNone.\n"
            f"{COMPLETION_MARKER}"
        )
        result = validate_llm_section(content, _CONTEXT_PACK)
        assert not result["ok"]
        error_types = {e["type"] for e in result["errors"]}
        assert "unknown_status" in error_types

    def test_invented_path_in_functional_summary_caught(self):
        # Invented /api/v1/loans/batch in FUNCTIONAL_SUMMARY should fail
        content = (
            f"{FUNCTIONAL_SUMMARY_MARKER}\n"
            "Use /api/v1/loans/batch to create multiple loans at once.\n"
            f"{CONTRACTUAL_CONTENT_MARKER}\n"
            "abc123def456789a bcd234ef5678901b\n"
            f"{COVERAGE_GAPS_MARKER}\nNone.\n"
            f"{COMPLETION_MARKER}"
        )
        result = validate_llm_section(content, _CONTEXT_PACK)
        assert not result["ok"]
        error_types = {e["type"] for e in result["errors"]}
        assert "unknown_path" in error_types

    def test_internal_status_leak_caught(self):
        content = (
            f"{FUNCTIONAL_SUMMARY_MARKER}\nSummary.\n"
            f"{CONTRACTUAL_CONTENT_MARKER}\n"
            "abc123def456789a bcd234ef5678901b\n"
            "Note: internal_only flag controls visibility.\n"
            f"{COVERAGE_GAPS_MARKER}\nNone.\n"
            f"{COMPLETION_MARKER}"
        )
        result = validate_llm_section(content, _CONTEXT_PACK)
        assert not result["ok"]
        assert any(e["type"] == "non_public_status_leak" for e in result["errors"])


# ─────────────────────────────────────────────────────────────────────────────
# 5. Section content sanity — safe section adds value
# ─────────────────────────────────────────────────────────────────────────────

class TestSectionContentSanity:
    def _load(self, name: str) -> str:
        return (FIXTURES / name).read_text(encoding="utf-8")

    def test_safe_functional_summary_is_not_just_title(self):
        sections = extract_sections(self._load("section_safe_useful.md"))
        summary = sections["functional_summary"]
        assert len(summary.split()) > 20, "Functional summary should be substantial prose"

    def test_safe_contractual_content_includes_error_explanations(self):
        sections = extract_sections(self._load("section_safe_useful.md"))
        contractual = sections["contractual_content"]
        # Should explain at least one error code
        assert "400" in contractual or "401" in contractual or "404" in contractual

    def test_editorial_weak_summary_is_generic(self):
        sections = extract_sections(self._load("section_editorial_weak.md"))
        summary = sections["functional_summary"]
        # The editorial_weak fixture has a 7-word summary — it's weak
        assert len(summary.split()) < 15, "Weak fixture should have a short/generic summary"


# ─────────────────────────────────────────────────────────────────────────────
# 6. Reviewer — prompt agnosticism
# ─────────────────────────────────────────────────────────────────────────────

VERTICAL_TERMS = [
    "fineract", "loan", "banking", "apache", "fintech",
    "payment", "borrower", "lender", "credit",
]


class TestReviewerPromptAgnosticism:
    def test_reviewer_system_has_no_vertical_terms(self):
        low = REVIEWER_SYSTEM.lower()
        found = [term for term in VERTICAL_TERMS if term in low]
        assert not found, f"Reviewer prompt contains vertical-specific terms: {found}"

    def test_reviewer_system_mentions_both_dimensions(self):
        low = REVIEWER_SYSTEM.lower()
        assert "coherence" in low, "Reviewer prompt must address coherence dimension"
        assert "utility" in low, "Reviewer prompt must address utility dimension"

    def test_reviewer_system_mentions_issue_categories(self):
        low = REVIEWER_SYSTEM.lower()
        assert "contractual" in low
        assert "functional" in low
        assert "editorial" in low


# ─────────────────────────────────────────────────────────────────────────────
# 7. build_retry_correction_from_report
# ─────────────────────────────────────────────────────────────────────────────

class TestBuildRetryCorrection:
    def _report(self, **kwargs) -> dict[str, Any]:
        base = {
            "schema_version": "1.0",
            "unit_id": "loans-lifecycle-001",
            "coherence_ok": True,
            "utility_score": 5,
            "retry_needed": True,
            "issues": [],
        }
        base.update(kwargs)
        return base

    def test_no_issues_returns_utility_correction(self):
        report = self._report(issues=[])
        correction = build_retry_correction_from_report(report)
        assert "utility" in correction.lower() or "integrat" in correction.lower()

    def test_contractual_issue_appears_in_correction(self):
        report = self._report(
            coherence_ok=False,
            issues=[{
                "issue_id": "issue-inv-path",
                "category": "contractual",
                "message": "Path /api/v1/loans/write-off is not in the context pack.",
                "evidence": "/api/v1/loans/write-off",
            }]
        )
        correction = build_retry_correction_from_report(report)
        assert "issue-inv-path" in correction
        assert "contractual" in correction.lower() or "factual" in correction.lower()

    def test_editorial_issue_appears_in_correction(self):
        report = self._report(
            issues=[{
                "issue_id": "issue-generic-prose",
                "category": "editorial",
                "message": "The endpoint description 'accepts a request and returns a response' adds no value.",
                "evidence": "accepts a request and returns a response",
            }]
        )
        correction = build_retry_correction_from_report(report)
        assert "issue-generic-prose" in correction

    def test_mixed_issues_all_appear(self):
        report = self._report(
            coherence_ok=False,
            issues=[
                {"issue_id": "issue-a", "category": "contractual", "message": "Invented path.", "evidence": "/x"},
                {"issue_id": "issue-b", "category": "editorial", "message": "Weak prose.", "evidence": "text"},
                {"issue_id": "issue-c", "category": "functional", "message": "Unverified claim.", "evidence": "claim"},
            ]
        )
        correction = build_retry_correction_from_report(report)
        for issue_id in ("issue-a", "issue-b", "issue-c"):
            assert issue_id in correction, f"{issue_id} missing from correction text"


# ─────────────────────────────────────────────────────────────────────────────
# 8. reviewer_report schema validation (from bloque0 fixtures)
# ─────────────────────────────────────────────────────────────────────────────

class TestReviewerReportSchema:
    def test_coherence_ok_report_validates(self):
        from mars_docagent.contracts import validate_contract
        report_path = Path(__file__).parent / "fixtures" / "bloque0" / "reviewer_report_valid_01.json"
        data = json.loads(report_path.read_text())
        validate_contract("reviewer_report", data)  # must not raise

    def test_coherence_fail_report_validates(self):
        from mars_docagent.contracts import validate_contract
        report_path = Path(__file__).parent / "fixtures" / "bloque0" / "reviewer_report_valid_02_coherence_fail.json"
        data = json.loads(report_path.read_text())
        validate_contract("reviewer_report", data)

    def test_invalid_category_rejected(self):
        from mars_docagent.contracts import validate_contract
        report_path = Path(__file__).parent / "fixtures" / "bloque0" / "reviewer_report_invalid_01_bad_category.json"
        data = json.loads(report_path.read_text())
        with pytest.raises(Exception):
            validate_contract("reviewer_report", data)


# ─────────────────────────────────────────────────────────────────────────────
# 9. COVERAGE_GAPS section must not be in CONTRACTUAL_CONTENT
# ─────────────────────────────────────────────────────────────────────────────

class TestSectionIsolation:
    def test_partial_endpoint_id_in_gaps_not_required_in_contractual(self):
        # cde345fg6789012c is a partial endpoint — it is only in COVERAGE_GAPS,
        # not in endpoints_ready. validate_llm_section must NOT require it in
        # CONTRACTUAL_CONTENT (citation check applies only to ready endpoints).
        content = (FIXTURES / "section_safe_useful.md").read_text(encoding="utf-8")
        result = validate_llm_section(content, _CONTEXT_PACK)
        # If validation fails, it should not be due to cde345fg6789012c
        missing = [e for e in result.get("errors", []) if "cde345fg6789012c" in e.get("value", "")]
        assert not missing, f"Partial endpoint id should not be required in contractual: {missing}"

    def test_coverage_gaps_content_excluded_from_contractual_path_check(self):
        # A fictional path appearing only in COVERAGE_GAPS must not trigger unknown_path
        content = (
            f"{FUNCTIONAL_SUMMARY_MARKER}\nSummary.\n"
            f"{CONTRACTUAL_CONTENT_MARKER}\n"
            "abc123def456789a bcd234ef5678901b\n"
            "POST /api/v1/loans — see above.\n"
            f"{COVERAGE_GAPS_MARKER}\n"
            "- `cde345fg6789012c` POST /api/v1/loans/{loanId}/close — missing evidence.\n"
            f"{COMPLETION_MARKER}"
        )
        result = validate_llm_section(content, _CONTEXT_PACK)
        # The path /api/v1/loans/{loanId}/close only appears in COVERAGE_GAPS — should not fail
        path_errors = [e for e in result.get("errors", []) if "/loans/{loanId}/close" in e.get("value", "")]
        assert not path_errors, f"Path in COVERAGE_GAPS should not be flagged: {path_errors}"
