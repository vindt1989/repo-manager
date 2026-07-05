from __future__ import annotations

from pathlib import Path

import pytest

from mars_docagent.error_tracer import compute_error_coverage, trace_error_contracts
from mars_docagent.exception_mapper import ExceptionCatalog, load_type_relations
from mars_docagent.frameworks import SpringFrameworkAdapter
from mars_docagent.request_tracer import RequestSemanticIndex
from mars_docagent.security_model import trace_security_contracts
from mars_docagent.semantic_frontend import SemanticFrontendConfig, run_java_semantic_frontend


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
def error_artifacts(tmp_path_factory: pytest.TempPathFactory):
    if not JAVA_EXECUTABLE.is_file():
        pytest.skip("Java semantic frontend has not been built")
    output = tmp_path_factory.mktemp("errors-semantic")
    result = run_java_semantic_frontend(
        ERRORS_REPO,
        output,
        config=SemanticFrontendConfig(executable=JAVA_EXECUTABLE, timeout_seconds=60),
    )
    endpoints = SpringFrameworkAdapter().extract_endpoints(result.database_path)
    contracts = trace_error_contracts(endpoints, result.database_path)
    return {
        "db": result.database_path,
        "endpoints": endpoints,
        "by_path": {f"{c.endpoint_method} {c.endpoint_path}": c for c in contracts},
        "contracts": contracts,
    }


def test_catalog_resolves_response_status_exception(error_artifacts) -> None:
    index = RequestSemanticIndex(error_artifacts["db"])
    catalog = ExceptionCatalog(index, load_type_relations(error_artifacts["db"]))
    info = catalog.resolve("example.ItemNotFoundException")
    assert info is not None
    assert info.http_status == 404
    assert info.category == "not_found"
    assert info.status_source == "response_status"


def test_catalog_resolves_exception_mapper_status_and_payload(error_artifacts) -> None:
    index = RequestSemanticIndex(error_artifacts["db"])
    catalog = ExceptionCatalog(index, load_type_relations(error_artifacts["db"]))
    info = catalog.resolve("example.DuplicateItemException")
    assert info is not None
    assert info.http_status == 409
    assert info.category == "conflict"
    assert info.response_schema == "ApiError"
    assert info.status_source == "exception_mapper"


def test_catalog_resolves_exception_handler_advice(error_artifacts) -> None:
    index = RequestSemanticIndex(error_artifacts["db"])
    catalog = ExceptionCatalog(index, load_type_relations(error_artifacts["db"]))
    info = catalog.resolve("example.ItemValidationException")
    assert info is not None
    assert info.http_status == 400
    assert info.category == "validation"


def test_get_endpoint_reaches_not_found_via_service(error_artifacts) -> None:
    contract = error_artifacts["by_path"]["GET /api/items/{id}"]
    categories = {e.category: e for e in contract.errors}
    assert "not_found" in categories
    assert categories["not_found"].http_status == 404
    assert contract.success_status == "200"


def test_post_endpoint_reaches_conflict_and_validation(error_artifacts) -> None:
    contract = error_artifacts["by_path"]["POST /api/items"]
    categories = {e.category for e in contract.errors}
    assert "conflict" in categories
    assert "validation" in categories
    assert contract.success_status == "201"


def test_functional_error_coverage_on_fixture(error_artifacts) -> None:
    coverage = compute_error_coverage(error_artifacts["contracts"])
    assert coverage["success_status_coverage"] == 1.0
    assert coverage["functional_error_coverage"] == 1.0


def test_error_contracts_match_v24_schema(error_artifacts) -> None:
    import json

    from mars_docagent.contracts import validate_contract

    for contract in error_artifacts["contracts"]:
        validate_contract("error_contract_v24", json.loads(json.dumps(contract.to_dict())))


def test_security_errors_attached_when_authenticated(error_artifacts) -> None:
    endpoints = error_artifacts["endpoints"]
    security = {
        (c.endpoint_method, c.endpoint_path): c
        for c in trace_security_contracts(endpoints, error_artifacts["db"])
    }
    # Inject a synthetic authenticated requirement to confirm 401/403 derivation.
    from mars_docagent.security_model import Authorization, SecurityContract

    fake = {
        (e.method, e.absolute_path): SecurityContract(
            e.method,
            e.absolute_path,
            e.runtime_handler_symbol,
            "basic",
            ("basic",),
            True,
            False,
            Authorization("role", ("ADMIN",)),
            (),
            "observed",
            ("evidence:1",),
        )
        for e in endpoints
    }
    contracts = trace_error_contracts(endpoints, error_artifacts["db"], security_contracts=fake)
    for contract in contracts:
        statuses = {e.http_status for e in contract.security_errors}
        assert 401 in statuses
        assert 403 in statuses
    coverage = compute_error_coverage(contracts, security_contracts=fake)
    assert coverage["security_error_coverage"] == 1.0
