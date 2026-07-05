from __future__ import annotations

import json
from pathlib import Path

import pytest

from mars_docagent.llm_policy import (
    BudgetExceededError,
    CostLedger,
    LlmPolicy,
    RetryPolicy,
    StructuredOutputError,
)
from mars_docagent.model_profiles import (
    FLASH_MODEL,
    PRO_MODEL,
    ForbiddenModelError,
    estimate_cost,
    resolve_profile,
)
from mars_docagent.openrouter_client import OpenRouterClient


def make_response(content: str, *, model: str = FLASH_MODEL, prompt=120, completion=80, cost=0.001):
    return {
        "id": "gen-abc123",
        "model": model,
        "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "prompt_tokens_details": {"cached_tokens": 10},
        },
        "_hidden_params": {"custom_llm_provider": "openrouter", "response_cost": cost},
    }


class _Status429(Exception):
    status_code = 429


class _Status400(Exception):
    status_code = 400


class FakeCompletion:
    def __init__(self, script):
        self.script = list(script)
        self.calls: list[dict] = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


# --- model_profiles -------------------------------------------------------


def test_resolve_profile_defaults_to_flash_and_escalation_to_pro():
    flash = resolve_profile("explorer", env={})
    assert flash.model == FLASH_MODEL
    assert flash.reasoning == "high"
    assert resolve_profile("escalation", env={}).model == PRO_MODEL


def test_resolve_profile_reads_env_override():
    profile = resolve_profile("writer", env={"MARS_WRITER_MODEL": "openrouter/deepseek/deepseek-v4-pro"})
    assert profile.model == PRO_MODEL
    assert profile.reasoning == "medium"


def test_forbidden_models_are_rejected():
    for bad in ("openai/qwen2.5-coder-local", "openrouter/free", "http://127.0.0.1:8080"):
        with pytest.raises(ForbiddenModelError):
            resolve_profile("explorer", env={"MARS_EXPLORER_MODEL": bad})


def test_estimate_cost_uses_published_pricing():
    cost = estimate_cost(FLASH_MODEL, 1_000_000, 1_000_000)
    assert cost == pytest.approx(0.09 + 0.18)


# --- client ---------------------------------------------------------------


def test_client_persists_model_provider_and_usage():
    client = OpenRouterClient(completion_fn=FakeCompletion([make_response("hello")]))
    response = client.complete(
        model=FLASH_MODEL,
        messages=[{"role": "user", "content": "hi"}],
        temperature=0.2,
        max_tokens=100,
        timeout_seconds=30,
    )
    assert response.text == "hello"
    assert response.model == FLASH_MODEL
    assert response.provider == "openrouter"
    assert response.prompt_tokens == 120
    assert response.cached_tokens == 10
    assert response.request_id == "gen-abc123"
    assert response.cost == pytest.approx(0.001)


# --- policy retries -------------------------------------------------------


def test_policy_retries_on_429_then_succeeds():
    fake = FakeCompletion([_Status429(), make_response("ok")])
    policy = LlmPolicy(
        client=OpenRouterClient(completion_fn=fake),
        retry=RetryPolicy(max_attempts=4, base_delay_seconds=0.0),
        sleep=lambda _: None,
    )
    response = policy.run("explorer", system="s", user="u", env={})
    assert response.text == "ok"
    assert len(fake.calls) == 2
    assert policy.ledger.records[0]["retries"] == 1


def test_policy_does_not_retry_structural_4xx():
    fake = FakeCompletion([_Status400(), make_response("never")])
    policy = LlmPolicy(client=OpenRouterClient(completion_fn=fake), sleep=lambda _: None)
    with pytest.raises(_Status400):
        policy.run("explorer", system="s", user="u", env={})
    assert len(fake.calls) == 1


# --- structured output ----------------------------------------------------


def _valid_security_contract_json() -> str:
    return json.dumps(
        {
            "endpoint_method": "GET",
            "endpoint_path": "/x",
            "handler_symbol_id": "java:X.get()",
            "authentication_mechanism": "basic",
            "supported_mechanisms": ["basic"],
            "authenticated": True,
            "public": False,
            "authorization": {"kind": "authenticated_only", "values": []},
            "required_headers": [],
            "status": "observed",
            "evidence": ["e:1"],
        }
    )


def test_run_structured_repairs_malformed_json():
    fake = FakeCompletion([make_response("{ this is not json"), make_response(_valid_security_contract_json())])
    policy = LlmPolicy(client=OpenRouterClient(completion_fn=fake), sleep=lambda _: None)
    data, response = policy.run_structured(
        "reviewer",
        contract_name="security_contract_v24",
        system="s",
        user="u",
        env={},
    )
    assert data["endpoint_method"] == "GET"
    assert len(fake.calls) == 2
    assert [r["schema_valid"] for r in policy.ledger.records] == [False, True]


def test_run_structured_raises_when_never_valid():
    fake = FakeCompletion([make_response("nope"), make_response("still nope"), make_response("bad")])
    policy = LlmPolicy(client=OpenRouterClient(completion_fn=fake), sleep=lambda _: None)
    with pytest.raises(StructuredOutputError):
        policy.run_structured(
            "reviewer",
            contract_name="security_contract_v24",
            system="s",
            user="u",
            repair_attempts=2,
            env={},
        )


# --- budgets and ledger ---------------------------------------------------


def test_cost_budget_is_enforced():
    fake = FakeCompletion([make_response("a", cost=0.5), make_response("b", cost=0.5)])
    policy = LlmPolicy(
        client=OpenRouterClient(completion_fn=fake),
        max_cost=0.3,
        sleep=lambda _: None,
    )
    policy.run("explorer", system="s", user="u", env={})
    with pytest.raises(BudgetExceededError):
        policy.run("explorer", system="s", user="u", env={})


def test_ledger_writes_usage_report(tmp_path: Path):
    ledger = CostLedger()
    fake = FakeCompletion([make_response("a")])
    policy = LlmPolicy(client=OpenRouterClient(completion_fn=fake), ledger=ledger, sleep=lambda _: None)
    policy.run("analyst", system="s", user="u", env={})
    out = tmp_path / "llm_usage.json"
    ledger.write(out)
    payload = json.loads(out.read_text())
    assert payload["schema_version"] == "1.0"
    assert payload["call_count"] == 1
    assert payload["calls"][0]["model"] == FLASH_MODEL
    assert payload["calls"][0]["provider"] == "openrouter"
