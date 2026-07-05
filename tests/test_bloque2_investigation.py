"""Bloque 2 tests: investigation strategies, subgraph result handling, Analyst context."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from mars_docagent.investigation import (
    ALLOWED_STRATEGIES,
    InvestigationResult,
    ValidatedInvestigation,
    build_empty_result,
    build_error_result,
    build_investigation_context,
    classify_subgraph_result,
    format_results_for_analyst,
    summarize_subgraph_for_analyst,
    validate_investigation_plan,
)

FIXTURES = Path(__file__).parent / "fixtures" / "bloque2"
FIXTURES_B0 = Path(__file__).parent / "fixtures" / "bloque0"

# ─────────────────────────────────────────────────────────────────────────────
# Reference sets for target validation
# ─────────────────────────────────────────────────────────────────────────────

_KNOWN_ENDPOINTS = {"abc111def222333a", "abc111def222333b", "abc111def222333c", "pay001"}
_KNOWN_FILES = {
    "src/auth/AuthController.java",
    "src/auth/TokenService.java",
    "src/auth/JwtUtils.java",
    "src/user/UserRepository.java",
}
_KNOWN_MODULES = {"auth", "user", "payment"}


# ─────────────────────────────────────────────────────────────────────────────
# 1. Strategy catalog
# ─────────────────────────────────────────────────────────────────────────────

class TestStrategyCatalog:
    def test_catalog_is_frozen(self):
        with pytest.raises((AttributeError, TypeError)):
            ALLOWED_STRATEGIES.add("new_strategy")  # type: ignore[attr-defined]

    def test_catalog_contains_expected_strategies(self):
        expected = {
            "subgraph_query",
            "inspect_files",
            "inspect_module_boundaries",
            "compare_modules",
            "find_tests",
        }
        assert ALLOWED_STRATEGIES == expected

    def test_catalog_matches_schema_enum(self):
        from mars_docagent.contracts import load_contract
        plan_schema = load_contract("investigation_plan")
        items_schema = (
            plan_schema.get("properties", {})
            .get("investigations", {})
            .get("items", {})
        )
        enum_values = set(items_schema.get("properties", {}).get("strategy", {}).get("enum", []))
        assert ALLOWED_STRATEGIES == enum_values, (
            f"ALLOWED_STRATEGIES {ALLOWED_STRATEGIES} does not match "
            f"schema enum {enum_values}"
        )


# ─────────────────────────────────────────────────────────────────────────────
# 2. validate_investigation_plan — full multi-strategy fixture
# ─────────────────────────────────────────────────────────────────────────────

class TestValidateInvestigationPlanMultiStrategy:
    def _load_plan(self, name: str) -> dict:
        return json.loads((FIXTURES / name).read_text())

    def test_multi_strategy_plan_validates_correctly(self):
        plan = self._load_plan("investigation_plan_multi_strategy_01.json")
        valid, errors = validate_investigation_plan(
            plan,
            known_endpoint_ids=_KNOWN_ENDPOINTS,
            known_file_paths=_KNOWN_FILES,
            known_module_names=_KNOWN_MODULES,
        )
        assert not errors, f"Expected no errors, got: {errors}"
        assert len(valid) == 4

    def test_strategies_in_valid_plan_are_all_allowed(self):
        plan = self._load_plan("investigation_plan_multi_strategy_01.json")
        valid, _ = validate_investigation_plan(plan)
        for inv in valid:
            assert inv.strategy in ALLOWED_STRATEGIES

    def test_question_preserved_in_valid_investigation(self):
        plan = self._load_plan("investigation_plan_multi_strategy_01.json")
        valid, _ = validate_investigation_plan(plan)
        assert all(inv.question for inv in valid), "All valid investigations must have a question"

    def test_depth_preserved(self):
        plan = self._load_plan("investigation_plan_multi_strategy_01.json")
        valid, _ = validate_investigation_plan(plan)
        inv_subgraph = next(i for i in valid if i.strategy == "subgraph_query")
        assert inv_subgraph.depth == 2

    def test_relations_preserved(self):
        plan = self._load_plan("investigation_plan_multi_strategy_01.json")
        valid, _ = validate_investigation_plan(plan)
        inv_subgraph = next(i for i in valid if i.strategy == "subgraph_query")
        assert "calls" in inv_subgraph.relations


# ─────────────────────────────────────────────────────────────────────────────
# 3. Target validation per strategy type
# ─────────────────────────────────────────────────────────────────────────────

class TestTargetValidationPerStrategy:
    def _plan_with_one(self, strategy, targets, inv_id="inv-x"):
        return {
            "schema_version": "1.0",
            "iteration": 1,
            "investigations": [{
                "investigation_id": inv_id,
                "strategy": strategy,
                "question": "test question",
                "targets": targets,
                "depth": 2,
                "relations": [],
            }],
        }

    def test_inspect_files_known_path_accepted(self):
        plan = self._plan_with_one("inspect_files", ["src/auth/TokenService.java"])
        valid, errors = validate_investigation_plan(plan, known_file_paths=_KNOWN_FILES)
        assert valid and not errors

    def test_inspect_files_unknown_path_rejected(self):
        plan = self._plan_with_one("inspect_files", ["src/invented/Mystery.java"])
        _, errors = validate_investigation_plan(plan, known_file_paths=_KNOWN_FILES)
        assert errors
        assert any("not in repo index" in e for e in errors)

    def test_find_tests_known_endpoint_accepted(self):
        plan = self._plan_with_one("find_tests", ["abc111def222333a"])
        valid, errors = validate_investigation_plan(plan, known_endpoint_ids=_KNOWN_ENDPOINTS)
        assert valid and not errors

    def test_find_tests_unknown_endpoint_rejected(self):
        plan = self._plan_with_one("find_tests", ["xxxxxxxxxxxxxxxxx"])
        _, errors = validate_investigation_plan(plan, known_endpoint_ids=_KNOWN_ENDPOINTS)
        assert errors
        assert any("not in contract matrix" in e for e in errors)

    def test_inspect_module_boundaries_known_module_accepted(self):
        plan = self._plan_with_one("inspect_module_boundaries", ["auth"])
        valid, errors = validate_investigation_plan(plan, known_module_names=_KNOWN_MODULES)
        assert valid and not errors

    def test_compare_modules_unknown_module_rejected(self):
        plan = self._plan_with_one("compare_modules", ["auth", "invented_module"])
        _, errors = validate_investigation_plan(plan, known_module_names=_KNOWN_MODULES)
        assert errors

    def test_subgraph_query_no_target_restriction(self):
        # subgraph_query targets are graph node IDs — not validated against known sets
        plan = self._plan_with_one("subgraph_query", ["AnyNodeId"])
        valid, errors = validate_investigation_plan(
            plan,
            known_endpoint_ids=_KNOWN_ENDPOINTS,
            known_file_paths=_KNOWN_FILES,
            known_module_names=_KNOWN_MODULES,
        )
        assert valid and not errors

    def test_no_known_sets_skips_target_validation(self):
        # When reference sets are not provided, target validation is skipped
        plan = self._plan_with_one("inspect_files", ["src/invented/Mystery.java"])
        valid, errors = validate_investigation_plan(plan)  # no known_file_paths
        assert valid and not errors

    def test_max_targets_capped_with_error(self):
        targets = [f"target_{i}" for i in range(25)]
        plan = self._plan_with_one("subgraph_query", targets)
        valid, errors = validate_investigation_plan(plan)
        assert errors
        assert any("maximum" in e for e in errors)
        # But the investigation is still accepted with capped targets
        assert valid

    def test_max_depth_clamped(self):
        plan = self._plan_with_one("subgraph_query", ["Node"], inv_id="inv-d")
        plan["investigations"][0]["depth"] = 10
        valid, errors = validate_investigation_plan(plan)
        assert valid
        assert valid[0].depth == 4  # clamped to _MAX_DEPTH
        assert any("clamped" in e for e in errors)

    def test_max_investigations_cap(self):
        investigations = [
            {
                "investigation_id": f"inv-{i:03d}",
                "strategy": "subgraph_query",
                "question": f"question {i}",
                "targets": [f"Node{i}"],
                "depth": 1,
                "relations": [],
            }
            for i in range(25)
        ]
        plan = {"schema_version": "1.0", "iteration": 1, "investigations": investigations}
        valid, errors = validate_investigation_plan(plan)
        assert len(valid) <= 20
        assert any("maximum" in e for e in errors)


# ─────────────────────────────────────────────────────────────────────────────
# 4. Subgraph result classification
# ─────────────────────────────────────────────────────────────────────────────

class TestSubgraphResultClassification:
    def _load(self, name: str) -> dict:
        return json.loads((FIXTURES / name).read_text())

    def test_ok_fixture_classifies_ok(self):
        result = self._load("subgraph_result_ok_01.json")
        assert classify_subgraph_result(result) == "ok"

    def test_empty_fixture_classifies_empty(self):
        result = self._load("subgraph_result_empty_01.json")
        assert classify_subgraph_result(result) == "empty"

    def test_truncated_fixture_classifies_truncated(self):
        result = self._load("subgraph_result_truncated_01.json")
        assert classify_subgraph_result(result) == "truncated"

    def test_nodes_present_truncated_false_is_ok(self):
        result = {"nodes": [{"id": "X", "type": "class"}], "links": [], "truncated": False}
        assert classify_subgraph_result(result) == "ok"

    def test_nodes_present_truncated_true_is_truncated(self):
        result = {"nodes": [{"id": "X", "type": "class"}], "links": [], "truncated": True}
        assert classify_subgraph_result(result) == "truncated"


# ─────────────────────────────────────────────────────────────────────────────
# 5. summarize_subgraph_for_analyst
# ─────────────────────────────────────────────────────────────────────────────

class TestSummarizeSubgraphForAnalyst:
    def _load(self, name: str) -> dict:
        return json.loads((FIXTURES / name).read_text())

    def test_ok_result_summarized(self):
        result = self._load("subgraph_result_ok_01.json")
        summary = summarize_subgraph_for_analyst(result)
        assert "nodes" in summary
        assert "links" in summary
        assert summary["investigation_id"] == "inv-001-auth-dependencies"

    def test_summary_nodes_contain_only_id_and_type(self):
        result = self._load("subgraph_result_ok_01.json")
        summary = summarize_subgraph_for_analyst(result)
        for node in summary["nodes"]:
            assert set(node.keys()) == {"id", "type"}

    def test_summary_links_contain_source_target_relation(self):
        result = self._load("subgraph_result_ok_01.json")
        summary = summarize_subgraph_for_analyst(result)
        for link in summary["links"]:
            assert "source" in link and "target" in link and "relation" in link

    def test_max_nodes_cap_applied(self):
        result = self._load("subgraph_result_ok_01.json")
        summary = summarize_subgraph_for_analyst(result, max_nodes=3)
        assert len(summary["nodes"]) <= 3

    def test_node_count_original_preserved(self):
        result = self._load("subgraph_result_ok_01.json")
        summary = summarize_subgraph_for_analyst(result, max_nodes=3)
        assert summary["node_count_original"] == len(result["nodes"])

    def test_truncated_flag_set_when_cap_applied(self):
        result = self._load("subgraph_result_ok_01.json")
        # 7 nodes, cap to 3 → should flag truncated
        summary = summarize_subgraph_for_analyst(result, max_nodes=3)
        assert summary["truncated"] is True

    def test_empty_result_summarizes_without_error(self):
        result = self._load("subgraph_result_empty_01.json")
        summary = summarize_subgraph_for_analyst(result)
        assert summary["nodes"] == []
        assert summary["links"] == []

    def test_analyst_can_cite_node_ids_from_summary(self):
        result = self._load("subgraph_result_ok_01.json")
        summary = summarize_subgraph_for_analyst(result)
        node_ids = {n["id"] for n in summary["nodes"]}
        # Analyst should be able to reference AuthController and TokenService
        assert "AuthController" in node_ids
        assert "TokenService" in node_ids

    def test_endpoint_nodes_preserve_type(self):
        result = self._load("subgraph_result_ok_01.json")
        summary = summarize_subgraph_for_analyst(result)
        endpoint_nodes = [n for n in summary["nodes"] if n["type"] == "endpoint"]
        assert len(endpoint_nodes) == 3


# ─────────────────────────────────────────────────────────────────────────────
# 6. build_investigation_context — full pipeline
# ─────────────────────────────────────────────────────────────────────────────

class TestBuildInvestigationContext:
    def _inv(self, inv_id: str, strategy: str, question: str = "test question") -> ValidatedInvestigation:
        return ValidatedInvestigation(
            investigation_id=inv_id,
            strategy=strategy,
            question=question,
            targets=["Node1"],
            depth=2,
            relations=["calls"],
        )

    def _result(self, inv_id: str, strategy: str, status: str, payload=None, message="") -> InvestigationResult:
        return InvestigationResult(
            investigation_id=inv_id,
            strategy=strategy,
            status=status,
            payload=payload,
            message=message,
        )

    def test_ok_subgraph_goes_to_evidence(self):
        ok_payload = json.loads((FIXTURES / "subgraph_result_ok_01.json").read_text())
        inv = self._inv("inv-001", "subgraph_query", "What calls AuthController?")
        result = self._result("inv-001", "subgraph_query", "ok", payload=ok_payload)
        ctx = build_investigation_context([inv], [result])
        assert len(ctx["evidence_items"]) == 1
        assert ctx["evidence_items"][0]["investigation_id"] == "inv-001"

    def test_ok_subgraph_payload_is_summarized(self):
        ok_payload = json.loads((FIXTURES / "subgraph_result_ok_01.json").read_text())
        inv = self._inv("inv-001", "subgraph_query")
        result = self._result("inv-001", "subgraph_query", "ok", payload=ok_payload)
        ctx = build_investigation_context([inv], [result])
        # summarized nodes have only id and type
        evidence_result = ctx["evidence_items"][0]["result"]
        assert "nodes" in evidence_result
        for node in evidence_result["nodes"]:
            assert set(node.keys()) == {"id", "type"}

    def test_empty_result_becomes_open_question(self):
        inv = self._inv("inv-002", "subgraph_query", "What is the webhook handler?")
        result = self._result("inv-002", "subgraph_query", "empty", message="No node found")
        ctx = build_investigation_context([inv], [result])
        assert not ctx["evidence_items"]
        assert ctx["open_questions"]
        assert any("inv-002" in q for q in ctx["open_questions"])

    def test_empty_question_appears_in_open_question(self):
        inv = self._inv("inv-002", "subgraph_query", "What is the webhook handler?")
        result = self._result("inv-002", "subgraph_query", "empty")
        ctx = build_investigation_context([inv], [result])
        question_text = " ".join(ctx["open_questions"])
        assert "webhook" in question_text.lower()

    def test_truncated_result_appears_in_both_evidence_and_open_questions(self):
        trunc_payload = json.loads((FIXTURES / "subgraph_result_truncated_01.json").read_text())
        inv = self._inv("inv-003", "subgraph_query", "Payment service graph?")
        result = self._result("inv-003", "subgraph_query", "truncated", payload=trunc_payload)
        ctx = build_investigation_context([inv], [result])
        assert ctx["evidence_items"]  # truncated result still has partial evidence
        assert any("inv-003" in q for q in ctx["open_questions"])  # and an open question

    def test_missing_result_becomes_open_question(self):
        inv = self._inv("inv-999", "inspect_files", "What is in missing file?")
        ctx = build_investigation_context([inv], [])  # no results
        assert not ctx["evidence_items"]
        assert any("inv-999" in q for q in ctx["open_questions"])

    def test_non_subgraph_ok_result_passes_payload_verbatim(self):
        inv = self._inv("inv-004", "find_tests", "What tests cover the login endpoint?")
        payload = {"tests": ["LoginControllerTest.java#testLogin"]}
        result = self._result("inv-004", "find_tests", "ok", payload=payload)
        ctx = build_investigation_context([inv], [result])
        assert ctx["evidence_items"][0]["result"] == payload

    def test_mixed_results_separated_correctly(self):
        ok_payload = json.loads((FIXTURES / "subgraph_result_ok_01.json").read_text())
        inv1 = self._inv("inv-A", "subgraph_query")
        inv2 = self._inv("inv-B", "find_tests")
        inv3 = self._inv("inv-C", "inspect_files")
        results = [
            self._result("inv-A", "subgraph_query", "ok", payload=ok_payload),
            self._result("inv-B", "find_tests", "empty", message="No tests found"),
            self._result("inv-C", "inspect_files", "error", message="File too large"),
        ]
        ctx = build_investigation_context([inv1, inv2, inv3], results)
        assert len(ctx["evidence_items"]) == 1
        assert len(ctx["open_questions"]) == 2


# ─────────────────────────────────────────────────────────────────────────────
# 7. format_results_for_analyst (legacy API backward compatibility)
# ─────────────────────────────────────────────────────────────────────────────

class TestFormatResultsForAnalystLegacy:
    def test_ok_result_goes_to_evidence(self):
        result = InvestigationResult(
            investigation_id="inv-1",
            strategy="subgraph_query",
            status="ok",
            payload={"nodes": [{"id": "X", "type": "class"}], "links": []},
        )
        ctx = format_results_for_analyst([result])
        assert len(ctx["evidence_items"]) == 1

    def test_empty_goes_to_open_questions(self):
        result = InvestigationResult(
            investigation_id="inv-2",
            strategy="find_tests",
            status="empty",
            message="No tests found",
        )
        ctx = format_results_for_analyst([result])
        assert not ctx["evidence_items"]
        assert ctx["open_questions"]


# ─────────────────────────────────────────────────────────────────────────────
# 8. build_empty_result / build_error_result helpers
# ─────────────────────────────────────────────────────────────────────────────

class TestResultBuilders:
    def _inv(self, inv_id: str = "inv-1") -> ValidatedInvestigation:
        return ValidatedInvestigation(
            investigation_id=inv_id,
            strategy="subgraph_query",
            question="q",
            targets=["N"],
            depth=1,
            relations=[],
        )

    def test_build_empty_result_status(self):
        inv = self._inv()
        r = build_empty_result(inv, "Node not found")
        assert r.status == "empty"
        assert r.investigation_id == "inv-1"
        assert r.payload is None

    def test_build_error_result_status(self):
        inv = self._inv()
        r = build_error_result(inv, "Database timeout")
        assert r.status == "error"
        assert "Database timeout" in r.message

    def test_empty_result_becomes_open_question_in_context(self):
        inv = self._inv("inv-empty")
        r = build_empty_result(inv, "Target not in graph")
        ctx = build_investigation_context([inv], [r])
        assert not ctx["evidence_items"]
        assert any("inv-empty" in q for q in ctx["open_questions"])


# ─────────────────────────────────────────────────────────────────────────────
# 9. Subgraph result schema validation
# ─────────────────────────────────────────────────────────────────────────────

class TestSubgraphResultSchemaValidation:
    def test_ok_fixture_validates_schema(self):
        from mars_docagent.contracts import validate_contract
        data = json.loads((FIXTURES / "subgraph_result_ok_01.json").read_text())
        validate_contract("subgraph_result", data)

    def test_empty_fixture_validates_schema(self):
        from mars_docagent.contracts import validate_contract
        data = json.loads((FIXTURES / "subgraph_result_empty_01.json").read_text())
        validate_contract("subgraph_result", data)

    def test_truncated_fixture_validates_schema(self):
        from mars_docagent.contracts import validate_contract
        data = json.loads((FIXTURES / "subgraph_result_truncated_01.json").read_text())
        validate_contract("subgraph_result", data)

    def test_bloque0_valid_fixture_validates(self):
        from mars_docagent.contracts import validate_contract
        data = json.loads((FIXTURES_B0 / "investigation_plan_valid_01.json").read_text())
        validate_contract("investigation_plan", data)

    def test_multi_strategy_plan_validates_schema(self):
        from mars_docagent.contracts import validate_contract
        data = json.loads((FIXTURES / "investigation_plan_multi_strategy_01.json").read_text())
        validate_contract("investigation_plan", data)
