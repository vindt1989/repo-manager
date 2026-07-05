from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from mars_docagent.graphify_adapter import _write_boundary_map, merge_graphify_enrichment, normalize_graphify_graph, run_graphify_optional
from mars_docagent.cli import analyze_repository


FIXTURE = Path(__file__).parent / "fixtures" / "java-api"


def test_structural_graph_is_written_by_default(tmp_path: Path) -> None:
    result = analyze_repository(FIXTURE, tmp_path)
    graph = json.loads((Path(result["run_dir"]) / "structural_graph.json").read_text(encoding="utf-8"))

    assert graph["provider"] == "mars"
    assert graph["summary"]["files"] >= 12
    assert graph["summary"]["endpoints"] == 6
    assert any(link["relation"] == "declares_endpoint" for link in graph["links"])


def test_graphify_adapter_removes_duplicates_and_reports_dangling_links() -> None:
    raw = {
        "nodes": [
            {"id": "/tmp/repo/src/A.java", "type": "code", "path": "/tmp/repo/src/A.java"},
            {"id": "/tmp/repo/src/B.java", "type": "code", "path": "/tmp/repo/src/B.java"},
        ],
        "links": [
            {"source": "/tmp/repo/src/A.java", "target": "/tmp/repo/src/B.java", "relation": "calls", "confidence": "EXTRACTED"},
            {"source": "/tmp/repo/src/A.java", "target": "/tmp/repo/src/B.java", "relation": "calls", "confidence": "EXTRACTED"},
            {"source": "/tmp/repo/src/A.java", "target": "external.Symbol", "relation": "references", "confidence": "INFERRED"},
        ],
    }

    normalized = normalize_graphify_graph(raw, repo_root=Path("/tmp/repo"))
    summary = normalized["summary"]

    assert summary["links"] == 2
    assert summary["duplicate_links_removed"] == 1
    assert summary["dangling_links"] == 1
    assert summary["relations"]["calls"] == 1
    assert summary["relations"]["references"] == 1
    assert normalized["graph"]["nodes"][0]["path"] == "src/A.java"


def test_graphify_symbol_ids_are_mapped_back_to_source_files(tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    source_path = "module/src/main/java/example/api/ItemsApiResource.java"
    (run / "structural_graph.json").write_text(
        json.dumps(
            {
                "nodes": [{"id": "file:items", "type": "file", "path": source_path}],
                "links": [],
                "summary": {"nodes": 1, "links": 0},
            }
        ),
        encoding="utf-8",
    )
    (run / "graphify_graph_normalized.json").write_text(
        json.dumps(
            {
                "nodes": [
                    {"id": "api_itemsapiresource", "type": "class", "label": "ItemsApiResource", "path": ""},
                    {"id": "itemsservice", "type": "class", "label": "ItemsService", "path": ""}
                ],
                "links": [{"source": "api_itemsapiresource", "target": "itemsservice", "relation": "calls"}],
            }
        ),
        encoding="utf-8",
    )
    (run / "endpoint_dependency_map.json").write_text(
        json.dumps({"endpoints": {"GET /v1/items": {"source_file": source_path, "incoming": [], "outgoing": []}}}),
        encoding="utf-8",
    )
    with __import__("sqlite3").connect(run / "dependencies.sqlite") as conn:
        conn.execute("create table dependencies(source text, target text, relation text, provider text, confidence text)")

    enrichment = merge_graphify_enrichment(run)
    dependency_map = json.loads((run / "endpoint_dependency_map.json").read_text(encoding="utf-8"))

    assert enrichment["mapped_files"] == 1
    assert enrichment["endpoints_enriched"] == 1
    assert enrichment["usable"] is True
    assert dependency_map["endpoints"]["GET /v1/items"]["graphify_enriched"] is True


def test_hybrid_graph_provider_falls_back_when_graphify_is_missing(tmp_path: Path) -> None:
    with patch("mars_docagent.graphify_adapter._resolve_executable", return_value=None):
        result = analyze_repository(FIXTURE, tmp_path, graph_provider="hybrid", graphify_bin="missing-graphify-for-test")
    run_dir = Path(result["run_dir"])
    summary = json.loads((run_dir / "graphify_summary.json").read_text(encoding="utf-8"))

    assert result["graphify_status"] == "not_available"
    assert result["graphify_links"] == 0
    assert summary["valid"] is False
    assert (run_dir / "structural_graph.json").exists()


def test_graphify_resolves_executable_next_to_active_python(tmp_path: Path) -> None:
    fake_python = tmp_path / "venv" / "bin" / "python"
    fake_python.parent.mkdir(parents=True)
    fake_python.write_text("", encoding="utf-8")
    fake_graphify = fake_python.parent / "graphify"
    fake_graphify.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_graphify.chmod(0o755)

    with patch("mars_docagent.graphify_adapter.shutil.which", return_value=None), patch(
        "mars_docagent.graphify_adapter.sys.executable", str(fake_python)
    ):
        from mars_docagent.graphify_adapter import _resolve_executable

        assert _resolve_executable("graphify") == str(fake_graphify)


def test_hybrid_graph_provider_normalizes_fake_graphify_output(tmp_path: Path) -> None:
    fake_bin = tmp_path / "fake-graphify"
    fake_bin.write_text(
        """#!/usr/bin/env python3
import json
import sys
from pathlib import Path
repo = Path(sys.argv[2])
out = repo / "graphify-out"
out.mkdir()
(out / "graph.json").write_text(json.dumps({
    "nodes": [
        {"id": str(repo / "src/A.java"), "type": "code", "path": str(repo / "src/A.java")},
        {"id": str(repo / "src/B.java"), "type": "code", "path": str(repo / "src/B.java")}
    ],
    "links": [
        {"source": str(repo / "src/A.java"), "target": str(repo / "src/B.java"), "relation": "calls", "confidence": "EXTRACTED"}
    ]
}))
""",
        encoding="utf-8",
    )
    fake_bin.chmod(fake_bin.stat().st_mode | 0o111)

    result = analyze_repository(FIXTURE, tmp_path / "vault", graph_provider="hybrid", graphify_bin=str(fake_bin))
    run_dir = Path(result["run_dir"])
    summary = json.loads((run_dir / "graphify_summary.json").read_text(encoding="utf-8"))
    normalized = json.loads((run_dir / "graphify_graph_normalized.json").read_text(encoding="utf-8"))

    assert result["graphify_status"] == "ok"
    assert result["graphify_links"] == 1
    assert summary["valid"] is True
    assert normalized["links"][0]["relation"] == "calls"
    assert not any(str(FIXTURE) in json.dumps(node) for node in normalized["nodes"])


def test_graphify_recursively_chunks_after_full_scope_failure(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    for index in range(4):
        (repo / f"File{index}.java").write_text(f"class File{index} {{}}", encoding="utf-8")
    fake_bin = tmp_path / "fake-graphify-chunking"
    fake_bin.write_text(
        """#!/usr/bin/env python3
import json
import sys
from pathlib import Path
repo = Path(sys.argv[2])
files = sorted(repo.rglob("*.java"))
if len(files) > 2:
    raise SystemExit(7)
out = repo / "graphify-out"
out.mkdir()
nodes = [{"id": str(path), "type": "code", "path": str(path)} for path in files]
links = []
if len(nodes) == 2:
    links.append({"source": nodes[0]["id"], "target": nodes[1]["id"], "relation": "references"})
(out / "graph.json").write_text(json.dumps({"nodes": nodes, "links": links}))
""",
        encoding="utf-8",
    )
    fake_bin.chmod(fake_bin.stat().st_mode | 0o111)

    summary = run_graphify_optional(
        repo,
        tmp_path / "run",
        executable=str(fake_bin),
        timeout_seconds=10,
        max_retries=0,
        min_coverage=1.0,
        max_chunk_files=10,
    )

    assert summary["status"] == "chunked_ok"
    assert summary["coverage"] == 1.0
    assert summary["coverage_ok"] is True
    chunks = json.loads((tmp_path / "run" / "graphify_chunks.json").read_text(encoding="utf-8"))
    assert any(item["status"] == "failed" for item in chunks["chunks"])
    assert any(item["status"] == "ok" for item in chunks["chunks"])
    assert list((tmp_path / "run" / "graphify_chunks").glob("*.json.gz"))
    assert (tmp_path / "run" / "graphify_boundary_map.json").exists()


def test_graphify_boundary_map_keeps_counts_and_bounded_samples(tmp_path: Path) -> None:
    graph = {
        "nodes": [{"id": "known"}],
        "links": [
            {"source": "known", "target": f"missing-{index}", "relation": "references"}
            for index in range(1200)
        ],
    }
    path = tmp_path / "boundary.json"

    _write_boundary_map(path, graph)

    boundary = json.loads(path.read_text(encoding="utf-8"))
    assert boundary["unresolved_edge_count"] == 1200
    assert len(boundary["unresolved_edges_sample"]) == 1000
    assert boundary["unresolved_edges_truncated"] is True
    assert boundary["boundary_node_count"] == 1200
    assert len(boundary["unresolved_edges_sha256"]) == 64


def test_graphify_ignores_non_source_configuration_files(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "Controller.java").write_text("class Controller {}", encoding="utf-8")
    (repo / "deployment.yml").write_text("kind: Deployment", encoding="utf-8")
    fake_bin = tmp_path / "fake-graphify"
    fake_bin.write_text(
        """#!/usr/bin/env python3
import json
import sys
from pathlib import Path
repo = Path(sys.argv[2])
files = sorted(repo.rglob("*.java"))
out = repo / "graphify-out"
out.mkdir()
(out / "graph.json").write_text(json.dumps({
    "nodes": [{"id": str(path), "path": str(path), "type": "code"} for path in files],
    "links": []
}))
""",
        encoding="utf-8",
    )
    fake_bin.chmod(0o755)

    summary = run_graphify_optional(repo, tmp_path / "run", executable=str(fake_bin), max_retries=0)

    assert summary["source_files"] == 1
    assert summary["coverage"] == 1.0
