from __future__ import annotations

import json
from pathlib import Path

from mars_docagent.models import EndpointContract, SchemaDefinition, SchemaField


def render_outputs(
    contracts: list[EndpointContract],
    output_dir: Path,
    project_name: str,
    schemas: dict[str, SchemaDefinition] | None = None,
    examples: dict[str, dict[str, object]] | None = None,
    documentation_type: str = "integration",
) -> None:
    schemas = schemas or {}
    examples = examples or {}
    public_dir = output_dir / "public_docs"
    internal_dir = output_dir / "internal_evidence"
    public_dir.mkdir(parents=True, exist_ok=True)
    internal_dir.mkdir(parents=True, exist_ok=True)
    (public_dir / "api-reference.md").write_text(
        f"# {project_name} API Documentation\n\n"
        "The final integration guide is assembled only after LLM sections and the final document gate pass.\n",
        encoding="utf-8",
    )
    (public_dir / "authentication.md").write_text(_authentication_doc(contracts, project_name), encoding="utf-8")
    (public_dir / "errors.md").write_text(_errors_doc(contracts, project_name), encoding="utf-8")
    (public_dir / "examples.md").write_text(_examples_doc(contracts, project_name, examples), encoding="utf-8")
    (public_dir / "homologation-checklist.md").write_text(_homologation_checklist(contracts, project_name), encoding="utf-8")
    (internal_dir / "endpoint-inventory-full.md").write_text(_internal_inventory(contracts, project_name, schemas), encoding="utf-8")
    (internal_dir / "api-inventory.md").write_text(_internal_inventory(contracts, project_name, {}), encoding="utf-8")
    (internal_dir / "publication-backlog.md").write_text(_publication_backlog(contracts, project_name), encoding="utf-8")
    coherence_path = output_dir / "coherence_report.json"
    if coherence_path.exists():
        (internal_dir / "coherence-report.md").write_text(_coherence_report_markdown(coherence_path, project_name), encoding="utf-8")
    (public_dir / "index.html").write_text(_portal_index(contracts, project_name, documentation_type), encoding="utf-8")


def _public_api_reference(contracts: list[EndpointContract], project_name: str, schemas: dict[str, SchemaDefinition], examples: dict[str, dict[str, object]]) -> str:
    ready = [item for item in contracts if item.publish_status == "ready"]
    lines = [
        f"# {project_name} - Public API Reference",
        "",
        "This document only includes endpoints that passed the publication gate.",
        "",
    ]
    if not ready:
        lines.extend(
            [
                "No endpoints are ready for public publication yet.",
                "",
                "Check `internal_evidence/endpoint-inventory-full.md` and `publication_report.json` for missing evidence.",
            ]
        )
        return "\n".join(lines) + "\n"
    lines.extend(["| Method | Path | Auth | Request | Response | Status | Params | Evidence | Test Evidence |", "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"])
    for item in ready:
        evidence = "OpenAPI" if item.openapi_verified else "Source"
        params = _params_summary(item.parameters)
        status = ", ".join(item.status_codes) if item.status_codes else "-"
        lines.append(
            f"| `{item.method}` | `{item.path}` | {item.auth or '-'} | {item.request_schema or 'sin body'} | {item.response_schema or '-'} | {status} | {params} | {evidence} | {item.test_evidence} |"
        )
    schema_section = _schema_markdown_for_contracts(ready, schemas)
    if schema_section:
        lines.extend(["", "## Schemas", "", schema_section])
    examples_section = _examples_markdown_for_contracts(ready, examples)
    if examples_section:
        lines.extend(["", "## Examples", "", examples_section])
    return "\n".join(lines) + "\n"


def _internal_inventory(contracts: list[EndpointContract], project_name: str, schemas: dict[str, SchemaDefinition]) -> str:
    lines = [
        f"# {project_name} - Internal Endpoint Inventory",
        "",
        "This file is evidence, not public documentation.",
        "",
        "| Status | Visibility | Method | Path | Request | Response | HTTP | Test Evidence | Missing | Source |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for item in contracts:
        missing = ", ".join(item.missing) if item.missing else "-"
        source = f"{item.source_file}:{item.line}" if item.line else item.source_file
        status = ", ".join(item.status_codes) if item.status_codes else "-"
        lines.append(
            f"| {item.publish_status} | {item.visibility} | `{item.method}` | `{item.path}` | {item.request_schema or '-'} | {item.response_schema or '-'} | {status} | {item.test_evidence} | {missing} | `{source}` |"
        )
    if schemas:
        lines.extend(["", "## Schema Catalog", ""])
        for schema in sorted(schemas.values(), key=lambda item: item.name):
            lines.append(f"### {schema.name}")
            lines.append("")
            lines.extend(
                ["| Campo | Tipo | Requerido | Descripción | Valores permitidos |", "| --- | --- | --- | --- | --- |"]
            )
            for field in schema.fields:
                lines.append(_field_row(field))
            lines.append("")
    return "\n".join(lines) + "\n"


def _publication_backlog(contracts: list[EndpointContract], project_name: str) -> str:
    blocked = [item for item in contracts if item.publish_status != "ready"]
    lines = [
        f"# {project_name} - Publication Backlog",
        "",
        "This backlog lists the deterministic reasons that prevent endpoints from entering public documentation.",
        "",
    ]
    if not blocked:
        lines.append("No publication backlog. All cataloged endpoints are ready.")
        return "\n".join(lines) + "\n"
    lines.extend(["| Status | Method | Path | Action Needed | Source |", "| --- | --- | --- | --- | --- |"])
    for item in blocked:
        source = f"{item.source_file}:{item.line}" if item.line else item.source_file
        actions = ", ".join(_action_for_missing(reason) for reason in item.missing) if item.missing else _action_for_status(item.publish_status)
        lines.append(f"| {item.publish_status} | `{item.method}` | `{item.path}` | {actions} | `{source}` |")
    return "\n".join(lines) + "\n"


def _action_for_missing(reason: str) -> str:
    return {
        "absolute_public_path": "confirmar path absoluto publico",
        "auth_or_explicit_no_auth": "declarar auth o ausencia explicita",
        "request_schema": "resolver request schema",
        "response_schema": "resolver response schema",
        "status_codes": "resolver status codes",
    }.get(reason, reason)


def _action_for_status(status: str) -> str:
    return {
        "internal_only": "mantener fuera de documentacion publica",
        "blocked": "corregir evidencia minima",
        "partial": "completar contrato",
    }.get(status, "revisar")


def _params_summary(parameters: list[dict[str, object]]) -> str:
    if not parameters:
        return "-"
    parts = []
    for param in parameters:
        name = param.get("name") or "?"
        location = param.get("in") or "?"
        required = "req" if param.get("required") else "opt"
        parts.append(f"{location}:{name} ({required})")
    return "<br>".join(parts)


def _schema_markdown_for_contracts(contracts: list[EndpointContract], schemas: dict[str, SchemaDefinition]) -> str:
    roots = {name for item in contracts for name in (item.request_schema, item.response_schema) if name and name in schemas}
    names = sorted(_schema_closure(roots, schemas))
    blocks: list[str] = []
    for name in names:
        schema = schemas[name]
        blocks.append(f"### {schema.name}")
        blocks.append("")
        blocks.append(f"Source: `{schema.source_file}`")
        blocks.append("")
        blocks.extend(
            ["| Campo | Tipo | Requerido | Descripción | Valores permitidos |", "| --- | --- | --- | --- | --- |"]
        )
        for field in schema.fields:
            blocks.append(_field_row(field))
        blocks.append("")
    return "\n".join(blocks).strip()


def _field_row(field: SchemaField) -> str:
    description = _cell(getattr(field, "description", "") or field.constraints or "")
    allowed = list(getattr(field, "allowed_values", ()) or ())
    allowed_text = _cell(", ".join(f"`{value}`" for value in allowed)) if allowed else "-"
    example = getattr(field, "example", "")
    if example and allowed_text == "-":
        allowed_text = _cell(f"ej.: `{example}`")
    return f"| {field.name} | {field.type} | {'sí' if field.required else 'no'} | {description or '-'} | {allowed_text} |"


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ").strip()


def _schema_closure(roots: set[str], schemas: dict[str, SchemaDefinition]) -> set[str]:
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


def _examples_markdown_for_contracts(contracts: list[EndpointContract], examples: dict[str, dict[str, object]]) -> str:
    blocks: list[str] = []
    for contract in contracts:
        example = examples.get(contract.endpoint_id)
        if not example:
            continue
        blocks.append(f"### {contract.method} {contract.path}")
        blocks.append("")
        blocks.append("Schema-derived example. Validate values against the target environment before using it.")
        blocks.append("")
        blocks.append("```bash")
        blocks.append(str(example.get("curl") or ""))
        blocks.append("```")
        request_body = example.get("request_body")
        if request_body:
            blocks.extend(["", "Request body:", "", "```json", _json_dump(request_body), "```"])
        response_body = example.get("response_body")
        if response_body:
            blocks.extend(["", "Response body:", "", "```json", _json_dump(response_body), "```"])
        blocks.append("")
    return "\n".join(blocks).strip()


def _json_dump(value: object) -> str:
    return json.dumps(value, indent=2, ensure_ascii=True)


def _authentication_doc(contracts: list[EndpointContract], project_name: str) -> str:
    ready = [item for item in contracts if item.publish_status == "ready"]
    auth_values = sorted({item.auth or "unspecified" for item in ready})
    lines = [f"# {project_name} - Authentication", "", "This page is assembled from ready endpoint contracts only.", ""]
    if not ready:
        lines.append("No public authentication contract is ready yet.")
        return "\n".join(lines) + "\n"
    lines.extend(["| Auth mode | Endpoints |", "| --- | --- |"])
    for auth in auth_values:
        endpoints = [f"`{item.method} {item.absolute_path}`" for item in ready if (item.auth or "unspecified") == auth]
        lines.append(f"| {auth} | {'<br>'.join(endpoints)} |")
    return "\n".join(lines) + "\n"


def _errors_doc(contracts: list[EndpointContract], project_name: str) -> str:
    ready = [item for item in contracts if item.publish_status == "ready"]
    lines = [f"# {project_name} - Errors", "", "HTTP errors listed here come from extracted contracts.", ""]
    rows = [(item, code) for item in ready for code in item.error_status_codes]
    if not rows:
        lines.append("No error status codes were declared on ready endpoints.")
        return "\n".join(lines) + "\n"
    lines.extend(["| Endpoint | Status | Evidence |", "| --- | --- | --- |"])
    for item, code in rows:
        lines.append(f"| `{item.method} {item.absolute_path}` | {code} | `{item.endpoint_id}` |")
    return "\n".join(lines) + "\n"


def _examples_doc(contracts: list[EndpointContract], project_name: str, examples: dict[str, dict[str, object]]) -> str:
    ready = [item for item in contracts if item.publish_status == "ready"]
    lines = [f"# {project_name} - Examples", "", "Examples are generated deterministically from schemas and parameters.", ""]
    rendered = _examples_markdown_for_contracts(ready, examples)
    lines.append(rendered if rendered else "No generated examples are available.")
    return "\n".join(lines).rstrip() + "\n"


def _homologation_checklist(contracts: list[EndpointContract], project_name: str) -> str:
    ready = [item for item in contracts if item.publish_status == "ready"]
    lines = [f"# {project_name} - Homologation Checklist", "", "| Check | Evidence |", "| --- | --- |"]
    for item in ready:
        lines.append(f"| Validate `{item.method} {item.absolute_path}` with declared auth `{item.auth}` and statuses `{', '.join(item.status_codes)}`. | `{item.endpoint_id}` |")
    if not ready:
        lines.append("| No public endpoints ready. | publication_report.json |")
    return "\n".join(lines) + "\n"


def _coherence_report_markdown(path: Path, project_name: str) -> str:
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        report = {"ok": False, "errors": [{"error": "invalid_json"}]}
    lines = [f"# {project_name} - Coherence Report", "", f"Status: {'ok' if report.get('ok') else 'failed'}", "", f"Claims checked: {report.get('claim_count', 0)}", ""]
    errors = report.get("errors") or []
    if errors:
        lines.extend(["| Error | Claim |", "| --- | --- |"])
        for error in errors:
            lines.append(f"| {error.get('error')} | `{error.get('claim_id', '-')}` |")
    else:
        lines.append("No coherence errors detected.")
    return "\n".join(lines) + "\n"


_PORTAL_TEMPLATE = r"""<!doctype html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>__TITLE__ — Repo Manager</title>
  <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.9.0/styles/github.min.css">
  <style>
    body { font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; margin: 0; color: #172033; background: #f6f8fb; }
    header.top { background: #fff; border-bottom: 1px solid #dfe5ee; padding: 24px 28px; }
    header.top h1 { font-size: 26px; margin: 0 0 4px; }
    header.top p { color: #596275; margin: 0; font-size: 14px; }
    .stats { display: flex; gap: 12px; flex-wrap: wrap; margin: 14px 0 0; }
    .stat { background: #f6f8fb; border: 1px solid #dfe5ee; border-radius: 8px; padding: 8px 14px; font-size: 13px; color: #596275; }
    .stat strong { color: #2457c5; font-size: 18px; margin-right: 6px; }
    main { max-width: 960px; margin: 24px auto; padding: 40px 28px; background: #fff; border: 1px solid #dfe5ee; border-radius: 10px; }
    main h1 { font-size: 30px; } main h2 { margin-top: 34px; border-bottom: 2px solid #eef3fb; padding-bottom: 6px; }
    main h3 { margin-top: 26px; } main h4 { margin-top: 22px; color: #2457c5; }
    table { width: 100%; border-collapse: collapse; margin: 12px 0; }
    th, td { border: 1px solid #e8edf4; padding: 8px 10px; text-align: left; font-size: 14px; }
    th { background: #eef3fb; }
    code { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
    pre { background: #0d1117; color: #e6edf3; padding: 14px; border-radius: 8px; overflow: auto; }
    pre code { background: none; color: inherit; }
    :not(pre) > code { background: #eef3fb; padding: 2px 5px; border-radius: 4px; }
    blockquote { border-left: 4px solid #2457c5; margin: 12px 0; padding: 6px 14px; background: #f0f5ff; color: #3a455c; }
    .mermaid { background: #f6f8fb; border: 1px solid #dfe5ee; border-radius: 8px; padding: 14px; text-align: center; }
  </style>
</head>
<body>
  <header class="top">
    <h1>__TITLE__ — __SUBTITLE__</h1>
    <p>Documentación generada por Repo Manager (evidence-first). Solo incluye endpoints que superaron el control de publicación.</p>
    <div class="stats">
      <span class="stat"><strong>__READY__</strong>publicados</span>
      <span class="stat"><strong>__PARTIAL__</strong>parciales</span>
      <span class="stat"><strong>__INTERNAL__</strong>internos</span>
      <span class="stat"><strong>__BLOCKED__</strong>bloqueados</span>
    </div>
  </header>
  <main id="guide">Cargando la guía…</main>
  <script src="https://cdn.jsdelivr.net/npm/marked@4/marked.min.js"></script>
  <script src="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.9.0/highlight.min.js"></script>
  <script type="module">
    import mermaid from "https://cdn.jsdelivr.net/npm/mermaid@10/dist/mermaid.esm.min.mjs";
    const main = document.getElementById("guide");
    const renderer = new marked.Renderer();
    const baseCode = renderer.code.bind(renderer);
    renderer.code = (code, lang) => {
      if (lang === "mermaid") return '<div class="mermaid">' + code + '</div>';
      try { return '<pre><code class="hljs">' + hljs.highlight(code, { language: lang || "plaintext" }).value + '</code></pre>'; }
      catch (e) { return baseCode(code, lang); }
    };
    fetch("__GUIDE_FILE__")
      .then(r => r.ok ? r.text() : Promise.reject())
      .then(md => {
        main.innerHTML = marked.parse(md, { renderer });
        mermaid.initialize({ startOnLoad: false });
        mermaid.run();
      })
      .catch(() => {
        main.innerHTML = "<p>La guía todavía no está disponible. Se genera cuando el documento final supera el control de evidencia.</p>";
      });
  </script>
</body>
</html>
"""


def _portal_index(contracts: list[EndpointContract], project_name: str, documentation_type: str = "integration") -> str:
    ready = len([item for item in contracts if item.publish_status == "ready"])
    partial = len([item for item in contracts if item.publish_status == "partial"])
    internal = len([item for item in contracts if item.publish_status == "internal_only"])
    blocked = len([item for item in contracts if item.publish_status == "blocked"])
    subtitle = "Guía End-to-End" if documentation_type == "complete" else "Guía de Integración"
    guide_file = "end-to-end-guide.md" if documentation_type == "complete" else "integration-guide.md"
    return (
        _PORTAL_TEMPLATE.replace("__TITLE__", _escape_html(project_name))
        .replace("__SUBTITLE__", subtitle)
        .replace("__GUIDE_FILE__", guide_file)
        .replace("__READY__", str(ready))
        .replace("__PARTIAL__", str(partial))
        .replace("__INTERNAL__", str(internal))
        .replace("__BLOCKED__", str(blocked))
    )


def _escape_html(value: object) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )
