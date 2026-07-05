from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from mars_docagent.contracts import validate_contract
from mars_docagent.models import Endpoint, IndexedFile


def build_repo_fingerprint(
    repo_path: Path,
    indexed: list[IndexedFile],
    endpoints: list[Endpoint],
    output_dir: Path,
    *,
    snapshot_id: str,
) -> dict[str, Any]:
    languages: dict[str, int] = {}
    modules: set[str] = set()
    frameworks: set[str] = set()
    evidence: list[str] = []
    max_depth = 0
    total_bytes = 0
    for item in indexed:
        languages[item.language] = languages.get(item.language, 0) + 1
        modules.add(item.module)
        max_depth = max(max_depth, len(Path(item.path).parts))
        total_bytes += item.size_bytes
        if item.manifest:
            evidence.append(item.manifest)
            frameworks.update(_frameworks_for_manifest(item.manifest))
    public_surfaces = []
    if endpoints:
        public_surfaces.append({"kind": "rest_api", "count": len(endpoints), "artifact": "api_inventory.json"})
    fingerprint = {
        "schema_version": "1.0",
        "repository": {
            "name": repo_path.resolve().name,
            "snapshot_id": snapshot_id,
            "total_files": len(indexed),
            "total_bytes": total_bytes,
            "max_depth": max_depth,
        },
        "languages": dict(sorted(languages.items())),
        "frameworks": sorted(frameworks),
        "modules": sorted(modules),
        "public_surfaces": public_surfaces,
        "evidence": sorted(set(evidence)),
        "warnings": [],
    }
    validate_contract("repo_fingerprint", fingerprint)
    (output_dir / "repo_fingerprint.json").write_text(
        json.dumps(fingerprint, indent=2, ensure_ascii=True),
        encoding="utf-8",
    )
    return fingerprint


def _frameworks_for_manifest(path: str) -> set[str]:
    name = Path(path).name
    if name in {"pom.xml", "build.gradle", "build.gradle.kts"}:
        return {"jvm"}
    if name == "package.json":
        return {"node"}
    if name in {"pyproject.toml", "requirements.txt"}:
        return {"python"}
    if name == "go.mod":
        return {"go"}
    if name.startswith(("openapi.", "swagger.")):
        return {"openapi"}
    return set()
