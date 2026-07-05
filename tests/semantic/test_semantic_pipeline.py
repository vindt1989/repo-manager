from __future__ import annotations

import json
from pathlib import Path

import pytest

from mars_docagent.semantic_graph import SemanticGraph
from mars_docagent.semantic_pipeline import run_semantic_extraction


PROJECT_ROOT = Path(__file__).parents[2]
ERRORS_REPO = Path(__file__).parent / "fixtures" / "java" / "errors"
JAVA_EXECUTABLE = (
    PROJECT_ROOT
    / "semantic-frontends"
    / "java"
    / "build"
    / "install"
    / "repo-manager-java-semantic"
    / "bin"
    / "repo-manager-java-semantic"
)


@pytest.fixture(scope="module")
def extraction(tmp_path_factory: pytest.TempPathFactory):
    if not JAVA_EXECUTABLE.is_file():
        pytest.skip("Java semantic frontend has not been built")
    output = tmp_path_factory.mktemp("semantic-pipeline")
    return run_semantic_extraction(ERRORS_REPO, output, java_executable=JAVA_EXECUTABLE, timeout_seconds=60), output


def test_extraction_declares_pipeline_version_and_endpoints(extraction):
    result, _ = extraction
    assert result.pipeline_version == "1.0"
    assert result.endpoint_count >= 2


def test_extraction_writes_all_v24_artifacts(extraction):
    result, output = extraction
    for name in (
        "endpoints",
        "request_contracts",
        "response_contracts",
        "security_contracts",
        "error_contracts",
        "coverage_v24",
    ):
        assert name in result.artifacts
        assert Path(result.artifacts[name]).is_file()
    summary = json.loads((output / "semantic_extraction.json").read_text())
    assert summary["pipeline_version"] == "1.0"


def test_coverage_summary_has_v24_metrics(extraction):
    result, _ = extraction
    coverage = result.coverage
    for key in (
        "request_useful_coverage",
        "response_useful_coverage",
        "security_requirement_coverage",
        "success_status_coverage",
        "functional_error_coverage",
        "error_payload_coverage",
    ):
        assert key in coverage
        assert 0.0 <= coverage[key] <= 1.0
    assert coverage["success_status_coverage"] == 1.0


def test_semantic_graph_is_queryable(extraction):
    result, _ = extraction
    graph = SemanticGraph(Path(result.semantic_graph))
    from mars_docagent.semantic_graph import endpoint_node_id

    errors = graph.trace_errors(endpoint_node_id("GET", "/api/items/{id}"))
    assert any(e["relation"] == "throws" for e in errors["edges"])
