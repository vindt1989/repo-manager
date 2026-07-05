from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable

from .frameworks.base import annotation_simple_name, annotation_string_attribute


REQUIRED_ANNOTATIONS = {"NotNull", "NotBlank", "NotEmpty", "NonNull"}


@dataclass(frozen=True)
class ValidationRule:
    rule: str
    value: Any
    source: str
    evidence: str


@dataclass(frozen=True)
class FieldValidation:
    required: bool | None
    serialized_name: str | None
    rules: tuple[ValidationRule, ...]


def extract_field_validation(annotations: Iterable[dict[str, Any]]) -> FieldValidation:
    required: bool | None = None
    serialized_name: str | None = None
    rules: list[ValidationRule] = []
    for annotation in annotations:
        name = annotation_simple_name(annotation["annotation_name"])
        expression = annotation["expression"]
        evidence = f"{annotation['source_file']}:{annotation.get('start_line')}:{expression}"
        if name in REQUIRED_ANNOTATIONS:
            required = True
            rules.append(ValidationRule("required", True, f"annotation:{name}", evidence))
        elif name == "Null":
            rules.append(ValidationRule("must_be_null", True, "annotation:Null", evidence))
        elif name == "Size":
            _append_numeric_attribute(rules, expression, "min", "min_length", evidence)
            _append_numeric_attribute(rules, expression, "max", "max_length", evidence)
        elif name in {"Min", "DecimalMin"}:
            value = _first_number_or_string(expression)
            if value is not None:
                rules.append(ValidationRule("minimum", value, f"annotation:{name}", evidence))
        elif name in {"Max", "DecimalMax"}:
            value = _first_number_or_string(expression)
            if value is not None:
                rules.append(ValidationRule("maximum", value, f"annotation:{name}", evidence))
        elif name == "Positive":
            rules.append(ValidationRule("exclusive_minimum", 0, "annotation:Positive", evidence))
        elif name == "PositiveOrZero":
            rules.append(ValidationRule("minimum", 0, "annotation:PositiveOrZero", evidence))
        elif name == "Negative":
            rules.append(ValidationRule("exclusive_maximum", 0, "annotation:Negative", evidence))
        elif name == "NegativeOrZero":
            rules.append(ValidationRule("maximum", 0, "annotation:NegativeOrZero", evidence))
        elif name == "Pattern":
            pattern = annotation_string_attribute(expression, "regexp") or _first_string(expression)
            if pattern is not None:
                rules.append(ValidationRule("pattern", pattern, "annotation:Pattern", evidence))
        elif name == "Email":
            rules.append(ValidationRule("format", "email", "annotation:Email", evidence))
        elif name in {"JsonProperty", "JsonAlias"}:
            serialized_name = (
                annotation_string_attribute(expression, "value")
                or annotation_string_attribute(expression, "name")
                or _first_string(expression)
            )
            if re.search(r"\brequired\s*=\s*true\b", expression):
                required = True
                rules.append(ValidationRule("required", True, f"annotation:{name}", evidence))
    return FieldValidation(required=required, serialized_name=serialized_name, rules=tuple(rules))


def validation_rule_from_call(call: dict[str, Any], constants: dict[str, str]) -> list[ValidationRule]:
    call_name = str(call.get("call_name") or "")
    arguments = list(call.get("arguments") or [])
    evidence = f"{call['source_file']}:{call.get('start_line')}:{call_name}({', '.join(arguments)})"
    rules: list[ValidationRule] = []
    field_name = next((constants[token] for token in arguments for token in _constant_tokens(token) if token in constants), None)
    if call_name in {"notNull", "notBlank", "notEmpty", "validateForCreate", "validateForUpdate"} and field_name:
        rules.append(ValidationRule("required", field_name, f"validator_call:{call_name}", evidence))
    elif call_name in {"isOneOf", "isIn", "oneOf"} and field_name:
        allowed = [_strip_literal(value) for value in arguments[1:]]
        rules.append(ValidationRule("enum", {"field": field_name, "values": allowed}, f"validator_call:{call_name}", evidence))
    return rules


def _append_numeric_attribute(
    rules: list[ValidationRule],
    expression: str,
    attribute: str,
    rule: str,
    evidence: str,
) -> None:
    match = re.search(rf"\b{attribute}\s*=\s*(-?\d+)", expression)
    if match:
        rules.append(ValidationRule(rule, int(match.group(1)), "annotation:Size", evidence))


def _first_number_or_string(expression: str) -> int | float | str | None:
    string = _first_string(expression)
    if string is not None:
        try:
            return float(string) if "." in string else int(string)
        except ValueError:
            return string
    match = re.search(r"\(\s*(-?\d+(?:\.\d+)?)", expression)
    if not match:
        return None
    return float(match.group(1)) if "." in match.group(1) else int(match.group(1))


def _first_string(expression: str) -> str | None:
    match = re.search(r'"((?:\\.|[^"\\])*)"', expression)
    return bytes(match.group(1), "utf-8").decode("unicode_escape") if match else None


def _constant_tokens(value: str) -> list[str]:
    return re.findall(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*", value)


def _strip_literal(value: str) -> str:
    stripped = value.strip()
    if len(stripped) >= 2 and stripped[0] == stripped[-1] == '"':
        return bytes(stripped[1:-1], "utf-8").decode("unicode_escape")
    return stripped
