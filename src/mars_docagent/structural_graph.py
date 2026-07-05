from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

from mars_docagent.models import Endpoint, IndexedFile, SchemaDefinition, TestEvidence


def build_structural_graph(
    indexed: list[IndexedFile],
    endpoints: list[Endpoint],
    output_dir: Path,
    schemas: dict[str, SchemaDefinition] | None = None,
    test_evidence: dict[tuple[str, str], TestEvidence] | None = None,
) -> dict[str, Any]:
    schemas = schemas or {}
    test_evidence = test_evidence or {}
    nodes: list[dict[str, Any]] = []
    links: list[dict[str, Any]] = []
    modules = sorted({item.module for item in indexed})

    for module in modules:
        nodes.append({"id": _node_id("module", module), "type": "module", "label": module, "provider": "mars"})

    for item in indexed:
        nodes.append(
            {
                "id": _node_id("file", item.path),
                "type": "file",
                "label": item.path,
                "path": item.path,
                "language": item.language,
                "module": item.module,
                "provider": "mars",
            }
        )
        links.append(
            {
                "source": _node_id("file", item.path),
                "target": _node_id("module", item.module),
                "relation": "belongs_to_module",
                "provider": "mars",
                "confidence": "extracted",
            }
        )

    for schema in schemas.values():
        schema_id = _node_id("schema", schema.name)
        nodes.append(
            {
                "id": schema_id,
                "type": "schema",
                "label": schema.name,
                "source_file": schema.source_file,
                "provider": schema.source,
            }
        )
        links.append(
            {
                "source": _node_id("file", schema.source_file),
                "target": schema_id,
                "relation": "declares_schema",
                "provider": "mars",
                "confidence": "extracted",
            }
        )

    for endpoint in endpoints:
        endpoint_id = _node_id("endpoint", f"{endpoint.method} {endpoint.path} {endpoint.source_file}")
        nodes.append(
            {
                "id": endpoint_id,
                "type": "endpoint",
                "label": f"{endpoint.method} {endpoint.path}",
                "method": endpoint.method,
                "path": endpoint.path,
                "provider": endpoint.source,
            }
        )
        links.append(
            {
                "source": _node_id("file", endpoint.source_file),
                "target": endpoint_id,
                "relation": "declares_endpoint",
                "provider": "mars",
                "confidence": "extracted",
            }
        )
        for schema_name in (endpoint.request_schema, endpoint.response_schema):
            if schema_name and schema_name in schemas:
                links.append(
                    {
                        "source": endpoint_id,
                        "target": _node_id("schema", schema_name),
                        "relation": "uses_schema",
                        "provider": "mars",
                        "confidence": "extracted",
                    }
                )
        evidence = test_evidence.get((endpoint.method, endpoint.path))
        if evidence:
            for test_file in evidence.files:
                test_id = _node_id("test", test_file)
                nodes.append({"id": test_id, "type": "test", "label": test_file, "path": test_file, "provider": "mars"})
                links.append(
                    {
                        "source": endpoint_id,
                        "target": test_id,
                        "relation": "tested_by",
                        "provider": "mars",
                        "confidence": evidence.level,
                    }
                )

    nodes = _dedupe_nodes(nodes)
    links = _dedupe_links(links)
    graph = {
        "schema_version": "0.1",
        "provider": "mars",
        "nodes": sorted(nodes, key=lambda item: item["id"]),
        "links": sorted(links, key=lambda item: (item["source"], item["target"], item["relation"])),
        "summary": {
            "nodes": len(nodes),
            "links": len(links),
            "files": len(indexed),
            "endpoints": len(endpoints),
            "schemas": len(schemas),
            "tests": len({file for evidence in test_evidence.values() for file in evidence.files}),
        },
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "structural_graph.json").write_text(json.dumps(graph, indent=2, ensure_ascii=True), encoding="utf-8")
    _write_dependencies_sqlite(output_dir / "dependencies.sqlite", graph["links"])
    _write_endpoint_dependency_map(output_dir / "endpoint_dependency_map.json", endpoints, schemas, test_evidence)
    return graph


def _node_id(prefix: str, value: str) -> str:
    digest = hashlib.sha1(value.encode("utf-8")).hexdigest()[:16]
    return f"{prefix}:{digest}"


def _dedupe_nodes(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for node in nodes:
        result.setdefault(str(node["id"]), node)
    return list(result.values())


def _dedupe_links(links: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: dict[tuple[str, str, str], dict[str, Any]] = {}
    for link in links:
        result.setdefault((str(link["source"]), str(link["target"]), str(link["relation"])), link)
    return list(result.values())


def _write_dependencies_sqlite(path: Path, links: list[dict[str, Any]]) -> None:
    if path.exists():
        path.unlink()
    with sqlite3.connect(path) as conn:
        conn.execute(
            """
            create table dependencies (
                source text not null,
                target text not null,
                relation text not null,
                provider text not null,
                confidence text not null
            )
            """
        )
        conn.executemany(
            "insert into dependencies(source, target, relation, provider, confidence) values (?, ?, ?, ?, ?)",
            [
                (
                    str(link["source"]),
                    str(link["target"]),
                    str(link["relation"]),
                    str(link.get("provider", "mars")),
                    str(link.get("confidence", "extracted")),
                )
                for link in links
            ],
        )
        conn.commit()


def _write_endpoint_dependency_map(
    path: Path,
    endpoints: list[Endpoint],
    schemas: dict[str, SchemaDefinition],
    test_evidence: dict[tuple[str, str], TestEvidence],
) -> None:
    data: dict[str, Any] = {}
    for endpoint in endpoints:
        key = f"{endpoint.method} {endpoint.path}"
        evidence = test_evidence.get((endpoint.method, endpoint.path))
        data[key] = {
            "source_file": endpoint.source_file,
            "schemas": [name for name in (endpoint.request_schema, endpoint.response_schema) if name and name in schemas],
            "tests": evidence.files if evidence else [],
            "incoming": [],
            "outgoing": ["uses_schema"] if endpoint.request_schema or endpoint.response_schema else [],
        }
    path.write_text(json.dumps({"endpoints": data}, indent=2, ensure_ascii=True), encoding="utf-8")
