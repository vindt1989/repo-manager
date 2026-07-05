from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Callable, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph

from mars_docagent.contracts import validate_contract
from mars_docagent.analyst import run_analyst_checkpoint, run_analyst_update_understanding
from mars_docagent.explorer import run_explorer_investigation_plan
from mars_docagent.investigation import (
    ValidatedInvestigation,
    build_investigation_context,
)
from mars_docagent.subgraph_query import compare_modules, query_subgraph
from mars_docagent.understanding import get_claims_by_id


class PipelineState(TypedDict, total=False):
    run_id: str
    repo_path: str
    run_dir: str
    phase: str
    iteration: int
    max_iterations: int
    documentation_readiness: float
    readiness_threshold: float
    artifact_paths: dict[str, str]
    investigations: list[dict[str, Any]]
    investigation_results: list[dict[str, Any]]
    system_understanding: dict[str, Any]
    analyst_checkpoint: dict[str, Any]
    pending_units: list[str]
    completed_units: list[str]
    failed_units: list[dict[str, str]]
    token_budget: int
    tokens_used: int
    call_budget: int
    calls_used: int
    cancelled: bool
    stop_reason: str
    errors: list[dict[str, Any]]


def build_v22_graph(
    *,
    checkpoint_path: Path,
    explorer_node: Callable[[PipelineState], dict[str, Any]] | None = None,
    analyst_node: Callable[[PipelineState], dict[str, Any]] | None = None,
):
    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
    checkpointer_context = SqliteSaver.from_conn_string(str(checkpoint_path))
    checkpointer = checkpointer_context.__enter__()
    builder = StateGraph(PipelineState)
    builder.add_node("initialize", _initialize)
    builder.add_node("explorer", explorer_node or _passthrough_explorer)
    builder.add_node("validate_plan", _validate_plan)
    builder.add_node("execute_investigations", _execute_investigations)
    builder.add_node("analyst", analyst_node or _passthrough_analyst)
    builder.add_node("project_state", _project_state)
    builder.add_edge(START, "initialize")
    builder.add_conditional_edges("initialize", _route_after_initialize, {"stop": "project_state", "continue": "explorer"})
    builder.add_edge("explorer", "validate_plan")
    builder.add_edge("validate_plan", "execute_investigations")
    builder.add_edge("execute_investigations", "analyst")
    builder.add_conditional_edges("analyst", _route_after_analyst, {"continue": "explorer", "stop": "project_state"})
    builder.add_edge("project_state", END)
    graph = builder.compile(checkpointer=checkpointer)
    graph._mars_checkpointer_context = checkpointer_context  # type: ignore[attr-defined]
    return graph


def build_llm_understanding_graph(
    *,
    checkpoint_path: Path,
    model: str | None = None,
    temperature: float = 0.1,
    timeout_seconds: int = 180,
):
    def explorer_node(state: PipelineState) -> dict[str, Any]:
        run_dir = Path(str(state["run_dir"]))
        plan = run_explorer_investigation_plan(
            _read_json(run_dir / "repo_fingerprint.json", {}),
            _api_summary(run_dir),
            _contract_summary(run_dir),
            state.get("system_understanding"),
            int(state.get("iteration", 0)) + 1,
            model=model,
            temperature=temperature,
            timeout_seconds=timeout_seconds,
        )
        (run_dir / "investigation_plan.json").write_text(
            json.dumps(plan, indent=2, ensure_ascii=True),
            encoding="utf-8",
        )
        return {
            "investigations": list(plan.get("investigations", [])),
            "calls_used": int(state.get("calls_used", 0)) + 1,
        }

    def analyst_node(state: PipelineState) -> dict[str, Any]:
        run_dir = Path(str(state["run_dir"]))
        prior_understanding = state.get("system_understanding")
        baseline = _baseline_understanding(run_dir)
        evidence = build_investigation_context(
            _as_validated_investigations(state.get("investigations", [])),
            _as_investigation_results(state.get("investigation_results", [])),
            max_nodes_per_result=8,
            max_links_per_result=12,
        )
        understanding = run_analyst_update_understanding(
            prior_understanding,
            evidence,
            int(state.get("iteration", 1)),
            model=model,
            temperature=temperature,
            timeout_seconds=timeout_seconds,
        )
        understanding = _merge_baseline_understanding(understanding, baseline)
        checkpoint = run_analyst_checkpoint(
            understanding,
            int(state.get("iteration", 1)),
            int(state.get("max_iterations", 3)),
            readiness_threshold=float(state.get("readiness_threshold", 0.65)),
            model=model,
            temperature=temperature,
            timeout_seconds=timeout_seconds,
        )
        (run_dir / "system_understanding.json").write_text(
            json.dumps(understanding, indent=2, ensure_ascii=True),
            encoding="utf-8",
        )
        (run_dir / "analyst_checkpoint.json").write_text(
            json.dumps(checkpoint, indent=2, ensure_ascii=True),
            encoding="utf-8",
        )
        return {
            "system_understanding": understanding,
            "analyst_checkpoint": checkpoint,
            "documentation_readiness": float(checkpoint["documentation_readiness"]),
            "stop_reason": "" if checkpoint["decision"] == "continue_analysis" else str(checkpoint["decision"]),
            "calls_used": int(state.get("calls_used", 0)) + 2,
        }

    return build_v22_graph(
        checkpoint_path=checkpoint_path,
        explorer_node=explorer_node,
        analyst_node=analyst_node,
    )


def run_v22_graph(
    graph: Any,
    state: PipelineState | None,
    *,
    run_id: str,
    cancel_event: threading.Event | None = None,
) -> PipelineState:
    config = {"configurable": {"thread_id": run_id}}
    payload: PipelineState = dict(state or {})
    if cancel_event and cancel_event.is_set():
        payload["cancelled"] = True
    result = graph.invoke(payload, config=config)
    return PipelineState(**result)


def current_v22_state(graph: Any, run_id: str) -> PipelineState:
    snapshot = graph.get_state({"configurable": {"thread_id": run_id}})
    return PipelineState(**dict(snapshot.values))


def close_v22_graph(graph: Any) -> None:
    context = getattr(graph, "_mars_checkpointer_context", None)
    if context:
        context.__exit__(None, None, None)


def _initialize(state: PipelineState) -> dict[str, Any]:
    return {
        "phase": "understanding",
        "iteration": int(state.get("iteration", 0)),
        "max_iterations": int(state.get("max_iterations", 3)),
        "readiness_threshold": float(state.get("readiness_threshold", 0.65)),
        "token_budget": int(state.get("token_budget", 500000)),
        "tokens_used": int(state.get("tokens_used", 0)),
        "call_budget": int(state.get("call_budget", 150)),
        "calls_used": int(state.get("calls_used", 0)),
        "errors": list(state.get("errors", [])),
        "investigation_results": list(state.get("investigation_results", [])),
    }


def _route_after_initialize(state: PipelineState) -> str:
    return "stop" if _stop_reason(state) else "continue"


def _passthrough_explorer(state: PipelineState) -> dict[str, Any]:
    return {"investigations": []}


def _validate_plan(state: PipelineState) -> dict[str, Any]:
    plan = {
        "schema_version": "1.0",
        "iteration": int(state.get("iteration", 0)) + 1,
        "investigations": list(state.get("investigations", [])),
    }
    try:
        validate_contract("investigation_plan", plan)
        return {"iteration": plan["iteration"], "investigations": plan["investigations"]}
    except Exception as exc:  # validation errors are persisted, not fatal
        return {
            "iteration": plan["iteration"],
            "investigations": [],
            "errors": list(state.get("errors", [])) + [{"phase": "validate_plan", "error": str(exc)}],
        }


def _execute_investigations(state: PipelineState) -> dict[str, Any]:
    run_dir = Path(str(state["run_dir"]))
    results = list(state.get("investigation_results", []))
    errors = list(state.get("errors", []))
    for item in state.get("investigations", []):
        try:
            strategy = item["strategy"]
            if strategy == "subgraph_query":
                result = query_subgraph(
                    run_dir,
                    investigation_id=str(item["investigation_id"]),
                    start_nodes=[str(value) for value in item["targets"]],
                    depth=int(item.get("depth", 2)),
                    relations=item.get("relations"),
                )
            elif strategy in {"compare_modules", "inspect_module_boundaries"}:
                targets = list(item["targets"])
                if strategy == "inspect_module_boundaries":
                    result = _inspect_module_boundaries(run_dir, targets)
                    result["investigation_id"] = item["investigation_id"]
                elif len(targets) != 2:
                    raise ValueError("module comparison requires exactly two targets")
                else:
                    result = compare_modules(run_dir, str(targets[0]), str(targets[1]))
                    result["investigation_id"] = item["investigation_id"]
            elif strategy == "inspect_files":
                result = _inspect_files(state, item)
            elif strategy == "find_tests":
                result = _find_tests(run_dir, item)
            else:
                raise ValueError(f"strategy requires Claude-side executor: {strategy}")
            result["strategy"] = strategy
            results.append(result)
        except Exception as exc:
            errors.append({"phase": "execute_investigations", "investigation_id": item.get("investigation_id"), "error": str(exc)})
    return {"investigation_results": results, "errors": errors}


def _passthrough_analyst(state: PipelineState) -> dict[str, Any]:
    return {
        "documentation_readiness": float(state.get("documentation_readiness", 0)),
        "stop_reason": "max_iterations" if state.get("iteration", 0) >= state.get("max_iterations", 3) else "",
    }


def _route_after_analyst(state: PipelineState) -> str:
    return "stop" if _stop_reason(state) else "continue"


def _stop_reason(state: PipelineState) -> str:
    if state.get("cancelled"):
        return "cancelled"
    if int(state.get("tokens_used", 0)) >= int(state.get("token_budget", 500000)):
        return "token_budget"
    if int(state.get("calls_used", 0)) >= int(state.get("call_budget", 150)):
        return "call_budget"
    if float(state.get("documentation_readiness", 0)) >= float(state.get("readiness_threshold", 0.65)):
        return "ready"
    if int(state.get("iteration", 0)) >= int(state.get("max_iterations", 3)):
        return "max_iterations"
    return str(state.get("stop_reason") or "")


def _project_state(state: PipelineState) -> dict[str, Any]:
    reason = _stop_reason(state) or "completed"
    run_dir = Path(str(state["run_dir"]))
    projection = {
        "schema_version": "1.0",
        "source": "langgraph_checkpoint",
        "run_id": state.get("run_id"),
        "phase": state.get("phase"),
        "iteration": state.get("iteration"),
        "stop_reason": reason,
        "documentation_readiness": state.get("documentation_readiness", 0),
        "system_understanding": "system_understanding.json" if state.get("system_understanding") else None,
        "pending_units": state.get("pending_units", []),
        "completed_units": state.get("completed_units", []),
        "failed_units": state.get("failed_units", []),
        "budgets": {
            "tokens_used": state.get("tokens_used", 0),
            "token_budget": state.get("token_budget", 0),
            "calls_used": state.get("calls_used", 0),
            "call_budget": state.get("call_budget", 0),
        },
        "errors": state.get("errors", []),
    }
    (run_dir / "run_state.json").write_text(json.dumps(projection, indent=2, ensure_ascii=True), encoding="utf-8")
    return {"stop_reason": reason}


def _api_summary(run_dir: Path) -> dict[str, Any]:
    inventory = _read_json(run_dir / "api_inventory.json", {"endpoints": []})
    endpoints = inventory.get("endpoints", [])
    methods: dict[str, int] = {}
    for item in endpoints:
        method = str(item.get("method") or "UNKNOWN")
        methods[method] = methods.get(method, 0) + 1
    return {"total_endpoints": len(endpoints), "methods": methods}


def _contract_summary(run_dir: Path) -> dict[str, Any]:
    snapshot = _read_json(run_dir / "contract_snapshot.json", {"contracts": []})
    contracts = snapshot.get("contracts", [])
    counts: dict[str, int] = {}
    for item in contracts:
        status = str(item.get("publish_status") or "unknown")
        counts[status] = counts.get(status, 0) + 1
    return {
        "total_endpoints": len(contracts),
        "by_publish_status": counts,
        "ready_endpoint_ids": snapshot.get("ready_endpoint_ids", []),
    }


def _as_investigation_results(rows: list[dict[str, Any]]):
    from mars_docagent.investigation import InvestigationResult, classify_subgraph_result

    results = []
    for row in rows:
        status = classify_subgraph_result(row) if "nodes" in row else "ok"
        results.append(
            InvestigationResult(
                investigation_id=str(row.get("investigation_id") or "inv-unknown"),
                strategy=str(row.get("strategy") or "subgraph_query"),
                status=status,
                payload=row,
            )
        )
    return results


def _as_validated_investigations(rows: list[dict[str, Any]]) -> list[ValidatedInvestigation]:
    return [
        ValidatedInvestigation(
            investigation_id=str(row["investigation_id"]),
            question=str(row["question"]),
            strategy=str(row["strategy"]),
            targets=[str(value) for value in row.get("targets", [])],
            depth=int(row.get("depth", 2)),
            relations=[str(value) for value in row.get("relations", [])],
        )
        for row in rows
    ]


def _read_json(path: Path, fallback: Any) -> Any:
    if not path.exists():
        return fallback
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return fallback


def _inspect_files(state: PipelineState, item: dict[str, Any]) -> dict[str, Any]:
    repo = Path(str(state["repo_path"])).resolve()
    index = _read_json(Path(str(state["run_dir"])) / "repo_index.json", {"files": []})
    known = {str(row.get("path")): row for row in index.get("files", [])}
    files: list[dict[str, Any]] = []
    for target in item.get("targets", []):
        relative = str(target)
        row = known.get(relative)
        path = (repo / relative).resolve()
        if row is None or repo not in path.parents or not path.is_file():
            continue
        try:
            excerpt = path.read_text(encoding="utf-8")[:2400]
        except (OSError, UnicodeDecodeError):
            excerpt = ""
        files.append(
            {
                "path": relative,
                "module": row.get("module"),
                "language": row.get("language"),
                "manifest": row.get("manifest"),
                "excerpt": excerpt,
            }
        )
    return {
        "investigation_id": item["investigation_id"],
        "files": files,
        "requested": len(item.get("targets", [])),
        "found": len(files),
    }


def _inspect_module_boundaries(run_dir: Path, targets: list[str]) -> dict[str, Any]:
    summaries = _read_json(run_dir / "module_summary.json", {"modules": {}}).get("modules", {})
    endpoint_map = _read_json(run_dir / "endpoint_dependency_map.json", {"endpoints": {}}).get("endpoints", {})
    modules: dict[str, Any] = {}
    for target in targets:
        name = str(target)
        summary = dict(summaries.get(name, {}))
        endpoints = [
            {
                "operation": operation,
                "source_file": details.get("source_file"),
                "schemas": details.get("schemas", []),
                "tests": details.get("tests", [])[:5],
            }
            for operation, details in endpoint_map.items()
            if str(details.get("source_file", "")).split("/", 1)[0] == name
        ]
        if summary or endpoints:
            modules[name] = {**summary, "endpoints": endpoints[:30], "endpoint_count": len(endpoints)}
    return {"schema_version": "1.0", "modules": modules}


def _find_tests(run_dir: Path, item: dict[str, Any]) -> dict[str, Any]:
    evidence = _read_json(run_dir / "test_evidence.json", {"endpoints": []}).get("endpoints", [])
    targets = [str(value).lower() for value in item.get("targets", [])]
    matches = []
    for row in evidence:
        haystack = " ".join(
            [str(row.get("method", "")), str(row.get("path", "")), *[str(value) for value in row.get("files", [])]]
        ).lower()
        if any(target in haystack for target in targets):
            matches.append(row)
    return {
        "investigation_id": item["investigation_id"],
        "matches": matches[:80],
        "match_count": len(matches),
    }


def _baseline_understanding(run_dir: Path) -> dict[str, Any]:
    fingerprint = _read_json(run_dir / "repo_fingerprint.json", {})
    repository = fingerprint.get("repository", {})
    modules = list(fingerprint.get("modules", []))
    public_surfaces = list(fingerprint.get("public_surfaces", []))
    frameworks = list(fingerprint.get("frameworks", []))
    name = str(repository.get("name") or "")
    systems = [
        {
            "claim_id": "claim-repository-system",
            "name": name,
            "statement": f"The analyzed repository contains a software system named {name}.",
            "status": "observed",
            "confidence": 1.0,
            "evidence": ["repo_fingerprint.json:repository"],
        }
    ] if name else []
    components = [
        {
            "claim_id": f"claim-module-{_claim_slug(module)}",
            "name": str(module),
            "statement": f"The repository contains the module {module}.",
            "status": "observed",
            "confidence": 1.0,
            "evidence": [f"repo_fingerprint.json:modules:{module}"],
        }
        for module in modules[:20]
    ]
    surfaces = [
        {
            "claim_id": f"claim-surface-{_claim_slug(str(surface.get('kind') or 'public'))}",
            "name": str(surface.get("kind") or "Public surface"),
            "statement": f"The repository exposes {surface.get('count', 0)} {surface.get('kind', 'public')} operations.",
            "status": "observed",
            "confidence": 1.0,
            "evidence": [str(surface.get("artifact") or "api_inventory.json")],
        }
        for surface in public_surfaces
    ]
    return {
        "schema_version": "1.0",
        "repository_kind": "application" if public_surfaces else ("software_repository" if name else "unknown"),
        "systems": systems,
        "components": components,
        "public_surfaces": surfaces,
        "functional_areas": [],
        "flows": [],
        "data_concepts": [],
        "external_dependencies": [
            {
                "claim_id": f"claim-framework-{_claim_slug(framework)}",
                "name": framework,
                "statement": f"The repository uses the {framework} framework or build ecosystem.",
                "status": "observed",
                "confidence": 0.9,
                "evidence": ["repo_fingerprint.json:frameworks"],
            }
            for framework in frameworks[:10]
        ],
        "open_questions": [],
        "evidence_coverage": {
            **({"repository": 1.0} if name else {}),
            **({"modules": 1.0} if modules else {}),
            **({"public_surfaces": 1.0} if surfaces else {}),
        },
    }


def _claim_slug(value: str) -> str:
    import re

    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-") or "unknown"


def _merge_baseline_understanding(
    understanding: dict[str, Any],
    baseline: dict[str, Any],
) -> dict[str, Any]:
    merged = {key: value for key, value in understanding.items()}
    existing = get_claims_by_id(understanding)
    for category in (
        "systems",
        "components",
        "public_surfaces",
        "functional_areas",
        "flows",
        "data_concepts",
        "external_dependencies",
    ):
        rows = list(merged.get(category, []))
        rows.extend(
            claim
            for claim in baseline.get(category, [])
            if claim.get("claim_id") not in existing
        )
        merged[category] = rows
    coverage = dict(baseline.get("evidence_coverage", {}))
    coverage.update(merged.get("evidence_coverage", {}))
    merged["evidence_coverage"] = coverage
    if merged.get("repository_kind") in {None, "", "unknown"}:
        merged["repository_kind"] = baseline["repository_kind"]
    validate_contract("system_understanding", merged)
    return merged
