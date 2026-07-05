from __future__ import annotations

import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from .model_profiles import estimate_cost, guard_model
from .settings import env_value


CompletionFn = Callable[..., Any]


@dataclass(frozen=True)
class LlmResponse:
    text: str
    model: str
    provider: str
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int
    cost: float
    finish_reason: str
    request_id: str
    latency_ms: int

    def to_usage_record(self, *, role: str, retries: int, schema_valid: bool | None) -> dict[str, Any]:
        return {
            "role": role,
            "model": self.model,
            "provider": self.provider,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cached_tokens": self.cached_tokens,
            "cost": round(self.cost, 8),
            "retries": retries,
            "latency_ms": self.latency_ms,
            "finish_reason": self.finish_reason,
            "request_id": self.request_id,
            "schema_valid": schema_valid,
        }


@dataclass
class OpenRouterClient:
    """Thin wrapper over an OpenAI-compatible completion function (litellm).

    ``completion_fn`` is injectable so the policy can be unit-tested without any
    network access. The default lazily binds to ``litellm.completion`` and routes
    to OpenRouter via the ``openrouter/`` model slug + OpenRouter API key.
    """

    completion_fn: CompletionFn | None = None
    api_key: str | None = None
    _fn: CompletionFn | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self.api_key = self.api_key or env_value("REPO_MANAGER_OPENROUTER_API_KEY") or os.getenv("OPENROUTER_API_KEY")

    def _resolve_fn(self) -> CompletionFn:
        if self.completion_fn is not None:
            return self.completion_fn
        if self._fn is None:
            from litellm import completion  # imported lazily to keep tests offline

            self._fn = completion
        return self._fn

    def complete(
        self,
        *,
        model: str,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int,
        timeout_seconds: int,
        response_format: dict[str, Any] | None = None,
        reasoning: str | None = None,
    ) -> LlmResponse:
        guard_model(model)
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "timeout": timeout_seconds,
        }
        if response_format is not None:
            kwargs["response_format"] = response_format
        if reasoning is not None:
            kwargs["reasoning_effort"] = reasoning
        if self.api_key and self.completion_fn is None:
            kwargs["api_key"] = self.api_key
        started = time.monotonic()
        raw = self._resolve_fn()(**kwargs)
        latency_ms = int((time.monotonic() - started) * 1000)
        return _parse_response(raw, model=model, latency_ms=latency_ms)


def _parse_response(raw: Any, *, model: str, latency_ms: int) -> LlmResponse:
    choice = _first_choice(raw)
    message = _get(choice, "message", {})
    text = _get(message, "content", "") or ""
    finish_reason = str(_get(choice, "finish_reason", "") or "")
    usage = _get(raw, "usage", {}) or {}
    prompt_tokens = int(_get(usage, "prompt_tokens", 0) or 0)
    completion_tokens = int(_get(usage, "completion_tokens", 0) or 0)
    details = _get(usage, "prompt_tokens_details", {}) or {}
    cached_tokens = int(_get(details, "cached_tokens", 0) or 0)
    hidden = _get(raw, "_hidden_params", {}) or {}
    provider = str(_get(hidden, "custom_llm_provider", "") or "openrouter")
    cost = _get(hidden, "response_cost", None)
    if cost is None:
        cost = estimate_cost(model, prompt_tokens, completion_tokens)
    request_id = str(_get(raw, "id", "") or f"req-{uuid.uuid4().hex[:12]}")
    return LlmResponse(
        text=str(text),
        model=str(_get(raw, "model", model) or model),
        provider=provider,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        cached_tokens=cached_tokens,
        cost=float(cost or 0.0),
        finish_reason=finish_reason,
        request_id=request_id,
        latency_ms=latency_ms,
    )


def _first_choice(raw: Any) -> Any:
    choices = _get(raw, "choices", []) or []
    return choices[0] if choices else {}


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)
