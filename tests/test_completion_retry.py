from __future__ import annotations

import sys
import types

import pytest


def _install_fake_litellm(monkeypatch, script):
    calls = {"n": 0}

    def completion(**kwargs):
        i = calls["n"]
        calls["n"] += 1
        item = script[i]
        if isinstance(item, Exception):
            raise item
        return item

    module = types.ModuleType("litellm")
    module.completion = completion
    monkeypatch.setitem(sys.modules, "litellm", module)
    return calls


class _Transient(Exception):
    def __str__(self):
        return "peer closed connection without sending complete message body (incomplete chunked read)"


class _Structural(Exception):
    status_code = 400


def test_retries_transient_then_succeeds(monkeypatch):
    from mars_docagent.llm_runtime import completion_with_retry

    calls = _install_fake_litellm(monkeypatch, [_Transient(), {"ok": True}])
    monkeypatch.setattr("mars_docagent.llm_runtime.time.sleep", lambda *_: None)
    result = completion_with_retry(model="openrouter/x", messages=[])
    assert result == {"ok": True}
    assert calls["n"] == 2


def test_does_not_retry_structural_4xx(monkeypatch):
    from mars_docagent.llm_runtime import completion_with_retry

    calls = _install_fake_litellm(monkeypatch, [_Structural(), {"ok": True}])
    monkeypatch.setattr("mars_docagent.llm_runtime.time.sleep", lambda *_: None)
    with pytest.raises(_Structural):
        completion_with_retry(model="openrouter/x", messages=[])
    assert calls["n"] == 1


def test_gives_up_after_max_retries(monkeypatch):
    from mars_docagent.llm_runtime import completion_with_retry

    calls = _install_fake_litellm(monkeypatch, [_Transient(), _Transient(), _Transient()])
    monkeypatch.setattr("mars_docagent.llm_runtime.time.sleep", lambda *_: None)
    with pytest.raises(_Transient):
        completion_with_retry(model="openrouter/x", messages=[], max_retries=3)
    assert calls["n"] == 3


def test_canonical_known_path_tolerates_brace_typo():
    from mars_docagent.llm_writer import _canonical_known_path
    allowed = {"/v1/payments/{client_trx_id}", "/v1/payments"}
    assert _canonical_known_path("/v1/payments/{client_trx_id", allowed) == "/v1/payments/{client_trx_id}"
    assert _canonical_known_path("/v1/payments/{client_trx_id}", allowed) == "/v1/payments/{client_trx_id}"
    assert _canonical_known_path("/v1/invented/{x}", allowed) is None
