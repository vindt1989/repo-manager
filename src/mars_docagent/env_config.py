from __future__ import annotations

import os
from pathlib import Path


def load_env_file(path: Path | None = None, *, override: bool = False) -> dict[str, str]:
    """Load KEY=VALUE pairs from a .env file into ``os.environ``.

    Minimal, dependency-free loader. Existing environment values win unless
    ``override`` is set. Returns the variables that were applied.
    """
    if path is None:
        path = _discover()
    applied: dict[str, str] = {}
    if path is None or not path.is_file():
        return applied
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export ") :].strip()
        value = value.strip().strip('"').strip("'")
        if not key:
            continue
        if override or key not in os.environ:
            os.environ[key] = value
            applied[key] = value
    return applied


def _discover() -> Path | None:
    here = Path.cwd()
    for directory in (here, *here.parents):
        candidate = directory / ".env"
        if candidate.is_file():
            return candidate
    return None
