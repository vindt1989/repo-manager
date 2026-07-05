from __future__ import annotations

import os
import time
from typing import Any

from .settings import env_value


# Transient OpenRouter/provider failures that should be retried (network drops,
# rate limits, 5xx). Structural 4xx (bad request, auth, not found) are not.
_RETRYABLE_MARKERS = (
    "timeout",
    "ratelimit",
    "rate_limit",
    "serviceunavailable",
    "service_unavailable",
    "apiconnection",
    "internalserver",
    "overloaded",
    "incomplete",
    "chunked",
    "peer closed",
    "connection reset",
    "apierror",
)
_NON_RETRYABLE_STATUS = {400, 401, 403, 404, 405, 406, 415, 422}


def _is_retryable(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        if status in _NON_RETRYABLE_STATUS:
            return False
        if status == 429 or status >= 500:
            return True
    blob = f"{type(exc).__name__} {exc}".lower()
    return any(marker in blob for marker in _RETRYABLE_MARKERS)


class CompletionTimeout(Exception):
    """Raised when a single LLM call exceeds the hard wall-clock ceiling."""


def completion_with_retry(*, max_retries: int = 3, base_delay: float = 1.5, **kwargs: Any) -> Any:
    """Call litellm.completion, retrying transient provider/network failures.

    A single dropped connection or 5xx must never crash a whole run; structural
    4xx errors are raised immediately. Each attempt is also guarded by a hard
    wall-clock ceiling so a half-open socket can never hang the run for hours
    (litellm's own timeout does not always fire on stalled connections).
    """
    import concurrent.futures

    import litellm
    from litellm import completion

    # The doc agent's only egress is the OpenRouter API. Disable litellm's
    # outbound telemetry so no other host is contacted.
    litellm.telemetry = False

    ceiling = float(kwargs.get("timeout") or 240) + 30.0
    last_exc: Exception | None = None
    for attempt in range(max_retries):
        # NOTE: do not use ``with ThreadPoolExecutor`` — its __exit__ calls
        # shutdown(wait=True), which would block on a hung socket thread and
        # re-introduce the very hang this guard prevents. We abandon the worker.
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        try:
            future = pool.submit(completion, **kwargs)
            try:
                result = future.result(timeout=ceiling)
                pool.shutdown(wait=False)
                return result
            except concurrent.futures.TimeoutError as exc:
                pool.shutdown(wait=False, cancel_futures=True)
                raise CompletionTimeout(f"LLM call exceeded {ceiling:.0f}s") from exc
        except Exception as exc:  # noqa: BLE001 — classified by _is_retryable
            pool.shutdown(wait=False)
            last_exc = exc
            if attempt == max_retries - 1 or not _is_retryable(exc):
                raise
            time.sleep(min(base_delay * (2 ** attempt), 20.0))
    raise last_exc if last_exc else RuntimeError("completion failed without exception")


def connection_kwargs() -> dict[str, Any]:
    """Connection kwargs for litellm.

    Repo Manager uses OpenRouter exclusively (no local llama.cpp). litellm reads
    ``OPENROUTER_API_KEY`` from the environment for ``openrouter/`` models; we
    pass it explicitly when present so the routing is unambiguous.
    """
    kwargs: dict[str, Any] = {}
    api_key = env_value("REPO_MANAGER_OPENROUTER_API_KEY") or os.getenv("OPENROUTER_API_KEY")
    if api_key:
        kwargs["api_key"] = api_key
    return kwargs
