from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from .model_profiles import FLASH_MODEL
from .settings import env_value


COMPLETION_MARKER = "<!-- MARS_COMPLETE -->"
FUNCTIONAL_SUMMARY_MARKER = "<!-- FUNCTIONAL_SUMMARY -->"
INTEGRATION_GUIDANCE_MARKER = "<!-- INTEGRATION_GUIDANCE -->"
KNOWN_GAPS_MARKER = "<!-- KNOWN_GAPS -->"
# Legacy markers kept so older traces still parse.
CONTRACTUAL_CONTENT_MARKER = "<!-- CONTRACTUAL_CONTENT -->"
COVERAGE_GAPS_MARKER = "<!-- COVERAGE_GAPS -->"

SYSTEM_PROMPT = """Escribís el entendimiento funcional de una guía de integración de una API pública.

Idioma: **español rioplatense** (voseo: "configurá", "tené en cuenta", "usá"). Tono profesional,
claro, dinámico y técnico. Nada de relleno ni marketing.

El contrato fáctico — tablas de endpoints, rutas, métodos, esquemas, códigos de estado, auth y
ejemplos — lo renderiza el sistema de forma DETERMINÍSTICA. NO reproduzcas tablas, NO listes
endpoint_ids, y NO repitas cada método/ruta. Referite a los recursos y operaciones por su nombre
(por ejemplo, "crear un pago", "la operación de previsualización de QR").

Escribí solo prosa fundamentada que explique CÓMO integrar, usando únicamente la evidencia provista.
Explicá qué hace cada operación cuando la evidencia lo respalde. Nunca inventes endpoints, esquemas,
auth, estados, errores, permisos, ejemplos ni comportamiento.

Usá exactamente estos marcadores de comentario HTML, en este orden:
<!-- FUNCTIONAL_SUMMARY -->
(2 a 4 oraciones: qué hace esta unidad de la API para un integrador y qué capacidad de negocio cubre.)

<!-- INTEGRATION_GUIDANCE -->
(Solo prosa. Cubrí, cuando la evidencia lo respalde: cuándo usar estas operaciones; prerequisitos
(autenticación, tenant, headers requeridos); el flujo de integración como una narrativa ordenada
(secuencia, precondiciones, cambios de estado, efectos); qué hace cada operación; y errores y
recuperación (qué puede fallar y cómo debería reaccionar el integrador). PODÉS referenciar una ruta
en línea cuando ayude a la narrativa, pero nunca pegues la tabla de contrato completa.)

<!-- KNOWN_GAPS -->
(Si partial_endpoints no está vacío, indicá brevemente qué evidencia falta. Si no, omitilo.)

<!-- MARS_COMPLETE -->

Devolvé solo Markdown. No agregues explicaciones fuera de los marcadores de sección."""


# Complete / end-to-end variant. Audience: a developer **joining the team** who needs
# to understand how the application works, not an external integrator. Same section
# markers as the integration prompt so all downstream parsing, validation and the
# Reviewer keep working unchanged — only the framing and audience change. Grounding is
# identical: prose must stay on the validated evidence and never invent behaviour.
COMPLETE_SYSTEM_PROMPT = """Escribís la explicación funcional end-to-end de una parte de la aplicación,
para una persona desarrolladora que **se suma al equipo** y necesita entender cómo funciona el sistema
(no para un integrador externo).

Idioma: **español rioplatense** (voseo: "configurá", "tené en cuenta", "usá"). Tono profesional,
claro, dinámico y técnico. Nada de relleno ni marketing.

El contrato fáctico — tablas de endpoints, rutas, métodos, esquemas, códigos de estado, auth y
ejemplos — lo renderiza el sistema de forma DETERMINÍSTICA. NO reproduzcas tablas, NO listes
endpoint_ids, y NO repitas cada método/ruta. Referite a las operaciones y componentes por su nombre.

Escribí solo prosa fundamentada que explique CÓMO funciona esta parte del sistema de punta a punta:
qué resuelve, cómo se conectan las piezas, el recorrido de una operación a través de los componentes,
y qué efectos produce. Usá únicamente la evidencia provista. Nunca inventes endpoints, esquemas, auth,
estados, errores, permisos, ejemplos, componentes ni comportamiento que no esté respaldado.

Usá exactamente estos marcadores de comentario HTML, en este orden:
<!-- FUNCTIONAL_SUMMARY -->
(2 a 4 oraciones: qué capacidad cubre esta parte del sistema y qué problema de negocio resuelve.)

<!-- INTEGRATION_GUIDANCE -->
(Solo prosa. Explicá, cuando la evidencia lo respalde: qué hace esta parte del sistema y por qué
existe; el recorrido funcional de punta a punta como una narrativa ordenada (qué dispara el flujo,
qué componentes participan, en qué orden, qué cambios de estado y efectos produce); cómo se relaciona
con otras partes del sistema; y qué puede fallar y cómo se maneja. PODÉS referenciar una ruta o un
componente en línea cuando ayude a la narrativa, pero nunca pegues la tabla de contrato completa.)

<!-- KNOWN_GAPS -->
(Si partial_endpoints no está vacío, indicá brevemente qué evidencia falta. Si no, omitilo.)

<!-- MARS_COMPLETE -->

Devolvé solo Markdown. No agregues explicaciones fuera de los marcadores de sección."""


def _system_prompt(documentation_type: str) -> str:
    """Pick the writer system prompt for the requested documentation type."""
    return COMPLETE_SYSTEM_PROMPT if documentation_type == "complete" else SYSTEM_PROMPT


@dataclass(frozen=True)
class SliceWriteResult:
    slice_id: str
    status: str
    section_path: str | None = None
    usage: dict[str, int] | None = None
    error: str | None = None


def write_slices_with_llm(
    run_dir: Path,
    *,
    slice_ids: list[str] | None = None,
    limit: int | None = None,
    model: str | None = None,
    temperature: float = 0.2,
    max_tokens: int = 16000,
    timeout_seconds: int = 180,
    writing_instructions: str = "",
    documentation_type: str = "integration",
    event_callback: Callable[[dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
    max_retries: int = 1,
    max_total_tokens: int = 500000,
    max_calls: int = 150,
    enable_reviewer: bool = True,
    utility_threshold: int = 6,
) -> dict[str, Any]:
    _load_env_files(run_dir)
    model = model or env_value("REPO_MANAGER_WRITER_MODEL") or os.getenv("DOCAGENT_DOCUMENTADOR_MODEL") or FLASH_MODEL
    packs = _select_packs(run_dir, slice_ids=slice_ids, limit=limit)
    sections_dir = run_dir / "public_docs" / "sections"
    sections_dir.mkdir(parents=True, exist_ok=True)
    trace_dir = run_dir / "llm_traces"
    trace_dir.mkdir(parents=True, exist_ok=True)
    claims_dir = run_dir / "llm_claims"
    claims_dir.mkdir(parents=True, exist_ok=True)

    results: list[SliceWriteResult] = []
    queue: list[dict[str, Any]] = [json.loads(path.read_text(encoding="utf-8")) for path in packs]
    cancelled = False
    stopped_by_guard = False
    stop_reason: str | None = None
    processed = 0
    run_usage, call_count = _existing_llm_spend(trace_dir)
    while queue:
        if cancel_event and cancel_event.is_set():
            cancelled = True
            break
        pack = queue.pop(0)
        # Enrich pack with partial endpoint info for COVERAGE_GAPS section
        if "partial_endpoints" not in pack:
            pack = dict(pack)
            pack["partial_endpoints"] = _load_partial_endpoints_for_pack(run_dir, pack)
        slice_id = str(pack["slice_id"])
        processed += 1
        if event_callback:
            event_callback({"type": "slice_started", "slice_id": slice_id, "index": processed, "total": processed + len(queue)})
        usage_total: dict[str, int] = {}
        attempts: list[dict[str, Any]] = []
        correction = ""
        current_timeout = timeout_seconds
        current_max_tokens = _output_limit_for_pack(pack, max_tokens)
        final_error: str | None = None
        split_children: list[dict[str, Any]] = []
        for attempt in range(1, max_retries + 2):
            if cancel_event and cancel_event.is_set():
                cancelled = True
                break
            if event_callback:
                event_callback({"type": "slice_attempt", "slice_id": slice_id, "attempt": attempt, "max_attempts": max_retries + 1, "adjustment": correction})
            estimated_call_tokens = _estimate_prompt_tokens(pack, writing_instructions, correction) + current_max_tokens
            calls_exhausted = call_count >= max_calls
            tokens_exhausted = run_usage.get("total_tokens", 0) + estimated_call_tokens > max_total_tokens
            if calls_exhausted or tokens_exhausted:
                stopped_by_guard = True
                stop_reason = "call_budget" if calls_exhausted else "token_budget"
                queue.insert(0, pack)
                if event_callback:
                    event_callback(
                        {
                            "type": "llm_budget_stopped",
                            "slice_id": slice_id,
                            "calls": call_count,
                            "call_budget": max_calls,
                            "tokens_used": run_usage.get("total_tokens", 0),
                            "token_budget": max_total_tokens,
                            "reason": stop_reason,
                        }
                    )
                break
            try:
                call_count += 1
                call_result = _call_litellm(
                    model=model,
                    pack=pack,
                    temperature=temperature,
                    max_tokens=current_max_tokens,
                    timeout_seconds=current_timeout,
                    writing_instructions="\n".join(value for value in (writing_instructions, correction) if value),
                    documentation_type=documentation_type,
                )
                raw_content, usage, finish_reason = _normalize_call_result(call_result)
                _merge_usage(usage_total, usage)
                _merge_usage(run_usage, usage)
                content, complete = _extract_markdown(raw_content)
                truncated = not complete or str(finish_reason or "").lower() == "length"
                if truncated:
                    attempts.append(
                        {
                            "attempt": attempt,
                            "status": "truncated",
                            "finish_reason": finish_reason,
                            "output_limit": current_max_tokens,
                            "timeout_seconds": current_timeout,
                            "usage": usage or {},
                        }
                    )
                    if len(pack.get("endpoints_ready", [])) > 1:
                        split_children = _split_pack(pack)
                        _persist_runtime_packs(run_dir, split_children)
                        _mark_slice_superseded(run_dir, slice_id, [str(item["slice_id"]) for item in split_children])
                        _write_trace(
                            trace_dir,
                            slice_id,
                            model,
                            pack,
                            usage_total,
                            {"ok": False, "errors": [{"type": "output_truncated", "value": finish_reason or "completion marker missing"}]},
                            status="split",
                            attempts=attempts,
                        )
                        if event_callback:
                            event_callback(
                                {
                                    "type": "slice_split",
                                    "slice_id": slice_id,
                                    "reason": "output_truncated",
                                    "children": [item["slice_id"] for item in split_children],
                                    "usage": usage_total,
                                }
                            )
                        break
                    if attempt <= max_retries:
                        correction = (
                            "The previous single-endpoint response was truncated. Rewrite it under 700 words. "
                            "Keep only contract-critical integration details, omit repeated field descriptions, "
                            f"and end with {COMPLETION_MARKER}."
                        )
                        current_max_tokens = max_tokens
                        if event_callback:
                            event_callback(
                                {
                                    "type": "slice_retry_adjusted",
                                    "slice_id": slice_id,
                                    "attempt": attempt + 1,
                                    "reason": "output_truncated",
                                    "adjustment": correction,
                                }
                            )
                        continue
                    final_error = "output truncated for a single-endpoint pack"
                    break
                if documentation_type == "complete":
                    # Complete flow: keep internal content, surface uncertain bits as
                    # human-review flags instead of hard-failing the section.
                    from mars_docagent.complete_flow import validate_complete_section

                    validation = validate_complete_section(content, pack)
                else:
                    validation = validate_llm_section(content, pack)
                    functional_findings = _validate_functional_claims(run_dir, content)
                    if functional_findings:
                        validation["errors"].extend(
                            {
                                "type": "unsupported_functional_claim",
                                "value": finding,
                            }
                            for finding in functional_findings
                        )
                        validation["ok"] = False
                attempts.append({"attempt": attempt, "status": "validated" if validation["ok"] else "validation_failed", "finish_reason": finish_reason, "output_limit": current_max_tokens, "timeout_seconds": current_timeout, "validation": validation, "usage": usage or {}})
                if validation["ok"]:
                    # Run Reviewer if enabled and budget permits
                    reviewer_report: dict[str, Any] | None = None
                    structured_v22 = all(
                        marker in content
                        for marker in (
                            FUNCTIONAL_SUMMARY_MARKER,
                            CONTRACTUAL_CONTENT_MARKER,
                            COVERAGE_GAPS_MARKER,
                        )
                    )
                    if enable_reviewer and structured_v22 and call_count < max_calls:
                        try:
                            call_count += 1
                            reviewer_report = _run_reviewer_for_slice(
                                run_dir=run_dir,
                                slice_id=slice_id,
                                content=content,
                                pack=pack,
                                model=model,
                                utility_threshold=utility_threshold,
                                timeout_seconds=current_timeout,
                            )
                            _merge_usage(usage_total, reviewer_report.pop("_usage", None) or {})
                            _merge_usage(run_usage, reviewer_report.get("_usage") or {})
                            reviewer_report = _reconcile_reviewer_authority(
                                reviewer_report,
                                deterministic_validation=validation,
                                utility_threshold=utility_threshold,
                            )
                        except Exception as reviewer_exc:  # noqa: BLE001
                            reviewer_report = None
                            if event_callback:
                                event_callback({"type": "reviewer_error", "slice_id": slice_id, "error": str(reviewer_exc)})

                    # If Reviewer wants a retry and we have attempts left, retry with correction
                    if reviewer_report and reviewer_report.get("retry_needed") and attempt <= max_retries:
                        from mars_docagent.reviewer import build_retry_correction_from_report
                        correction = build_retry_correction_from_report(reviewer_report)
                        if event_callback:
                            event_callback({"type": "slice_retry_adjusted", "slice_id": slice_id, "attempt": attempt + 1, "reason": "reviewer", "adjustment": correction})
                        continue

                    # Determine final acceptance status
                    if reviewer_report and not reviewer_report.get("coherence_ok", True):
                        # Incoherent after retry exhausted — fail the section
                        final_error = "reviewer: coherence_ok=false after retry exhausted"
                        _write_trace(trace_dir, slice_id, model, pack, usage_total, {"ok": False, "errors": [{"type": "reviewer_coherence_fail", "value": final_error}]}, status="failed", attempts=attempts)
                        results.append(SliceWriteResult(slice_id=slice_id, status="failed", usage=usage_total or None, error=final_error))
                        _update_slice_state(run_dir, [results[-1]], pending=[str(item["slice_id"]) for item in queue])
                        if event_callback:
                            event_callback({"type": "slice_failed", "slice_id": slice_id, "index": processed, "total": processed + len(queue), "attempts": len(attempts), "error": final_error, "usage": usage_total})
                        break

                    # Accept the section (completed or degraded)
                    utility_score = (reviewer_report or {}).get("utility_score", 10)
                    section_status = "completed" if utility_score >= utility_threshold else "degraded"
                    claims = _claims_from_pack(pack)
                    section_path = sections_dir / f"{slice_id}.md"
                    section_content = content.rstrip()
                    if section_status == "degraded":
                        section_content = f"<!-- DEGRADED: utility_score={utility_score}/{utility_threshold} -->\n" + section_content
                    section_path.write_text(section_content + "\n", encoding="utf-8")
                    (claims_dir / f"{slice_id}.json").write_text(json.dumps({"claims": claims}, indent=2, ensure_ascii=True), encoding="utf-8")
                    if reviewer_report:
                        _write_reviewer_report(run_dir, slice_id, reviewer_report)
                    _write_trace(trace_dir, slice_id, model, pack, usage_total, validation, status=section_status, attempts=attempts)
                    results.append(SliceWriteResult(slice_id=slice_id, status=section_status, section_path=str(section_path), usage=usage_total))
                    _update_slice_state(run_dir, [results[-1]], pending=[str(item["slice_id"]) for item in queue])
                    if event_callback:
                        event_callback({"type": "slice_completed", "slice_id": slice_id, "index": processed, "total": processed + len(queue), "attempt": attempt, "status": section_status, "utility_score": utility_score, "usage": usage_total})
                    break
                final_error = json.dumps(validation["errors"], ensure_ascii=True)
                if attempt <= max_retries and _retryable_validation(validation):
                    correction = _validation_correction(validation, pack)
                    if event_callback:
                        event_callback({"type": "slice_retry_adjusted", "slice_id": slice_id, "attempt": attempt + 1, "reason": "validation", "adjustment": correction})
                    continue
            except Exception as exc:  # noqa: BLE001 - classify provider failures per slice
                import traceback as _tb

                category = _provider_error_category(exc)
                tb_tail = "".join(_tb.format_exception(type(exc), exc, exc.__traceback__))[-600:]
                attempts.append({"attempt": attempt, "status": "provider_failed", "category": category, "output_limit": current_max_tokens, "timeout_seconds": current_timeout, "error": str(exc), "traceback": tb_tail})
                final_error = str(exc)
                if category == "payload_too_large" and len(pack.get("endpoints_ready", [])) > 1:
                    split_children = _split_pack(pack)
                    _persist_runtime_packs(run_dir, split_children)
                    _mark_slice_superseded(run_dir, slice_id, [str(item["slice_id"]) for item in split_children])
                    _write_trace(
                        trace_dir,
                        slice_id,
                        model,
                        pack,
                        usage_total,
                        {"ok": False, "errors": [{"type": category, "value": str(exc)}]},
                        status="split",
                        attempts=attempts,
                    )
                    if event_callback:
                        event_callback({"type": "slice_split", "slice_id": slice_id, "reason": category, "children": [item["slice_id"] for item in split_children]})
                    break
                if attempt <= max_retries and category in {"timeout", "disconnect", "rate_limit", "transient"}:
                    if category == "timeout":
                        current_timeout = min(900, max(current_timeout + 60, int(current_timeout * 1.5)))
                    correction = f"Retry after provider {category}. Keep the response concise and within {current_max_tokens} output tokens."
                    if event_callback:
                        event_callback({"type": "slice_retry_adjusted", "slice_id": slice_id, "attempt": attempt + 1, "reason": category, "timeout_seconds": current_timeout})
                    time.sleep(min(8, 2**attempt))
                    continue
            if split_children:
                break
            _remove_stale_section(sections_dir, slice_id)
            failed_validation = attempts[-1].get("validation") or {"ok": False, "errors": [{"type": "provider_error", "value": final_error or "unknown"}]}
            _write_trace(trace_dir, slice_id, model, pack, usage_total, failed_validation, status="failed", attempts=attempts)
            results.append(SliceWriteResult(slice_id=slice_id, status="failed", usage=usage_total or None, error=final_error))
            _update_slice_state(run_dir, [results[-1]], pending=[str(item["slice_id"]) for item in queue])
            if event_callback:
                event_callback({"type": "slice_failed", "slice_id": slice_id, "index": processed, "total": processed + len(queue), "attempts": len(attempts), "error": final_error, "usage": usage_total})
            break
        if split_children:
            queue = split_children + queue
            continue
        if stopped_by_guard:
            break
        if results and results[-1].slice_id == slice_id:
            if _failure_guard_triggered(results):
                stopped_by_guard = True
                stop_reason = "quality_guard"
                if event_callback:
                    event_callback(
                        {
                            "type": "llm_quality_stopped",
                            "processed": len(results),
                            "failed": len([item for item in results if item.status == "failed"]),
                        }
                    )
                break
            continue
        if cancel_event and cancel_event.is_set():
            cancelled = True
            break
        if final_error:
            _remove_stale_section(sections_dir, slice_id)
            results.append(SliceWriteResult(slice_id=slice_id, status="failed", usage=usage_total or None, error=final_error))
            _update_slice_state(run_dir, [results[-1]], pending=[str(item["slice_id"]) for item in queue])
        if _failure_guard_triggered(results):
            stopped_by_guard = True
            stop_reason = "quality_guard"
            if event_callback:
                event_callback(
                    {
                        "type": "llm_quality_stopped",
                        "processed": len(results),
                        "failed": len([item for item in results if item.status == "failed"]),
                    }
                )
            break

    pending = [str(item["slice_id"]) for item in queue]
    _update_slice_state(run_dir, results, pending=pending)
    _write_llm_section_index(run_dir)
    report = {
        "model": model,
        "total": len(results),
        "completed": [item.slice_id for item in results if item.status == "completed"],
        "failed": [{"slice_id": item.slice_id, "error": item.error} for item in results if item.status == "failed"],
        "pending": pending,
        "cancelled": cancelled,
        "stopped_by_guard": stopped_by_guard,
        "stop_reason": stop_reason,
        "calls": call_count,
        "usage": run_usage,
        "token_budget": max_total_tokens,
        "results": [item.__dict__ for item in results],
    }
    (run_dir / "llm_write_report.json").write_text(json.dumps(report, indent=2, ensure_ascii=True), encoding="utf-8")
    return report


def _write_llm_section_index(run_dir: Path) -> None:
    trace_dir = run_dir / "llm_traces"
    completed: list[str] = []
    for path in sorted(trace_dir.glob("*.json")):
        try:
            trace = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        if trace.get("status") == "completed" and (run_dir / "public_docs" / "sections" / f"{path.stem}.md").exists():
            completed.append(path.stem)
    lines = ["# Validated LLM Sections", "", "Only slices that passed deterministic text and claims validation are listed.", ""]
    lines.extend(f"- [{slice_id}](sections/{slice_id}.md)" for slice_id in completed)
    (run_dir / "public_docs" / "llm-sections.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    portal_path = run_dir / "public_docs" / "index.html"
    if not portal_path.exists():
        return
    portal = portal_path.read_text(encoding="utf-8")
    start = "<!-- LLM_SECTIONS_START -->"
    end = "<!-- LLM_SECTIONS_END -->"
    block = start + "\n<h2>Validated LLM Sections</h2>\n<ul>" + "".join(
        f'<li><a href="sections/{slice_id}.md">{slice_id}</a></li>' for slice_id in completed
    ) + "</ul>\n" + end
    if start in portal and end in portal:
        portal = portal[: portal.index(start)] + block + portal[portal.index(end) + len(end) :]
    else:
        portal = portal.replace("</main>", block + "\n</main>")
    portal_path.write_text(portal, encoding="utf-8")


def _canonical_known_path(path: str, allowed_paths: set[str]) -> str | None:
    """Return the real path this token refers to, tolerating a dropped closing
    brace on a path variable (a common LLM typo). Only resolves to paths that
    actually exist — it never accepts an invented endpoint.
    """
    if path in allowed_paths:
        return path
    unclosed = path.count("{") - path.count("}")
    if unclosed > 0:
        repaired = path + ("}" * unclosed)
        if repaired in allowed_paths:
            return repaired
    return None


def validate_llm_section(content: str, pack: dict[str, Any]) -> dict[str, Any]:
    """Validate Writer prose for hallucination, not for fact reproduction.

    The contract tables are rendered deterministically, so the writer is no longer
    required to cite endpoint_ids or restate the table. We only ensure the prose
    does not assert an HTTP path/status that is not part of the contract, and that
    it does not leak non-public status. Path-variable brace typos are tolerated.
    """
    sections = extract_sections(content)
    endpoints = pack.get("endpoints_ready") or []
    allowed_paths = {str(item["absolute_path"]) for item in endpoints}
    allowed_status = {str(code) for item in endpoints for code in item.get("status_codes", [])}
    errors: list[dict[str, str]] = []

    # Check the factual prose (summary + guidance + any legacy contractual text).
    # The gaps section legitimately names non-ready (partial) endpoints, so it is
    # excluded from the hallucination check.
    checkable = "\n".join(
        sections.get(key, "")
        for key in ("functional_summary", "integration_guidance", "contractual_content")
    )

    # The path char class includes ':' so AIP-style custom methods
    # (e.g. /v1/payments/{id}:confirmPayment) are captured whole and matched
    # against the contract, instead of being truncated at the colon and
    # flagged as an invented path. A trailing colon used as prose punctuation
    # is stripped below by rstrip(".,;:").
    for raw_path in sorted(set(re.findall(r"(?<![A-Za-z0-9_])/(?:api|v[0-9])/[-A-Za-z0-9_{}.:/]*", checkable))):
        path = raw_path.rstrip(".,;:")
        if _canonical_known_path(path, allowed_paths) is None:
            errors.append({"type": "unknown_path", "value": path})

    for status in sorted(_mentioned_status_codes(checkable)):
        if status not in allowed_status:
            errors.append({"type": "unknown_status", "value": status})

    if any(token in content for token in ("internal_only", "internal-only", "publish_status: partial", "publish_status: blocked")):
        errors.append({"type": "non_public_status_leak", "value": "non-ready status mentioned"})
    return {"ok": not errors, "errors": errors}


def validate_llm_output(content: str, claims: list[dict[str, Any]], pack: dict[str, Any]) -> dict[str, Any]:
    text_validation = validate_llm_section(content, pack)
    claim_errors = _validate_structured_claims(claims, pack)
    errors = list(text_validation["errors"]) + claim_errors
    return {"ok": not errors, "errors": errors, "claims_count": len(claims)}


def _validate_functional_claims(run_dir: Path, content: str) -> list[str]:
    understanding_path = run_dir / "system_understanding.json"
    if not understanding_path.exists():
        return []
    try:
        understanding = json.loads(understanding_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    from mars_docagent.understanding import validate_functional_summary_claims

    functional_summary = extract_sections(content).get("functional_summary", "")
    return validate_functional_summary_claims(functional_summary, understanding)


def _mentioned_status_codes(content: str) -> set[str]:
    codes: set[str] = set()
    status_contexts = (
        r"(?:http\s+status(?:\s+code)?|status\s+code|status)\s*[:=-]?\s*`?([1-5][0-9][0-9])`?",
        r"`?([1-5][0-9][0-9])`?\s*(?:http\s+status(?:\s+code)?|status\s+code)",
    )
    for pattern in status_contexts:
        codes.update(re.findall(pattern, content, flags=re.IGNORECASE))
    return codes


def _call_litellm(
    *,
    model: str,
    pack: dict[str, Any],
    temperature: float,
    max_tokens: int,
    timeout_seconds: int,
    writing_instructions: str,
    documentation_type: str = "integration",
) -> tuple[str, dict[str, int] | None, str | None]:
    from mars_docagent.llm_runtime import completion_with_retry, connection_kwargs

    response = completion_with_retry(
        model=model,
        messages=[
            {"role": "system", "content": _system_prompt(documentation_type)},
            {"role": "user", "content": _user_prompt(pack, writing_instructions=writing_instructions, documentation_type=documentation_type)},
        ],
        temperature=temperature,
        max_tokens=max_tokens,
        timeout=timeout_seconds,
        **connection_kwargs(),
    )
    return _extract_content(response), _extract_usage(response), _extract_finish_reason(response)


def _user_prompt(pack: dict[str, Any], *, writing_instructions: str = "", documentation_type: str = "integration") -> str:
    prompt_pack = _pack_for_llm_prompt(pack)
    payload = json.dumps(prompt_pack, separators=(",", ":"), ensure_ascii=True)
    style = f"Estilo de escritura: {writing_instructions}" if writing_instructions.strip() else ""
    if documentation_type == "complete":
        return f"""Escribí la explicación funcional end-to-end (prosa) de esta parte del sistema, en español
rioplatense, para una persona desarrolladora que se suma al equipo y necesita entender cómo funciona.

Las tablas de contrato se renderizan de forma determinística en otro lado — NO las reproduzcas y
NO cites endpoint_ids. Usá la evidencia provista, incluida `internal_evidence` (componentes y flujos
internos del sistema) y `execution_context` (handler, llamadas internas, archivos y resolución del
call graph). Cuando una afirmación se apoye en evidencia con `status` distinto de "observed"
o "supported", en `internal_evidence` con `needs_review: true`, o en `execution_context` con
`needs_review: true` / `resolution` distinto de "resolved", explicala igual pero agregá al final de esa
oración el marcador exacto: [Necesita revisión humana]. No inventes comportamiento que no esté en la evidencia.
{style}

Estructura requerida (usá estos marcadores exactamente):
{FUNCTIONAL_SUMMARY_MARKER}
(2 a 4 oraciones: ¿qué capacidad cubre esta parte del sistema y qué problema resuelve?)

{INTEGRATION_GUIDANCE_MARKER}
(Prosa: qué hace y por qué existe, el recorrido funcional de punta a punta como narrativa ordenada
(qué lo dispara, qué componentes participan y en qué orden, qué cambios de estado y efectos produce),
cómo se relaciona con otras partes del sistema, y qué puede fallar y cómo se maneja. Referenciá las
operaciones y componentes por su nombre; no pegues la tabla de contrato.)

{KNOWN_GAPS_MARKER}
(Indicá brevemente las carencias de partial_endpoints, u omitilo si no hay)

{COMPLETION_MARKER}

Evidencia (contexto de solo lectura — no la reproduzcas como tablas):
{payload}
"""
    return f"""Escribí el entendimiento funcional (prosa) de esta unidad de la API, en español rioplatense.

Las tablas de contrato se renderizan de forma determinística en otro lado — NO las reproduzcas y
NO cites endpoint_ids. Usá solo la evidencia provista. No hables de operaciones no públicas.
{style}

Estructura requerida (usá estos marcadores exactamente):
{FUNCTIONAL_SUMMARY_MARKER}
(2 a 4 oraciones: ¿qué hace esta unidad para un integrador?)

{INTEGRATION_GUIDANCE_MARKER}
(Prosa: cuándo usarla, prerequisitos, el flujo de integración como narrativa ordenada, qué hace
cada operación, y errores y recuperación. Referenciá las operaciones por su nombre; no pegues la
tabla de contrato.)

{KNOWN_GAPS_MARKER}
(Indicá brevemente las carencias de partial_endpoints, u omitilo si no hay)

{COMPLETION_MARKER}

Evidencia (contexto de solo lectura — no la reproduzcas como tablas):
{payload}
"""


def _extract_markdown(content: str) -> tuple[str, bool]:
    cleaned = content.strip()
    complete = COMPLETION_MARKER in cleaned
    cleaned = cleaned.replace(COMPLETION_MARKER, "").rstrip()
    if cleaned.startswith("```markdown"):
        cleaned = cleaned[len("```markdown") :].lstrip()
    if cleaned.startswith("```"):
        cleaned = cleaned[3:].lstrip()
    if cleaned.endswith("```"):
        cleaned = cleaned[:-3].rstrip()
    return cleaned, complete


def extract_sections(content: str) -> dict[str, str]:
    """Parse the three-section format from Writer output.

    Returns a dict with keys 'functional_summary', 'contractual_content',
    'coverage_gaps'. Missing sections return empty strings.
    If no section markers are present, everything goes into 'contractual_content'
    for backwards compatibility with Repo Manager 1.0-format output.
    """
    markers = [
        (FUNCTIONAL_SUMMARY_MARKER, "functional_summary"),
        (INTEGRATION_GUIDANCE_MARKER, "integration_guidance"),
        (CONTRACTUAL_CONTENT_MARKER, "contractual_content"),  # legacy section (tables)
        (KNOWN_GAPS_MARKER, "known_gaps"),
        (COVERAGE_GAPS_MARKER, "coverage_gaps"),  # legacy
        (COMPLETION_MARKER, "_end"),
    ]
    # Fall back to legacy (whole content = contractual) when no markers present
    if not any(m in content for m, _ in markers[:5]):
        return {"functional_summary": "", "integration_guidance": "", "known_gaps": "",
                "contractual_content": content, "coverage_gaps": ""}

    sections: dict[str, str] = {
        "functional_summary": "",
        "integration_guidance": "",
        "known_gaps": "",
        "contractual_content": "",
        "coverage_gaps": "",
    }
    current_key: str | None = None
    buffer: list[str] = []

    for line in content.splitlines(keepends=True):
        stripped = line.strip()
        matched = False
        for marker, key in markers:
            if stripped == marker:
                if current_key and current_key != "_end":
                    sections[current_key] = "".join(buffer).strip()
                buffer = []
                current_key = key
                matched = True
                break
        if not matched and current_key and current_key != "_end":
            buffer.append(line)

    if current_key and current_key != "_end" and buffer:
        sections[current_key] = "".join(buffer).strip()

    return sections


def _normalize_call_result(result: Any) -> tuple[str, dict[str, int] | None, str | None]:
    if isinstance(result, tuple) and len(result) == 3:
        return result
    if isinstance(result, tuple) and len(result) == 2:
        return result[0], result[1], None
    raise ValueError("LLM call returned an unsupported result")


def _split_pack(pack: dict[str, Any]) -> list[dict[str, Any]]:
    endpoints = list(pack.get("endpoints_ready", []))
    if len(endpoints) <= 1:
        return [pack]
    midpoint = max(1, len(endpoints) // 2)
    children: list[dict[str, Any]] = []
    for index, child_endpoints in enumerate((endpoints[:midpoint], endpoints[midpoint:]), start=1):
        child = dict(pack)
        child["slice_id"] = f"{pack['slice_id']}-part-{index:02d}"
        child["endpoints_ready"] = child_endpoints
        endpoint_ids = {str(item["endpoint_id"]) for item in child_endpoints}
        schema_names = {
            str(name)
            for endpoint in child_endpoints
            for name in (endpoint.get("request_schema"), endpoint.get("response_schema"))
            if name
        }
        child["schemas"] = {name: value for name, value in pack.get("schemas", {}).items() if name in schema_names}
        child["examples"] = {endpoint_id: value for endpoint_id, value in pack.get("examples", {}).items() if endpoint_id in endpoint_ids}
        child["limitations"] = [item for item in pack.get("limitations", []) if str(item.get("endpoint_id")) in endpoint_ids]
        child["parent_slice_id"] = pack["slice_id"]
        children.append(child)
    return children


def _persist_runtime_packs(run_dir: Path, packs: list[dict[str, Any]]) -> None:
    packs_dir = run_dir / "context_packs"
    packs_dir.mkdir(parents=True, exist_ok=True)
    for pack in packs:
        (packs_dir / f"{pack['slice_id']}.json").write_text(json.dumps(pack, indent=2, ensure_ascii=True), encoding="utf-8")


def _claims_from_pack(pack: dict[str, Any]) -> list[dict[str, Any]]:
    claims: list[dict[str, Any]] = []
    for endpoint in pack.get("endpoints_ready", []):
        endpoint_id = str(endpoint["endpoint_id"])
        claims.append(
            {
                "type": "endpoint",
                "endpoint_id": endpoint_id,
                "method": endpoint["method"],
                "path": endpoint["absolute_path"],
                "source": "deterministic_context_pack",
            }
        )
        if endpoint.get("auth") is not None:
            claims.append({"type": "auth", "endpoint_id": endpoint_id, "value": endpoint["auth"], "source": "deterministic_context_pack"})
        claims.extend(
            {"type": "status", "endpoint_id": endpoint_id, "value": str(status), "source": "deterministic_context_pack"}
            for status in endpoint.get("status_codes", [])
        )
        for claim_type in ("request_schema", "response_schema"):
            if endpoint.get(claim_type):
                claims.append(
                    {
                        "type": claim_type,
                        "endpoint_id": endpoint_id,
                        "value": endpoint[claim_type],
                        "source": "deterministic_context_pack",
                    }
                )
    return claims


def _validate_structured_claims(claims: list[dict[str, Any]], pack: dict[str, Any]) -> list[dict[str, str]]:
    endpoints = {str(item["endpoint_id"]): item for item in pack.get("endpoints_ready", [])}
    errors: list[dict[str, str]] = []
    endpoint_claims: set[str] = set()
    seen: set[tuple[str, str, str]] = set()
    for claim in claims:
        if not isinstance(claim, dict):
            errors.append({"type": "invalid_claim", "value": "claim must be an object"})
            continue
        endpoint_id = str(claim.get("endpoint_id") or "")
        endpoint = endpoints.get(endpoint_id)
        if not endpoint:
            errors.append({"type": "claim_unknown_endpoint", "value": endpoint_id})
            continue
        claim_type = str(claim.get("type") or "")
        if claim_type == "endpoint":
            endpoint_claims.add(endpoint_id)
            seen.add((endpoint_id, "endpoint", ""))
            if claim.get("method") != endpoint.get("method") or claim.get("path") != endpoint.get("absolute_path"):
                errors.append({"type": "claim_endpoint_mismatch", "value": endpoint_id})
        elif claim_type == "auth":
            seen.add((endpoint_id, "auth", str(claim.get("value"))))
            if claim.get("value") != endpoint.get("auth"):
                errors.append({"type": "claim_auth_mismatch", "value": endpoint_id})
        elif claim_type == "status":
            seen.add((endpoint_id, "status", str(claim.get("value"))))
            if str(claim.get("value")) not in {str(value) for value in endpoint.get("status_codes", [])}:
                errors.append({"type": "claim_status_mismatch", "value": f"{endpoint_id}:{claim.get('value')}"})
        elif claim_type in {"request_schema", "response_schema"}:
            seen.add((endpoint_id, claim_type, str(claim.get("value"))))
            if claim.get("value") != endpoint.get(claim_type):
                errors.append({"type": "claim_schema_mismatch", "value": f"{endpoint_id}:{claim_type}"})
        else:
            errors.append({"type": "claim_type_not_allowed", "value": claim_type})
    for endpoint_id in endpoints:
        if endpoint_id not in endpoint_claims:
            errors.append({"type": "missing_endpoint_claim", "value": endpoint_id})
        endpoint = endpoints[endpoint_id]
        expected = []
        if endpoint.get("auth") is not None:
            expected.append(("auth", str(endpoint["auth"])))
        expected.extend(("status", str(value)) for value in endpoint.get("status_codes", []))
        for claim_type in ("request_schema", "response_schema"):
            if endpoint.get(claim_type):
                expected.append((claim_type, str(endpoint[claim_type])))
        for claim_type, value in expected:
            if (endpoint_id, claim_type, value) not in seen:
                errors.append({"type": "missing_critical_claim", "value": f"{endpoint_id}:{claim_type}:{value}"})
    return errors


def _pack_for_llm_prompt(pack: dict[str, Any]) -> dict[str, Any]:
    endpoints = [
        {
            "endpoint_id": item.get("endpoint_id"),
            "method": item.get("method"),
            "absolute_path": item.get("absolute_path"),
            "auth": item.get("auth"),
            "parameters": item.get("parameters", []),
            "request_schema": item.get("request_schema"),
            "response_schema": item.get("response_schema"),
            "status_codes": item.get("status_codes", []),
            "error_status_codes": item.get("error_status_codes", []),
            "test_evidence": item.get("test_evidence"),
            "source_file": item.get("source_file"),
        }
        for item in pack.get("endpoints_ready", [])
    ]
    schemas = {
        name: {
            "name": value.get("name", name),
            "fields": [
                {
                    "name": field.get("name"),
                    "type": field.get("type"),
                    "required": field.get("required", False),
                }
                for field in value.get("fields", [])[:80]
            ],
            "truncated": len(value.get("fields", [])) > 80,
        }
        for name, value in pack.get("schemas", {}).items()
    }
    prompt_pack = {
        "slice_id": pack.get("slice_id"),
        "objective": pack.get("objective"),
        "endpoints_ready": endpoints,
        "schemas": schemas,
        "examples": pack.get("examples", {}),
        "dependencies": pack.get("dependencies", {}),
        # partial_endpoints is populated at write time from partial_evidence_map.json
        "partial_endpoints": pack.get("partial_endpoints", []),
    }
    # Complete / end-to-end flow: surface the internal (incl. non-public) evidence so
    # the writer can explain how the application works, not only the public contract.
    if pack.get("complete_evidence"):
        prompt_pack["internal_evidence"] = pack.get("complete_evidence")
    if pack.get("execution_context"):
        prompt_pack["execution_context"] = pack.get("execution_context")
    return prompt_pack


def _load_partial_endpoints_for_pack(run_dir: Path, pack: dict[str, Any]) -> list[dict[str, Any]]:
    """Load partial endpoints relevant to this pack's domain from partial_evidence_map.json."""
    map_path = run_dir / "partial_evidence_map.json"
    if not map_path.exists():
        return []
    try:
        data = json.loads(map_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    all_partial = data.get("endpoints", [])
    if not all_partial:
        return []
    # Infer domain from the ready endpoints in this pack
    ready_paths = {str(ep.get("absolute_path", "")) for ep in pack.get("endpoints_ready", [])}
    if not ready_paths:
        return []
    # Find the common path prefix across all ready endpoints
    prefixes: set[str] = set()
    for path in ready_paths:
        parts = path.strip("/").split("/")
        if len(parts) >= 2:
            prefixes.add("/" + "/".join(parts[:2]))
        elif parts:
            prefixes.add("/" + parts[0])
    # Return partial endpoints whose path shares a prefix with this pack
    relevant = [
        ep for ep in all_partial
        if any(str(ep.get("absolute_path", "")).startswith(prefix) for prefix in prefixes)
    ]
    return relevant[:10]  # cap to avoid oversizing the prompt


def _select_packs(run_dir: Path, *, slice_ids: list[str] | None, limit: int | None) -> list[Path]:
    packs_dir = run_dir / "context_packs"
    if not packs_dir.exists():
        raise ValueError(f"context_packs directory not found: {packs_dir}")
    selected = sorted(packs_dir.glob("*.json"))
    split_ids: set[str] = set()
    for trace_path in (run_dir / "llm_traces").glob("*.json"):
        try:
            trace = json.loads(trace_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        if trace.get("status") == "split":
            split_ids.add(trace_path.stem)
    selected = [path for path in selected if path.stem not in split_ids]
    if slice_ids:
        by_id = {path.stem: path for path in selected}
        selected = [by_id[slice_id] for slice_id in slice_ids if slice_id in by_id]
    if limit is not None:
        selected = selected[:limit]
    if not selected:
        raise ValueError("no context packs selected")
    return selected


def _write_trace(
    trace_dir: Path,
    slice_id: str,
    model: str,
    pack: dict[str, Any],
    usage: dict[str, int] | None,
    validation: dict[str, Any],
    *,
    status: str,
    attempts: list[dict[str, Any]] | None = None,
) -> None:
    trace_path = trace_dir / f"{slice_id}.json"
    prior_usage: dict[str, int] = {}
    prior_attempts: list[dict[str, Any]] = []
    if trace_path.exists():
        try:
            prior = json.loads(trace_path.read_text(encoding="utf-8"))
            prior_usage = prior.get("usage") or {}
            prior_attempts = prior.get("attempts") or []
        except json.JSONDecodeError:
            pass
    cumulative_usage = dict(prior_usage)
    _merge_usage(cumulative_usage, usage)
    trace = {
        "slice_id": slice_id,
        "status": status,
        "model": model,
        "pack_sha256": hashlib.sha256(json.dumps(pack, sort_keys=True, ensure_ascii=True).encode("utf-8")).hexdigest(),
        "usage": cumulative_usage,
        "validation": validation,
        "attempts": prior_attempts + (attempts or []),
        "timestamp": int(time.time()),
    }
    trace_path.write_text(json.dumps(trace, indent=2, ensure_ascii=True), encoding="utf-8")


def _validation_correction(validation: dict[str, Any], pack: dict[str, Any]) -> str:
    errors = validation.get("errors", [])
    if any(item.get("type") == "empty_section" for item in errors):
        return (
            "Tu respuesta anterior no incluyó el marcador "
            f"{FUNCTIONAL_SUMMARY_MARKER} con contenido. Reescribí la sección usando "
            f"EXACTAMENTE estos marcadores en orden: {FUNCTIONAL_SUMMARY_MARKER} (2 a 4 "
            f"oraciones), {INTEGRATION_GUIDANCE_MARKER} (prosa), {KNOWN_GAPS_MARKER} "
            f"(u omitilo), y terminá con {COMPLETION_MARKER}. No devuelvas la sección vacía."
        )
    allowed = ", ".join(f"{item['method']} {item['absolute_path']}" for item in pack.get("endpoints_ready", []))
    errors_json = json.dumps(errors, ensure_ascii=True)
    return (
        "Rewrite once, more concisely. The previous draft failed these checks: "
        f"{errors_json}. Allowed endpoint pairs: {allowed}. End with {COMPLETION_MARKER}."
    )


def _retryable_validation(validation: dict[str, Any]) -> bool:
    retryable = {
        "unknown_path",
        "unknown_endpoint_pair",
        "unknown_method",
        "unknown_status",
        "non_public_status_leak",
        "hypothetical_endpoint_mention",
        "unsupported_inference",
        "missing_endpoint_citation",
        # A missing/empty functional summary is a transient model slip (it omitted
        # the markers): retry with an explicit structural correction.
        "empty_section",
    }
    errors = validation.get("errors", [])
    return bool(errors) and all(item.get("type") in retryable for item in errors)


def _estimate_prompt_tokens(pack: dict[str, Any], writing_instructions: str, correction: str) -> int:
    prompt = _user_prompt(
        pack,
        writing_instructions="\n".join(value for value in (writing_instructions, correction) if value),
    )
    return max(1, (len(SYSTEM_PROMPT) + len(prompt)) // 4)


def _output_limit_for_pack(pack: dict[str, Any], hard_limit: int) -> int:
    endpoint_count = len(pack.get("endpoints_ready", []))
    schema_fields = sum(len(value.get("fields", [])) for value in pack.get("schemas", {}).values())
    example_chars = len(json.dumps(pack.get("examples", {}), ensure_ascii=True))
    estimated = 450 + endpoint_count * 380 + min(450, schema_fields * 3) + min(450, example_chars // 20)
    return min(hard_limit, max(1200, estimated))


def _failure_guard_triggered(results: list[SliceWriteResult]) -> bool:
    # Use a larger sample so a few early failures cannot abort a large run
    # (e.g. Fineract's 100+ units); only stop when failure is clearly systemic.
    if len(results) < 20:
        return False
    # "degraded" sections are published with a warning — not failures for the guard
    failures = len([item for item in results if item.status == "failed"])
    return failures / len(results) > 0.5


def _existing_llm_spend(trace_dir: Path) -> tuple[dict[str, int], int]:
    usage: dict[str, int] = {}
    calls = 0
    for trace_path in trace_dir.glob("*.json"):
        try:
            trace = json.loads(trace_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        _merge_usage(usage, trace.get("usage"))
        calls += len(trace.get("attempts") or [])
    return usage, calls


def _provider_error_category(exc: Exception) -> str:
    text = str(exc).lower()
    if "timeout" in text or "timed out" in text:
        return "timeout"
    if any(value in text for value in ("disconnected", "peer closed", "incomplete chunked", "connection reset")):
        return "disconnect"
    if "rate limit" in text or "429" in text:
        return "rate_limit"
    if any(value in text for value in ("500", "502", "503", "504", "temporarily unavailable", "overloaded")):
        return "transient"
    if any(value in text for value in ("context length", "payload too large", "too many tokens", "413")):
        return "payload_too_large"
    # An empty or malformed completion (no choices / no message content) is a transient
    # provider hiccup (DeepSeek occasionally returns one), not a fatal error — retry it
    # so a single bad response doesn't fail an otherwise-documentable flow.
    if any(
        value in text
        for value in ("does not contain choices", "message.content", "no choices", "returned empty", "empty content")
    ):
        return "transient"
    return "fatal"


def _merge_usage(total: dict[str, int], usage: dict[str, int] | None) -> None:
    for key, value in (usage or {}).items():
        if isinstance(value, int):
            total[key] = total.get(key, 0) + value


def _update_slice_state(run_dir: Path, results: list[SliceWriteResult], *, pending: list[str] | None = None) -> None:
    completed = set(_read_slice_list(run_dir / "completed_slices.json"))
    failed_by_id = {item["slice_id"]: item for item in _read_failed_list(run_dir / "failed_slices.json")}
    for item in results:
        if item.status in {"completed", "degraded"}:  # degraded is published with a warning header
            completed.add(item.slice_id)
            failed_by_id.pop(item.slice_id, None)
        else:
            completed.discard(item.slice_id)
            failed_by_id[item.slice_id] = {"slice_id": item.slice_id, "error": item.error}
    completed_list = sorted(completed)
    failed = [failed_by_id[key] for key in sorted(failed_by_id)]
    (run_dir / "completed_slices.json").write_text(json.dumps({"slices": completed_list}, indent=2, ensure_ascii=True), encoding="utf-8")
    (run_dir / "failed_slices.json").write_text(json.dumps({"slices": failed}, indent=2, ensure_ascii=True), encoding="utf-8")
    state_path = run_dir / "run_state.json"
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["completed_slices"] = completed_list
        state["failed_slices"] = failed
        state["pending_slices"] = pending or []
        state_path.write_text(json.dumps(state, indent=2, ensure_ascii=True), encoding="utf-8")
    (run_dir / "pending_slices.json").write_text(json.dumps({"slices": pending or []}, indent=2, ensure_ascii=True), encoding="utf-8")


def _mark_slice_superseded(run_dir: Path, parent_id: str, child_ids: list[str]) -> None:
    completed = set(_read_slice_list(run_dir / "completed_slices.json"))
    completed.discard(parent_id)
    failed = [
        item
        for item in _read_failed_list(run_dir / "failed_slices.json")
        if str(item.get("slice_id")) != parent_id
    ]
    pending = [
        item
        for item in _read_slice_list(run_dir / "pending_slices.json")
        if item != parent_id
    ]
    pending = list(dict.fromkeys(child_ids + pending))
    (run_dir / "completed_slices.json").write_text(
        json.dumps({"slices": sorted(completed)}, indent=2, ensure_ascii=True),
        encoding="utf-8",
    )
    (run_dir / "failed_slices.json").write_text(
        json.dumps({"slices": failed}, indent=2, ensure_ascii=True),
        encoding="utf-8",
    )
    (run_dir / "pending_slices.json").write_text(
        json.dumps({"slices": pending}, indent=2, ensure_ascii=True),
        encoding="utf-8",
    )


def _remove_stale_section(sections_dir: Path, slice_id: str) -> None:
    path = sections_dir / f"{slice_id}.md"
    if path.exists():
        path.unlink()


def _read_slice_list(path: Path) -> list[str]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []
    return [str(item) for item in data.get("slices", []) if isinstance(item, str)]


def _read_failed_list(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []
    return [item for item in data.get("slices", []) if isinstance(item, dict) and item.get("slice_id")]


def _load_env_files(run_dir: Path) -> None:
    candidates = [
        Path.cwd() / ".env",
        Path.cwd().parent / ".env",
        run_dir.parent / ".env",
    ]
    for path in candidates:
        if path.exists():
            _load_env_file(path)


def _load_env_file(path: Path) -> None:
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _extract_content(raw: Any) -> str:
    choices = raw.get("choices") if isinstance(raw, dict) else getattr(raw, "choices", None)
    if choices:
        message = choices[0].get("message") if isinstance(choices[0], dict) else getattr(choices[0], "message", None)
        content = message.get("content") if isinstance(message, dict) else getattr(message, "content", None)
        if isinstance(content, str):
            return content
    raise ValueError("LLM response does not contain choices[0].message.content")


def _extract_usage(raw: Any) -> dict[str, int] | None:
    usage = raw.get("usage") if isinstance(raw, dict) else getattr(raw, "usage", None)
    if not usage:
        return None
    if not isinstance(usage, dict):
        usage = {key: getattr(usage, key) for key in ("prompt_tokens", "completion_tokens", "total_tokens") if getattr(usage, key, None) is not None}
    result = {key: value for key, value in usage.items() if isinstance(value, int)}
    return result or None


def _extract_finish_reason(raw: Any) -> str | None:
    choices = raw.get("choices") if isinstance(raw, dict) else getattr(raw, "choices", None)
    if not choices:
        return None
    choice = choices[0]
    value = choice.get("finish_reason") if isinstance(choice, dict) else getattr(choice, "finish_reason", None)
    return str(value) if value is not None else None


def _run_reviewer_for_slice(
    run_dir: Path,
    slice_id: str,
    content: str,
    pack: dict[str, Any],
    model: str,
    utility_threshold: int,
    timeout_seconds: int,
) -> dict[str, Any]:
    """Call the Reviewer LLM for one slice and return the report dict."""
    from mars_docagent.reviewer import run_reviewer, save_reviewer_report

    # Load system understanding if available (optional enrichment)
    understanding: dict[str, Any] | None = None
    understanding_path = run_dir / "system_understanding.json"
    if understanding_path.exists():
        try:
            understanding = json.loads(understanding_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass

    report = run_reviewer(
        unit_id=slice_id,
        written_section=content,
        context_pack=pack,
        system_understanding=understanding,
        utility_threshold=utility_threshold,
        model=model,
        timeout_seconds=timeout_seconds,
    )
    save_reviewer_report(run_dir, slice_id, report)
    return report


def _reconcile_reviewer_authority(
    report: dict[str, Any],
    *,
    deterministic_validation: dict[str, Any],
    utility_threshold: int,
) -> dict[str, Any]:
    reconciled = dict(report)
    issues = [dict(item) for item in report.get("issues", [])]
    contractual_only = False
    if deterministic_validation.get("ok"):
        blocking = [
            item
            for item in issues
            if item.get("category") != "contractual" and item.get("severity") == "error"
        ]
        if not blocking:
            reconciled["coherence_ok"] = True
            contractual_only = bool(issues) and all(item.get("category") == "contractual" for item in issues)
            for item in issues:
                if item.get("category") == "contractual":
                    item["severity"] = "warning"
                    item["message"] = (
                        "Reviewer advisory only; deterministic contract validation passed. "
                        + str(item.get("message") or "")
                    )
    if contractual_only:
        reconciled["utility_score"] = max(
            int(reconciled.get("utility_score", utility_threshold)),
            utility_threshold,
        )
    reconciled["issues"] = issues
    reconciled["retry_needed"] = bool(
        not reconciled.get("coherence_ok", True)
        or int(reconciled.get("utility_score", 10)) < utility_threshold
    )
    return reconciled


def _write_reviewer_report(run_dir: Path, slice_id: str, report: dict[str, Any]) -> None:
    """Persist reviewer report (idempotent wrapper used when report already saved)."""
    from mars_docagent.reviewer import save_reviewer_report
    save_reviewer_report(run_dir, slice_id, report)
