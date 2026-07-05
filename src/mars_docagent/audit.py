"""Audit functions for Repo Manager 1.0 run output.

Called after a full documentation run to evaluate the quality of the pipeline
output before human review. Operates entirely on file-system artefacts — no LLM
calls. Returns structured finding lists that can be reported or acted on.

Audit dimensions:
1. system_understanding.json — evidence quality, hypothesis discipline
2. documentation_units.json — coverage, slicing quality
3. Written sections + reviewer reports — utility distribution, coherence failures
4. Full run summary — overall health signal

These functions are read-only (they never modify run artefacts).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .understanding import (
    FACTUAL_STATUSES,
    NON_FACTUAL_STATUSES,
    get_factual_claims,
    validate_understanding,
)
from .functional_slicing import count_ready_coverage


# ─────────────────────────────────────────────────────────────────────────────
# 1. System understanding audit
# ─────────────────────────────────────────────────────────────────────────────


def audit_system_understanding(data: dict[str, Any]) -> list[str]:
    """Audit a system_understanding dict for evidence quality issues.

    Returns a list of finding strings. Empty list means no issues detected.
    Findings are warnings, not hard errors — the pipeline may still proceed.
    """
    findings: list[str] = []

    # Schema validity
    schema_errors = validate_understanding(data)
    for err in schema_errors:
        findings.append(f"SCHEMA: {err}")

    all_claims = _all_claims(data)
    if not all_claims:
        findings.append("COVERAGE: No claims in system understanding — pipeline ran without evidence")
        return findings

    # Factual claims
    factual = [c for c in all_claims if c.get("status") in FACTUAL_STATUSES]
    non_factual = [c for c in all_claims if c.get("status") in NON_FACTUAL_STATUSES]
    total = len(all_claims)

    factual_pct = 100 * len(factual) / total if total else 0
    if factual_pct < 30:
        findings.append(
            f"EVIDENCE: Only {factual_pct:.0f}% of claims are factual "
            f"({len(factual)}/{total}); pipeline understanding is mostly hypothesis"
        )

    # Check observed/supported claims have evidence
    for c in factual:
        if not c.get("evidence"):
            findings.append(
                f"EVIDENCE: Factual claim {c.get('claim_id')!r} "
                f"(status={c.get('status')!r}) has no evidence items"
            )

    # Confidence floor check
    low_confidence_factual = [c for c in factual if float(c.get("confidence", 1.0)) < 0.5]
    if low_confidence_factual:
        ids = [c["claim_id"] for c in low_confidence_factual[:5]]
        findings.append(
            f"CONFIDENCE: {len(low_confidence_factual)} factual claim(s) have confidence < 0.5: "
            + ", ".join(ids)
        )

    # Open questions
    open_q = data.get("open_questions") or []
    if len(open_q) > 10:
        findings.append(
            f"OPEN_QUESTIONS: {len(open_q)} unresolved questions — "
            "understanding may be insufficient for high-quality documentation"
        )

    # Documentation readiness (if present as a non-schema field passed in context)
    readiness = data.get("documentation_readiness")
    if readiness is not None and float(readiness) < 0.5:
        findings.append(
            f"READINESS: documentation_readiness={readiness:.2f} is below 0.5 threshold"
        )

    # Check evidence_coverage keys have reasonable values
    coverage = data.get("evidence_coverage") or {}
    low_cov = {k: v for k, v in coverage.items() if isinstance(v, (int, float)) and v < 0.3}
    if low_cov:
        areas = ", ".join(f"{k}={v:.2f}" for k, v in list(low_cov.items())[:5])
        findings.append(f"LOW_COVERAGE: Evidence coverage below 0.3 in: {areas}")

    return findings


# ─────────────────────────────────────────────────────────────────────────────
# 2. Documentation units audit
# ─────────────────────────────────────────────────────────────────────────────


def audit_documentation_units(
    units_doc: dict[str, Any],
    ready_endpoint_ids: set[str] | None = None,
) -> list[str]:
    """Audit documentation_units.json for slicing quality issues.

    Args:
        units_doc:           documentation_units.json dict.
        ready_endpoint_ids:  If provided, checks coverage completeness.

    Returns a list of finding strings.
    """
    findings: list[str] = []
    units = units_doc.get("units") or []

    if not units:
        findings.append("SLICING: No documentation units defined")
        return findings

    # Coverage check
    if ready_endpoint_ids:
        stats = count_ready_coverage(units_doc, len(ready_endpoint_ids))
        if stats["uncovered"] > 0:
            findings.append(
                f"COVERAGE: {stats['uncovered']} ready endpoint(s) not assigned to any unit "
                f"({stats['coverage_pct']:.1f}% coverage)"
            )

    # Duplicate detection
    seen_ready: dict[str, str] = {}
    seen_partial: dict[str, str] = {}
    for unit in units:
        uid = unit.get("unit_id", "<no id>")
        for ep_id in unit.get("ready_endpoint_ids") or []:
            if ep_id in seen_ready:
                findings.append(
                    f"DUPLICATE: Endpoint {ep_id!r} in both {seen_ready[ep_id]!r} and {uid!r}"
                )
            seen_ready[ep_id] = uid
        for ep_id in unit.get("partial_endpoint_ids") or []:
            if ep_id in seen_partial:
                findings.append(
                    f"DUPLICATE_PARTIAL: Partial endpoint {ep_id!r} in both {seen_partial[ep_id]!r} and {uid!r}"
                )
            seen_partial[ep_id] = uid

    # Unit quality checks
    for unit in units:
        uid = unit.get("unit_id", "<no id>")
        if not unit.get("evidence_claim_ids"):
            findings.append(f"EVIDENCE: Unit {uid!r} has no evidence_claim_ids")
        if not unit.get("purpose", "").strip():
            findings.append(f"PURPOSE: Unit {uid!r} has no purpose description")
        name = unit.get("name", "")
        if name.startswith("/") or "/api/" in name.lower():
            findings.append(f"NAMING: Unit {uid!r} name looks URL-derived: {name!r}")
        open_q = unit.get("open_questions") or []
        if len(open_q) > 5:
            findings.append(
                f"OPEN_QUESTIONS: Unit {uid!r} has {len(open_q)} open questions — "
                "consider splitting or deferring"
            )

    # Partial-only units
    partial_only = [u for u in units if not u.get("ready_endpoint_ids")]
    if partial_only:
        ids = [u.get("unit_id", "?") for u in partial_only[:3]]
        findings.append(
            f"PARTIAL_ONLY: {len(partial_only)} unit(s) have no ready endpoints: "
            + ", ".join(ids)
        )

    return findings


# ─────────────────────────────────────────────────────────────────────────────
# 3. Written sections audit
# ─────────────────────────────────────────────────────────────────────────────


def audit_written_sections(
    sections_dir: Path,
    reviewer_reports_dir: Path | None = None,
    *,
    utility_threshold: int = 6,
) -> dict[str, Any]:
    """Audit all written sections and their reviewer reports.

    Returns a summary dict with utility statistics and issues found.
    """
    section_paths = sorted(sections_dir.glob("*.md")) if sections_dir.exists() else []
    total = len(section_paths)

    utility_scores: list[float] = []
    coherence_fails: list[str] = []
    degraded_sections: list[str] = []
    missing_reviewer: list[str] = []
    issues_by_category: dict[str, int] = {"contractual": 0, "functional": 0, "editorial": 0}

    for section_path in section_paths:
        slice_id = section_path.stem
        content = section_path.read_text(encoding="utf-8")

        # Detect degraded sections by header
        if content.startswith("<!-- DEGRADED:"):
            degraded_sections.append(slice_id)

        # Load reviewer report
        report: dict[str, Any] | None = None
        if reviewer_reports_dir:
            report_path = reviewer_reports_dir / f"{slice_id}.json"
            if report_path.exists():
                try:
                    report = json.loads(report_path.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    pass
            else:
                missing_reviewer.append(slice_id)

        if report:
            score = float(report.get("utility_score", utility_threshold))
            utility_scores.append(score)
            if not report.get("coherence_ok", True):
                coherence_fails.append(slice_id)
            for issue in report.get("issues") or []:
                cat = issue.get("category", "")
                if cat in issues_by_category:
                    issues_by_category[cat] += 1

    pct_gte_threshold = (
        100 * sum(1 for s in utility_scores if s >= utility_threshold) / len(utility_scores)
        if utility_scores
        else None
    )
    avg_utility = sum(utility_scores) / len(utility_scores) if utility_scores else None

    return {
        "total_sections": total,
        "with_reviewer_report": total - len(missing_reviewer),
        "missing_reviewer_report": missing_reviewer,
        "utility_scores": utility_scores,
        "avg_utility_score": round(avg_utility, 2) if avg_utility is not None else None,
        "pct_utility_gte_threshold": round(pct_gte_threshold, 1) if pct_gte_threshold is not None else None,
        "utility_threshold": utility_threshold,
        "coherence_fails": coherence_fails,
        "degraded_sections": degraded_sections,
        "issues_by_category": issues_by_category,
    }


# ─────────────────────────────────────────────────────────────────────────────
# 4. Full run audit
# ─────────────────────────────────────────────────────────────────────────────


def generate_audit_report(
    run_dir: Path,
    *,
    ready_endpoint_ids: set[str] | None = None,
    utility_threshold: int = 6,
    utility_pass_pct: float = 0.80,
) -> dict[str, Any]:
    """Generate a full audit report for a completed run.

    Args:
        run_dir:              Path to the run output directory.
        ready_endpoint_ids:  Optional set of expected ready endpoint IDs.
        utility_threshold:   Minimum utility score to consider a section passing.
        utility_pass_pct:    Fraction of sections that must pass (default 0.80).

    Returns a structured audit report dict.
    """
    report: dict[str, Any] = {
        "run_dir": str(run_dir),
        "understanding": None,
        "slicing": None,
        "sections": None,
        "overall_health": "unknown",
        "blockers": [],
        "warnings": [],
    }

    # 1. Audit system understanding
    understanding_path = run_dir / "system_understanding.json"
    if understanding_path.exists():
        try:
            understanding = json.loads(understanding_path.read_text(encoding="utf-8"))
            findings = audit_system_understanding(understanding)
            report["understanding"] = {"findings": findings, "ok": not any(f.startswith("SCHEMA") for f in findings)}
            for f in findings:
                if f.startswith("SCHEMA"):
                    report["blockers"].append(f"Understanding: {f}")
                else:
                    report["warnings"].append(f"Understanding: {f}")
        except (json.JSONDecodeError, OSError) as exc:
            report["understanding"] = {"error": str(exc), "ok": False}
            report["blockers"].append(f"Understanding: could not read — {exc}")
    else:
        report["warnings"].append("Understanding: system_understanding.json not found")

    # 2. Audit documentation units
    units_path = run_dir / "documentation_units.json"
    if units_path.exists():
        try:
            units_doc = json.loads(units_path.read_text(encoding="utf-8"))
            findings = audit_documentation_units(units_doc, ready_endpoint_ids)
            report["slicing"] = {"findings": findings, "ok": not findings}
            for f in findings:
                if "DUPLICATE" in f or "SCHEMA" in f:
                    report["blockers"].append(f"Slicing: {f}")
                else:
                    report["warnings"].append(f"Slicing: {f}")
        except (json.JSONDecodeError, OSError) as exc:
            report["slicing"] = {"error": str(exc), "ok": False}
            report["blockers"].append(f"Slicing: could not read — {exc}")
    else:
        report["warnings"].append("Slicing: documentation_units.json not found")

    # 3. Audit written sections
    sections_dir = run_dir / "public_docs" / "sections"
    if not sections_dir.exists():
        sections_dir = run_dir / "sections"
    reviewer_dir = run_dir / "reviewer_reports"
    if sections_dir.exists():
        sections_audit = audit_written_sections(
            sections_dir,
            reviewer_dir if reviewer_dir.exists() else None,
            utility_threshold=utility_threshold,
        )
        report["sections"] = sections_audit
        pct = sections_audit.get("pct_utility_gte_threshold")
        if pct is not None and pct < utility_pass_pct * 100:
            report["warnings"].append(
                f"Sections: only {pct:.1f}% meet utility threshold "
                f"(target: {utility_pass_pct*100:.0f}%)"
            )
        if sections_audit.get("coherence_fails"):
            report["blockers"].append(
                f"Sections: {len(sections_audit['coherence_fails'])} section(s) have coherence failures"
            )
    else:
        report["warnings"].append("Sections: no sections directory found")

    # Determine overall health
    if report["blockers"]:
        report["overall_health"] = "blocked"
    elif report["warnings"]:
        report["overall_health"] = "warnings"
    else:
        report["overall_health"] = "ok"

    return report


def check_utility_threshold(
    audit_report: dict[str, Any],
    *,
    threshold_pct: float = 0.80,
) -> bool:
    """Return True if the run meets the utility threshold (>= threshold_pct of sections pass)."""
    sections = audit_report.get("sections") or {}
    pct = sections.get("pct_utility_gte_threshold")
    if pct is None:
        return False  # no data → cannot confirm passing
    return pct / 100 >= threshold_pct


# ─────────────────────────────────────────────────────────────────────────────
# Internal helpers
# ─────────────────────────────────────────────────────────────────────────────


def _all_claims(data: dict[str, Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for field in ("systems", "components", "public_surfaces", "functional_areas",
                  "flows", "data_concepts", "external_dependencies"):
        result.extend(data.get(field) or [])
    return result
