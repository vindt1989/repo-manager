from __future__ import annotations

from pathlib import Path

import pytest

from mars_docagent.frameworks import (
    JaxRsFrameworkAdapter,
    OpenApiFrameworkAdapter,
    SpringFrameworkAdapter,
)
from mars_docagent.security_model import trace_security_contracts
from mars_docagent.semantic_frontend import SemanticFrontendConfig, run_java_semantic_frontend


PROJECT_ROOT = Path(__file__).parents[2]
SECURITY_REPO = Path(__file__).parent / "fixtures" / "java" / "security"
OPENAPI_REPO = PROJECT_ROOT / "tests" / "fixtures" / "java-api"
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
def security_artifacts(tmp_path_factory: pytest.TempPathFactory):
    if not JAVA_EXECUTABLE.is_file():
        pytest.skip("Java semantic frontend has not been built")
    output = tmp_path_factory.mktemp("security-semantic")
    result = run_java_semantic_frontend(
        SECURITY_REPO,
        output,
        config=SemanticFrontendConfig(executable=JAVA_EXECUTABLE, timeout_seconds=60),
    )
    endpoints = [
        *SpringFrameworkAdapter().extract_endpoints(result.database_path),
        *JaxRsFrameworkAdapter().extract_endpoints(result.database_path),
    ]
    contracts = trace_security_contracts(endpoints, result.database_path)
    return {contract.endpoint_path + " " + contract.endpoint_method: contract for contract in contracts}


def test_permit_all_path_matcher_marks_endpoint_public(security_artifacts) -> None:
    contract = security_artifacts["/api/public/info GET"]
    assert contract.public is True
    assert contract.authenticated is False
    assert contract.authentication_mechanism == "none"
    assert contract.authorization.kind == "none"


def test_default_rule_requires_authentication_with_basic_mechanism(security_artifacts) -> None:
    contract = security_artifacts["/api/accounts/{id} GET"]
    assert contract.authenticated is True
    assert contract.public is False
    assert contract.authentication_mechanism == "basic"
    assert contract.authorization.kind == "authenticated_only"
    assert "X-Tenant-Id" in contract.required_headers


def test_pre_authorize_authority_yields_permission(security_artifacts) -> None:
    contract = security_artifacts["/api/accounts POST"]
    assert contract.authenticated is True
    assert contract.authorization.kind == "permission"
    assert contract.authorization.values == ("CREATE_ACCOUNT",)


def test_admin_matcher_yields_role(security_artifacts) -> None:
    contract = security_artifacts["/api/admin/accounts/{id} DELETE"]
    assert contract.authenticated is True
    assert contract.authorization.kind == "role"
    assert contract.authorization.values == ("ADMIN",)


def test_jaxrs_class_roles_allowed_applies_to_methods(security_artifacts) -> None:
    contract = security_artifacts["/reports/all GET"]
    assert contract.authenticated is True
    assert contract.authorization.kind == "role"
    assert contract.authorization.values == ("REPORT_VIEWER",)


def test_method_permit_all_overrides_class_roles(security_artifacts) -> None:
    contract = security_artifacts["/reports/ping GET"]
    assert contract.public is True
    assert contract.authorization.kind == "none"


def test_every_endpoint_has_a_requirement_determination(security_artifacts) -> None:
    assert security_artifacts, "expected endpoints to be extracted"
    resolved = [c for c in security_artifacts.values() if c.status != "unknown"]
    assert len(resolved) == len(security_artifacts)


def test_security_contracts_match_v24_schema(security_artifacts) -> None:
    import json

    from mars_docagent.contracts import validate_contract

    for contract in security_artifacts.values():
        validate_contract("security_contract_v24", json.loads(json.dumps(contract.to_dict())))


def test_conditional_oauth_does_not_override_unconditional_basic() -> None:
    from mars_docagent.security_adapters.spring import pick_primary_mechanism

    call_basic = {"source_file": "Sec.java", "start_line": 10, "call_name": "httpBasic"}
    call_oauth = {"source_file": "Oauth.java", "start_line": 20, "call_name": "oauth2ResourceServer"}
    primary, supported, evidence = pick_primary_mechanism(
        [("basic", call_basic, False), ("bearer", call_oauth, True)]
    )
    assert primary == "basic"
    assert supported == ("basic", "bearer")
    assert evidence == "Sec.java:10:httpBasic"


def test_two_conditional_mechanisms_prefer_basic_as_primary() -> None:
    from mars_docagent.security_adapters.spring import pick_primary_mechanism

    primary, supported, _ = pick_primary_mechanism(
        [
            ("bearer", {"source_file": "a", "start_line": 1, "call_name": "jwt"}, True),
            ("basic", {"source_file": "b", "start_line": 2, "call_name": "httpBasic"}, True),
        ]
    )
    assert primary == "basic"
    assert set(supported) == {"basic", "bearer"}


def test_no_bearer_claim_without_observed_config() -> None:
    from mars_docagent.security_adapters.spring import pick_primary_mechanism

    primary, supported, evidence = pick_primary_mechanism([])
    assert primary is None
    assert supported == ()
    assert evidence is None


def test_openapi_bearer_scheme_and_required_header() -> None:
    if not JAVA_EXECUTABLE.is_file():
        pytest.skip("Java semantic frontend has not been built")
    import tempfile

    output = Path(tempfile.mkdtemp())
    result = run_java_semantic_frontend(
        OPENAPI_REPO,
        output,
        config=SemanticFrontendConfig(executable=JAVA_EXECUTABLE, timeout_seconds=60),
    )
    endpoints = OpenApiFrameworkAdapter(OPENAPI_REPO).extract_endpoints(result.database_path)
    contracts = trace_security_contracts(endpoints, result.database_path, repo_path=OPENAPI_REPO)
    contract = next(item for item in contracts if item.endpoint_path == "/v1/owners")

    assert contract.authenticated is True
    assert contract.authentication_mechanism == "bearer"
    assert "X-Tenant-ID" in contract.required_headers
