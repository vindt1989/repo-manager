"""Reviewer LLM agent — independent evaluation of Writer output.

The Reviewer receives a written Markdown section and evaluates two
independent dimensions:

1. Coherence with evidence:
   - Are all contractual claims backed by the context pack?
   - Are there endpoint paths or status codes not in the pack?
   - Is test evidence presented at a higher confidence than warranted?

2. Utility for the integrator:
   - Does the section explain WHAT the unit does beyond repeating the table?
   - Does an integrator know how to start using these endpoints?
   - Are errors explained in integrator language?
   - Does the prose add value beyond listing the contract fields?

Issue classification:
   - contractual: an assertion that contradicts or exceeds the evidence in the pack
   - functional:  a claim about behavior that goes beyond the pack but cannot be
                  verified contractually (e.g., inferred business rules)
   - editorial:   the content is correct but weak, unclear, or adds no value

Output: reviewer_report.json — validated against mars://contracts/reviewer_report/1.0

The Reviewer does NOT rewrite content. It only evaluates and classifies.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from .structured_output import parse_contract_json, request_contract_json
from .llm_runtime import connection_kwargs
from .model_profiles import FLASH_MODEL
from .settings import env_value

# -------------------------------------------------------------------------
# Prompt
# -------------------------------------------------------------------------

REVIEWER_SYSTEM = """You are the Reviewer for a documentation pipeline. You receive
a Markdown section written by the Writer and evaluate it on two independent dimensions.

Dimension 1 — Coherence with evidence:
  Is every contractual claim backed by the context pack provided?
  Contractual claims are: endpoint paths, HTTP methods, auth mechanisms, request/response
  schema fields, status codes, and test evidence quality statements.
  A coherence error means the Writer invented or misrepresented contract-level facts.

Dimension 2 — Utility for the integrator:
  Score 0–10. Score 6 or above means the section is acceptable.
  Ask: does an integrator reading this understand what the unit does, how to call it,
  what they get back, and what can go wrong? Does the prose add value beyond the table?
  A low utility score means the section is technically correct but not useful.

Issue classification:
  "contractual" — an endpoint path, method, schema field, status code, or auth value
                  that is not in the context pack, or misrepresented
  "functional"  — a behavioral claim (e.g., "this endpoint locks the account") that
                  cannot be verified from contracts but may be plausible
  "editorial"   — writing is weak, repetitive, or adds no value for the integrator

Rules:
- Set retry_needed to true if coherence_ok is false OR utility_score < 6.
- Each issue must have a unique issue_id in format issue-<slug>.
- evidence in issues should cite specific text from the section or pack.
- Respond with valid JSON only. No markdown. No text outside the JSON object.

Output schema: mars://contracts/reviewer_report/1.0"""


# -------------------------------------------------------------------------
# Public API
# -------------------------------------------------------------------------


def run_reviewer(
    unit_id: str,
    written_section: str,
    context_pack: dict[str, Any],
    *,
    system_understanding: dict[str, Any] | None = None,
    utility_threshold: int = 6,
    model: str | None = None,
    temperature: float = 0.1,
    max_tokens: int = 8000,
    timeout_seconds: int = 90,
) -> dict[str, Any]:
    """Evaluate a written section and return a reviewer_report dict.

    Args:
        unit_id:            The unit/slice ID being reviewed.
        written_section:    The full Markdown output from the Writer.
        context_pack:       The context pack used by the Writer (evidence reference).
        system_understanding: Optional comprehension model (used if available).
        utility_threshold:  Minimum utility score to avoid retry (default 6).
        model:              LLM model override.

    Returns:
        dict matching reviewer_report schema 1.0
    """
    model = _resolve_model(model)
    pack_summary = _summarize_pack(context_pack)
    understanding_section = (
        _summarize_understanding(system_understanding)
        if system_understanding
        else "Not available for this section."
    )

    user_prompt = (
        f"Review this integration documentation section for unit {unit_id!r}.\n\n"
        f"Evidence (context pack):\n{pack_summary}\n\n"
        f"System understanding context:\n{understanding_section}\n\n"
        f"Written section:\n```markdown\n{written_section}\n```\n\n"
        f"Evaluate coherence and utility (threshold: {utility_threshold}/10). "
        "Set retry_needed=true if coherence_ok=false OR utility_score < "
        f"{utility_threshold}. Return the reviewer_report JSON."
    )

    data = request_contract_json(
        _call_llm,
        contract_name="reviewer_report",
        system=REVIEWER_SYSTEM,
        user=user_prompt,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        timeout_seconds=timeout_seconds,
        deterministic_defaults={"schema_version": "1.0", "unit_id": unit_id},
    )
    # Enforce unit_id matches
    data["unit_id"] = unit_id
    # Enforce retry_needed reflects the threshold
    if not data.get("coherence_ok") or data.get("utility_score", 10) < utility_threshold:
        data["retry_needed"] = True
    return data


def save_reviewer_report(
    run_dir: Path,
    slice_id: str,
    report: dict[str, Any],
) -> Path:
    """Persist the reviewer report to run_dir/reviewer_reports/{slice_id}.json."""
    reports_dir = run_dir / "reviewer_reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    path = reports_dir / f"{slice_id}.json"
    path.write_text(json.dumps(report, indent=2, ensure_ascii=True), encoding="utf-8")
    return path


def build_retry_correction_from_report(report: dict[str, Any]) -> str:
    """Build a correction string for the Writer retry from the Reviewer report.

    For Bloque 1, this produces a structured correction listing the specific
    issues the Reviewer found. In Bloque 4 this will be extended to pass
    the exact issue context to the Writer.
    """
    issues = report.get("issues", [])
    if not issues:
        return (
            "The Reviewer flagged this section for low utility. Rewrite to add "
            "more value for an integrator: explain what the unit does, how to start "
            "using it, and what errors to expect."
        )

    contractual = [i for i in issues if i.get("category") == "contractual"]
    functional = [i for i in issues if i.get("category") == "functional"]
    editorial = [i for i in issues if i.get("category") == "editorial"]

    parts: list[str] = ["Reviewer found the following issues. Fix them in the rewrite:"]
    if contractual:
        parts.append(f"\nContractual errors (must fix — these are factual errors):")
        for issue in contractual:
            parts.append(f"  - [{issue.get('issue_id', '?')}] {issue.get('message', '')}")
    if functional:
        parts.append(f"\nFunctional issues (fix if possible — unverifiable behavioral claims):")
        for issue in functional:
            parts.append(f"  - [{issue.get('issue_id', '?')}] {issue.get('message', '')}")
    if editorial:
        parts.append(f"\nEditorial improvements needed:")
        for issue in editorial:
            parts.append(f"  - [{issue.get('issue_id', '?')}] {issue.get('message', '')}")

    return "\n".join(parts)


# -------------------------------------------------------------------------
# Internal helpers
# -------------------------------------------------------------------------


def _summarize_pack(pack: dict[str, Any]) -> str:
    """Compact representation of the context pack for the Reviewer prompt."""
    endpoints = pack.get("endpoints_ready", [])
    schemas = list(pack.get("schemas", {}).keys())
    lines = [
        f"slice_id: {pack.get('slice_id', '?')}",
        f"objective: {pack.get('objective', '?')}",
        f"endpoints_ready: {len(endpoints)}",
    ]
    for ep in endpoints[:6]:
        lines.append(
            f"  - [{ep.get('endpoint_id', '?')}] "
            f"{ep.get('method', '?')} {ep.get('absolute_path', '?')} "
            f"auth={ep.get('auth', '?')} "
            f"status={ep.get('status_codes', [])}"
        )
    if schemas:
        lines.append(f"schemas: {', '.join(schemas[:8])}")
    limitations = pack.get("limitations", [])
    if limitations:
        lines.append(f"limitations: {len(limitations)} endpoint(s) with missing evidence")
    return "\n".join(lines)


def _summarize_understanding(understanding: dict[str, Any]) -> str:
    """Brief summary of system understanding context for the Reviewer."""
    kind = understanding.get("repository_kind", "unknown")
    components = understanding.get("components", [])
    supported = [c for c in components if c.get("status") in {"observed", "supported"}]
    lines = [f"repository_kind: {kind}"]
    for c in supported[:4]:
        lines.append(f"  - {c.get('name', '?')}: {c.get('statement', '')}")
    return "\n".join(lines)


def _resolve_model(model: str | None) -> str:
    return (
        model
        or env_value("REPO_MANAGER_REVIEWER_MODEL")
        or env_value("REPO_MANAGER_WRITER_MODEL")
        or FLASH_MODEL
    )


def _call_llm(
    *,
    system: str,
    user: str,
    model: str,
    temperature: float,
    max_tokens: int,
    timeout_seconds: int,
    max_retries: int = 2,
) -> str:
    from .llm_runtime import completion_with_retry

    last_exc: Exception | None = None
    for attempt in range(1, max_retries + 2):
        try:
            response = completion_with_retry(
                model=model,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                temperature=temperature,
                max_tokens=max_tokens,
                timeout=timeout_seconds,
                **connection_kwargs(),
            )
            choices = getattr(response, "choices", None) or response.get("choices", [])
            message = getattr(choices[0], "message", None) or choices[0].get("message", {})
            content = getattr(message, "content", None) or message.get("content", "")
            if not isinstance(content, str) or not content.strip():
                raise ValueError("LLM returned empty content")
            return content
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            text = str(exc).lower()
            retriable = any(
                token in text
                for token in ("timeout", "rate limit", "429", "502", "503", "504")
            )
            if retriable and attempt <= max_retries:
                time.sleep(min(8, 2**attempt))
                continue
            raise
    raise last_exc  # type: ignore[misc]


def _parse_and_validate_json(raw: str, contract_name: str) -> dict[str, Any]:
    return parse_contract_json(raw, contract_name)
