from __future__ import annotations

import json
from pathlib import Path

import pytest

from mars_docagent.semantic_bridge import overlay_semantic_contracts


PROJECT_ROOT = Path(__file__).parents[2]
SECURITY_REPO = Path(__file__).parent / "fixtures" / "java" / "security"
JAVA_EXECUTABLE = (
    PROJECT_ROOT
    / "semantic-frontends"
    / "java"
    / "build"
    / "install"
    / "repo-manager-java-semantic"
    / "bin"
    / "repo-manager-java-semantic"
)


def test_overlay_produces_ready_contracts_and_schemas(tmp_path: Path) -> None:
    if not JAVA_EXECUTABLE.is_file():
        pytest.skip("Java semantic frontend has not been built")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    overlay = overlay_semantic_contracts(run_dir, SECURITY_REPO, java_executable=JAVA_EXECUTABLE, timeout_seconds=60)

    assert overlay["ready"] >= 1
    matrix = json.loads((run_dir / "endpoint_contract_matrix.json").read_text())
    ready = [e for e in matrix["endpoints"] if e["publish_status"] == "ready"]
    assert ready
    # Path-agnostic: the fixture uses /api/... (not /v1/), yet it publishes.
    assert any(e["path"].startswith("/api/") for e in ready)
    assert (run_dir / "documentation_slices.json").is_file()


def test_overlay_surfaces_validation_rules_into_schemas(tmp_path: Path) -> None:
    if not JAVA_EXECUTABLE.is_file():
        pytest.skip("Java semantic frontend has not been built")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    overlay_semantic_contracts(run_dir, SECURITY_REPO, java_executable=JAVA_EXECUTABLE, timeout_seconds=60)
    catalog = json.loads((run_dir / "schema_catalog.json").read_text())["schemas"]
    # Schemas come from the semantic extraction, not the legacy "java" fallback.
    assert any(s.get("source") in {"semantic", "openapi"} for s in catalog.values())
    # Fields carry the constraints/required surfaced from validation evidence.
    fields = [f for s in catalog.values() for f in s.get("fields", [])]
    assert any("constraints" in f for f in fields)
