from __future__ import annotations

from pathlib import Path

import pytest

from mars_docagent.error_tracer import trace_error_contracts
from mars_docagent.frameworks import SpringFrameworkAdapter
from mars_docagent.request_tracer import trace_request_contracts
from mars_docagent.response_tracer import trace_response_contracts
from mars_docagent.security_model import trace_security_contracts
from mars_docagent.semantic_frontend import SemanticFrontendConfig, run_java_semantic_frontend
from mars_docagent.semantic_graph import (
    ALLOWED_RELATIONS,
    SemanticGraph,
    build_semantic_graph,
    endpoint_node_id,
)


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
def graph(tmp_path_factory: pytest.TempPathFactory) -> SemanticGraph:
    if not JAVA_EXECUTABLE.is_file():
        pytest.skip("Java semantic frontend has not been built")
    output = tmp_path_factory.mktemp("graph-semantic")
    result = run_java_semantic_frontend(
        ERRORS_REPO,
        output,
        config=SemanticFrontendConfig(executable=JAVA_EXECUTABLE, timeout_seconds=60),
    )
    db = result.database_path
    endpoints = SpringFrameworkAdapter().extract_endpoints(db)
    req = {(c.endpoint_method, c.endpoint_path): c for c in trace_request_contracts(endpoints, db)}
    resp = {(c.endpoint_method, c.endpoint_path): c for c in trace_response_contracts(endpoints, db)}
    sec = {(c.endpoint_method, c.endpoint_path): c for c in trace_security_contracts(endpoints, db)}
    err = {
        (c.endpoint_method, c.endpoint_path): c
        for c in trace_error_contracts(endpoints, db, response_contracts=resp, request_contracts=req)
    }
    path = build_semantic_graph(
        db,
        endpoints,
        request_contracts=req,
        response_contracts=resp,
        security_contracts=sec,
        error_contracts=err,
        output_path=output / "semantic_graph.sqlite",
    )
    return SemanticGraph(path)


def test_trace_request_returns_bounded_schema_evidence(graph: SemanticGraph) -> None:
    node = endpoint_node_id("POST", "/api/items")
    result = graph.trace_request(node)
    assert not result["truncated"]
    targets = {e["target"] for e in result["edges"]}
    assert any(t.startswith("schema:") for t in targets)
    assert all(e["relation"] in ALLOWED_RELATIONS for e in result["edges"])


def test_trace_errors_links_exception_to_status(graph: SemanticGraph) -> None:
    node = endpoint_node_id("GET", "/api/items/{id}")
    result = graph.trace_errors(node)
    relations = {e["relation"] for e in result["edges"]}
    assert "throws" in relations
    assert "maps_exception" in relations
    assert any(e["target"] == "status:404" for e in result["edges"])


def test_trace_response_returns_schema(graph: SemanticGraph) -> None:
    node = endpoint_node_id("POST", "/api/items")
    result = graph.trace_response(node)
    assert any(e["target"].startswith("schema:") for e in result["edges"])
    assert {e["relation"] for e in result["edges"]} <= {"returns", "serializes"}


def test_trace_flow_connects_endpoints_sharing_a_schema(graph: SemanticGraph) -> None:
    seeds = [endpoint_node_id("POST", "/api/items"), endpoint_node_id("GET", "/api/items/{id}")]
    result = graph.trace_flow(seeds)
    assert set(seeds) <= set(result["nodes"])
    assert not result["truncated"]


def test_compare_modules_reports_counts(graph: SemanticGraph) -> None:
    result = graph.compare_modules(["src"])
    module = next(iter(result["modules"].values()))
    assert module["endpoint_count"] >= 2


def test_unknown_relation_is_rejected(graph: SemanticGraph) -> None:
    with pytest.raises(ValueError):
        graph._subgraph(endpoint_node_id("POST", "/api/items"), {"imports"})
