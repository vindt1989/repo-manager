"""Complete / end-to-end documentation flow (parallel to the integration flow).

This module holds the stages that genuinely diverge from the integration pipeline
when ``documentation_type == "complete"``. The shared deterministic half (indexing,
extraction, semantic graph, contract matrix, understanding loop) is reused untouched;
only slicing-evidence augmentation, writer validation and final assembly differ here.

Audience: a developer joining the team who needs to understand how the application
works, including internal (non-public) operations. Quality model differs from the
integration flow: instead of *blocking* content that is not a validated public
contract, the complete flow *keeps* the prose but tags anything uncertain — or any
mention the deterministic checks cannot ground — with the human-review marker so the
team's technicians can verify it. Nothing is silently published as established fact.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from mars_docagent.llm_writer import extract_sections, validate_llm_section
from mars_docagent.understanding import get_claims_by_id, get_factual_claims, FACTUAL_STATUSES

REVIEW_MARKER = "[Necesita revisión humana]"

_INTERNAL_CLAIM_FIELDS = (
    "systems",
    "components",
    "public_surfaces",
    "functional_areas",
    "flows",
    "data_concepts",
    "external_dependencies",
)


# ---------------------------------------------------------------------------
# Deterministic slicing: one documentation unit per end-to-end flow
# ---------------------------------------------------------------------------


def build_domain_split_units(run_dir: Path) -> dict[str, Any]:
    """Build documentation units deterministically, one per end-to-end flow.

    The LLM slicer tends to collapse the whole surface into a single unit, which
    leaves the end-to-end guide with one narrative for everything. For the complete
    flow we instead split by a two-segment path grouping (resource + sub-resource, or
    the custom method) so each flow — authentication, each preview/confirmation flow,
    queries, reporting — becomes its own writer unit and therefore its own
    "Cómo funciona" section. Each ready endpoint lands in exactly one unit.
    """
    snapshot = _read_json(run_dir / "contract_snapshot.json", {"contracts": []})
    rows = snapshot.get("contracts", [])
    understanding = _read_json(run_dir / "system_understanding.json", {})
    factual_ids = [str(c["claim_id"]) for c in get_factual_claims(understanding) if c.get("claim_id")]
    default_claim_ids = factual_ids[:5] or ["claim-repository-system"]

    groups: dict[str, dict[str, Any]] = {}
    for row in rows:
        status = row.get("publish_status")
        if status not in ("ready", "partial"):
            continue
        path = str(row.get("absolute_path") or row.get("path") or "")
        slug, title = _complete_domain_for(path)
        group = groups.setdefault(slug, {"title": title, "ready": [], "partial": []})
        bucket = "ready" if status == "ready" else "partial"
        group[bucket].append(str(row.get("endpoint_id")))

    units: list[dict[str, Any]] = []
    for slug, group in sorted(groups.items()):
        units.append(
            {
                "unit_id": f"unit-{slug}",
                "name": group["title"],
                "purpose": f"Explica el funcionamiento de {group['title']} de punta a punta, incluyendo lo interno.",
                "ready_endpoint_ids": group["ready"],
                "partial_endpoint_ids": group["partial"],
                "components": [],
                "flows": [],
                "schemas_used": [],
                "open_questions": [],
                "readiness": "ready" if group["ready"] else "partial",
                "evidence_claim_ids": default_claim_ids,
            }
        )
    return {"schema_version": "1.0", "units": units}


def _complete_domain_for(path: str) -> tuple[str, str]:
    """Group an endpoint path into a fine-grained flow (slug, human title).

    Two meaningful segments are used (resource + sub-resource). AIP-style custom
    methods (``/{id}:confirmPayment``) contribute the method name so confirmation
    flows separate from plain status reads.
    """
    candidates: list[str] = []
    for part in path.strip("/").split("/"):
        if not part:
            continue
        if part.startswith("{"):
            if ":" in part:  # custom method on a resource instance
                candidates.append(part.split(":", 1)[1])
            continue
        if re.fullmatch(r"v[0-9]+", part) or part == "api":
            continue
        candidates.append(part)
    chosen = candidates[:2] if len(candidates) >= 2 else candidates[:1]
    if not chosen:
        return "general", "General"
    slug = "-".join(re.sub(r"[^a-z0-9]+", "-", c.lower()).strip("-") for c in chosen if c).strip("-") or "general"
    title = " ".join(c.replace("-", " ").replace("_", " ").title() for c in chosen) or "General"
    return slug, title


# ---------------------------------------------------------------------------
# Slicing: attach internal evidence to the endpoint-anchored packs
# ---------------------------------------------------------------------------


def augment_packs_with_internal_evidence(run_dir: Path) -> dict[str, Any]:
    """Attach internal (incl. non-public) understanding evidence to each context pack.

    The integration packs only carry public endpoint contracts. For the complete flow
    the writer must also explain internal components and flows, so we surface the
    understanding claims each unit cites — keeping their status so the writer can flag
    the uncertain ones for human review.
    """
    from mars_docagent.execution_context import build_execution_context_for_run

    units_doc = _read_json(run_dir / "documentation_units.json", {"units": []})
    understanding = _read_json(run_dir / "system_understanding.json", {})
    execution_context = build_execution_context_for_run(run_dir)
    execution_by_unit = execution_context.get("units", {}) if isinstance(execution_context, dict) else {}
    claims_by_id = get_claims_by_id(understanding)
    units_by_id = {
        str(unit.get("unit_id")): unit
        for unit in units_doc.get("units", [])
        if unit.get("unit_id")
    }
    packs_dir = run_dir / "context_packs"
    augmented = 0
    if not packs_dir.exists():
        return {"augmented": 0, "packs": 0}
    pack_paths = sorted(packs_dir.glob("*.json"))
    for pack_path in pack_paths:
        pack = _read_json(pack_path, {})
        if not pack:
            continue
        slice_id = str(pack.get("slice_id") or pack_path.stem)
        unit = units_by_id.get(slice_id, {})
        cited_ids = list(unit.get("evidence_claim_ids", [])) or list(
            pack.get("evidence", {}).get("functional_claim_ids", [])
        )
        evidence = _collect_internal_evidence(cited_ids, claims_by_id)
        pack["documentation_type"] = "complete"
        pack["complete_evidence"] = evidence
        unit_execution = execution_by_unit.get(slice_id)
        if unit_execution and (unit_execution.get("nodes") or unit_execution.get("edges")):
            pack["execution_context"] = unit_execution
        pack_path.write_text(json.dumps(pack, indent=2, ensure_ascii=True), encoding="utf-8")
        augmented += 1
    return {"augmented": augmented, "packs": len(pack_paths)}


def _collect_internal_evidence(
    cited_ids: list[str],
    claims_by_id: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    evidence: list[dict[str, Any]] = []
    seen: set[str] = set()
    for claim_id in cited_ids:
        claim = claims_by_id.get(str(claim_id))
        if not claim or str(claim_id) in seen:
            continue
        seen.add(str(claim_id))
        status = str(claim.get("status") or "unknown")
        evidence.append(
            {
                "claim_id": str(claim_id),
                "name": claim.get("name", ""),
                "statement": claim.get("statement", ""),
                "status": status,
                # Anything not directly observed/supported should be presented with
                # the human-review marker rather than as established fact.
                "needs_review": status not in FACTUAL_STATUSES,
            }
        )
    return evidence


# ---------------------------------------------------------------------------
# Writer validation for the complete flow
# ---------------------------------------------------------------------------


def validate_complete_section(content: str, pack: dict[str, Any]) -> dict[str, Any]:
    """Validate an end-to-end section.

    Unlike the integration validator this does NOT block internal / non-public content.
    Public HTTP paths and status codes the deterministic contract cannot ground are not
    treated as fatal hallucinations — they are surfaced as human-review flags, matching
    the complete flow's quality model. A section is only rejected if it is structurally
    empty (missing the functional-summary marker), which means the writer produced no
    usable prose.
    """
    from mars_docagent.llm_writer import FUNCTIONAL_SUMMARY_MARKER

    base = validate_llm_section(content, pack)
    review_flags: list[dict[str, str]] = []
    # The integration checks (unknown_path / unknown_status / non_public_status_leak)
    # are advisory here: keep the prose, flag it for a technician.
    for err in base.get("errors", []):
        if err.get("type") == "non_public_status_leak":
            # Internals are the whole point of the complete guide — not a problem.
            continue
        review_flags.append({"type": err.get("type", "review"), "value": err.get("value", "")})
    # Explicit markers the writer itself added for dubious internal context.
    explicit = content.count(REVIEW_MARKER)
    for _ in range(explicit):
        review_flags.append({"type": "writer_flagged", "value": REVIEW_MARKER})
    structurally_ok = FUNCTIONAL_SUMMARY_MARKER in content and bool(
        extract_sections(content).get("functional_summary", "").strip()
    )
    errors: list[dict[str, str]] = []
    if not structurally_ok:
        errors.append({"type": "empty_section", "value": "missing functional summary"})
    return {"ok": not errors, "errors": errors, "review_flags": review_flags}


# ---------------------------------------------------------------------------
# Assembly helpers used by delivery's complete branch
# ---------------------------------------------------------------------------


def pending_flows_section(run_dir: Path) -> tuple[str, list[str]]:
    """Markdown note + names of flows whose section failed or is still pending.

    Surfaces documented gaps so technicians know which flows are missing from the
    guide, instead of silently dropping them.
    """
    units = {
        str(u.get("unit_id")): str(u.get("name") or u.get("unit_id"))
        for u in _read_json(run_dir / "documentation_units.json", {"units": []}).get("units", [])
    }
    failed = _read_json(run_dir / "failed_slices.json", {"slices": []}).get("slices", [])
    pending = _read_json(run_dir / "pending_slices.json", {"slices": []}).get("slices", [])
    ids: list[str] = []
    for item in failed:
        sid = item.get("slice_id") if isinstance(item, dict) else item
        if sid:
            ids.append(str(sid))
    ids.extend(str(item) for item in pending if item)
    names = [units.get(sid, sid) for sid in dict.fromkeys(ids)]
    if not names:
        return "", []
    lines = [
        "## Flujos pendientes de documentar",
        "",
        "No se pudo generar la narrativa de los siguientes flujos (la sección no superó "
        "la validación o quedó pendiente). Sus operaciones igual figuran en las tablas de "
        "contrato; falta el desarrollo end-to-end:",
        "",
    ]
    lines.extend(f"- {name}" for name in names)
    return "\n".join(lines), names


def extract_review_items(content: str) -> list[dict[str, str]]:
    """Collect every line carrying the human-review marker, for the review queue."""
    items: list[dict[str, str]] = []
    for line in content.splitlines():
        if REVIEW_MARKER in line:
            items.append({"context": line.strip().lstrip("-* ").strip()})
    return items


def render_review_section(items: list[dict[str, str]]) -> str:
    """Render the consolidated 'Revisión humana' section for the technicians."""
    if not items:
        return ""
    lines = [
        "## Revisión humana",
        "",
        "Los siguientes pasajes se basan en evidencia incompleta o no confirmada y "
        "necesitan que un técnico los valide antes de considerarse establecidos:",
        "",
    ]
    seen: set[str] = set()
    for item in items:
        ctx = item["context"]
        if ctx in seen:
            continue
        seen.add(ctx)
        lines.append(f"- {ctx}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Deterministic mermaid execution diagram
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _read_json(path: Path, fallback: Any) -> Any:
    if not path.exists():
        return fallback
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return fallback
