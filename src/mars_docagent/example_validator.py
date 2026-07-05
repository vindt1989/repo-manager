from __future__ import annotations

from typing import Any

from mars_docagent.models import SchemaDefinition


def validate_example_body(
    body: Any,
    schema_name: str | None,
    schemas: dict[str, SchemaDefinition],
) -> list[str]:
    """Validate a generated example body against its schema.

    Checks required fields are present and enum values are members. Returns a
    list of error strings (empty == valid). Conservative: unknown schemas pass.
    """
    if not schema_name or schema_name not in schemas or not isinstance(body, dict):
        return []
    errors: list[str] = []
    schema = schemas[schema_name]
    for field in schema.fields:
        enum = _enum(field)
        if field.required and field.name not in body:
            errors.append(f"{schema_name}.{field.name}: required field missing from example")
        if enum and field.name in body and str(body[field.name]) not in enum:
            errors.append(f"{schema_name}.{field.name}: value {body[field.name]!r} not in enum {enum}")
    return errors


def validate_examples(
    examples: dict[str, dict[str, Any]],
    request_schema_by_id: dict[str, str | None],
    response_schema_by_id: dict[str, str | None],
    schemas: dict[str, SchemaDefinition],
) -> dict[str, Any]:
    """Validate all generated examples. Returns counts + per-endpoint errors."""
    invalid: dict[str, list[str]] = {}
    for endpoint_id, example in examples.items():
        errors = validate_example_body(example.get("request_body"), request_schema_by_id.get(endpoint_id), schemas)
        errors += validate_example_body(example.get("response_body"), response_schema_by_id.get(endpoint_id), schemas)
        if errors:
            invalid[endpoint_id] = errors
    return {
        "total": len(examples),
        "valid": len(examples) - len(invalid),
        "invalid": invalid,
    }


def _enum(field: Any) -> list[str]:
    constraints = getattr(field, "constraints", "") or ""
    for part in constraints.split(";"):
        part = part.strip()
        if part.lower().startswith("enum:"):
            return [v.strip() for v in part[5:].split(",") if v.strip()]
    return []
