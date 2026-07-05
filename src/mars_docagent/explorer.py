"""Explorer LLM agent — strategic reading and investigation planning.

The Explorer is called in two phases:

Fase 2 — Strategic reading:
  Input:  repo_fingerprint.json
  Output: explorer_hypotheses.json
  Role:   Classify the repository, form evidence-backed hypotheses about
          the product and its components, list files to inspect next.

Fase 6a — Investigation planning:
  Input:  repo_fingerprint.json + api_inventory summary + contract matrix summary
  Output: investigation_plan.json (one entry per investigation_plan iteration)
  Role:   Propose targeted subgraph queries and file inspections to fill gaps
          in the current system understanding. Never propose arbitrary code
          execution or reading the full repository.

Constraints (enforced in prompts and validated after output):
- Every hypothesis must cite at least one evidence item.
- Strategies must belong to the allowed catalog defined in investigation.py.
- The Explorer never invents endpoints, schemas, auth, or status codes.
- Targets proposed in files_to_inspect_next and investigation targets are
  validated by Python before execution (Explorer knows this and proposes only
  plausible paths it observed in the fingerprint).
"""
from __future__ import annotations

import json
import os
import time
from typing import Any

from .structured_output import parse_contract_json, request_contract_json
from .llm_runtime import connection_kwargs
from .model_profiles import FLASH_MODEL
from .settings import env_value

# -------------------------------------------------------------------------
# Prompts
# -------------------------------------------------------------------------

_EXPLORER_HYPOTHESES_SYSTEM = """You are the Explorer for a documentation pipeline.
Your task is to analyze a repository fingerprint and produce structured hypotheses
about what kind of system is being documented.

Rules:
- Every hypothesis you state must be backed by at least one evidence item from the fingerprint.
- If you have no evidence for something, do not include it — omit the array entry entirely.
- You may not invent endpoints, schemas, auth mechanisms, or specific business behavior.
- Confidence values must reflect the strength of the evidence (0.0 = uncertain, 1.0 = certain).
- files_to_inspect_next must be paths you observed in the fingerprint, never invented paths.
- Respond with valid JSON only. No markdown, no explanation text outside the JSON.

Output schema: mars://contracts/explorer_hypotheses/1.0"""

_EXPLORER_INVESTIGATION_SYSTEM = """You are the Explorer for a documentation pipeline.
Your task is to propose a focused investigation plan to fill gaps in the current
system understanding. Each investigation must target a specific question.

Rules:
- Propose only strategies from this catalog: subgraph_query, inspect_files,
  inspect_module_boundaries, compare_modules, find_tests.
- Targets must be entity names, file paths, or endpoint IDs that appear in the
  evidence you were given. Never invent targets.
- Limit to the most valuable investigations (maximum 20 per iteration).
- Assign unique investigation_id values using the pattern inv-<slug>.
- Respond with valid JSON only. No markdown, no explanation text outside the JSON.

Output schema: mars://contracts/investigation_plan/1.0"""


# -------------------------------------------------------------------------
# Public API
# -------------------------------------------------------------------------


def run_explorer_hypotheses(
    repo_fingerprint: dict[str, Any],
    *,
    model: str | None = None,
    temperature: float = 0.1,
    max_tokens: int = 8000,
    timeout_seconds: int = 120,
) -> dict[str, Any]:
    """Fase 2: produce explorer_hypotheses.json from repo_fingerprint.json."""
    model = _resolve_model(model)
    user_prompt = (
        "Analyze this repository fingerprint and produce a JSON object "
        "matching the explorer_hypotheses schema (1.0).\n\n"
        f"Repository fingerprint:\n{json.dumps(repo_fingerprint, ensure_ascii=True)}"
    )
    result = request_contract_json(
        _call_llm,
        contract_name="explorer_hypotheses",
        system=_EXPLORER_HYPOTHESES_SYSTEM,
        user=user_prompt,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        timeout_seconds=timeout_seconds,
        deterministic_defaults={"schema_version": "1.0"},
    )
    return result


def run_explorer_investigation_plan(
    repo_fingerprint: dict[str, Any],
    api_summary: dict[str, Any],
    contract_summary: dict[str, Any],
    system_understanding: dict[str, Any] | None,
    iteration: int,
    *,
    model: str | None = None,
    temperature: float = 0.1,
    max_tokens: int = 8000,
    timeout_seconds: int = 120,
) -> dict[str, Any]:
    """Fase 6a: produce investigation_plan.json for one understanding loop iteration."""
    model = _resolve_model(model)
    understanding_section = (
        json.dumps(system_understanding, ensure_ascii=True)
        if system_understanding
        else "null (first iteration — no prior understanding)"
    )
    user_prompt = (
        f"Produce an investigation_plan JSON (1.0) for iteration {iteration}.\n\n"
        f"Repository fingerprint:\n{json.dumps(repo_fingerprint, ensure_ascii=True)}\n\n"
        f"API inventory summary (endpoint counts and domains, not full list):\n"
        f"{json.dumps(api_summary, ensure_ascii=True)}\n\n"
        f"Contract matrix summary (ready/partial/blocked counts by domain):\n"
        f"{json.dumps(contract_summary, ensure_ascii=True)}\n\n"
        f"Current system understanding:\n{understanding_section}\n\n"
        "Propose the most valuable investigations to fill the remaining gaps. "
        "Omit investigations for things already well-understood."
    )
    try:
        result = request_contract_json(
            _call_llm,
            contract_name="investigation_plan",
            system=_EXPLORER_INVESTIGATION_SYSTEM,
            user=user_prompt
            + "\n\nReturn at most 8 investigations. Keep each question under 160 characters "
            "and each investigation to at most 8 targets.",
            model=model,
            temperature=temperature,
            max_tokens=max(8000, max_tokens),
            timeout_seconds=timeout_seconds,
            deterministic_defaults={"schema_version": "1.0", "iteration": iteration},
        )
    except ValueError as exc:
        if "invalid JSON" not in str(exc):
            raise
        result = _deterministic_investigation_plan(
            repo_fingerprint,
            contract_summary,
            iteration,
        )
    # Enforce iteration matches what we requested
    result["iteration"] = iteration
    return result


def _deterministic_investigation_plan(
    repo_fingerprint: dict[str, Any],
    contract_summary: dict[str, Any],
    iteration: int,
) -> dict[str, Any]:
    modules = [
        str(value)
        for value in repo_fingerprint.get("modules", [])
        if str(value)
    ][:8]
    investigations: list[dict[str, Any]] = []
    if modules:
        investigations.append(
            {
                "investigation_id": f"inv-module-boundaries-{iteration}",
                "question": "Which public surfaces and dependencies define the main module boundaries?",
                "strategy": "inspect_module_boundaries",
                "targets": modules,
            }
        )
    return {
        "schema_version": "1.0",
        "iteration": iteration,
        "investigations": investigations,
    }


# -------------------------------------------------------------------------
# Shared LLM helpers (internal)
# -------------------------------------------------------------------------


def _resolve_model(model: str | None) -> str:
    return (
        model
        or env_value("REPO_MANAGER_EXPLORER_MODEL")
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
