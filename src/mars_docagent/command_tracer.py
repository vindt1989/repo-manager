from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable


@dataclass(frozen=True)
class SerializerPattern:
    method_names: tuple[str, ...] = ("fromJson", "readValue", "deserialize", "convertValue")


@dataclass(frozen=True)
class CommandBusPattern:
    builder_method_prefixes: tuple[str, ...] = (
        "create",
        "update",
        "delete",
        "command",
        "activate",
        "deactivate",
        "submit",
        "change",
        "add",
        "remove",
        "assign",
        "approve",
        "reject",
        "invalidate",
        "save",
        "fixed",
    )
    dispatch_method_names: tuple[str, ...] = ("execute", "dispatch", "submit", "logCommandSource")


@dataclass(frozen=True)
class CommandTrace:
    terminal_schema: str | None
    command_names: tuple[str, ...]
    validator_symbols: tuple[str, ...]
    field_hints: tuple["CommandFieldHint", ...]
    evidence: tuple[str, ...]


@dataclass(frozen=True)
class CommandFieldHint:
    name: str
    type: str
    required: bool | None
    rules: tuple[tuple[str, Any], ...]
    evidence: tuple[str, ...]


def trace_indirect_request(
    handler_symbol_id: str,
    calls_by_caller: dict[str, list[dict[str, Any]]],
    *,
    symbols: dict[str, dict[str, Any]] | None = None,
    constants: dict[str, str] | None = None,
    serializer_pattern: SerializerPattern | None = None,
    command_pattern: CommandBusPattern | None = None,
    max_depth: int = 4,
) -> CommandTrace:
    serializer_pattern = serializer_pattern or SerializerPattern()
    command_pattern = command_pattern or CommandBusPattern()
    terminal_schema: str | None = None
    command_names: set[str] = set()
    validators: set[str] = set()
    evidence: list[str] = []
    direct_field_data: dict[str, dict[str, Any]] = {}
    queue: list[tuple[str, int]] = [(handler_symbol_id, 0)]
    visited: set[str] = set()
    while queue:
        caller, depth = queue.pop(0)
        if caller in visited or depth > max_depth:
            continue
        visited.add(caller)
        for call in calls_by_caller.get(caller, []):
            name = str(call.get("call_name") or "")
            arguments = list(call.get("arguments") or [])
            evidence.append(f"{call['source_file']}:{call.get('start_line')}:{name}")
            _apply_call_hint(call, constants or {}, direct_field_data)
            if name in serializer_pattern.method_names:
                terminal_schema = terminal_schema or _class_literal(arguments)
            if name.startswith(command_pattern.builder_method_prefixes):
                command_names.add(name)
            callee = str(call.get("callee_symbol_id") or "")
            if "validator" in callee.lower():
                validators.add(callee)
            if name in command_pattern.dispatch_method_names or callee.startswith("java:"):
                queue.append((callee, depth + 1))
    field_hints = _field_hints(direct_field_data)
    related_symbols: tuple[str, ...] = ()
    if symbols and constants and command_names:
        inferred_hints, related_symbols = _infer_command_fields(
            handler_symbol_id,
            command_names,
            symbols,
            calls_by_caller,
            constants,
        )
        field_hints = _merge_field_hints(field_hints, inferred_hints)
        validators.update(related_symbols)
    return CommandTrace(
        terminal_schema=terminal_schema,
        command_names=tuple(sorted(command_names)),
        validator_symbols=tuple(sorted(validators)),
        field_hints=field_hints,
        evidence=tuple(dict.fromkeys(evidence)),
    )


def _class_literal(arguments: Iterable[str]) -> str | None:
    for argument in arguments:
        match = re.search(r"\b([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)\.class\b", argument)
        if match:
            return match.group(1)
    return None


def _infer_command_fields(
    handler_symbol_id: str,
    command_names: set[str],
    symbols: dict[str, dict[str, Any]],
    calls_by_caller: dict[str, list[dict[str, Any]]],
    constants: dict[str, str],
) -> tuple[tuple[CommandFieldHint, ...], tuple[str, ...]]:
    stems = {
        stem
        for name in command_names
        if (stem := _command_stem(name)) and len(_normalized(stem)) >= 5
    }
    handler = symbols.get(handler_symbol_id, {})
    handler_domain = _domain_root(str(handler.get("source_file") or ""))
    exact_types = [
        symbol
        for symbol in symbols.values()
        if symbol.get("kind") == "class"
        and any(
            stem and _normalized(stem) in _normalized(str(symbol.get("simple_name") or ""))
            for stem in stems
        )
        and any(
            suffix in str(symbol.get("simple_name") or "").lower()
            for suffix in ("validator", "deserializer", "request", "command")
        )
    ]
    related_candidates = [
        symbol
        for symbol in symbols.values()
        if symbol.get("kind") == "class"
        and handler_domain
        and str(symbol.get("source_file") or "").startswith(handler_domain)
        and any(
            suffix in str(symbol.get("simple_name") or "").lower()
            for suffix in ("validator", "deserializer", "request", "command")
        )
        and _command_type_similarity(stems, str(symbol.get("simple_name") or ""))
    ]
    type_symbols = list({symbol["symbol_id"]: symbol for symbol in (*exact_types, *related_candidates)}.values())
    related_ids = tuple(sorted(symbol["symbol_id"] for symbol in type_symbols))
    field_data: dict[str, dict[str, Any]] = {}
    seed_methods: list[str] = []
    for type_symbol in type_symbols:
        start = type_symbol.get("start_line") or 0
        end = type_symbol.get("end_line") or 10**9
        for method in symbols.values():
            if method.get("kind") != "method" or method.get("source_file") != type_symbol.get("source_file"):
                continue
            line = method.get("start_line") or -1
            if not start <= line <= end:
                continue
            seed_methods.append(method["symbol_id"])
    queue: list[tuple[str, int]] = [(method_id, 0) for method_id in seed_methods]
    visited: set[str] = set()
    while queue:
        method_id, depth = queue.pop(0)
        if method_id in visited or depth > 5:
            continue
        visited.add(method_id)
        for call in calls_by_caller.get(method_id, []):
            _apply_call_hint(call, constants, field_data)
            callee = str(call.get("callee_symbol_id") or "")
            callee_symbol = symbols.get(callee)
            if (
                callee_symbol
                and callee_symbol.get("kind") == "method"
                and (
                    not handler_domain
                    or str(callee_symbol.get("source_file") or "").startswith(handler_domain)
                )
            ):
                queue.append((callee, depth + 1))
    return _field_hints(field_data), related_ids


def _field_hints(field_data: dict[str, dict[str, Any]]) -> tuple[CommandFieldHint, ...]:
    return tuple(
        CommandFieldHint(
            name=name,
            type=str(data.get("type") or "unknown"),
            required=data.get("required"),
            rules=tuple(data.get("rules", [])),
            evidence=tuple(dict.fromkeys(data.get("evidence", []))),
        )
        for name, data in sorted(field_data.items())
    )


def _merge_field_hints(
    first: tuple[CommandFieldHint, ...],
    second: tuple[CommandFieldHint, ...],
) -> tuple[CommandFieldHint, ...]:
    merged: dict[str, CommandFieldHint] = {hint.name: hint for hint in first}
    for hint in second:
        current = merged.get(hint.name)
        if current is None:
            merged[hint.name] = hint
            continue
        merged[hint.name] = CommandFieldHint(
            name=hint.name,
            type=hint.type if hint.type != "unknown" else current.type,
            required=True if True in {current.required, hint.required} else current.required or hint.required,
            rules=tuple(dict.fromkeys((*current.rules, *hint.rules))),
            evidence=tuple(dict.fromkeys((*current.evidence, *hint.evidence))),
        )
    return tuple(merged[name] for name in sorted(merged))


def _apply_call_hint(
    call: dict[str, Any],
    constants: dict[str, str],
    field_data: dict[str, dict[str, Any]],
) -> None:
    name = str(call.get("call_name") or "")
    arguments = list(call.get("arguments") or [])
    scope = str(call.get("scope") or "")
    field_name = _field_from_expression(arguments[0], constants) if arguments else None
    if name.startswith("extract") and field_name:
        data = field_data.setdefault(field_name, {"rules": [], "evidence": []})
        data["type"] = _extracted_type(name)
        data["evidence"].append(_call_evidence(call))
        return
    if name in {"get", "opt", "path"} and field_name:
        data = field_data.setdefault(field_name, {"rules": [], "evidence": []})
        data.setdefault("type", "unknown")
        data["evidence"].append(_call_evidence(call))
        return
    parameter_match = re.search(r"\.parameter\(([^)]+)\)", scope)
    if parameter_match:
        field_name = _field_from_expression(parameter_match.group(1), constants)
    if not field_name:
        return
    data = field_data.setdefault(field_name, {"rules": [], "evidence": []})
    data["evidence"].append(_call_evidence(call))
    if name in {"notNull", "notBlank", "notEmpty"}:
        data["required"] = True
        data["rules"].append(("required", True))
    elif name in {"positiveAmount", "integerGreaterThanZero", "longGreaterThanZero"}:
        data["rules"].append(("exclusive_minimum", 0))
    elif name in {"notExceedingLengthOf", "maxLength"} and arguments:
        try:
            data["rules"].append(("max_length", int(arguments[0])))
        except ValueError:
            pass


def _field_from_expression(expression: str, constants: dict[str, str]) -> str | None:
    literal = re.fullmatch(r'\s*"((?:\\.|[^"\\])*)"\s*', expression)
    if literal:
        return bytes(literal.group(1), "utf-8").decode("unicode_escape")
    tokens = re.findall(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*", expression)
    return next((constants[token] for token in tokens if token in constants), None)


def _extracted_type(call_name: str) -> str:
    lowered = call_name.lower()
    for token, field_type in (
        ("long", "integer"),
        ("integer", "integer"),
        ("bigdecimal", "number"),
        ("decimal", "number"),
        ("boolean", "boolean"),
        ("localdate", "date"),
        ("date", "date"),
        ("string", "string"),
        ("array", "array"),
        ("list", "array"),
    ):
        if token in lowered:
            return field_type
    return "unknown"


def _command_stem(name: str) -> str:
    stripped = re.sub(
        r"^(create|update|delete|activate|deactivate|submit|change|add|remove|assign|approve|reject|invalidate|save)",
        "",
        name,
        flags=re.I,
    )
    return stripped


def _normalized(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def _domain_root(source_file: str) -> str:
    normalized = source_file.replace("\\", "/")
    segments = normalized.split("/")
    role_segments = {"api", "handler", "service", "serialization", "validation", "validator"}
    for index, segment in enumerate(segments):
        if segment in role_segments:
            return "/".join(segments[:index]) + "/"
    return "/".join(segments[:-1]) + "/" if len(segments) > 1 else ""


def _command_type_similarity(stems: set[str], type_name: str) -> bool:
    normalized_type = _normalized(type_name)
    type_words = {
        word.lower()
        for word in re.findall(r"[A-Z]+(?=[A-Z][a-z]|$)|[A-Z]?[a-z]+|\d+", type_name)
        if len(word) >= 4
    }
    for stem in stems:
        normalized_stem = _normalized(stem)
        if normalized_stem in normalized_type or normalized_type in normalized_stem:
            return True
        stem_words = {
            word.lower()
            for word in re.findall(r"[A-Z]+(?=[A-Z][a-z]|$)|[A-Z]?[a-z]+|\d+", stem)
            if len(word) >= 4
        }
        overlap = stem_words & type_words
        if len(overlap) >= 2 or any(len(word) >= 8 for word in overlap):
            return True
    return False


def _call_evidence(call: dict[str, Any]) -> str:
    return f"{call['source_file']}:{call.get('start_line')}:{call.get('call_name')}"
