from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Callable, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph

from mars_docagent.cli import analyze_repository
from mars_docagent.audit import check_utility_threshold, generate_audit_report
from mars_docagent.delivery import recover_and_assemble_run
from mars_docagent.analyst import run_analyst_slicing
from mars_docagent.functional_pipeline import evaluate_writer_utility, run_slicing_with_retry
from mars_docagent.llm_writer import write_slices_with_llm
from mars_docagent.pipeline_v22 import (
    build_llm_understanding_graph,
    close_v22_graph,
    run_v22_graph,
)
from mars_docagent.quality_gate import evaluate_critical_quality
from mars_docagent.settings import env_value
from mars_docagent.utility_gate import run_utility_gate


class DocumentationRunState(TypedDict, total=False):
    run_id: str
    repo_path: str
    run_dir: str
    phase: str
    status: str
    deterministic_result: dict[str, Any]
    llm_report: dict[str, Any]
    delivery_report: dict[str, Any]
    understanding_result: dict[str, Any]
    slicing_report: dict[str, Any]
    utility_gate_report: dict[str, Any]
    audit_report: dict[str, Any]
    critical_quality_report: dict[str, Any]
    errors: list[dict[str, Any]]
    cancelled: bool


def run_documentation_graph(
    *,
    repo: Path,
    vault_dir: Path,
    run_id: str,
    config: dict[str, Any],
    event_callback: Callable[[dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> DocumentationRunState:
    run_dir = vault_dir / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    checkpoint_context = SqliteSaver.from_conn_string(str(run_dir / "langgraph_checkpoints.sqlite"))
    checkpointer = checkpoint_context.__enter__()

    def emit(event: dict[str, Any]) -> None:
        if event_callback:
            event_callback(event)

    def check_cancel() -> None:
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("run cancelled")

    def deterministic_node(state: DocumentationRunState) -> dict[str, Any]:
        check_cancel()
        result = analyze_repository(
            repo,
            vault_dir,
            vertical=str(config.get("vertical") or "generic"),
            graph_provider=str(config.get("graph_provider") or "internal"),
            graphify_timeout=int(config.get("graphify_timeout") or 120),
            graphify_retries=int(config.get("graphify_retries") or 2),
            graphify_min_coverage=float(config.get("graphify_min_coverage") or 0.9),
            graphify_max_chunk_files=int(config.get("graphify_max_chunk_files") or 1200),
            require_graphify=bool(config.get("require_graphify")),
            documentation_type=str(config.get("documentation_type") or "integration"),
            event_callback=event_callback,
            cancel_event=cancel_event,
            run_id=run_id,
        )
        if config.get("semantic"):
            from mars_docagent.publishability import PublishabilityConfig
            from mars_docagent.semantic_bridge import overlay_semantic_contracts

            java_executable = _resolve_java_executable(config)
            overlay = overlay_semantic_contracts(
                Path(result["run_dir"]),
                repo,
                java_executable=java_executable,
                timeout_seconds=int(config.get("semantic_timeout") or 900),
                publishability=PublishabilityConfig.from_run_config(config),
            )
            result["semantic_overlay"] = overlay
            result["public_ready"] = overlay["ready"]
            emit({"type": "semantic_overlay_complete", **overlay})
        emit({"type": "deterministic_complete", **result})
        return {"phase": "deterministic_complete", "run_dir": str(result["run_dir"]), "deterministic_result": result}

    def route_after_deterministic(state: DocumentationRunState) -> str:
        if not state.get("deterministic_result", {}).get("production_ready"):
            return "assemble"
        return "understand" if bool(config.get("run_llm", True)) else "assemble"

    def understanding_node(state: DocumentationRunState) -> dict[str, Any]:
        check_cancel()
        emit({"type": "understanding_started", "run_id": run_id})
        graph = build_llm_understanding_graph(
            checkpoint_path=run_dir / "understanding_checkpoints.sqlite",
            model=str(config.get("model") or "") or None,
            temperature=float(config.get("temperature", 0.1)),
            timeout_seconds=int(config.get("timeout_seconds", 240)),
        )
        try:
            result = run_v22_graph(
                graph,
                {
                    "run_id": run_id,
                    "repo_path": str(repo),
                    "run_dir": str(run_dir),
                    "max_iterations": int(config.get("understanding_max_iterations", 3)),
                    "readiness_threshold": float(config.get("understanding_readiness_threshold", 0.65)),
                    "token_budget": int(config.get("llm_token_budget", 500000)),
                    "call_budget": int(config.get("llm_max_calls", 150)),
                },
                run_id=f"{run_id}:understanding",
                cancel_event=cancel_event,
            )
        finally:
            close_v22_graph(graph)
        emit(
            {
                "type": "understanding_completed",
                "run_id": run_id,
                "readiness": result.get("documentation_readiness", 0),
                "stop_reason": result.get("stop_reason"),
            }
        )
        return {"phase": "understanding_complete", "understanding_result": dict(result)}

    def write_node(state: DocumentationRunState) -> dict[str, Any]:
        check_cancel()
        emit({"type": "llm_started", "run_id": run_id, "retry": False})
        if config.get("semantic"):
            # Repo Manager 1.0 removes the legacy 1-10 utility gate (§24.4): write every
            # functional unit directly from the semantic backbone.
            units_doc = _read_json(run_dir / "documentation_units.json", {"units": []})
            accepted = [str(u.get("unit_id")) for u in units_doc.get("units", []) if u.get("unit_id")]
            gate_report = {"accepted": accepted, "deferred": []}
        else:
            gate_report = evaluate_writer_utility(
                run_dir,
                lambda unit, pack, understanding: run_utility_gate(
                    unit,
                    pack,
                    understanding,
                    model=str(config.get("model") or "") or None,
                    temperature=float(config.get("temperature", 0.1)),
                    timeout_seconds=int(config.get("timeout_seconds", 240)),
                ),
            )
            accepted = list(gate_report.get("accepted", []))
        if not accepted:
            report = {
                "completed": [],
                "degraded": [],
                "failed": [],
                "pending": [],
                "deferred": [item["slice_id"] for item in gate_report.get("deferred", [])],
                "stopped_by_guard": False,
            }
            return {
                "phase": "llm_complete",
                "llm_report": report,
                "utility_gate_report": gate_report,
            }
        report = write_slices_with_llm(
            Path(state["run_dir"]),
            slice_ids=accepted,
            model=str(config.get("model") or "") or None,
            temperature=float(config.get("temperature", 0)),
            max_tokens=int(config.get("max_tokens") or (32000 if config.get("semantic") else 16000)),
            timeout_seconds=int(config.get("timeout_seconds", 240)),
            # DeepSeek occasionally returns an empty/error completion; allow more
            # attempts per unit so transient empties recover instead of failing. The
            # complete flow must document every flow (no pending sections allowed), so
            # it gets a higher retry floor.
            max_retries=max(
                4 if str(config.get("documentation_type") or "integration") == "complete" else 0,
                int(config.get("llm_retries") or (3 if config.get("semantic") else 1)),
            ),
            max_total_tokens=int(config.get("llm_token_budget", 500000)),
            max_calls=int(config.get("llm_max_calls", 150)),
            writing_instructions=str(config.get("writing_instructions") or ""),
            documentation_type=str(config.get("documentation_type") or "integration"),
            event_callback=event_callback,
            cancel_event=cancel_event,
            enable_reviewer=bool(config.get("enable_reviewer", True)),
            utility_threshold=int(config.get("utility_threshold", 6)),
        )
        report["deferred"] = [item["slice_id"] for item in gate_report.get("deferred", [])]
        return {
            "phase": "llm_complete",
            "llm_report": report,
            "utility_gate_report": gate_report,
        }

    def slice_node(state: DocumentationRunState) -> dict[str, Any]:
        check_cancel()
        understanding = _read_json(run_dir / "system_understanding.json", {})
        is_complete = str(config.get("documentation_type") or "integration") == "complete"

        if is_complete:
            # Deterministic split: one unit per end-to-end flow, so the guide gets a
            # narrative section per flow instead of one catch-all (the LLM slicer
            # collapses to a single unit). Then attach internal evidence.
            from mars_docagent.complete_flow import (
                augment_packs_with_internal_evidence,
                build_domain_split_units,
            )
            from mars_docagent.functional_pipeline import build_functional_writer_packs

            units_doc = build_domain_split_units(run_dir)
            try:
                report = build_functional_writer_packs(run_dir, units_doc)
                report = {**report, "status": "completed", "attempts": 1, "source": "deterministic_domain_split"}
            except (ValueError, KeyError, TypeError) as exc:
                # Fall back to the deterministic slices reconciler if the split is
                # somehow inconsistent — never crash the assembly.
                report = build_functional_writer_packs(run_dir, {"schema_version": "1.0", "units": []})
                report = {**report, "status": "reconciled", "attempts": 1, "errors": [str(exc)], "source": "deterministic_fallback"}
            evidence_report = augment_packs_with_internal_evidence(run_dir)
            emit({"type": "complete_evidence_attached", "run_id": run_id, **evidence_report})
            emit({"type": "functional_slicing_completed", "run_id": run_id, **report})
            errors = list(state.get("errors", []))
            return {"phase": "functional_slicing_complete", "slicing_report": report, "errors": errors}

        def slicing_call(system_understanding: dict[str, Any], summary: dict[str, Any]) -> dict[str, Any]:
            return run_analyst_slicing(
                system_understanding,
                summary,
                documentation_type=str(config.get("documentation_type") or "integration"),
                model=str(config.get("model") or "") or None,
                temperature=float(config.get("temperature", 0.1)),
                timeout_seconds=int(config.get("timeout_seconds", 240)),
            )

        report = run_slicing_with_retry(
            run_dir,
            understanding,
            slicing_call,
            max_attempts=int(config.get("slicing_max_attempts", 2)),
        )
        emit({"type": "functional_slicing_completed", "run_id": run_id, **report})
        errors = list(state.get("errors", []))
        if report.get("status") == "failed":
            errors.append({"phase": "functional_slicing", "errors": report.get("errors", [])})
        return {"phase": "functional_slicing_complete", "slicing_report": report, "errors": errors}

    def assemble_node(state: DocumentationRunState) -> dict[str, Any]:
        check_cancel()
        report = recover_and_assemble_run(
            Path(state["run_dir"]),
            repo,
            documentation_type=str(config.get("documentation_type") or "integration"),
        )
        return {"phase": "assembly_complete", "delivery_report": report}

    def finalize_node(state: DocumentationRunState) -> dict[str, Any]:
        llm = state.get("llm_report", {})
        delivery = state.get("delivery_report", {})
        deterministic = state.get("deterministic_result", {})
        contract_snapshot = _read_json(run_dir / "contract_snapshot.json", {})
        audit_report = generate_audit_report(
            run_dir,
            ready_endpoint_ids=set(contract_snapshot.get("ready_endpoint_ids", [])),
            utility_threshold=int(config.get("utility_threshold", 6)),
            utility_pass_pct=float(config.get("utility_pass_pct", 0.8)),
        )
        audit_report["utility_threshold_passed"] = check_utility_threshold(
            audit_report,
            threshold_pct=float(config.get("utility_pass_pct", 0.8)),
        )
        (run_dir / "audit_report.json").write_text(
            json.dumps(audit_report, indent=2, ensure_ascii=True),
            encoding="utf-8",
        )
        critical_quality = evaluate_critical_quality(
            run_dir,
            endpoint_coverage_threshold=float(config.get("public_endpoint_coverage_threshold", 0.90)),
            error_coverage_threshold=float(config.get("error_coverage_threshold", 0.90)),
            max_inference_ratio=float(config.get("max_inference_ratio", 0.05)),
            inference_absolute_floor=int(config.get("inference_absolute_floor", 1)),
        )
        if config.get("semantic"):
            from mars_docagent.quality_v24 import build_scorecard_for_run

            try:
                scorecard = build_scorecard_for_run(run_dir)
                emit({"type": "scorecard_v24", "total": scorecard.total, "passed": scorecard.passed})
            except Exception as exc:  # noqa: BLE001 — scorecard is advisory, never fatal
                emit({"type": "scorecard_error", "error": str(exc)})
        # The complete / end-to-end flow documents internals and uses the human-review
        # queue instead of the public-surface critical-quality gate, so that gate is
        # advisory here (a PARTIAL guide with review flags is an expected outcome).
        is_complete = str(config.get("documentation_type") or "integration") == "complete"
        if cancel_event and cancel_event.is_set():
            status = "cancelled"
        elif not deterministic.get("production_ready", True):
            status = "contract_review_required"
        elif audit_report.get("overall_health") == "blocked":
            status = "audit_blocked"
        elif llm.get("failed") or llm.get("pending") or llm.get("stopped_by_guard"):
            # A flow that could not be documented makes the work incomplete — never
            # deliverable. Retry (UI "Resume LLM Writing") until every flow is written.
            status = "llm_incomplete"
        elif delivery.get("document_status") == "DRAFT":
            status = "assembly_failed"
        elif not is_complete and not critical_quality.get("ok"):
            status = "critical_quality_blocked"
        elif delivery.get("document_status") == "PARTIAL":
            status = "completed_with_backlog"
        else:
            status = "completed"
        projection = {
            "schema_version": "1.0",
            "source": "langgraph_checkpoint",
            "run_id": run_id,
            "phase": "complete",
            "status": status,
            "document_status": delivery.get("document_status"),
            "download_allowed": delivery.get("download_allowed", False),
            "llm_completed": llm.get("completed", []),
            "llm_failed": llm.get("failed", []),
            "llm_pending": llm.get("pending", []),
            "llm_deferred": llm.get("deferred", []),
            "audit_health": audit_report.get("overall_health"),
            "utility_threshold_passed": audit_report.get("utility_threshold_passed"),
            "critical_quality_passed": critical_quality.get("ok", False),
            "errors": state.get("errors", []),
        }
        (run_dir / "run_state.json").write_text(json.dumps(projection, indent=2, ensure_ascii=True), encoding="utf-8")
        return {
            "phase": "complete",
            "status": status,
            "audit_report": audit_report,
            "critical_quality_report": critical_quality,
        }

    builder = StateGraph(DocumentationRunState)
    builder.add_node("deterministic", deterministic_node)
    builder.add_node("understand", understanding_node)
    builder.add_node("slice", slice_node)
    builder.add_node("write", write_node)
    builder.add_node("assemble", assemble_node)
    builder.add_node("finalize", finalize_node)
    builder.add_edge(START, "deterministic")
    builder.add_conditional_edges("deterministic", route_after_deterministic, {"understand": "understand", "assemble": "assemble"})
    builder.add_edge("understand", "slice")
    builder.add_edge("slice", "write")
    builder.add_edge("write", "assemble")
    builder.add_edge("assemble", "finalize")
    builder.add_edge("finalize", END)
    graph = builder.compile(checkpointer=checkpointer)
    try:
        graph_config = {"configurable": {"thread_id": run_id}}
        checkpoint = graph.get_state(graph_config)
        if checkpoint.values and checkpoint.next:
            result = graph.invoke(None, graph_config)
        else:
            result = graph.invoke(
                {"run_id": run_id, "repo_path": str(repo), "run_dir": str(run_dir), "errors": []},
                graph_config,
            )
        return DocumentationRunState(**result)
    finally:
        checkpoint_context.__exit__(None, None, None)


def _resolve_java_executable(config: dict[str, Any]) -> Path:
    configured = config.get("java_executable")
    if configured:
        return Path(configured)
    environment = env_value("REPO_MANAGER_JAVA_SEMANTIC")
    if environment:
        return Path(environment)
    return (
        Path(__file__).resolve().parents[2]
        / "semantic-frontends"
        / "java"
        / "build"
        / "install"
        / "repo-manager-java-semantic"
        / "bin"
        / "repo-manager-java-semantic"
    )


def _read_json(path: Path, fallback: Any) -> Any:
    if not path.exists():
        return fallback
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return fallback
