from __future__ import annotations

from pathlib import Path

from mars_docagent.example_generator import generate_examples
from mars_docagent.example_validator import validate_examples
from mars_docagent.models import EndpointContract, SchemaDefinition, SchemaField


def _schemas():
    return {
        "OwnerFields": SchemaDefinition(
            name="OwnerFields",
            source_file="semantic_ir",
            source="openapi",
            fields=[
                SchemaField("firstName", "string", required=True, source="openapi", constraints="min_length=1; max_length=30"),
                SchemaField("status", "string", required=True, source="openapi", constraints="enum: ACTIVE, INACTIVE"),
            ],
        )
    }


def _contract():
    return EndpointContract(
        endpoint_id="abc123",
        method="POST",
        path="/api/owners",
        absolute_path="/api/owners",
        visibility="public",
        publish_status="ready",
        code_detected=True,
        runtime_exposed=True,
        openapi_verified=True,
        partner_supported=True,
        contract_complete=True,
        request_schema="OwnerFields",
        response_schema="OwnerFields",
        auth="openapi_security",
        status_codes=["201"],
        example_eligible=True,
    )


def test_example_uses_enum_first_value(tmp_path: Path):
    examples = generate_examples([_contract()], _schemas(), tmp_path)
    body = examples["abc123"]["request_body"]
    assert body["status"] == "ACTIVE"  # enum first value
    assert body["firstName"] == "string"


def test_generated_examples_validate_clean(tmp_path: Path):
    schemas = _schemas()
    examples = generate_examples([_contract()], schemas, tmp_path)
    report = validate_examples(examples, {"abc123": "OwnerFields"}, {"abc123": "OwnerFields"}, schemas)
    assert report["total"] == 1
    assert report["valid"] == 1
    assert report["invalid"] == {}


def test_validator_flags_bad_enum(tmp_path: Path):
    schemas = _schemas()
    bad = {"x": {"request_body": {"firstName": "y", "status": "WRONG"}}}
    report = validate_examples(bad, {"x": "OwnerFields"}, {"x": None}, schemas)
    assert "x" in report["invalid"]
