from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from mars_docagent.models import EndpointContract, SchemaDefinition


def generate_examples(contracts: list[EndpointContract], schemas: dict[str, SchemaDefinition], output_dir: Path) -> dict[str, dict[str, Any]]:
    examples = {
        contract.endpoint_id: _example_for_contract(contract, schemas)
        for contract in contracts
        if contract.publish_status == "ready" and contract.example_eligible
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "examples.json").write_text(json.dumps({"examples": examples}, indent=2, ensure_ascii=True), encoding="utf-8")
    return examples


def _example_for_contract(contract: EndpointContract, schemas: dict[str, SchemaDefinition]) -> dict[str, Any]:
    path = _example_path(contract.path, contract.parameters)
    headers = _headers(contract)
    request_body = _schema_example(contract.request_schema, schemas) if contract.request_schema else None
    response_body = _schema_example(contract.response_schema, schemas) if contract.response_schema and contract.response_schema != "no_content" else None
    return {
        "method": contract.method,
        "path": contract.path,
        "source": "schema_derived",
        "curl": _curl(contract.method, path, headers, request_body),
        "request_body": request_body,
        "response_body": response_body,
        "notes": [
            "Example generated deterministically from extracted parameters and schemas.",
            "Validate values against the official contract/environment before using in production.",
        ],
    }


def _headers(contract: EndpointContract) -> dict[str, str]:
    headers: dict[str, str] = {}
    if contract.auth == "openapi_security":
        headers["Authorization"] = "<verified credential>"
    for param in contract.parameters:
        if param.get("in") == "header":
            headers[str(param.get("name") or "Header")] = _sample_for_type(str(param.get("schema") or "string"))
    if contract.request_schema:
        headers["Content-Type"] = "application/json"
    return headers


def _example_path(path: str, parameters: list[dict[str, object]]) -> str:
    result = path
    query_parts: list[str] = []
    for param in parameters:
        name = str(param.get("name") or "param")
        value = _sample_for_type(str(param.get("schema") or "string"), name)
        if param.get("in") == "path":
            result = result.replace("{" + name + "}", str(value))
        elif param.get("in") == "query":
            query_parts.append(f"{name}={value}")
    if query_parts:
        result += "?" + "&".join(query_parts)
    return result


def _schema_example(name: str | None, schemas: dict[str, SchemaDefinition]) -> dict[str, Any] | None:
    if not name or name not in schemas:
        return None
    schema = schemas[name]
    return {field.name: _sample_for_field(field) for field in schema.fields}


def _sample_for_field(field: Any) -> Any:
    enum = _enum_from_constraints(getattr(field, "constraints", "") or "")
    if enum:
        return enum[0]
    return _sample_for_type(str(field.type), str(field.name))


def _enum_from_constraints(constraints: str) -> list[str]:
    for part in constraints.split(";"):
        part = part.strip()
        if part.lower().startswith("enum:"):
            return [v.strip() for v in part[5:].split(",") if v.strip()]
    return []


def _sample_for_type(value: str, name_hint: str = "") -> Any:
    normalized = value.lower()
    hint = name_hint.lower()
    if "date" in hint:
        return "2026-01-31"
    if "email" in hint:
        return "user@example.com"
    if any(token in normalized for token in ("int", "long", "short", "double", "float", "decimal", "bigdecimal")):
        return 123
    if "bool" in normalized:
        return True
    if "date" in normalized:
        return "2026-01-31"
    if "uuid" in normalized:
        return "00000000-0000-0000-0000-000000000000"
    if "array" in normalized or "list" in normalized or "set" in normalized or normalized.endswith("[]"):
        return []
    return "string"


def _curl(method: str, path: str, headers: dict[str, str], request_body: dict[str, Any] | None) -> str:
    parts = [f"curl -X {method} \"$BASE_URL{path}\""]
    for name, value in headers.items():
        parts.append(f"  -H \"{name}: {value}\"")
    if request_body is not None:
        body = json.dumps(request_body, ensure_ascii=True)
        parts.append(f"  -d '{body}'")
    return " \\\n".join(parts)
