from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from mars_docagent.cli import analyze_repository, main


FIXTURE = Path(__file__).parent / "fixtures" / "java-api"


def test_analyze_repository_writes_source_of_truth_artifacts(tmp_path: Path) -> None:
    result = analyze_repository(FIXTURE, tmp_path, vertical="fintech")
    run_dir = Path(result["run_dir"])

    assert (run_dir / "repo_index.json").exists()
    assert (run_dir / "repo_snapshot.json").exists()
    assert (run_dir / "repo_fingerprint.json").exists()
    assert (run_dir / "repo_index.sqlite").exists()
    assert (run_dir / "module_summary.json").exists()
    assert (run_dir / "file_manifest.json").exists()
    assert (run_dir / "api_inventory.json").exists()
    assert (run_dir / "schema_catalog.json").exists()
    assert (run_dir / "test_evidence.json").exists()
    assert (run_dir / "error_inventory.json").exists()
    assert (run_dir / "config_inventory.json").exists()
    assert (run_dir / "structural_graph.json").exists()
    assert (run_dir / "dependencies.sqlite").exists()
    assert (run_dir / "graphify_summary.json").exists()
    assert (run_dir / "endpoint_dependency_map.json").exists()
    assert (run_dir / "examples.json").exists()
    assert (run_dir / "endpoint_contract_matrix.json").exists()
    assert (run_dir / "contract_snapshot.json").exists()
    assert (run_dir / "publication_report.json").exists()
    assert (run_dir / "publication_backlog.json").exists()
    assert (run_dir / "partial_evidence_map.json").exists()
    assert (run_dir / "documentation_slices.json").exists()
    assert (run_dir / "context_budget_report.json").exists()
    assert (run_dir / "context_packs").is_dir()
    assert (run_dir / "claims.sqlite").exists()
    assert (run_dir / "coherence_report.json").exists()
    assert (run_dir / "cross_reference_map.json").exists()
    assert (run_dir / "run_state.json").exists()
    assert (run_dir / "last_successful_phase").read_text(encoding="utf-8") == "10"
    assert (run_dir / "completed_slices.json").exists()
    assert (run_dir / "failed_slices.json").exists()
    assert (run_dir / "pending_slices.json").exists()
    assert (run_dir / "public_docs" / "index.html").exists()
    assert (run_dir / "public_docs" / "api-reference.md").exists()
    assert (run_dir / "public_docs" / "authentication.md").exists()
    assert (run_dir / "public_docs" / "errors.md").exists()
    assert (run_dir / "public_docs" / "examples.md").exists()
    assert (run_dir / "public_docs" / "homologation-checklist.md").exists()
    assert (run_dir / "public_docs" / "sections").is_dir()
    assert (run_dir / "slice_claims").is_dir()
    assert (run_dir / "internal_evidence" / "endpoint-inventory-full.md").exists()
    assert (run_dir / "internal_evidence" / "publication-backlog.md").exists()
    assert (run_dir / "internal_evidence" / "coherence-report.md").exists()

    with sqlite3.connect(run_dir / "repo_index.sqlite") as conn:
        count = conn.execute("select count(*) from files").fetchone()[0]
    assert count >= 12
    assert result["examples_generated"] == 2
    assert result["documentation_slices"] >= 1
    assert result["context_packs"] == result["documentation_slices"]
    assert result["coherence_ok"] is True

    slices = json.loads((run_dir / "documentation_slices.json").read_text(encoding="utf-8"))["slices"]
    assert all(endpoint["absolute_path"].startswith(("/v1/", "/api/")) for item in slices for endpoint in item["endpoints"])
    budget = json.loads((run_dir / "context_budget_report.json").read_text(encoding="utf-8"))
    assert all(item["estimated_input_tokens"] <= 60000 for item in budget["packs"])


def test_publication_gate_separates_ready_and_internal_endpoints(tmp_path: Path) -> None:
    result = analyze_repository(FIXTURE, tmp_path)
    run_dir = Path(result["run_dir"])
    matrix = json.loads((run_dir / "endpoint_contract_matrix.json").read_text(encoding="utf-8"))
    endpoints = matrix["endpoints"]

    assert any(item["path"] == "/v1/owners" and item["publish_status"] == "ready" for item in endpoints)
    assert any(item["path"] == "/api/vets" and item["publish_status"] == "ready" for item in endpoints)
    assert any(item["path"] == "/api/reports/daily" and item["publish_status"] == "partial" for item in endpoints)
    assert any(item["path"] == "/v1/internal/jobs" and item["publish_status"] == "internal_only" for item in endpoints)
    assert not any("privateHelper" in str(item) for item in endpoints)
    owner = next(item for item in endpoints if item["path"] == "/v1/owners")
    assert owner["request_schema"] == "OwnerRequest"
    assert owner["response_schema"] == "OwnerResponse"
    assert owner["status_codes"] == ["201", "400", "401"]
    assert owner["error_status_codes"] == ["400", "401"]
    assert owner["parameters"][0]["name"] == "X-Tenant-ID"
    assert owner["test_evidence"] == "direct"
    assert owner["test_files"] == ["src/test/java/com/example/OwnerControllerTest.java"]
    pet = next(item for item in endpoints if item["path"] == "/v1/pets/{id}")
    assert pet["test_evidence"] == "indirect"
    schema_catalog = json.loads((run_dir / "schema_catalog.json").read_text(encoding="utf-8"))
    assert schema_catalog["schemas"]["OwnerRequest"]["fields"][0]["name"] == "firstName"
    assert schema_catalog["schemas"]["OwnerRequest"]["fields"][0]["required"] is True
    assert schema_catalog["schemas"]["OwnerRequest"]["source"] == "openapi"
    assert schema_catalog["schemas"]["OwnerResponse"]["fields"][0]["type"] == "integer"
    assert schema_catalog["schemas"]["VetsResponse"]["source"] == "openapi"
    assert schema_catalog["schemas"]["VetsResponse"]["fields"][0]["name"] == "items"
    examples = json.loads((run_dir / "examples.json").read_text(encoding="utf-8"))["examples"]
    owner_example = examples[owner["endpoint_id"]]
    assert owner_example["source"] == "schema_derived"
    assert "Authorization: <verified credential>" in owner_example["curl"]
    assert owner_example["request_body"]["firstName"] == "string"
    assert owner_example["request_body"]["email"] == "user@example.com"
    assert owner_example["response_body"]["id"] == 123
    vets = next(item for item in endpoints if item["path"] == "/api/vets")
    assert vets["source_file"] == "openapi.yaml"
    assert vets["response_schema"] == "VetsResponse"
    assert vets["parameters"][0]["name"] == "page"
    vets_example = examples[vets["endpoint_id"]]
    assert vets_example["response_body"]["items"] == []
    assert vets_example["response_body"]["total"] == 123
    report = next(item for item in endpoints if item["path"] == "/api/reports/daily")
    assert report["parameters"][0]["name"] == "date"
    assert report["auth"] is None

    public_doc = (run_dir / "public_docs" / "api-reference.md").read_text(encoding="utf-8")
    assert "final integration guide" in public_doc

    portal = (run_dir / "public_docs" / "index.html").read_text(encoding="utf-8")
    # The portal now renders the integration guide client-side (marked + mermaid)
    # rather than embedding an endpoint matrix; endpoint filtering is covered by
    # the publishability and delivery suites.
    assert "java-api — Guía de Integración" in portal
    assert "integration-guide.md" in portal

    backlog = (run_dir / "internal_evidence" / "publication-backlog.md").read_text(encoding="utf-8")
    assert "/v1/pets/{id}" in backlog
    assert "declarar auth o ausencia explicita" in backlog


def test_v22_run_command_uses_checkpointed_orchestration(tmp_path: Path) -> None:
    exit_code = main(
        [
            "run",
            str(FIXTURE),
            "--vault-dir",
            str(tmp_path),
            "--graph-provider",
            "internal",
            "--no-llm",
        ]
    )
    runs = list((tmp_path / "runs").glob("run-*"))

    assert exit_code == 0
    assert len(runs) == 1
    assert (runs[0] / "langgraph_checkpoints.sqlite").exists()
    state = json.loads((runs[0] / "run_state.json").read_text(encoding="utf-8"))
    assert state["source"] == "langgraph_checkpoint"
