from __future__ import annotations

import json
from pathlib import Path

from mars_docagent.delivery import assemble_integration_guide, validate_final_document
from mars_docagent.models import Endpoint, EndpointContract, SchemaDefinition, SchemaField
from mars_docagent.publication_gate import build_contract_matrix


def test_strict_gate_rejects_malformed_and_source_mismatched_paths(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    source = repo / "src" / "ItemsResource.java"
    source.parent.mkdir(parents=True)
    source.write_text(
        """
@Path("/v1/items")
class ItemsResource {
    @POST
    @ApiResponse(responseCode = "200")
    public String create(String body) {
        context.authenticatedUser().validateHasPermissionTo("CREATE");
        return body;
    }
}
""",
        encoding="utf-8",
    )
    endpoints = [
        Endpoint(
            method="GET",
            path="/v1/jobs/{",
            source="java",
            source_file="src/ItemsResource.java",
            line=4,
            response_schema="String",
            status_codes=["200"],
        ),
        Endpoint(
            method="POST",
            path="/v1/items/itemId",
            source="java",
            source_file="src/ItemsResource.java",
            line=4,
            request_schema="String",
            response_schema="String",
            status_codes=["200"],
        ),
    ]

    contracts = build_contract_matrix(endpoints, tmp_path / "run", schemas={}, repo_root=repo)

    assert contracts[0].publish_status != "ready"
    assert "malformed_path" in contracts[0].missing
    assert contracts[1].publish_status != "ready"
    assert "source_path_mismatch" in contracts[1].missing


def test_java_schema_is_fallback_and_does_not_generate_public_example(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    source = repo / "Api.java"
    source.parent.mkdir()
    source.write_text(
        """
@Path("/v1/items")
class Api {
    @GET
    @ApiResponse(responseCode = "200")
    public ItemData get() {
        context.authenticatedUser().validateHasReadPermission("ITEM");
        return null;
    }
}
""",
        encoding="utf-8",
    )
    schema = SchemaDefinition("ItemData", "ItemData.java", "java", [SchemaField("id", "Long")])
    endpoint = Endpoint(
        method="GET",
        path="/v1/items",
        source="java",
        source_file="Api.java",
        line=4,
        response_schema="ItemData",
        status_codes=["200"],
    )

    contract = build_contract_matrix([endpoint], tmp_path / "run", schemas={"ItemData": schema}, repo_root=repo)[0]

    assert contract.publish_status == "ready"
    assert contract.auth == "permission_protected"
    assert contract.response_schema_evidence == "java_fallback"
    assert contract.example_eligible is False


def test_final_guide_uses_validated_sections_and_removes_unsupported_auth(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    (run_dir / "llm_traces").mkdir(parents=True)
    (run_dir / "context_packs").mkdir()
    (run_dir / "public_docs" / "sections").mkdir(parents=True)
    (run_dir / "metadata.json").write_text(json.dumps({"repo_name": "sample"}), encoding="utf-8")
    contract = EndpointContract(
        endpoint_id="0123456789abcdef",
        method="GET",
        path="/v1/items",
        absolute_path="/v1/items",
        visibility="public",
        publish_status="ready",
        code_detected=True,
        runtime_exposed=True,
        openapi_verified=False,
        partner_supported=True,
        contract_complete=True,
        response_schema="ItemData",
        auth="permission_protected",
        status_codes=["200"],
        auth_evidence="permission_check",
        status_evidence="java_annotation",
        response_schema_evidence="java_fallback",
    )
    pack = {"slice_id": "items", "endpoints_ready": [contract.to_dict()]}
    (run_dir / "context_packs" / "items.json").write_text(json.dumps(pack), encoding="utf-8")
    (run_dir / "llm_traces" / "items.json").write_text(json.dumps({"status": "completed"}), encoding="utf-8")
    (run_dir / "public_docs" / "sections" / "items.md").write_text(
        """# Items API

## Scope
Use this domain to retrieve externally visible item records.

## Authentication
Use Authorization: Bearer <token>.

## Endpoints
GET /v1/items

Endpoint ID: `0123456789abcdef`

HTTP status: 200

## Examples
```bash
curl -H "Authorization: Bearer <token>" /v1/items
```
""",
        encoding="utf-8",
    )
    schemas = {"ItemData": SchemaDefinition("ItemData", "ItemData.java", "java", [SchemaField("id", "Long")])}

    report = assemble_integration_guide(run_dir, [contract], schemas)
    guide = (run_dir / "public_docs" / "integration-guide.md").read_text(encoding="utf-8")

    assert report["ok"] is True
    assert "Bearer" not in guide
    # The LLM's unverified bash/curl example is still sanitized out; the only code
    # fences now are the deterministic mermaid flow diagrams.
    assert "```bash" not in guide
    assert "Use this domain to retrieve externally visible item records." in guide
    assert "DTO de Java" in guide
    assert "`0123456789abcdef`" in guide


def test_final_document_rejects_tampered_contract_row() -> None:
    contract = EndpointContract(
        endpoint_id="0123456789abcdef",
        method="GET",
        path="/v1/items",
        absolute_path="/v1/items",
        visibility="public",
        publish_status="ready",
        code_detected=True,
        runtime_exposed=True,
        openapi_verified=False,
        partner_supported=True,
        contract_complete=True,
        response_schema="ItemData",
        status_codes=["200"],
        auth_evidence="permission_check",
    )
    content = (
        "| Method | Path | Authentication evidence | Request | Response | Status | Errors | Endpoint ID |\n"
        "| --- | --- | --- | --- | --- | --- | --- | --- |\n"
        "| `GET` | `/v1/items` | unknown | none | ItemData | 201 | - | `0123456789abcdef` |\n"
    )

    report = validate_final_document(content, [contract])

    assert report["ok"] is False
    assert {item["type"] for item in report["errors"]} >= {"auth_mismatch", "status_mismatch"}


def test_final_document_accepts_aip_custom_method_endpoint() -> None:
    # AIP-style custom methods carry a ':action' suffix; the endpoint extractor
    # must match the whole path against the contract, not truncate at the colon.
    contract = EndpointContract(
        endpoint_id="280ecc093578dc63",
        method="PUT",
        path="/v1/payments/qr-previews/{client_trx_id}:informAmount",
        absolute_path="/v1/payments/qr-previews/{client_trx_id}:informAmount",
        visibility="public",
        publish_status="ready",
        code_detected=True,
        runtime_exposed=True,
        openapi_verified=False,
        partner_supported=True,
        contract_complete=True,
        status_codes=["200"],
        auth_evidence="semantic_security",
    )
    content = (
        "Inform the amount via `PUT /v1/payments/qr-previews/{client_trx_id}:informAmount`.\n"
    )

    report = validate_final_document(content, [contract])

    assert "unknown_endpoint" not in {item["type"] for item in report["errors"]}


def test_final_document_ignores_its_own_draft_banner() -> None:
    # A saved draft prepends a banner quoting prior validation errors. Re-scanning
    # that banner must not re-fail the document on its own embedded report.
    contract = EndpointContract(
        endpoint_id="280ecc093578dc63",
        method="PUT",
        path="/v1/payments/qr-previews/{client_trx_id}:informAmount",
        absolute_path="/v1/payments/qr-previews/{client_trx_id}:informAmount",
        visibility="public",
        publish_status="ready",
        code_detected=True,
        runtime_exposed=True,
        openapi_verified=False,
        partner_supported=True,
        contract_complete=True,
        status_codes=["200"],
        auth_evidence="semantic_security",
    )
    content = (
        "> Draft validation found issues:\n"
        "> - Line 91: unknown_endpoint — PUT /v1/payments/qr-previews/{client_trx_id}\n"
        "\n"
        "Inform the amount via `PUT /v1/payments/qr-previews/{client_trx_id}:informAmount`.\n"
    )

    report = validate_final_document(content, [contract])

    # The banner's truncated path must not be re-flagged as an unknown endpoint.
    unknown = [e for e in report["errors"] if e["type"] == "unknown_endpoint"]
    assert unknown == [], unknown


def test_final_document_rejects_unknown_contract_and_auth_claims() -> None:
    contract = EndpointContract(
        endpoint_id="0123456789abcdef",
        method="GET",
        path="/v1/items",
        absolute_path="/v1/items",
        visibility="public",
        publish_status="ready",
        code_detected=True,
        runtime_exposed=True,
        openapi_verified=False,
        partner_supported=True,
        contract_complete=True,
        status_codes=["200"],
    )

    report = validate_final_document(
        "GET /v1/items/{\n\n`0123456789abcdef`\n\nAuthenticate with oauth2 against {{base_url}}\n",
        [contract],
    )

    assert report["ok"] is False
    assert {item["type"] for item in report["errors"]} >= {"malformed_path", "unsupported_auth_claim", "unresolved_placeholder"}


def test_final_document_allows_bearer_token_notation() -> None:
    # `Bearer <token>` is idiomatic understanding prose for an Authorization
    # header , not an unsupported auth claim or unresolved placeholder.
    contract = EndpointContract(
        endpoint_id="0123456789abcdef",
        method="GET",
        path="/v1/items",
        absolute_path="/v1/items",
        visibility="public",
        publish_status="ready",
        code_detected=True,
        runtime_exposed=True,
        openapi_verified=False,
        partner_supported=True,
        contract_complete=True,
        status_codes=["200"],
        auth_evidence="permission_check",
    )

    report = validate_final_document(
        "Include the token in the `Authorization` header as `Bearer <token>`.\n",
        [contract],
    )

    error_types = {item["type"] for item in report["errors"]}
    assert "unsupported_auth_claim" not in error_types
    assert "unresolved_placeholder" not in error_types


def test_contract_drift_removes_only_affected_endpoint_and_keeps_safe_section(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    (run_dir / "llm_traces").mkdir(parents=True)
    (run_dir / "context_packs").mkdir()
    (run_dir / "public_docs" / "sections").mkdir(parents=True)
    (run_dir / "metadata.json").write_text(json.dumps({"repo_name": "sample"}), encoding="utf-8")
    ready = EndpointContract(
        endpoint_id="0123456789abcdef",
        method="GET",
        path="/v1/items",
        absolute_path="/v1/items",
        visibility="public",
        publish_status="ready",
        code_detected=True,
        runtime_exposed=True,
        openapi_verified=False,
        partner_supported=True,
        contract_complete=True,
        response_schema="String",
        auth="permission_protected",
        status_codes=["200"],
        auth_evidence="permission_check",
        status_evidence="java_annotation",
        response_schema_evidence="builtin",
    )
    partial = EndpointContract(
        endpoint_id="fedcba9876543210",
        method="POST",
        path="/v1/items",
        absolute_path="/v1/items",
        visibility="public",
        publish_status="partial",
        code_detected=True,
        runtime_exposed=True,
        openapi_verified=False,
        partner_supported=True,
        contract_complete=False,
        missing=["request_schema"],
        response_schema="String",
        auth="permission_protected",
        status_codes=["200"],
        auth_evidence="permission_check",
        status_evidence="java_annotation",
        response_schema_evidence="builtin",
    )
    (run_dir / "context_packs" / "items.json").write_text(
        json.dumps({"slice_id": "items", "endpoints_ready": [ready.to_dict(), partial.to_dict()]}),
        encoding="utf-8",
    )
    (run_dir / "llm_traces" / "items.json").write_text(json.dumps({"status": "completed"}), encoding="utf-8")
    (run_dir / "public_docs" / "sections" / "items.md").write_text(
        "# Items\n\n## Scope\nThis area exposes externally visible item retrieval.\n\n"
        "## Endpoints\nGET /v1/items\nPOST /v1/items\n",
        encoding="utf-8",
    )

    report = assemble_integration_guide(run_dir, [ready, partial], {})
    guide = (run_dir / "public_docs" / "integration-guide.md").read_text(encoding="utf-8")

    assert report["included_sections"] == ["items"]
    assert report["document_status"] == "PARTIAL"
    assert report["download_allowed"] is True
    assert "This area exposes externally visible item retrieval." in guide
    assert "| `GET` | `/v1/items`" in guide
    assert "| `POST` | `/v1/items`" not in guide
    assert "`POST /v1/items`: falta request_schema." in guide


def test_internal_only_exclusions_do_not_downgrade_document(tmp_path: Path) -> None:
    # All public endpoints are ready; the only non-ready contracts are
    # internal_only (test/infra), which are out of public scope by design.
    # The document must be COMPLETE — not PARTIAL — so it agrees with the
    # public_endpoint_coverage gate (100% of the public surface covered).
    run_dir = tmp_path / "run"
    (run_dir / "llm_traces").mkdir(parents=True)
    (run_dir / "context_packs").mkdir()
    (run_dir / "public_docs" / "sections").mkdir(parents=True)
    (run_dir / "metadata.json").write_text(json.dumps({"repo_name": "sample"}), encoding="utf-8")
    ready = EndpointContract(
        endpoint_id="0123456789abcdef",
        method="GET",
        path="/v1/items",
        absolute_path="/v1/items",
        visibility="public",
        publish_status="ready",
        code_detected=True,
        runtime_exposed=True,
        openapi_verified=False,
        partner_supported=True,
        contract_complete=True,
        response_schema="String",
        auth="permission_protected",
        status_codes=["200"],
        auth_evidence="permission_check",
        status_evidence="java_annotation",
        response_schema_evidence="builtin",
    )
    test_endpoint = EndpointContract(
        endpoint_id="fedcba9876543210",
        method="GET",
        path="/test/bad-credentials",
        absolute_path="/test/bad-credentials",
        visibility="test",
        publish_status="internal_only",
        code_detected=True,
        runtime_exposed=False,
        openapi_verified=False,
        partner_supported=False,
        contract_complete=False,
        missing=["absolute_public_path"],
    )
    (run_dir / "context_packs" / "items.json").write_text(
        json.dumps({"slice_id": "items", "endpoints_ready": [ready.to_dict()]}),
        encoding="utf-8",
    )
    (run_dir / "llm_traces" / "items.json").write_text(json.dumps({"status": "completed"}), encoding="utf-8")
    (run_dir / "public_docs" / "sections" / "items.md").write_text(
        "# Items\n\n## Scope\nThis area exposes externally visible item retrieval.\n\n"
        "## Endpoints\nGET /v1/items\n",
        encoding="utf-8",
    )

    report = assemble_integration_guide(run_dir, [ready, test_endpoint], {})

    assert report["document_status"] == "COMPLETE"
    assert report["download_allowed"] is True
    assert report["published_endpoints"] == 1


def test_generated_examples_are_rendered_with_provenance_label(tmp_path: Path) -> None:
    # examples.json (deterministically generated) must now be rendered into the
    # guide as curl/request/response blocks, labeled by provenance, and must NOT
    # trip the final-document gate that previously blocked all code blocks.
    run_dir = tmp_path / "run"
    (run_dir / "llm_traces").mkdir(parents=True)
    (run_dir / "context_packs").mkdir()
    (run_dir / "public_docs" / "sections").mkdir(parents=True)
    (run_dir / "metadata.json").write_text(json.dumps({"repo_name": "sample"}), encoding="utf-8")
    ready = EndpointContract(
        endpoint_id="0123456789abcdef",
        method="POST",
        path="/v1/items",
        absolute_path="/v1/items",
        visibility="public",
        publish_status="ready",
        code_detected=True,
        runtime_exposed=True,
        openapi_verified=False,
        partner_supported=True,
        contract_complete=True,
        request_schema="ItemRequest",
        response_schema="ItemResponse",
        status_codes=["201"],
        auth="permission_protected",
        auth_evidence="permission_check",
        status_evidence="java_annotation",
        request_schema_evidence="builtin",
        response_schema_evidence="builtin",
    )
    (run_dir / "context_packs" / "items.json").write_text(
        json.dumps({"slice_id": "items", "endpoints_ready": [ready.to_dict()]}),
        encoding="utf-8",
    )
    (run_dir / "llm_traces" / "items.json").write_text(json.dumps({"status": "completed"}), encoding="utf-8")
    (run_dir / "public_docs" / "sections" / "items.md").write_text(
        "# Items\n\n## Scope\nExternally visible item creation.\n\n## Endpoints\nPOST /v1/items\n",
        encoding="utf-8",
    )
    (run_dir / "examples.json").write_text(
        json.dumps(
            {
                "examples": {
                    "0123456789abcdef": {
                        "method": "POST",
                        "path": "/v1/items",
                        "source": "schema_derived",
                        "curl": 'curl -X POST "$BASE_URL/v1/items" -d \'{"name": "string"}\'',
                        "request_body": {"name": "string"},
                        "response_body": {"id": "string"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    report = assemble_integration_guide(run_dir, [ready], {})
    guide = (run_dir / "public_docs" / "integration-guide.md").read_text(encoding="utf-8")

    assert report["document_status"] == "COMPLETE"
    assert report["download_allowed"] is True
    assert "Ejemplo sintético derivado de la forma del esquema extraído" in guide
    assert "```bash" in guide and "```json" in guide
    assert "**Cuerpo de la solicitud**" in guide and "**Cuerpo de la respuesta**" in guide
