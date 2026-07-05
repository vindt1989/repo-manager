"""Tests for the complete / end-to-end documentation flow.

These cover the deterministic stages that diverge from the integration flow:
internal-evidence pack augmentation, the complete-section validator (which surfaces
uncertain content as human-review flags instead of hard-failing), and the end-to-end
guide assembler. The LLM-driven steps are exercised elsewhere via mocks.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from mars_docagent.complete_flow import (
    REVIEW_MARKER,
    augment_packs_with_internal_evidence,
    build_domain_split_units,
    extract_review_items,
    render_review_section,
    validate_complete_section,
)
from mars_docagent.complete_flow import _complete_domain_for, pending_flows_section
from mars_docagent.llm_writer import (
    COMPLETION_MARKER,
    FUNCTIONAL_SUMMARY_MARKER,
    INTEGRATION_GUIDANCE_MARKER,
    KNOWN_GAPS_MARKER,
)


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _section(summary: str = "Resumen.", guidance: str = "Explicación interna.") -> str:
    return (
        f"{FUNCTIONAL_SUMMARY_MARKER}\n{summary}\n\n"
        f"{INTEGRATION_GUIDANCE_MARKER}\n{guidance}\n\n"
        f"{KNOWN_GAPS_MARKER}\n\n{COMPLETION_MARKER}"
    )


# --------------------------------------------------------------------------- #
# Pack augmentation
# --------------------------------------------------------------------------- #


def test_augment_packs_attaches_internal_evidence(tmp_path: Path) -> None:
    run_dir = tmp_path
    _write(
        run_dir / "documentation_units.json",
        {"units": [{"unit_id": "unit-a", "evidence_claim_ids": ["claim-1", "claim-2"]}]},
    )
    _write(
        run_dir / "system_understanding.json",
        {
            "components": [
                {"claim_id": "claim-1", "name": "Ledger", "statement": "Posts entries.", "status": "observed"},
            ],
            "flows": [
                {"claim_id": "claim-2", "name": "Reversal", "statement": "Maybe reverses.", "status": "hypothesis"},
            ],
        },
    )
    _write(run_dir / "context_packs" / "unit-a.json", {"slice_id": "unit-a", "endpoints_ready": []})

    report = augment_packs_with_internal_evidence(run_dir)
    assert report == {"augmented": 1, "packs": 1}

    pack = json.loads((run_dir / "context_packs" / "unit-a.json").read_text())
    assert pack["documentation_type"] == "complete"
    evidence = {item["claim_id"]: item for item in pack["complete_evidence"]}
    assert evidence["claim-1"]["needs_review"] is False  # observed
    assert evidence["claim-2"]["needs_review"] is True  # hypothesis -> needs review


def test_augment_packs_handles_missing_packs_dir(tmp_path: Path) -> None:
    assert augment_packs_with_internal_evidence(tmp_path) == {"augmented": 0, "packs": 0}


# --------------------------------------------------------------------------- #
# Complete-section validator
# --------------------------------------------------------------------------- #


def test_validate_complete_section_allows_internal_content() -> None:
    # A plain internal explanation with no public-path claims must pass cleanly.
    result = validate_complete_section(_section(), {"endpoints_ready": []})
    assert result["ok"] is True
    assert result["errors"] == []
    assert result["review_flags"] == []


def test_validate_complete_section_flags_instead_of_failing() -> None:
    # An ungroundable public path would HARD-FAIL the integration validator; here it
    # must instead become a human-review flag while keeping the section publishable.
    content = _section(guidance=f"El flujo llama a GET /api/secret/thing. {REVIEW_MARKER}")
    result = validate_complete_section(content, {"endpoints_ready": []})
    assert result["ok"] is True
    types = {flag["type"] for flag in result["review_flags"]}
    assert "unknown_path" in types
    assert "writer_flagged" in types


def test_validate_complete_section_rejects_empty_section() -> None:
    result = validate_complete_section("no markers here", {"endpoints_ready": []})
    assert result["ok"] is False
    assert result["errors"][0]["type"] == "empty_section"


def test_empty_provider_response_is_transient_retryable() -> None:
    # An empty/malformed completion is a transient provider hiccup, not fatal — it must
    # be categorized so the writer retries instead of failing the whole flow.
    from mars_docagent.llm_writer import _provider_error_category

    assert _provider_error_category(ValueError("LLM response does not contain choices[0].message.content")) == "transient"
    assert _provider_error_category(ValueError("LLM returned empty content")) == "transient"
    # Genuinely fatal errors stay fatal.
    assert _provider_error_category(ValueError("invalid api key")) == "fatal"


def test_empty_section_is_retryable_with_structural_correction() -> None:
    # A missing functional summary must trigger a retry (not a hard fail) so the
    # complete flow converges to a fully documented guide — no pending sections.
    from mars_docagent.llm_writer import _retryable_validation, _validation_correction

    validation = {"ok": False, "errors": [{"type": "empty_section", "value": "missing functional summary"}]}
    assert _retryable_validation(validation) is True
    correction = _validation_correction(validation, {"endpoints_ready": []})
    assert "FUNCTIONAL_SUMMARY" in correction and "MARS_COMPLETE" in correction


# --------------------------------------------------------------------------- #
# Review section
# --------------------------------------------------------------------------- #


def test_extract_and_render_review_section() -> None:
    content = (
        f"El flujo asienta en el ledger. {REVIEW_MARKER}\n"
        "Una oración sin marca.\n"
        f"- Depende de un proveedor externo. {REVIEW_MARKER}\n"
    )
    items = extract_review_items(content)
    assert len(items) == 2
    rendered = render_review_section(items)
    assert rendered.startswith("## Revisión humana")
    assert rendered.count("- ") == 2


def test_render_review_section_empty_when_no_items() -> None:
    assert render_review_section([]) == ""


# --------------------------------------------------------------------------- #
# Document ordering + intro (human-first structure)
# --------------------------------------------------------------------------- #


def test_complete_guide_starts_with_intro_then_reference() -> None:
    from mars_docagent.delivery import _render_guide

    md = _render_guide("payments-api", [], [], {}, [], None, [], documentation_type="complete")
    assert md.startswith("# Guía End-to-End — payments-api")
    assert "## Introducción" in md
    # Purpose/intro comes BEFORE the reference material (errors, base URL, scope).
    assert md.index("## Introducción") < md.index("## Errores")
    assert md.index("## Introducción") < md.index("## URL base")
    assert md.index("## Introducción") < md.index("## Alcance")
    # The meaningless module execution diagram is gone.
    assert "Arquitectura y ejecución interna" not in md
    assert "Diagrama de ejecución" not in md


def test_integration_guide_order_unchanged() -> None:
    from mars_docagent.delivery import _render_guide

    md = _render_guide("payments-api", [], [], {}, [], None, [], documentation_type="integration")
    assert "## Introducción" not in md
    assert md.index("## Alcance") < md.index("## Errores")
    assert "control estricto de evidencia" in md


def test_complete_documents_partial_contract_flows() -> None:
    # A flow whose endpoints only have *partial* contract evidence (common for
    # internal modules) must still be documented in the complete guide, but excluded
    # from the strict integration guide.
    import tempfile
    from mars_docagent.delivery import _validated_sections
    from mars_docagent.models import EndpointContract

    run_dir = Path(tempfile.mkdtemp())
    (run_dir / "context_packs").mkdir()
    (run_dir / "llm_traces").mkdir()
    (run_dir / "public_docs" / "sections").mkdir(parents=True)
    contract = EndpointContract(
        endpoint_id="abcdef0123456789", method="GET", path="/glaccounts", absolute_path="/glaccounts",
        visibility="public", publish_status="partial", code_detected=True, runtime_exposed=True,
        openapi_verified=False, partner_supported=False, contract_complete=False,
        auth="permission_protected", status_codes=["200"], auth_evidence="permission_check",
        status_evidence="java_annotation", response_schema_evidence="java_fallback",
    )
    _write(run_dir / "documentation_units.json", {"units": [
        {"unit_id": "unit-glaccounts", "name": "Glaccounts", "ready_endpoint_ids": [], "partial_endpoint_ids": ["abcdef0123456789"]},
    ]})
    _write(run_dir / "context_packs" / "unit-glaccounts.json", {"slice_id": "unit-glaccounts", "endpoints_ready": [], "evidence": {"functional_claim_ids": []}})
    _write(run_dir / "llm_traces" / "unit-glaccounts.json", {"status": "completed"})
    (run_dir / "public_docs" / "sections" / "unit-glaccounts.md").write_text(_section(), encoding="utf-8")
    _write(run_dir / "system_understanding.json", {})

    ready_by_id = {"abcdef0123456789": contract}
    inc_c, _ = _validated_sections(run_dir, ready_by_id, "complete")
    inc_i, exc_i = _validated_sections(run_dir, ready_by_id, "integration")
    assert [s["slice_id"] for s in inc_c] == ["unit-glaccounts"]  # complete keeps it
    assert inc_i == []  # integration drops the partial-only flow
    assert exc_i and exc_i[0]["reason"] == "no_ready_endpoints"


def test_complete_intro_uses_richest_flow_summary() -> None:
    from mars_docagent.delivery import _complete_intro

    sections = [
        {"name": "Auth", "endpoint_ids": ["a"], "content": "Resumen de autenticacion suficientemente largo para usarse."},
        {"name": "Payments", "endpoint_ids": ["b", "c", "d"], "content": "La API procesa pagos PIX de punta a punta para comercios.\n\nMas detalle."},
    ]
    text = "\n".join(_complete_intro("payments-api", sections))
    assert "## Introducción" in text
    assert "La API procesa pagos PIX" in text  # richest flow's opening paragraph
    assert "Payments" in text  # flows are listed in the contents bullet


def test_complete_guide_renders_internal_execution_mermaid() -> None:
    from mars_docagent.delivery import _render_guide
    from mars_docagent.models import EndpointContract

    contract = EndpointContract(
        endpoint_id="abcdef0123456789", method="GET", path="/api/items", absolute_path="/api/items",
        visibility="public", publish_status="ready", code_detected=True, runtime_exposed=True,
        openapi_verified=False, partner_supported=True, contract_complete=True,
        auth="none", status_codes=["200"], auth_evidence="public", status_evidence="semantic",
    )
    sections = [{
        "slice_id": "unit-items",
        "name": "Items",
        "domain": "items",
        "endpoint_ids": [contract.endpoint_id],
        "content": "El controlador delega la consulta en el servicio.",
        "execution_context": {
            "nodes": [
                {"id": "java:Controller#get()", "name": "get", "source_file": "Controller.java", "line": 10},
                {"id": "java:Service#load()", "name": "load", "source_file": "Service.java", "line": 20},
            ],
            "edges": [
                {"source": "java:Controller#get()", "target": "java:Service#load()", "relation": "calls", "call_name": "load", "resolution": "resolved"},
            ],
        },
    }]

    md = _render_guide("items-api", [contract], [], {}, sections, documentation_type="complete")
    assert "### Diagrama de ejecución interna" in md
    assert "flowchart TD" in md
    assert '-->|"load"|' in md


def test_integration_guide_does_not_render_internal_execution_mermaid() -> None:
    from mars_docagent.delivery import _render_guide
    from mars_docagent.models import EndpointContract

    contract = EndpointContract(
        endpoint_id="abcdef0123456789", method="GET", path="/api/items", absolute_path="/api/items",
        visibility="public", publish_status="ready", code_detected=True, runtime_exposed=True,
        openapi_verified=False, partner_supported=True, contract_complete=True,
        auth="none", status_codes=["200"], auth_evidence="public", status_evidence="semantic",
    )
    sections = [{
        "slice_id": "unit-items",
        "name": "Items",
        "domain": "items",
        "endpoint_ids": [contract.endpoint_id],
        "content": "Resumen para integración.",
        "execution_context": {
            "nodes": [{"id": "java:Controller#get()", "name": "get"}],
            "edges": [{"source": "java:Controller#get()", "target": "java:Service#load()", "relation": "calls", "call_name": "load"}],
        },
    }]

    md = _render_guide("items-api", [contract], [], {}, sections, documentation_type="integration")
    assert "Diagrama de ejecución interna" not in md
    assert "### Diagrama de flujo" in md


def test_execution_context_review_items_are_collected(tmp_path: Path) -> None:
    from mars_docagent.delivery import _execution_review_items

    _write(
        tmp_path / "execution_context.json",
        {
            "review_items": [{"context": "Items: no_execution_edges."}],
            "units": {
                "unit-items": {
                    "unit_id": "unit-items",
                    "name": "Items",
                    "truncated": True,
                    "edges": [
                        {
                            "source": "java:Controller#get()",
                            "target": "java:unresolved:publish",
                            "needs_review": True,
                        }
                    ],
                }
            },
        },
    )

    contexts = [item["context"] for item in _execution_review_items(tmp_path)]
    assert "Items: no_execution_edges." in contexts
    assert any("truncado" in item for item in contexts)
    assert any("java:unresolved:publish" in item for item in contexts)


# --------------------------------------------------------------------------- #
# Deterministic domain split
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "path,slug",
    [
        ("/auth/token", "auth-token"),
        ("/v1/payments/key-previews", "payments-key-previews"),
        ("/v1/payments/qr-previews/{client_trx_id}:informAmount", "payments-qr-previews"),
        ("/v1/payments/{client_trx_id}:confirmPayment", "payments-confirmPayment".lower()),
        ("/v1/payments/{client_trx_id}", "payments"),
        ("/v1/payments/reports/summary", "payments-reports"),
    ],
)
def test_complete_domain_for_groups_by_flow(path: str, slug: str) -> None:
    assert _complete_domain_for(path)[0] == slug


def test_pending_flows_section_names_failed_and_pending(tmp_path: Path) -> None:
    _write(
        tmp_path / "documentation_units.json",
        {"units": [
            {"unit_id": "unit-payments-qr-previews", "name": "Payments Qr Previews"},
            {"unit_id": "unit-payments-funds", "name": "Payments Funds"},
        ]},
    )
    _write(tmp_path / "failed_slices.json", {"slices": [{"slice_id": "unit-payments-qr-previews"}]})
    _write(tmp_path / "pending_slices.json", {"slices": ["unit-payments-funds"]})
    note, names = pending_flows_section(tmp_path)
    assert names == ["Payments Qr Previews", "Payments Funds"]
    assert "## Flujos pendientes de documentar" in note
    assert "- Payments Qr Previews" in note and "- Payments Funds" in note


def test_pending_flows_section_empty_when_none(tmp_path: Path) -> None:
    assert pending_flows_section(tmp_path) == ("", [])


def test_build_domain_split_units_one_unit_per_flow(tmp_path: Path) -> None:
    _write(
        tmp_path / "contract_snapshot.json",
        {
            "contracts": [
                {"endpoint_id": "a", "absolute_path": "/auth/token", "publish_status": "ready"},
                {"endpoint_id": "b", "absolute_path": "/v1/payments/key-previews", "publish_status": "ready"},
                {"endpoint_id": "c", "absolute_path": "/v1/payments/qr-previews", "publish_status": "ready"},
                {"endpoint_id": "d", "absolute_path": "/v1/payments/qr-previews/{id}:informAmount", "publish_status": "ready"},
                {"endpoint_id": "e", "absolute_path": "/v1/payments/reports/summary", "publish_status": "ready"},
                {"endpoint_id": "skip", "absolute_path": "/v1/internal/health", "publish_status": "internal_only"},
            ]
        },
    )
    _write(tmp_path / "system_understanding.json", {"components": [{"claim_id": "claim-x", "status": "observed"}]})

    units_doc = build_domain_split_units(tmp_path)
    units = {u["unit_id"]: u for u in units_doc["units"]}
    # One unit per distinct flow; qr-previews + informAmount collapse into one.
    assert set(units) == {"unit-auth-token", "unit-payments-key-previews", "unit-payments-qr-previews", "unit-payments-reports"}
    # qr-previews unit owns both qr endpoints; the internal_only endpoint is excluded.
    assert sorted(units["unit-payments-qr-previews"]["ready_endpoint_ids"]) == ["c", "d"]
    assert all("skip" not in u["ready_endpoint_ids"] for u in units_doc["units"])
    # Every ready endpoint assigned exactly once.
    assigned = [eid for u in units_doc["units"] for eid in u["ready_endpoint_ids"]]
    assert sorted(assigned) == ["a", "b", "c", "d", "e"]
