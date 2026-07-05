from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any, Callable

from mars_docagent.functional_slicing import (
    assign_partial_endpoints_to_nearest_unit,
    build_unit_context_pack,
    validate_unit_coverage,
)
from mars_docagent.contracts import validate_contract
from mars_docagent.understanding import get_factual_claims


PUBLICATION_RULES = [
    "Only endpoints with publish_status=ready may appear in public documentation.",
    "Do not invent endpoints, schemas, auth, status codes, errors, examples, permissions, or tests.",
    "Missing evidence must be described as backlog, not completed contract.",
]


def build_functional_writer_packs(
    run_dir: Path,
    units_doc: dict[str, Any],
) -> dict[str, Any]:
    contract_snapshot = _read_json(run_dir / "contract_snapshot.json", {"contracts": []})
    contracts = list(contract_snapshot.get("contracts", []))
    ready_ids = {
        str(item["endpoint_id"])
        for item in contracts
        if item.get("publish_status") == "ready"
    }
    partial_ids = {
        str(item["endpoint_id"])
        for item in contracts
        if item.get("publish_status") == "partial"
    }
    units_doc = reconcile_functional_units(run_dir, units_doc, contracts)
    errors = validate_unit_coverage(units_doc, ready_ids, partial_ids)
    if errors:
        raise ValueError("Functional slicing validation failed: " + "; ".join(errors))

    assigned_partial = {
        str(endpoint_id)
        for unit in units_doc.get("units", [])
        for endpoint_id in unit.get("partial_endpoint_ids", [])
    }
    units_doc = assign_partial_endpoints_to_nearest_unit(
        units_doc,
        sorted(partial_ids - assigned_partial),
    )

    endpoint_registry = {str(item["endpoint_id"]): item for item in contracts}
    schema_catalog = _read_json(run_dir / "schema_catalog.json", {"schemas": []})
    schema_rows = schema_catalog.get("schemas", schema_catalog)
    if isinstance(schema_rows, list):
        schema_registry = {
            str(item.get("name")): item
            for item in schema_rows
            if isinstance(item, dict) and item.get("name")
        }
    else:
        schema_registry = dict(schema_rows)
    examples_doc = _read_json(run_dir / "examples.json", {"examples": {}})
    examples = examples_doc.get("examples", examples_doc)
    partial_doc = _read_json(run_dir / "partial_evidence_map.json", {"endpoints": []})
    partial_map = list(partial_doc.get("endpoints", []))

    staging = run_dir / "context_packs.v22-staging"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    budget_rows: list[dict[str, Any]] = []
    for unit in units_doc.get("units", []):
        pack = build_unit_context_pack(
            unit,
            endpoint_registry,
            schema_registry,
            examples=examples if isinstance(examples, dict) else {},
            partial_evidence_map=partial_map,
        )
        pack.update(
            {
                "schema_version": "1.0",
                "publication_rules": PUBLICATION_RULES,
                "evidence": {
                    "source_artifacts": [
                        "contract_snapshot.json",
                        "schema_catalog.json",
                        "partial_evidence_map.json",
                        "documentation_units.json",
                        "system_understanding.json",
                    ],
                    "functional_claim_ids": list(unit.get("evidence_claim_ids", [])),
                },
                "limitations": list(unit.get("open_questions", [])),
                "budget": {
                    "target_tokens": 120000,
                    "hard_limit_tokens": 200000,
                    "reserved_output_tokens": 32000,
                    "estimated_output_tokens": 16000,
                },
            }
        )
        path = staging / f"{pack['slice_id']}.json"
        path.write_text(json.dumps(pack, indent=2, ensure_ascii=True), encoding="utf-8")
        budget_rows.append(
            {
                "slice_id": pack["slice_id"],
                "endpoint_count": len(pack.get("endpoints_ready", [])),
                "status": "ok",
                "path": f"context_packs/{pack['slice_id']}.json",
            }
        )

    packs_dir = run_dir / "context_packs"
    backup = run_dir / "context_packs.deterministic"
    if backup.exists():
        shutil.rmtree(backup)
    if packs_dir.exists():
        packs_dir.replace(backup)
    staging.replace(packs_dir)
    (run_dir / "documentation_units.json").write_text(
        json.dumps(units_doc, indent=2, ensure_ascii=True),
        encoding="utf-8",
    )
    report = {
        "schema_version": "1.0",
        "source": "analyst_functional_slicing",
        "packs": budget_rows,
    }
    (run_dir / "context_budget_report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=True),
        encoding="utf-8",
    )
    return report


def reconcile_functional_units(
    run_dir: Path,
    proposed: dict[str, Any],
    contracts: list[dict[str, Any]],
) -> dict[str, Any]:
    ready_ids = {
        str(item["endpoint_id"])
        for item in contracts
        if item.get("publish_status") == "ready"
    }
    partial_ids = {
        str(item["endpoint_id"])
        for item in contracts
        if item.get("publish_status") == "partial"
    }
    understanding = _read_json(run_dir / "system_understanding.json", {})
    factual_ids = [str(item["claim_id"]) for item in get_factual_claims(understanding)]
    default_claim_ids = factual_ids[:5] or ["claim-repository-system"]

    units: list[dict[str, Any]] = []
    assigned_ready: set[str] = set()
    assigned_partial: set[str] = set()
    seen_unit_ids: set[str] = set()
    for raw in proposed.get("units", []):
        if not isinstance(raw, dict):
            continue
        # Dedupe within the unit as well as across units: the LLM occasionally
        # repeats the same endpoint id inside one unit's list (seen on large
        # repos), which otherwise survives the cross-unit filter — assigned_ready
        # is only updated after this loop — and trips the non-unique schema and
        # coverage validators downstream.
        ready: list[str] = []
        for value in raw.get("ready_endpoint_ids", []):
            sid = str(value)
            if sid in ready_ids and sid not in assigned_ready and sid not in ready:
                ready.append(sid)
        partial: list[str] = []
        for value in raw.get("partial_endpoint_ids", []):
            sid = str(value)
            if sid in partial_ids and sid not in assigned_partial and sid not in partial:
                partial.append(sid)
        if not ready and not partial:
            continue
        unit = dict(raw)
        unit_id = _unique_unit_id(str(unit.get("unit_id") or "unit-functional"), seen_unit_ids)
        unit["unit_id"] = unit_id
        unit["ready_endpoint_ids"] = ready
        unit["partial_endpoint_ids"] = partial
        proposed_claim_ids = [str(value) for value in unit.get("evidence_claim_ids", [])]
        unit["evidence_claim_ids"] = (
            [value for value in proposed_claim_ids if value in factual_ids]
            if factual_ids
            else proposed_claim_ids
        ) or default_claim_ids
        units.append(unit)
        seen_unit_ids.add(unit_id)
        assigned_ready.update(ready)
        assigned_partial.update(partial)

    contract_by_id = {str(item["endpoint_id"]): item for item in contracts}
    deterministic = _read_json(run_dir / "documentation_slices.json", {"slices": []}).get("slices", [])
    for item in deterministic:
        missing = [
            str(value)
            for value in item.get("endpoint_ids", [])
            if str(value) in ready_ids and str(value) not in assigned_ready
        ]
        if not missing:
            continue
        slice_id = str(item.get("slice_id") or "fallback")
        unit_id = _unique_unit_id(f"unit-{_slug(slice_id)}", seen_unit_ids)
        endpoint_rows = [contract_by_id[value] for value in missing]
        modules = sorted(
            {
                str(row.get("source_file", "")).split("/", 1)[0]
                for row in endpoint_rows
                if row.get("source_file")
            }
        )
        schemas = sorted(
            {
                str(name)
                for row in endpoint_rows
                for name in (row.get("request_schema"), row.get("response_schema"))
                if name
            }
        )
        units.append(
            {
                "unit_id": unit_id,
                "name": str(item.get("domain") or slice_id).replace("-", " ").title(),
                "purpose": str(item.get("objective") or f"Integrate with {slice_id}."),
                "ready_endpoint_ids": missing,
                "partial_endpoint_ids": [],
                "components": modules,
                "flows": [],
                "schemas_used": schemas,
                "open_questions": ["Functional grouping was completed deterministically because the Analyst omitted these endpoints."],
                "readiness": "ready",
                "evidence_claim_ids": default_claim_ids,
            }
        )
        seen_unit_ids.add(unit_id)
        assigned_ready.update(missing)

    units = _split_oversized_units(units, contract_by_id, default_claim_ids)
    _populate_unit_flows(units, contract_by_id)
    result = {"schema_version": "1.0", "units": units}
    validate_contract("documentation_units", result)
    return result


def _populate_unit_flows(units: list[dict[str, Any]], contract_by_id: dict[str, dict[str, Any]]) -> None:
    from .functional_model import derive_unit_flows

    for unit in units:
        if unit.get("flows"):
            continue
        endpoints = [
            contract_by_id[eid]
            for eid in unit.get("ready_endpoint_ids", [])
            if eid in contract_by_id
        ]
        flows = derive_unit_flows(endpoints)
        if flows:
            unit["flows"] = flows


# A single functional unit must stay small enough for the writer to document it
# in one section without truncation. The writer budgets ~380 output tokens per
# endpoint; at the 32k DeepSeek output ceiling this leaves comfortable room for
# ~60 endpoints plus prose, so a domain only splits when it genuinely exceeds
# that — avoiding unnecessary semantic cuts (e.g. loans into loans-01/02).
MAX_UNIT_ENDPOINTS = 20


def _split_oversized_units(
    units: list[dict[str, Any]],
    contract_by_id: dict[str, dict[str, Any]],
    default_claim_ids: list[str],
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[str] = {str(u.get("unit_id")) for u in units}
    for unit in units:
        ready = list(dict.fromkeys(unit.get("ready_endpoint_ids", [])))
        seen_ready = set(ready)
        partial = [p for p in dict.fromkeys(unit.get("partial_endpoint_ids", [])) if p not in seen_ready]
        if len(ready) + len(partial) <= MAX_UNIT_ENDPOINTS:
            result.append(unit)
            continue
        by_domain: dict[str, dict[str, list[str]]] = {}
        for eid in ready:
            by_domain.setdefault(_domain_of(eid, contract_by_id), {"ready": [], "partial": []})["ready"].append(eid)
        for eid in partial:
            by_domain.setdefault(_domain_of(eid, contract_by_id), {"ready": [], "partial": []})["partial"].append(eid)
        for domain in sorted(by_domain):
            buckets = by_domain[domain]
            combined = [("ready", e) for e in buckets["ready"]] + [("partial", e) for e in buckets["partial"]]
            for chunk_index in range(0, len(combined), MAX_UNIT_ENDPOINTS):
                chunk = combined[chunk_index : chunk_index + MAX_UNIT_ENDPOINTS]
                suffix = "" if len(combined) <= MAX_UNIT_ENDPOINTS else f"-{chunk_index // MAX_UNIT_ENDPOINTS + 1:02d}"
                unit_id = _unique_unit_id(f"unit-{_slug(domain)}{suffix}", seen)
                seen.add(unit_id)
                chunk_ready = [e for kind, e in chunk if kind == "ready"]
                chunk_partial = [e for kind, e in chunk if kind == "partial"]
                rows = [contract_by_id[e] for e in chunk_ready + chunk_partial if e in contract_by_id]
                schemas = sorted(
                    {
                        str(name)
                        for row in rows
                        for name in (row.get("request_schema"), row.get("response_schema"))
                        if name
                    }
                )
                result.append(
                    {
                        "unit_id": unit_id,
                        "name": domain.replace("-", " ").replace("_", " ").title(),
                        "purpose": f"Integrate with the {domain.replace('-', ' ')} capability.",
                        "ready_endpoint_ids": chunk_ready,
                        "partial_endpoint_ids": chunk_partial,
                        "components": sorted(
                            {str(r.get("source_file", "")).split("/", 1)[0] for r in rows if r.get("source_file")}
                        ),
                        "flows": [],
                        "schemas_used": schemas,
                        "open_questions": list(unit.get("open_questions", [])),
                        "readiness": "ready",
                        "evidence_claim_ids": list(unit.get("evidence_claim_ids", [])) or default_claim_ids,
                    }
                )
    return result


def _domain_of(endpoint_id: str, contract_by_id: dict[str, dict[str, Any]]) -> str:
    contract = contract_by_id.get(endpoint_id, {})
    path = str(contract.get("path") or contract.get("absolute_path") or "")
    parts = [p for p in path.split("/") if p and not p.startswith("{")]
    for index, part in enumerate(parts):
        if part == "api" or re.fullmatch(r"v\d+", part):
            if index + 1 < len(parts):
                return parts[index + 1]
    return parts[1] if len(parts) > 1 else (parts[0] if parts else "general")


def _unique_unit_id(candidate: str, seen: set[str]) -> str:
    base = candidate if candidate.startswith("unit-") else f"unit-{_slug(candidate)}"
    value = base
    index = 2
    while value in seen:
        value = f"{base}-{index}"
        index += 1
    return value


def _slug(value: str) -> str:
    import re

    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-") or "fallback"


def run_slicing_with_retry(
    run_dir: Path,
    system_understanding: dict[str, Any],
    slicing_call: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]],
    *,
    max_attempts: int = 2,
) -> dict[str, Any]:
    snapshot = _read_json(run_dir / "contract_snapshot.json", {"contracts": []})
    contracts = list(snapshot.get("contracts", []))
    summary = {
        "total_endpoints": len(contracts),
        "ready_endpoint_ids": [
            item["endpoint_id"] for item in contracts if item.get("publish_status") == "ready"
        ],
        "partial_endpoint_ids": [
            item["endpoint_id"] for item in contracts if item.get("publish_status") == "partial"
        ],
    }
    if not summary["ready_endpoint_ids"]:
        return {"status": "skipped", "reason": "no_ready_endpoints", "attempts": 0}

    failures: list[str] = []
    for attempt in range(1, max_attempts + 1):
        try:
            units_doc = slicing_call(system_understanding, summary)
            report = build_functional_writer_packs(run_dir, units_doc)
            return {"status": "completed", "attempts": attempt, **report}
        except (ValueError, KeyError, TypeError) as exc:
            failures.append(str(exc))
    try:
        report = build_functional_writer_packs(
            run_dir,
            {"schema_version": "1.0", "units": []},
        )
        return {
            "status": "reconciled",
            "attempts": max_attempts,
            "errors": failures,
            "fallback": "deterministic_documentation_slices",
            **report,
        }
    except (ValueError, KeyError, TypeError) as exc:
        failures.append(str(exc))
        return {"status": "failed", "attempts": max_attempts, "errors": failures}


def evaluate_writer_utility(
    run_dir: Path,
    gate_call: Callable[
        [dict[str, Any], dict[str, Any], dict[str, Any]],
        dict[str, Any],
    ],
) -> dict[str, Any]:
    units_doc = _read_json(run_dir / "documentation_units.json", {"units": []})
    understanding = _read_json(run_dir / "system_understanding.json", {})
    units_by_id = {
        str(unit.get("unit_id")): unit
        for unit in units_doc.get("units", [])
        if unit.get("unit_id")
    }
    reports_dir = run_dir / "utility_gate_reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    accepted: list[str] = []
    deferred: list[dict[str, Any]] = []

    for pack_path in sorted((run_dir / "context_packs").glob("*.json")):
        pack = _read_json(pack_path, {})
        slice_id = str(pack.get("slice_id") or pack_path.stem)
        unit = units_by_id.get(slice_id) or {
            "unit_id": slice_id,
            "name": pack.get("_unit_name", slice_id),
            "purpose": pack.get("objective", ""),
            "ready_endpoint_ids": [
                item["endpoint_id"] for item in pack.get("endpoints_ready", [])
            ],
            "partial_endpoint_ids": [
                item["endpoint_id"] for item in pack.get("partial_endpoints", [])
            ],
            "evidence_claim_ids": (
                pack.get("evidence", {}).get("functional_claim_ids", [])
            ),
        }
        report = gate_call(unit, pack, understanding)
        (reports_dir / f"{slice_id}.json").write_text(
            json.dumps(report, indent=2, ensure_ascii=True),
            encoding="utf-8",
        )
        if report.get("useful", True):
            accepted.append(slice_id)
        else:
            deferred.append(
                {
                    "slice_id": slice_id,
                    "reason": report.get("reason", "utility gate rejected unit"),
                    "confidence": report.get("confidence"),
                }
            )
            _defer_existing_section(run_dir, slice_id)

    result = {
        "schema_version": "1.0",
        "accepted": accepted,
        "deferred": deferred,
        "total": len(accepted) + len(deferred),
    }
    (run_dir / "utility_gate_report.json").write_text(
        json.dumps(result, indent=2, ensure_ascii=True),
        encoding="utf-8",
    )
    return result


def _defer_existing_section(run_dir: Path, slice_id: str) -> None:
    source = run_dir / "public_docs" / "sections" / f"{slice_id}.md"
    if not source.exists():
        return
    destination_dir = run_dir / "public_docs" / "deferred_sections"
    destination_dir.mkdir(parents=True, exist_ok=True)
    source.replace(destination_dir / source.name)


def _read_json(path: Path, fallback: Any) -> Any:
    if not path.exists():
        return fallback
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return fallback
