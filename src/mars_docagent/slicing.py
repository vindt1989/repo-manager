from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from mars_docagent.models import EndpointContract, SchemaDefinition


def build_documentation_slices(
    contracts: list[EndpointContract],
    schemas: dict[str, SchemaDefinition],
    examples: dict[str, dict[str, Any]],
    output_dir: Path,
    *,
    max_endpoints_per_slice: int = 12,
) -> list[dict[str, Any]]:
    dependency_map = _load_dependency_map(output_dir)
    ready = [item for item in contracts if item.publish_status == "ready"]
    backlog = [item for item in contracts if item.publish_status != "ready"]
    grouped: dict[str, list[EndpointContract]] = {}
    for contract in ready:
        grouped.setdefault(_domain_for(contract), []).append(contract)

    slices: list[dict[str, Any]] = []
    for domain, items in sorted(grouped.items()):
        ordered = sorted(items, key=lambda item: (item.path, item.method))
        for index, chunk in enumerate(_chunks(ordered, max_endpoints_per_slice), start=1):
            suffix = "" if len(ordered) <= max_endpoints_per_slice else f"-{index:02d}"
            slice_id = f"{domain}{suffix}"
            schema_names = sorted({name for item in chunk for name in (item.request_schema, item.response_schema) if name and name in schemas})
            endpoint_ids = [item.endpoint_id for item in chunk]
            dependencies = [dependency_map.get(f"{item.method} {item.absolute_path}", {}) for item in chunk]
            slices.append(
                {
                    "slice_id": slice_id,
                    "domain": domain,
                    "objective": f"Document ready public endpoints for {domain}.",
                    "endpoint_ids": endpoint_ids,
                    "endpoints": [_endpoint_ref(item) for item in chunk],
                    "schemas": schema_names,
                    "examples": [endpoint_id for endpoint_id in endpoint_ids if endpoint_id in examples],
                    "direct_tests": sorted({test for item in chunk for test in item.test_files if item.test_evidence == "direct"}),
                    "related_tests": sorted({test for item in chunk for test in item.test_files if item.test_evidence != "direct"}),
                    "incoming_relations": sorted({relation for dependency in dependencies for relation in dependency.get("incoming", [])}),
                    "outgoing_relations": sorted({relation for dependency in dependencies for relation in dependency.get("outgoing", [])}),
                    "graphify_enriched": any(dependency.get("graphify_enriched") for dependency in dependencies),
                    "expected_claims": _expected_claims(chunk),
                    "non_publishable_limitations": _limitations_for_domain(domain, backlog),
                    "budget": {
                        "target_tokens": 30000,
                        "hard_limit_tokens": 60000,
                        "reserved_output_tokens": 8000,
                    },
                }
            )

    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "documentation_slices.json").write_text(json.dumps({"slices": slices}, indent=2, ensure_ascii=True), encoding="utf-8")
    return slices


def _load_dependency_map(output_dir: Path) -> dict[str, dict[str, Any]]:
    path = output_dir / "endpoint_dependency_map.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return data.get("endpoints", {}) if isinstance(data, dict) else {}


def _domain_for(contract: EndpointContract) -> str:
    parts = [part for part in contract.path.strip("/").split("/") if part and not part.startswith("{")]
    candidates = [part for part in parts if not re.fullmatch(r"v[0-9]+", part) and part != "api"]
    raw = candidates[0] if candidates else "general"
    return re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-") or "general"


def _chunks(items: list[EndpointContract], size: int) -> list[list[EndpointContract]]:
    return [items[index : index + size] for index in range(0, len(items), size)] or []


def _endpoint_ref(contract: EndpointContract) -> dict[str, Any]:
    return {
        "endpoint_id": contract.endpoint_id,
        "method": contract.method,
        "absolute_path": contract.absolute_path,
        "auth": contract.auth,
        "request_schema": contract.request_schema,
        "response_schema": contract.response_schema,
        "status_codes": contract.status_codes,
        "test_evidence": contract.test_evidence,
        "source_files": [contract.source_file],
    }


def _expected_claims(contracts: list[EndpointContract]) -> list[dict[str, str]]:
    claims: list[dict[str, str]] = []
    for contract in contracts:
        for claim_type in ("endpoint", "path", "method", "auth", "status"):
            claims.append({"endpoint_id": contract.endpoint_id, "type": claim_type})
        for schema_type, schema in (("request_schema", contract.request_schema), ("response_schema", contract.response_schema)):
            if schema:
                claims.append({"endpoint_id": contract.endpoint_id, "type": schema_type, "schema": schema})
    return claims


def _limitations_for_domain(domain: str, backlog: list[EndpointContract]) -> list[dict[str, Any]]:
    items = [item for item in backlog if _domain_for(item) == domain]
    return [
        {
            "endpoint_id": item.endpoint_id,
            "method": item.method,
            "absolute_path": item.absolute_path,
            "publish_status": item.publish_status,
            "missing": item.missing,
        }
        for item in sorted(items, key=lambda item: (item.path, item.method))
    ]
