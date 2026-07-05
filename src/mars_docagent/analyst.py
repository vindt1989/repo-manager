"""Analyst LLM agent — system understanding, readiness checkpoint, and slicing.

The Analyst is called in three phases:

Fase 6c — Understanding update:
  Input:  current system_understanding.json + new subgraph / inspection evidence
  Output: updated system_understanding.json
  Role:   Accumulate what we know about the product. Every claim must cite
          evidence. hypothesis/unknown claims are allowed but must not be
          presented as fact by downstream components.

Fase 6d — Readiness checkpoint:
  Input:  current system_understanding.json + iteration metadata
  Output: analyst_checkpoint.json
  Role:   Decide if we have enough understanding to document. Propose
          specific next actions if not ready.

Fase 7 — Functional slicing:
  Input:  system_understanding.json + endpoint_contract_matrix summary
  Output: documentation_units.json
  Role:   Group endpoints into meaningful documentation units based on
          functional cohesion, not URL prefix. partial endpoints are
          included in units but go to coverage_gaps subsections.

Constraints:
- The Analyst never invents facts not present in evidence.
- hypothesis/contradicted/unknown claims must not be cited as established.
- Slicing must cover each ready endpoint exactly once (or exclude with reason).
- Unit names must be functional, not derived from URL segments or vertical-specific
  business domain terms that would not generalize.
"""
from __future__ import annotations

import json
import os
import time
from typing import Any

from .structured_output import parse_contract_json, request_contract_json
from .llm_runtime import connection_kwargs
from .model_profiles import FLASH_MODEL
from .prompt_budget import bounded_json
from .settings import env_value
from .understanding import (
    assert_valid_understanding,
    merge_understanding,
    restore_dropped_claims,
    format_evidence_summary,
)

# -------------------------------------------------------------------------
# Prompts
# -------------------------------------------------------------------------

_ANALYST_UNDERSTANDING_SYSTEM = """You are the Analyst for a documentation pipeline.
Your task is to update the system understanding model based on new evidence.

Rules:
- Every claim you make must include at least one evidence item citing its source.
- Use status values: observed (directly extracted), supported (multiple sources),
  hypothesis (your interpretation, not yet confirmed), contradicted (evidence refutes it),
  unknown (insufficient evidence).
- Do NOT present hypothesis, contradicted, or unknown claims as established facts.
- Generate stable claim_id values using pattern claim-<slug>. Never reuse or
  silently drop existing claim_ids — if a claim is refuted, mark it contradicted.
- confidence is a float 0.0–1.0: 0.0 = no confidence, 1.0 = directly observed.
- evidence items should cite artefact paths and identifiers, not vague descriptions.
- Respond with valid JSON only. No markdown, no explanation text outside the JSON.

Output schema: mars://contracts/system_understanding/1.0"""

_ANALYST_CHECKPOINT_SYSTEM = """You are the Analyst for a documentation pipeline.
Your task is to evaluate whether the current system understanding is sufficient
to write useful integration documentation.

Rules:
- documentation_readiness is a float 0.0–1.0 measuring how complete your understanding is.
  0.65 is the default threshold for proceeding to documentation.
- If deciding "continue_analysis", propose specific next_actions with concrete targets.
- next_actions must use strategies: subgraph_query, inspect_files,
  inspect_module_boundaries, compare_modules, find_tests.
- targets in next_actions must be entity names visible in the current understanding
  or inventory — never invented identifiers.
- reasons must explain concretely what is missing or uncertain.
- Respond with valid JSON only. No markdown, no explanation text outside the JSON.

Output schema: mars://contracts/analyst_checkpoint/1.0"""

_ANALYST_SLICING_SYSTEM = """You are the Analyst for a documentation pipeline.
Your task is to group API endpoints into documentation units based on functional
cohesion. A documentation unit is a group of endpoints that serve a common
purpose for an API integrator.

Rules:
- Group by functional cohesion: shared controllers, schemas, flows, or business purpose.
  Do NOT group by URL prefix or domain name alone.
- Use names that describe WHAT the unit does for an integrator, not internal class names.
- Each ready endpoint_id must appear in exactly one unit (no duplicates, no omissions
  without a documented reason in open_questions).
- partial endpoint_ids may appear in a unit alongside ready ones — they will be
  documented in a coverage_gaps subsection, not as complete contracts.
- evidence_claim_ids must cite at least one claim_id from the provided
  system_understanding. Do not invent claim IDs.
- unit_id follows pattern unit-<slug>.
- readiness values: ready (has ready endpoints), partial (only partial endpoints),
  blocked (no publishable endpoints).
- Respond with valid JSON only. No markdown, no explanation text outside the JSON.

Output schema: mars://contracts/documentation_units/1.0"""

# Complete / end-to-end slicing. Audience: a developer joining the team who needs to
# understand how the application works. Units are grouped around end-to-end functional
# flows rather than integrator-facing API capabilities. Same output schema and the same
# coverage rules (each ready endpoint covered exactly once) so validation is unchanged.
_ANALYST_SLICING_SYSTEM_COMPLETE = """You are the Analyst for a documentation pipeline.
Your task is to group API endpoints into documentation units that explain how the
application works end-to-end, for a developer joining the team (not an external integrator).

Rules:
- Group by end-to-end functional flow / use case: the operations that participate in the
  same business capability or system behaviour, including how they connect across components.
  Do NOT group by URL prefix or domain name alone.
- Prefer SEVERAL focused units (one per distinct end-to-end flow or capability) over one
  large catch-all unit. When the surface has clearly separable flows (e.g. authentication,
  each distinct creation/confirmation flow, status/queries, reporting), give each its own
  unit so the guide explains them section by section. A single unit is only appropriate for
  a genuinely small or tightly-coupled surface.
- Use names that describe WHAT part of the system the unit explains and the capability it
  covers, oriented to understanding the application, not external API class names.
- Each ready endpoint_id must appear in exactly one unit (no duplicates, no omissions
  without a documented reason in open_questions).
- partial endpoint_ids may appear in a unit alongside ready ones — they will be
  documented in a coverage_gaps subsection, not as complete contracts.
- evidence_claim_ids must cite at least one claim_id from the provided
  system_understanding. Do not invent claim IDs.
- unit_id follows pattern unit-<slug>.
- readiness values: ready (has ready endpoints), partial (only partial endpoints),
  blocked (no publishable endpoints).
- Respond with valid JSON only. No markdown, no explanation text outside the JSON.

Output schema: mars://contracts/documentation_units/1.0"""


def _slicing_system_prompt(documentation_type: str) -> str:
    return (
        _ANALYST_SLICING_SYSTEM_COMPLETE
        if documentation_type == "complete"
        else _ANALYST_SLICING_SYSTEM
    )


# -------------------------------------------------------------------------
# Public API
# -------------------------------------------------------------------------


def run_analyst_update_understanding(
    current_understanding: dict[str, Any] | None,
    new_evidence: dict[str, Any],
    iteration: int,
    *,
    model: str | None = None,
    temperature: float = 0.1,
    max_tokens: int = 16000,
    timeout_seconds: int = 180,
) -> dict[str, Any]:
    """Fase 6c: update system_understanding.json with new evidence from one iteration."""
    model = _resolve_model(model)
    prior_section = (
        bounded_json(current_understanding, max_chars=10000)
        if current_understanding
        else "null (first iteration)"
    )
    prior_summary = (
        format_evidence_summary(current_understanding)
        if current_understanding
        else "No prior understanding."
    )
    user_prompt = (
        f"Update the system_understanding JSON for iteration {iteration}.\n\n"
        f"Prior understanding summary:\n{prior_summary}\n\n"
        f"Full prior understanding (preserve all claim_ids):\n{prior_section}\n\n"
        f"New evidence from this iteration:\n{bounded_json(new_evidence, max_chars=12000)}\n\n"
        "Return the complete updated system_understanding object. "
        "Do not drop existing claim_ids — mark contradicted ones as contradicted."
    )
    data = request_contract_json(
        _call_llm,
        contract_name="system_understanding",
        system=_ANALYST_UNDERSTANDING_SYSTEM,
        user=user_prompt,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        timeout_seconds=timeout_seconds,
        deterministic_defaults={"schema_version": "1.0"},
    )
    # Auto-heal LLM omissions (common at scale), then enforce the strict guard.
    data = restore_dropped_claims(current_understanding, data)
    updated = merge_understanding(current_understanding, data)
    return updated


def run_analyst_checkpoint(
    system_understanding: dict[str, Any],
    iteration: int,
    max_iterations: int,
    *,
    readiness_threshold: float = 0.65,
    model: str | None = None,
    temperature: float = 0.1,
    max_tokens: int = 8000,
    timeout_seconds: int = 90,
) -> dict[str, Any]:
    """Fase 6d: decide whether to continue the understanding loop or proceed."""
    model = _resolve_model(model)
    summary = format_evidence_summary(system_understanding)
    remaining = max_iterations - iteration
    user_prompt = (
        f"Evaluate readiness checkpoint for iteration {iteration} of {max_iterations}.\n"
        f"Remaining iterations available: {remaining}.\n"
        f"Default readiness threshold to proceed: {readiness_threshold}.\n\n"
        f"Current understanding summary:\n{summary}\n\n"
        f"Full understanding:\n{bounded_json(system_understanding, max_chars=12000)}\n\n"
        "Produce the analyst_checkpoint JSON. If not ready and iterations remain, "
        "propose specific next_actions. If at max iterations, set decision to max_iterations."
    )
    data = request_contract_json(
        _call_llm,
        contract_name="analyst_checkpoint",
        system=_ANALYST_CHECKPOINT_SYSTEM,
        user=user_prompt,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        timeout_seconds=timeout_seconds,
        deterministic_defaults={"schema_version": "1.0", "iteration": iteration},
    )
    # Enforce iteration field matches the loop state
    data["iteration"] = iteration
    # If we've hit the max, override the decision
    if iteration >= max_iterations and data.get("decision") == "continue_analysis":
        data["decision"] = "max_iterations"
        data["next_actions"] = []
    return data


def run_analyst_slicing(
    system_understanding: dict[str, Any],
    contract_matrix_summary: dict[str, Any],
    *,
    documentation_type: str = "integration",
    model: str | None = None,
    temperature: float = 0.1,
    max_tokens: int = 16000,
    timeout_seconds: int = 180,
) -> dict[str, Any]:
    """Fase 7: produce documentation_units.json — functional grouping of endpoints."""
    model = _resolve_model(model)
    assert_valid_understanding(system_understanding)
    summary = format_evidence_summary(system_understanding)
    if documentation_type == "complete":
        grouping_instruction = (
            "Group ready endpoints into MULTIPLE units by end-to-end functional flow so a new "
            "team member can understand how the application works section by section. Create a "
            "separate unit per distinct flow/capability (e.g. authentication, each distinct "
            "creation/confirmation flow, status/queries, reporting) rather than one big unit. "
            "Include partial endpoints in the same unit as related ready ones. Each ready "
            "endpoint_id must appear in exactly one unit."
        )
    else:
        grouping_instruction = (
            "Group ready endpoints into units by functional cohesion. Include partial "
            "endpoints in the same unit as related ready ones. Each ready endpoint_id "
            "must appear in exactly one unit."
        )
    user_prompt = (
        "Produce the documentation_units JSON grouping endpoints into meaningful units.\n\n"
        f"System understanding summary:\n{summary}\n\n"
        f"Full system understanding:\n{bounded_json(system_understanding, max_chars=60000)}\n\n"
        f"Contract matrix summary (ready/partial/blocked counts and endpoint_ids):\n"
        f"{bounded_json(contract_matrix_summary, max_chars=40000)}\n\n"
        f"{grouping_instruction}"
    )
    data = request_contract_json(
        _call_llm,
        contract_name="documentation_units",
        system=_slicing_system_prompt(documentation_type),
        user=user_prompt,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        timeout_seconds=timeout_seconds,
        deterministic_defaults={"schema_version": "1.0"},
    )
    _validate_slicing(data, contract_matrix_summary)
    return data


# -------------------------------------------------------------------------
# Slicing validation
# -------------------------------------------------------------------------


def _validate_slicing(
    units_doc: dict[str, Any],
    contract_matrix_summary: dict[str, Any],
) -> None:
    """Raise ValueError if slicing has duplicate or missing ready endpoint IDs."""
    all_ready_ids: set[str] = set(contract_matrix_summary.get("ready_endpoint_ids", []))
    seen_ready: set[str] = set()
    errors: list[str] = []

    for unit in units_doc.get("units", []):
        uid = unit.get("unit_id", "<no id>")
        for eid in unit.get("ready_endpoint_ids", []):
            if eid in seen_ready:
                errors.append(f"endpoint {eid!r} appears in multiple units (at {uid!r})")
            seen_ready.add(eid)

    if all_ready_ids:
        missing = all_ready_ids - seen_ready
        if missing:
            errors.append(
                f"{len(missing)} ready endpoint(s) not assigned to any unit: "
                + ", ".join(sorted(missing)[:10])
                + ("..." if len(missing) > 10 else "")
            )

    if errors:
        raise ValueError(
            "Slicing validation failed:\n" + "\n".join(f"  - {e}" for e in errors)
        )


# -------------------------------------------------------------------------
# Shared LLM helpers (internal — same pattern as explorer.py)
# -------------------------------------------------------------------------


def _resolve_model(model: str | None) -> str:
    return (
        model
        or env_value("REPO_MANAGER_ANALYST_MODEL")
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
