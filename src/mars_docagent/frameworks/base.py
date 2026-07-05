from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable, Protocol


SOURCE_PRECEDENCE = {"openapi": 4, "annotation": 3, "test": 2, "unknown": 1}


@dataclass(frozen=True)
class DetectionResult:
    framework: str
    detected: bool
    confidence: float
    evidence_count: int


@dataclass(frozen=True)
class PathEvidence:
    kind: str
    value: str
    source_file: str
    start_line: int | None
    expression: str
    owner_symbol_id: str


@dataclass(frozen=True)
class EndpointSurface:
    framework: str
    method: str
    absolute_path: str
    runtime_handler_symbol: str
    source_file: str
    start_line: int | None
    source: str = "annotation"
    operation_id: str | None = None
    path_evidence: tuple[PathEvidence, ...] = ()
    evidence: tuple[str, ...] = ()
    confidence: str = "observed"
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def endpoint_key(self) -> tuple[str, str, str, str]:
        return self.framework, self.method, self.absolute_path, self.runtime_handler_symbol


class FrameworkAdapter(Protocol):
    def detect(self, semantic_store: Path) -> DetectionResult: ...

    def extract_endpoints(self, semantic_store: Path) -> list[EndpointSurface]: ...

    def extract_security(self, semantic_store: Path) -> list[dict[str, Any]]: ...

    def extract_error_mappings(self, semantic_store: Path) -> list[dict[str, Any]]: ...


class SemanticFrameworkIndex:
    def __init__(self, database_path: Path):
        if not database_path.is_file():
            raise FileNotFoundError(f"Semantic store does not exist: {database_path}")
        self.database_path = database_path
        self.symbols: dict[str, dict[str, Any]] = {}
        self.annotations_by_owner: dict[str, list[dict[str, Any]]] = {}
        self.relations_by_source: dict[str, list[dict[str, Any]]] = {}
        self.constants: dict[str, str] = {}
        self._types_by_file: dict[str, list[dict[str, Any]]] = {}
        self._methods_by_owner_name: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._annotation_types: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        uri = f"file:{self.database_path.resolve()}?mode=ro"
        with sqlite3.connect(uri, uri=True) as connection:
            for (record_json,) in connection.execute("SELECT record_json FROM symbols"):
                record = json.loads(record_json)
                self.symbols[record["symbol_id"]] = record
                if record["kind"] in {"class", "interface", "enum", "record", "annotation_type"}:
                    self._types_by_file.setdefault(record["source_file"], []).append(record)
                if record["kind"] == "annotation_type":
                    self._annotation_types[str(record.get("simple_name"))] = record
                    self._annotation_types[str(record.get("qualified_name"))] = record
                if record["kind"] == "constant" and record.get("initializer"):
                    self._add_constant(record)
            for (record_json,) in connection.execute("SELECT record_json FROM annotations"):
                record = json.loads(record_json)
                self.annotations_by_owner.setdefault(record["owner_symbol_id"], []).append(record)
            for (record_json,) in connection.execute("SELECT record_json FROM type_relations"):
                record = json.loads(record_json)
                self.relations_by_source.setdefault(record["source_symbol_id"], []).append(record)
        for annotations in self.annotations_by_owner.values():
            annotations.sort(key=lambda item: (item.get("start_line") or 0, item["annotation_name"]))
        for values in self._types_by_file.values():
            values.sort(key=lambda item: ((item.get("end_line") or 10**9) - (item.get("start_line") or 0)))
        for symbol in self.symbols.values():
            if symbol.get("kind") != "method" or not symbol.get("simple_name"):
                continue
            owner = self.owner_type(symbol)
            if owner:
                self._methods_by_owner_name.setdefault(
                    (owner["symbol_id"], symbol["simple_name"]),
                    [],
                ).append(symbol)

    def _add_constant(self, symbol: dict[str, Any]) -> None:
        initializer = str(symbol["initializer"])
        value = _first_string(initializer)
        if value is None:
            return
        qualified = str(symbol["qualified_name"])
        simple = str(symbol.get("simple_name") or qualified.rsplit("#", 1)[-1])
        self.constants[qualified] = value
        self.constants[qualified.replace("#", ".")] = value
        owner = qualified.split("#", 1)[0].rsplit(".", 1)[-1]
        self.constants[f"{owner}.{simple}"] = value
        self.constants[simple] = value

    def annotations(self, symbol_id: str) -> list[dict[str, Any]]:
        return self.annotations_by_owner.get(symbol_id, [])

    def owner_type(self, symbol: dict[str, Any]) -> dict[str, Any] | None:
        if symbol["kind"] in {"class", "interface", "enum", "record", "annotation_type"}:
            return symbol
        start = symbol.get("start_line")
        candidates = self._types_by_file.get(symbol["source_file"], [])
        for candidate in candidates:
            if start is None:
                continue
            candidate_start = candidate.get("start_line") or 0
            candidate_end = candidate.get("end_line") or 10**9
            if candidate_start <= start <= candidate_end:
                return candidate
        qualified = str(symbol.get("qualified_name") or "")
        owner_name = qualified.split("#", 1)[0] if "#" in qualified else qualified.rsplit(".", 1)[0]
        return next(
            (item for item in candidates if item.get("qualified_name") == owner_name),
            None,
        )

    def inherited_types(self, type_symbol_id: str) -> list[dict[str, Any]]:
        inherited: list[dict[str, Any]] = []
        seen: set[str] = set()
        queue = [type_symbol_id]
        while queue:
            current = queue.pop(0)
            for relation in self.relations_by_source.get(current, []):
                if relation["relation"] not in {"implements", "inherits", "extends"}:
                    continue
                target = relation["target_symbol_id"]
                if target in seen:
                    continue
                seen.add(target)
                if target in self.symbols:
                    inherited.append(self.symbols[target])
                    queue.append(target)
        return inherited

    def interface_method_annotations(
        self,
        owner: dict[str, Any],
        method_symbol: dict[str, Any],
    ) -> list[dict[str, Any]]:
        simple_name = method_symbol.get("simple_name")
        for inherited in self.inherited_types(owner["symbol_id"]):
            for candidate in self._methods_by_owner_name.get((inherited["symbol_id"], simple_name), []):
                annotations = self.annotations(candidate["symbol_id"])
                if annotations:
                    return annotations
        return []

    def annotation_type_annotations(self, annotation_name: str) -> list[dict[str, Any]]:
        simple = annotation_simple_name(annotation_name)
        symbol = self._annotation_types.get(annotation_name) or self._annotation_types.get(simple)
        return self.annotations(symbol["symbol_id"]) if symbol else []

    def has_annotation_type(self, annotation_name: str) -> bool:
        return annotation_name in self._annotation_types or annotation_simple_name(annotation_name) in self._annotation_types

    def has_exact_annotation_type(self, annotation_name: str) -> bool:
        return annotation_name in self._annotation_types


def annotation_simple_name(name: str) -> str:
    return name.rsplit(".", 1)[-1]


def annotation_paths(expression: str, constants: dict[str, str]) -> list[str]:
    body = _annotation_body(expression)
    if not body:
        return [""]
    candidate = body
    keyed = re.search(r"(?:^|,)\s*(?:value|path)\s*=\s*(.+?)(?=,\s*[A-Za-z_]\w*\s*=|$)", body)
    if keyed:
        candidate = keyed.group(1)
    elif re.search(r"(?:^|,)\s*(?:method|consumes|produces|params|headers|name)\s*=", body):
        return [""]
    candidates = _split_java_array(candidate)
    resolved = [
        value
        for item in candidates
        if (value := _evaluate_path_expression(item, constants)) is not None
    ]
    return resolved or [""]


def annotation_http_methods(expression: str) -> list[str]:
    return sorted(set(re.findall(r"(?:RequestMethod|HttpMethod)\.(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)", expression)))


def annotation_string_attribute(expression: str, attribute: str) -> str | None:
    match = re.search(
        rf"(?:^|[,(])\s*{re.escape(attribute)}\s*=\s*\"((?:\\.|[^\"\\])*)\"",
        expression,
    )
    return _decode_java_string(match.group(1)) if match else None


def normalize_path_variables(path: str) -> str:
    """Strip Spring's in-path regex constraints from path variables so the
    published path is a clean REST path: ``{id:.+}`` -> ``{id}``,
    ``{name:[a-z]+}`` -> ``{name}``. Custom action suffixes (e.g. ``:confirm``)
    outside braces are left intact.
    """
    return re.sub(r"\{\s*([A-Za-z_$][\w$]*)\s*:[^}]*\}", r"{\1}", path)


def join_paths(*segments: str) -> str:
    parts: list[str] = []
    trailing = False
    for segment in segments:
        if not segment:
            continue
        trailing = segment.endswith("/") and segment != "/"
        parts.extend(part for part in segment.strip("/").split("/") if part)
    joined = "/" + "/".join(parts)
    if trailing and joined != "/":
        joined += "/"
    return normalize_path_variables(re.sub(r"/{2,}", "/", joined) or "/")


def reconcile_endpoint_surfaces(endpoints: Iterable[EndpointSurface]) -> list[EndpointSurface]:
    by_runtime_key: dict[tuple[str, str, str, str], EndpointSurface] = {}
    by_route: dict[tuple[str, str], EndpointSurface] = {}
    for endpoint in sorted(
        endpoints,
        key=lambda item: (
            item.method,
            item.absolute_path,
            -SOURCE_PRECEDENCE.get(item.source, 0),
            item.runtime_handler_symbol,
        ),
    ):
        route_key = (endpoint.method, endpoint.absolute_path)
        current = by_route.get(route_key)
        if current and {current.source, endpoint.source} == {"openapi", "annotation"}:
            preferred = endpoint if SOURCE_PRECEDENCE[endpoint.source] > SOURCE_PRECEDENCE[current.source] else current
            code = endpoint if endpoint.source == "annotation" else current
            merged = replace(
                preferred,
                runtime_handler_symbol=code.runtime_handler_symbol,
                source_file=preferred.source_file,
                path_evidence=tuple(dict.fromkeys((*current.path_evidence, *endpoint.path_evidence))),
                evidence=tuple(dict.fromkeys((*current.evidence, *endpoint.evidence))),
                metadata={**current.metadata, **endpoint.metadata},
            )
            by_route[route_key] = merged
            by_runtime_key.pop(current.endpoint_key, None)
            by_runtime_key[merged.endpoint_key] = merged
            continue
        existing = by_runtime_key.get(endpoint.endpoint_key)
        if existing is None or SOURCE_PRECEDENCE.get(endpoint.source, 0) > SOURCE_PRECEDENCE.get(existing.source, 0):
            by_runtime_key[endpoint.endpoint_key] = endpoint
            by_route.setdefault(route_key, endpoint)
    return sorted(
        by_runtime_key.values(),
        key=lambda item: (item.absolute_path, item.method, item.runtime_handler_symbol),
    )


def path_evidence(annotation: dict[str, Any], value: str, kind: str) -> PathEvidence:
    return PathEvidence(
        kind=kind,
        value=value,
        source_file=annotation["source_file"],
        start_line=annotation.get("start_line"),
        expression=annotation["expression"],
        owner_symbol_id=annotation["owner_symbol_id"],
    )


def _annotation_body(expression: str) -> str:
    start = expression.find("(")
    end = expression.rfind(")")
    return expression[start + 1 : end].strip() if start >= 0 and end > start else ""


def _first_string(value: str) -> str | None:
    match = re.search(r'"((?:\\.|[^"\\])*)"', value)
    return _decode_java_string(match.group(1)) if match else None


def _decode_java_string(value: str) -> str:
    return bytes(value, "utf-8").decode("unicode_escape")


def _split_java_array(value: str) -> list[str]:
    stripped = value.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        stripped = stripped[1:-1]
    items: list[str] = []
    current: list[str] = []
    quoted = False
    escaped = False
    for char in stripped:
        if escaped:
            current.append(char)
            escaped = False
            continue
        if char == "\\" and quoted:
            current.append(char)
            escaped = True
            continue
        if char == '"':
            quoted = not quoted
            current.append(char)
            continue
        if char == "," and not quoted:
            if current:
                items.append("".join(current).strip())
                current = []
            continue
        current.append(char)
    if current:
        items.append("".join(current).strip())
    return items or [stripped]


def _evaluate_path_expression(value: str, constants: dict[str, str]) -> str | None:
    tokens = re.findall(
        r'"((?:\\.|[^"\\])*)"|([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)',
        value,
    )
    if not tokens:
        return None
    parts: list[str] = []
    unresolved = False
    for string_value, constant_name in tokens:
        if constant_name:
            if constant_name in constants:
                parts.append(constants[constant_name])
            else:
                unresolved = True
        else:
            parts.append(_decode_java_string(string_value))
    if unresolved:
        return None
    return "".join(parts)
