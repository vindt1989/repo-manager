"""Functional slicing utilities for Repo Manager 1.0.

The Analyst proposes documentation units in documentation_units.json.
This module provides Python-level validation and context-pack assembly
that the Orchestrator runs after receiving the Analyst's slicing output.

Responsibilities:
- Validate that each ready endpoint appears in exactly one unit (no dups, no gaps).
- Distribute unassigned partial endpoints to the nearest unit by shared components.
- Build per-unit context packs from the contract matrix and system_understanding.
- Produce writer-friendly summaries of unit sets for status reporting.

These functions are LangGraph-agnostic: they take plain dicts and return
plain dicts. Orchestration is Codex's responsibility.
"""
from __future__ import annotations

from typing import Any


# ─────────────────────────────────────────────────────────────────────────────
# Coverage validation
# ─────────────────────────────────────────────────────────────────────────────


def validate_unit_coverage(
    units_doc: dict[str, Any],
    ready_endpoint_ids: set[str],
    partial_endpoint_ids: set[str] | None = None,
) -> list[str]:
    """Validate that the Analyst's slicing covers every ready endpoint exactly once.

    Args:
        units_doc:           documentation_units.json dict from the Analyst.
        ready_endpoint_ids:  All endpoint_ids with publish_status=ready.
        partial_endpoint_ids: Optional set of partial IDs for reference checks.

    Returns:
        List of error strings. Empty list means the slicing is valid.
    """
    errors: list[str] = []
    units = units_doc.get("units", [])

    seen_ready: dict[str, str] = {}   # endpoint_id → first unit_id that claimed it
    seen_partial: dict[str, str] = {} # endpoint_id → first unit_id
    unit_ids_seen: set[str] = set()

    for unit in units:
        unit_id = unit.get("unit_id", "<no id>")

        if unit_id in unit_ids_seen:
            errors.append(f"duplicate unit_id: {unit_id!r}")
        unit_ids_seen.add(unit_id)

        for ep_id in unit.get("ready_endpoint_ids", []):
            if ep_id in seen_ready:
                errors.append(
                    f"endpoint {ep_id!r} appears in multiple units: "
                    f"{seen_ready[ep_id]!r} and {unit_id!r}"
                )
            else:
                seen_ready[ep_id] = unit_id

        for ep_id in unit.get("partial_endpoint_ids", []):
            if ep_id in seen_partial:
                errors.append(
                    f"partial endpoint {ep_id!r} appears in multiple units: "
                    f"{seen_partial[ep_id]!r} and {unit_id!r}"
                )
            else:
                seen_partial[ep_id] = unit_id

    # Check for ready endpoints missing from the slicing
    sliced_ids = set(seen_ready.keys())
    missing = ready_endpoint_ids - sliced_ids
    for ep_id in sorted(missing):
        errors.append(f"ready endpoint {ep_id!r} is not assigned to any unit")

    # Check for invented ready endpoints (in slicing but not in contract matrix)
    invented = sliced_ids - ready_endpoint_ids
    for ep_id in sorted(invented):
        errors.append(
            f"unit claims ready endpoint {ep_id!r} but it is not in contract matrix"
        )

    return errors


# ─────────────────────────────────────────────────────────────────────────────
# Partial endpoint assignment
# ─────────────────────────────────────────────────────────────────────────────


def assign_partial_endpoints_to_nearest_unit(
    units_doc: dict[str, Any],
    unassigned_partial_ids: list[str],
    *,
    component_affinity: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Distribute unassigned partial endpoints to the best-matching unit.

    "Best-matching" is determined by component_affinity (a mapping from
    endpoint_id to component name). If no affinity is available, partials are
    spread evenly across units in document order.

    Args:
        units_doc:            Current documentation_units.json dict.
        unassigned_partial_ids: Partial endpoint IDs not yet in any unit.
        component_affinity:   Optional {endpoint_id: component_name}; the unit
                              whose `components` list contains that name gets priority.

    Returns:
        Updated copy of units_doc with unassigned partials distributed.
    """
    if not unassigned_partial_ids:
        return units_doc

    import copy
    updated = copy.deepcopy(units_doc)
    units = updated.get("units", [])
    if not units:
        return updated

    component_affinity = component_affinity or {}

    # Build reverse index: component_name → unit index
    component_to_unit: dict[str, int] = {}
    for idx, unit in enumerate(units):
        for component in unit.get("components", []):
            component_to_unit.setdefault(component.lower(), idx)

    round_robin_idx = 0
    for ep_id in unassigned_partial_ids:
        target_component = component_affinity.get(ep_id, "")
        unit_idx = component_to_unit.get(target_component.lower(), -1)
        if unit_idx < 0:
            unit_idx = round_robin_idx % len(units)
            round_robin_idx += 1

        existing = units[unit_idx].get("partial_endpoint_ids") or []
        if ep_id not in existing:
            units[unit_idx]["partial_endpoint_ids"] = existing + [ep_id]

    return updated


# ─────────────────────────────────────────────────────────────────────────────
# Context pack assembly
# ─────────────────────────────────────────────────────────────────────────────


def build_unit_context_pack(
    unit: dict[str, Any],
    endpoint_registry: dict[str, dict[str, Any]],
    schema_registry: dict[str, dict[str, Any]],
    *,
    examples: dict[str, Any] | None = None,
    dependencies: dict[str, Any] | None = None,
    partial_evidence_map: list[dict[str, Any]] | None = None,
    max_schemas: int = 10,
) -> dict[str, Any]:
    """Build a Writer context pack from an Analyst documentation unit.

    Args:
        unit:              A single unit dict from documentation_units.json.
        endpoint_registry: {endpoint_id: endpoint_dict} from contract matrix.
        schema_registry:   {schema_name: schema_dict} from contract matrix.
        examples:          Optional per-endpoint examples.
        dependencies:      Optional per-endpoint dependency info.
        partial_evidence_map: From partial_evidence_map.json produced by Codex.
        max_schemas:       Cap on number of schemas included in the pack.

    Returns:
        Context pack dict compatible with write_slices_with_llm().
    """
    examples = examples or {}
    dependencies = dependencies or {}

    ready_ids: list[str] = unit.get("ready_endpoint_ids") or []
    partial_ids: list[str] = unit.get("partial_endpoint_ids") or []

    # Resolve ready endpoints from registry
    endpoints_ready = [
        endpoint_registry[ep_id]
        for ep_id in ready_ids
        if ep_id in endpoint_registry
    ]

    # Collect schemas referenced by ready endpoints, including generic wrappers
    # such as List<ScorecardData>.
    schema_names: set[str] = set()
    for ep in endpoints_ready:
        for field in ("request_schema", "response_schema"):
            name = ep.get(field)
            schema_names.update(_known_schema_names(str(name or ""), schema_registry))
    # Add schemas explicitly listed in the unit
    for name in (unit.get("schemas_used") or []):
        schema_names.update(_known_schema_names(str(name), schema_registry))
    for name in list(schema_names):
        schema = schema_registry.get(name, {})
        for field in schema.get("fields", []):
            schema_names.update(_known_schema_names(str(field.get("type") or ""), schema_registry))

    schemas = {
        name: schema_registry[name]
        for name in sorted(schema_names)[:max_schemas]
    }

    # Resolve partial endpoint info from the evidence map
    partial_endpoints: list[dict[str, Any]] = []
    if partial_evidence_map:
        partial_set = set(partial_ids)
        for entry in partial_evidence_map:
            if entry.get("endpoint_id") in partial_set:
                partial_endpoints.append(entry)

    return {
        "slice_id": unit.get("unit_id", ""),
        "objective": unit.get("purpose", ""),
        "endpoints_ready": endpoints_ready,
        "schemas": schemas,
        "examples": {ep_id: examples[ep_id] for ep_id in ready_ids if ep_id in examples},
        "dependencies": {ep_id: dependencies[ep_id] for ep_id in ready_ids if ep_id in dependencies},
        "partial_endpoints": partial_endpoints,
        # Extra unit metadata for the Writer prompt
        "_unit_name": unit.get("name", ""),
        "_unit_components": unit.get("components", []),
        "_unit_flows": unit.get("flows", []),
        "_unit_open_questions": unit.get("open_questions", []),
    }


def _known_schema_names(value: str, registry: dict[str, dict[str, Any]]) -> set[str]:
    import re

    candidates = {value}
    candidates.update(re.findall(r"[A-Za-z_][A-Za-z0-9_.$]*", value))
    return {
        candidate.rsplit(".", 1)[-1]
        for candidate in candidates
        if candidate.rsplit(".", 1)[-1] in registry
    }


# ─────────────────────────────────────────────────────────────────────────────
# Reporting utilities
# ─────────────────────────────────────────────────────────────────────────────


def summarize_units(units_doc: dict[str, Any]) -> str:
    """Produce a compact human-readable summary of all documentation units.

    Used for status reporting and handoff notes.
    """
    units = units_doc.get("units", [])
    if not units:
        return "No documentation units defined."

    lines: list[str] = [f"{len(units)} documentation unit(s):"]
    for unit in units:
        ready_count = len(unit.get("ready_endpoint_ids") or [])
        partial_count = len(unit.get("partial_endpoint_ids") or [])
        readiness = unit.get("readiness", "?")
        name = unit.get("name", unit.get("unit_id", "?"))
        gaps = ""
        if partial_count:
            gaps = f", {partial_count} partial"
        lines.append(
            f"  [{readiness}] {name} — {ready_count} ready{gaps}"
        )
    open_q = sum(len(u.get("open_questions") or []) for u in units)
    if open_q:
        lines.append(f"  {open_q} open question(s) across all units")
    return "\n".join(lines)


def count_ready_coverage(
    units_doc: dict[str, Any],
    total_ready: int,
) -> dict[str, Any]:
    """Return coverage statistics for the slicing."""
    units = units_doc.get("units", [])
    sliced_ids: set[str] = set()
    for unit in units:
        sliced_ids.update(unit.get("ready_endpoint_ids") or [])
    covered = len(sliced_ids)
    return {
        "total_ready": total_ready,
        "covered_by_slicing": covered,
        "uncovered": total_ready - covered,
        "coverage_pct": round(100 * covered / total_ready, 1) if total_ready else 100.0,
        "unit_count": len(units),
    }
