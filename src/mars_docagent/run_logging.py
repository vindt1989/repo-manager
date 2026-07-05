from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


_LOCK = threading.Lock()


def append_run_log(run_dir: Path, event: dict[str, Any]) -> None:
    row = {"ts": event.get("ts") or datetime.now(UTC).isoformat(), **event}
    path = run_dir / "run-log.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with _LOCK:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=True) + "\n")


def read_run_logs(run_dir: Path, *, limit: int = 2000) -> list[dict[str, Any]]:
    path = run_dir / "run-log.jsonl"
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8").splitlines()[-limit:]:
        try:
            rows.append(json.loads(raw))
        except json.JSONDecodeError:
            rows.append({"type": "raw", "message": raw})
    return rows
