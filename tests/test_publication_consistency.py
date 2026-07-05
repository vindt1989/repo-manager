from __future__ import annotations

import json
from pathlib import Path

from mars_docagent.models import EndpointContract
from mars_docagent.publication_gate import write_publication_artifacts


def _contract(endpoint_id: str, publish_status: str, missing: list[str] | None = None) -> EndpointContract:
    return EndpointContract(
        endpoint_id=endpoint_id,
        method="GET",
        path=f"/v1/x/{endpoint_id}",
        absolute_path=f"/v1/x/{endpoint_id}",
        visibility="public" if publish_status == "ready" else "unknown",
        publish_status=publish_status,
        missing=missing or [],
        source_file=f"src/{endpoint_id}.java",
        code_detected=True,
        runtime_exposed=False,
        openapi_verified=False,
        partner_supported=publish_status == "ready",
        contract_complete=publish_status == "ready",
    )


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_report_and_backlog_match_the_contracts_they_derive_from(tmp_path: Path) -> None:
    contracts = [
        _contract("a", "ready"),
        _contract("b", "ready"),
        _contract("c", "partial", ["response_schema"]),
        _contract("d", "internal_only"),
    ]
    write_publication_artifacts(contracts, tmp_path)

    report = _read(tmp_path / "publication_report.json")
    backlog = _read(tmp_path / "publication_backlog.json")

    assert report["public_ready"] == 2
    assert report["by_publish_status"]["ready"] == 2
    # The backlog is exactly the non-ready contracts — nothing publishable leaks in.
    backlog_ids = {e["endpoint_id"] for e in backlog["endpoints"]}
    assert backlog_ids == {"c", "d"}
    assert "a" not in backlog_ids and "b" not in backlog_ids


def test_re_deriving_artifacts_clears_a_stale_report(tmp_path: Path) -> None:
    # Simulate the pre-overlay write: nothing is ready yet (schemas/auth missing).
    stale = [
        _contract("a", "blocked", ["auth_or_explicit_no_auth", "response_schema"]),
        _contract("b", "partial", ["auth_or_explicit_no_auth"]),
    ]
    write_publication_artifacts(stale, tmp_path)
    assert _read(tmp_path / "publication_report.json")["public_ready"] == 0

    # After the semantic overlay enriches the same endpoints, re-deriving from the
    # enriched contracts must refresh the report — not leave the stale 0-ready view.
    enriched = [_contract("a", "ready"), _contract("b", "ready")]
    write_publication_artifacts(enriched, tmp_path)

    report = _read(tmp_path / "publication_report.json")
    backlog = _read(tmp_path / "publication_backlog.json")
    assert report["public_ready"] == 2
    assert backlog["endpoints"] == []
