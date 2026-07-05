"""Utility Gate — pre-writing LLM evaluator for Repo Manager 1.0.

Called BEFORE the Writer for each documentation unit. Decides whether the unit
has sufficient evidence to produce useful integration documentation. If the gate
returns useful=False, the unit goes to the backlog without consuming Writer tokens.

Two-stage evaluation:
1. Python pre-checks (no LLM): fast rejection for structurally empty units.
2. LLM evaluation: nuanced judgment on evidence quality and integrator value.

The gate is conservative: it only rejects a unit when the evidence is so thin
that any output would be placeholder text. Borderline cases proceed to the Writer.
"""
from __future__ import annotations

import json
import os
import time
from typing import Any

from .understanding import get_factual_claims, is_claim_factual
from .llm_runtime import connection_kwargs
from .model_profiles import FLASH_MODEL
from .settings import env_value

# ─────────────────────────────────────────────────────────────────────────────
# Prompt
# ─────────────────────────────────────────────────────────────────────────────

UTILITY_GATE_SYSTEM = """You are the Utility Gate for a documentation pipeline.
You evaluate whether a documentation unit has sufficient evidence to produce
useful integration documentation for API consumers.

A unit IS useful if:
- It has at least one ready endpoint with known auth, request/response schema,
  and at least one success status code.
- An integrator could, after reading the documentation, understand what the
  unit does, how to call it, and what to expect in return.
- The available evidence is specific enough to write accurate documentation
  that goes beyond repeating the contract table.

A unit is NOT useful if:
- It has no ready endpoints.
- All ready endpoints lack schemas, auth info, and status codes.
- The only information available would produce generic placeholder text.
- The unit's evidence_claim_ids all point to hypothesis or unknown claims,
  meaning no factual foundation exists for any prose.

Output a single JSON object:
{
  "unit_id": "<unit_id from input>",
  "useful": true | false,
  "confidence": 0.0–1.0,
  "reason": "<one or two sentences>",
  "documentation_readiness": 0.0–1.0
}

documentation_readiness reflects how complete the evidence is (not the same as
useful: a unit can be useful even at 0.5 readiness if the endpoints are clear).

Respond with valid JSON only. No markdown fences. No text outside the JSON object."""


# ─────────────────────────────────────────────────────────────────────────────
# Public API
# ─────────────────────────────────────────────────────────────────────────────


def run_utility_gate(
    unit: dict[str, Any],
    context_pack: dict[str, Any] | None = None,
    system_understanding: dict[str, Any] | None = None,
    *,
    model: str | None = None,
    temperature: float = 0.1,
    max_tokens: int = 400,
    timeout_seconds: int = 60,
) -> dict[str, Any]:
    """Evaluate whether a documentation unit is worth writing.

    Args:
        unit:                  Documentation unit from documentation_units.json.
        context_pack:          Optional Writer context pack (for endpoint detail).
        system_understanding:  Optional comprehension model (for claim quality check).
        model:                 LLM model override.

    Returns:
        dict with keys: unit_id, useful, confidence, reason, documentation_readiness,
        gate_source ("pre_check" | "llm").
    """
    unit_id = unit.get("unit_id", "<no id>")

    # Fast Python pre-check — no LLM needed for clear-cut cases
    pre = _pre_check_utility(unit, context_pack, system_understanding)
    if pre is not None:
        return {**pre, "unit_id": unit_id, "gate_source": "pre_check"}

    # LLM evaluation for borderline cases
    model = _resolve_model(model)
    user_prompt = _build_user_prompt(unit, context_pack, system_understanding)
    raw = _call_llm(
        system=UTILITY_GATE_SYSTEM,
        user=user_prompt,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        timeout_seconds=timeout_seconds,
    )
    data = _parse_json(raw)
    data["unit_id"] = unit_id
    data["gate_source"] = "llm"
    # Enforce boolean types
    data["useful"] = bool(data.get("useful", True))
    data["confidence"] = float(data.get("confidence", 0.5))
    data["documentation_readiness"] = float(data.get("documentation_readiness", 0.5))
    return data


def pre_check_utility(
    unit: dict[str, Any],
    context_pack: dict[str, Any] | None = None,
    system_understanding: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Run only the Python pre-checks. Returns a gate result or None (→ needs LLM).

    Exposed as a public function so callers can decide whether to call the LLM.
    """
    result = _pre_check_utility(unit, context_pack, system_understanding)
    if result is None:
        return None
    return {**result, "unit_id": unit.get("unit_id", "<no id>"), "gate_source": "pre_check"}


# ─────────────────────────────────────────────────────────────────────────────
# Pre-check logic (Python only — no LLM)
# ─────────────────────────────────────────────────────────────────────────────


def _pre_check_utility(
    unit: dict[str, Any],
    context_pack: dict[str, Any] | None,
    system_understanding: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Return a gate result if the unit is structurally clear-cut, else None."""

    ready_ids: list[str] = unit.get("ready_endpoint_ids") or []

    # Rule 1: no ready endpoints → not useful
    if not ready_ids:
        return {
            "useful": False,
            "confidence": 0.98,
            "reason": "Unit has no ready endpoints; nothing to document.",
            "documentation_readiness": 0.0,
        }

    # Rule 2: context pack present and all endpoints have no schema → borderline
    if context_pack:
        endpoints = context_pack.get("endpoints_ready") or []
        no_schema = [
            ep for ep in endpoints
            if not ep.get("request_schema") and not ep.get("response_schema")
            and not ep.get("status_codes")
        ]
        if len(no_schema) == len(endpoints) and len(endpoints) > 0:
            return {
                "useful": False,
                "confidence": 0.80,
                "reason": (
                    f"All {len(endpoints)} endpoint(s) lack schemas and status codes; "
                    "any documentation would be placeholder text only."
                ),
                "documentation_readiness": 0.05,
            }

    # Rule 3: all evidence_claim_ids point to non-factual claims → weak
    if system_understanding:
        claim_ids = unit.get("evidence_claim_ids") or []
        if claim_ids:
            factual = {c["claim_id"] for c in get_factual_claims(system_understanding)}
            all_non_factual = all(cid not in factual for cid in claim_ids)
            if all_non_factual and len(ready_ids) <= 1:
                return {
                    "useful": False,
                    "confidence": 0.75,
                    "reason": (
                        "All supporting claims are hypotheses or unconfirmed; "
                        "documentation would misrepresent the system state."
                    ),
                    "documentation_readiness": 0.15,
                }

    return None  # needs LLM judgment


# ─────────────────────────────────────────────────────────────────────────────
# Prompt construction
# ─────────────────────────────────────────────────────────────────────────────


def _build_user_prompt(
    unit: dict[str, Any],
    context_pack: dict[str, Any] | None,
    system_understanding: dict[str, Any] | None,
) -> str:
    lines: list[str] = [
        f"Evaluate whether unit {unit.get('unit_id', '?')!r} is worth documenting.",
        "",
        f"Unit name: {unit.get('name', '?')}",
        f"Purpose: {unit.get('purpose', '?')}",
        f"Ready endpoints: {len(unit.get('ready_endpoint_ids') or [])}",
        f"Partial endpoints: {len(unit.get('partial_endpoint_ids') or [])}",
        f"Open questions: {len(unit.get('open_questions') or [])}",
    ]

    if context_pack:
        eps = context_pack.get("endpoints_ready") or []
        lines.append(f"\nEndpoints summary ({len(eps)} ready):")
        for ep in eps[:4]:
            schemas = ", ".join(filter(None, [ep.get("request_schema"), ep.get("response_schema")]))
            lines.append(
                f"  [{ep.get('endpoint_id', '?')}] {ep.get('method', '?')} "
                f"{ep.get('absolute_path', '?')} auth={ep.get('auth', '?')} "
                f"schemas=[{schemas}] status={ep.get('status_codes', [])}"
            )
        schemas = context_pack.get("schemas") or {}
        lines.append(f"Schemas available: {len(schemas)}")

    if system_understanding:
        factual = get_factual_claims(system_understanding)
        claim_ids = set(unit.get("evidence_claim_ids") or [])
        supporting = [c for c in factual if c["claim_id"] in claim_ids]
        lines.append(f"\nFactual claims supporting this unit: {len(supporting)}")
        for c in supporting[:3]:
            lines.append(
                f"  [{c['claim_id']}] confidence={c.get('confidence', '?')} "
                f"status={c.get('status', '?')}: {c.get('statement', '')[:100]}"
            )

    lines.append(f"\nEvaluate and return the gate JSON for unit {unit.get('unit_id', '?')!r}.")
    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────────────
# Internal helpers
# ─────────────────────────────────────────────────────────────────────────────


def _resolve_model(model: str | None) -> str:
    return (
        model
        or env_value("REPO_MANAGER_UTILITY_GATE_MODEL")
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
            retriable = any(t in text for t in ("timeout", "rate limit", "429", "502", "503"))
            if retriable and attempt <= max_retries:
                time.sleep(min(8, 2**attempt))
                continue
            raise
    raise last_exc  # type: ignore[misc]


def _parse_json(raw: str) -> dict[str, Any]:
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
        if text.endswith("```"):
            text = text[: text.rfind("```")]
        text = text.strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Utility gate returned invalid JSON: {exc}\nRaw: {raw[:200]}") from exc
    if not isinstance(data, dict):
        raise ValueError("Utility gate output must be a JSON object")
    return data
