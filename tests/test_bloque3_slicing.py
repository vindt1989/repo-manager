"""Bloque 3 tests: functional_slicing.py and multi-repo-type fixtures."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from mars_docagent.functional_slicing import (
    assign_partial_endpoints_to_nearest_unit,
    build_unit_context_pack,
    count_ready_coverage,
    summarize_units,
    validate_unit_coverage,
)

FIXTURES = Path(__file__).parent / "fixtures" / "bloque3"
FIXTURES_B0 = Path(__file__).parent / "fixtures" / "bloque0"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


# ─────────────────────────────────────────────────────────────────────────────
# Reference data
# ─────────────────────────────────────────────────────────────────────────────

_REST_READY_IDS = {"abc111def222333a", "abc111def222333b", "abc111def222333c", "res001get", "res002post", "res003put", "res004delete"}
_REST_PARTIAL_IDS = {"res005patch"}

_LIB_READY_IDS = {"sdk-client-init", "sdk-resource-list", "sdk-resource-get", "sdk-resource-create", "sdk-resource-update"}
_LIB_PARTIAL_IDS = {"sdk-resource-delete"}

# Minimal endpoint registry for context pack tests
_ENDPOINT_REGISTRY: dict[str, dict[str, Any]] = {
    "abc111def222333a": {
        "endpoint_id": "abc111def222333a", "method": "POST",
        "absolute_path": "/api/v1/auth/login", "auth": "Bearer JWT",
        "status_codes": [200, 400, 401], "request_schema": "LoginRequest",
        "response_schema": "TokenResponse",
    },
    "abc111def222333b": {
        "endpoint_id": "abc111def222333b", "method": "POST",
        "absolute_path": "/api/v1/auth/refresh", "auth": "Bearer JWT",
        "status_codes": [200, 401], "request_schema": None,
        "response_schema": "TokenResponse",
    },
    "abc111def222333c": {
        "endpoint_id": "abc111def222333c", "method": "POST",
        "absolute_path": "/api/v1/auth/logout", "auth": "Bearer JWT",
        "status_codes": [204, 401], "request_schema": None,
        "response_schema": None,
    },
}

_SCHEMA_REGISTRY: dict[str, dict[str, Any]] = {
    "LoginRequest": {"name": "LoginRequest", "fields": [
        {"name": "username", "type": "string", "required": True},
        {"name": "password", "type": "string", "required": True},
    ]},
    "TokenResponse": {"name": "TokenResponse", "fields": [
        {"name": "access_token", "type": "string", "required": True},
        {"name": "refresh_token", "type": "string", "required": True},
        {"name": "expires_in", "type": "integer", "required": True},
    ]},
}


# ─────────────────────────────────────────────────────────────────────────────
# 1. Repo fingerprint fixtures validate against schema
# ─────────────────────────────────────────────────────────────────────────────

class TestRepofingerprintFixtures:
    def test_rest_api_fingerprint_validates(self):
        from mars_docagent.contracts import validate_contract
        data = _load("repo_fingerprint_rest_api.json")
        validate_contract("repo_fingerprint", data)

    def test_library_fingerprint_validates(self):
        from mars_docagent.contracts import validate_contract
        data = _load("repo_fingerprint_library.json")
        validate_contract("repo_fingerprint", data)

    def test_monorepo_fingerprint_validates(self):
        from mars_docagent.contracts import validate_contract
        data = _load("repo_fingerprint_monorepo.json")
        validate_contract("repo_fingerprint", data)

    def test_rest_api_has_rest_surface(self):
        data = _load("repo_fingerprint_rest_api.json")
        kinds = {s["kind"] for s in data["public_surfaces"]}
        assert "rest_api" in kinds

    def test_library_has_sdk_surface(self):
        data = _load("repo_fingerprint_library.json")
        kinds = {s["kind"] for s in data["public_surfaces"]}
        assert "sdk" in kinds

    def test_monorepo_has_multiple_services(self):
        data = _load("repo_fingerprint_monorepo.json")
        assert len(data["modules"]) >= 4

    def test_monorepo_has_multiple_surfaces(self):
        data = _load("repo_fingerprint_monorepo.json")
        assert len(data["public_surfaces"]) >= 3

    def test_fingerprints_have_no_vertical_terms(self):
        vertical = {"fineract", "loan", "banking", "apache", "fintech"}
        for name in ("repo_fingerprint_rest_api.json", "repo_fingerprint_library.json", "repo_fingerprint_monorepo.json"):
            text = (FIXTURES / name).read_text().lower()
            found = [t for t in vertical if t in text]
            assert not found, f"{name} contains vertical terms: {found}"


# ─────────────────────────────────────────────────────────────────────────────
# 2. System understanding fixtures
# ─────────────────────────────────────────────────────────────────────────────

class TestSystemUnderstandingFixtures:
    def test_rest_api_understanding_validates(self):
        from mars_docagent.contracts import validate_contract
        data = _load("system_understanding_rest_api.json")
        validate_contract("system_understanding", data)

    def test_library_understanding_validates(self):
        from mars_docagent.contracts import validate_contract
        data = _load("system_understanding_library.json")
        validate_contract("system_understanding", data)

    def test_rest_api_has_observed_claims(self):
        from mars_docagent.understanding import get_factual_claims
        data = _load("system_understanding_rest_api.json")
        factual = get_factual_claims(data)
        assert factual, "REST API understanding should have factual claims"

    def test_library_all_observed_have_evidence(self):
        from mars_docagent.understanding import validate_understanding
        data = _load("system_understanding_library.json")
        errors = validate_understanding(data)
        assert not errors, f"Library understanding has validation errors: {errors}"

    def test_rest_api_hypothesis_not_in_factual(self):
        from mars_docagent.understanding import get_factual_claims
        data = _load("system_understanding_rest_api.json")
        factual = get_factual_claims(data)
        factual_ids = {c["claim_id"] for c in factual}
        # claim-webhook-existence is a hypothesis — must not be factual
        assert "claim-webhook-existence" not in factual_ids

    def test_repository_kind_is_set(self):
        rest = _load("system_understanding_rest_api.json")
        lib = _load("system_understanding_library.json")
        assert rest["repository_kind"] == "rest_api_server"
        assert lib["repository_kind"] == "client_library"

    def test_documentation_readiness_is_float(self):
        for fname in ("system_understanding_rest_api.json", "system_understanding_library.json"):
            data = _load(fname)
            r = data.get("documentation_readiness", 0)
            assert isinstance(r, (int, float)) and 0.0 <= r <= 1.0

    def test_merge_understanding_preserves_claim_ids(self):
        from mars_docagent.understanding import merge_understanding
        previous = _load("system_understanding_rest_api.json")
        updated_data = _load("system_understanding_library.json")
        # Build an updated understanding that includes all previous claims
        # plus the new library claims (unique claim_ids only)
        prev_ids = {c["claim_id"] for c in previous["components"]}
        new_components = [c for c in updated_data["components"] if c["claim_id"] not in prev_ids]
        updated = dict(previous)
        updated["components"] = previous["components"] + new_components
        result = merge_understanding(previous, updated)
        original_ids = {c["claim_id"] for c in previous["components"]}
        result_ids = {c["claim_id"] for c in result["components"]}
        assert original_ids.issubset(result_ids)


# ─────────────────────────────────────────────────────────────────────────────
# 3. Documentation units fixtures validate against schema
# ─────────────────────────────────────────────────────────────────────────────

class TestDocumentationUnitsFixtures:
    def test_rest_api_units_validate(self):
        from mars_docagent.contracts import validate_contract
        data = _load("documentation_units_rest_api.json")
        validate_contract("documentation_units", data)

    def test_library_units_validate(self):
        from mars_docagent.contracts import validate_contract
        data = _load("documentation_units_library.json")
        validate_contract("documentation_units", data)

    def test_unit_ids_follow_pattern(self):
        import re
        for fname in ("documentation_units_rest_api.json", "documentation_units_library.json"):
            data = _load(fname)
            for unit in data["units"]:
                assert re.match(r"^unit-[a-z0-9-]+$", unit["unit_id"]), (
                    f"unit_id {unit['unit_id']!r} does not match pattern"
                )

    def test_unit_names_are_functional_not_url_derived(self):
        for fname in ("documentation_units_rest_api.json", "documentation_units_library.json"):
            data = _load(fname)
            for unit in data["units"]:
                name = unit["name"].lower()
                assert not name.startswith("/api/"), f"Unit name looks URL-derived: {unit['name']!r}"
                assert not name.startswith("/v"), f"Unit name looks URL-derived: {unit['name']!r}"

    def test_evidence_claim_ids_are_non_empty(self):
        for fname in ("documentation_units_rest_api.json", "documentation_units_library.json"):
            data = _load(fname)
            for unit in data["units"]:
                assert unit["evidence_claim_ids"], (
                    f"Unit {unit['unit_id']!r} has no evidence_claim_ids"
                )

    def test_rest_api_units_reference_known_claims(self):
        understanding = _load("system_understanding_rest_api.json")
        units = _load("documentation_units_rest_api.json")
        known_ids = {c["claim_id"] for c in understanding["components"]}
        for unit in units["units"]:
            for claim_id in unit["evidence_claim_ids"]:
                assert claim_id in known_ids, (
                    f"Unit {unit['unit_id']!r} references unknown claim {claim_id!r}"
                )


# ─────────────────────────────────────────────────────────────────────────────
# 4. validate_unit_coverage
# ─────────────────────────────────────────────────────────────────────────────

class TestValidateUnitCoverage:
    def test_rest_api_units_cover_all_ready_endpoints(self):
        units_doc = _load("documentation_units_rest_api.json")
        errors = validate_unit_coverage(units_doc, _REST_READY_IDS, _REST_PARTIAL_IDS)
        assert not errors, f"REST API coverage should be valid: {errors}"

    def test_library_units_cover_all_ready_endpoints(self):
        units_doc = _load("documentation_units_library.json")
        errors = validate_unit_coverage(units_doc, _LIB_READY_IDS, _LIB_PARTIAL_IDS)
        assert not errors, f"Library coverage should be valid: {errors}"

    def test_duplicate_ready_endpoint_is_detected(self):
        units_doc = {
            "schema_version": "1.0",
            "units": [
                {
                    "unit_id": "unit-a",
                    "name": "A", "purpose": "p",
                    "ready_endpoint_ids": ["ep1", "ep2"],
                    "partial_endpoint_ids": [],
                    "components": [], "flows": [], "schemas_used": [],
                    "open_questions": [], "readiness": "ready",
                    "evidence_claim_ids": ["claim-x"],
                },
                {
                    "unit_id": "unit-b",
                    "name": "B", "purpose": "p",
                    "ready_endpoint_ids": ["ep2", "ep3"],  # ep2 duplicated!
                    "partial_endpoint_ids": [],
                    "components": [], "flows": [], "schemas_used": [],
                    "open_questions": [], "readiness": "ready",
                    "evidence_claim_ids": ["claim-x"],
                },
            ]
        }
        errors = validate_unit_coverage(units_doc, {"ep1", "ep2", "ep3"})
        assert any("multiple units" in e for e in errors)

    def test_missing_ready_endpoint_detected(self):
        units_doc = {
            "schema_version": "1.0",
            "units": [{
                "unit_id": "unit-a",
                "name": "A", "purpose": "p",
                "ready_endpoint_ids": ["ep1"],
                "partial_endpoint_ids": [],
                "components": [], "flows": [], "schemas_used": [],
                "open_questions": [], "readiness": "ready",
                "evidence_claim_ids": ["claim-x"],
            }]
        }
        errors = validate_unit_coverage(units_doc, {"ep1", "ep2", "ep3"})  # ep2, ep3 missing
        assert any("ep2" in e for e in errors)
        assert any("ep3" in e for e in errors)

    def test_invented_endpoint_detected(self):
        units_doc = {
            "schema_version": "1.0",
            "units": [{
                "unit_id": "unit-a",
                "name": "A", "purpose": "p",
                "ready_endpoint_ids": ["ep1", "invented-ep"],  # invented-ep not in matrix
                "partial_endpoint_ids": [],
                "components": [], "flows": [], "schemas_used": [],
                "open_questions": [], "readiness": "ready",
                "evidence_claim_ids": ["claim-x"],
            }]
        }
        errors = validate_unit_coverage(units_doc, {"ep1"})
        assert any("invented" in e or "not in contract matrix" in e for e in errors)

    def test_duplicate_partial_endpoint_detected(self):
        units_doc = {
            "schema_version": "1.0",
            "units": [
                {
                    "unit_id": "unit-a",
                    "name": "A", "purpose": "p",
                    "ready_endpoint_ids": ["ep1"],
                    "partial_endpoint_ids": ["partial-1"],
                    "components": [], "flows": [], "schemas_used": [],
                    "open_questions": [], "readiness": "ready",
                    "evidence_claim_ids": ["claim-x"],
                },
                {
                    "unit_id": "unit-b",
                    "name": "B", "purpose": "p",
                    "ready_endpoint_ids": ["ep2"],
                    "partial_endpoint_ids": ["partial-1"],  # same partial in two units
                    "components": [], "flows": [], "schemas_used": [],
                    "open_questions": [], "readiness": "ready",
                    "evidence_claim_ids": ["claim-x"],
                },
            ]
        }
        errors = validate_unit_coverage(units_doc, {"ep1", "ep2"})
        assert any("partial" in e and "multiple units" in e for e in errors)

    def test_empty_units_doc_flags_missing(self):
        units_doc = {"schema_version": "1.0", "units": []}
        errors = validate_unit_coverage(units_doc, {"ep1", "ep2"})
        assert len(errors) == 2


# ─────────────────────────────────────────────────────────────────────────────
# 5. assign_partial_endpoints_to_nearest_unit
# ─────────────────────────────────────────────────────────────────────────────

class TestAssignPartialEndpoints:
    def _units_doc(self) -> dict[str, Any]:
        return {
            "schema_version": "1.0",
            "units": [
                {
                    "unit_id": "unit-auth",
                    "name": "Auth", "purpose": "p",
                    "ready_endpoint_ids": ["ep1"],
                    "partial_endpoint_ids": [],
                    "components": ["AuthController", "TokenService"],
                    "flows": [], "schemas_used": [],
                    "open_questions": [], "readiness": "ready",
                    "evidence_claim_ids": ["claim-x"],
                },
                {
                    "unit_id": "unit-resource",
                    "name": "Resource", "purpose": "p",
                    "ready_endpoint_ids": ["ep2"],
                    "partial_endpoint_ids": [],
                    "components": ["ResourceController"],
                    "flows": [], "schemas_used": [],
                    "open_questions": [], "readiness": "ready",
                    "evidence_claim_ids": ["claim-x"],
                },
            ]
        }

    def test_unassigned_partial_goes_to_nearest_unit(self):
        units_doc = self._units_doc()
        updated = assign_partial_endpoints_to_nearest_unit(
            units_doc,
            ["partial-auth-ep"],
            component_affinity={"partial-auth-ep": "TokenService"},
        )
        auth_unit = next(u for u in updated["units"] if u["unit_id"] == "unit-auth")
        assert "partial-auth-ep" in auth_unit["partial_endpoint_ids"]

    def test_no_affinity_distributes_round_robin(self):
        units_doc = self._units_doc()
        updated = assign_partial_endpoints_to_nearest_unit(
            units_doc,
            ["partial-a", "partial-b", "partial-c"],
        )
        all_partials = [
            ep
            for u in updated["units"]
            for ep in u["partial_endpoint_ids"]
        ]
        assert set(all_partials) == {"partial-a", "partial-b", "partial-c"}

    def test_no_duplicate_if_already_assigned(self):
        units_doc = self._units_doc()
        # Add partial to auth unit first
        units_doc["units"][0]["partial_endpoint_ids"] = ["partial-x"]
        updated = assign_partial_endpoints_to_nearest_unit(
            units_doc, ["partial-x"]  # already present
        )
        auth_partials = next(u for u in updated["units"] if u["unit_id"] == "unit-auth")["partial_endpoint_ids"]
        assert auth_partials.count("partial-x") == 1

    def test_empty_unassigned_returns_unchanged(self):
        units_doc = self._units_doc()
        updated = assign_partial_endpoints_to_nearest_unit(units_doc, [])
        assert updated == units_doc

    def test_original_not_mutated(self):
        import copy
        units_doc = self._units_doc()
        original = copy.deepcopy(units_doc)
        assign_partial_endpoints_to_nearest_unit(units_doc, ["partial-new"])
        assert units_doc == original


# ─────────────────────────────────────────────────────────────────────────────
# 6. build_unit_context_pack
# ─────────────────────────────────────────────────────────────────────────────

class TestBuildUnitContextPack:
    def _auth_unit(self) -> dict[str, Any]:
        return {
            "unit_id": "unit-authentication",
            "name": "Authentication & Session Management",
            "purpose": "Enable integrators to authenticate and manage tokens",
            "ready_endpoint_ids": ["abc111def222333a", "abc111def222333b", "abc111def222333c"],
            "partial_endpoint_ids": [],
            "components": ["AuthController", "TokenService"],
            "flows": ["Login → refresh → logout"],
            "schemas_used": ["LoginRequest", "TokenResponse"],
            "open_questions": [],
            "readiness": "ready",
            "evidence_claim_ids": ["claim-auth-controller"],
        }

    def test_pack_has_required_keys(self):
        pack = build_unit_context_pack(self._auth_unit(), _ENDPOINT_REGISTRY, _SCHEMA_REGISTRY)
        assert "slice_id" in pack
        assert "objective" in pack
        assert "endpoints_ready" in pack
        assert "schemas" in pack

    def test_pack_slice_id_matches_unit_id(self):
        pack = build_unit_context_pack(self._auth_unit(), _ENDPOINT_REGISTRY, _SCHEMA_REGISTRY)
        assert pack["slice_id"] == "unit-authentication"

    def test_pack_includes_all_ready_endpoints(self):
        pack = build_unit_context_pack(self._auth_unit(), _ENDPOINT_REGISTRY, _SCHEMA_REGISTRY)
        ep_ids = {ep["endpoint_id"] for ep in pack["endpoints_ready"]}
        assert ep_ids == {"abc111def222333a", "abc111def222333b", "abc111def222333c"}

    def test_pack_includes_schemas_for_ready_endpoints(self):
        pack = build_unit_context_pack(self._auth_unit(), _ENDPOINT_REGISTRY, _SCHEMA_REGISTRY)
        assert "LoginRequest" in pack["schemas"]
        assert "TokenResponse" in pack["schemas"]

    def test_unknown_endpoint_ids_silently_skipped(self):
        unit = self._auth_unit()
        unit["ready_endpoint_ids"] = ["abc111def222333a", "nonexistent-id"]
        pack = build_unit_context_pack(unit, _ENDPOINT_REGISTRY, _SCHEMA_REGISTRY)
        ep_ids = {ep["endpoint_id"] for ep in pack["endpoints_ready"]}
        assert "nonexistent-id" not in ep_ids
        assert "abc111def222333a" in ep_ids

    def test_partial_evidence_map_included(self):
        unit = self._auth_unit()
        unit["partial_endpoint_ids"] = ["partial-ep"]
        partial_map = [
            {"endpoint_id": "partial-ep", "method": "POST", "absolute_path": "/api/v1/auth/sso", "missing": ["response_schema"]}
        ]
        pack = build_unit_context_pack(unit, _ENDPOINT_REGISTRY, _SCHEMA_REGISTRY, partial_evidence_map=partial_map)
        assert pack["partial_endpoints"]
        assert pack["partial_endpoints"][0]["endpoint_id"] == "partial-ep"

    def test_metadata_fields_included(self):
        pack = build_unit_context_pack(self._auth_unit(), _ENDPOINT_REGISTRY, _SCHEMA_REGISTRY)
        assert pack["_unit_name"] == "Authentication & Session Management"
        assert "AuthController" in pack["_unit_components"]
        assert pack["_unit_flows"]

    def test_max_schemas_cap_applied(self):
        # Add many schemas to the unit
        unit = self._auth_unit()
        unit["schemas_used"] = [f"Schema{i}" for i in range(15)]
        fat_registry = {f"Schema{i}": {"name": f"Schema{i}", "fields": []} for i in range(15)}
        fat_registry.update(_SCHEMA_REGISTRY)
        pack = build_unit_context_pack(unit, _ENDPOINT_REGISTRY, fat_registry, max_schemas=5)
        assert len(pack["schemas"]) <= 5


# ─────────────────────────────────────────────────────────────────────────────
# 7. summarize_units and count_ready_coverage
# ─────────────────────────────────────────────────────────────────────────────

class TestSummarizeAndCoverage:
    def test_rest_api_summary_is_string(self):
        units_doc = _load("documentation_units_rest_api.json")
        summary = summarize_units(units_doc)
        assert isinstance(summary, str) and summary.strip()

    def test_summary_mentions_all_units(self):
        units_doc = _load("documentation_units_rest_api.json")
        summary = summarize_units(units_doc)
        for unit in units_doc["units"]:
            assert unit["name"] in summary or unit["unit_id"] in summary

    def test_empty_units_doc_summary(self):
        summary = summarize_units({"schema_version": "1.0", "units": []})
        assert "No documentation units" in summary

    def test_count_coverage_full_coverage(self):
        units_doc = _load("documentation_units_rest_api.json")
        stats = count_ready_coverage(units_doc, len(_REST_READY_IDS))
        assert stats["covered_by_slicing"] == len(_REST_READY_IDS)
        assert stats["uncovered"] == 0
        assert stats["coverage_pct"] == 100.0

    def test_count_coverage_partial_coverage(self):
        # Only 1 unit, 3 endpoints, total 7 → coverage 3/7
        units_doc = _load("documentation_units_rest_api.json")
        units_doc = {"schema_version": "1.0", "units": units_doc["units"][:1]}
        stats = count_ready_coverage(units_doc, 7)
        assert stats["covered_by_slicing"] == 3
        assert stats["uncovered"] == 4

    def test_count_coverage_zero_total(self):
        stats = count_ready_coverage({"schema_version": "1.0", "units": []}, 0)
        assert stats["coverage_pct"] == 100.0


# ─────────────────────────────────────────────────────────────────────────────
# 8. Analyst slicing validation integration (analyst._validate_slicing)
# ─────────────────────────────────────────────────────────────────────────────

class TestAnalystSlicingValidation:
    def _units_doc_from_analyst(self, ready_ids, partial_ids=None):
        return {
            "schema_version": "1.0",
            "units": [{
                "unit_id": "unit-combined",
                "name": "All Endpoints",
                "purpose": "Document all ready endpoints",
                "ready_endpoint_ids": list(ready_ids),
                "partial_endpoint_ids": list(partial_ids or []),
                "components": [], "flows": [], "schemas_used": [],
                "open_questions": [], "readiness": "ready",
                "evidence_claim_ids": ["claim-x"],
            }]
        }

    def test_valid_coverage_passes(self):
        units_doc = self._units_doc_from_analyst({"ep1", "ep2"})
        errors = validate_unit_coverage(units_doc, {"ep1", "ep2"})
        assert not errors

    def test_analyst_slicing_duplicate_raises_via_validate_unit_coverage(self):
        units_doc = {
            "schema_version": "1.0",
            "units": [
                {
                    "unit_id": "unit-a",
                    "name": "A", "purpose": "p",
                    "ready_endpoint_ids": ["ep1"],
                    "partial_endpoint_ids": [],
                    "components": [], "flows": [], "schemas_used": [],
                    "open_questions": [], "readiness": "ready",
                    "evidence_claim_ids": ["claim-x"],
                },
                {
                    "unit_id": "unit-b",
                    "name": "B", "purpose": "p",
                    "ready_endpoint_ids": ["ep1"],  # duplicate
                    "partial_endpoint_ids": [],
                    "components": [], "flows": [], "schemas_used": [],
                    "open_questions": [], "readiness": "ready",
                    "evidence_claim_ids": ["claim-x"],
                },
            ]
        }
        errors = validate_unit_coverage(units_doc, {"ep1"})
        assert errors

    def test_analyst_validate_slicing_internal(self):
        from mars_docagent.analyst import _validate_slicing
        units_doc = self._units_doc_from_analyst({"ep1", "ep2"})
        summary = {"ready_endpoint_ids": ["ep1", "ep2"]}
        _validate_slicing(units_doc, summary)  # must not raise

    def test_analyst_validate_slicing_raises_on_duplicate(self):
        from mars_docagent.analyst import _validate_slicing
        units_doc = {
            "schema_version": "1.0",
            "units": [
                {
                    "unit_id": "unit-a", "name": "A", "purpose": "p",
                    "ready_endpoint_ids": ["ep1"],
                    "partial_endpoint_ids": [],
                    "components": [], "flows": [], "schemas_used": [],
                    "open_questions": [], "readiness": "ready",
                    "evidence_claim_ids": ["claim-x"],
                },
                {
                    "unit_id": "unit-b", "name": "B", "purpose": "p",
                    "ready_endpoint_ids": ["ep1"],  # duplicate
                    "partial_endpoint_ids": [],
                    "components": [], "flows": [], "schemas_used": [],
                    "open_questions": [], "readiness": "ready",
                    "evidence_claim_ids": ["claim-x"],
                },
            ]
        }
        summary = {"ready_endpoint_ids": ["ep1"]}
        with pytest.raises(ValueError):
            _validate_slicing(units_doc, summary)


# ─────────────────────────────────────────────────────────────────────────────
# 9. Claim evolution via merge_understanding
# ─────────────────────────────────────────────────────────────────────────────

class TestClaimEvolution:
    def _understanding(self, components) -> dict[str, Any]:
        return {
            "schema_version": "1.0",
            "repository_kind": "rest_api_server",
            "systems": [],
            "components": components,
            "public_surfaces": [],
            "functional_areas": [],
            "flows": [],
            "data_concepts": [],
            "external_dependencies": [],
            "open_questions": [],
            "evidence_coverage": {},
        }

    def _claim(self, claim_id, status="observed", confidence=0.8) -> dict[str, Any]:
        return {
            "claim_id": claim_id,
            "name": f"claim {claim_id}",
            "statement": f"statement for {claim_id}",
            "status": status,
            "confidence": confidence,
            "evidence": [f"openapi.yaml: evidence for {claim_id}"],
        }

    def test_merge_adds_new_claims(self):
        from mars_docagent.understanding import merge_understanding
        prev = self._understanding([self._claim("claim-a")])
        upd = self._understanding([self._claim("claim-a"), self._claim("claim-b")])
        result = merge_understanding(prev, upd)
        ids = {c["claim_id"] for c in result["components"]}
        assert "claim-a" in ids
        assert "claim-b" in ids

    def test_merge_updates_existing_claim(self):
        from mars_docagent.understanding import merge_understanding
        prev = self._understanding([self._claim("claim-a", confidence=0.4)])
        updated_claim = self._claim("claim-a", confidence=0.9)
        upd = self._understanding([updated_claim])
        result = merge_understanding(prev, upd)
        claim_a = next(c for c in result["components"] if c["claim_id"] == "claim-a")
        assert claim_a["confidence"] == 0.9

    def test_merge_hypothesis_to_observed_allowed(self):
        from mars_docagent.understanding import merge_understanding
        prev = self._understanding([self._claim("claim-a", status="hypothesis", confidence=0.3)])
        confirmed = self._claim("claim-a", status="observed", confidence=0.95)
        upd = self._understanding([confirmed])
        result = merge_understanding(prev, upd)
        claim_a = next(c for c in result["components"] if c["claim_id"] == "claim-a")
        assert claim_a["status"] == "observed"

    def test_merge_cannot_silently_drop_factual_claim(self):
        from mars_docagent.understanding import merge_understanding
        prev = self._understanding([self._claim("claim-a"), self._claim("claim-b")])
        # updated drops claim-b without marking contradicted
        upd = self._understanding([self._claim("claim-a")])
        with pytest.raises(ValueError, match="claim-b"):
            merge_understanding(prev, upd)

    def test_merge_contradicted_claim_can_be_dropped_from_factual(self):
        from mars_docagent.understanding import merge_understanding, get_factual_claims
        prev = self._understanding([self._claim("claim-a"), self._claim("claim-b")])
        # Mark claim-b as contradicted in the update
        contradicted = self._claim("claim-b", status="contradicted", confidence=0.1)
        upd = self._understanding([self._claim("claim-a"), contradicted])
        result = merge_understanding(prev, upd)
        factual = get_factual_claims(result)
        factual_ids = {c["claim_id"] for c in factual}
        assert "claim-b" not in factual_ids
        # But claim-b is still in the model (just not factual)
        all_ids = {c["claim_id"] for c in result["components"]}
        assert "claim-b" in all_ids
