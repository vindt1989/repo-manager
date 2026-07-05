from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Iterable

from mars_docagent.models import SchemaDefinition, SchemaField

CLASS_RE = re.compile(r"\b(?:class|record)\s+([A-Za-z_][A-Za-z0-9_]*)")
FIELD_RE = re.compile(
    r"^\s*(?:private|protected|public)\s+(?:final\s+|static\s+|transient\s+|volatile\s+)*([A-Za-z0-9_.$<>?,\s]+)\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?:[=;])"
)
RECORD_FIELD_RE = re.compile(r"([A-Za-z0-9_.$<>?,]+)\s+([A-Za-z_][A-Za-z0-9_]*)")


def extract_schema_catalog(repo_path: Path, indexed_paths: Iterable[str], output_dir: Path) -> dict[str, SchemaDefinition]:
    repo = repo_path.resolve()
    schemas: dict[str, SchemaDefinition] = {}
    for relative in indexed_paths:
        path = repo / relative
        if relative.endswith(".java"):
            schema = _extract_java_schema(path, relative)
            if schema and schema.fields and schema.name not in schemas:
                schemas[schema.name] = schema
        elif path.name in {"openapi.json", "swagger.json"}:
            schemas.update(_extract_openapi_json_schemas(path, relative))
        elif path.name in {"openapi.yaml", "openapi.yml", "swagger.yaml", "swagger.yml"}:
            schemas.update(_extract_openapi_yaml_schemas(path, relative))

    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "schema_catalog.json").write_text(
        json.dumps({"schemas": {name: schema.to_dict() for name, schema in sorted(schemas.items())}}, indent=2, ensure_ascii=True),
        encoding="utf-8",
    )
    return schemas


def _extract_java_schema(path: Path, relative: str) -> SchemaDefinition | None:
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return None
    class_match = CLASS_RE.search(text)
    if not class_match:
        return None
    name = class_match.group(1)
    if " record " in f" {class_match.group(0)} ":
        fields = _record_fields(text)
    else:
        fields = _class_fields(text)
    return SchemaDefinition(name=name, source_file=relative, source="java", fields=fields)


def _extract_openapi_json_schemas(path: Path, relative: str) -> dict[str, SchemaDefinition]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}
    components = data.get("components")
    schemas = components.get("schemas") if isinstance(components, dict) else None
    if not isinstance(schemas, dict):
        return {}
    result: dict[str, SchemaDefinition] = {}
    for name, schema in schemas.items():
        if not isinstance(schema, dict):
            continue
        fields = _openapi_fields(schema)
        if fields:
            result[str(name)] = SchemaDefinition(name=str(name), source_file=relative, source="openapi", fields=fields)
    return result


def _extract_openapi_yaml_schemas(path: Path, relative: str) -> dict[str, SchemaDefinition]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except UnicodeDecodeError:
        return {}
    result: dict[str, SchemaDefinition] = {}
    in_schemas = False
    current_name: str | None = None
    current_lines: list[str] = []

    def flush() -> None:
        if current_name:
            fields = _openapi_yaml_schema_fields(current_lines)
            if fields:
                result[current_name] = SchemaDefinition(name=current_name, source_file=relative, source="openapi", fields=fields)

    for raw in lines:
        if re.match(r"^  schemas:\s*$", raw):
            in_schemas = True
            continue
        if not in_schemas:
            continue
        if re.match(r"^ {2}[A-Za-z_][A-Za-z0-9_]*:\s*$", raw):
            flush()
            break
        schema_match = re.match(r"^ {4}([A-Za-z_][A-Za-z0-9_]*):\s*$", raw)
        if schema_match:
            flush()
            current_name = schema_match.group(1)
            current_lines = []
            continue
        if current_name:
            current_lines.append(raw)
    flush()
    return result


def _openapi_fields(schema: dict[str, object]) -> list[SchemaField]:
    properties = schema.get("properties")
    required_values = schema.get("required")
    required = {str(item) for item in required_values} if isinstance(required_values, list) else set()
    if not isinstance(properties, dict):
        return []
    fields: list[SchemaField] = []
    for name, value in properties.items():
        field_schema = value if isinstance(value, dict) else {}
        fields.append(SchemaField(name=str(name), type=_openapi_type(field_schema), required=str(name) in required, source="openapi"))
    return fields


def _openapi_type(schema: dict[str, object]) -> str:
    ref = schema.get("$ref")
    if isinstance(ref, str):
        return ref.rsplit("/", 1)[-1]
    schema_type = schema.get("type")
    if isinstance(schema_type, str):
        if schema_type == "array" and isinstance(schema.get("items"), dict):
            return f"array<{_openapi_type(schema['items'])}>"
        return schema_type
    return "object"


def _openapi_yaml_schema_fields(lines: list[str]) -> list[SchemaField]:
    required = _yaml_required_values(lines)
    fields: list[SchemaField] = []
    in_properties = False
    current_name: str | None = None
    current_type = "object"

    def flush() -> None:
        if current_name:
            fields.append(SchemaField(name=current_name, type=current_type, required=current_name in required, source="openapi"))

    for raw in lines:
        if re.match(r"^ {6}properties:\s*$", raw):
            in_properties = True
            continue
        if not in_properties:
            continue
        field_match = re.match(r"^ {8}([A-Za-z_][A-Za-z0-9_]*):\s*$", raw)
        if field_match:
            flush()
            current_name = field_match.group(1)
            current_type = "object"
            continue
        type_match = re.match(r"^\s{10,}type:\s*([A-Za-z0-9_.-]+)\s*$", raw)
        if type_match and current_name:
            current_type = type_match.group(1)
        ref_match = re.match(r"^\s{10,}\$ref:\s*['\"]?([^'\"]+)['\"]?", raw)
        if ref_match and current_name:
            current_type = ref_match.group(1).rsplit("/", 1)[-1]
    flush()
    return fields


def _yaml_required_values(lines: list[str]) -> set[str]:
    values: set[str] = set()
    in_required = False
    for raw in lines:
        if re.match(r"^ {6}required:\s*$", raw):
            in_required = True
            continue
        if in_required:
            item = re.match(r"^ {8}-\s*([A-Za-z_][A-Za-z0-9_]*)\s*$", raw)
            if item:
                values.add(item.group(1))
                continue
            if raw.strip() and not raw.startswith(" " * 8):
                break
    return values


def _class_fields(text: str) -> list[SchemaField]:
    fields: list[SchemaField] = []
    pending_required = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("@NotNull") or line.startswith("@NotBlank") or line.startswith("@NotEmpty"):
            pending_required = True
            continue
        match = FIELD_RE.match(raw_line)
        if not match:
            if line and not line.startswith("@"):
                pending_required = False
            continue
        field_type = _clean_type(match.group(1))
        field_name = match.group(2)
        if field_name in {"serialVersionUID"}:
            continue
        fields.append(SchemaField(name=field_name, type=field_type, required=pending_required))
        pending_required = False
    return fields


def _record_fields(text: str) -> list[SchemaField]:
    header = re.search(r"\brecord\s+[A-Za-z_][A-Za-z0-9_]*\s*\((.*?)\)", text, flags=re.DOTALL)
    if not header:
        return []
    fields: list[SchemaField] = []
    for part in header.group(1).split(","):
        cleaned = re.sub(r"@\w+(?:\([^)]*\))?\s*", "", part).strip()
        match = RECORD_FIELD_RE.match(cleaned)
        if match:
            fields.append(SchemaField(name=match.group(2), type=_clean_type(match.group(1)), required="@Not" in part))
    return fields


def _clean_type(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()
