from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .context_packer import build_context_packs
from .dto_catalog import build_dto_catalog
from .error_catalog import write_error_catalog
from .example_generator import generate_examples
from .models import EndpointContract, SchemaDefinition, SchemaField
from .publishability import PublishabilityConfig, classify_endpoint, resolve_publish_status
from .semantic_pipeline import run_semantic_extraction
from .slicing import build_documentation_slices
from .snapshots import write_contract_snapshot


USEFUL_REQUEST = {"complete", "command_json", "multipart", "primitive", "binary"}
USEFUL_RESPONSE = {"complete"}


def overlay_semantic_contracts(
    run_dir: Path,
    repo: Path,
    *,
    java_executable: Path,
    timeout_seconds: int = 900,
    publishability: PublishabilityConfig | None = None,
) -> dict[str, Any]:
    """Replace the Repo Manager 1.0 contract artifacts in ``run_dir`` with the Repo Manager 1.0 semantic
    ones so downstream slicing/writing/assembly publish from the strong,
    path-agnostic semantic extraction instead of the legacy regex gate.
    """
    publishability = publishability or PublishabilityConfig()
    extraction_dir = run_dir / "semantic"
    result = run_semantic_extraction(repo, extraction_dir, java_executable=java_executable, timeout_seconds=timeout_seconds)

    endpoints = _read(extraction_dir / "endpoints.json")
    request = _by_key(_read(extraction_dir / "request_contracts.json"))
    response = _by_key(_read(extraction_dir / "response_contracts.json"))
    security = _by_key(_read(extraction_dir / "security_contracts.json"))
    errors = _by_key(_read(extraction_dir / "error_contracts.json"))

    schemas = _merge_dto_catalog(_schemas(request, response), build_dto_catalog(extraction_dir))
    contracts = [
        _contract(e, request, response, security, errors, schemas, publishability)
        for e in endpoints
    ]

    # Phase 4: auditable, fail-closed exclusions. Every endpoint the publishability
    # gate kept out of the docs is recorded with its reason and evidence.
    excluded = [
        {
            "endpoint_id": c.endpoint_id,
            "method": c.method,
            "path": c.absolute_path,
            "visibility": c.visibility,
            "publish_status": c.publish_status,
            "reason": (c.evidence[-1] if c.evidence else "non_public"),
            "source_file": c.source_file,
        }
        for c in contracts
        if c.publish_status == "internal_only"
    ]
    (run_dir / "publication_exclusions.json").write_text(
        json.dumps({"excluded": excluded, "count": len(excluded)}, indent=2, ensure_ascii=True),
        encoding="utf-8",
    )

    # Keep the API inventory the understanding loop reads in sync with the
    # publishability decision, so the Explorer/Analyst reason over the real
    # public surface and do not emit stale claims about excluded (test/infra)
    # endpoints. Built from the contracts (not by path-matching the legacy
    # inventory) so normalized custom-method paths are not dropped.
    public = [c for c in contracts if c.publish_status != "internal_only"]
    inventory_path = run_dir / "api_inventory.json"
    inventory = json.loads(inventory_path.read_text(encoding="utf-8")) if inventory_path.is_file() else {}
    inventory["endpoints"] = [
        {
            "method": c.method,
            "path": c.absolute_path,
            "source": "openapi" if c.openapi_verified else "java",
            "source_file": c.source_file,
            "line": c.line,
            "request_schema": c.request_schema,
            "response_schema": c.response_schema,
            "publish_status": c.publish_status,
        }
        for c in public
    ]
    inventory_path.write_text(json.dumps(inventory, indent=2, ensure_ascii=True), encoding="utf-8")

    # The repo fingerprint seeds the understanding loop's baseline "exposes N
    # operations" claim. Left at the pre-overlay count it disagrees with the
    # published surface, so the Analyst marks it 'contradicted' — a phantom
    # contradiction. Sync it to the real public surface count.
    fingerprint_path = run_dir / "repo_fingerprint.json"
    if fingerprint_path.is_file():
        fingerprint = json.loads(fingerprint_path.read_text(encoding="utf-8"))
        for surface in fingerprint.get("public_surfaces", []):
            if surface.get("kind") == "rest_api":
                surface["count"] = len(public)
        fingerprint_path.write_text(json.dumps(fingerprint, indent=2, ensure_ascii=True), encoding="utf-8")

    (run_dir / "endpoint_contract_matrix.json").write_text(
        json.dumps({"endpoints": [c.to_dict() for c in contracts]}, indent=2, ensure_ascii=True), encoding="utf-8"
    )
    # Re-derive the publication report/backlog/partial-evidence map from the same
    # enriched contracts. publication_gate wrote them earlier from the pre-overlay
    # contracts; left stale they disagree with this matrix about what is ready.
    from .publication_gate import write_publication_artifacts

    write_publication_artifacts(contracts, run_dir)
    (run_dir / "schema_catalog.json").write_text(
        json.dumps(
            {"schemas": {name: schema.to_dict() for name, schema in sorted(schemas.items())}},
            indent=2,
            ensure_ascii=True,
        ),
        encoding="utf-8",
    )
    # Business-error catalog: application error codes (e.g. APAY_*) emitted by the
    # exception-handling advice / security responders, with HTTP status and cause.
    write_error_catalog(extraction_dir, repo, run_dir)
    write_contract_snapshot(run_dir, contracts)
    from .functional_model import build_functional_model

    functional = build_functional_model(
        [c.to_dict() for c in contracts], product_name=repo.name
    )
    (run_dir / "functional_model.json").write_text(
        json.dumps(functional, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    examples = generate_examples(contracts, schemas, run_dir)
    from .example_validator import validate_examples

    example_report = validate_examples(
        examples,
        {c.endpoint_id: c.request_schema for c in contracts},
        {c.endpoint_id: c.response_schema for c in contracts},
        schemas,
    )
    (run_dir / "examples_validation.json").write_text(
        json.dumps(example_report, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    slices = build_documentation_slices(contracts, schemas, examples, run_dir)
    build_context_packs(slices, contracts, schemas, examples, run_dir)

    ready = [c for c in contracts if c.publish_status == "ready"]
    return {
        "pipeline_version": "1.0",
        "endpoints": len(contracts),
        "ready": len(ready),
        "excluded": len(excluded),
        "slices": len(slices),
        "schemas": len(schemas),
        "semantic_graph": result.semantic_graph,
        "coverage": result.coverage,
    }


def _contract(
    endpoint: dict[str, Any],
    request: dict[tuple[str, str], dict[str, Any]],
    response: dict[tuple[str, str], dict[str, Any]],
    security: dict[tuple[str, str], dict[str, Any]],
    errors: dict[tuple[str, str], dict[str, Any]],
    schemas: dict[str, SchemaDefinition],
    publishability: PublishabilityConfig,
) -> EndpointContract:
    method = endpoint["method"]
    path = endpoint["path"]
    key = (method, path)
    req = request.get(key, {})
    resp = response.get(key, {})
    sec = security.get(key, {})
    err = errors.get(key, {})

    request_schema = _useful_schema(req, USEFUL_REQUEST)
    response_schema = _useful_schema(resp, USEFUL_RESPONSE)
    is_write = method in {"POST", "PUT", "PATCH"}
    request_ok = (not is_write) or req.get("status") in USEFUL_REQUEST or req.get("status") == "none"
    response_ok = resp.get("status") in USEFUL_RESPONSE or resp.get("status") == "none"
    security_ok = bool(sec) and sec.get("status") != "unknown"

    success = str(err.get("success_status") or "200")
    error_codes = [str(p["http_status"]) for p in err.get("errors", []) if p.get("http_status")]
    status_codes = list(dict.fromkeys([success, *error_codes]))

    authenticated = bool(sec.get("authenticated"))
    public_unauth = bool(sec.get("public"))
    auth_value = "none" if public_unauth else (sec.get("authentication_mechanism") or "unknown")
    authz = sec.get("authorization") or {}

    missing: list[str] = []
    if path.count("{") != path.count("}") or not path.startswith("/"):
        missing.append("malformed_path")
    if not request_ok:
        missing.append("request_schema")
    if not response_ok:
        missing.append("response_schema")
    if not security_ok:
        missing.append("auth_or_explicit_no_auth")
    if not status_codes:
        missing.append("status_codes")
    contract_complete = not missing

    # Phase 1-3: publishability is decided from converging evidence (deployment
    # truth > provenance > path markers), not assumed "public". Non-public
    # endpoints (e.g. @RestController fixtures under src/test) are forced to
    # internal_only here, so the existing publish_status==ready filters in
    # slicing/packing exclude them at the single chokepoint.
    source = endpoint.get("source", "")
    source_file = endpoint.get("source_file", "")
    decision = classify_endpoint(
        method=method, path=path, source_file=source_file, source=source, config=publishability
    )
    publish_status = resolve_publish_status(decision.visibility, contract_complete)

    evidence = list(endpoint.get("source_file") and [f"{endpoint['source_file']}:{endpoint.get('line')}"] or [])
    evidence.extend(sec.get("evidence", [])[:2])
    if decision.reason:
        evidence.append(decision.reason)

    endpoint_id = hashlib.sha1(f"{method} {path} {source_file}".encode("utf-8")).hexdigest()[:16]
    return EndpointContract(
        endpoint_id=endpoint_id,
        method=method,
        path=path,
        absolute_path=path,
        visibility=decision.visibility,
        publish_status=publish_status,
        code_detected=source != "openapi",
        runtime_exposed=decision.is_public,
        openapi_verified=source == "openapi",
        partner_supported=decision.is_public,
        contract_complete=contract_complete,
        missing=missing,
        source_file=endpoint.get("source_file", ""),
        line=endpoint.get("line"),
        request_schema=request_schema,
        response_schema=response_schema,
        auth=auth_value,
        parameters=[],
        status_codes=status_codes,
        error_status_codes=error_codes,
        evidence=evidence,
        confidence="medium",
        auth_evidence="semantic_security" if authenticated else ("public" if public_unauth else "unknown"),
        status_evidence="semantic",
        request_schema_evidence="semantic" if request_schema else "none",
        response_schema_evidence="semantic" if response_schema else "none",
        example_eligible=bool(contract_complete and (request_schema or response_schema)),
    )


def _schemas(
    request: dict[tuple[str, str], dict[str, Any]],
    response: dict[tuple[str, str], dict[str, Any]],
) -> dict[str, SchemaDefinition]:
    schemas: dict[str, SchemaDefinition] = {}
    for contract in (*request.values(), *response.values()):
        name = contract.get("schema_name")
        if not name or contract.get("status") not in (USEFUL_REQUEST | USEFUL_RESPONSE):
            continue
        fields = [_schema_field(f) for f in contract.get("fields", []) if f.get("name")]
        source = _schema_source(contract)
        if name not in schemas or fields:
            schemas[name] = SchemaDefinition(name=name, source_file="semantic_ir", source=source, fields=fields)
    return schemas


def _merge_dto_catalog(
    semantic_schemas: dict[str, SchemaDefinition],
    dto_schemas: dict[str, SchemaDefinition],
) -> dict[str, SchemaDefinition]:
    """Overlay the IR-derived DTO catalog (descriptions/examples/allowed values
    plus nested types) onto the per-contract schemas, preferring the semantic
    contract's required/constraints/source evidence where it exists."""
    merged: dict[str, SchemaDefinition] = dict(dto_schemas)
    for name, contract_schema in semantic_schemas.items():
        dto_schema = dto_schemas.get(name)
        if dto_schema is None:
            merged[name] = contract_schema
            continue
        doc_by_name = {field.name: field for field in dto_schema.fields}
        fields = [_enrich_field(field, doc_by_name.get(field.name)) for field in contract_schema.fields]
        seen = {field.name for field in contract_schema.fields}
        # Keep documented fields the contract tracer did not surface (e.g. nested).
        fields.extend(field for field in dto_schema.fields if field.name not in seen)
        merged[name] = SchemaDefinition(
            name=name,
            source_file=contract_schema.source_file,
            source=contract_schema.source,
            fields=fields,
        )
    return merged


def _enrich_field(field: SchemaField, doc: SchemaField | None) -> SchemaField:
    if doc is None or not (doc.description or doc.example or doc.allowed_values):
        return field
    return SchemaField(
        name=field.name,
        type=field.type,
        required=field.required or doc.required,
        source=field.source,
        constraints=field.constraints,
        description=field.description or doc.description,
        example=field.example or doc.example,
        allowed_values=field.allowed_values or doc.allowed_values,
    )


def _schema_field(f: dict[str, Any]) -> SchemaField:
    enum_values = [str(v) for v in (f.get("enum_values") or [])]
    constraints: list[str] = []
    for rule in f.get("rules") or []:
        kind = rule.get("rule")
        value = rule.get("value")
        if kind == "required":
            continue
        if kind in {"min_length", "max_length", "minimum", "maximum", "min", "max", "exclusive_minimum"}:
            constraints.append(f"{kind}={value}")
        elif kind == "pattern":
            constraints.append(f"pattern={value}")
        elif kind == "format":
            constraints.append(f"format={value}")
    if enum_values:
        constraints.append("enum: " + ", ".join(enum_values))
    return SchemaField(
        name=str(f["name"]),
        type=str(f.get("type") or "unknown"),
        required=bool(f.get("required")),
        source="semantic",
        constraints="; ".join(constraints),
    )


def _schema_source(contract: dict[str, Any]) -> str:
    # A schema is "openapi"-grade when its field rules cite an OpenAPI document,
    # otherwise it is semantic (Bean Validation / serializer evidence).
    for field in contract.get("fields", []):
        for rule in field.get("rules") or []:
            if str(rule.get("source")) == "openapi_schema":
                return "openapi"
    return "semantic"


def _useful_schema(contract: dict[str, Any], useful: set[str]) -> str | None:
    if contract.get("status") in useful and contract.get("schema_name"):
        return str(contract["schema_name"])
    return None


def _by_key(rows: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    return {(r["endpoint_method"], r["endpoint_path"]): r for r in rows}


def _read(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return json.loads(path.read_text(encoding="utf-8"))
