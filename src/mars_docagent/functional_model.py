from __future__ import annotations

import re
from typing import Any


# HTTP method -> (lifecycle order, action verb, whether it targets a single item).
_LIFECYCLE = {
    "POST": (1, "Create", False),
    "GET_LIST": (2, "List", False),
    "GET_ITEM": (3, "Retrieve", True),
    "PUT": (4, "Update", True),
    "PATCH": (4, "Update", True),
    "DELETE": (5, "Delete", True),
}


def _is_item_path(path: str) -> bool:
    return path.rstrip("/").endswith("}")


def _resource_name(path: str) -> str:
    parts = [p for p in path.split("/") if p and not p.startswith("{")]
    if not parts:
        return "resource"
    return parts[-1]


def _op_key(method: str, path: str) -> str:
    if method == "GET":
        return "GET_ITEM" if _is_item_path(path) else "GET_LIST"
    return method


def _singular(word: str) -> str:
    if word.endswith("ies"):
        return word[:-3] + "y"
    if word.endswith("ses"):
        return word[:-2]
    if word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def _humanize(name: str) -> str:
    spaced = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name).replace("-", " ").replace("_", " ")
    return spaced.strip().lower()


def _group_by_resource(endpoints: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for endpoint in endpoints:
        path = str(endpoint.get("path") or endpoint.get("absolute_path") or "")
        groups.setdefault(_resource_name(path), []).append(endpoint)
    return groups


def derive_unit_flows(endpoints: list[dict[str, Any]]) -> list[str]:
    """Return short lifecycle flow descriptions (strings) for a unit's endpoints."""
    flows: list[str] = []
    for resource, group in sorted(_group_by_resource(endpoints).items()):
        steps = _lifecycle_steps(group)
        label = (_singular(_humanize(resource)) or "resource").title()
        if len(steps) >= 2:
            flows.append(f"{label} lifecycle: " + " → ".join(verb for _, verb, _ in steps))
        elif len(steps) == 1:
            # Single-operation resource: a one-step use case, not a lifecycle.
            flows.append(f"{label} use case: {steps[0][1]} {label}")
    return flows


def _lifecycle_steps(group: list[dict[str, Any]]) -> list[tuple[int, str, list[str]]]:
    by_op: dict[str, list[str]] = {}
    for endpoint in group:
        key = _op_key(str(endpoint.get("method")), str(endpoint.get("path") or endpoint.get("absolute_path") or ""))
        eid = endpoint.get("endpoint_id")
        if eid:
            by_op.setdefault(key, []).append(str(eid))
    steps: list[tuple[int, str, list[str]]] = []
    for op, ids in by_op.items():
        order, verb, _ = _LIFECYCLE.get(op, (9, op.title(), False))
        steps.append((order, verb, ids))
    return sorted(steps, key=lambda item: item[0])


def build_functional_model(contracts: list[dict[str, Any]], *, product_name: str = "API") -> dict[str, Any]:
    """Build a deterministic functional model (§15) from ready endpoint contracts."""
    ready = [c for c in contracts if c.get("publish_status") == "ready"]
    capabilities: list[dict[str, Any]] = []
    flows: list[dict[str, Any]] = []
    for resource, group in sorted(_group_by_resource(ready).items()):
        label = _singular(_humanize(resource)).title() or "Resource"
        capability_id = "cap-" + re.sub(r"[^a-z0-9]+", "-", resource.lower()).strip("-")
        endpoint_ids = [str(e["endpoint_id"]) for e in group if e.get("endpoint_id")]
        capabilities.append(
            {
                "capability_id": capability_id,
                "name": f"Manage {label}",
                "endpoint_ids": endpoint_ids,
            }
        )
        steps = _lifecycle_steps(group)
        if len(steps) < 2:
            continue
        flows.append(
            {
                "flow_id": "flow-" + re.sub(r"[^a-z0-9]+", "-", resource.lower()).strip("-"),
                "name": f"{label} lifecycle",
                "purpose": f"Create, read, update and delete {label} resources.",
                "steps": [
                    {
                        "order": order,
                        "endpoint_ids": ids,
                        "action": f"{verb} {label}",
                        "result": _result_for(verb, label),
                    }
                    for order, verb, ids in steps
                ],
                "failure_paths": [],
                "status": "observed",
            }
        )
    return {
        "schema_version": "1.0",
        "product": {"name": product_name},
        "actors": [],
        "capabilities": capabilities,
        "data_concepts": [],
        "flows": flows,
        "open_questions": [],
    }


def _result_for(verb: str, label: str) -> str:
    return {
        "Create": f"a new {label} is created",
        "List": f"existing {label} resources are returned",
        "Retrieve": f"the requested {label} is returned",
        "Update": f"the {label} is updated",
        "Delete": f"the {label} is removed",
    }.get(verb, f"{label} {verb.lower()} completed")
