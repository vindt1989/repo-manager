from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable

from .frameworks.base import EndpointSurface, annotation_simple_name
from .request_tracer import RequestSemanticIndex
from .serialization_tracer import SerializationTrace, trace_serialized_type


CONTAINER_TYPES = {"List", "Collection", "Set", "Page", "Optional", "ResponseEntity", "Mono", "Flux"}
BINARY_TYPES = {"InputStream", "Resource", "ByteBuffer", "byte[]", "StreamingOutput", "File"}
DYNAMIC_TYPES = {"String", "Object", "Map", "JsonNode"}
SCALAR_TYPES = {
    "boolean",
    "Boolean",
    "byte",
    "Byte",
    "short",
    "Short",
    "int",
    "Integer",
    "long",
    "Long",
    "float",
    "Float",
    "double",
    "Double",
    "BigDecimal",
    "LocalDate",
    "LocalDateTime",
    "Instant",
    "UUID",
}


@dataclass(frozen=True)
class ResponseField:
    name: str
    type: str
    enum_values: tuple[str, ...]
    evidence: tuple[str, ...]


@dataclass(frozen=True)
class ResponseContract:
    endpoint_method: str
    endpoint_path: str
    handler_symbol_id: str
    status: str
    schema_name: str | None
    container_type: str | None
    item_schema: str | None
    fields: tuple[ResponseField, ...]
    status_code: str | None
    evidence: tuple[str, ...]
    unresolved_reasons: tuple[str, ...] = ()
    serialization_trace: SerializationTrace | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def trace_response_contracts(
    endpoints: Iterable[EndpointSurface],
    semantic_store: Path,
) -> list[ResponseContract]:
    index = RequestSemanticIndex(semantic_store)
    return [trace_response_contract(endpoint, index) for endpoint in endpoints]


def trace_response_contract(endpoint: EndpointSurface, index: RequestSemanticIndex) -> ResponseContract:
    openapi_schema = endpoint.metadata.get("response_schema")
    if isinstance(openapi_schema, dict):
        return _contract_from_openapi(endpoint, openapi_schema)
    method_symbol = index.symbols.get(endpoint.runtime_handler_symbol)
    if not method_symbol:
        return _unresolved(endpoint, "runtime handler is not present in semantic IR")
    annotations = index.annotations_by_owner.get(method_symbol["symbol_id"], [])
    annotated_schema = _schema_implementation(annotations)
    if annotated_schema:
        if annotated_schema in {"String", "java.lang.String"}:
            return ResponseContract(
                endpoint.method,
                endpoint.absolute_path,
                endpoint.runtime_handler_symbol,
                "complete",
                "string",
                None,
                "string",
                (),
                endpoint.metadata.get("response_status"),
                tuple(endpoint.evidence),
            )
        contract = _contract_for_type(endpoint, index, annotated_schema, method_symbol)
        if contract.status == "complete":
            return contract
    return_type = str(method_symbol.get("return_type") or "")
    if not return_type:
        return _unresolved(endpoint, "method return type is absent")
    container, item = _unwrap_type(return_type)
    base = item or container or return_type
    if base in {"void", "Void"} or (container == "ResponseEntity" and item in {"Void", "void"}):
        return _none(endpoint, method_symbol, "void return")
    if base in BINARY_TYPES or return_type in BINARY_TYPES:
        return ResponseContract(
            endpoint.method,
            endpoint.absolute_path,
            endpoint.runtime_handler_symbol,
            "complete",
            "binary",
            container,
            "binary",
            (),
            endpoint.metadata.get("response_status"),
            tuple(endpoint.evidence),
        )
    if base in {"Response", "jakarta.ws.rs.core.Response", "javax.ws.rs.core.Response"}:
        calls = index.calls_by_caller.get(method_symbol["symbol_id"], [])
        if _produces_binary(annotations):
            return ResponseContract(
                endpoint.method,
                endpoint.absolute_path,
                endpoint.runtime_handler_symbol,
                "complete",
                "binary",
                None,
                "binary",
                (),
                endpoint.metadata.get("response_status"),
                tuple(endpoint.evidence),
            )
        if any(call.get("call_name") in {"noContent", "notModified"} for call in calls):
            return _none(endpoint, method_symbol, "response builder has no entity")
        return _unresolved(endpoint, "JAX-RS Response entity type is not resolved")
    if base in SCALAR_TYPES:
        return ResponseContract(
            endpoint.method,
            endpoint.absolute_path,
            endpoint.runtime_handler_symbol,
            "complete",
            base,
            container,
            base,
            (),
            endpoint.metadata.get("response_status"),
            tuple(endpoint.evidence),
        )
    if base in DYNAMIC_TYPES:
        trace = trace_serialized_type(method_symbol, index)
        if trace.schema_name:
            contract = _contract_for_type(endpoint, index, trace.schema_name, method_symbol, container=container)
            return ResponseContract(**{**contract.__dict__, "serialization_trace": trace})
        textual_media = _produces_textual(annotations)
        if textual_media:
            return ResponseContract(
                endpoint.method,
                endpoint.absolute_path,
                endpoint.runtime_handler_symbol,
                "complete",
                textual_media,
                container,
                "string",
                (),
                endpoint.metadata.get("response_status"),
                tuple(endpoint.evidence),
            )
        return ResponseContract(
            endpoint.method,
            endpoint.absolute_path,
            endpoint.runtime_handler_symbol,
            "dynamic",
            None,
            container,
            None,
            (),
            endpoint.metadata.get("response_status"),
            tuple(dict.fromkeys((*endpoint.evidence, *trace.evidence))),
            ("String/Object response has no terminal serializer schema",),
            trace,
        )
    return _contract_for_type(endpoint, index, base, method_symbol, container=container)


def _contract_from_openapi(endpoint: EndpointSurface, schema: dict[str, Any]) -> ResponseContract:
    container = "array" if schema.get("type") == "array" else None
    item_schema = None
    target = schema
    if container and isinstance(schema.get("items"), dict):
        target = schema["items"]
        item_schema = _ref_name(target) or target.get("type")
    properties = target.get("properties") if isinstance(target.get("properties"), dict) else {}
    fields = tuple(
        ResponseField(
            name=str(name),
            type=_schema_type(raw if isinstance(raw, dict) else {}),
            enum_values=tuple(str(value) for value in raw.get("enum", [])) if isinstance(raw, dict) else (),
            evidence=(f"openapi:{endpoint.source_file}:{endpoint.method} {endpoint.absolute_path}:{name}",),
        )
        for name, raw in properties.items()
    )
    schema_name = endpoint.metadata.get("response_schema_name") or _ref_name(target) or target.get("title")
    schema_type = target.get("type")
    status = "complete" if fields or schema_type in {"string", "integer", "number", "boolean", "array"} else "partial"
    return ResponseContract(
        endpoint.method,
        endpoint.absolute_path,
        endpoint.runtime_handler_symbol,
        status,
        str(schema_name) if schema_name else None,
        container,
        str(item_schema) if item_schema else None,
        fields,
        endpoint.metadata.get("response_status"),
        tuple(endpoint.evidence),
        () if status == "complete" else ("OpenAPI response schema has no properties",),
    )


def _contract_for_type(
    endpoint: EndpointSurface,
    index: RequestSemanticIndex,
    declared_type: str,
    method_symbol: dict[str, Any],
    *,
    container: str | None = None,
) -> ResponseContract:
    type_symbol = index.resolve_type(declared_type, source_file=method_symbol["source_file"])
    if not type_symbol:
        return ResponseContract(
            endpoint.method,
            endpoint.absolute_path,
            endpoint.runtime_handler_symbol,
            "partial",
            declared_type,
            container,
            declared_type if container else None,
            (),
            endpoint.metadata.get("response_status"),
            tuple(endpoint.evidence),
            (f"response schema type not found in semantic IR: {declared_type}",),
        )
    fields = tuple(
        ResponseField(
            name=field["simple_name"],
            type=str(field.get("declared_type") or "unknown"),
            enum_values=_enum_values(field, index),
            evidence=(f"{field['source_file']}:{field.get('start_line')}:field",),
        )
        for field in index.fields_by_owner.get(type_symbol["qualified_name"], [])
        if field.get("kind") != "constant"
    )
    if type_symbol["kind"] == "enum":
        enum_values = index.enum_values.get(type_symbol["qualified_name"], ())
        fields = (
            ResponseField("value", "string", enum_values, (f"{type_symbol['source_file']}:{type_symbol.get('start_line')}",)),
        )
    status = "complete" if fields else "partial"
    return ResponseContract(
        endpoint.method,
        endpoint.absolute_path,
        endpoint.runtime_handler_symbol,
        status,
        type_symbol["qualified_name"],
        container,
        type_symbol["qualified_name"] if container else None,
        fields,
        endpoint.metadata.get("response_status"),
        tuple(
            dict.fromkeys(
                (*endpoint.evidence, f"{type_symbol['source_file']}:{type_symbol.get('start_line')}:response_schema")
            )
        ),
        () if status == "complete" else ("response schema has no observable fields",),
    )


def _unwrap_type(value: str) -> tuple[str | None, str | None]:
    stripped = value.strip()
    match = re.match(r"([A-Za-z_$][\w$\.]*)\s*<\s*(.+)\s*>$", stripped)
    if not match:
        return None, stripped
    outer = match.group(1).rsplit(".", 1)[-1]
    inner = match.group(2).strip()
    if outer == "ResponseEntity":
        nested_container, nested_item = _unwrap_type(inner)
        return nested_container or outer, nested_item
    return outer, _unwrap_type(inner)[1]


def _schema_implementation(annotations: list[dict[str, Any]]) -> str | None:
    for annotation in annotations:
        if annotation_simple_name(annotation["annotation_name"]) not in {"ApiResponse", "Operation", "Schema"}:
            continue
        match = re.search(r"\bimplementation\s*=\s*([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)\.class", annotation["expression"])
        if match:
            return match.group(1)
    return None


def _produces_textual(annotations: list[dict[str, Any]]) -> str | None:
    for annotation in annotations:
        if annotation_simple_name(annotation["annotation_name"]) != "Produces":
            continue
        expression = annotation["expression"]
        if "TEXT_PLAIN" in expression:
            return "text/plain"
        if "APPLICATION_XML" in expression or "TEXT_XML" in expression:
            return "application/xml"
        if "TEXT_HTML" in expression:
            return "text/html"
    return None


def _produces_binary(annotations: list[dict[str, Any]]) -> bool:
    return any(
        annotation_simple_name(annotation["annotation_name"]) == "Produces"
        and (
            any(
                media in annotation["expression"]
                for media in ("APPLICATION_OCTET_STREAM", "APPLICATION_PDF", "APPLICATION_ZIP")
            )
            or "application/vnd." in annotation["expression"]
        )
        for annotation in annotations
    )


def _enum_values(field: dict[str, Any], index: RequestSemanticIndex) -> tuple[str, ...]:
    symbol = index.resolve_type(str(field.get("declared_type") or ""), source_file=field["source_file"])
    return index.enum_values.get(symbol["qualified_name"], ()) if symbol else ()


def _none(endpoint: EndpointSurface, method_symbol: dict[str, Any], reason: str) -> ResponseContract:
    return ResponseContract(
        endpoint.method,
        endpoint.absolute_path,
        endpoint.runtime_handler_symbol,
        "none",
        None,
        None,
        None,
        (),
        endpoint.metadata.get("response_status"),
        tuple((*endpoint.evidence, f"{method_symbol['source_file']}:{method_symbol.get('start_line')}:{reason}")),
    )


def _unresolved(endpoint: EndpointSurface, reason: str) -> ResponseContract:
    return ResponseContract(
        endpoint.method,
        endpoint.absolute_path,
        endpoint.runtime_handler_symbol,
        "unresolved",
        None,
        None,
        None,
        (),
        endpoint.metadata.get("response_status"),
        tuple(endpoint.evidence),
        (reason,),
    )


def _schema_type(schema: dict[str, Any]) -> str:
    if schema.get("type") == "array" and isinstance(schema.get("items"), dict):
        return f"array<{_ref_name(schema['items']) or schema['items'].get('type') or 'unknown'}>"
    return str(schema.get("type") or _ref_name(schema) or "unknown")


def _ref_name(schema: dict[str, Any]) -> str | None:
    reference = schema.get("$ref")
    return str(reference).rsplit("/", 1)[-1] if isinstance(reference, str) else None
