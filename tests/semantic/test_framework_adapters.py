from __future__ import annotations

import json
from pathlib import Path

import pytest

from mars_docagent.frameworks import (
    JaxRsFrameworkAdapter,
    OpenApiFrameworkAdapter,
    SpringFrameworkAdapter,
    reconcile_endpoint_surfaces,
)
from mars_docagent.semantic_frontend import SemanticFrontendConfig, run_java_semantic_frontend


PROJECT_ROOT = Path(__file__).parents[2]
FIXTURES = Path(__file__).parent / "fixtures"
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
def framework_store(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if not JAVA_EXECUTABLE.is_file():
        pytest.skip("Java semantic frontend has not been built")
    output = tmp_path_factory.mktemp("framework-semantic")
    result = run_java_semantic_frontend(
        FIXTURES / "java" / "frameworks",
        output,
        config=SemanticFrontendConfig(executable=JAVA_EXECUTABLE, timeout_seconds=60),
    )
    assert result.metrics["parse_coverage"] == 1.0
    return result.database_path


def test_spring_composes_interface_constants_arrays_and_composed_annotations(framework_store: Path) -> None:
    adapter = SpringFrameworkAdapter(base_path="/api")

    detection = adapter.detect(framework_store)
    endpoints = adapter.extract_endpoints(framework_store)
    routes = {(endpoint.method, endpoint.absolute_path) for endpoint in endpoints}

    assert detection.detected
    assert ("GET", "/api/v2/pets/{id}") in routes
    assert ("GET", "/api/v2/animals/{id}") in routes
    assert ("POST", "/api/v2/pets") in routes
    assert ("PUT", "/api/v2/pets/{id}") in routes
    assert ("PATCH", "/api/v2/pets/{id}") in routes
    assert all(endpoint.runtime_handler_symbol.startswith("java:") for endpoint in endpoints)
    assert all(endpoint.path_evidence for endpoint in endpoints)


def test_jaxrs_composes_class_and_method_paths(framework_store: Path) -> None:
    adapter = JaxRsFrameworkAdapter(base_path="/services")
    endpoints = adapter.extract_endpoints(framework_store)

    assert [(item.method, item.absolute_path, item.operation_id) for item in endpoints] == [
        ("GET", "/services/reports/daily", "dailyReport")
    ]
    assert all("/client" not in item.absolute_path for item in endpoints)


def test_openapi_extracts_json_and_yaml_documents() -> None:
    adapter = OpenApiFrameworkAdapter(PROJECT_ROOT / "tests" / "fixtures" / "java-api")
    endpoints = adapter.extract_endpoints(Path("/unused.sqlite"))
    routes = {(endpoint.method, endpoint.absolute_path) for endpoint in endpoints}

    assert routes == {("POST", "/v1/owners"), ("GET", "/api/vets")}
    owner = next(item for item in endpoints if item.absolute_path == "/v1/owners")
    assert owner.source == "openapi"
    assert owner.metadata["responses"] == ["201", "400", "401"]


def test_openapi_reconciles_with_code_without_duplicate(framework_store: Path, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "openapi.json").write_text(
        json.dumps(
            {
                "openapi": "3.0.0",
                "paths": {
                    "/api/v2/pets": {
                        "post": {
                            "operationId": "createPet",
                            "responses": {"200": {"description": "ok"}},
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    code = SpringFrameworkAdapter(base_path="/api").extract_endpoints(framework_store)
    spec = OpenApiFrameworkAdapter(repo).extract_endpoints(framework_store)

    reconciled = reconcile_endpoint_surfaces([*code, *spec])
    matching = [item for item in reconciled if item.method == "POST" and item.absolute_path == "/api/v2/pets"]

    assert len(matching) == 1
    assert matching[0].source == "openapi"
    assert matching[0].runtime_handler_symbol.startswith("java:")
    assert matching[0].path_evidence


def test_openapi_composes_advertised_server_base_path(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "openapi.json").write_text(
        json.dumps(
            {
                "openapi": "3.0.0",
                "servers": [{"url": "https://api.example.test/platform/v2"}],
                "paths": {
                    "/items": {
                        "get": {
                            "operationId": "listItems",
                            "responses": {"200": {"description": "ok"}},
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    endpoints = OpenApiFrameworkAdapter(repo).extract_endpoints(Path("/unused.sqlite"))

    assert endpoints[0].absolute_path == "/platform/v2/items"
    assert endpoints[0].metadata["server_base_path"] == "/platform/v2"


def test_spring_discovers_context_and_servlet_paths(framework_store: Path, tmp_path: Path) -> None:
    resources = tmp_path / "src" / "main" / "resources"
    resources.mkdir(parents=True)
    (resources / "application.properties").write_text(
        "server.servlet.context-path=/platform\nspring.mvc.servlet.path=/gateway\n",
        encoding="utf-8",
    )

    endpoints = SpringFrameworkAdapter(repo_path=tmp_path).extract_endpoints(framework_store)
    routes = {(item.method, item.absolute_path) for item in endpoints}

    assert ("POST", "/platform/gateway/v2/pets") in routes
