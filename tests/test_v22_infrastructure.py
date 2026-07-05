from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from mars_docagent.contracts import CONTRACT_NAMES, ContractValidationError, validate_contract
from mars_docagent.claims import validate_functional_references
from mars_docagent.audit import generate_audit_report
from mars_docagent.llm_writer import _validate_functional_claims
from mars_docagent.models import EndpointContract, IndexedFile
from mars_docagent.orchestrator import run_documentation_graph
from mars_docagent.pipeline_v22 import (
    build_llm_understanding_graph,
    build_v22_graph,
    close_v22_graph,
    current_v22_state,
    run_v22_graph,
)
from mars_docagent.snapshots import load_contract_snapshot, verify_repo_snapshot, write_contract_snapshot, write_repo_snapshot
from mars_docagent.subgraph_query import query_subgraph


FIXTURES = Path(__file__).parent / "fixtures" / "contracts"
JAVA_FIXTURE = Path(__file__).parent / "fixtures" / "java-api"


def test_all_v22_contract_fixtures_validate_and_reject_invalid() -> None:
    valid = json.loads((FIXTURES / "v22-valid.json").read_text(encoding="utf-8"))
    invalid = json.loads((FIXTURES / "v22-invalid.json").read_text(encoding="utf-8"))
    assert set(valid) == CONTRACT_NAMES
    for name in sorted(CONTRACT_NAMES):
        validate_contract(name, valid[name])
        with pytest.raises(ContractValidationError) as captured:
            validate_contract(name, invalid[name])
        assert captured.value.contract == name
        assert captured.value.cause


def test_repo_and_contract_snapshots_are_reproducible_and_detect_drift(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    source = repo / "app.py"
    source.write_text("print('ok')\n", encoding="utf-8")
    indexed = [
        IndexedFile(
            path="app.py",
            size_bytes=source.stat().st_size,
            sha256=_sha256(source),
            language="python",
            kind="source",
        )
    ]
    first = write_repo_snapshot(tmp_path / "run-a", repo, indexed)
    second = write_repo_snapshot(tmp_path / "run-b", repo, indexed)
    assert first["snapshot_id"] == second["snapshot_id"]
    assert verify_repo_snapshot(first, repo)["ok"] is True
    source.write_text("print('changed')\n", encoding="utf-8")
    assert verify_repo_snapshot(first, repo)["changed_files"] == ["app.py"]

    contract = _contract("0123456789abcdef", "/v1/items")
    snap_a = write_contract_snapshot(tmp_path / "run-a", [contract])
    snap_b = write_contract_snapshot(tmp_path / "run-b", [contract])
    assert snap_a["contract_version"] == snap_b["contract_version"]
    assert load_contract_snapshot(tmp_path / "run-a" / "contract_snapshot.json")["ready_endpoint_ids"] == [contract.endpoint_id]


def test_bounded_subgraph_query_and_policy_rejection(tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    (run / "structural_graph.json").write_text(
        json.dumps(
            {
                "nodes": [
                    {"id": "endpoint:a", "type": "endpoint", "label": "GET /v1/a"},
                    {"id": "file:b", "type": "file", "path": "src/B.java"},
                    {"id": "schema:c", "type": "schema", "label": "C"},
                ]
            }
        ),
        encoding="utf-8",
    )
    with sqlite3.connect(run / "dependencies.sqlite") as conn:
        conn.execute("create table dependencies(source text, target text, relation text, provider text, confidence text)")
        conn.executemany(
            "insert into dependencies values (?, ?, ?, ?, ?)",
            [
                ("endpoint:a", "file:b", "calls", "mars", "extracted"),
                ("file:b", "schema:c", "uses_schema", "mars", "extracted"),
            ],
        )
    result = query_subgraph(run, investigation_id="inv-test", start_nodes=["endpoint:a"], depth=2)
    assert {item["id"] for item in result["nodes"]} == {"endpoint:a", "file:b", "schema:c"}
    with pytest.raises(ValueError):
        query_subgraph(run, investigation_id="inv-bad", start_nodes=["endpoint:a"], depth=20)
    with pytest.raises(ValueError):
        query_subgraph(run, investigation_id="inv-bad", start_nodes=["endpoint:a"], relations=["raw_sql"])


def test_langgraph_checkpoint_projection_and_resume(tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    calls = {"explorer": 0, "analyst": 0}

    def explorer(state):
        calls["explorer"] += 1
        return {"investigations": []}

    def analyst(state):
        calls["analyst"] += 1
        return {"documentation_readiness": 1.0}

    graph = build_v22_graph(checkpoint_path=run / "checkpoints.sqlite", explorer_node=explorer, analyst_node=analyst)
    try:
        final = run_v22_graph(
            graph,
            {
                "run_id": "run-test",
                "run_dir": str(run),
                "repo_path": str(tmp_path),
                "max_iterations": 3,
            },
            run_id="run-test",
        )
        assert final["stop_reason"] == "ready"
        assert calls == {"explorer": 1, "analyst": 1}
        persisted = current_v22_state(graph, "run-test")
        assert persisted["documentation_readiness"] == 1.0
        projection = json.loads((run / "run_state.json").read_text(encoding="utf-8"))
        assert projection["source"] == "langgraph_checkpoint"
        assert projection["stop_reason"] == "ready"
    finally:
        close_v22_graph(graph)


def test_functional_references_require_supported_evidence() -> None:
    understanding = {
        "components": [
            {"claim_id": "claim-good", "status": "supported", "evidence": ["api_inventory.json"]},
            {"claim_id": "claim-hypothesis", "status": "hypothesis", "evidence": ["README.md"]},
        ]
    }
    assert validate_functional_references(["claim-good"], understanding)["ok"] is True
    report = validate_functional_references(["claim-hypothesis", "claim-missing"], understanding)
    assert report["ok"] is False
    assert {item["error"] for item in report["errors"]} == {
        "functional_claim_not_publishable",
        "functional_claim_not_found",
    }


def test_writer_functional_summary_rejects_hypothesis_as_fact(tmp_path: Path) -> None:
    understanding = {
        "schema_version": "1.0",
        "repository_kind": "application",
        "systems": [],
        "components": [
            {
                "claim_id": "claim-hypothesis",
                "name": "Webhook delivery",
                "statement": "Webhook delivery guarantees retries.",
                "status": "hypothesis",
                "confidence": 0.3,
                "evidence": [],
            }
        ],
        "public_surfaces": [],
        "functional_areas": [],
        "flows": [],
        "data_concepts": [],
        "external_dependencies": [],
        "open_questions": [],
        "evidence_coverage": {},
    }
    (tmp_path / "system_understanding.json").write_text(
        json.dumps(understanding),
        encoding="utf-8",
    )
    content = (
        "<!-- FUNCTIONAL_SUMMARY -->\n"
        "Webhook delivery guarantees retries for every event.\n"
        "<!-- CONTRACTUAL_CONTENT -->\n"
        "<!-- COVERAGE_GAPS -->"
    )

    assert _validate_functional_claims(tmp_path, content)


def test_audit_reads_writer_public_sections_directory(tmp_path: Path) -> None:
    sections = tmp_path / "public_docs" / "sections"
    reviewers = tmp_path / "reviewer_reports"
    sections.mkdir(parents=True)
    reviewers.mkdir()
    (sections / "unit-a.md").write_text("# Unit A\n", encoding="utf-8")
    (reviewers / "unit-a.json").write_text(
        json.dumps({"utility_score": 8, "coherence_ok": True, "issues": []}),
        encoding="utf-8",
    )

    report = generate_audit_report(tmp_path)

    assert report["sections"]["total_sections"] == 1
    assert report["sections"]["avg_utility_score"] == 8


def test_orchestrated_pipeline_projects_langgraph_state(tmp_path: Path) -> None:
    result = run_documentation_graph(
        repo=JAVA_FIXTURE,
        vault_dir=tmp_path,
        run_id="run-orchestrated",
        config={
            "vertical": "generic",
            "graph_provider": "internal",
            "require_graphify": False,
            "run_llm": False,
        },
    )
    run = tmp_path / "runs" / "run-orchestrated"
    projection = json.loads((run / "run_state.json").read_text(encoding="utf-8"))

    assert result["phase"] == "complete"
    assert (run / "langgraph_checkpoints.sqlite").exists()
    assert projection["source"] == "langgraph_checkpoint"
    assert projection["status"] in {
        "completed",
        "completed_with_backlog",
        "critical_quality_blocked",
    }
    assert "critical_quality_passed" in projection
    assert (run / "public_docs" / "integration-guide.md").exists()


@pytest.mark.parametrize(
    ("initial", "expected"),
    [
        ({"max_iterations": 0}, "max_iterations"),
        ({"token_budget": 10, "tokens_used": 10}, "token_budget"),
        ({"call_budget": 1, "calls_used": 1}, "call_budget"),
        ({"cancelled": True}, "cancelled"),
    ],
)
def test_langgraph_loop_termination_modes(tmp_path: Path, initial: dict[str, object], expected: str) -> None:
    run = tmp_path / expected
    run.mkdir()
    graph = build_v22_graph(checkpoint_path=run / "checkpoints.sqlite")
    try:
        state = {
            "run_id": f"run-{expected}",
            "run_dir": str(run),
            "repo_path": str(tmp_path),
            **initial,
        }
        result = run_v22_graph(graph, state, run_id=f"run-{expected}")
        assert result["stop_reason"] == expected
    finally:
        close_v22_graph(graph)


def test_invalid_investigation_is_audited_without_crashing_loop(tmp_path: Path) -> None:
    run = tmp_path / "invalid"
    run.mkdir()

    def explorer(state):
        return {
            "investigations": [
                {
                    "investigation_id": "inv-invalid",
                    "question": "Run arbitrary operation",
                    "strategy": "arbitrary_sql",
                    "targets": ["drop table"],
                }
            ]
        }

    def analyst(state):
        return {"documentation_readiness": 1.0}

    graph = build_v22_graph(checkpoint_path=run / "checkpoints.sqlite", explorer_node=explorer, analyst_node=analyst)
    try:
        result = run_v22_graph(
            graph,
            {"run_id": "run-invalid", "run_dir": str(run), "repo_path": str(tmp_path)},
            run_id="run-invalid",
        )
        assert result["stop_reason"] == "ready"
        assert any(item["phase"] == "validate_plan" for item in result["errors"])
    finally:
        close_v22_graph(graph)


def test_claude_explorer_and_analyst_run_inside_langgraph(tmp_path: Path, monkeypatch) -> None:
    run = tmp_path / "agent-loop"
    run.mkdir()
    (run / "repo_fingerprint.json").write_text("{}", encoding="utf-8")
    (run / "api_inventory.json").write_text('{"endpoints":[]}', encoding="utf-8")
    (run / "contract_snapshot.json").write_text('{"contracts":[],"ready_endpoint_ids":[]}', encoding="utf-8")
    calls: list[str] = []

    def explorer(*args, **kwargs):
        calls.append("explorer")
        return {"schema_version": "1.0", "iteration": 1, "investigations": []}

    understanding = {
        "schema_version": "1.0",
        "repository_kind": "application",
        "systems": [],
        "components": [
            {
                "claim_id": "claim-app",
                "name": "Application",
                "statement": "The repository contains an application.",
                "status": "observed",
                "confidence": 1.0,
                "evidence": ["repo_fingerprint.json"],
            }
        ],
        "public_surfaces": [],
        "functional_areas": [],
        "flows": [],
        "data_concepts": [],
        "external_dependencies": [],
        "open_questions": [],
        "evidence_coverage": {"repository": 1.0},
    }

    def analyst_update(*args, **kwargs):
        calls.append("analyst_update")
        return understanding

    def analyst_checkpoint(*args, **kwargs):
        calls.append("analyst_checkpoint")
        return {
            "schema_version": "1.0",
            "iteration": 1,
            "decision": "ready",
            "documentation_readiness": 0.9,
            "reasons": ["Evidence is sufficient."],
            "next_actions": [],
        }

    monkeypatch.setattr("mars_docagent.pipeline_v22.run_explorer_investigation_plan", explorer)
    monkeypatch.setattr("mars_docagent.pipeline_v22.run_analyst_update_understanding", analyst_update)
    monkeypatch.setattr("mars_docagent.pipeline_v22.run_analyst_checkpoint", analyst_checkpoint)
    graph = build_llm_understanding_graph(checkpoint_path=run / "checkpoints.sqlite", model="test/model")
    try:
        result = run_v22_graph(
            graph,
            {"run_id": "run-agent-loop", "run_dir": str(run), "repo_path": str(tmp_path)},
            run_id="run-agent-loop",
        )
    finally:
        close_v22_graph(graph)

    assert calls == ["explorer", "analyst_update", "analyst_checkpoint"]
    assert result["stop_reason"] == "ready"
    assert result["documentation_readiness"] == 0.9
    assert json.loads((run / "system_understanding.json").read_text(encoding="utf-8")) == understanding


def _contract(endpoint_id: str, path: str) -> EndpointContract:
    return EndpointContract(
        endpoint_id=endpoint_id,
        method="GET",
        path=path,
        absolute_path=path,
        visibility="public",
        publish_status="ready",
        code_detected=True,
        runtime_exposed=True,
        openapi_verified=False,
        partner_supported=True,
        contract_complete=True,
        response_schema="String",
        auth="permission_protected",
        status_codes=["200"],
        auth_evidence="permission_check",
        status_evidence="java_annotation",
        response_schema_evidence="builtin",
    )


def _sha256(path: Path) -> str:
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()
