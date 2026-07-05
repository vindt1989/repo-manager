"""Build a complete DTO schema catalog directly from the Java semantic IR.

The per-endpoint request/response tracers only surface the *root* schema of
each contract and drop the ``@Schema(description=/example=/allowableValues=)``
documentation that lives on the DTO fields. This module reads the raw semantic
IR (``java-semantic.jsonl``) and reconstructs every DTO type — including nested
(inner) classes such as ``PreviewQRResponse.MerchantInfoDetails`` — with each
field's description, example and allowed values, so the catalog the writer and
renderer consume is the real, documented contract.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .models import SchemaDefinition, SchemaField

# Package-name segments that mark a type as a data-transfer object worth
# documenting. Keeps services/controllers/config out of the schema catalog.
DTO_PACKAGE_HINTS = (
    "dto",
    "model",
    "domain",
    "response",
    "request",
    "payload",
    "schema",
    "resource",
    "representation",
    "entity",
    "vo",
)
REQUIRED_ANNOTATIONS = {"NotNull", "NotBlank", "NotEmpty", "NonNull"}
SCHEMA_ANNOTATIONS = {"Schema", "ArraySchema"}


def build_dto_catalog(semantic_dir: Path) -> dict[str, SchemaDefinition]:
    """Return ``{qualified_type_name: SchemaDefinition}`` for every DTO type in
    the IR, enriched with field descriptions/examples/allowed values."""
    jsonl = semantic_dir / "java-semantic.jsonl"
    if not jsonl.is_file():
        return {}

    types: dict[str, dict[str, Any]] = {}  # symbol_id -> type symbol
    fields_by_owner: dict[str, list[dict[str, Any]]] = {}  # owner qualified name -> fields
    annotations_by_owner: dict[str, list[dict[str, Any]]] = {}  # owner_symbol_id -> annotations

    for line in jsonl.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        record_type = record.get("record_type")
        if record_type == "symbol":
            kind = record.get("kind")
            if kind in {"class", "record", "interface"}:
                types[str(record["symbol_id"])] = record
            elif kind in {"field", "record_component"}:
                owner = str(record["qualified_name"]).split("#", 1)[0]
                fields_by_owner.setdefault(owner, []).append(record)
        elif record_type == "annotation":
            owner = record.get("owner_symbol_id")
            if owner:
                annotations_by_owner.setdefault(str(owner), []).append(record)

    schemas: dict[str, SchemaDefinition] = {}
    for symbol_id, symbol in types.items():
        qualified = str(symbol.get("qualified_name") or "")
        owner_fields = fields_by_owner.get(qualified, [])
        if not owner_fields:
            continue
        type_annotations = annotations_by_owner.get(symbol_id, [])
        if not _is_documentable_dto(qualified, type_annotations, owner_fields, annotations_by_owner):
            continue
        fields = [_field(field, annotations_by_owner) for field in owner_fields]
        schemas[qualified] = SchemaDefinition(
            name=qualified,
            source_file=str(symbol.get("source_file") or "semantic_ir"),
            source="semantic",
            fields=fields,
        )
    return schemas


def resolve_index(schemas: dict[str, SchemaDefinition]) -> dict[str, str]:
    """Map short and ``Outer.Inner`` suffixes to fully-qualified catalog keys so
    that field types such as ``MerchantInfoDetails`` or
    ``PreviewQRResponse.MerchantInfoDetails`` can be resolved to their schema."""
    index: dict[str, str] = {}
    for qualified in schemas:
        segments = qualified.split(".")
        for depth in (1, 2):
            if len(segments) >= depth:
                suffix = ".".join(segments[-depth:])
                # First definition wins; ambiguous short names fall back to the
                # fully-qualified key, which callers can still use directly.
                index.setdefault(suffix, qualified)
    return index


def referenced_schema_types(field_type: str) -> list[str]:
    """Extract candidate schema type names from a (possibly generic) field type,
    e.g. ``List<SummaryDetail>`` -> ``["SummaryDetail"]``."""
    names: list[str] = []
    for token in re.findall(r"[A-Za-z_][A-Za-z0-9_.]*", field_type or ""):
        simple = token.split(".")[-1]
        if simple and simple[0].isupper() and token not in _PRIMITIVE_TYPES:
            names.append(token)
    return names


_PRIMITIVE_TYPES = {
    "String",
    "Integer",
    "Long",
    "Short",
    "Byte",
    "Boolean",
    "Double",
    "Float",
    "BigDecimal",
    "BigInteger",
    "Object",
    "UUID",
    "LocalDate",
    "LocalDateTime",
    "LocalTime",
    "OffsetDateTime",
    "ZonedDateTime",
    "Instant",
    "Date",
    "List",
    "Set",
    "Map",
    "Collection",
    "Optional",
}


def _is_documentable_dto(
    qualified: str,
    type_annotations: list[dict[str, Any]],
    owner_fields: list[dict[str, Any]],
    annotations_by_owner: dict[str, list[dict[str, Any]]],
) -> bool:
    package_segments = {segment.lower() for segment in qualified.split(".")[:-1]}
    if package_segments & set(DTO_PACKAGE_HINTS):
        return True
    if any(_annotation_simple(a) in SCHEMA_ANNOTATIONS for a in type_annotations):
        return True
    for field in owner_fields:
        field_annotations = annotations_by_owner.get(str(field.get("symbol_id")), [])
        if any(_annotation_simple(a) in SCHEMA_ANNOTATIONS for a in field_annotations):
            return True
    return False


def _field(field: dict[str, Any], annotations_by_owner: dict[str, list[dict[str, Any]]]) -> SchemaField:
    field_annotations = annotations_by_owner.get(str(field.get("symbol_id")), [])
    required = any(_annotation_simple(a) in REQUIRED_ANNOTATIONS for a in field_annotations)
    description = ""
    example = ""
    allowed: tuple[str, ...] = ()
    serialized_name: str | None = None
    for annotation in field_annotations:
        simple = _annotation_simple(annotation)
        expression = str(annotation.get("expression") or "")
        if simple in SCHEMA_ANNOTATIONS:
            description = description or _string_attribute(expression, "description") or ""
            example = example or _string_attribute(expression, "example") or ""
            if not allowed:
                allowed = tuple(_list_attribute(expression, "allowableValues"))
            if re.search(r"\brequiredMode\s*=\s*[A-Za-z_.]*REQUIRED\b", expression) or re.search(
                r"\brequired\s*=\s*true\b", expression
            ):
                required = True
        elif simple in {"JsonProperty", "JsonAlias"}:
            serialized_name = (
                _string_attribute(expression, "value") or _string_attribute(expression, "name") or serialized_name
            )
    name = serialized_name or str(field.get("simple_name") or "")
    return SchemaField(
        name=name,
        type=_clean_type(str(field.get("declared_type") or "unknown")),
        required=required,
        source="semantic",
        description=description,
        example=example,
        allowed_values=allowed,
    )


def _annotation_simple(annotation: dict[str, Any]) -> str:
    return str(annotation.get("annotation_name") or "").split(".")[-1]


def _string_attribute(expression: str, attribute: str) -> str | None:
    match = re.search(rf'\b{attribute}\s*=\s*"((?:\\.|[^"\\])*)"', expression)
    if not match:
        return None
    return _unescape(match.group(1))


def _unescape(value: str) -> str:
    # Only resolve Java string escapes; never re-decode the UTF-8 text itself, so
    # accented Spanish characters survive intact.
    return (
        value.replace('\\"', '"')
        .replace("\\\\", "\\")
        .replace("\\n", "\n")
        .replace("\\t", "\t")
        .replace("\\r", "\r")
    )


def _list_attribute(expression: str, attribute: str) -> list[str]:
    match = re.search(rf"\b{attribute}\s*=\s*\{{([^}}]*)\}}", expression)
    if not match:
        single = _string_attribute(expression, attribute)
        return [single] if single else []
    values: list[str] = []
    for literal in re.findall(r'"((?:\\.|[^"\\])*)"', match.group(1)):
        values.append(_unescape(literal))
    return values


def _clean_type(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()
