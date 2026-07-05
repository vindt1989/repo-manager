from __future__ import annotations

from mars_docagent.understanding import (
    get_claims_by_id,
    merge_understanding,
    restore_dropped_claims,
    validate_functional_summary_claims,
)


def _doc(claims):
    return {
        "schema_version": "1.0",
        "repository_kind": "application",
        "systems": [],
        "components": claims,
        "public_surfaces": [],
        "functional_areas": [],
        "flows": [],
        "data_concepts": [],
        "external_dependencies": [],
        "open_questions": [],
        "evidence_coverage": {},
    }


def _claim(claim_id, status="observed", confidence=1.0, name=None, statement=None):
    return {
        "claim_id": claim_id,
        "name": name or f"claim {claim_id}",
        "statement": statement or f"statement for {claim_id}",
        "status": status,
        "confidence": confidence,
        "evidence": ["api_inventory.json:x"],
    }


def test_deterministic_observed_claim_cannot_be_downgraded():
    prev = _doc([_claim("claim-surface-rest-api", confidence=1.0)])
    upd = _doc([_claim("claim-surface-rest-api", status="contradicted", confidence=0.1)])
    result = merge_understanding(prev, upd)
    assert get_claims_by_id(result)["claim-surface-rest-api"]["status"] == "observed"


def test_low_confidence_observed_claim_can_still_be_contradicted():
    prev = _doc([_claim("claim-soft", confidence=0.8)])
    upd = _doc([_claim("claim-soft", status="contradicted", confidence=0.1)])
    result = merge_understanding(prev, upd)
    assert get_claims_by_id(result)["claim-soft"]["status"] == "contradicted"


def test_validator_allows_terms_established_by_factual_claims():
    understanding = _doc(
        [
            _claim(
                "claim-surface-rest-api",
                status="observed",
                confidence=1.0,
                name="REST surface",
                statement="The repository exposes REST operations.",
            ),
            _claim(
                "claim-controller-layer",
                status="unknown",
                confidence=0.2,
                name="Controller layer",
                statement="The REST controllers form a layer.",
            ),
        ]
    )
    warnings = validate_functional_summary_claims(
        "The API is a REST API for managing pet clinic resources.", understanding
    )
    assert warnings == []


def test_restore_dropped_claims_then_merge_does_not_crash():
    prev = _doc([_claim("claim-a"), _claim("claim-b"), _claim("claim-c")])
    # LLM only echoed one claim, omitting the other two.
    upd = _doc([_claim("claim-a", name="updated a")])
    healed = restore_dropped_claims(prev, upd)
    result = merge_understanding(prev, healed)
    ids = set(get_claims_by_id(result).keys())
    assert ids == {"claim-a", "claim-b", "claim-c"}


def test_validator_does_not_self_trigger_on_marker_verbs_in_statement():
    # Regression: a hypothesis claim whose *statement* contains a definitive
    # marker verb (e.g. "...suggesting it provides...") must not flag itself
    # just because that verb also appears in the summary as the marker. The
    # functional subject ("payments") here is grounded by an observed claim.
    understanding = _doc(
        [
            _claim(
                "claim-payments-api-system",
                status="observed",
                confidence=1.0,
                name="Payments API",
                statement="The repository exposes a payments API.",
            ),
            _claim(
                "claim-pix-payments",
                status="hypothesis",
                confidence=0.6,
                name="PIX Payments",
                statement=(
                    "The API is described as 'API Unificada de Pagos PIX', "
                    "suggesting it provides a unified payment interface."
                ),
            ),
        ]
    )
    warnings = validate_functional_summary_claims(
        "The service provides a payments API over HTTP.", understanding
    )
    assert warnings == []


def test_validator_still_flags_genuinely_unsupported_terms():
    understanding = _doc(
        [
            _claim(
                "claim-loans",
                status="hypothesis",
                confidence=0.3,
                name="Loan management",
                statement="The system manages loans.",
            )
        ]
    )
    warnings = validate_functional_summary_claims(
        "The system always manages loans for customers.", understanding
    )
    assert warnings
