from __future__ import annotations

import json
import threading
from pathlib import Path

from mars_docagent import llm_writer


def test_writer_reprompts_after_deterministic_validation_failure(tmp_path: Path, monkeypatch) -> None:
    run_dir = tmp_path / "run"
    packs = run_dir / "context_packs"
    packs.mkdir(parents=True)
    pack = {
        "slice_id": "owners",
        "endpoints_ready": [
            {
                "endpoint_id": "ep-1",
                "method": "GET",
                "absolute_path": "/v1/owners",
                "status_codes": ["200"],
            }
        ],
        "schemas": {},
        "examples": {},
        "limitations": [],
    }
    (packs / "owners.json").write_text(json.dumps(pack), encoding="utf-8")
    calls: list[str] = []

    def fake_call(**kwargs):
        calls.append(kwargs["writing_instructions"])
        if len(calls) == 1:
            # Invented path -> fails hallucination validation -> triggers reprompt.
            return "# Owners\n\nUse GET /v1/ghosts to list owners.\n\n<!-- MARS_COMPLETE -->", {"total_tokens": 10}
        return "# Owners API\n\n## Endpoints\n\nGET /v1/owners\n\nStatus code: `200`\n\n<!-- MARS_COMPLETE -->", {"total_tokens": 12}

    monkeypatch.setattr(llm_writer, "_call_litellm", fake_call)

    report = llm_writer.write_slices_with_llm(run_dir, max_retries=2)

    assert report["completed"] == ["owners"]
    assert not report["failed"]
    assert len(calls) == 2
    assert "previous draft failed" in calls[1]
    trace = json.loads((run_dir / "llm_traces" / "owners.json").read_text(encoding="utf-8"))
    assert len(trace["attempts"]) == 2
    assert trace["attempts"][0]["status"] == "validation_failed"
    assert trace["attempts"][1]["status"] == "validated"
    claims = json.loads((run_dir / "llm_claims" / "owners.json").read_text(encoding="utf-8"))["claims"]
    assert claims[0]["source"] == "deterministic_context_pack"


def test_truncated_output_splits_pack_instead_of_retrying_same_payload(tmp_path: Path, monkeypatch) -> None:
    run_dir = tmp_path / "run"
    packs = run_dir / "context_packs"
    packs.mkdir(parents=True)
    endpoints = [
        {"endpoint_id": f"ep-{index}", "method": "GET", "absolute_path": f"/v1/items/{index}", "status_codes": ["200"]}
        for index in range(4)
    ]
    (packs / "items.json").write_text(
        json.dumps({"slice_id": "items", "endpoints_ready": endpoints, "schemas": {}, "examples": {}, "limitations": []}),
        encoding="utf-8",
    )
    calls: list[list[str]] = []

    def fake_call(**kwargs):
        ids = [item["endpoint_id"] for item in kwargs["pack"]["endpoints_ready"]]
        calls.append(ids)
        if len(ids) > 1:
            return "# Items API\n\ntruncated", {"completion_tokens": 4000, "total_tokens": 5000}, "length"
        endpoint = kwargs["pack"]["endpoints_ready"][0]
        return (
            f"# Items API\n\nGET {endpoint['absolute_path']}\n\nEndpoint ID: `{endpoint['endpoint_id']}`\n\nStatus: 200\n\n<!-- MARS_COMPLETE -->",
            {"completion_tokens": 300, "total_tokens": 500},
            "stop",
        )

    monkeypatch.setattr(llm_writer, "_call_litellm", fake_call)

    report = llm_writer.write_slices_with_llm(run_dir, max_retries=1)

    assert not report["failed"]
    assert len(report["completed"]) == 4
    assert calls.count(["ep-0", "ep-1", "ep-2", "ep-3"]) == 1
    assert all(len(ids) < 4 for ids in calls[1:])
    parent_trace = json.loads((run_dir / "llm_traces" / "items.json").read_text(encoding="utf-8"))
    assert parent_trace["status"] == "split"
    assert (run_dir / "context_packs" / "items-part-01.json").exists()


def test_truncated_single_endpoint_gets_one_concise_retry(tmp_path: Path, monkeypatch) -> None:
    run_dir = tmp_path / "run"
    packs = run_dir / "context_packs"
    packs.mkdir(parents=True)
    pack = {
        "slice_id": "owners",
        "endpoints_ready": [{"endpoint_id": "ep-1", "method": "GET", "absolute_path": "/v1/owners", "status_codes": ["200"]}],
        "schemas": {},
        "examples": {},
        "limitations": [],
    }
    (packs / "owners.json").write_text(json.dumps(pack), encoding="utf-8")
    calls: list[str] = []

    def fake_call(**kwargs):
        calls.append(kwargs["writing_instructions"])
        if len(calls) == 1:
            return "# Owners API\n\ntruncated", {"total_tokens": 1000}, "length"
        return "# Owners API\n\nGET /v1/owners\n\nEndpoint ID: `ep-1`\n\nHTTP status: 200\n\n<!-- MARS_COMPLETE -->", {"total_tokens": 500}, "stop"

    monkeypatch.setattr(llm_writer, "_call_litellm", fake_call)

    report = llm_writer.write_slices_with_llm(run_dir, max_retries=1)

    assert report["completed"] == ["owners"]
    assert len(calls) == 2
    assert "under 700 words" in calls[1]


def test_validator_does_not_treat_table_values_or_negative_scope_as_contract_claims() -> None:
    pack = {
        "endpoints_ready": [
            {"endpoint_id": "ep-1", "method": "GET", "absolute_path": "/v1/owners", "status_codes": ["200"]}
        ]
    }
    content = """# Owners API

GET /v1/owners

Endpoint ID: `ep-1`

HTTP status: 200

| accountId |
| --- |
| 123 |

No additional endpoints are included.
"""

    assert llm_writer.validate_llm_section(content, pack)["ok"] is True


def test_validator_allows_examples_negative_methods_and_trailing_path_punctuation() -> None:
    pack = {
        "endpoints_ready": [
            {"endpoint_id": "ep-1", "method": "GET", "absolute_path": "/v1/products/{productId}", "status_codes": ["200"]}
        ]
    }
    content = """# Products API

GET /v1/products/{productId}.

Endpoint ID: `ep-1`

HTTP status: 200

For example, POST and DELETE are not part of this slice. An account identifier may be `123`.
"""

    assert llm_writer.validate_llm_section(content, pack)["ok"] is True


def test_validator_does_not_reject_unstructured_semantic_words() -> None:
    pack = {
        "endpoints_ready": [
            {"endpoint_id": "ep-1", "method": "GET", "absolute_path": "/v1/jobs", "status_codes": ["200"]}
        ]
    }
    content = """# Jobs API

GET /v1/jobs

Endpoint ID: `ep-1`

HTTP status: 200

The response may describe active or stopped jobs. OAuth2 scopes are not asserted here.
"""

    assert llm_writer.validate_llm_section(content, pack)["ok"] is True


def test_selected_packs_preserve_requested_resume_order(tmp_path: Path) -> None:
    packs = tmp_path / "context_packs"
    packs.mkdir()
    for slice_id in ("failed", "pending-a", "pending-b"):
        (packs / f"{slice_id}.json").write_text(json.dumps({"slice_id": slice_id}), encoding="utf-8")

    selected = llm_writer._select_packs(tmp_path, slice_ids=["pending-b", "pending-a", "failed"], limit=None)

    assert [path.stem for path in selected] == ["pending-b", "pending-a", "failed"]


def test_token_budget_stops_before_call(tmp_path: Path, monkeypatch) -> None:
    run_dir = tmp_path / "run"
    packs = run_dir / "context_packs"
    packs.mkdir(parents=True)
    pack = {
        "slice_id": "owners",
        "endpoints_ready": [{"endpoint_id": "ep-1", "method": "GET", "absolute_path": "/v1/owners", "status_codes": ["200"]}],
        "schemas": {},
        "examples": {},
        "limitations": [],
    }
    (packs / "owners.json").write_text(json.dumps(pack), encoding="utf-8")
    called = False

    def fake_call(**kwargs):
        nonlocal called
        called = True
        raise AssertionError("provider must not be called")

    monkeypatch.setattr(llm_writer, "_call_litellm", fake_call)

    report = llm_writer.write_slices_with_llm(run_dir, max_total_tokens=1)

    assert called is False
    assert report["stopped_by_guard"] is True
    assert report["pending"] == ["owners"]


def test_token_budget_includes_spend_from_previous_attempts(tmp_path: Path, monkeypatch) -> None:
    run_dir = tmp_path / "run"
    packs = run_dir / "context_packs"
    traces = run_dir / "llm_traces"
    packs.mkdir(parents=True)
    traces.mkdir()
    pack = {
        "slice_id": "owners",
        "endpoints_ready": [{"endpoint_id": "ep-1", "method": "GET", "absolute_path": "/v1/owners", "status_codes": ["200"]}],
        "schemas": {},
        "examples": {},
        "limitations": [],
    }
    (packs / "owners.json").write_text(json.dumps(pack), encoding="utf-8")
    (traces / "old-failure.json").write_text(
        json.dumps({"status": "failed", "usage": {"total_tokens": 900}, "attempts": [{"attempt": 1}]}),
        encoding="utf-8",
    )

    def fake_call(**kwargs):
        raise AssertionError("provider must not be called after cumulative budget is exhausted")

    monkeypatch.setattr(llm_writer, "_call_litellm", fake_call)

    report = llm_writer.write_slices_with_llm(run_dir, max_total_tokens=1500)

    assert report["stopped_by_guard"] is True
    assert report["usage"]["total_tokens"] == 900
    assert report["calls"] == 1
    assert report["pending"] == ["owners"]


def test_failure_rate_guard_stops_remaining_queue(tmp_path: Path, monkeypatch) -> None:
    run_dir = tmp_path / "run"
    packs = run_dir / "context_packs"
    packs.mkdir(parents=True)
    for index in range(24):
        pack = {
            "slice_id": f"slice-{index:02d}",
            "endpoints_ready": [
                {"endpoint_id": f"ep-{index}", "method": "GET", "absolute_path": f"/v1/items/{index}", "status_codes": ["200"]}
            ],
            "schemas": {},
            "examples": {},
            "limitations": [],
        }
        (packs / f"slice-{index:02d}.json").write_text(json.dumps(pack), encoding="utf-8")

    calls = 0

    def fake_call(**kwargs):
        nonlocal calls
        calls += 1
        # Reference an invented path so each section fails hallucination validation.
        return (
            "# API\n\nUse GET /v1/ghost-resource/42 to fetch data.\n\n<!-- MARS_COMPLETE -->",
            {"total_tokens": 100},
            "stop",
        )

    monkeypatch.setattr(llm_writer, "_call_litellm", fake_call)

    report = llm_writer.write_slices_with_llm(run_dir, max_retries=0)

    assert report["stopped_by_guard"] is True
    assert calls == 20
    assert len(report["failed"]) == 20
    assert len(report["pending"]) == 4


def test_cancellation_finishes_inflight_call_and_leaves_rest_pending(tmp_path: Path, monkeypatch) -> None:
    run_dir = tmp_path / "run"
    packs = run_dir / "context_packs"
    packs.mkdir(parents=True)
    for slice_id in ("owners", "pets"):
        pack = {
            "slice_id": slice_id,
            "endpoints_ready": [
                {"endpoint_id": slice_id, "method": "GET", "absolute_path": f"/v1/{slice_id}", "status_codes": ["200"]}
            ],
            "schemas": {},
            "examples": {},
            "limitations": [],
        }
        (packs / f"{slice_id}.json").write_text(json.dumps(pack), encoding="utf-8")
    cancel_event = threading.Event()

    def fake_call(**kwargs):
        endpoint = kwargs["pack"]["endpoints_ready"][0]
        cancel_event.set()
        return (
            f"# API\n\nGET {endpoint['absolute_path']}\n\nEndpoint ID: `{endpoint['endpoint_id']}`\n\nStatus: 200\n\n<!-- MARS_COMPLETE -->",
            {"total_tokens": 100},
            "stop",
        )

    monkeypatch.setattr(llm_writer, "_call_litellm", fake_call)

    report = llm_writer.write_slices_with_llm(run_dir, cancel_event=cancel_event)

    assert report["cancelled"] is True
    assert len(report["completed"]) == 1
    assert len(report["pending"]) == 1


def test_structured_claims_reject_contract_mismatch() -> None:
    pack = {
        "endpoints_ready": [
            {
                "endpoint_id": "ep-1",
                "method": "GET",
                "absolute_path": "/v1/owners",
                "auth": "declared",
                "status_codes": ["200"],
                "request_schema": None,
                "response_schema": "OwnerResponse",
            }
        ]
    }
    claims = [
        {"type": "endpoint", "endpoint_id": "ep-1", "method": "POST", "path": "/v1/owners"},
        {"type": "auth", "endpoint_id": "ep-1", "value": "none"},
        {"type": "status", "endpoint_id": "ep-1", "value": "201"},
    ]

    result = llm_writer.validate_llm_output("GET /v1/owners", claims, pack)

    assert result["ok"] is False
    error_types = {item["type"] for item in result["errors"]}
    assert "claim_endpoint_mismatch" in error_types
    assert "claim_auth_mismatch" in error_types
    assert "claim_status_mismatch" in error_types
    assert "missing_critical_claim" in error_types
