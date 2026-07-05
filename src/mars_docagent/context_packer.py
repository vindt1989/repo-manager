from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from mars_docagent.models import EndpointContract, SchemaDefinition


PUBLICATION_RULES = [
    "Only endpoints with publish_status=ready may appear in public documentation.",
    "Do not invent endpoints, schemas, auth, status codes, errors, examples, permissions, or tests.",
    "Every public claim must cite endpoint_id and source artifact ids.",
    "Internal, test, debug, and sensitive admin endpoints are excluded.",
    "Missing evidence must be described as backlog, not completed contract.",
]


def build_context_packs(
    slices: list[dict[str, Any]],
    contracts: list[EndpointContract],
    schemas: dict[str, SchemaDefinition],
    examples: dict[str, dict[str, Any]],
    output_dir: Path,
    *,
    target_tokens: int = 120000,
    hard_limit_tokens: int = 200000,
    reserved_output_tokens: int = 32000,
    max_output_tokens: int = 16000,
    max_endpoints_per_pack: int = 6,
) -> dict[str, Any]:
    packs_dir = output_dir / "context_packs"
    packs_dir.mkdir(parents=True, exist_ok=True)
    contract_by_id = {item.endpoint_id: item for item in contracts}
    budget_rows: list[dict[str, Any]] = []

    for item in slices:
        packs = _packs_within_budget(
            item,
            contract_by_id,
            schemas,
            examples,
            target_tokens,
            hard_limit_tokens,
            reserved_output_tokens,
            max_output_tokens,
            max_endpoints_per_pack,
        )
        for pack in packs:
            estimated = _estimate_tokens(pack)
            if estimated > hard_limit_tokens:
                pack = _compact_single_endpoint_pack(pack)
                estimated = _estimate_tokens(pack)
            if estimated > hard_limit_tokens:
                raise ValueError(f"context pack {pack['slice_id']} exceeds hard token limit: {estimated} > {hard_limit_tokens}")
            _write_pack(pack, packs_dir, estimated, budget_rows, target_tokens, hard_limit_tokens, reserved_output_tokens)

    report = {
        "target_tokens": target_tokens,
        "hard_limit_tokens": hard_limit_tokens,
        "reserved_output_tokens": reserved_output_tokens,
        "max_output_tokens": max_output_tokens,
        "max_endpoints_per_pack": max_endpoints_per_pack,
        "packs": budget_rows,
    }
    (output_dir / "context_budget_report.json").write_text(json.dumps(report, indent=2, ensure_ascii=True), encoding="utf-8")
    return report


def _write_pack(
    pack: dict[str, Any],
    packs_dir: Path,
    estimated: int,
    budget_rows: list[dict[str, Any]],
    target_tokens: int,
    hard_limit_tokens: int,
    reserved_output_tokens: int,
) -> None:
    pack["budget"]["estimated_input_tokens"] = estimated
    path = packs_dir / f"{pack['slice_id']}.json"
    path.write_text(json.dumps(pack, indent=2, ensure_ascii=True), encoding="utf-8")
    budget_rows.append(
        {
            "slice_id": pack["slice_id"],
            "estimated_input_tokens": estimated,
            "target_tokens": target_tokens,
            "hard_limit_tokens": hard_limit_tokens,
            "reserved_output_tokens": reserved_output_tokens,
            "estimated_output_tokens": pack["budget"]["estimated_output_tokens"],
            "endpoint_count": len(pack.get("endpoints_ready", [])),
            "status": "ok" if estimated <= target_tokens else "over_target",
            "path": f"context_packs/{pack['slice_id']}.json",
        }
    )


def _packs_within_budget(
    item: dict[str, Any],
    contract_by_id: dict[str, EndpointContract],
    schemas: dict[str, SchemaDefinition],
    examples: dict[str, dict[str, Any]],
    target_tokens: int,
    hard_limit_tokens: int,
    reserved_output_tokens: int,
    max_output_tokens: int,
    max_endpoints_per_pack: int,
) -> list[dict[str, Any]]:
    pack = _pack_for_slice(item, contract_by_id, schemas, examples, target_tokens, hard_limit_tokens, reserved_output_tokens)
    input_tokens = _estimate_tokens(pack)
    output_tokens = _estimate_output_tokens(pack)
    endpoint_count = len(item["endpoint_ids"])
    pack["budget"]["estimated_output_tokens"] = output_tokens
    if (
        input_tokens <= target_tokens
        and output_tokens <= int(max_output_tokens * 0.8)
        and endpoint_count <= max_endpoints_per_pack
    ) or endpoint_count <= 1:
        return [pack]
    midpoint = max(1, len(item["endpoint_ids"]) // 2)
    result: list[dict[str, Any]] = []
    for index, endpoint_ids in enumerate((item["endpoint_ids"][:midpoint], item["endpoint_ids"][midpoint:]), start=1):
        child = dict(item)
        child["slice_id"] = f"{item['slice_id']}-part-{index:02d}"
        child["endpoint_ids"] = endpoint_ids
        child["endpoints"] = [endpoint for endpoint in item.get("endpoints", []) if endpoint.get("endpoint_id") in set(endpoint_ids)]
        result.extend(
            _packs_within_budget(
                child,
                contract_by_id,
                schemas,
                examples,
                target_tokens,
                hard_limit_tokens,
                reserved_output_tokens,
                max_output_tokens,
                max_endpoints_per_pack,
            )
        )
    return result


def _pack_for_slice(
    item: dict[str, Any],
    contract_by_id: dict[str, EndpointContract],
    schemas: dict[str, SchemaDefinition],
    examples: dict[str, dict[str, Any]],
    target_tokens: int,
    hard_limit_tokens: int,
    reserved_output_tokens: int,
) -> dict[str, Any]:
    endpoint_ids = [endpoint_id for endpoint_id in item["endpoint_ids"] if endpoint_id in contract_by_id]
    endpoints = [contract_by_id[endpoint_id].to_dict() for endpoint_id in endpoint_ids]
    root_names = {name for endpoint in endpoints for name in (endpoint.get("request_schema"), endpoint.get("response_schema")) if name and name in schemas}
    schema_names = sorted(_collect_schema_closure(root_names, schemas))
    return {
        "schema_version": "1.0",
        "slice_id": item["slice_id"],
        "objective": item["objective"],
        "publication_rules": PUBLICATION_RULES,
        "endpoints_ready": endpoints,
        "schemas": {name: schemas[name].to_dict() for name in schema_names},
        "examples": {endpoint_id: examples[endpoint_id] for endpoint_id in endpoint_ids if endpoint_id in examples},
        "evidence": {
            "source_artifacts": [
                "endpoint_contract_matrix.json",
                "schema_catalog.json",
                "examples.json",
                "test_evidence.json",
                "documentation_slices.json",
            ],
            "test_files": sorted({test for endpoint in endpoints for test in endpoint.get("test_files", [])}),
        },
        "dependencies": {
            "incoming": item.get("incoming_relations", []),
            "outgoing": item.get("outgoing_relations", []),
        },
        "limitations": item.get("non_publishable_limitations", []),
        "budget": {
            "target_tokens": target_tokens,
            "hard_limit_tokens": hard_limit_tokens,
            "reserved_output_tokens": reserved_output_tokens,
        },
    }


def _collect_schema_closure(
    root_names: set[str], schemas: dict[str, SchemaDefinition]
) -> set[str]:
    """Expand the root request/response schemas to include the nested DTO types
    their fields reference, so the writer never cites an undefined schema."""
    from .dto_catalog import referenced_schema_types, resolve_index

    index = resolve_index(schemas)
    collected: set[str] = set()
    queue = list(root_names)
    while queue:
        name = queue.pop()
        if name in collected or name not in schemas:
            continue
        collected.add(name)
        for field in schemas[name].fields:
            for referenced in referenced_schema_types(getattr(field, "type", "") or ""):
                target = referenced if referenced in schemas else index.get(referenced) or index.get(referenced.split(".")[-1])
                if target and target not in collected:
                    queue.append(target)
    return collected


def _estimate_tokens(value: object) -> int:
    return max(1, len(json.dumps(value, ensure_ascii=True)) // 4)


def _estimate_output_tokens(pack: dict[str, Any]) -> int:
    endpoints = pack.get("endpoints_ready", [])
    schema_fields = sum(len(schema.get("fields", [])) for schema in pack.get("schemas", {}).values())
    examples = pack.get("examples", {})
    example_tokens = min(900, len(json.dumps(examples, ensure_ascii=True)) // 16)
    return 350 + len(endpoints) * 380 + min(600, schema_fields * 4) + example_tokens


def _compact_single_endpoint_pack(pack: dict[str, Any]) -> dict[str, Any]:
    compact = dict(pack)
    compact["schemas"] = {
        name: {
            "name": schema.get("name", name),
            "source_file": schema.get("source_file"),
            "source": schema.get("source"),
            "fields": schema.get("fields", [])[:100],
            "truncated": len(schema.get("fields", [])) > 100,
        }
        for name, schema in dict(pack.get("schemas", {})).items()
    }
    compact.setdefault("limitations", [])
    compact["limitations"] = list(compact["limitations"]) + ["Large schema fields were truncated in this context pack; use schema_catalog.json as source of truth."]
    compact["budget"]["estimated_output_tokens"] = _estimate_output_tokens(compact)
    return compact
