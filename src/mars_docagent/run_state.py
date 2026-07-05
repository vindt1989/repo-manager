from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mars_docagent.models import IndexedFile


def write_run_state(
    output_dir: Path,
    *,
    run_id: str,
    repo_path: Path,
    phase: int,
    indexed: list[IndexedFile],
    completed_slices: list[str] | None = None,
    failed_slices: list[dict[str, Any]] | None = None,
    pending_slices: list[str] | None = None,
) -> dict[str, Any]:
    hashes = {item.path: item.sha256 for item in indexed}
    state = {
        "run_id": run_id,
        "repo_path": str(repo_path),
        "updated_at": datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "last_successful_phase": phase,
        "input_hashes": hashes,
        "completed_slices": completed_slices or [],
        "failed_slices": failed_slices or [],
        "pending_slices": pending_slices or [],
        "resume_policy": {
            "skip_index_when_hashes_match": True,
            "skip_graph_when_inputs_match": True,
            "retry_failed_slices_only": True,
        },
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "run_state.json").write_text(json.dumps(state, indent=2, ensure_ascii=True), encoding="utf-8")
    (output_dir / "last_successful_phase").write_text(str(phase), encoding="utf-8")
    (output_dir / "completed_slices.json").write_text(json.dumps({"slices": completed_slices or []}, indent=2, ensure_ascii=True), encoding="utf-8")
    (output_dir / "failed_slices.json").write_text(json.dumps({"slices": failed_slices or []}, indent=2, ensure_ascii=True), encoding="utf-8")
    (output_dir / "pending_slices.json").write_text(json.dumps({"slices": pending_slices or []}, indent=2, ensure_ascii=True), encoding="utf-8")
    return state
