from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .request_tracer import RequestSemanticIndex


SERIALIZER_METHODS = {"serialize", "toJson", "writeValueAsString", "writeValue"}


@dataclass(frozen=True)
class SerializationTrace:
    schema_name: str | None
    serializer_symbol: str | None
    evidence: tuple[str, ...]


def trace_serialized_type(
    method_symbol: dict[str, Any],
    index: RequestSemanticIndex,
) -> SerializationTrace:
    owner = _owner_name(str(method_symbol.get("qualified_name") or ""))
    fields = index.fields_by_owner.get(owner, [])
    fields_by_name = {field["simple_name"]: field for field in fields}
    evidence: list[str] = []
    for call in index.calls_by_caller.get(method_symbol["symbol_id"], []):
        if call.get("call_name") not in SERIALIZER_METHODS:
            continue
        evidence.append(f"{call['source_file']}:{call.get('start_line')}:{call.get('call_name')}")
        scope = str(call.get("scope") or "")
        field_name = scope.split(".")[-1] if scope else ""
        field = fields_by_name.get(field_name)
        if field:
            schema = _first_generic_type(str(field.get("declared_type") or ""))
            if schema:
                return SerializationTrace(schema, field["symbol_id"], tuple(evidence))
        class_literal = _class_literal(call.get("arguments") or [])
        if class_literal:
            return SerializationTrace(class_literal, call.get("callee_symbol_id"), tuple(evidence))
    return SerializationTrace(None, None, tuple(evidence))


def _owner_name(qualified_method: str) -> str:
    if "#" in qualified_method:
        return qualified_method.split("#", 1)[0]
    before_parameters = qualified_method.split("(", 1)[0]
    return before_parameters.rsplit(".", 1)[0]


def _first_generic_type(declared_type: str) -> str | None:
    match = re.search(r"<\s*([^,>]+)", declared_type)
    return match.group(1).strip() if match else None


def _class_literal(arguments: list[str]) -> str | None:
    for argument in arguments:
        match = re.search(r"\b([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)\.class\b", argument)
        if match:
            return match.group(1)
    return None
