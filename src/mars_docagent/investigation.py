"""Investigation strategy catalog and query parameter validation.

The Explorer proposes investigations in investigation_plan.json. Before Python
executes any investigation, it must:
1. Validate the strategy is in the allowed catalog.
2. Validate the targets exist in known artefacts (endpoint_ids, file paths, module names).
3. Enforce depth and node limits.

This module also defines the policy for handling subgraph results:
- sufficient: Analyst can proceed with the information
- empty: register as open_question, do not retry indefinitely
- truncated: inform Analyst that result was cut

The Analyst receives the subgraph result JSON; it never receives the full graph.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# -------------------------------------------------------------------------
# Allowed strategy catalog
# -------------------------------------------------------------------------

ALLOWED_STRATEGIES = frozenset(
    {
        "subgraph_query",           # Query dependencies.sqlite for related nodes
        "inspect_files",            # Read specific files from the file index
        "inspect_module_boundaries",# Enumerate a module's endpoints and schemas
        "compare_modules",          # Compare schemas and endpoints between two modules
        "find_tests",               # Find tests referencing a specific endpoint or schema
    }
)

# Maximum allowed values per strategy (enforced before execution)
_MAX_DEPTH = 4
_MAX_TARGETS_PER_INVESTIGATION = 20
_MAX_INVESTIGATIONS_PER_ITERATION = 20


# -------------------------------------------------------------------------
# Validated investigation request
# -------------------------------------------------------------------------


@dataclass(frozen=True)
class ValidatedInvestigation:
    investigation_id: str
    strategy: str
    question: str
    targets: list[str] = field(default_factory=list)
    depth: int = 2
    relations: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class InvestigationResult:
    investigation_id: str
    strategy: str
    status: str          # "ok" | "empty" | "truncated" | "invalid_target" | "error"
    payload: dict[str, Any] | None = None
    message: str = ""


# -------------------------------------------------------------------------
# Validation
# -------------------------------------------------------------------------


def validate_investigation_plan(
    plan: dict[str, Any],
    *,
    known_endpoint_ids: set[str] | None = None,
    known_file_paths: set[str] | None = None,
    known_module_names: set[str] | None = None,
) -> tuple[list[ValidatedInvestigation], list[str]]:
    """Parse and validate an investigation_plan JSON.

    Returns (valid_investigations, error_messages).
    Investigations with unknown strategies are rejected; investigations with
    unknown targets are rejected with a specific error.
    Targets are only validated if the corresponding known_* set is provided.
    """
    valid: list[ValidatedInvestigation] = []
    errors: list[str] = []
    investigations = plan.get("investigations", [])

    if len(investigations) > _MAX_INVESTIGATIONS_PER_ITERATION:
        errors.append(
            f"plan has {len(investigations)} investigations; "
            f"maximum is {_MAX_INVESTIGATIONS_PER_ITERATION}"
        )
        investigations = investigations[:_MAX_INVESTIGATIONS_PER_ITERATION]

    for item in investigations:
        inv_id = item.get("investigation_id", "<no id>")
        strategy = item.get("strategy", "")
        targets = item.get("targets") or []
        depth = int(item.get("depth") or 2)
        question = item.get("question", "")

        if strategy not in ALLOWED_STRATEGIES:
            errors.append(
                f"investigation {inv_id!r}: unknown strategy {strategy!r}; "
                f"allowed: {sorted(ALLOWED_STRATEGIES)}"
            )
            continue

        if len(targets) > _MAX_TARGETS_PER_INVESTIGATION:
            errors.append(
                f"investigation {inv_id!r}: {len(targets)} targets; "
                f"maximum is {_MAX_TARGETS_PER_INVESTIGATION}"
            )
            targets = targets[:_MAX_TARGETS_PER_INVESTIGATION]

        if depth > _MAX_DEPTH:
            errors.append(
                f"investigation {inv_id!r}: depth {depth} exceeds maximum {_MAX_DEPTH}; clamped"
            )
            depth = _MAX_DEPTH

        # Target existence checks (only when reference sets are provided)
        target_errors = _validate_targets(
            inv_id, strategy, targets,
            known_endpoint_ids=known_endpoint_ids,
            known_file_paths=known_file_paths,
            known_module_names=known_module_names,
        )
        if target_errors:
            errors.extend(target_errors)
            continue

        valid.append(
            ValidatedInvestigation(
                investigation_id=inv_id,
                strategy=strategy,
                question=question,
                targets=list(targets),
                depth=depth,
                relations=list(item.get("relations") or []),
            )
        )

    return valid, errors


def _validate_targets(
    inv_id: str,
    strategy: str,
    targets: list[str],
    *,
    known_endpoint_ids: set[str] | None,
    known_file_paths: set[str] | None,
    known_module_names: set[str] | None,
) -> list[str]:
    errors: list[str] = []

    if strategy in {"inspect_files"} and known_file_paths is not None:
        for target in targets:
            if target not in known_file_paths:
                errors.append(
                    f"investigation {inv_id!r}: file target {target!r} not in repo index"
                )

    if strategy == "find_tests" and known_endpoint_ids is not None:
        for target in targets:
            if target not in known_endpoint_ids:
                errors.append(
                    f"investigation {inv_id!r}: endpoint target {target!r} not in contract matrix"
                )

    if strategy in {"inspect_module_boundaries", "compare_modules"} and known_module_names is not None:
        for target in targets:
            if target not in known_module_names:
                errors.append(
                    f"investigation {inv_id!r}: module target {target!r} not in module index"
                )

    return errors


# -------------------------------------------------------------------------
# Result policy
# -------------------------------------------------------------------------


def classify_subgraph_result(result: dict[str, Any]) -> str:
    """Return "ok", "empty", or "truncated" based on the subgraph_result content."""
    nodes = result.get("nodes") or []
    truncated = bool(result.get("truncated"))
    if not nodes:
        return "empty"
    if truncated:
        return "truncated"
    return "ok"


def build_empty_result(investigation: ValidatedInvestigation, reason: str) -> InvestigationResult:
    """Build an InvestigationResult for a target that could not be found."""
    return InvestigationResult(
        investigation_id=investigation.investigation_id,
        strategy=investigation.strategy,
        status="empty",
        payload=None,
        message=reason,
    )


def build_error_result(investigation: ValidatedInvestigation, error: str) -> InvestigationResult:
    return InvestigationResult(
        investigation_id=investigation.investigation_id,
        strategy=investigation.strategy,
        status="error",
        payload=None,
        message=error,
    )


def summarize_subgraph_for_analyst(
    result: dict[str, Any],
    *,
    max_nodes: int = 30,
    max_links: int = 60,
) -> dict[str, Any]:
    """Compress a subgraph_result to fit in an Analyst prompt.

    The Analyst receives node IDs and types (so it can cite them in claims)
    plus sampled links. Full payloads are never passed verbatim.
    """
    nodes = (result.get("nodes") or [])[:max_nodes]
    links = (result.get("links") or [])[:max_links]
    truncated = bool(result.get("truncated")) or len(result.get("nodes") or []) > max_nodes
    return {
        "investigation_id": result.get("investigation_id", ""),
        "query": result.get("query", {}),
        "nodes": [{"id": n.get("id", ""), "type": n.get("type", "")} for n in nodes],
        "links": [{"source": l.get("source", ""), "target": l.get("target", ""), "relation": l.get("relation", "")} for l in links],
        "node_count_original": len(result.get("nodes") or []),
        "link_count_original": len(result.get("links") or []),
        "truncated": truncated,
        "warnings": result.get("warnings") or [],
    }


def build_investigation_context(
    investigations: list[ValidatedInvestigation],
    results: list[InvestigationResult],
    *,
    max_nodes_per_result: int = 30,
    max_links_per_result: int = 60,
) -> dict[str, Any]:
    """Build the full context dict passed to the Analyst after an investigation round.

    Subgraph results are compressed via summarize_subgraph_for_analyst().
    Other result payloads (file lists, test lists) are passed verbatim with a
    size cap to avoid oversized prompts.
    """
    evidence_items: list[dict[str, Any]] = []
    open_questions: list[str] = []
    result_by_id = {r.investigation_id: r for r in results}

    for inv in investigations:
        result = result_by_id.get(inv.investigation_id)
        if result is None:
            open_questions.append(f"[{inv.investigation_id}] No result returned (execution skipped).")
            continue

        if result.status == "ok" and result.payload:
            payload = result.payload
            if result.strategy == "subgraph_query":
                payload = summarize_subgraph_for_analyst(
                    payload,
                    max_nodes=max_nodes_per_result,
                    max_links=max_links_per_result,
                )
            evidence_items.append({
                "investigation_id": result.investigation_id,
                "strategy": result.strategy,
                "question": inv.question,
                "result": payload,
            })
            if result.payload.get("truncated") or (result.strategy == "subgraph_query" and len(result.payload.get("nodes", [])) > max_nodes_per_result):
                open_questions.append(
                    f"[{result.investigation_id}] subgraph result was truncated to {max_nodes_per_result} nodes."
                )
        elif result.status == "truncated" and result.payload:
            payload = result.payload
            if result.strategy == "subgraph_query":
                payload = summarize_subgraph_for_analyst(payload, max_nodes=max_nodes_per_result, max_links=max_links_per_result)
            evidence_items.append({
                "investigation_id": result.investigation_id,
                "strategy": result.strategy,
                "question": inv.question,
                "result": payload,
                "truncated": True,
            })
            open_questions.append(f"[{result.investigation_id}] result was truncated — full data unavailable.")
        elif result.status == "empty":
            open_questions.append(
                f"[{result.investigation_id}] strategy={result.strategy} "
                f"question={inv.question!r}: no data found. {result.message or ''}"
            )
        else:
            open_questions.append(
                f"[{result.investigation_id}] {result.status}: {result.message}"
            )

    return {
        "evidence_items": evidence_items,
        "open_questions": open_questions,
    }


def format_results_for_analyst(results: list[InvestigationResult]) -> dict[str, Any]:
    """Package investigation results as the evidence dict the Analyst receives.

    Empty and error results become open_question entries rather than being
    silently dropped. This lets the Analyst register them in the model.
    """
    evidence_items: list[dict[str, Any]] = []
    open_questions: list[str] = []

    for result in results:
        if result.status == "ok" and result.payload:
            evidence_items.append(
                {
                    "investigation_id": result.investigation_id,
                    "strategy": result.strategy,
                    "result": result.payload,
                }
            )
        elif result.status == "empty":
            open_questions.append(
                f"[{result.investigation_id}] {result.message or 'No data found for this query.'}"
            )
        elif result.status == "truncated" and result.payload:
            evidence_items.append(
                {
                    "investigation_id": result.investigation_id,
                    "strategy": result.strategy,
                    "result": result.payload,
                    "truncated": True,
                }
            )
            open_questions.append(
                f"[{result.investigation_id}] result was truncated — full data unavailable."
            )
        else:
            open_questions.append(
                f"[{result.investigation_id}] {result.status}: {result.message}"
            )

    return {
        "evidence_items": evidence_items,
        "open_questions": open_questions,
    }
