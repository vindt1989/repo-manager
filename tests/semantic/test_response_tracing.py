from __future__ import annotations

from pathlib import Path

import pytest

from mars_docagent.frameworks import OpenApiFrameworkAdapter, SpringFrameworkAdapter
from mars_docagent.response_tracer import trace_response_contracts
from mars_docagent.semantic_frontend import SemanticFrontendConfig, run_java_semantic_frontend


PROJECT_ROOT = Path(__file__).parents[2]
FIXTURE_REPO = Path(__file__).parent / "fixtures" / "java" / "frameworks"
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
def response_artifacts(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, list]:
    if not JAVA_EXECUTABLE.is_file():
        pytest.skip("Java semantic frontend has not been built")
    output = tmp_path_factory.mktemp("response-semantic")
    result = run_java_semantic_frontend(
        FIXTURE_REPO,
        output,
        config=SemanticFrontendConfig(executable=JAVA_EXECUTABLE, timeout_seconds=60),
    )
    endpoints = SpringFrameworkAdapter(base_path="/api").extract_endpoints(result.database_path)
    return result.database_path, endpoints


def test_direct_dto_response_has_fields(response_artifacts: tuple[Path, list]) -> None:
    database, endpoints = response_artifacts
    contracts = trace_response_contracts(endpoints, database)
    contract = next(item for item in contracts if item.endpoint_path == "/api/v2/pets")

    assert contract.status == "complete"
    assert contract.schema_name == "example.Pet"
    assert {field.name for field in contract.fields} == {"name", "status"}


def test_collection_wrapper_is_separated_from_item_schema(response_artifacts: tuple[Path, list]) -> None:
    database, endpoints = response_artifacts
    contracts = trace_response_contracts(endpoints, database)
    contract = next(item for item in contracts if item.endpoint_path == "/api/v2/list")

    assert contract.status == "complete"
    assert contract.container_type == "List"
    assert contract.item_schema == "example.Pet"
    assert contract.schema_name == "example.Pet"


def test_string_serializer_uses_generic_payload_type(response_artifacts: tuple[Path, list]) -> None:
    database, endpoints = response_artifacts
    contracts = trace_response_contracts(endpoints, database)
    contract = next(item for item in contracts if item.endpoint_path == "/api/v2/serialized")

    assert contract.status == "complete"
    assert contract.schema_name == "example.Pet"
    assert contract.serialization_trace is not None
    assert contract.serialization_trace.serializer_symbol.endswith("#serializer")


def test_void_and_binary_are_explicit(response_artifacts: tuple[Path, list]) -> None:
    database, endpoints = response_artifacts
    contracts = trace_response_contracts(endpoints, database)
    by_path = {item.endpoint_path: item for item in contracts}

    assert by_path["/api/v2/empty"].status == "none"
    assert by_path["/api/v2/binary"].status == "complete"
    assert by_path["/api/v2/binary"].schema_name == "binary"


def test_openapi_response_component_is_resolved(response_artifacts: tuple[Path, list]) -> None:
    database, _ = response_artifacts
    endpoints = OpenApiFrameworkAdapter(PROJECT_ROOT / "tests" / "fixtures" / "java-api").extract_endpoints(database)
    contracts = trace_response_contracts(endpoints, database)
    contract = next(item for item in contracts if item.endpoint_path == "/v1/owners")

    assert contract.status == "complete"
    assert contract.status_code == "201"
    assert contract.schema_name == "OwnerResponse"
    assert {field.name for field in contract.fields} == {"id", "firstName", "lastName"}
