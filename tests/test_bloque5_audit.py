"""Bloque 5 tests: audit.py — run output auditing."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from mars_docagent.audit import (
    audit_documentation_units,
    audit_system_understanding,
    audit_written_sections,
    check_utility_threshold,
    generate_audit_report,
)

FIXTURES = Path(__file__).parent / "fixtures" / "bloque5"
FIXTURES_B3 = Path(__file__).parent / "fixtures" / "bloque3"
RUN_OK = FIXTURES / "run_ok"
RUN_BLOCKED = FIXTURES / "run_blocked"


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _minimal_understanding(
    *,
    statuses: list[str] | None = None,
    open_q_count: int = 0,
) -> dict[str, Any]:
    statuses = statuses or ["observed"]
    components = []
    for i, status in enumerate(statuses):
        components.append({
            "claim_id": f"claim-{i:03d}",
            "name": f"Component {i}",
            "statement": f"Statement about component {i}",
            "status": status,
            "confidence": 0.8 if status in ("observed", "supported") else 0.3,
            "evidence": [f"file.py: evidence for claim-{i:03d}"] if status in ("observed", "supported") else [],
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
        "open_questions": [f"Question {n}" for n in range(open_q_count)],
        "evidence_coverage": {},
    }


def _minimal_units_doc(units: list[dict]) -> dict[str, Any]:
    return {"schema_version": "1.0", "units": units}


def _unit(uid: str, ready: list[str], partial: list[str] = None, claim_ids: list[str] = None) -> dict:
    return {
        "unit_id": uid,
        "name": uid.replace("-", " ").title(),
        "purpose": f"Purpose of {uid}",
        "components": [],
        "flows": [],
        "ready_endpoint_ids": ready,
        "partial_endpoint_ids": partial or [],
        "schemas_used": [],
        "open_questions": [],
        "readiness": "ready" if ready else "partial",
        "evidence_claim_ids": claim_ids or ["claim-000"],
    }


# ─────────────────────────────────────────────────────────────────────────────
# 1. audit_system_understanding
# ─────────────────────────────────────────────────────────────────────────────

class TestAuditSystemUnderstanding:
    def test_clean_rest_api_understanding_returns_no_findings(self):
        data = _load(FIXTURES_B3 / "system_understanding_rest_api.json")
        findings = audit_system_understanding(data)
        schema_errors = [f for f in findings if f.startswith("SCHEMA")]
        assert not schema_errors, f"Schema errors: {schema_errors}"

    def test_clean_library_understanding_returns_no_findings(self):
        data = _load(FIXTURES_B3 / "system_understanding_library.json")
        findings = audit_system_understanding(data)
        schema_errors = [f for f in findings if f.startswith("SCHEMA")]
        assert not schema_errors

    def test_run_blocked_understanding_has_warnings(self):
        data = _load(RUN_BLOCKED / "system_understanding.json")
        findings = audit_system_understanding(data)
        assert findings, "Mostly-hypothesis understanding should produce findings"

    def test_all_hypothesis_triggers_evidence_warning(self):
        data = _minimal_understanding(statuses=["hypothesis", "hypothesis", "hypothesis"])
        findings = audit_system_understanding(data)
        evidence_warnings = [f for f in findings if "EVIDENCE" in f]
        assert evidence_warnings, "All-hypothesis understanding should warn about evidence"

    def test_factual_claim_without_evidence_detected(self):
        data = _minimal_understanding(statuses=["observed"])
        # Remove evidence from the factual claim
        data["components"][0]["evidence"] = []
        findings = audit_system_understanding(data)
        evidence_findings = [f for f in findings if "no evidence" in f.lower()]
        assert evidence_findings

    def test_low_confidence_factual_claim_detected(self):
        data = _minimal_understanding(statuses=["observed"])
        data["components"][0]["confidence"] = 0.4
        findings = audit_system_understanding(data)
        confidence_findings = [f for f in findings if "CONFIDENCE" in f]
        assert confidence_findings

    def test_many_open_questions_warned(self):
        data = _minimal_understanding(statuses=["observed"], open_q_count=11)
        findings = audit_system_understanding(data)
        open_q_findings = [f for f in findings if "OPEN_QUESTIONS" in f]
        assert open_q_findings

    def test_ten_open_questions_not_warned(self):
        data = _minimal_understanding(statuses=["observed"], open_q_count=10)
        findings = audit_system_understanding(data)
        open_q_findings = [f for f in findings if "OPEN_QUESTIONS" in f]
        assert not open_q_findings

    def test_low_evidence_coverage_detected(self):
        data = _minimal_understanding(statuses=["observed"])
        data["evidence_coverage"] = {"auth": 0.1, "resources": 0.25}
        findings = audit_system_understanding(data)
        cov_findings = [f for f in findings if "LOW_COVERAGE" in f]
        assert cov_findings

    def test_empty_claims_detected(self):
        data = _minimal_understanding(statuses=[])
        data["components"] = []
        findings = audit_system_understanding(data)
        assert any("COVERAGE" in f or "No claims" in f for f in findings)

    def test_run_blocked_triggers_open_questions_warning(self):
        data = _load(RUN_BLOCKED / "system_understanding.json")
        findings = audit_system_understanding(data)
        open_q_findings = [f for f in findings if "OPEN_QUESTIONS" in f]
        assert open_q_findings, "11 questions should trigger open_questions warning"

    def test_run_blocked_triggers_low_coverage_warning(self):
        data = _load(RUN_BLOCKED / "system_understanding.json")
        findings = audit_system_understanding(data)
        cov_findings = [f for f in findings if "LOW_COVERAGE" in f]
        assert cov_findings, "Evidence coverage < 0.3 should warn"


# ─────────────────────────────────────────────────────────────────────────────
# 2. audit_documentation_units
# ─────────────────────────────────────────────────────────────────────────────

class TestAuditDocumentationUnits:
    def test_valid_rest_api_units_returns_no_findings(self):
        units_doc = _load(FIXTURES_B3 / "documentation_units_rest_api.json")
        findings = audit_documentation_units(units_doc)
        # The safe fixture is clean — may have partial-only warning if relevant
        critical = [f for f in findings if "DUPLICATE" in f or "SCHEMA" in f]
        assert not critical

    def test_empty_units_detected(self):
        findings = audit_documentation_units({"schema_version": "1.0", "units": []})
        assert any("SLICING" in f or "No documentation" in f for f in findings)

    def test_duplicate_ready_endpoint_detected(self):
        u1 = _unit("unit-a", ready=["ep1", "ep2"])
        u2 = _unit("unit-b", ready=["ep2", "ep3"])
        findings = audit_documentation_units(_minimal_units_doc([u1, u2]))
        dup = [f for f in findings if "DUPLICATE" in f and "ep2" in f]
        assert dup

    def test_duplicate_partial_endpoint_detected(self):
        u1 = _unit("unit-a", ready=["ep1"], partial=["partial-x"])
        u2 = _unit("unit-b", ready=["ep2"], partial=["partial-x"])
        findings = audit_documentation_units(_minimal_units_doc([u1, u2]))
        dup = [f for f in findings if "DUPLICATE_PARTIAL" in f and "partial-x" in f]
        assert dup

    def test_unit_without_evidence_claim_ids_detected(self):
        u = {
            "unit_id": "unit-a",
            "name": "Unit A",
            "purpose": "Test purpose",
            "components": [],
            "flows": [],
            "ready_endpoint_ids": ["ep1"],
            "partial_endpoint_ids": [],
            "schemas_used": [],
            "open_questions": [],
            "readiness": "ready",
            "evidence_claim_ids": [],  # explicitly empty
        }
        findings = audit_documentation_units(_minimal_units_doc([u]))
        evidence_findings = [f for f in findings if "EVIDENCE" in f and "unit-a" in f]
        assert evidence_findings

    def test_url_derived_unit_name_detected(self):
        u = _unit("unit-a", ready=["ep1"])
        u["name"] = "/api/v1/loans"
        findings = audit_documentation_units(_minimal_units_doc([u]))
        naming_findings = [f for f in findings if "NAMING" in f]
        assert naming_findings

    def test_partial_only_unit_detected(self):
        u = _unit("unit-a", ready=[], partial=["ep-partial"])
        findings = audit_documentation_units(_minimal_units_doc([u]))
        partial_findings = [f for f in findings if "PARTIAL_ONLY" in f]
        assert partial_findings

    def test_coverage_check_with_missing_endpoints(self):
        u = _unit("unit-a", ready=["ep1"])
        ready_ids = {"ep1", "ep2", "ep3"}  # ep2 and ep3 not in any unit
        findings = audit_documentation_units(_minimal_units_doc([u]), ready_ids)
        cov_findings = [f for f in findings if "COVERAGE" in f]
        assert cov_findings

    def test_full_coverage_no_warning(self):
        u1 = _unit("unit-a", ready=["ep1", "ep2"])
        u2 = _unit("unit-b", ready=["ep3"])
        findings = audit_documentation_units(_minimal_units_doc([u1, u2]), {"ep1", "ep2", "ep3"})
        cov_findings = [f for f in findings if "COVERAGE" in f]
        assert not cov_findings

    def test_too_many_open_questions_in_unit(self):
        u = _unit("unit-a", ready=["ep1"])
        u["open_questions"] = [f"Question {i}" for i in range(6)]
        findings = audit_documentation_units(_minimal_units_doc([u]))
        oq_findings = [f for f in findings if "OPEN_QUESTIONS" in f and "unit-a" in f]
        assert oq_findings

    def test_run_blocked_units_has_duplicate_endpoint(self):
        units_doc = _load(RUN_BLOCKED / "documentation_units.json")
        findings = audit_documentation_units(units_doc)
        dup = [f for f in findings if "DUPLICATE" in f and "webhook-ep-01" in f]
        assert dup, f"Expected duplicate webhook-ep-01 finding; got: {findings}"


# ─────────────────────────────────────────────────────────────────────────────
# 3. audit_written_sections
# ─────────────────────────────────────────────────────────────────────────────

class TestAuditWrittenSections:
    def test_run_ok_sections_returns_2_total(self):
        result = audit_written_sections(RUN_OK / "sections", RUN_OK / "reviewer_reports")
        assert result["total_sections"] == 2

    def test_run_ok_sections_with_reviewer_reports(self):
        result = audit_written_sections(RUN_OK / "sections", RUN_OK / "reviewer_reports")
        assert result["with_reviewer_report"] == 2
        assert not result["missing_reviewer_report"]

    def test_run_ok_avg_utility_is_between_scores(self):
        result = audit_written_sections(RUN_OK / "sections", RUN_OK / "reviewer_reports")
        # Scores are 8 and 5 → avg = 6.5
        assert result["avg_utility_score"] == 6.5

    def test_run_ok_pct_utility_at_threshold_6(self):
        result = audit_written_sections(RUN_OK / "sections", RUN_OK / "reviewer_reports", utility_threshold=6)
        # unit-authentication: score=8 (≥6), unit-resource-management: score=5 (<6)
        # 1/2 = 50%
        assert result["pct_utility_gte_threshold"] == 50.0

    def test_run_ok_no_coherence_fails(self):
        result = audit_written_sections(RUN_OK / "sections", RUN_OK / "reviewer_reports")
        assert not result["coherence_fails"]

    def test_run_ok_editorial_issues_counted(self):
        result = audit_written_sections(RUN_OK / "sections", RUN_OK / "reviewer_reports")
        assert result["issues_by_category"]["editorial"] >= 1

    def test_run_blocked_coherence_fails_detected(self):
        result = audit_written_sections(
            RUN_BLOCKED / "sections", RUN_BLOCKED / "reviewer_reports"
        )
        assert "unit-webhooks" in result["coherence_fails"]

    def test_run_blocked_degraded_sections_detected(self):
        result = audit_written_sections(RUN_BLOCKED / "sections")
        assert "unit-batch" in result["degraded_sections"]

    def test_sections_without_reviewer_dir_still_counts_sections(self):
        result = audit_written_sections(RUN_OK / "sections")
        assert result["total_sections"] == 2
        assert result["pct_utility_gte_threshold"] is None

    def test_empty_sections_dir_returns_zero(self, tmp_path):
        result = audit_written_sections(tmp_path)
        assert result["total_sections"] == 0
        assert result["avg_utility_score"] is None

    def test_missing_reviewer_report_tracked(self, tmp_path):
        (tmp_path / "unit-a.md").write_text("<!-- FUNCTIONAL_SUMMARY -->\nSummary.\n<!-- MARS_COMPLETE -->")
        reviewer_dir = tmp_path / "reviewer_reports"
        reviewer_dir.mkdir()
        result = audit_written_sections(tmp_path, reviewer_dir)
        assert "unit-a" in result["missing_reviewer_report"]


# ─────────────────────────────────────────────────────────────────────────────
# 4. generate_audit_report
# ─────────────────────────────────────────────────────────────────────────────

class TestGenerateAuditReport:
    def test_run_ok_overall_health_is_ok_or_warnings(self):
        report = generate_audit_report(RUN_OK, utility_pass_pct=0.50)
        assert report["overall_health"] in ("ok", "warnings")
        assert not report["blockers"]

    def test_run_ok_understanding_is_ok(self):
        report = generate_audit_report(RUN_OK)
        assert report["understanding"] is not None
        assert report["understanding"]["ok"]

    def test_run_ok_sections_present(self):
        report = generate_audit_report(RUN_OK)
        assert report["sections"] is not None
        assert report["sections"]["total_sections"] == 2

    def test_run_blocked_has_blockers(self):
        report = generate_audit_report(RUN_BLOCKED)
        assert report["blockers"], "Run with coherence failure should have blockers"

    def test_run_blocked_overall_health_is_blocked(self):
        report = generate_audit_report(RUN_BLOCKED)
        assert report["overall_health"] == "blocked"

    def test_run_blocked_coherence_failure_in_blockers(self):
        report = generate_audit_report(RUN_BLOCKED)
        coherence_blockers = [b for b in report["blockers"] if "coherence" in b.lower()]
        assert coherence_blockers

    def test_run_ok_utility_warning_at_80pct_threshold(self):
        # Only 50% of sections meet utility ≥ 6 → warning expected at 80% target
        report = generate_audit_report(RUN_OK, utility_pass_pct=0.80)
        utility_warnings = [w for w in report["warnings"] if "utility" in w.lower() or "%" in w]
        assert utility_warnings

    def test_run_ok_utility_no_warning_at_50pct_threshold(self):
        report = generate_audit_report(RUN_OK, utility_pass_pct=0.50)
        utility_warnings = [w for w in report["warnings"] if "only" in w.lower() and "%" in w]
        assert not utility_warnings

    def test_missing_run_dir_returns_warnings(self, tmp_path):
        report = generate_audit_report(tmp_path / "nonexistent")
        assert report["overall_health"] in ("warnings", "blocked", "unknown")

    def test_partial_run_dir_handles_missing_files(self, tmp_path):
        (tmp_path / "sections").mkdir()
        report = generate_audit_report(tmp_path)
        # Should not raise — just produce warnings for missing files
        assert "overall_health" in report

    def test_slicing_duplicate_is_blocker_not_warning(self):
        report = generate_audit_report(RUN_BLOCKED)
        dup_blockers = [b for b in report["blockers"] if "DUPLICATE" in b]
        assert dup_blockers, "Duplicate endpoint between units should be a blocker"

    def test_report_has_required_keys(self):
        report = generate_audit_report(RUN_OK)
        for key in ("run_dir", "understanding", "slicing", "sections",
                    "overall_health", "blockers", "warnings"):
            assert key in report, f"Missing key: {key}"


# ─────────────────────────────────────────────────────────────────────────────
# 5. check_utility_threshold
# ─────────────────────────────────────────────────────────────────────────────

class TestCheckUtilityThreshold:
    def test_100pct_passes_80pct_threshold(self):
        report = {"sections": {"pct_utility_gte_threshold": 100.0}}
        assert check_utility_threshold(report, threshold_pct=0.80)

    def test_80pct_passes_80pct_threshold(self):
        report = {"sections": {"pct_utility_gte_threshold": 80.0}}
        assert check_utility_threshold(report, threshold_pct=0.80)

    def test_79pct_fails_80pct_threshold(self):
        report = {"sections": {"pct_utility_gte_threshold": 79.0}}
        assert not check_utility_threshold(report, threshold_pct=0.80)

    def test_50pct_fails_80pct_threshold(self):
        report = {"sections": {"pct_utility_gte_threshold": 50.0}}
        assert not check_utility_threshold(report, threshold_pct=0.80)

    def test_no_sections_data_returns_false(self):
        assert not check_utility_threshold({})
        assert not check_utility_threshold({"sections": {}})
        assert not check_utility_threshold({"sections": None})

    def test_run_ok_at_50pct_utility(self):
        report = generate_audit_report(RUN_OK)
        # 50% utility ≥ 6 → fails at 80%, passes at 50%
        assert not check_utility_threshold(report, threshold_pct=0.80)
        assert check_utility_threshold(report, threshold_pct=0.50)

    def test_run_blocked_fails_threshold(self):
        report = generate_audit_report(RUN_BLOCKED)
        assert not check_utility_threshold(report, threshold_pct=0.80)


# ─────────────────────────────────────────────────────────────────────────────
# 6. Integration: full audit workflow
# ─────────────────────────────────────────────────────────────────────────────

class TestFullAuditWorkflow:
    def test_run_ok_understanding_audit_passes(self):
        data = _load(RUN_OK / "system_understanding.json")
        findings = audit_system_understanding(data)
        schema_errors = [f for f in findings if f.startswith("SCHEMA")]
        assert not schema_errors

    def test_run_ok_units_audit_passes(self):
        units_doc = _load(RUN_OK / "documentation_units.json")
        findings = audit_documentation_units(units_doc)
        critical = [f for f in findings if "DUPLICATE" in f]
        assert not critical

    def test_run_ok_sections_audit_utility_scores_populated(self):
        result = audit_written_sections(RUN_OK / "sections", RUN_OK / "reviewer_reports")
        assert len(result["utility_scores"]) == 2
        assert all(isinstance(s, float) for s in result["utility_scores"])

    def test_run_blocked_full_report_has_all_problem_types(self):
        report = generate_audit_report(RUN_BLOCKED)
        assert report["overall_health"] == "blocked"
        # Should have: duplicate endpoint blocker + coherence failure blocker
        types = " ".join(report["blockers"] + report["warnings"])
        assert "DUPLICATE" in types or "coherence" in types.lower()
        # Understanding issues (hypothesis-only) should appear as warnings
        assert "Understanding" in types or "EVIDENCE" in types

    def test_audit_report_sections_has_issue_categories(self):
        report = generate_audit_report(RUN_BLOCKED)
        sections = report["sections"]
        assert sections is not None
        # Should have editorial issues from unit-batch reviewer report
        editorial = sections["issues_by_category"]["editorial"]
        assert editorial >= 1

    def test_check_utility_threshold_end_to_end(self):
        report = generate_audit_report(RUN_OK, utility_pass_pct=0.50)
        # 50% of sections pass utility ≥ 6; threshold is 50% → passes
        assert check_utility_threshold(report, threshold_pct=0.50)
        # Blocked run: unit-webhooks has score=3, unit-batch has score=4 → 0% pass ≥ 6
        blocked_report = generate_audit_report(RUN_BLOCKED)
        assert not check_utility_threshold(blocked_report, threshold_pct=0.80)
