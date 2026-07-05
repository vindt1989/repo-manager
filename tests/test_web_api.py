from __future__ import annotations

import json
import threading
from pathlib import Path
from unittest.mock import patch

from mars_docagent.web_server import create_app


def test_web_app_serves_geist_workspace(tmp_path: Path) -> None:
    app = create_app(vault_dir=tmp_path / "vault")
    client = app.test_client()

    response = client.get("/")

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "Repo Manager" in html
    assert "@vindt1989" in html
    assert "Geist" in html
    assert "Start New Run" in html
    assert 'data-view="logs"' in html
    assert "Execution Mode" in html
    assert "Failed to Start" in html
    assert "@keyframes pulse" in html
    assert response.headers["Cache-Control"].startswith("no-store")
    assert 'id="api-origin"' in html
    assert 'location.protocol === "file:"' in html
    assert 'location.replace("http://127.0.0.1:8010/")' in html


def test_web_app_rejects_non_loopback_requests(tmp_path: Path) -> None:
    app = create_app(vault_dir=tmp_path / "vault")
    client = app.test_client()

    response = client.get("/health", environ_base={"REMOTE_ADDR": "192.168.1.20"})

    assert response.status_code == 403


def test_web_app_lists_v21_run_artifacts(tmp_path: Path) -> None:
    run_dir = tmp_path / "vault" / "runs" / "run-20260619-120000"
    run_dir.mkdir(parents=True)
    (run_dir / "metadata.json").write_text(
        json.dumps(
            {
                "repo_name": "fineract",
                "repo_path": "/tmp/fineract",
                "files_indexed": 7315,
                "endpoints_detected": 931,
                "public_ready": 436,
                "documentation_slices": 66,
            }
        ),
        encoding="utf-8",
    )
    (run_dir / "publication_report.json").write_text(json.dumps({"public_ready": 436}), encoding="utf-8")
    (run_dir / "completed_slices.json").write_text(json.dumps({"slices": ["clients"]}), encoding="utf-8")
    (run_dir / "failed_slices.json").write_text(json.dumps({"slices": [{"slice_id": "loans", "error": "timeout"}]}), encoding="utf-8")
    (run_dir / "llm_traces").mkdir()
    (run_dir / "llm_traces" / "clients.json").write_text(json.dumps({"status": "completed"}), encoding="utf-8")
    (run_dir / "run-log.jsonl").write_text(json.dumps({"type": "phase", "name": "indexing"}) + "\n", encoding="utf-8")
    (run_dir / "public_docs").mkdir()
    (run_dir / "public_docs" / "index.html").write_text("<h1>Fineract</h1>", encoding="utf-8")

    app = create_app(vault_dir=tmp_path / "vault")
    client = app.test_client()

    response = client.get("/api/runs/run-20260619-120000")

    assert response.status_code == 200
    data = response.get_json()
    assert data["metrics"]["files_indexed"] == 7315
    assert data["metrics"]["public_ready"] == 436
    assert data["metrics"]["llm_completed"] == 1
    assert data["metrics"]["llm_failed"] == 1
    assert any(item["path"] == "public_docs/index.html" for item in data["artifacts"])
    logs = client.get("/api/runs/run-20260619-120000/logs").get_json()["logs"]
    assert logs[0]["name"] == "indexing"


def test_primary_download_is_markdown_and_bundle_is_separate(tmp_path: Path) -> None:
    run_dir = tmp_path / "vault" / "runs" / "run-output"
    public_dir = run_dir / "public_docs"
    public_dir.mkdir(parents=True)
    (run_dir / "metadata.json").write_text(json.dumps({"repo_name": "fineract"}), encoding="utf-8")
    (public_dir / "integration-guide.md").write_text("# Fineract Integration Guide\n", encoding="utf-8")
    (run_dir / "final_document_report.json").write_text(json.dumps({"ok": True}), encoding="utf-8")
    (run_dir / "final_quality_gate.json").write_text(json.dumps({"ok": True}), encoding="utf-8")
    (run_dir / "ui_state.json").write_text(json.dumps({"status": "completed", "stage": "complete"}), encoding="utf-8")

    app = create_app(vault_dir=tmp_path / "vault")
    client = app.test_client()

    markdown = client.get("/api/runs/run-output/download")
    bundle = client.get("/api/runs/run-output/download-bundle")

    assert markdown.status_code == 200
    assert markdown.mimetype == "text/markdown"
    assert "fineract-integration-guide.md" in markdown.headers["Content-Disposition"]
    assert bundle.status_code == 200
    assert ".zip" in bundle.headers["Content-Disposition"]


def test_primary_download_is_blocked_until_whole_run_is_completed(tmp_path: Path) -> None:
    run_dir = tmp_path / "vault" / "runs" / "run-output"
    public_dir = run_dir / "public_docs"
    public_dir.mkdir(parents=True)
    (run_dir / "metadata.json").write_text(json.dumps({"repo_name": "fineract"}), encoding="utf-8")
    (public_dir / "integration-guide.md").write_text("# Fineract Integration Guide\n", encoding="utf-8")
    (run_dir / "final_document_report.json").write_text(json.dumps({"ok": True}), encoding="utf-8")
    (run_dir / "final_quality_gate.json").write_text(json.dumps({"ok": False}), encoding="utf-8")
    (run_dir / "ui_state.json").write_text(json.dumps({"status": "llm_incomplete", "stage": "llm"}), encoding="utf-8")

    app = create_app(vault_dir=tmp_path / "vault")
    response = app.test_client().get("/api/runs/run-output/download")

    assert response.status_code == 409


def test_primary_download_is_available_when_completed_with_backlog(tmp_path: Path) -> None:
    # A run that finishes with a non-empty backlog still yields a downloadable
    # guide for the endpoints that passed; the Download button (production_ready)
    # and the /download route must not require the exact "completed" status.
    run_dir = tmp_path / "vault" / "runs" / "run-output"
    public_dir = run_dir / "public_docs"
    public_dir.mkdir(parents=True)
    (run_dir / "metadata.json").write_text(json.dumps({"repo_name": "payments"}), encoding="utf-8")
    (public_dir / "integration-guide.md").write_text("# Payments Integration Guide\n", encoding="utf-8")
    (run_dir / "final_document_report.json").write_text(json.dumps({"ok": True}), encoding="utf-8")
    (run_dir / "final_quality_gate.json").write_text(json.dumps({"ok": True}), encoding="utf-8")
    (run_dir / "run_state.json").write_text(
        json.dumps({"schema_version": "1.0", "download_allowed": True}), encoding="utf-8"
    )
    (run_dir / "ui_state.json").write_text(
        json.dumps({"status": "completed_with_backlog", "stage": "complete"}), encoding="utf-8"
    )

    app = create_app(vault_dir=tmp_path / "vault")
    response = app.test_client().get("/api/runs/run-output/download")

    assert response.status_code == 200
    assert response.mimetype == "text/markdown"


def test_user_mode_enforces_production_defaults(tmp_path: Path) -> None:
    from mars_docagent.web_manager import V2RunManager

    config = V2RunManager._normalize_config({"mode": "user", "run_llm": False, "graph_provider": "internal"})

    # Repo Manager 1.0 user mode runs the semantic backbone: internal graph, no graphify
    # requirement, DeepSeek-sized budgets.
    assert config["run_llm"] is True
    assert config["semantic"] is True
    assert config["graph_provider"] == "internal"
    assert config["require_graphify"] is False
    assert config["llm_retries"] == 1
    assert config["max_tokens"] >= 16000
    assert config["llm_token_budget"] >= 8_000_000


def test_start_reserves_run_and_log_before_worker_execution(tmp_path: Path) -> None:
    app = create_app(vault_dir=tmp_path / "vault")
    client = app.test_client()

    with patch("mars_docagent.web_manager.threading.Thread.start"):
        response = client.post(
            "/api/runs",
            json={"mode": "advanced", "repo_path": str(tmp_path), "run_llm": False},
        )

    assert response.status_code == 202
    run_id = response.get_json()["run_id"]
    status = client.get(f"/api/runs/{run_id}").get_json()
    logs = client.get(f"/api/runs/{run_id}/logs").get_json()["logs"]
    assert status["status"] == "running"
    assert status["stage"] == "accepted"
    assert logs[0]["type"] == "run_accepted"


def test_llm_worker_preserves_cancelled_status_when_backlog_exists(tmp_path: Path) -> None:
    from mars_docagent.web_manager import V2RunManager

    run_dir = tmp_path / "vault" / "runs" / "run-cancelled"
    run_dir.mkdir(parents=True)
    manager = V2RunManager(tmp_path / "vault")
    cancel_event = threading.Event()
    cancel_event.set()
    report = {
        "completed": ["one"],
        "failed": [{"slice_id": "two", "error": "failed"}],
        "pending": ["three"],
        "cancelled": True,
        "stopped_by_guard": False,
        "calls": 1,
        "usage": {"total_tokens": 100},
        "token_budget": 1000,
    }

    with patch("mars_docagent.web_manager.write_slices_with_llm", return_value=report):
        manager._llm_worker(run_dir, {"mode": "user"}, cancel_event, None)

    state = json.loads((run_dir / "ui_state.json").read_text(encoding="utf-8"))
    assert state["status"] == "cancelled"
    assert state["stage"] == "cancelled"
    assert json.loads((run_dir / "final_quality_gate.json").read_text(encoding="utf-8"))["ok"] is False


def test_quality_guard_is_not_reported_as_completed(tmp_path: Path) -> None:
    from mars_docagent.web_manager import V2RunManager

    run_dir = tmp_path / "vault" / "runs" / "run-stopped"
    run_dir.mkdir(parents=True)
    manager = V2RunManager(tmp_path / "vault")
    report = {
        "completed": ["one"],
        "failed": [{"slice_id": "two", "error": "failed"}],
        "pending": ["three"],
        "cancelled": False,
        "stopped_by_guard": True,
        "calls": 5,
        "usage": {"total_tokens": 100},
        "token_budget": 1000,
    }

    with patch("mars_docagent.web_manager.write_slices_with_llm", return_value=report):
        manager._llm_worker(run_dir, {"mode": "user"}, threading.Event(), None)

    state = json.loads((run_dir / "ui_state.json").read_text(encoding="utf-8"))
    assert state["status"] == "llm_incomplete"
    assert state["stage"] == "llm"


def test_retry_resumes_failed_and_pending_slices(tmp_path: Path) -> None:
    from mars_docagent.web_manager import V2RunManager

    run_dir = tmp_path / "vault" / "runs" / "run-retry"
    run_dir.mkdir(parents=True)
    (run_dir / "failed_slices.json").write_text(
        json.dumps({"slices": [{"slice_id": "failed-one", "error": "validation"}]}),
        encoding="utf-8",
    )
    (run_dir / "pending_slices.json").write_text(
        json.dumps({"slices": ["pending-one", "pending-two"]}),
        encoding="utf-8",
    )
    (run_dir / "llm_traces").mkdir()
    (run_dir / "llm_traces" / "failed-one.json").write_text(json.dumps({"status": "failed"}), encoding="utf-8")
    manager = V2RunManager(tmp_path / "vault")

    with patch("mars_docagent.web_manager.threading.Thread.start"):
        result = manager.retry_failed("run-retry", {"mode": "user"})

    assert result["slice_ids"] == ["pending-one", "pending-two", "failed-one"]
    assert result["additional_token_budget"] == 200000
    assert result["additional_calls"] == 75


def test_retry_ignores_failed_parent_that_was_superseded_by_split(tmp_path: Path) -> None:
    from mars_docagent.web_manager import V2RunManager

    run_dir = tmp_path / "vault" / "runs" / "run-split"
    traces = run_dir / "llm_traces"
    traces.mkdir(parents=True)
    (run_dir / "failed_slices.json").write_text(
        json.dumps({"slices": [{"slice_id": "parent", "error": "old"}, {"slice_id": "child", "error": "new"}]}),
        encoding="utf-8",
    )
    (run_dir / "pending_slices.json").write_text(json.dumps({"slices": []}), encoding="utf-8")
    (traces / "parent.json").write_text(json.dumps({"status": "split"}), encoding="utf-8")
    (traces / "child.json").write_text(json.dumps({"status": "failed"}), encoding="utf-8")
    manager = V2RunManager(tmp_path / "vault")

    with patch("mars_docagent.web_manager.threading.Thread.start"):
        result = manager.retry_failed("run-split", {"mode": "user"})

    assert result["slice_ids"] == ["child"]
