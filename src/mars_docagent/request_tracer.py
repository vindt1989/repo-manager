from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable

from .command_tracer import CommandTrace, trace_indirect_request
from .frameworks.base import EndpointSurface, annotation_simple_name
from .validation_extractor import FieldValidation, ValidationRule, extract_field_validation


WRITE_METHODS = {"POST", "PUT", "PATCH"}
NON_BODY_PARAMETER_ANNOTATIONS = {
    "Context",
    "PathParam",
    "QueryParam",
    "HeaderParam",
    "CookieParam",
    "MatrixParam",
    "BeanParam",
    "RequestParam",
    "PathVariable",
    "RequestHeader",
    "AuthenticationPrincipal",
}
DYNAMIC_TYPES = {"String", "java.lang.String", "Object", "java.lang.Object", "Map", "HashMap", "JsonNode"}
BINARY_TYPES = {
    "InputStream",
    "java.io.InputStream",
    "MultipartFile",
    "FormDataContentDisposition",
    "FormDataBodyPart",
    "byte",
    "ByteBuffer",
}
PRIMITIVE_TYPES = {
    "boolean",
    "byte",
    "short",
    "int",
    "long",
    "float",
    "double",
    "char",
    "Boolean",
    "Byte",
    "Short",
    "Integer",
    "Long",
    "Float",
    "Double",
    "Character",
}


@dataclass(frozen=True)
class RequestField:
    name: str
    type: str
    required: bool | None
    rules: tuple[ValidationRule, ...]
    enum_values: tuple[str, ...]
    evidence: tuple[str, ...]


@dataclass(frozen=True)
class RequestContract:
    endpoint_method: str
    endpoint_path: str
    handler_symbol_id: str
    status: str
    body_kind: str
    schema_name: str | None
    fields: tuple[RequestField, ...]
    evidence: tuple[str, ...]
    unresolved_reasons: tuple[str, ...] = ()
    command_trace: CommandTrace | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class RequestSemanticIndex:
    def __init__(self, database_path: Path):
        self.symbols: dict[str, dict[str, Any]] = {}
        self.annotations_by_owner: dict[str, list[dict[str, Any]]] = {}
        self.calls_by_caller: dict[str, list[dict[str, Any]]] = {}
        self.fields_by_owner: dict[str, list[dict[str, Any]]] = {}
        self.enum_values: dict[str, tuple[str, ...]] = {}
        self.types_by_name: dict[str, list[dict[str, Any]]] = {}
        self.constants: dict[str, str] = {}
        self._load(database_path)

    def _load(self, database_path: Path) -> None:
        uri = f"file:{database_path.resolve()}?mode=ro"
        with sqlite3.connect(uri, uri=True) as connection:
            for (record_json,) in connection.execute("SELECT record_json FROM symbols"):
                symbol = json.loads(record_json)
                self.symbols[symbol["symbol_id"]] = symbol
                kind = symbol.get("kind")
                if kind in {"class", "interface", "record", "enum"}:
                    self.types_by_name.setdefault(symbol["qualified_name"], []).append(symbol)
                    self.types_by_name.setdefault(symbol["simple_name"], []).append(symbol)
                if kind in {"field", "constant", "record_component"}:
                    owner = str(symbol["qualified_name"]).split("#", 1)[0]
                    self.fields_by_owner.setdefault(owner, []).append(symbol)
                if kind == "constant" and symbol.get("initializer"):
                    value = _first_string(str(symbol["initializer"]))
                    if value is not None:
                        simple = str(symbol["simple_name"])
                        qualified = str(symbol["qualified_name"])
                        owner = qualified.split("#", 1)[0].rsplit(".", 1)[-1]
                        self.constants.update(
                            {
                                simple: value,
                                qualified: value,
                                qualified.replace("#", "."): value,
                                f"{owner}.{simple}": value,
                            }
                        )
            for (record_json,) in connection.execute("SELECT record_json FROM annotations"):
                annotation = json.loads(record_json)
                self.annotations_by_owner.setdefault(annotation["owner_symbol_id"], []).append(annotation)
            for (record_json,) in connection.execute("SELECT record_json FROM calls"):
                call = json.loads(record_json)
                self.calls_by_caller.setdefault(call["caller_symbol_id"], []).append(call)
        enum_members: dict[str, list[str]] = {}
        for symbol in self.symbols.values():
            if symbol.get("kind") == "enum_constant":
                owner = str(symbol["qualified_name"]).split("#", 1)[0]
                enum_members.setdefault(owner, []).append(symbol["simple_name"])
        self.enum_values = {key: tuple(values) for key, values in enum_members.items()}

    def resolve_type(self, declared_type: str, *, source_file: str | None = None) -> dict[str, Any] | None:
        normalized = _base_type(declared_type)
        candidates = self.types_by_name.get(normalized, [])
        if not candidates and "." in normalized:
            candidates = self.types_by_name.get(normalized.rsplit(".", 1)[-1], [])
        if len(candidates) == 1:
            return candidates[0]
        if source_file:
            same_file = [candidate for candidate in candidates if candidate["source_file"] == source_file]
            if len(same_file) == 1:
                return same_file[0]
        suffix = "." + normalized
        qualified = [
            candidate
            for values in self.types_by_name.values()
            for candidate in values
            if str(candidate.get("qualified_name", "")).endswith(suffix)
        ]
        unique = {item["symbol_id"]: item for item in qualified}
        return next(iter(unique.values())) if len(unique) == 1 else None


def trace_request_contracts(
    endpoints: Iterable[EndpointSurface],
    semantic_store: Path,
) -> list[RequestContract]:
    index = RequestSemanticIndex(semantic_store)
    return [trace_request_contract(endpoint, index) for endpoint in endpoints]


def trace_request_contract(endpoint: EndpointSurface, index: RequestSemanticIndex) -> RequestContract:
    openapi_schema = endpoint.metadata.get("request_schema")
    if isinstance(openapi_schema, dict):
        return _contract_from_openapi(endpoint, openapi_schema)
    method_symbol = index.symbols.get(endpoint.runtime_handler_symbol)
    if not method_symbol:
        return _unresolved(endpoint, "runtime handler is not present in semantic IR")
    parameters = list(method_symbol.get("parameters") or [])
    annotations = index.annotations_by_owner.get(method_symbol["symbol_id"], [])
    multipart = _multipart_contract(endpoint, method_symbol, parameters, annotations, index)
    if multipart:
        return multipart
    explicit_schema = _schema_implementation(annotations)
    body_parameter = _body_parameter(parameters, annotations, endpoint.method)
    explicit_fallback: RequestContract | None = None
    if explicit_schema:
        explicit_contract = _contract_for_type(endpoint, index, explicit_schema, method_symbol, "schema_annotation")
        if explicit_contract.status == "complete":
            return explicit_contract
        explicit_fallback = explicit_contract
    if body_parameter is None:
        status = (
            "none"
            if endpoint.method not in WRITE_METHODS
            or not parameters
            or _all_parameters_are_non_body(parameters, annotations)
            else "unresolved"
        )
        reasons = () if status == "none" else ("no body parameter could be distinguished",)
        return RequestContract(
            endpoint.method,
            endpoint.absolute_path,
            endpoint.runtime_handler_symbol,
            status,
            "none" if status == "none" else "unknown",
            None,
            (),
            tuple(endpoint.evidence),
            reasons,
        )
    declared_type = str(body_parameter["type"])
    base_type = _base_type(declared_type)
    if base_type in BINARY_TYPES:
        field = RequestField(
            name=str(body_parameter["name"]),
            type="binary",
            required=True,
            rules=(),
            enum_values=(),
            evidence=(f"{method_symbol['source_file']}:{method_symbol.get('start_line')}:binary_body",),
        )
        return RequestContract(
            endpoint.method,
            endpoint.absolute_path,
            endpoint.runtime_handler_symbol,
            "complete",
            "binary",
            "binary",
            (field,),
            tuple(endpoint.evidence),
        )
    if base_type in DYNAMIC_TYPES:
        command_trace = trace_indirect_request(
            method_symbol["symbol_id"],
            index.calls_by_caller,
            symbols=index.symbols,
            constants=index.constants,
        )
        if command_trace.terminal_schema:
            contract = _contract_for_type(
                endpoint,
                index,
                command_trace.terminal_schema,
                method_symbol,
                "serializer_terminal",
            )
            return RequestContract(**{**contract.__dict__, "command_trace": command_trace})
        if command_trace.field_hints:
            fields = tuple(
                RequestField(
                    name=hint.name,
                    type=hint.type,
                    required=hint.required,
                    rules=tuple(
                        ValidationRule(
                            rule=rule,
                            value=value,
                            source="validator_call",
                            evidence=hint.evidence[0] if hint.evidence else "semantic_ir",
                        )
                        for rule, value in hint.rules
                    ),
                    enum_values=(),
                    evidence=hint.evidence,
                )
                for hint in command_trace.field_hints
            )
            return RequestContract(
                endpoint.method,
                endpoint.absolute_path,
                endpoint.runtime_handler_symbol,
                "complete",
                "command_json",
                "command:" + ",".join(command_trace.command_names),
                fields,
                tuple(dict.fromkeys((*endpoint.evidence, *command_trace.evidence))),
                (),
                command_trace,
            )
        return explicit_fallback or RequestContract(
            endpoint.method,
            endpoint.absolute_path,
            endpoint.runtime_handler_symbol,
            "dynamic",
            "json_string" if "String" in base_type else "dynamic",
            None,
            (),
            tuple(dict.fromkeys((*endpoint.evidence, *command_trace.evidence))),
            ("dynamic body has no terminal schema",),
            command_trace,
        )
    if base_type in PRIMITIVE_TYPES:
        field = RequestField(
            name=str(body_parameter["name"]),
            type=declared_type,
            required=_parameter_required(body_parameter, annotations),
            rules=(),
            enum_values=(),
            evidence=(f"{method_symbol['source_file']}:{method_symbol.get('start_line')}",),
        )
        return RequestContract(
            endpoint.method,
            endpoint.absolute_path,
            endpoint.runtime_handler_symbol,
            "complete",
            "primitive",
            base_type,
            (field,),
            tuple(endpoint.evidence),
        )
    return _contract_for_type(endpoint, index, declared_type, method_symbol, _body_kind(annotations, body_parameter))


def _contract_for_type(
    endpoint: EndpointSurface,
    index: RequestSemanticIndex,
    declared_type: str,
    method_symbol: dict[str, Any],
    body_kind: str,
) -> RequestContract:
    type_symbol = index.resolve_type(declared_type, source_file=method_symbol["source_file"])
    if not type_symbol:
        return RequestContract(
            endpoint.method,
            endpoint.absolute_path,
            endpoint.runtime_handler_symbol,
            "partial",
            body_kind,
            _base_type(declared_type),
            (),
            tuple(endpoint.evidence),
            (f"schema type not found in semantic IR: {declared_type}",),
        )
    fields = _fields_for_type(type_symbol, index)
    status = "complete" if fields or type_symbol["kind"] == "enum" else "partial"
    reasons = () if status == "complete" else ("schema has no observable fields",)
    return RequestContract(
        endpoint.method,
        endpoint.absolute_path,
        endpoint.runtime_handler_symbol,
        status,
        body_kind,
        type_symbol["qualified_name"],
        tuple(fields),
        tuple(
            dict.fromkeys(
                (
                    *endpoint.evidence,
                    f"{type_symbol['source_file']}:{type_symbol.get('start_line')}:schema",
                )
            )
        ),
        reasons,
    )


def _contract_from_openapi(endpoint: EndpointSurface, schema: dict[str, Any]) -> RequestContract:
    required_names = set(schema.get("required") or [])
    properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    fields: list[RequestField] = []
    for name, raw in properties.items():
        field_schema = raw if isinstance(raw, dict) else {}
        rules: list[ValidationRule] = []
        for key, rule in (
            ("minimum", "minimum"),
            ("maximum", "maximum"),
            ("minLength", "min_length"),
            ("maxLength", "max_length"),
            ("pattern", "pattern"),
            ("format", "format"),
        ):
            if key in field_schema:
                rules.append(
                    ValidationRule(
                        rule,
                        field_schema[key],
                        "openapi_schema",
                        f"openapi:{endpoint.source_file}:{endpoint.method} {endpoint.absolute_path}:{name}",
                    )
                )
        if name in required_names:
            rules.insert(
                0,
                ValidationRule(
                    "required",
                    True,
                    "openapi_schema",
                    f"openapi:{endpoint.source_file}:{endpoint.method} {endpoint.absolute_path}:{name}",
                ),
            )
        field_type = str(field_schema.get("type") or _ref_name(field_schema) or "unknown")
        if field_type == "array" and isinstance(field_schema.get("items"), dict):
            item_type = field_schema["items"].get("type") or _ref_name(field_schema["items"]) or "unknown"
            field_type = f"array<{item_type}>"
        fields.append(
            RequestField(
                name=str(name),
                type=field_type,
                required=name in required_names,
                rules=tuple(rules),
                enum_values=tuple(str(value) for value in field_schema.get("enum", [])),
                evidence=(f"openapi:{endpoint.source_file}:{endpoint.method} {endpoint.absolute_path}:{name}",),
            )
        )
    schema_name = endpoint.metadata.get("request_schema_name") or schema.get("title")
    schema_type = schema.get("type")
    status = "complete" if fields or schema_type in {"string", "integer", "number", "boolean", "array"} else "partial"
    return RequestContract(
        endpoint.method,
        endpoint.absolute_path,
        endpoint.runtime_handler_symbol,
        status,
        "json",
        str(schema_name) if schema_name else None,
        tuple(fields),
        tuple(endpoint.evidence),
        () if status == "complete" else ("OpenAPI request schema has no properties",),
    )


def _fields_for_type(type_symbol: dict[str, Any], index: RequestSemanticIndex) -> list[RequestField]:
    fields: list[RequestField] = []
    owner = type_symbol["qualified_name"]
    for symbol in sorted(index.fields_by_owner.get(owner, []), key=lambda item: item.get("start_line") or 0):
        if symbol.get("kind") == "constant":
            continue
        annotations = index.annotations_by_owner.get(symbol["symbol_id"], [])
        validation = extract_field_validation(annotations)
        declared_type = str(symbol.get("declared_type") or "unknown")
        enum_symbol = index.resolve_type(declared_type, source_file=symbol["source_file"])
        enum_values = index.enum_values.get(enum_symbol["qualified_name"], ()) if enum_symbol else ()
        fields.append(
            RequestField(
                name=validation.serialized_name or symbol["simple_name"],
                type=declared_type,
                required=validation.required,
                rules=validation.rules,
                enum_values=enum_values,
                evidence=tuple(
                    dict.fromkeys(
                        (
                            f"{symbol['source_file']}:{symbol.get('start_line')}:field",
                            *(rule.evidence for rule in validation.rules),
                        )
                    )
                ),
            )
        )
    return fields


def _body_parameter(
    parameters: list[dict[str, Any]],
    annotations: list[dict[str, Any]],
    http_method: str,
) -> dict[str, Any] | None:
    annotations_by_parameter: dict[str, list[dict[str, Any]]] = {}
    for annotation in annotations:
        if annotation.get("target_kind") == "parameter" and annotation.get("target_name"):
            annotations_by_parameter.setdefault(annotation["target_name"], []).append(annotation)
    for parameter in parameters:
        values = annotations_by_parameter.get(parameter["name"], [])
        if any(annotation_simple_name(item["annotation_name"]) in {"RequestBody", "RequestPart"} for item in values):
            return parameter
    if http_method not in WRITE_METHODS:
        return None
    candidates = []
    for parameter in parameters:
        names = {
            annotation_simple_name(item["annotation_name"])
            for item in annotations_by_parameter.get(parameter["name"], [])
        }
        if not names.intersection(NON_BODY_PARAMETER_ANNOTATIONS):
            candidates.append(parameter)
    if len(candidates) == 1:
        return candidates[0]
    non_primitive = [item for item in candidates if _base_type(str(item["type"])) not in PRIMITIVE_TYPES]
    return non_primitive[-1] if len(non_primitive) == 1 else None


def _parameter_required(parameter: dict[str, Any], annotations: list[dict[str, Any]]) -> bool | None:
    values = [
        annotation
        for annotation in annotations
        if annotation.get("target_kind") == "parameter" and annotation.get("target_name") == parameter["name"]
    ]
    validation: FieldValidation = extract_field_validation(values)
    return validation.required


def _all_parameters_are_non_body(
    parameters: list[dict[str, Any]],
    annotations: list[dict[str, Any]],
) -> bool:
    by_parameter: dict[str, set[str]] = {}
    for annotation in annotations:
        if annotation.get("target_kind") != "parameter" or not annotation.get("target_name"):
            continue
        by_parameter.setdefault(annotation["target_name"], set()).add(
            annotation_simple_name(annotation["annotation_name"])
        )
    return bool(parameters) and all(
        by_parameter.get(parameter["name"], set()).intersection(NON_BODY_PARAMETER_ANNOTATIONS)
        for parameter in parameters
    )


def _schema_implementation(annotations: list[dict[str, Any]]) -> str | None:
    for annotation in annotations:
        expression = annotation["expression"]
        if annotation_simple_name(annotation["annotation_name"]) not in {"RequestBody", "Schema", "Operation"}:
            continue
        match = re.search(r"\bimplementation\s*=\s*([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)\.class", expression)
        if match:
            return match.group(1)
    return None


def _body_kind(annotations: list[dict[str, Any]], parameter: dict[str, Any]) -> str:
    parameter_annotations = [
        annotation_simple_name(item["annotation_name"])
        for item in annotations
        if item.get("target_kind") == "parameter" and item.get("target_name") == parameter["name"]
    ]
    if "RequestPart" in parameter_annotations:
        return "multipart"
    if "ModelAttribute" in parameter_annotations or "FormParam" in parameter_annotations:
        return "form"
    return "json"


def _multipart_contract(
    endpoint: EndpointSurface,
    method_symbol: dict[str, Any],
    parameters: list[dict[str, Any]],
    annotations: list[dict[str, Any]],
    index: RequestSemanticIndex,
) -> RequestContract | None:
    consumes_multipart = any(
        annotation_simple_name(annotation["annotation_name"]) == "Consumes"
        and "MULTIPART_FORM_DATA" in annotation["expression"]
        for annotation in annotations
    )
    form_annotations = [
        annotation
        for annotation in annotations
        if annotation.get("target_kind") == "parameter"
        and annotation_simple_name(annotation["annotation_name"]) in {"FormDataParam", "RequestPart"}
    ]
    if not consumes_multipart and not form_annotations:
        return None
    by_parameter = {annotation.get("target_name"): annotation for annotation in form_annotations}
    fields: dict[str, RequestField] = {}
    for parameter in parameters:
        annotation = by_parameter.get(parameter["name"])
        if not annotation:
            continue
        raw_name = _first_annotation_value(annotation["expression"])
        field_name = index.constants.get(raw_name, raw_name) if raw_name else parameter["name"]
        declared = _base_type(str(parameter["type"]))
        field_type = "binary" if declared in BINARY_TYPES else declared
        current = fields.get(field_name)
        evidence = f"{annotation['source_file']}:{annotation.get('start_line')}:{annotation['expression']}"
        if current and current.type == "binary":
            continue
        fields[field_name] = RequestField(
            name=field_name,
            type=field_type,
            required=True if field_type == "binary" else None,
            rules=(),
            enum_values=(),
            evidence=(evidence,),
        )
    if not fields:
        return None
    return RequestContract(
        endpoint.method,
        endpoint.absolute_path,
        endpoint.runtime_handler_symbol,
        "complete",
        "multipart",
        "multipart/form-data",
        tuple(fields.values()),
        tuple(endpoint.evidence),
    )


def _unresolved(endpoint: EndpointSurface, reason: str) -> RequestContract:
    return RequestContract(
        endpoint.method,
        endpoint.absolute_path,
        endpoint.runtime_handler_symbol,
        "unresolved",
        "unknown",
        None,
        (),
        tuple(endpoint.evidence),
        (reason,),
    )


def _base_type(value: str) -> str:
    normalized = re.sub(r"<.*>", "", value).replace("[]", "").strip()
    return normalized


def _first_string(value: str) -> str | None:
    match = re.search(r'"((?:\\.|[^"\\])*)"', value)
    return bytes(match.group(1), "utf-8").decode("unicode_escape") if match else None


def _ref_name(schema: dict[str, Any]) -> str | None:
    reference = schema.get("$ref")
    return str(reference).rsplit("/", 1)[-1] if isinstance(reference, str) else None


def _first_annotation_value(expression: str) -> str | None:
    match = re.search(r"\(\s*([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*|\"(?:\\.|[^\"\\])*\")", expression)
    if not match:
        return None
    value = match.group(1)
    if value.startswith('"'):
        return bytes(value[1:-1], "utf-8").decode("unicode_escape")
    return value
