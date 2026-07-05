from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .frameworks.base import annotation_simple_name
from .request_tracer import RequestSemanticIndex


# Standard HTTP status names (HttpStatus / Response.Status enum constants).
STATUS_NAMES = {
    "OK": 200,
    "CREATED": 201,
    "ACCEPTED": 202,
    "NO_CONTENT": 204,
    "MOVED_PERMANENTLY": 301,
    "NOT_MODIFIED": 304,
    "BAD_REQUEST": 400,
    "UNAUTHORIZED": 401,
    "PAYMENT_REQUIRED": 402,
    "FORBIDDEN": 403,
    "NOT_FOUND": 404,
    "METHOD_NOT_ALLOWED": 405,
    "NOT_ACCEPTABLE": 406,
    "CONFLICT": 409,
    "GONE": 410,
    "PRECONDITION_FAILED": 412,
    "UNSUPPORTED_MEDIA_TYPE": 415,
    "UNPROCESSABLE_ENTITY": 422,
    "LOCKED": 423,
    "TOO_MANY_REQUESTS": 429,
    "INTERNAL_SERVER_ERROR": 500,
    "NOT_IMPLEMENTED": 501,
    "BAD_GATEWAY": 502,
    "SERVICE_UNAVAILABLE": 503,
    "GATEWAY_TIMEOUT": 504,
}
# Error categories tracked separately per the Repo Manager 1.0 error model.
NAME_CATEGORIES = (
    ("authentication", ("unauthenticated", "authentication", "credentials", "login")),
    ("authorization", ("unauthorized", "authorization", "forbidden", "noauthorization", "accessdenied", "permission")),
    ("not_found", ("notfound", "doesnotexist", "missing", "resourcenotfound", "retrievalfailure", "emptyresultdata")),
    ("conflict", ("duplicate", "alreadyexists", "conflict", "exists", "integrity")),
    ("concurrency", ("optimisticlock", "idempotent", "concurrent", "staleobject", "lockcannot", "hardlocked")),
    ("rate_limit", ("ratelimit", "toomanyrequests", "throttle")),
    ("server", ("unavailable", "internalserver", "serviceunavailable")),
    ("validation", ("validation", "invalid", "constraint", "malformed", "unsupported", "unrecognized", "notblank")),
)
STATUS_CATEGORIES = {
    400: "validation",
    401: "authentication",
    403: "authorization",
    404: "not_found",
    405: "endpoint_specific",
    409: "conflict",
    415: "validation",
    422: "validation",
    423: "concurrency",
    429: "rate_limit",
}


@dataclass(frozen=True)
class ExceptionInfo:
    type_name: str
    simple_name: str
    http_status: int | None
    category: str
    application_code: str | None
    response_schema: str | None
    status_source: str  # response_status | exception_mapper | exception_handler | inherited | unknown
    evidence: tuple[str, ...]


def category_for(status: int | None, simple_name: str) -> str:
    normalized = re.sub(r"[^a-z0-9]", "", simple_name.lower())
    for category, tokens in NAME_CATEGORIES:
        if any(token in normalized for token in tokens):
            return category
    if status is not None:
        if status in STATUS_CATEGORIES:
            return STATUS_CATEGORIES[status]
        if status >= 500:
            return "server"
    return "endpoint_specific"


def status_from_token(token: str) -> int | None:
    token = token.strip()
    if token.isdigit():
        value = int(token)
        return value if 100 <= value <= 599 else None
    name = token.rsplit(".", 1)[-1]
    return STATUS_NAMES.get(name)


class ExceptionCatalog:
    """Maps exception types to HTTP status, category and error payload schema."""

    def __init__(self, index: RequestSemanticIndex, type_relations: list[dict[str, Any]]):
        self.index = index
        self._parents: dict[str, list[str]] = {}
        self._direct: dict[str, ExceptionInfo] = {}
        self._cache: dict[str, ExceptionInfo | None] = {}
        self._build(type_relations)

    def _build(self, type_relations: list[dict[str, Any]]) -> None:
        mapper_targets: list[tuple[str, str]] = []  # (mapper_type_id, handled_type_name)
        for relation in type_relations:
            source = str(relation.get("source_symbol_id") or "")
            target = str(relation.get("target_symbol_id") or "")
            kind = relation.get("relation")
            if kind in {"inherits", "extends"}:
                self._parents.setdefault(source, []).append(target)
            if kind == "implements" and "ExceptionMapper<" in target:
                handled = _generic_argument(target)
                if handled:
                    mapper_targets.append((source, handled))
        for type_id, info in self._response_status_exceptions().items():
            self._direct[type_id] = info
        for type_id, info in self._exception_handler_advice().items():
            self._direct.setdefault(type_id, info)
        for mapper_id, handled in mapper_targets:
            info = self._mapper_info(mapper_id, handled)
            if info:
                self._direct.setdefault(_type_id(handled), info)

    def resolve(self, type_name: str) -> ExceptionInfo | None:
        type_id = _type_id(type_name)
        if type_id in self._cache:
            return self._cache[type_id]
        seen: set[str] = set()
        queue = [type_id]
        while queue:
            current = queue.pop(0)
            if current in seen:
                continue
            seen.add(current)
            if current in self._direct:
                base = self._direct[current]
                simple = type_name.rsplit(".", 1)[-1]
                resolved = ExceptionInfo(
                    type_name=type_name,
                    simple_name=simple,
                    http_status=base.http_status,
                    category=category_for(base.http_status, simple) if current != type_id else base.category,
                    application_code=base.application_code,
                    response_schema=base.response_schema,
                    status_source=base.status_source if current == type_id else "inherited",
                    evidence=base.evidence,
                )
                self._cache[type_id] = resolved
                return resolved
            queue.extend(self._parents.get(current, []))
        self._cache[type_id] = None
        return None

    def known_types(self) -> dict[str, ExceptionInfo]:
        return dict(self._direct)

    def _response_status_exceptions(self) -> dict[str, ExceptionInfo]:
        result: dict[str, ExceptionInfo] = {}
        for symbol_id, symbol in self.index.symbols.items():
            if symbol.get("kind") not in {"class"}:
                continue
            simple = str(symbol.get("simple_name") or "")
            if not (simple.endswith("Exception") or simple.endswith("Error")):
                continue
            for annotation in self.index.annotations_by_owner.get(symbol_id, []):
                if annotation_simple_name(annotation["annotation_name"]) != "ResponseStatus":
                    continue
                status = _response_status_value(annotation["expression"])
                if status is not None:
                    result[symbol_id] = ExceptionInfo(
                        type_name=str(symbol["qualified_name"]),
                        simple_name=simple,
                        http_status=status,
                        category=category_for(status, simple),
                        application_code=None,
                        response_schema=None,
                        status_source="response_status",
                        evidence=(f"{annotation['source_file']}:{annotation.get('start_line')}:{annotation['expression']}",),
                    )
        return result

    def _exception_handler_advice(self) -> dict[str, ExceptionInfo]:
        result: dict[str, ExceptionInfo] = {}
        for symbol_id, annotations in self.index.annotations_by_owner.items():
            handler = next(
                (a for a in annotations if annotation_simple_name(a["annotation_name"]) == "ExceptionHandler"),
                None,
            )
            if handler is None:
                continue
            status_annotation = next(
                (a for a in annotations if annotation_simple_name(a["annotation_name"]) == "ResponseStatus"),
                None,
            )
            status = _response_status_value(status_annotation["expression"]) if status_annotation else None
            method = self.index.symbols.get(symbol_id)
            schema = _advice_payload_schema(method) if method else None
            for handled in _exception_handler_types(handler["expression"]):
                info = ExceptionInfo(
                    type_name=handled,
                    simple_name=handled.rsplit(".", 1)[-1],
                    http_status=status,
                    category=category_for(status, handled.rsplit(".", 1)[-1]),
                    application_code=None,
                    response_schema=schema,
                    status_source="exception_handler",
                    evidence=(f"{handler['source_file']}:{handler.get('start_line')}:{handler['expression']}",),
                )
                resolved = self.index.resolve_type(handled, source_file=handler["source_file"])
                key = resolved["symbol_id"] if resolved else _type_id(handled)
                result[key] = info
        return result

    def _mapper_info(self, mapper_id: str, handled: str) -> ExceptionInfo | None:
        method = next(
            (
                symbol
                for symbol in self.index.symbols.values()
                if symbol.get("kind") == "method"
                and symbol.get("simple_name") == "toResponse"
                and self._declared_in(symbol, mapper_id)
            ),
            None,
        )
        if method is None:
            return None
        status: int | None = None
        schema: str | None = None
        evidence = f"{method['source_file']}:{method.get('start_line')}:toResponse"
        for call in self.index.calls_by_caller.get(method["symbol_id"], []):
            name = str(call.get("call_name") or "")
            arguments = [str(value) for value in call.get("arguments") or []]
            if name == "status" and arguments:
                status = status or status_from_token(arguments[0])
            if name == "entity" and arguments:
                schema = schema or _entity_schema(arguments[0])
        if status is None:
            return None
        return ExceptionInfo(
            type_name=handled,
            simple_name=handled.rsplit(".", 1)[-1],
            http_status=status,
            category=category_for(status, handled.rsplit(".", 1)[-1]),
            application_code=None,
            response_schema=schema,
            status_source="exception_mapper",
            evidence=(evidence,),
        )

    def _declared_in(self, method: dict[str, Any], type_id: str) -> bool:
        before_params = str(method.get("qualified_name") or "").split("(", 1)[0]
        owner = before_params.split("#", 1)[0] if "#" in before_params else before_params.rsplit(".", 1)[0]
        return _type_id(owner) == type_id


def _response_status_value(expression: str) -> int | None:
    match = re.search(r"(?:value\s*=\s*)?((?:HttpStatus|Status)\.[A-Z_]+|\b\d{3}\b)", expression)
    return status_from_token(match.group(1)) if match else None


def _exception_handler_types(expression: str) -> list[str]:
    return [token.rsplit(".class", 1)[0] for token in re.findall(r"([A-Za-z_$][\w$.]*)\.class", expression)]


def _generic_argument(target: str) -> str | None:
    match = re.search(r"ExceptionMapper<([^>]+)>", target)
    if not match:
        return None
    return match.group(1).strip().rsplit(":", 1)[-1]


def _entity_schema(argument: str) -> str | None:
    match = re.search(r"new\s+([A-Za-z_$][\w$.]*)\s*\(", argument)
    if match:
        return match.group(1).rsplit(".", 1)[-1]
    return None


def _advice_payload_schema(method: dict[str, Any]) -> str | None:
    return_type = str(method.get("return_type") or "")
    base = re.sub(r"<.*>", "", return_type).strip()
    if base in {"", "void", "Void"}:
        return None
    if base.endswith("ResponseEntity"):
        inner = re.search(r"<([^>]+)>", return_type)
        return inner.group(1).rsplit(".", 1)[-1] if inner else None
    return base.rsplit(".", 1)[-1]


def _type_id(type_name: str) -> str:
    return type_name if type_name.startswith("java:") else f"java:{type_name}"


def load_type_relations(database_path: Path) -> list[dict[str, Any]]:
    uri = f"file:{database_path.resolve()}?mode=ro"
    with sqlite3.connect(uri, uri=True) as connection:
        return [json.loads(row[0]) for row in connection.execute("SELECT record_json FROM type_relations")]
