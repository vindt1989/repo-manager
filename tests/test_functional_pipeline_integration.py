from __future__ import annotations

import json
from pathlib import Path

from mars_docagent.functional_pipeline import (
    build_functional_writer_packs,
    evaluate_writer_utility,
    reconcile_functional_units,
    run_slicing_with_retry,
)
from mars_docagent.functional_slicing import validate_unit_coverage


def test_functional_slicing_replaces_deterministic_packs_atomically(tmp_path: Path) -> None:
    _write_run_artifacts(tmp_path)
    old_packs = tmp_path / "context_packs"
    old_packs.mkdir()
    (old_packs / "old.json").write_text("{}", encoding="utf-8")

    report = build_functional_writer_packs(tmp_path, _valid_units())

    assert report["source"] == "analyst_functional_slicing"
    assert (tmp_path / "context_packs.deterministic" / "old.json").exists()
    pack = json.loads((tmp_path / "context_packs" / "unit-loans.json").read_text(encoding="utf-8"))
    assert [item["endpoint_id"] for item in pack["endpoints_ready"]] == ["ready-1"]
    assert [item["endpoint_id"] for item in pack["partial_endpoints"]] == ["partial-1"]
    assert pack["_unit_name"] == "Loans"
    assert pack["evidence"]["functional_claim_ids"] == ["claim-loans"]


def test_slicing_retries_validation_failure_then_materializes(tmp_path: Path) -> None:
    _write_run_artifacts(tmp_path)
    calls = 0

    def slicing_call(understanding, summary):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {**_valid_units(), "units": []}
        assert summary["ready_endpoint_ids"] == ["ready-1"]
        return _valid_units()

    report = run_slicing_with_retry(tmp_path, {}, slicing_call, max_attempts=2)

    assert report["status"] == "completed"
    assert report["attempts"] == 2
    assert (tmp_path / "documentation_units.json").exists()


def test_failed_slicing_preserves_existing_context_packs(tmp_path: Path) -> None:
    _write_run_artifacts(tmp_path)
    packs = tmp_path / "context_packs"
    packs.mkdir()
    original = packs / "old.json"
    original.write_text('{"slice_id":"old"}', encoding="utf-8")

    report = run_slicing_with_retry(
        tmp_path,
        {},
        lambda understanding, summary: {**_valid_units(), "units": []},
        max_attempts=2,
    )

    assert report["status"] == "failed"
    assert original.exists()
    assert not (tmp_path / "context_packs.deterministic").exists()


def test_utility_gate_filters_writer_units_and_persists_reports(tmp_path: Path) -> None:
    _write_run_artifacts(tmp_path)
    build_functional_writer_packs(tmp_path, _valid_units())
    sections = tmp_path / "public_docs" / "sections"
    sections.mkdir(parents=True)
    (sections / "unit-loans.md").write_text("deterministic fallback", encoding="utf-8")

    report = evaluate_writer_utility(
        tmp_path,
        lambda unit, pack, understanding: {
            "unit_id": unit["unit_id"],
            "useful": False,
            "confidence": 0.9,
            "reason": "insufficient functional evidence",
            "documentation_readiness": 0.2,
            "gate_source": "test",
        },
    )

    assert report["accepted"] == []
    assert report["deferred"][0]["slice_id"] == "unit-loans"
    assert (tmp_path / "utility_gate_reports" / "unit-loans.json").exists()
    assert not (sections / "unit-loans.md").exists()
    assert (tmp_path / "public_docs" / "deferred_sections" / "unit-loans.md").exists()


def test_reconcile_dedupes_endpoint_ids_repeated_within_a_unit(tmp_path: Path) -> None:
    # Regression: on large repos the Analyst LLM repeats the same endpoint id
    # inside one unit's ready list. It must be collapsed so the non-unique schema
    # and coverage validators do not fail the whole run.
    _write_run_artifacts(tmp_path)
    (tmp_path / "system_understanding.json").write_text("{}", encoding="utf-8")
    (tmp_path / "documentation_slices.json").write_text('{"slices":[]}', encoding="utf-8")
    contracts = json.loads((tmp_path / "contract_snapshot.json").read_text())["contracts"]
    proposed = {
        "schema_version": "1.0",
        "units": [
            {
                "unit_id": "accounting",
                "name": "Accounting",
                "purpose": "Manage ledger entries.",
                "ready_endpoint_ids": ["ready-1", "ready-1"],  # duplicate within the unit
                "partial_endpoint_ids": [],
                "components": ["LedgerService"],
                "flows": [],
                "schemas_used": [],
                "open_questions": [],
                "readiness": "ready",
                "evidence_claim_ids": ["claim-x"],
            }
        ],
    }

    result = reconcile_functional_units(tmp_path, proposed, contracts)

    ready = result["units"][0]["ready_endpoint_ids"]
    assert ready == ["ready-1"]
    assert validate_unit_coverage(result, {"ready-1"}, {"partial-1"}) == []


def _write_run_artifacts(run_dir: Path) -> None:
    contracts = [
        {
            "endpoint_id": "ready-1",
            "method": "POST",
            "absolute_path": "/loans",
            "publish_status": "ready",
            "request_schema": "LoanRequest",
            "response_schema": "LoanResponse",
            "auth": "permission_protected",
            "status_codes": ["200"],
        },
        {
            "endpoint_id": "partial-1",
            "method": "GET",
            "absolute_path": "/loans/{id}",
            "publish_status": "partial",
        },
    ]
    (run_dir / "contract_snapshot.json").write_text(
        json.dumps({"contracts": contracts}),
        encoding="utf-8",
    )
    (run_dir / "schema_catalog.json").write_text(
        json.dumps(
            {
                "schemas": {
                    "LoanRequest": {"name": "LoanRequest", "fields": []},
                    "LoanResponse": {"name": "LoanResponse", "fields": []},
                }
            }
        ),
        encoding="utf-8",
    )
    (run_dir / "examples.json").write_text('{"examples":{}}', encoding="utf-8")
    (run_dir / "partial_evidence_map.json").write_text(
        json.dumps(
            {
                "endpoints": [
                    {
                        "endpoint_id": "partial-1",
                        "absolute_path": "/loans/{id}",
                        "missing": [{"field": "response_schema"}],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )


def _valid_units() -> dict:
    return {
        "schema_version": "1.0",
        "units": [
            {
                "unit_id": "loans",
                "name": "Loans",
                "purpose": "Create and inspect loans.",
                "ready_endpoint_ids": ["ready-1"],
                "partial_endpoint_ids": [],
                "components": ["LoanService"],
                "flows": ["Create loan"],
                "schemas_used": ["LoanRequest", "LoanResponse"],
                "open_questions": [],
                "readiness": "ready",
                "evidence_claim_ids": ["claim-loans"],
            }
        ],
    }
