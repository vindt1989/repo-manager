from __future__ import annotations

import json
from typing import Any, Callable

from mars_docagent.contracts import load_contract, validate_contract


def parse_contract_json(
    raw: str,
    contract_name: str,
    *,
    deterministic_defaults: dict[str, Any] | None = None,
) -> dict[str, Any]:
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
        if text.endswith("```"):
            text = text[: text.rfind("```")]
        text = text.strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"LLM returned invalid JSON for {contract_name}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(
            f"LLM output for {contract_name} must be a JSON object, "
            f"got {type(data).__name__}"
        )
    if len(data) == 1:
        wrapper, nested = next(iter(data.items()))
        if wrapper in {contract_name, "data", "output", "response", "result"} and isinstance(nested, dict):
            data = nested
    data = _normalize_known_aliases(data, contract_name)
    for key, value in (deterministic_defaults or {}).items():
        data.setdefault(key, value)
    try:
        validate_contract(contract_name, data)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(
            f"LLM output failed {contract_name} schema validation: {exc}"
        ) from exc
    return data


def _normalize_known_aliases(data: dict[str, Any], contract_name: str) -> dict[str, Any]:
    if contract_name == "system_understanding":
        return _normalize_system_understanding(data)
    if contract_name == "documentation_units":
        return _normalize_documentation_units(data)
    if contract_name != "investigation_plan":
        return data
    investigations = data.get("investigations")
    if not isinstance(investigations, list):
        return data
    for item in investigations:
        if not isinstance(item, dict):
            continue
        if "targets" not in item and "target" in item:
            target = item.pop("target")
            item["targets"] = target if isinstance(target, list) else [target]
        if not item.get("question"):
            item["question"] = _investigation_question(
                str(item.get("strategy") or "investigation"),
                [str(value) for value in item.get("targets", [])],
            )
    data["investigations"] = _coalesce_file_investigations(investigations)
    return data


def _normalize_documentation_units(data: dict[str, Any]) -> dict[str, Any]:
    """Heal duplicate endpoint ids the Analyst emits on large repos.

    The documentation_units schema requires uniqueItems on each unit's id lists,
    and a single endpoint may belong to only one unit. On big surfaces (observed
    on apache-fineract: 900+ endpoints) the LLM repeats ids inside one unit and
    across units. Rather than fail the whole run on schema validation, collapse
    duplicates within each unit and keep each id in the first unit that claims it.
    """
    units = data.get("units")
    if not isinstance(units, list):
        return data
    claimed_ready: set[str] = set()
    claimed_partial: set[str] = set()
    for unit in units:
        if not isinstance(unit, dict):
            continue
        unit["ready_endpoint_ids"] = _dedupe_against(unit.get("ready_endpoint_ids"), claimed_ready)
        unit["partial_endpoint_ids"] = _dedupe_against(unit.get("partial_endpoint_ids"), claimed_partial)
    return data


def _dedupe_against(values: Any, claimed: set[str]) -> list[str]:
    if not isinstance(values, list):
        return []
    unique: list[str] = []
    for value in values:
        text = str(value)
        if text not in claimed:
            claimed.add(text)
            unique.append(text)
    return unique


def _normalize_system_understanding(data: dict[str, Any]) -> dict[str, Any]:
    """Heal evidence_coverage so its values satisfy the schema (number >= 0).

    The Analyst sometimes emits a descriptive string for a coverage entry, e.g.
    ``"inv-explore-pom": "files_covered=1 (pom.xml)"`` instead of ``1``. Rather
    than fail the whole run on a single mistyped scalar, coerce each value to the
    first non-negative number it contains; drop entries with no number at all.
    """
    coverage = data.get("evidence_coverage")
    if not isinstance(coverage, dict):
        return data
    healed: dict[str, Any] = {}
    for key, value in coverage.items():
        number = _coerce_coverage_number(value)
        if number is not None:
            healed[key] = number
    data["evidence_coverage"] = healed
    return data


def _coerce_coverage_number(value: Any) -> float | int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value if value >= 0 else None
    if isinstance(value, str):
        import re

        match = re.search(r"\d+(?:\.\d+)?", value)
        if match:
            return float(match.group(0))
    return None


def _coalesce_file_investigations(
    investigations: list[Any],
) -> list[Any]:
    if len(investigations) <= 20:
        return investigations

    mergeable = {"inspect_files", "find_tests"}
    retained: list[Any] = []
    grouped_targets: dict[str, list[str]] = {strategy: [] for strategy in mergeable}
    for item in investigations:
        if not isinstance(item, dict) or item.get("strategy") not in mergeable:
            retained.append(item)
            continue
        strategy = str(item["strategy"])
        for target in item.get("targets", []):
            value = str(target)
            if value not in grouped_targets[strategy]:
                grouped_targets[strategy].append(value)

    merged: list[dict[str, Any]] = []
    for strategy in sorted(mergeable):
        targets = grouped_targets[strategy]
        for index in range(0, len(targets), 20):
            batch = targets[index : index + 20]
            merged.append(
                {
                    "investigation_id": f"inv-{strategy.replace('_', '-')}-batch-{index // 20 + 1:02d}",
                    "question": _investigation_question(strategy, batch),
                    "strategy": strategy,
                    "targets": batch,
                }
            )

    normalized = retained + merged
    return normalized[:20]


def _investigation_question(strategy: str, targets: list[str]) -> str:
    scope = ", ".join(targets[:3])
    if len(targets) > 3:
        scope += f", and {len(targets) - 3} more"
    if strategy == "inspect_files":
        return f"What architectural and integration evidence is present in these files: {scope}?"
    if strategy == "find_tests":
        return f"What tested behavior and evidence is associated with these targets: {scope}?"
    if strategy == "inspect_module_boundaries":
        return f"What public surfaces and dependencies define these module boundaries: {scope}?"
    if strategy == "compare_modules":
        return f"What relevant similarities and differences exist between these modules: {scope}?"
    return f"What dependencies and relationships are connected to these targets: {scope}?"


def request_contract_json(
    call_llm: Callable[..., str],
    *,
    contract_name: str,
    system: str,
    user: str,
    model: str,
    temperature: float,
    max_tokens: int,
    timeout_seconds: int,
    schema_retries: int = 2,
    deterministic_defaults: dict[str, Any] | None = None,
) -> dict[str, Any]:
    schema_guide = _contract_guide(contract_name)
    base_prompt = (
        f"{user}\n\n"
        f"Required JSON structure for {contract_name}:\n{schema_guide}\n"
        "Use exactly these property names. Do not add wrapper keys or generic "
        "collections such as claims when the schema requires categorized arrays."
    )
    prompt = base_prompt
    for attempt in range(schema_retries + 1):
        raw = call_llm(
            system=system,
            user=prompt,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout_seconds=timeout_seconds,
        )
        try:
            return parse_contract_json(
                raw,
                contract_name,
                deterministic_defaults=deterministic_defaults,
            )
        except ValueError as exc:
            if attempt >= schema_retries:
                raise
            validation_error = str(exc)
            if len(validation_error) > 800:
                validation_error = validation_error[:800] + "…"
            prompt = (
                f"{base_prompt}\n\n"
                "Your previous response did not match the required JSON schema. "
                f"Validation error: {validation_error}. Return the {contract_name} object directly "
                "at the JSON root, without any wrapper key. Return JSON only."
            )
    raise ValueError(f"Could not obtain valid {contract_name} JSON")


def _contract_guide(contract_name: str) -> str:
    schema = load_contract(contract_name)
    guide = _schema_guide(schema, root=schema)
    return json.dumps(guide, ensure_ascii=True, separators=(",", ":"))


def _schema_guide(schema: dict[str, Any], *, root: dict[str, Any]) -> Any:
    if "$ref" in schema:
        target: Any = root
        for part in str(schema["$ref"]).removeprefix("#/").split("/"):
            target = target[part]
        return _schema_guide(target, root=root)
    if "const" in schema:
        return schema["const"]
    if "enum" in schema:
        return {"enum": schema["enum"]}
    schema_type = schema.get("type")
    if schema_type == "object":
        required = set(schema.get("required", []))
        properties = schema.get("properties", {})
        return {
            key: {
                "required": key in required,
                "shape": _schema_guide(value, root=root),
            }
            for key, value in properties.items()
        }
    if schema_type == "array":
        return [_schema_guide(schema.get("items", {}), root=root)]
    result: dict[str, Any] = {"type": schema_type or "any"}
    for key in ("pattern", "minimum", "maximum", "minLength", "minItems", "maxItems"):
        if key in schema:
            result[key] = schema[key]
    return result
