from __future__ import annotations

import json
import sqlite3
import time
from collections import deque
from pathlib import Path
from typing import Any

from mars_docagent.contracts import validate_contract


ALLOWED_RELATIONS = {
    "calls",
    "references",
    "imports",
    "inherits",
    "implements",
    "contains",
    "method",
    "tested_by",
    "uses_schema",
    "declares_endpoint",
    "declares_schema",
    "belongs_to_module",
    "graphify_symbol",
}


def query_subgraph(
    run_dir: Path,
    *,
    investigation_id: str,
    start_nodes: list[str],
    depth: int = 2,
    relations: list[str] | None = None,
    max_nodes: int = 200,
    max_links: int = 800,
    timeout_seconds: float = 3.0,
) -> dict[str, Any]:
    if not 1 <= depth <= 4:
        raise ValueError("depth must be between 1 and 4")
    if not 1 <= max_nodes <= 500 or not 1 <= max_links <= 2000:
        raise ValueError("query limits exceed policy")
    selected_relations = set(relations or ALLOWED_RELATIONS)
    unknown = selected_relations - ALLOWED_RELATIONS
    if unknown:
        raise ValueError(f"relations outside policy: {sorted(unknown)}")

    graph = _load_graph(run_dir / "structural_graph.json")
    nodes_by_id = {str(item["id"]): item for item in graph.get("nodes", [])}
    resolved_starts = _resolve_starts(start_nodes, nodes_by_id)
    if not resolved_starts:
        raise ValueError("no start node exists in structural graph")

    started = time.monotonic()
    links: list[dict[str, Any]] = []
    seen_links: set[tuple[str, str, str]] = set()
    visited = set(resolved_starts)
    queue = deque((node_id, 0) for node_id in resolved_starts)
    adjacency = _load_adjacency(run_dir / "dependencies.sqlite", selected_relations)
    truncated = False

    while queue:
        if time.monotonic() - started > timeout_seconds:
            truncated = True
            break
        node_id, level = queue.popleft()
        if level >= depth:
            continue
        for link in adjacency.get(node_id, []):
            key = (link["source"], link["target"], link["relation"])
            if key in seen_links:
                continue
            if len(links) >= max_links:
                truncated = True
                break
            seen_links.add(key)
            links.append(link)
            neighbor = link["target"] if link["source"] == node_id else link["source"]
            if neighbor not in visited:
                if len(visited) >= max_nodes:
                    truncated = True
                    continue
                visited.add(neighbor)
                queue.append((neighbor, level + 1))
        if truncated and len(links) >= max_links:
            break

    result = {
        "schema_version": "1.0",
        "investigation_id": investigation_id,
        "query": {
            "start_nodes": start_nodes,
            "resolved_start_nodes": sorted(resolved_starts),
            "depth": depth,
            "relations": sorted(selected_relations),
            "max_nodes": max_nodes,
            "max_links": max_links,
        },
        "nodes": [nodes_by_id.get(node_id, {"id": node_id, "type": "boundary"}) for node_id in sorted(visited)],
        "links": sorted(links, key=lambda item: (item["source"], item["target"], item["relation"])),
        "truncated": truncated,
        "warnings": [] if links else ["query_returned_no_links"],
    }
    validate_contract("subgraph_result", result)
    return result


def compare_modules(run_dir: Path, module_a: str, module_b: str) -> dict[str, Any]:
    graph = _load_graph(run_dir / "structural_graph.json")
    files = [item for item in graph.get("nodes", []) if item.get("type") == "file"]
    by_module = {
        module_a: {str(item["id"]) for item in files if item.get("module") == module_a},
        module_b: {str(item["id"]) for item in files if item.get("module") == module_b},
    }
    endpoints = _load_graph(run_dir / "endpoint_dependency_map.json").get("endpoints", {})
    return {
        "schema_version": "1.0",
        "modules": {
            module: {
                "file_count": len(ids),
                "endpoint_count": len(
                    [
                        item
                        for item in endpoints.values()
                        if str(item.get("source_file", "")).split("/", 1)[0] == module
                    ]
                ),
            }
            for module, ids in by_module.items()
        },
    }


def _load_adjacency(path: Path, relations: set[str]) -> dict[str, list[dict[str, Any]]]:
    result: dict[str, list[dict[str, Any]]] = {}
    placeholders = ",".join("?" for _ in relations)
    query = (
        "select source, target, relation, provider, confidence from dependencies "
        f"where relation in ({placeholders})"
    )
    with sqlite3.connect(path) as conn:
        for source, target, relation, provider, confidence in conn.execute(query, sorted(relations)):
            link = {
                "source": str(source),
                "target": str(target),
                "relation": str(relation),
                "provider": str(provider),
                "confidence": str(confidence),
            }
            result.setdefault(str(source), []).append(link)
            result.setdefault(str(target), []).append(link)
    return result


def _resolve_starts(values: list[str], nodes: dict[str, dict[str, Any]]) -> set[str]:
    result: set[str] = set()
    for value in values:
        if value in nodes:
            result.add(value)
            continue
        for node_id, node in nodes.items():
            if value in {str(node.get("path") or ""), str(node.get("label") or "")}:
                result.add(node_id)
    return result


def _load_graph(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))
