from __future__ import annotations

from pathlib import Path

import pytest

from mars_docagent.frameworks import OpenApiFrameworkAdapter, SpringFrameworkAdapter
from mars_docagent.request_tracer import RequestSemanticIndex, trace_request_contracts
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
def request_artifacts(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, list]:
    if not JAVA_EXECUTABLE.is_file():
        pytest.skip("Java semantic frontend has not been built")
    output = tmp_path_factory.mktemp("request-semantic")
    result = run_java_semantic_frontend(
        FIXTURE_REPO,
        output,
        config=SemanticFrontendConfig(executable=JAVA_EXECUTABLE, timeout_seconds=60),
    )
    endpoints = SpringFrameworkAdapter(base_path="/api").extract_endpoints(result.database_path)
    return result.database_path, endpoints


def test_direct_dto_fields_validations_and_enum_are_observed(request_artifacts: tuple[Path, list]) -> None:
    database, endpoints = request_artifacts
    contracts = trace_request_contracts(endpoints, database)
    contract = next(item for item in contracts if item.endpoint_path == "/api/v2/pets")

    assert contract.status == "complete"
    assert contract.schema_name == "example.Pet"
    fields = {field.name: field for field in contract.fields}
    assert fields["name"].required is True
    assert {(rule.rule, rule.value) for rule in fields["name"].rules} >= {
        ("required", True),
        ("min_length", 2),
        ("max_length", 80),
    }
    assert fields["status"].enum_values == ("ACTIVE", "INACTIVE")


def test_schema_annotation_resolves_dynamic_string_body(request_artifacts: tuple[Path, list]) -> None:
    database, endpoints = request_artifacts
    contracts = trace_request_contracts(endpoints, database)
    contract = next(item for item in contracts if item.endpoint_path == "/api/v2/dynamic")

    assert contract.status == "complete"
    assert contract.body_kind == "schema_annotation"
    assert contract.schema_name == "example.DynamicRequest"
    assert contract.fields[0].name == "ownerId"
    assert contract.fields[0].required is True


def test_record_components_are_request_fields(request_artifacts: tuple[Path, list]) -> None:
    database, endpoints = request_artifacts
    contracts = trace_request_contracts(endpoints, database)
    contract = next(item for item in contracts if item.endpoint_path == "/api/v2/records")

    assert contract.status == "complete"
    assert contract.schema_name == "example.RecordRequest"
    assert [(field.name, field.required) for field in contract.fields] == [("code", True)]


def test_get_endpoint_explicitly_has_no_body(request_artifacts: tuple[Path, list]) -> None:
    database, endpoints = request_artifacts
    contracts = trace_request_contracts(endpoints, database)
    contract = next(item for item in contracts if item.endpoint_method == "GET")

    assert contract.status == "none"
    assert contract.body_kind == "none"


def test_string_without_terminal_schema_is_dynamic(request_artifacts: tuple[Path, list]) -> None:
    database, _ = request_artifacts
    index = RequestSemanticIndex(database)
    dynamic_handler = next(
        symbol
        for symbol in index.symbols.values()
        if symbol.get("kind") == "method" and symbol.get("simple_name") == "dynamic"
    )
    assert dynamic_handler["parameters"] == [{"name": "json", "type": "String"}]


def test_openapi_component_schema_is_a_complete_request(request_artifacts: tuple[Path, list]) -> None:
    database, _ = request_artifacts
    endpoints = OpenApiFrameworkAdapter(PROJECT_ROOT / "tests" / "fixtures" / "java-api").extract_endpoints(database)
    contracts = trace_request_contracts(endpoints, database)
    contract = next(item for item in contracts if item.endpoint_path == "/v1/owners")

    assert contract.status == "complete"
    assert contract.schema_name == "OwnerRequest"
    fields = {field.name: field for field in contract.fields}
    assert fields["firstName"].required is True
    assert fields["lastName"].required is False


def test_command_bus_json_is_traced_to_deserializer_fields(request_artifacts: tuple[Path, list]) -> None:
    database, endpoints = request_artifacts
    contracts = trace_request_contracts(endpoints, database)
    contract = next(item for item in contracts if item.endpoint_path == "/api/v2/commands")

    assert contract.status == "complete"
    assert contract.body_kind == "command_json"
    assert contract.schema_name == "command:createOfficeTransaction"
    fields = {field.name: field for field in contract.fields}
    assert fields["fromOfficeId"].type == "integer"
    assert fields["fromOfficeId"].required is True
    assert ("exclusive_minimum", 0) in {(rule.rule, rule.value) for rule in fields["fromOfficeId"].rules}
    assert fields["description"].type == "string"
    assert ("max_length", 100) in {(rule.rule, rule.value) for rule in fields["description"].rules}


def test_multipart_parameters_become_named_fields(request_artifacts: tuple[Path, list]) -> None:
    database, endpoints = request_artifacts
    contracts = trace_request_contracts(endpoints, database)
    contract = next(item for item in contracts if item.endpoint_path == "/api/v2/upload")

    assert contract.status == "complete"
    assert contract.body_kind == "multipart"
    fields = {field.name: field for field in contract.fields}
    assert fields["file"].type == "binary"
    assert fields["file"].required is True
    assert fields["name"].type == "String"
