from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from mars_docagent.models import EndpointContract, SchemaDefinition
from mars_docagent.publication_gate import _schema_known
from mars_docagent.snapshots import load_contract_snapshot


def write_slice_sections_and_claims(
    slices: list[dict[str, Any]],
    contracts: list[EndpointContract],
    schemas: dict[str, SchemaDefinition],
    examples: dict[str, dict[str, Any]],
    output_dir: Path,
) -> dict[str, Any]:
    sections_dir = output_dir / "public_docs" / "sections"
    claims_dir = output_dir / "slice_claims"
    sections_dir.mkdir(parents=True, exist_ok=True)
    claims_dir.mkdir(parents=True, exist_ok=True)
    contract_by_id = {item.endpoint_id: item for item in contracts}
    all_claims: list[dict[str, Any]] = []

    for item in slices:
        slice_contracts = [contract_by_id[endpoint_id] for endpoint_id in item["endpoint_ids"] if endpoint_id in contract_by_id]
        section = _render_slice_section(item, slice_contracts, schemas, examples)
        (sections_dir / f"{item['slice_id']}.md").write_text(section, encoding="utf-8")
        claims = _claims_for_slice(item["slice_id"], slice_contracts)
        (claims_dir / f"{item['slice_id']}.json").write_text(json.dumps({"claims": claims}, indent=2, ensure_ascii=True), encoding="utf-8")
        all_claims.extend(claims)

    _write_claims_sqlite(output_dir / "claims.sqlite", all_claims)
    report = validate_claims(all_claims, contracts, schemas)
    (output_dir / "coherence_report.json").write_text(json.dumps(report, indent=2, ensure_ascii=True), encoding="utf-8")
    (output_dir / "cross_reference_map.json").write_text(json.dumps(_cross_reference(all_claims), indent=2, ensure_ascii=True), encoding="utf-8")
    return report


def validate_claims(claims: list[dict[str, Any]], contracts: list[EndpointContract], schemas: dict[str, SchemaDefinition]) -> dict[str, Any]:
    contract_by_id = {item.endpoint_id: item for item in contracts}
    errors: list[dict[str, Any]] = []
    seen_endpoint_claims: set[tuple[str, str, str]] = set()
    for claim in claims:
        endpoint_id = str(claim.get("endpoint_id") or "")
        contract = contract_by_id.get(endpoint_id)
        if not contract:
            errors.append({"claim_id": claim.get("claim_id"), "error": "endpoint_not_found"})
            continue
        if contract.publish_status != "ready":
            errors.append({"claim_id": claim.get("claim_id"), "error": "endpoint_not_ready", "endpoint_id": endpoint_id})
        if contract.visibility in {"internal", "test", "admin"}:
            errors.append({"claim_id": claim.get("claim_id"), "error": "internal_endpoint_leaked", "endpoint_id": endpoint_id})
        claim_type = claim.get("type")
        value = claim.get("value")
        if claim_type == "path" and value != contract.absolute_path:
            errors.append({"claim_id": claim.get("claim_id"), "error": "path_mismatch"})
        if claim_type == "method" and value != contract.method:
            errors.append({"claim_id": claim.get("claim_id"), "error": "method_mismatch"})
        if claim_type in {"request_schema", "response_schema"} and value and not _schema_known(str(value), schemas):
            errors.append({"claim_id": claim.get("claim_id"), "error": "schema_not_found", "schema": value})
        if claim_type == "status" and value not in contract.status_codes:
            errors.append({"claim_id": claim.get("claim_id"), "error": "status_not_declared", "status": value})
        key = (endpoint_id, str(claim_type), str(value))
        if key in seen_endpoint_claims and claim_type in {"path", "method", "auth"}:
            errors.append({"claim_id": claim.get("claim_id"), "error": "duplicate_claim", "endpoint_id": endpoint_id, "type": claim_type})
        seen_endpoint_claims.add(key)
    return {"ok": not errors, "claim_count": len(claims), "errors": errors}


def validate_claims_against_snapshot(
    claims: list[dict[str, Any]],
    snapshot_path: Path,
    schemas: dict[str, SchemaDefinition],
) -> dict[str, Any]:
    from dataclasses import fields

    snapshot = load_contract_snapshot(snapshot_path)
    allowed = {item.name for item in fields(EndpointContract)}
    contracts = [
        EndpointContract(**{key: value for key, value in row.items() if key in allowed})
        for row in snapshot.get("contracts", [])
    ]
    report = validate_claims(claims, contracts, schemas)
    return {**report, "contract_version": snapshot["contract_version"]}


def validate_functional_references(
    claim_ids: list[str],
    system_understanding: dict[str, Any],
) -> dict[str, Any]:
    claims = {
        str(item.get("claim_id")): item
        for key in ("systems", "components", "public_surfaces", "functional_areas", "flows", "data_concepts", "external_dependencies")
        for item in system_understanding.get(key, [])
        if isinstance(item, dict) and item.get("claim_id")
    }
    errors: list[dict[str, str]] = []
    for claim_id in claim_ids:
        claim = claims.get(claim_id)
        if not claim:
            errors.append({"claim_id": claim_id, "error": "functional_claim_not_found"})
        elif claim.get("status") not in {"observed", "supported"}:
            errors.append({"claim_id": claim_id, "error": "functional_claim_not_publishable", "status": str(claim.get("status"))})
        elif not claim.get("evidence"):
            errors.append({"claim_id": claim_id, "error": "functional_claim_without_evidence"})
    return {"ok": not errors, "claim_count": len(claim_ids), "errors": errors}


def _render_slice_section(
    item: dict[str, Any],
    contracts: list[EndpointContract],
    schemas: dict[str, SchemaDefinition],
    examples: dict[str, dict[str, Any]],
) -> str:
    lines = [f"# {item['domain'].title()} API", "", f"Slice ID: `{item['slice_id']}`", ""]
    lines.extend(["| Method | Path | Auth | Request | Response | Status | Evidence |", "| --- | --- | --- | --- | --- | --- | --- |"])
    for contract in contracts:
        lines.append(
            f"| `{contract.method}` | `{contract.absolute_path}` | {contract.auth or '-'} | {contract.request_schema or 'sin body'} | {contract.response_schema or '-'} | {', '.join(contract.status_codes)} | `{contract.endpoint_id}` |"
        )
    schema_names = sorted({name for contract in contracts for name in (contract.request_schema, contract.response_schema) if name and name in schemas})
    if schema_names:
        lines.extend(["", "## Schemas", ""])
        for name in schema_names:
            schema = schemas[name]
            lines.append(f"### {name}")
            lines.append("")
            lines.extend(["| Field | Type | Required |", "| --- | --- | --- |"])
            for field in schema.fields:
                lines.append(f"| {field.name} | {field.type} | {'yes' if field.required else 'no'} |")
            lines.append("")
    slice_examples = [examples[contract.endpoint_id] for contract in contracts if contract.endpoint_id in examples]
    if slice_examples:
        lines.extend(["## Examples", ""])
        for contract in contracts:
            example = examples.get(contract.endpoint_id)
            if not example:
                continue
            lines.extend([f"### {contract.method} {contract.absolute_path}", "", "```bash", str(example.get("curl") or ""), "```", ""])
    limitations = item.get("non_publishable_limitations") or []
    if limitations:
        lines.extend(["## Limitations", ""])
        for limitation in limitations:
            lines.append(f"- `{limitation['method']} {limitation['absolute_path']}` remains `{limitation['publish_status']}`: {', '.join(limitation.get('missing') or []) or 'not publicable'}.")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _claims_for_slice(slice_id: str, contracts: list[EndpointContract]) -> list[dict[str, Any]]:
    claims: list[dict[str, Any]] = []
    for contract in contracts:
        base = {"slice_id": slice_id, "endpoint_id": contract.endpoint_id, "source_artifacts": ["endpoint_contract_matrix.json"]}
        claims.extend(
            [
                {**base, "claim_id": f"{slice_id}:{contract.endpoint_id}:endpoint", "type": "endpoint", "value": f"{contract.method} {contract.absolute_path}"},
                {**base, "claim_id": f"{slice_id}:{contract.endpoint_id}:path", "type": "path", "value": contract.absolute_path},
                {**base, "claim_id": f"{slice_id}:{contract.endpoint_id}:method", "type": "method", "value": contract.method},
                {**base, "claim_id": f"{slice_id}:{contract.endpoint_id}:auth", "type": "auth", "value": contract.auth},
            ]
        )
        for schema_type, schema in (("request_schema", contract.request_schema), ("response_schema", contract.response_schema)):
            if schema:
                claims.append({**base, "claim_id": f"{slice_id}:{contract.endpoint_id}:{schema_type}", "type": schema_type, "value": schema, "source_artifacts": ["endpoint_contract_matrix.json", "schema_catalog.json"]})
        for status in contract.status_codes:
            claims.append({**base, "claim_id": f"{slice_id}:{contract.endpoint_id}:status:{status}", "type": "status", "value": status})
        if contract.test_evidence != "none":
            claims.append({**base, "claim_id": f"{slice_id}:{contract.endpoint_id}:test", "type": "test", "value": contract.test_evidence, "source_artifacts": ["test_evidence.json"]})
    return claims


def _write_claims_sqlite(path: Path, claims: list[dict[str, Any]]) -> None:
    if path.exists():
        path.unlink()
    with sqlite3.connect(path) as conn:
        conn.execute(
            """
            create table claims (
                claim_id text primary key,
                slice_id text not null,
                endpoint_id text not null,
                type text not null,
                value text,
                source_artifacts text not null
            )
            """
        )
        conn.executemany(
            "insert into claims(claim_id, slice_id, endpoint_id, type, value, source_artifacts) values (?, ?, ?, ?, ?, ?)",
            [
                (
                    str(claim["claim_id"]),
                    str(claim["slice_id"]),
                    str(claim["endpoint_id"]),
                    str(claim["type"]),
                    "" if claim.get("value") is None else str(claim.get("value")),
                    json.dumps(claim.get("source_artifacts", []), ensure_ascii=True),
                )
                for claim in claims
            ],
        )
        conn.commit()


def _cross_reference(claims: list[dict[str, Any]]) -> dict[str, Any]:
    refs: dict[str, list[str]] = {}
    for claim in claims:
        refs.setdefault(str(claim["endpoint_id"]), []).append(str(claim["claim_id"]))
    return {"endpoints": {key: sorted(value) for key, value in sorted(refs.items())}}
