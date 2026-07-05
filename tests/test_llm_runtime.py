from __future__ import annotations

from mars_docagent.llm_runtime import connection_kwargs


def test_openrouter_api_key_is_passed_through(monkeypatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    assert connection_kwargs() == {"api_key": "sk-or-test"}


def test_no_local_base_is_configured(monkeypatch) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("MARS_LLM_API_BASE", "http://127.0.0.1:8080/v1")
    # Repo Manager 1.0 must not route to a local llama.cpp server.
    assert connection_kwargs() == {}
