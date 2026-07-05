from __future__ import annotations

import json

from mars_docagent.structured_output import (
    _contract_guide,
    parse_contract_json,
    request_contract_json,
)


def _plan() -> dict:
    return {"schema_version": "1.0", "iteration": 1, "investigations": []}


def _understanding(evidence_coverage: dict) -> dict:
    return {
        "schema_version": "1.0",
        "repository_kind": "application",
        "systems": [],
        "components": [],
        "public_surfaces": [],
        "functional_areas": [],
        "flows": [],
        "data_concepts": [],
        "external_dependencies": [],
        "open_questions": [],
        "evidence_coverage": evidence_coverage,
    }


def test_evidence_coverage_string_value_is_coerced_to_number() -> None:
    # Regression: the Analyst sometimes emits a descriptive string instead of a
    # number for a coverage entry; it must be healed, not fail the whole run.
    parsed = parse_contract_json(
        json.dumps(_understanding({"inv-explore-pom": "files_covered=1 (pom.xml)"})),
        "system_understanding",
    )
    assert parsed["evidence_coverage"]["inv-explore-pom"] == 1.0


def test_evidence_coverage_unparseable_value_is_dropped() -> None:
    parsed = parse_contract_json(
        json.dumps(_understanding({"inv-x": "no number here", "inv-y": 0.5})),
        "system_understanding",
    )
    assert "inv-x" not in parsed["evidence_coverage"]
    assert parsed["evidence_coverage"]["inv-y"] == 0.5


def test_contract_parser_unwraps_named_root() -> None:
    assert parse_contract_json(
        json.dumps({"investigation_plan": _plan()}),
        "investigation_plan",
    ) == _plan()


def test_contract_parser_unwraps_generic_root() -> None:
    assert parse_contract_json(
        json.dumps({"result": _plan()}),
        "investigation_plan",
    ) == _plan()


def test_schema_failure_reprompts_and_accepts_corrected_json() -> None:
    prompts: list[str] = []

    def call_llm(**kwargs):
        prompts.append(kwargs["user"])
        return '{"unexpected":true}' if len(prompts) == 1 else json.dumps(_plan())

    parsed = request_contract_json(
        call_llm,
        contract_name="investigation_plan",
        system="system",
        user="produce plan",
        model="test",
        temperature=0,
        max_tokens=100,
        timeout_seconds=10,
    )
    assert parsed == _plan()
    assert len(prompts) == 2
    assert "previous response did not match" in prompts[1]


def test_deterministic_metadata_is_filled_before_validation() -> None:
    parsed = parse_contract_json(
        '{"investigations":[]}',
        "investigation_plan",
        deterministic_defaults={"schema_version": "1.0", "iteration": 3},
    )
    assert parsed == {
        "schema_version": "1.0",
        "iteration": 3,
        "investigations": [],
    }


def test_model_cannot_override_deterministic_metadata() -> None:
    parsed = parse_contract_json(
        '{"schema_version":"1.0","iteration":1,"investigations":[]}',
        "investigation_plan",
        deterministic_defaults={"schema_version": "1.0", "iteration": 3},
    )
    assert parsed["iteration"] == 1


def test_investigation_target_alias_becomes_targets_list() -> None:
    parsed = parse_contract_json(
        json.dumps(
            {
                "investigations": [
                    {
                        "investigation_id": "inv-entrypoint",
                        "question": "Inspect the application entry point.",
                        "strategy": "inspect_files",
                        "target": "pom.xml",
                    }
                ]
            }
        ),
        "investigation_plan",
        deterministic_defaults={"schema_version": "1.0", "iteration": 1},
    )
    assert parsed["investigations"][0]["targets"] == ["pom.xml"]


def test_oversized_file_plan_is_coalesced_and_questions_are_filled() -> None:
    investigations = [
        {
            "investigation_id": f"inv-file-{index:02d}",
            "strategy": "inspect_files",
            "targets": [f"module-{index}/build.gradle"],
        }
        for index in range(21)
    ]

    parsed = parse_contract_json(
        json.dumps({"investigations": investigations}),
        "investigation_plan",
        deterministic_defaults={"schema_version": "1.0", "iteration": 1},
    )

    assert len(parsed["investigations"]) == 2
    assert len(parsed["investigations"][0]["targets"]) == 20
    assert len(parsed["investigations"][1]["targets"]) == 1
    assert all(item["question"] for item in parsed["investigations"])


def test_schema_retry_feedback_does_not_repeat_large_invalid_payload() -> None:
    prompts: list[str] = []
    oversized = {
        "investigations": [
            {
                "investigation_id": f"inv-{index}",
                "strategy": "inspect_files",
                "targets": [f"file-{index}.txt"],
                "unexpected": "x" * 1000,
            }
            for index in range(20)
        ]
    }

    def call_llm(**kwargs):
        prompts.append(kwargs["user"])
        return json.dumps(oversized) if len(prompts) == 1 else json.dumps(_plan())

    request_contract_json(
        call_llm,
        contract_name="investigation_plan",
        system="system",
        user="produce plan",
        model="test",
        temperature=0,
        max_tokens=100,
        timeout_seconds=10,
    )

    assert len(prompts[1]) < 5000


def test_system_understanding_guide_lists_categorized_claim_arrays() -> None:
    guide = _contract_guide("system_understanding")
    assert '"systems"' in guide
    assert '"components"' in guide
    assert '"functional_areas"' in guide
    assert '"claims"' not in guide
    assert '"claim_id"' in guide


def test_schema_guide_is_present_on_first_request() -> None:
    prompts: list[str] = []

    def call_llm(**kwargs):
        prompts.append(kwargs["user"])
        return json.dumps(_plan())

    request_contract_json(
        call_llm,
        contract_name="investigation_plan",
        system="system",
        user="produce plan",
        model="test",
        temperature=0,
        max_tokens=100,
        timeout_seconds=10,
    )

    assert "Required JSON structure for investigation_plan" in prompts[0]
    assert '"investigations"' in prompts[0]


def _units_with_duplicate_ids() -> dict:
    return {
        "schema_version": "1.0",
        "units": [
            {
                "unit_id": "unit-accounting",
                "name": "Accounting",
                "purpose": "Manage ledger entries.",
                "ready_endpoint_ids": ["2654abb8fb1c7151", "2654abb8fb1c7151", "abc123"],
                "partial_endpoint_ids": [],
                "components": ["LedgerService"],
                "flows": [],
                "schemas_used": [],
                "open_questions": [],
                "readiness": "ready",
                "evidence_claim_ids": ["claim-accounting"],
            },
            {
                "unit_id": "unit-loans",
                "name": "Loans",
                "purpose": "Manage loans.",
                "ready_endpoint_ids": ["abc123", "def456"],
                "partial_endpoint_ids": [],
                "components": ["LoanService"],
                "flows": [],
                "schemas_used": [],
                "open_questions": [],
                "readiness": "ready",
                "evidence_claim_ids": ["claim-loans"],
            },
        ],
    }


def test_documentation_units_dedupes_endpoint_ids_before_validation() -> None:
    # Regression (apache-fineract): the Analyst repeats endpoint ids inside one
    # unit and across units, which would otherwise fail the uniqueItems schema
    # check and abort the run. parse_contract_json must heal it, not raise.
    data = parse_contract_json(json.dumps(_units_with_duplicate_ids()), "documentation_units")

    assert data["units"][0]["ready_endpoint_ids"] == ["2654abb8fb1c7151", "abc123"]
    assert data["units"][1]["ready_endpoint_ids"] == ["def456"]  # abc123 kept by first unit
