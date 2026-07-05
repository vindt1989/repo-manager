from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable

from mars_docagent.models import EndpointContract, IndexedFile


def canonical_hash(value: object) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def write_repo_snapshot(
    output_dir: Path,
    repo_path: Path,
    indexed: Iterable[IndexedFile],
) -> dict[str, Any]:
    files = [
        {"path": item.path, "sha256": item.sha256, "size_bytes": item.size_bytes}
        for item in sorted(indexed, key=lambda value: value.path)
    ]
    snapshot = {
        "schema_version": "1.0",
        "repository": repo_path.resolve().name,
        "repo_path": str(repo_path.resolve()),
        "snapshot_id": canonical_hash(files),
        "created_at": datetime.now(UTC).isoformat(),
        "file_count": len(files),
        "files": files,
    }
    _write_json(output_dir / "repo_snapshot.json", snapshot)
    return snapshot


def verify_repo_snapshot(snapshot: dict[str, Any], repo_path: Path) -> dict[str, Any]:
    expected = {str(item["path"]): str(item["sha256"]) for item in snapshot.get("files", [])}
    changed: list[str] = []
    missing: list[str] = []
    for relative, digest in expected.items():
        path = repo_path / relative
        if not path.is_file():
            missing.append(relative)
            continue
        if _file_hash(path) != digest:
            changed.append(relative)
    return {
        "ok": not changed and not missing,
        "snapshot_id": snapshot.get("snapshot_id"),
        "changed_files": sorted(changed),
        "missing_files": sorted(missing),
    }


def write_contract_snapshot(output_dir: Path, contracts: Iterable[EndpointContract]) -> dict[str, Any]:
    rows = [item.to_dict() for item in sorted(contracts, key=lambda value: value.endpoint_id)]
    snapshot = {
        "schema_version": "1.0",
        "contract_version": canonical_hash(rows),
        "created_at": datetime.now(UTC).isoformat(),
        "endpoint_ids": [item["endpoint_id"] for item in rows],
        "ready_endpoint_ids": [item["endpoint_id"] for item in rows if item["publish_status"] == "ready"],
        "contracts": rows,
    }
    _write_json(output_dir / "contract_snapshot.json", snapshot)
    return snapshot


def load_contract_snapshot(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    expected = canonical_hash(sorted(data.get("contracts", []), key=lambda item: str(item.get("endpoint_id"))))
    if expected != data.get("contract_version"):
        raise ValueError("contract snapshot hash mismatch")
    return data


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=True), encoding="utf-8")
