from __future__ import annotations

import json
from pathlib import Path

from mars_docagent.complete_flow import augment_packs_with_internal_evidence
from mars_docagent.execution_context import ExecutionGraph, build_execution_context_for_run
from mars_docagent.semantic_store import ingest_semantic_jsonl


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _semantic_store(tmp_path: Path) -> Path:
    records = [
        {"record_type": "file", "source_file": "src/main/java/example/Controller.java", "parse_status": "parsed", "problems": []},
        {"record_type": "symbol", "symbol_id": "java:example.Controller#get()", "kind": "method", "qualified_name": "example.Controller#get()", "simple_name": "get", "source_file": "src/main/java/example/Controller.java", "start_line": 10, "end_line": 14, "resolution": "resolved"},
        {"record_type": "symbol", "symbol_id": "java:example.Service#load()", "kind": "method", "qualified_name": "example.Service#load()", "simple_name": "load", "source_file": "src/main/java/example/Service.java", "start_line": 20, "end_line": 25, "resolution": "resolved"},
        {"record_type": "symbol", "symbol_id": "java:example.Repository#find()", "kind": "method", "qualified_name": "example.Repository#find()", "simple_name": "find", "source_file": "src/main/java/example/Repository.java", "start_line": 30, "end_line": 35, "resolution": "resolved"},
        {"record_type": "call", "caller_symbol_id": "java:example.Controller#get()", "callee_symbol_id": "java:example.Service#load()", "call_name": "load", "source_file": "src/main/java/example/Controller.java", "start_line": 12, "resolution": "resolved", "evidence_kind": "ast_invocation"},
        {"record_type": "call", "caller_symbol_id": "java:example.Service#load()", "callee_symbol_id": "java:example.Repository#find()", "call_name": "find", "source_file": "src/main/java/example/Service.java", "start_line": 22, "resolution": "resolved", "evidence_kind": "ast_invocation"},
        {"record_type": "call", "caller_symbol_id": "java:example.Repository#find()", "callee_symbol_id": "java:example.Service#load()", "call_name": "load", "source_file": "src/main/java/example/Repository.java", "start_line": 32, "resolution": "resolved", "evidence_kind": "ast_invocation"},
        {"record_type": "call", "caller_symbol_id": "java:example.Service#load()", "callee_symbol_id": "java:unresolved:publish", "call_name": "publish", "source_file": "src/main/java/example/Service.java", "start_line": 23, "resolution": "unresolved", "evidence_kind": "ast_invocation"},
    ]
    jsonl = tmp_path / "semantic.jsonl"
    jsonl.write_text("\n".join(json.dumps(record) for record in records), encoding="utf-8")
    db = tmp_path / "semantic_ir.sqlite"
    ingest_semantic_jsonl(jsonl, db)
    return db


def _run_dir(tmp_path: Path) -> Path:
    run_dir = tmp_path / "run"
    semantic_dir = run_dir / "semantic"
    semantic_dir.mkdir(parents=True)
    jsonl = tmp_path / "semantic-run.jsonl"
    source_jsonl = tmp_path / "semantic.jsonl"
    if not source_jsonl.exists():
        _semantic_store(tmp_path)
    jsonl.write_text(source_jsonl.read_text(encoding="utf-8"), encoding="utf-8")
    ingest_semantic_jsonl(jsonl, semantic_dir / "semantic_ir.sqlite")
    _write_json(
        semantic_dir / "endpoints.json",
        [{"method": "GET", "path": "/api/items", "handler_symbol": "java:example.Controller#get()"}],
    )
    _write_json(
        run_dir / "contract_snapshot.json",
        {
            "contracts": [
                {
                    "endpoint_id": "ep-items",
                    "method": "GET",
                    "path": "/api/items",
                    "absolute_path": "/api/items",
                    "publish_status": "ready",
                }
            ]
        },
    )
    _write_json(
        run_dir / "documentation_units.json",
        {"units": [{"unit_id": "unit-items", "name": "Items", "ready_endpoint_ids": ["ep-items"], "partial_endpoint_ids": [], "evidence_claim_ids": []}]},
    )
    _write_json(run_dir / "system_understanding.json", {})
    _write_json(run_dir / "context_packs" / "unit-items.json", {"slice_id": "unit-items", "endpoints_ready": [{"endpoint_id": "ep-items"}]})
    return run_dir


def test_trace_execution_returns_ordered_call_path_and_review_flags(tmp_path: Path) -> None:
    graph = ExecutionGraph(_semantic_store(tmp_path))
    trace = graph.trace_execution("java:example.Controller#get()", max_depth=3)

    assert [edge["call_name"] for edge in trace["edges"][:2]] == ["load", "find"]
    assert any(edge["target"] == "java:unresolved:publish" for edge in trace["edges"])
    assert trace["needs_review"] is True


def test_trace_execution_handles_cycles_and_depth_limit(tmp_path: Path) -> None:
    graph = ExecutionGraph(_semantic_store(tmp_path))
    trace = graph.trace_execution("java:example.Controller#get()", max_depth=1)

    assert {edge["target"] for edge in trace["edges"]} == {"java:example.Service#load()"}
    assert trace["truncated"] is False


def test_trace_execution_truncates_at_limits(tmp_path: Path) -> None:
    graph = ExecutionGraph(_semantic_store(tmp_path))
    trace = graph.trace_execution("java:example.Controller#get()", max_depth=3, max_nodes=2, max_edges=1)

    assert len(trace["edges"]) == 1
    assert trace["truncated"] is True


def test_build_execution_context_writes_artifact_and_augments_pack(tmp_path: Path) -> None:
    run_dir = _run_dir(tmp_path)

    context = build_execution_context_for_run(run_dir)
    assert (run_dir / "execution_context.json").is_file()
    assert context["units"]["unit-items"]["edges"]
    assert "callers" in context["units"]["unit-items"]["endpoints"][0]

    report = augment_packs_with_internal_evidence(run_dir)
    assert report == {"augmented": 1, "packs": 1}
    pack = json.loads((run_dir / "context_packs" / "unit-items.json").read_text())
    assert pack["documentation_type"] == "complete"
    assert pack["execution_context"]["edges"]
