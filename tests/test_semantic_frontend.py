from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest

from mars_docagent.contracts import ContractValidationError, validate_contract
from mars_docagent.semantic_frontend import SemanticFrontendConfig, run_java_semantic_frontend
from mars_docagent.semantic_ir import SemanticRecordError, semantic_record_id, validate_semantic_record
from mars_docagent.semantic_queries import SemanticQueries
from mars_docagent.semantic_store import ingest_semantic_jsonl, semantic_store_metrics


FIXTURES = Path(__file__).parent / "semantic" / "fixtures"
PROJECT_ROOT = Path(__file__).parent.parent


def test_ingests_jsonl_streaming_into_queryable_store(tmp_path: Path) -> None:
    database = tmp_path / "semantic_ir.sqlite"
    report = ingest_semantic_jsonl(FIXTURES / "sample-semantic.jsonl", database, batch_size=2)

    assert report.records_read == 7
    assert report.records_stored == 7
    assert report.records_rejected == 0
    assert report.counts == {
        "annotation": 1,
        "call": 1,
        "file": 1,
        "summary": 2,
        "symbol": 1,
        "type_relation": 1,
    }
    metrics = semantic_store_metrics(database)
    assert metrics["parse_coverage"] == 1.0
    assert metrics["resolution_coverage"] == 1.0
    assert metrics["symbol_resolution_coverage"] == 1.0
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT qualified_name FROM symbols").fetchone()[0] == "example.PetController"
        assert connection.execute("SELECT annotation_name FROM annotations").fetchone()[0] == "example.RequestMapping"
    queries = SemanticQueries(database)
    assert queries.symbols(kind="class")[0]["symbol_id"] == "java:example.PetController"
    assert queries.annotations_for("java:example.PetController", annotation_name="RequestMapping")
    assert queries.outgoing_calls("java:example.PetController#find(long)")
    assert queries.type_relations("java:example.PetController", relation="implements")
    assert queries.failed_files() == []


def test_rejects_bad_records_without_losing_valid_records(tmp_path: Path) -> None:
    input_path = tmp_path / "records.jsonl"
    input_path.write_text(
        "\n".join(
            [
                '{"record_type":"file","source_file":"src/A.java","parse_status":"parsed","problems":[]}',
                '{"record_type":"symbol","symbol_id":"broken"}',
                "not-json",
                '{"record_type":"file","source_file":"../escape.java","parse_status":"failed","problems":[]}',
            ]
        ),
        encoding="utf-8",
    )
    database = tmp_path / "semantic_ir.sqlite"
    report = ingest_semantic_jsonl(input_path, database)

    assert report.records_stored == 1
    assert report.records_rejected == 3
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM source_files").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM ingestion_errors").fetchone()[0] == 3


def test_record_identity_is_deterministic() -> None:
    record = validate_semantic_record(
        {
            "record_type": "call",
            "caller_symbol_id": "java:A#a()",
            "callee_symbol_id": "java:B#b()",
            "source_file": "src/A.java",
            "start_line": 2,
            "start_column": 4,
            "resolution": "resolved",
            "evidence_kind": "ast_invocation",
        }
    )
    assert semantic_record_id(record) == semantic_record_id(dict(reversed(list(record.items()))))
    with pytest.raises(SemanticRecordError):
        validate_semantic_record({**record, "resolution": "guessed"})


def test_parameter_annotations_on_same_line_have_distinct_identity() -> None:
    base = {
        "record_type": "annotation",
        "owner_symbol_id": "java:A#create(String,String)",
        "annotation_name": "jakarta.ws.rs.PathParam",
        "expression": '@PathParam("value")',
        "source_file": "src/A.java",
        "start_line": 10,
        "resolution": "resolved",
        "target_kind": "parameter",
    }
    first = {**base, "start_column": 5, "target_name": "first", "target_index": 0}
    second = {**base, "start_column": 40, "target_name": "second", "target_index": 1}

    assert semantic_record_id(first) != semantic_record_id(second)


def test_semantic_summary_contract_rejects_unknown_fields() -> None:
    summary = {
        "schema_version": "1.0",
        "pipeline_version": "1.0",
        "status": "ok",
        "repo_path": "/repo",
        "duration_seconds": 1.0,
        "artifacts": {"jsonl": "/run/semantic.jsonl", "database": "/run/semantic.sqlite"},
        "ingestion": {
            "schema_version": "1.0",
            "database_path": "/run/semantic.sqlite",
            "input_path": "/run/semantic.jsonl",
            "records_read": 1,
            "records_stored": 1,
            "records_rejected": 0,
            "counts": {"file": 1},
            "resolution_counts": {},
        },
        "metrics": {
            "schema_version": "1.0",
            "counts": {"source_files": 1},
            "java_files": {"total": 1, "parseable": 1, "failed": 0},
            "parse_coverage": 1.0,
            "resolution_counts": {},
            "resolution_coverage": 1.0,
            "symbol_resolution_counts": {},
            "symbol_resolution_coverage": 1.0,
        },
        "process": {"returncode": 0, "stdout_tail": "", "stderr_tail": ""},
    }
    validate_contract("semantic_summary", summary)
    with pytest.raises(ContractValidationError, match="Additional properties"):
        validate_contract("semantic_summary", {**summary, "claims": []})


def test_runner_executes_isolated_frontend_and_writes_summary(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    executable = tmp_path / "fake-semantic"
    fixture = FIXTURES / "sample-semantic.jsonl"
    executable.write_text(
        """#!/bin/sh
while [ "$#" -gt 0 ]; do
  if [ "$1" = "--output-jsonl" ]; then
    shift
    output="$1"
  fi
  shift
done
cp "$SEMANTIC_FIXTURE" "$output"
echo "fake semantic frontend complete"
""",
        encoding="utf-8",
    )
    executable.chmod(0o755)
    original = os.environ.get("SEMANTIC_FIXTURE")
    os.environ["SEMANTIC_FIXTURE"] = str(fixture)
    try:
        result = run_java_semantic_frontend(
            repo,
            tmp_path / "artifacts",
            config=SemanticFrontendConfig(executable=executable, timeout_seconds=10),
        )
    finally:
        if original is None:
            os.environ.pop("SEMANTIC_FIXTURE", None)
        else:
            os.environ["SEMANTIC_FIXTURE"] = original

    assert result.status == "ok"
    assert result.database_path.is_file()
    summary = json.loads(result.summary_path.read_text(encoding="utf-8"))
    assert summary["pipeline_version"] == "1.0"
    assert summary["metrics"]["counts"]["symbols"] == 1


def test_real_java_frontend_scans_fixture_when_built(tmp_path: Path) -> None:
    executable = (
        PROJECT_ROOT
        / "semantic-frontends"
        / "java"
        / "build"
        / "install"
        / "repo-manager-java-semantic"
        / "bin"
        / "repo-manager-java-semantic"
    )
    if not executable.is_file():
        pytest.skip("Java semantic frontend has not been built")

    result = run_java_semantic_frontend(
        FIXTURES / "java" / "simple",
        tmp_path / "semantic",
        config=SemanticFrontendConfig(executable=executable, timeout_seconds=60),
    )

    assert result.status == "ok"
    assert result.metrics["java_files"] == {"total": 1, "parseable": 1, "failed": 0}
    assert result.metrics["parse_coverage"] == 1.0
    assert result.metrics["symbol_resolution_coverage"] >= 0.9
    assert result.metrics["counts"]["symbols"] >= 10
    assert result.metrics["counts"]["calls"] >= 3
    assert result.ingestion.records_rejected == 0
