from __future__ import annotations

import json
from pathlib import Path

from mars_docagent.api_extractor import extract_api_inventory
from mars_docagent.delivery import _sanitize_section
from mars_docagent.functional_pipeline import reconcile_functional_units
from mars_docagent.functional_slicing import build_unit_context_pack
from mars_docagent.explorer import run_explorer_investigation_plan
from mars_docagent.llm_writer import _reconcile_reviewer_authority
from mars_docagent.models import SchemaDefinition
from mars_docagent.pipeline_v22 import (
    _baseline_understanding,
    _find_tests,
    _inspect_files,
    _inspect_module_boundaries,
)
from mars_docagent.publication_gate import build_contract_matrix
from mars_docagent.quality_gate import evaluate_critical_quality
from mars_docagent.understanding import get_factual_claims


def test_investigation_executors_return_evidence(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "build.gradle").write_text("plugins { id 'java' }\n", encoding="utf-8")
    run = tmp_path / "run"
    run.mkdir()
    (run / "repo_index.json").write_text(
        json.dumps(
            {
                "files": [
                    {
                        "path": "build.gradle",
                        "module": "root",
                        "language": "gradle",
                        "manifest": "build.gradle",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (run / "module_summary.json").write_text(
        json.dumps({"modules": {"root": {"files": 1, "languages": {"gradle": 1}}}}),
        encoding="utf-8",
    )
    (run / "endpoint_dependency_map.json").write_text(
        json.dumps(
            {
                "endpoints": {
                    "GET /v1/items": {
                        "source_file": "root/Items.java",
                        "schemas": ["Item"],
                        "tests": ["root/ItemsTest.java"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (run / "test_evidence.json").write_text(
        json.dumps(
            {
                "endpoints": [
                    {
                        "method": "GET",
                        "path": "/v1/items",
                        "files": ["root/ItemsTest.java"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    file_result = _inspect_files(
        {"repo_path": str(repo), "run_dir": str(run)},
        {"investigation_id": "inv-file", "targets": ["build.gradle"]},
    )
    module_result = _inspect_module_boundaries(run, ["root"])
    test_result = _find_tests(
        run,
        {"investigation_id": "inv-tests", "targets": ["ItemsTest"]},
    )

    assert file_result["found"] == 1
    assert module_result["modules"]["root"]["endpoint_count"] == 1
    assert test_result["match_count"] == 1


def test_baseline_understanding_contains_factual_claims(tmp_path: Path) -> None:
    (tmp_path / "repo_fingerprint.json").write_text(
        json.dumps(
            {
                "repository": {"name": "sample"},
                "modules": ["api", "core"],
                "frameworks": ["jvm"],
                "public_surfaces": [
                    {"kind": "rest_api", "count": 3, "artifact": "api_inventory.json"}
                ],
            }
        ),
        encoding="utf-8",
    )

    understanding = _baseline_understanding(tmp_path)

    assert understanding["repository_kind"] == "application"
    assert len(get_factual_claims(understanding)) >= 4


def test_hybrid_slicing_fills_all_missing_ready_endpoints(tmp_path: Path) -> None:
    (tmp_path / "documentation_slices.json").write_text(
        json.dumps(
            {
                "slices": [
                    {
                        "slice_id": "items",
                        "domain": "items",
                        "objective": "Manage items.",
                        "endpoint_ids": ["ep-1", "ep-2"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "system_understanding.json").write_text(
        json.dumps(
            {
                "systems": [
                    {
                        "claim_id": "claim-system",
                        "status": "observed",
                        "name": "System",
                        "statement": "System exists.",
                        "confidence": 1.0,
                        "evidence": ["repo_fingerprint.json"],
                    }
                ],
                "components": [],
                "public_surfaces": [],
                "functional_areas": [],
                "flows": [],
                "data_concepts": [],
                "external_dependencies": [],
            }
        ),
        encoding="utf-8",
    )
    contracts = [
        {
            "endpoint_id": endpoint_id,
            "publish_status": "ready",
            "source_file": "items/Items.java",
            "request_schema": None,
            "response_schema": "Item",
        }
        for endpoint_id in ("ep-1", "ep-2")
    ]
    proposed = {
        "schema_version": "1.0",
        "units": [
            {
                "unit_id": "unit-items",
                "name": "Items",
                "purpose": "Manage items.",
                "ready_endpoint_ids": ["ep-1"],
                "partial_endpoint_ids": [],
                "components": ["items"],
                "flows": [],
                "schemas_used": ["Item"],
                "open_questions": [],
                "readiness": "ready",
                "evidence_claim_ids": ["claim-system"],
            }
        ],
    }

    reconciled = reconcile_functional_units(tmp_path, proposed, contracts)
    assigned = {
        endpoint_id
        for unit in reconciled["units"]
        for endpoint_id in unit["ready_endpoint_ids"]
    }

    assert assigned == {"ep-1", "ep-2"}


def test_generic_response_schema_resolves_inner_schema() -> None:
    pack = build_unit_context_pack(
        {
            "unit_id": "unit-surveys",
            "purpose": "Read surveys.",
            "ready_endpoint_ids": ["ep-1"],
            "partial_endpoint_ids": [],
            "schemas_used": [],
        },
        {
            "ep-1": {
                "endpoint_id": "ep-1",
                "response_schema": "List<ScorecardData>",
            }
        },
        {"ScorecardData": {"name": "ScorecardData", "fields": []}},
    )

    assert "ScorecardData" in pack["schemas"]


def test_contractual_reviewer_issue_cannot_override_python_validation() -> None:
    report = _reconcile_reviewer_authority(
        {
            "coherence_ok": False,
            "utility_score": 8,
            "retry_needed": True,
            "issues": [
                {
                    "category": "contractual",
                    "severity": "error",
                    "message": "Reviewer disagrees with response schema.",
                }
            ],
        },
        deterministic_validation={"ok": True, "errors": []},
        utility_threshold=6,
    )

    assert report["coherence_ok"] is True
    assert report["retry_needed"] is False
    assert report["issues"][0]["severity"] == "warning"


def test_contractual_only_reviewer_score_cannot_force_retry() -> None:
    report = _reconcile_reviewer_authority(
        {
            "coherence_ok": True,
            "utility_score": 5,
            "retry_needed": True,
            "issues": [
                {
                    "category": "contractual",
                    "severity": "error",
                    "message": "Reviewer claims identical values differ.",
                }
            ],
        },
        deterministic_validation={"ok": True, "errors": []},
        utility_threshold=6,
    )

    assert report["utility_score"] == 6
    assert report["retry_needed"] is False


def test_java_multiline_annotations_preserve_contract_evidence(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    source = repo / "src/main/java/example/ItemsResource.java"
    source.parent.mkdir(parents=True)
    source.write_text(
        """
@Path("/v1/items")
public class ItemsResource {
    @POST
    @Path("{id}")
    @Consumes(MediaType.APPLICATION_JSON)
    @RequestBody(content = @Content(schema = @Schema(implementation = ItemRequest.class)))
    @ApiResponse(
        responseCode = "201",
        content = @Content(schema = @Schema(implementation = ItemResponse.class)))
    public ItemResponse create(
            @PathParam("id") Long id,
            @Parameter(hidden = true) ItemRequest request) {
        context.authenticatedUser().validateHasPermissionTo("CREATE_ITEM");
        return service.create(request);
    }
}
""",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    endpoints = extract_api_inventory(
        repo,
        ["src/main/java/example/ItemsResource.java"],
        out,
    )
    endpoint = endpoints[0]
    assert endpoint.path == "/v1/items/{id}"
    assert endpoint.request_schema == "ItemRequest"
    assert endpoint.response_schema == "ItemResponse"
    assert endpoint.status_codes == ["201"]

    schemas = {
        "ItemRequest": SchemaDefinition("ItemRequest", "ItemRequest.java", "java", []),
        "ItemResponse": SchemaDefinition("ItemResponse", "ItemResponse.java", "java", []),
    }
    contract = build_contract_matrix(
        endpoints,
        out,
        schemas=schemas,
        repo_root=repo,
    )[0]
    assert contract.auth_evidence == "permission_check"
    assert contract.status_evidence == "java_annotation"
    assert "source_path_mismatch" not in contract.missing


def test_critical_quality_profile_enforces_ninety_percent(tmp_path: Path) -> None:
    contracts = [
        {
            "endpoint_id": f"ep-{index}",
            "visibility": "public",
            "publish_status": "ready" if index < 9 else "partial",
            "status_codes": ["200", "400"] if index < 9 else [],
            "error_status_codes": ["400"] if index < 9 else [],
            "status_evidence": "java_annotation",
            "auth_evidence": "permission_check",
            "request_schema_evidence": "java_fallback",
            "response_schema_evidence": "java_fallback",
        }
        for index in range(10)
    ]
    (tmp_path / "contract_snapshot.json").write_text(
        json.dumps({"contracts": contracts}),
        encoding="utf-8",
    )
    (tmp_path / "system_understanding.json").write_text(
        json.dumps(
            {
                "components": [
                    {
                        "claim_id": "claim-api",
                        "status": "observed",
                        "evidence": ["api_inventory.json"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    report = evaluate_critical_quality(tmp_path)

    assert report["ok"] is True
    assert report["gates"]["public_endpoint_coverage"]["actual"] == 0.9
    assert report["gates"]["success_and_error_coverage"]["actual"] == 0.9
    assert report["gates"]["contractual_inference"]["count"] == 0


def test_inference_ratio_ignores_honest_absence_claims(tmp_path: Path) -> None:
    # "unknown / no evidence observed" claims are honest declines to assert, not
    # inferences, so they must not count against the inference ratio.
    (tmp_path / "contract_snapshot.json").write_text(
        json.dumps({"contracts": [
            {"endpoint_id": "ep-0", "visibility": "public", "publish_status": "ready",
             "status_codes": ["200", "400"], "error_status_codes": ["400"],
             "status_evidence": "java_annotation", "auth_evidence": "permission_check",
             "request_schema_evidence": "java_fallback", "response_schema_evidence": "java_fallback"}
        ]}),
        encoding="utf-8",
    )
    (tmp_path / "system_understanding.json").write_text(
        json.dumps({
            "components": [{"claim_id": "c1", "status": "observed"}],
            "flows": [{"claim_id": "c2", "status": "unknown"}],
            "data_concepts": [{"claim_id": "c3", "status": "none"}],
        }),
        encoding="utf-8",
    )

    report = evaluate_critical_quality(tmp_path)

    assert report["gates"]["inference_ratio"]["inferred_claims"] == 0
    assert report["gates"]["inference_ratio"]["ok"] is True


def _write_inference_fixture(tmp_path: Path, claim_statuses: list[str]) -> None:
    (tmp_path / "contract_snapshot.json").write_text(
        json.dumps({"contracts": [
            {"endpoint_id": "ep-0", "visibility": "public", "publish_status": "ready",
             "status_codes": ["200", "400"], "error_status_codes": ["400"],
             "status_evidence": "java_annotation", "auth_evidence": "permission_check",
             "request_schema_evidence": "java_fallback", "response_schema_evidence": "java_fallback"}
        ]}),
        encoding="utf-8",
    )
    (tmp_path / "system_understanding.json").write_text(
        json.dumps({
            "components": [
                {"claim_id": f"c{i}", "status": status}
                for i, status in enumerate(claim_statuses)
            ]
        }),
        encoding="utf-8",
    )


def test_inference_floor_absorbs_single_unlucky_claim_on_small_corpus(tmp_path: Path) -> None:
    # 1 inferred of 10 claims = 10% > 5%, but a single mislabeled claim on a small
    # API is LLM noise, not systemic hallucination — the absolute floor lets it pass.
    statuses = ["observed"] * 9 + ["hypothesis"]
    _write_inference_fixture(tmp_path, statuses)

    gate = evaluate_critical_quality(tmp_path)["gates"]["inference_ratio"]

    assert gate["inferred_claims"] == 1
    assert gate["actual"] > gate["maximum"]  # ratio alone would fail
    assert gate["ok"] is True  # floor rescues it


def test_inference_floor_does_not_mask_two_inferred_claims(tmp_path: Path) -> None:
    # 2+ inferred is genuine drift and must still fail — the floor only absorbs one.
    statuses = ["observed"] * 8 + ["hypothesis", "contradicted"]
    _write_inference_fixture(tmp_path, statuses)

    gate = evaluate_critical_quality(tmp_path)["gates"]["inference_ratio"]

    assert gate["inferred_claims"] == 2
    assert gate["ok"] is False


def test_explorer_uses_deterministic_plan_when_local_json_is_truncated(
    monkeypatch,
) -> None:
    def fail_request(*args, **kwargs):
        raise ValueError(
            "LLM returned invalid JSON for investigation_plan: Unterminated string"
        )

    monkeypatch.setattr(
        "mars_docagent.explorer.request_contract_json",
        fail_request,
    )

    plan = run_explorer_investigation_plan(
        {"modules": ["api", "core"]},
        {},
        {"missing_reasons": {"status_codes": 10}},
        None,
        1,
        model="test",
    )

    assert plan["schema_version"] == "1.0"
    assert plan["iteration"] == 1
    assert plan["investigations"][0]["strategy"] == "inspect_module_boundaries"
    assert plan["investigations"][0]["targets"] == ["api", "core"]


def test_v22_functional_summary_is_accepted_by_assembler() -> None:
    content = """<!-- FUNCTIONAL_SUMMARY -->
This unit lets integrators manage accounts and inspect their balances.

<!-- CONTRACTUAL_CONTENT -->
GET /v1/accounts

<!-- COVERAGE_GAPS -->
No coverage gaps.
"""

    assert _sanitize_section(content) == (
        "This unit lets integrators manage accounts and inspect their balances."
    )
