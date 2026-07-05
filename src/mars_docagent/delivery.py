from __future__ import annotations

import json
import re
from dataclasses import fields
from pathlib import Path
from typing import Any

from mars_docagent.llm_writer import extract_sections, validate_llm_section
from mars_docagent.claims import validate_functional_references
from mars_docagent.models import EndpointContract, SchemaDefinition, SchemaField
from mars_docagent.snapshots import load_contract_snapshot, verify_repo_snapshot
from mars_docagent.slicing import _domain_for


def recover_and_assemble_run(
    run_dir: Path, repo_root: Path, documentation_type: str = "integration"
) -> dict[str, Any]:
    schemas = _load_schemas(run_dir / "schema_catalog.json")
    snapshot_path = run_dir / "contract_snapshot.json"
    if snapshot_path.exists():
        snapshot = load_contract_snapshot(snapshot_path)
        contracts = _contracts_from_rows(snapshot.get("contracts", []))
    else:
        contracts = _load_contracts(run_dir / "endpoint_contract_matrix.json")
    repo_snapshot_path = run_dir / "repo_snapshot.json"
    if repo_snapshot_path.exists():
        repo_snapshot = _read_json(repo_snapshot_path, {})
        drift = verify_repo_snapshot(repo_snapshot, repo_root)
        (run_dir / "source_drift.json").write_text(json.dumps(drift, indent=2, ensure_ascii=True), encoding="utf-8")
    _reconcile_existing_sections(run_dir, contracts)
    report = assemble_integration_guide(run_dir, contracts, schemas, documentation_type=documentation_type)
    _write_internal_inventory(run_dir, contracts)
    _update_recovery_state(run_dir, report)
    return report


def assemble_integration_guide(
    run_dir: Path,
    contracts: list[EndpointContract],
    schemas: dict[str, SchemaDefinition],
    documentation_type: str = "integration",
) -> dict[str, Any]:
    # The explicit caller argument wins; fall back to the run's recorded type so
    # callers that don't thread it (e.g. the CLI) still produce the right document.
    if documentation_type != "complete":
        documentation_type = _documentation_type(run_dir)
    is_complete = documentation_type == "complete"
    # The integration guide only documents fully-evidenced ("ready") public endpoints.
    # The end-to-end guide, aimed at a developer on the team, also documents flows whose
    # contract evidence is only partial (common for internal/non-public operations) —
    # the uncertain parts are flagged for human review rather than dropped.
    publishable = {"ready", "partial"} if is_complete else {"ready"}
    ready = [item for item in contracts if item.publish_status in publishable]
    ready_by_id = {item.endpoint_id: item for item in ready}
    excluded = [item for item in contracts if item.publish_status not in publishable]
    # Endpoints we could not document at all are genuine backlog and justify a PARTIAL
    # status. internal_only endpoints (test/infra) are excluded on purpose.
    backlog = [item for item in contracts if item.publish_status not in publishable and item.publish_status in {"partial", "blocked"}]
    section_rows, section_exclusions = _validated_sections(run_dir, ready_by_id, documentation_type)
    project_name = _project_name(run_dir)
    examples = _load_examples(run_dir)
    error_catalog = _load_error_catalog(run_dir)
    content = _render_guide(project_name, ready, excluded, schemas, section_rows, examples, error_catalog, documentation_type)
    if documentation_type == "complete":
        return _finalize_complete_guide(
            run_dir, content, project_name, ready, contracts, excluded, section_rows, section_exclusions, backlog
        )
    validation = validate_final_document(content, ready)
    document_status = "COMPLETE"
    if validation["errors"]:
        document_status = "DRAFT"
    elif backlog or section_exclusions:
        document_status = "PARTIAL"
    download_allowed = document_status != "DRAFT" and not validation["contractual_errors"]
    if document_status == "DRAFT":
        content = _draft_banner(validation["errors"]) + content
    report = {
        **validation,
        "document_status": document_status,
        "download_allowed": download_allowed,
        "published_endpoints": len(ready),
        "degraded_endpoints": len([item for item in contracts if item.publish_status == "partial"]),
        "excluded_endpoints": len(excluded),
        "included_sections": [item["slice_id"] for item in section_rows],
        "excluded_sections": section_exclusions,
        "output": "public_docs/integration-guide.md",
    }
    report_path = run_dir / "final_document_report.json"
    report_path.write_text(json.dumps(report, indent=2, ensure_ascii=True), encoding="utf-8")
    public_dir = run_dir / "public_docs"
    public_dir.mkdir(parents=True, exist_ok=True)
    guide_path = public_dir / "integration-guide.md"
    guide_path.write_text(content, encoding="utf-8")
    (public_dir / "api-reference.md").write_text(
        f"# {project_name} API Documentation\n\n"
        f"Document status: **{document_status}**.\n\n"
        "See [`integration-guide.md`](integration-guide.md).\n",
        encoding="utf-8",
    )
    return report


def _finalize_complete_guide(
    run_dir: Path,
    content: str,
    project_name: str,
    ready: list[EndpointContract],
    contracts: list[EndpointContract],
    excluded: list[EndpointContract],
    section_rows: list[dict[str, Any]],
    section_exclusions: list[dict[str, Any]],
    backlog: list[EndpointContract],
) -> dict[str, Any]:
    """Finalize the end-to-end guide.

    Reuses the rich integration rendering (contract tables, schemas, examples, mermaid)
    and layers the internals on top: an architecture/execution overview and a
    human-review section. The strict public-contract gate is intentionally NOT run —
    the complete flow's quality model is publish-with-review-flags, enforced per section
    by validate_complete_section during writing.
    """
    from mars_docagent.complete_flow import (
        extract_review_items,
        pending_flows_section,
        render_review_section,
    )

    review_items = extract_review_items(content)
    review_items.extend(_execution_review_items(run_dir))
    review_section = render_review_section(review_items)
    pending_note, pending_flows = pending_flows_section(run_dir)
    # Append the human-review section and any undocumented-flow note at the end.
    if review_section:
        content = content.rstrip() + "\n\n" + review_section
    if pending_note:
        content = content.rstrip() + "\n\n" + pending_note
    content = content.rstrip() + "\n"

    # Human-review flags do NOT make the document partial — every flow is written,
    # just flagged for a technician. Only genuine gaps (an undocumented flow, an
    # excluded section, or a contract backlog) downgrade it to PARTIAL.
    document_status = "DRAFT" if not section_rows else (
        "PARTIAL" if (section_exclusions or backlog or pending_flows) else "COMPLETE"
    )
    download_allowed = document_status != "DRAFT"
    report = {
        "ok": document_status != "DRAFT",
        "errors": [] if section_rows else [{"type": "no_sections", "value": "no validated sections"}],
        "contractual_errors": [],
        "functional_errors": [],
        "document_status": document_status,
        "download_allowed": download_allowed,
        "documentation_type": "complete",
        "published_endpoints": len(ready),
        "degraded_endpoints": len([item for item in contracts if item.publish_status == "partial"]),
        "excluded_endpoints": len(excluded),
        "included_sections": [item["slice_id"] for item in section_rows],
        "excluded_sections": section_exclusions,
        "human_review_items": len(review_items),
        "pending_flows": pending_flows,
        "output": "public_docs/end-to-end-guide.md",
    }
    (run_dir / "final_document_report.json").write_text(json.dumps(report, indent=2, ensure_ascii=True), encoding="utf-8")
    (run_dir / "human_review_queue.json").write_text(
        json.dumps({"items": review_items, "count": len(review_items)}, indent=2, ensure_ascii=True),
        encoding="utf-8",
    )
    public_dir = run_dir / "public_docs"
    public_dir.mkdir(parents=True, exist_ok=True)
    (public_dir / "end-to-end-guide.md").write_text(content, encoding="utf-8")
    (public_dir / "api-reference.md").write_text(
        f"# {project_name} API Documentation\n\n"
        f"Document status: **{document_status}**.\n\n"
        "See [`end-to-end-guide.md`](end-to-end-guide.md).\n",
        encoding="utf-8",
    )
    return report


def _execution_review_items(run_dir: Path) -> list[dict[str, str]]:
    context = _read_json(run_dir / "execution_context.json", {})
    items: list[dict[str, str]] = []
    review_items = context.get("review_items", []) if isinstance(context, dict) else []
    for item in review_items:
        text = str(item.get("context") or "").strip()
        if text:
            items.append({"context": text})
    for unit in (context.get("units", {}) if isinstance(context, dict) else {}).values():
        if not isinstance(unit, dict):
            continue
        if unit.get("truncated"):
            items.append({"context": f"{unit.get('name') or unit.get('unit_id')}: el contexto de ejecución fue truncado."})
        for edge in unit.get("edges", []):
            if edge.get("needs_review"):
                source = str(edge.get("source") or "")
                target = str(edge.get("target") or "")
                items.append({"context": f"{unit.get('name') or unit.get('unit_id')}: revisar llamada {source} -> {target}."})
    deduped: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in items:
        if item["context"] in seen:
            continue
        seen.add(item["context"])
        deduped.append(item)
    return deduped


def validate_final_document(content: str, ready: list[EndpointContract]) -> dict[str, Any]:
    ready_by_id = {item.endpoint_id: item for item in ready}
    allowed_pairs = {(item.method, item.absolute_path) for item in ready}
    public_claim_content = _without_pending_coverage(content)
    errors: list[dict[str, str]] = []
    claims: list[dict[str, str]] = []
    cited_ids = set(re.findall(r"`([0-9a-f]{16})`", content))
    for endpoint_id in sorted(cited_ids):
        if endpoint_id not in ready_by_id:
            errors.append({"type": "endpoint_not_ready", "value": endpoint_id, "line": _line_for(content, endpoint_id)})
        else:
            claims.append({"type": "endpoint", "endpoint_id": endpoint_id})
    for method, raw_path in re.findall(
        # ':' is in the char class so AIP-style custom methods
        # (e.g. PUT /v1/payments/qr-previews/{id}:informAmount) are matched whole
        # against the contract instead of being truncated at the colon. A colon
        # used as trailing prose punctuation is stripped by rstrip below.
        r"\b(GET|POST|PUT|PATCH|DELETE)\s+((?:/api|/v[0-9])/[-A-Za-z0-9_{}.:/]*)",
        public_claim_content,
    ):
        path = raw_path.rstrip(".,;:")
        allowed_path_set = {p for _, p in allowed_pairs}
        canonical = _canonical_known_path(path, allowed_path_set)
        if canonical is None and not _well_formed_path(path):
            errors.append({"type": "malformed_path", "value": path, "line": _line_for(content, raw_path)})
        elif (method, canonical or path) not in allowed_pairs:
            errors.append({"type": "unknown_endpoint", "value": f"{method} {path}", "line": _line_for(content, raw_path)})
        else:
            claims.append({"type": "endpoint_pair", "value": f"{method} {canonical or path}"})
    table_pattern = re.compile(
        r"^\| `(?P<method>GET|POST|PUT|PATCH|DELETE)` \| `(?P<path>[^`]+)` \| "
        r"(?P<auth>[^|]+?) \| (?P<request>[^|]+?) \| (?P<response>[^|]+?) \| "
        r"(?P<status>[^|]+?) \| (?P<errors>[^|]+?) \| `(?P<endpoint_id>[0-9a-f]{16})` \|$",
        flags=re.MULTILINE,
    )
    table_ids: set[str] = set()
    for match in table_pattern.finditer(content):
        row = {key: value.strip() for key, value in match.groupdict().items()}
        endpoint_id = row["endpoint_id"]
        table_ids.add(endpoint_id)
        contract = ready_by_id.get(endpoint_id)
        if contract is None:
            errors.append({"type": "endpoint_not_ready", "value": endpoint_id, "line": _line_for(content, endpoint_id)})
            continue
        expected = {
            "method": contract.method,
            "path": contract.absolute_path,
            "auth": contract.auth_evidence,
            "request": contract.request_schema or "none",
            "response": contract.response_schema or "none",
            "status": ", ".join(contract.status_codes) or "-",
            "errors": ", ".join(contract.error_status_codes) or "-",
        }
        for claim_type, expected_value in expected.items():
            if row[claim_type] != expected_value:
                errors.append(
                    {
                        "type": f"{claim_type}_mismatch",
                        "value": f"{endpoint_id}: {row[claim_type]} != {expected_value}",
                        "line": _line_for(content, endpoint_id),
                    }
                )
            else:
                claims.append({"type": claim_type, "endpoint_id": endpoint_id})
    lowered = content.lower()
    # `bearer <token>` is the idiomatic way Repo Manager understanding prose documents an
    # Authorization header, not an unsupported auth scheme claim. Only genuinely
    # unsupported schemes (oauth2, scopes) remain blocked.
    for token in ("oauth2", "oauth 2", "scope:", "scopes:"):
        if token in lowered:
            errors.append({"type": "unsupported_auth_claim", "value": token, "line": _line_for(content.lower(), token)})
    # `<token>` is conventional placeholder notation in a Bearer header example;
    # only unfilled template variables remain blocked.
    for token in ("<credential>", "{{base_url}}"):
        if token in lowered:
            errors.append({"type": "unresolved_placeholder", "value": token, "line": _line_for(content.lower(), token)})
    # Example code blocks (curl / JSON request+response) and mermaid diagrams are
    # now a deliberate, evidence-labeled feature rendered deterministically by the
    # delivery layer (not asserted by the LLM narrative, which is still sanitized
    # of code fences upstream). They are no longer treated as unverified examples.
    missing = sorted(set(ready_by_id) - cited_ids)
    for endpoint_id in missing:
        errors.append({"type": "missing_endpoint", "value": endpoint_id, "line": 0})
    missing_rows = sorted(set(ready_by_id) - table_ids)
    for endpoint_id in missing_rows:
        errors.append({"type": "missing_contract_row", "value": endpoint_id, "line": 0})
    unique_errors = [dict(item) for item in {json.dumps(item, sort_keys=True): item for item in errors}.values()]
    return {
        "ok": not unique_errors,
        "claims_checked": len(claims),
        "endpoint_claims": len(cited_ids),
        "errors": unique_errors,
        "contractual_errors": unique_errors,
        "functional_errors": [],
        "editorial_warnings": [],
    }


def _validated_sections(
    run_dir: Path,
    ready_by_id: dict[str, EndpointContract],
    documentation_type: str = "integration",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    is_complete = documentation_type == "complete"
    included: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    trace_dir = run_dir / "llm_traces"
    understanding = _read_json(run_dir / "system_understanding.json", {})
    units = {
        str(unit.get("unit_id")): unit
        for unit in _read_json(run_dir / "documentation_units.json", {"units": []}).get("units", [])
        if unit.get("unit_id")
    }
    unit_names = {uid: str(unit.get("name") or "") for uid, unit in units.items()}
    for trace_path in sorted(trace_dir.glob("*.json")):
        trace = _read_json(trace_path, {})
        if trace.get("status") != "completed":
            continue
        pack_path = run_dir / "context_packs" / f"{trace_path.stem}.json"
        section_path = run_dir / "public_docs" / "sections" / f"{trace_path.stem}.md"
        if not pack_path.exists() or not section_path.exists():
            excluded.append({"slice_id": trace_path.stem, "reason": "missing_pack_or_section"})
            continue
        pack = _read_json(pack_path, {})
        endpoint_ids = [str(item.get("endpoint_id")) for item in pack.get("endpoints_ready", [])]
        # The end-to-end guide also documents flows whose endpoints are only partial
        # (no full contract evidence); pull those from the unit so the section is kept.
        if is_complete:
            endpoint_ids += [str(eid) for eid in units.get(trace_path.stem, {}).get("partial_endpoint_ids", [])]
        ready_endpoint_ids = [endpoint_id for endpoint_id in endpoint_ids if endpoint_id in ready_by_id]
        non_ready = [endpoint_id for endpoint_id in endpoint_ids if endpoint_id not in ready_by_id]
        if not ready_endpoint_ids:
            excluded.append({"slice_id": trace_path.stem, "reason": "no_ready_endpoints", "endpoint_ids": non_ready})
            continue
        raw = section_path.read_text(encoding="utf-8")
        functional_claim_ids = pack.get("functional_claim_ids", [])
        if not functional_claim_ids:
            functional_claim_ids = pack.get("evidence", {}).get("functional_claim_ids", [])
        functional_validation = validate_functional_references(
            [str(value) for value in functional_claim_ids],
            understanding,
        )
        if not functional_validation["ok"]:
            excluded.append(
                {
                    "slice_id": trace_path.stem,
                    "reason": "functional_reference_validation_failed",
                    "errors": functional_validation["errors"],
                }
            )
            continue
        sanitized = _sanitize_section(raw)
        if not sanitized:
            excluded.append({"slice_id": trace_path.stem, "reason": "no_safe_introductory_content"})
            continue
        included.append(
            {
                "slice_id": trace_path.stem,
                "name": unit_names.get(trace_path.stem, ""),
                "domain": _domain_for(ready_by_id[ready_endpoint_ids[0]]),
                "endpoint_ids": ready_endpoint_ids,
                "removed_endpoint_ids": non_ready,
                "content": sanitized,
                "execution_context": pack.get("execution_context", {}),
            }
        )
    return included, excluded


def _is_noop_known_gaps(text: str) -> bool:
    """True when the known-gaps prose just says there are no gaps (no real signal)."""
    lowered = text.lower()
    if any(word in lowered for word in ("falta", "pendiente", "missing", "incompleto")):
        return False
    return bool(
        re.search(r"no\s+hay|no\s+se\s+(identific|detect|encontr)|sin\s+(endpoints?\s+)?parcial", lowered)
    )


def _sanitize_section(content: str) -> str:
    sections = extract_sections(content)
    parts: list[str] = []
    # The contract tables are rendered deterministically, so we keep only the
    # understanding prose (summary, integration guidance, known gaps) — never the
    # legacy CONTRACTUAL_CONTENT tables.
    for key in ("functional_summary", "integration_guidance", "known_gaps"):
        text = _strip_tables_and_fences(sections.get(key, "").strip())
        # Drop a "no gaps" known-gaps boilerplate ("No hay endpoints parciales
        # identificados."): it has no signal and only clutters the guide.
        if key == "known_gaps" and text and _is_noop_known_gaps(text):
            continue
        if text:
            parts.append(text)
    combined = "\n\n".join(parts).strip()
    if combined:
        return combined

    # Backward-compatible Repo Manager 1.0 Scope extraction.
    lines = content.splitlines()
    result: list[str] = []
    in_scope = False
    in_code_fence = False
    for line in lines:
        if line.strip().startswith("```"):
            in_code_fence = not in_code_fence
            continue
        if in_code_fence:
            continue
        heading = re.match(r"^##\s+(.+?)\s*$", line)
        if heading:
            heading_name = heading.group(1).strip().lower()
            if in_scope:
                break
            in_scope = heading_name == "scope"
            continue
        if not in_scope:
            continue
        if re.search(r"\b(GET|POST|PUT|PATCH|DELETE)\s+/|endpoint id|http status", line, flags=re.IGNORECASE):
            continue
        if re.search(
            r"authorization|bearer|oauth|scopes?|example|schema|status|endpoint|request|response|"
            r"\b(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\b|`|\d",
            line,
            flags=re.IGNORECASE,
        ):
            continue
        result.append(line)
    return "\n".join(result).strip()


def _strip_tables_and_fences(content: str) -> str:
    """Keep prose; drop markdown table rows and code fences (the contract tables
    are rendered deterministically). Prose that names a path inline is kept — it
    was already validated against the contract.
    """
    result: list[str] = []
    in_fence = False
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if stripped.startswith("|") or re.fullmatch(r"\|?[\s:|-]+\|?", stripped):
            continue  # markdown table row / separator
        result.append(line)
    return "\n".join(result).strip()


def _sanitize_functional_summary(content: str) -> str:
    result: list[str] = []
    in_code_fence = False
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code_fence = not in_code_fence
            continue
        if in_code_fence or not stripped:
            if result and not stripped:
                result.append("")
            continue
        if re.search(r"\b(GET|POST|PUT|PATCH|DELETE)\s+/", line):
            continue
        if re.search(r"\bendpoint\s+id\b|http\s+status", line, flags=re.IGNORECASE):
            continue
        result.append(line)
    return "\n".join(result).strip()


def _render_guide(
    project_name: str,
    ready: list[EndpointContract],
    excluded: list[EndpointContract],
    schemas: dict[str, SchemaDefinition],
    sections: list[dict[str, Any]],
    examples: dict[str, dict[str, Any]] | None = None,
    error_catalog: list[dict[str, Any]] | None = None,
    documentation_type: str = "integration",
) -> str:
    examples = examples or {}
    error_catalog = error_catalog or []
    is_complete = documentation_type == "complete"
    title = "Guía End-to-End" if is_complete else "Guía de Integración"
    audience_line = (
        "- Público objetivo: personas desarrolladoras que se suman al equipo."
        if is_complete
        else "- Público objetivo: equipos de integración externos."
    )
    # Reference blocks (shared building blocks, assembled in a doc-type-specific order).
    scope_lines = [
        "## Alcance",
        "",
        f"- Endpoints publicados: {len(ready)}",
        f"- Endpoints excluidos o degradados: {len(excluded)}",
        audience_line,
        "",
    ]
    auth_lines = [
        "## URL base y autenticación",
        "",
        "El repositorio no expone una URL base desplegable. Configurá la URL base del entorno destino.",
        "Los endpoints Java publicados incluyen verificaciones explícitas de permisos. El formato de la credencial de transporte no se afirma en este documento.",
        "",
    ]
    errors_lines = [
        "## Errores",
        "",
        "Los códigos de error que figuran a continuación se emiten solo cuando están presentes en la instantánea de contrato congelada.",
        "",
        *_error_catalog_table(error_catalog),
    ]
    checklist_lines = [
        "## Checklist de homologación",
        "",
        "- Configurá la URL base específica del entorno.",
        "- Obtené las credenciales mediante el procedimiento de autenticación verificado del entorno destino.",
        "- Validá la asignación de permisos para cada endpoint que vayas a consumir.",
        "- Verificá los esquemas de respaldo (DTO de Java) contra la API desplegada antes de implementar.",
        "- Ejercitá los estados de éxito y de error documentados en el entorno de homologación.",
        "",
    ]
    limitations_lines = [
        "## Limitaciones conocidas",
        "",
        f"- Se excluyeron {len(excluded)} endpoints por evidencia de contrato incompleta o malformada.",
        "- Los campos de los DTO de Java son evidencia descriptiva de respaldo, no un contrato OpenAPI.",
        "- Los ejemplos sintéticos se derivan de la forma del esquema; validá los valores contra el contrato real.",
        "",
    ]

    # Functional content: per-domain narrative + call-flow diagram + tables + detail.
    sections_by_domain: dict[str, list[dict[str, Any]]] = {}
    for section in sections:
        sections_by_domain.setdefault(section["domain"], []).append(section)
    contracts_by_domain: dict[str, list[EndpointContract]] = {}
    for contract in ready:
        contracts_by_domain.setdefault(_domain_for(contract), []).append(contract)
    domain_lines: list[str] = []
    for domain, items in sorted(contracts_by_domain.items()):
        items_sorted = sorted(items, key=lambda value: (value.absolute_path, value.method))
        domain_lines.extend([f"## {domain.replace('-', ' ').title()}", ""])
        # Domain narrative (LLM prose): how each operation works and how the flow fits.
        domain_sections = sections_by_domain.get(domain, [])
        if domain_sections:
            domain_lines.extend(["### Cómo funciona (end-to-end)" if is_complete else "### Cómo integrar", ""])
            for section in domain_sections:
                # In the complete flow each deterministic flow-unit gets its own
                # labelled subsection so the narrative reads flow by flow.
                if is_complete and section.get("name") and len(domain_sections) > 1:
                    domain_lines.extend([f"#### {section['name']}", ""])
                domain_lines.extend([section["content"], ""])
                if is_complete:
                    domain_lines.extend(_execution_mermaid_flow(section.get("execution_context") or {}))
        # Deterministic public call-flow diagram. Complete/E2E uses the internal
        # execution context above; integration keeps the previous API-level view.
        if not is_complete:
            domain_lines.extend(_mermaid_flow(items_sorted))
        # Contract summary table (data rows verbatim — the final-document gate parses
        # one row per endpoint; only the header is localized).
        domain_lines.extend(
            [
                "### Resumen de operaciones",
                "",
                "| Método | Ruta | Evidencia de auth | Solicitud | Respuesta | Estados | Errores | ID de endpoint |",
                "| --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for item in items_sorted:
            domain_lines.append(
                f"| `{item.method}` | `{item.absolute_path}` | {item.auth_evidence} | "
                f"{item.request_schema or 'none'} | {item.response_schema or 'none'} | "
                f"{', '.join(item.status_codes) or '-'} | {', '.join(item.error_status_codes) or '-'} | "
                f"`{item.endpoint_id}` |"
            )
        domain_lines.append("")
        # Per-operation detail: description, auth/status/errors, schemas, example.
        domain_lines.extend(["### Detalle por operación", ""])
        for item in items_sorted:
            domain_lines.extend(_render_endpoint_detail(item, schemas, examples.get(item.endpoint_id)))
        pending = [item for item in excluded if _domain_for(item) == domain and item.publish_status == "partial"]
        if pending:
            domain_lines.extend(["### Cobertura pendiente", ""])
            for item in sorted(pending, key=lambda value: (value.absolute_path, value.method)):
                domain_lines.append(
                    f"- `{item.method} {item.absolute_path}`: falta {', '.join(item.missing) or 'evidencia de contrato'}."
                )
            domain_lines.append("")

    if is_complete:
        # Human-first order: purpose + what's inside, then how it works flow by flow,
        # then the reference material (auth, errors, scope, checklist, limitations).
        lines = [f"# {title} — {project_name}", ""]
        lines += _complete_intro(project_name, sections)
        lines += domain_lines
        lines += auth_lines + errors_lines + scope_lines + checklist_lines + limitations_lines
    else:
        lines = [
            f"# {title} — {project_name}",
            "",
            "Este documento incluye únicamente los endpoints que superaron el control estricto de evidencia.",
            "",
        ]
        lines += scope_lines + auth_lines + errors_lines + domain_lines + checklist_lines + limitations_lines
    return "\n".join(lines).rstrip() + "\n"


def _complete_intro(project_name: str, sections: list[dict[str, Any]]) -> list[str]:
    """Opening of the end-to-end guide: the API's purpose + what the reader will find.

    The purpose is the functional summary of the richest flow (LLM prose, already
    validated), so the document opens explaining what the application does — for a
    human reader — instead of with reference boilerplate.
    """
    flow_names = [str(s.get("name")) for s in sections if s.get("name")]
    # Whole-API purpose line: name + the functional flows it exposes (grounded in the
    # deterministic flow split), so the document opens describing the API as a whole.
    if flow_names:
        flows_list = ", ".join(flow_names)
        purpose = (
            f"**{project_name}** — esta guía explica el funcionamiento end-to-end de la "
            f"aplicación. El sistema cubre {len(flow_names)} flujos funcionales: {flows_list}."
        )
    else:
        purpose = f"Esta guía describe el funcionamiento end-to-end de {project_name}."
    # Concrete domain context: the opening paragraph of the richest flow's narrative.
    context = ""
    if sections:
        main = max(sections, key=lambda s: len(s.get("endpoint_ids") or []))
        first_para = (main.get("content") or "").strip().split("\n\n")[0].strip()
        if len(first_para) > 40:
            context = first_para
    lines = ["## Introducción", "", purpose, ""]
    if context:
        lines += [context, ""]
    lines += [
        "Esta guía está pensada para una persona desarrolladora que se suma al equipo y "
        "necesita entender cómo funciona la aplicación de punta a punta. En este documento "
        "vas a encontrar:",
        "",
        "- **Cómo funciona cada flujo**: la explicación funcional end-to-end de cada parte del sistema.",
        "- **Detalle por operación**: parámetros, esquemas de request/response y ejemplos para cada endpoint.",
        "- **Catálogo de errores** de negocio y códigos HTTP.",
        "- **Referencia**: URL base y autenticación, alcance, checklist de homologación y limitaciones.",
        "- **Revisión humana**: pasajes basados en evidencia incompleta que un técnico debe validar.",
        "",
    ]
    return lines


def _reconcile_existing_sections(run_dir: Path, contracts: list[EndpointContract]) -> None:
    ready_by_id = {item.endpoint_id: item for item in contracts if item.publish_status == "ready"}
    failed: list[dict[str, str]] = []
    completed: list[str] = []
    for trace_path in sorted((run_dir / "llm_traces").glob("*.json")):
        trace = _read_json(trace_path, {})
        if trace.get("status") == "split":
            continue
        pack_path = run_dir / "context_packs" / f"{trace_path.stem}.json"
        section_path = run_dir / "public_docs" / "sections" / f"{trace_path.stem}.md"
        if not pack_path.exists() or not section_path.exists():
            if trace.get("status") == "failed":
                failed.append({"slice_id": trace_path.stem, "error": "missing validated section"})
            continue
        pack = _read_json(pack_path, {})
        endpoint_ids = [str(item.get("endpoint_id")) for item in pack.get("endpoints_ready", [])]
        ready_endpoint_ids = [endpoint_id for endpoint_id in endpoint_ids if endpoint_id in ready_by_id]
        if not ready_endpoint_ids:
            continue
        strict_pack = dict(pack)
        strict_pack["endpoints_ready"] = [ready_by_id[endpoint_id].to_dict() for endpoint_id in ready_endpoint_ids]
        sanitized = _sanitize_section(section_path.read_text(encoding="utf-8"))
        if sanitized:
            trace["status"] = "completed"
            trace["reconciled_endpoint_ids"] = ready_endpoint_ids
            trace_path.write_text(json.dumps(trace, indent=2, ensure_ascii=True), encoding="utf-8")
            completed.append(trace_path.stem)
        else:
            failed.append({"slice_id": trace_path.stem, "error": "no_safe_introductory_content"})
    (run_dir / "completed_slices.json").write_text(json.dumps({"slices": sorted(completed)}, indent=2, ensure_ascii=True), encoding="utf-8")
    (run_dir / "failed_slices.json").write_text(json.dumps({"slices": failed}, indent=2, ensure_ascii=True), encoding="utf-8")
    (run_dir / "pending_slices.json").write_text(json.dumps({"slices": []}, indent=2, ensure_ascii=True), encoding="utf-8")


def _write_internal_inventory(run_dir: Path, contracts: list[EndpointContract]) -> None:
    path = run_dir / "internal_evidence" / "api-inventory.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        f"# {_project_name(run_dir)} Technical API Inventory",
        "",
        "This file is internal evidence and is not the integration deliverable.",
        "",
        "| Status | Method | Path | Auth evidence | Status evidence | Request schema | Response schema | Missing | Source |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for item in sorted(contracts, key=lambda value: (value.absolute_path, value.method)):
        lines.append(
            f"| {item.publish_status} | `{item.method}` | `{item.absolute_path}` | {item.auth_evidence} | "
            f"{item.status_evidence} | {item.request_schema_evidence} | {item.response_schema_evidence} | "
            f"{', '.join(item.missing) or '-'} | `{item.source_file}:{item.line or ''}` |"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _update_recovery_state(run_dir: Path, report: dict[str, Any]) -> None:
    ui_path = run_dir / "ui_state.json"
    ui = _read_json(ui_path, {})
    failed = _read_json(run_dir / "failed_slices.json", {"slices": []}).get("slices", [])
    pending = _read_json(run_dir / "pending_slices.json", {"slices": []}).get("slices", [])
    if report.get("document_status") == "DRAFT":
        status, stage = "assembly_failed", "assembly_failed"
    elif failed or pending:
        status, stage = "llm_incomplete", "llm"
    else:
        status, stage = "completed", "complete"
    ui["status"] = status
    ui["stage"] = stage
    ui_path.write_text(json.dumps(ui, indent=2, ensure_ascii=True), encoding="utf-8")
    gate = {
        "ok": status == "completed",
        "status": status,
        "final_document_ok": report["ok"],
        "document_status": report.get("document_status"),
        "download_allowed": report.get("download_allowed", False),
        "llm_failed": len(failed),
        "llm_pending": len(pending),
        "published_endpoints": report["published_endpoints"],
        "degraded_endpoints": report["degraded_endpoints"],
        "excluded_endpoints": report["excluded_endpoints"],
    }
    (run_dir / "final_quality_gate.json").write_text(json.dumps(gate, indent=2, ensure_ascii=True), encoding="utf-8")


def _canonical_known_path(path: str, allowed_paths: set[str]) -> str | None:
    """Resolve a prose path to a real endpoint, tolerating a dropped closing
    brace on a path variable (a common LLM typo). Never accepts an invented path.
    """
    if path in allowed_paths:
        return path
    unclosed = path.count("{") - path.count("}")
    if unclosed > 0:
        repaired = path + ("}" * unclosed)
        if repaired in allowed_paths:
            return repaired
    return None


def _well_formed_path(path: str) -> bool:
    if path.count("{") != path.count("}"):
        return False
    return all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", value) for value in re.findall(r"\{([^}]*)\}", path))


def _load_contracts(path: Path) -> list[EndpointContract]:
    allowed = {item.name for item in fields(EndpointContract)}
    return [
        EndpointContract(**{key: value for key, value in item.items() if key in allowed})
        for item in _read_json(path, {"endpoints": []}).get("endpoints", [])
    ]


def _contracts_from_rows(rows: list[dict[str, Any]]) -> list[EndpointContract]:
    allowed = {item.name for item in fields(EndpointContract)}
    return [EndpointContract(**{key: value for key, value in item.items() if key in allowed}) for item in rows]


def _line_for(content: str, needle: str) -> int:
    for index, line in enumerate(content.splitlines(), start=1):
        if needle in line:
            return index
    return 0


def _load_examples(run_dir: Path) -> dict[str, dict[str, Any]]:
    """Load the deterministically generated request/response examples, if any."""
    path = run_dir / "examples.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    examples = data.get("examples", data)
    return examples if isinstance(examples, dict) else {}


# Provenance labels for example bodies. "schema_derived" values are synthetic
# placeholders built from the extracted schema shape; "openapi"/"real" values are
# lifted from contract evidence (@Schema(example=), @ApiResponse). The label is
# shown verbatim so integrators never mistake a placeholder for a real payload.
_EXAMPLE_SOURCE_LABEL = {
    "schema_derived": "Ejemplo sintético derivado de la forma del esquema extraído — "
    "validá cada valor contra el contrato real antes de usarlo en producción.",
    "openapi": "Ejemplo tomado del contrato (OpenAPI / @Schema example).",
    "real": "Ejemplo tomado del contrato de origen.",
}


def _render_example_block(item: EndpointContract, example: dict[str, Any]) -> list[str]:
    """Render an example as curl + request/response JSON blocks (no heading).

    The caller renders the endpoint heading; this returns only the example body so
    it can be embedded inside a per-operation detail block.
    """
    source = str(example.get("source") or "schema_derived")
    label = _EXAMPLE_SOURCE_LABEL.get(source, _EXAMPLE_SOURCE_LABEL["schema_derived"])
    lines = [f"> {label}", ""]
    curl = example.get("curl")
    if curl:
        lines.extend(["**Solicitud (curl)**", "", "```bash", str(curl), "```", ""])
    request_body = example.get("request_body")
    if request_body is not None:
        lines.extend(
            ["**Cuerpo de la solicitud**", "", "```json", json.dumps(request_body, indent=2, ensure_ascii=False), "```", ""]
        )
    response_body = example.get("response_body")
    if response_body is not None:
        lines.extend(
            ["**Cuerpo de la respuesta**", "", "```json", json.dumps(response_body, indent=2, ensure_ascii=False), "```", ""]
        )
    return lines


def _describe_operation(item: EndpointContract) -> str:
    """A short, factual Spanish descriptor for an operation, from method + resource.

    This is a deterministic fallback descriptor; the rich semantic explanation of
    each operation lives in the LLM "Cómo integrar" narrative for the domain.
    """
    tail = item.absolute_path.rsplit("/", 1)[-1]
    if ":" in tail:
        action = tail.rsplit(":", 1)[-1]
        return f"Ejecuta la operación `{action}` sobre el recurso de pagos."
    segments = [s for s in item.absolute_path.split("/") if s and not s.startswith("{")]
    resource = segments[-1] if segments else "el recurso"
    verb = {
        "GET": "Consulta",
        "POST": "Crea",
        "PUT": "Actualiza",
        "PATCH": "Actualiza",
        "DELETE": "Elimina",
    }.get(item.method, "Opera sobre")
    return f"{verb} `{resource}`."


_SCHEMA_PROVENANCE_ES = {
    "openapi": "contrato OpenAPI",
    "semantic": "contrato semántico (Bean Validation / serializador)",
}


def _md_cell(text: str) -> str:
    return str(text or "").replace("|", "\\|").replace("\n", " ").strip()


def _load_error_catalog(run_dir: Path) -> list[dict[str, Any]]:
    path = run_dir / "business_error_catalog.json"
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []
    errors = data.get("errors") if isinstance(data, dict) else data
    return errors if isinstance(errors, list) else []


def _error_catalog_table(error_catalog: list[dict[str, Any]]) -> list[str]:
    if not error_catalog:
        return []
    lines = [
        "### Catálogo de errores de negocio",
        "",
        "Códigos de aplicación emitidos por el manejador global de excepciones y los responders de seguridad.",
        "",
        "| Código | HTTP | Categoría | Excepción | Mensaje |",
        "| --- | --- | --- | --- | --- |",
    ]
    for row in error_catalog:
        status = row.get("http_status")
        status_cell = f"{status} {row.get('http_status_name') or ''}".strip() if status else "—"
        exceptions = row.get("exceptions") or []
        exception_cell = ", ".join(name.rsplit(".", 1)[-1] for name in exceptions) or "—"
        message = _md_cell(row.get("message", "")) or "—"
        lines.append(
            f"| `{row.get('code', '')}` | {status_cell} | {row.get('category', '—')} | {exception_cell} | {message} |"
        )
    lines.append("")
    return lines


def _schema_field_table(schema: SchemaDefinition) -> list[str]:
    verified = schema.source in {"openapi", "semantic"}
    provenance = _SCHEMA_PROVENANCE_ES.get(schema.source, "DTO de Java (evidencia de respaldo)")
    lines = [
        f"_Procedencia: **{provenance}**._",
        "",
        "| Campo | Tipo | Requerido | Descripción | Valores permitidos | Restricciones |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for field in schema.fields[:40]:
        required = ("sí" if field.required else "no") if verified else "no verificado"
        constraints = _md_cell(getattr(field, "constraints", "")) or "—"
        description = _md_cell(getattr(field, "description", "")) or "—"
        allowed = list(getattr(field, "allowed_values", ()) or ())
        example = getattr(field, "example", "")
        if allowed:
            allowed_cell = ", ".join(f"`{value}`" for value in allowed)
        elif example:
            allowed_cell = f"ej.: `{_md_cell(example)}`"
        else:
            allowed_cell = "—"
        lines.append(f"| {field.name} | {field.type} | {required} | {description} | {allowed_cell} | {constraints} |")
    if len(schema.fields) > 40:
        lines.append(f"| … | {len(schema.fields) - 40} campos adicionales omitidos | — | — | — | — |")
    lines.append("")
    return lines


def _nested_schema_closure(roots: set[str], schemas: dict[str, SchemaDefinition]) -> set[str]:
    from .dto_catalog import referenced_schema_types, resolve_index

    index = resolve_index(schemas)
    collected: set[str] = set()
    queue = list(roots)
    while queue:
        name = queue.pop()
        if name in collected or name not in schemas:
            continue
        collected.add(name)
        for field in schemas[name].fields:
            for referenced in referenced_schema_types(field.type or ""):
                target = referenced if referenced in schemas else index.get(referenced) or index.get(referenced.split(".")[-1])
                if target and target not in collected:
                    queue.append(target)
    return collected


def _render_endpoint_detail(
    item: EndpointContract,
    schemas: dict[str, SchemaDefinition],
    example: dict[str, Any] | None,
) -> list[str]:
    lines = [f"#### `{item.method} {item.absolute_path}`", "", _describe_operation(item), ""]
    lines.append(f"- **Autenticación:** {item.auth_evidence}")
    lines.append(f"- **Códigos de estado:** {', '.join(item.status_codes) or '—'}")
    lines.append(f"- **Errores:** {', '.join(item.error_status_codes) or '—'}")
    lines.append("")
    rendered: set[str] = set()
    if item.request_schema and item.request_schema in schemas:
        lines.append(f"**Cuerpo de la solicitud** — `{item.request_schema}`")
        lines.append("")
        lines.extend(_schema_field_table(schemas[item.request_schema]))
        rendered.add(item.request_schema)
    if item.response_schema and item.response_schema in schemas:
        lines.append(f"**Cuerpo de la respuesta** — `{item.response_schema}`")
        lines.append("")
        lines.extend(_schema_field_table(schemas[item.response_schema]))
        rendered.add(item.response_schema)
    # Expand nested DTOs referenced by the root schemas so types such as
    # MerchantInfoDetails / AmountDetails are defined, not just referenced.
    nested = sorted(_nested_schema_closure(rendered, schemas) - rendered)
    if nested:
        lines.append("**Esquemas anidados**")
        lines.append("")
        for name in nested:
            lines.append(f"_`{name}`_")
            lines.append("")
            lines.extend(_schema_field_table(schemas[name]))
    if example:
        lines.append("**Ejemplo**")
        lines.append("")
        lines.extend(_render_example_block(item, example))
    return lines


def _mermaid_flow(items: list[EndpointContract]) -> list[str]:
    """A deterministic sequence diagram of a typical call flow for the domain.

    Ordered auth → writes → reads. Labels use method + resource (no leading-slash
    path) so they are illustrative and never parsed as contract path claims.
    """
    def _resource(item: EndpointContract) -> str:
        tail = item.absolute_path.rsplit("/", 1)[-1]
        if ":" in tail:
            return tail.rsplit(":", 1)[-1]
        segs = [s for s in item.absolute_path.split("/") if s and not s.startswith("{")]
        return segs[-1] if segs else "operación"

    def _rank(item: EndpointContract) -> int:
        path = item.absolute_path.lower()
        if "auth" in path or "token" in path:
            return 0
        return 1 if item.method in {"POST", "PUT", "PATCH", "DELETE"} else 2

    ordered = sorted(items, key=lambda it: (_rank(it), it.absolute_path, it.method))
    lines = ["### Diagrama de flujo", "", "```mermaid", "sequenceDiagram", "    actor C as Integrador", "    participant API as API"]
    for item in ordered:
        ok = next((c for c in item.status_codes if c.startswith("2")), "200")
        lines.append(f"    C->>API: {item.method} {_resource(item)}")
        lines.append(f"    API-->>C: {ok}")
    lines.extend(["```", ""])
    return lines


def _execution_mermaid_flow(context: dict[str, Any]) -> list[str]:
    edges = context.get("edges") or []
    if not edges:
        return []
    nodes = {str(node.get("id")): node for node in context.get("nodes") or []}
    lines = ["### Diagrama de ejecución interna", "", "```mermaid", "flowchart TD"]
    emitted = 0
    for edge in edges[:20]:
        source = str(edge.get("source") or "")
        target = str(edge.get("target") or "")
        if not source or not target:
            continue
        source_id = _mermaid_node_id(source)
        target_id = _mermaid_node_id(target)
        source_label = _mermaid_label(nodes.get(source, {"id": source}))
        target_label = _mermaid_label(nodes.get(target, {"id": target}))
        relation = "throws" if edge.get("relation") == "throws" else str(edge.get("call_name") or edge.get("relation") or "calls")
        if edge.get("needs_review"):
            relation = f"{relation} [revisar]"
        lines.append(f"    {source_id}[\"{source_label}\"] -->|\"{_mermaid_edge_label(relation)}\"| {target_id}[\"{target_label}\"]")
        emitted += 1
    if emitted == 0:
        return []
    if context.get("truncated"):
        lines.append('    TRUNCATED["Contexto truncado"]')
    lines.extend(["```", ""])
    return lines


def _mermaid_node_id(value: str) -> str:
    import hashlib

    return "N" + hashlib.sha1(value.encode("utf-8")).hexdigest()[:10]


def _mermaid_label(node: dict[str, Any]) -> str:
    label = str(node.get("name") or node.get("qualified_name") or node.get("id") or "node")
    source = str(node.get("source_file") or "")
    line = node.get("line")
    if source and line:
        # Mermaid 11 renders a literal "\n" as text and rejects raw backslashes
        # inside quoted labels; use an explicit <br/> for the line break instead.
        label = f"{label}<br/>{source}:{line}"
    return label.replace('"', '\\"')


def _mermaid_edge_label(value: str) -> str:
    # The caller wraps this in double quotes, so brackets/colons in the label
    # (e.g. "ok [revisar]") parse safely; we only neutralize the quote/pipe chars.
    return value.replace("|", "/").replace("\n", " ").replace('"', "'")


def _draft_banner(errors: list[dict[str, Any]]) -> str:
    lines = [
        "> [!WARNING]",
        "> DRAFT: deterministic final validation found contractual errors.",
    ]
    for item in errors[:20]:
        lines.append(f"> - Line {item.get('line', 0)}: {item.get('type')} — {item.get('value')}")
    return "\n".join(lines) + "\n\n"


def _without_pending_coverage(content: str) -> str:
    result: list[str] = []
    skipping = False
    for line in content.splitlines():
        if line.startswith("### Cobertura pendiente") or line.startswith("## Limitaciones conocidas"):
            skipping = True
            continue
        if skipping and line.startswith("#"):
            skipping = False
        # Drop draft-banner annotation lines (see _draft_banner). They quote the
        # tool's own prior validation errors — re-scanning them would let a saved
        # draft re-fail on its own embedded report (a feedback loop).
        if line.lstrip().startswith("> - Line "):
            continue
        if not skipping:
            result.append(line)
    return "\n".join(result)


def _load_schemas(path: Path) -> dict[str, SchemaDefinition]:
    result: dict[str, SchemaDefinition] = {}
    for name, item in _read_json(path, {"schemas": {}}).get("schemas", {}).items():
        schema_fields = [
            SchemaField(
                name=str(field.get("name") or ""),
                type=str(field.get("type") or "unknown"),
                required=bool(field.get("required")),
                source=str(field.get("source") or item.get("source") or "java"),
                constraints=str(field.get("constraints") or ""),
                description=str(field.get("description") or ""),
                example=str(field.get("example") or ""),
                allowed_values=tuple(str(value) for value in field.get("allowed_values") or ()),
            )
            for field in item.get("fields", [])
        ]
        result[name] = SchemaDefinition(
            name=str(item.get("name") or name),
            source_file=str(item.get("source_file") or ""),
            source=str(item.get("source") or "java"),
            fields=schema_fields,
        )
    return result


def _project_name(run_dir: Path) -> str:
    metadata = _read_json(run_dir / "metadata.json", {})
    ui = _read_json(run_dir / "ui_state.json", {})
    return str(metadata.get("repo_name") or ui.get("repo_name") or run_dir.name)


def _documentation_type(run_dir: Path) -> str:
    """Read the documentation type chosen for this run (integration | complete)."""
    ui = _read_json(run_dir / "ui_state.json", {})
    doc_type = str((ui.get("config") or {}).get("documentation_type") or "integration").lower()
    return "complete" if doc_type == "complete" else "integration"


def _read_json(path: Path, fallback: Any) -> Any:
    if not path.exists():
        return fallback
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return fallback
