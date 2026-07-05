from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .contracts import load_contract
from .model_profiles import ModelProfile, resolve_profile
from .openrouter_client import LlmResponse, OpenRouterClient
from .structured_output import parse_contract_json


# Structural 4xx responses are deterministic failures and must not be retried.
NON_RETRYABLE_STATUS = {400, 401, 403, 404, 405, 406, 415, 422}
RETRYABLE_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}
RETRYABLE_MARKERS = (
    "timeout",
    "ratelimit",
    "rate_limit",
    "serviceunavailable",
    "service_unavailable",
    "apiconnection",
    "internalserver",
    "overloaded",
)


class BudgetExceededError(RuntimeError):
    """Raised when a configured cost or elapsed-time budget is exhausted."""


class StructuredOutputError(RuntimeError):
    """Raised when valid schema-conforming JSON could not be obtained."""


@dataclass
class CostLedger:
    records: list[dict[str, Any]] = field(default_factory=list)

    @property
    def total_cost(self) -> float:
        return sum(float(record.get("cost", 0.0)) for record in self.records)

    def record(self, entry: dict[str, Any]) -> None:
        self.records.append(entry)

    def write(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": "1.0",
            "total_cost": round(self.total_cost, 8),
            "call_count": len(self.records),
            "calls": self.records,
        }
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


@dataclass
class RetryPolicy:
    max_attempts: int = 4
    base_delay_seconds: float = 1.0
    max_delay_seconds: float = 30.0

    def delay_for(self, attempt: int, retry_after: float | None) -> float:
        if retry_after is not None:
            return min(retry_after, self.max_delay_seconds)
        return min(self.base_delay_seconds * (2 ** attempt), self.max_delay_seconds)


@dataclass
class LlmPolicy:
    client: OpenRouterClient
    retry: RetryPolicy = field(default_factory=RetryPolicy)
    ledger: CostLedger = field(default_factory=CostLedger)
    max_cost: float | None = None
    max_elapsed_seconds: float | None = None
    sleep: Callable[[float], None] = time.sleep
    _started: float = field(default_factory=time.monotonic, init=False)

    def run(
        self,
        role: str,
        *,
        system: str,
        user: str,
        escalate: bool = False,
        response_format: dict[str, Any] | None = None,
        env: dict[str, str] | None = None,
        schema_valid: bool | None = None,
    ) -> LlmResponse:
        profile = resolve_profile("escalation" if escalate else role, env)
        self._check_budget()
        response, retries = self._call_with_retries(profile, system, user, response_format)
        self.ledger.record(response.to_usage_record(role=role, retries=retries, schema_valid=schema_valid))
        return response

    def run_structured(
        self,
        role: str,
        *,
        contract_name: str,
        system: str,
        user: str,
        escalate: bool = False,
        deterministic_defaults: dict[str, Any] | None = None,
        repair_attempts: int = 2,
        env: dict[str, str] | None = None,
    ) -> tuple[dict[str, Any], LlmResponse]:
        profile = resolve_profile("escalation" if escalate else role, env)
        response_format = _json_schema_format(contract_name)
        prompt = user
        last_response: LlmResponse | None = None
        last_error = ""
        for attempt in range(repair_attempts + 1):
            self._check_budget()
            response, retries = self._call_with_retries(profile, system, prompt, response_format)
            last_response = response
            try:
                data = parse_contract_json(
                    response.text,
                    contract_name,
                    deterministic_defaults=deterministic_defaults,
                )
                self.ledger.record(response.to_usage_record(role=role, retries=retries, schema_valid=True))
                return data, response
            except ValueError as exc:
                last_error = str(exc)[:600]
                self.ledger.record(response.to_usage_record(role=role, retries=retries, schema_valid=False))
                # Never brace-patch a truncated/invalid payload; request a fresh,
                # compact response that conforms to the schema (§19.3).
                prompt = (
                    f"{user}\n\nYour previous response was not valid {contract_name} JSON. "
                    f"Error: {last_error}. Return only the {contract_name} object at the JSON "
                    "root, compact, with no commentary or wrapper keys."
                )
        raise StructuredOutputError(
            f"could not obtain valid {contract_name} JSON after {repair_attempts + 1} attempts: {last_error}"
        )

    def _call_with_retries(
        self,
        profile: ModelProfile,
        system: str,
        user: str,
        response_format: dict[str, Any] | None,
    ) -> tuple[LlmResponse, int]:
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        last_exc: Exception | None = None
        for attempt in range(self.retry.max_attempts):
            self._check_budget()
            try:
                response = self.client.complete(
                    model=profile.model,
                    messages=messages,
                    temperature=profile.temperature,
                    max_tokens=profile.max_tokens,
                    timeout_seconds=profile.timeout_seconds,
                    response_format=response_format,
                    reasoning=profile.reasoning,
                )
                return response, attempt
            except Exception as exc:  # noqa: BLE001 — classified below
                last_exc = exc
                if not _is_retryable(exc) or attempt == self.retry.max_attempts - 1:
                    raise
                self.sleep(self.retry.delay_for(attempt, _retry_after(exc)))
        raise last_exc if last_exc else RuntimeError("LLM call failed without exception")

    def _check_budget(self) -> None:
        if self.max_cost is not None and self.ledger.total_cost > self.max_cost:
            raise BudgetExceededError(f"cost budget exceeded: {self.ledger.total_cost:.4f} > {self.max_cost:.4f}")
        if self.max_elapsed_seconds is not None and (time.monotonic() - self._started) > self.max_elapsed_seconds:
            raise BudgetExceededError("elapsed-time budget exceeded")


def _json_schema_format(contract_name: str) -> dict[str, Any]:
    return {
        "type": "json_schema",
        "json_schema": {
            "name": contract_name,
            "schema": load_contract(contract_name),
            "strict": True,
        },
    }


def _status_code(exc: Exception) -> int | None:
    for attr in ("status_code", "http_status", "code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    return None


def _is_retryable(exc: Exception) -> bool:
    status = _status_code(exc)
    if status is not None:
        if status in NON_RETRYABLE_STATUS:
            return False
        if status in RETRYABLE_STATUS or status >= 500:
            return True
        return False
    name = type(exc).__name__.lower()
    return any(marker in name for marker in RETRYABLE_MARKERS)


def _retry_after(exc: Exception) -> float | None:
    value = getattr(exc, "retry_after", None)
    if isinstance(value, (int, float)):
        return float(value)
    headers = getattr(exc, "headers", None) or {}
    if isinstance(headers, dict):
        raw = headers.get("retry-after") or headers.get("Retry-After")
        try:
            return float(raw) if raw is not None else None
        except (TypeError, ValueError):
            return None
    return None
