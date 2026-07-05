from __future__ import annotations

import os
from collections.abc import Mapping


def env_value(name: str, default: str | None = None, *, env: Mapping[str, str] | None = None) -> str | None:
    """Read Repo Manager env vars with temporary MARS_* compatibility."""
    source = env if env is not None else os.environ
    value = source.get(name)
    if value is not None and str(value).strip():
        return value
    legacy_name = _legacy_name(name)
    if legacy_name:
        value = source.get(legacy_name)
        if value is not None and str(value).strip():
            return value
    return default


def int_env(name: str, default: int, *, env: Mapping[str, str] | None = None) -> int:
    raw = env_value(name, None, env=env)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def float_env(name: str, default: float, *, env: Mapping[str, str] | None = None) -> float:
    raw = env_value(name, None, env=env)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _legacy_name(name: str) -> str | None:
    if name.startswith("REPO_MANAGER_"):
        return "MARS_" + name[len("REPO_MANAGER_") :]
    return None

