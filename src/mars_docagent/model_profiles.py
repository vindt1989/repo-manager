from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping

from .settings import env_value, int_env

# Approved OpenRouter models. Qwen/local/free are forbidden in production.
FLASH_MODEL = "openrouter/deepseek/deepseek-v4-flash"
PRO_MODEL = "openrouter/deepseek/deepseek-v4-pro"

# Substrings that mark a model as forbidden for production.
FORBIDDEN_MARKERS = (
    "qwen",
    "qwen2.5-coder-local",
    "openrouter/free",
    "/free",
    "llama.cpp",
    "llamacpp",
    "127.0.0.1",
    "localhost",
)

# OpenRouter approved pricing (USD per 1M tokens), verified 2026-06-22 (§2.2).
MODEL_PRICING = {
    FLASH_MODEL: {"input": 0.09, "output": 0.18},
    PRO_MODEL: {"input": 0.435, "output": 0.87},
}

# Role -> (env var, reasoning effort, temperature, max_tokens, timeout seconds).
# Output budgets are sized for DeepSeek V4 (≈1M context, large outputs); the old
# 8000-token blocks from the local Qwen era are far too small here. Override per
# role via env if a deployment needs to cap spend.
ROLE_DEFAULTS = {
    "explorer": ("REPO_MANAGER_EXPLORER_MODEL", "high", 0.2, 16000, 180),
    "analyst": ("REPO_MANAGER_ANALYST_MODEL", "high", 0.2, 32000, 300),
    "slicer": ("REPO_MANAGER_SLICER_MODEL", "high", 0.2, 32000, 300),
    "writer": ("REPO_MANAGER_WRITER_MODEL", "medium", 0.3, 32000, 300),
    "reviewer": ("REPO_MANAGER_REVIEWER_MODEL", "high", 0.1, 16000, 180),
    "escalation": ("REPO_MANAGER_ESCALATION_MODEL", "high", 0.2, 32000, 360),
}
ESCALATION_ROLE = "escalation"


class ForbiddenModelError(ValueError):
    """Raised when a configured model is not an approved OpenRouter model."""


@dataclass(frozen=True)
class ModelProfile:
    role: str
    model: str
    reasoning: str
    temperature: float
    max_tokens: int
    timeout_seconds: int

    @property
    def is_escalation(self) -> bool:
        return self.role == ESCALATION_ROLE


def guard_model(model: str) -> str:
    normalized = (model or "").strip().lower()
    if not normalized:
        raise ForbiddenModelError("model must be configured")
    for marker in FORBIDDEN_MARKERS:
        if marker in normalized:
            raise ForbiddenModelError(f"forbidden model for Repo Manager: {model!r} (matched {marker!r})")
    if not normalized.startswith("openrouter/"):
        raise ForbiddenModelError(f"model must be an OpenRouter slug: {model!r}")
    return model


def resolve_profile(role: str, env: Mapping[str, str] | None = None) -> ModelProfile:
    if role not in ROLE_DEFAULTS:
        raise KeyError(f"unknown LLM role: {role}")
    env = env if env is not None else os.environ
    env_var, reasoning, temperature, max_tokens, timeout = ROLE_DEFAULTS[role]
    default_model = PRO_MODEL if role == ESCALATION_ROLE else FLASH_MODEL
    model = env_value(env_var, default_model, env=env) or default_model
    max_tokens = int_env(f"REPO_MANAGER_{role.upper()}_MAX_TOKENS", max_tokens, env=env)
    timeout = int_env(f"REPO_MANAGER_{role.upper()}_TIMEOUT", timeout, env=env)
    return ModelProfile(
        role=role,
        model=guard_model(model),
        reasoning=reasoning,
        temperature=temperature,
        max_tokens=max_tokens,
        timeout_seconds=timeout,
    )


def resolve_all_profiles(env: Mapping[str, str] | None = None) -> dict[str, ModelProfile]:
    return {role: resolve_profile(role, env) for role in ROLE_DEFAULTS}


def estimate_cost(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    pricing = MODEL_PRICING.get(model)
    if not pricing:
        return 0.0
    return (prompt_tokens * pricing["input"] + completion_tokens * pricing["output"]) / 1_000_000
