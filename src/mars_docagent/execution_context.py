from __future__ import annotations

import json
import sqlite3
from collections import deque
from pathlib import Path
from typing import Any


DEFAULT_MAX_DEPTH = 3
DEFAULT_MAX_NODES = 40
DEFAULT_MAX_EDGES = 80


def build_execution_context_for_run(
    run_dir: Path,
    *,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_nodes: int = DEFAULT_MAX_NODES,
    max_edges: int = DEFAULT_MAX_EDGES,
) -> dict[str, Any]:
    """Build compact call-graph context for complete/E2E documentation units.

    The source of truth is the existing Java semantic IR. This deliberately does
    not invoke external graph providers; it only projects handler -> callee paths
    into a small, reviewable artifact for the Writer and deterministic renderer.
    """
    semantic_store = run_dir / "semantic" / "semantic_ir.sqlite"
    semantic_endpoints = run_dir / "semantic" / "endpoints.json"
    units_path = run_dir / "documentation_units.json"
    contracts = _load_contracts(run_dir)
    if not semantic_store.is_file() or not semantic_endpoints.is_file() or not units_path.is_file():
        context = {
            "schema_version": "1.0",
            "source": "semantic_ir",
            "units": {},
            "review_items": [
                {
                    "type": "execution_context_unavailable",
                    "context": "No se pudo construir contexto de ejecución interno porque faltan artefactos semánticos.",
                }
            ],
        }
        _write_context(run_dir, context)
        return context

    graph = ExecutionGraph(semantic_store)
    endpoint_index = _endpoint_index(
        _read_json(semantic_endpoints, []),
        contracts,
    )
    units_doc = _read_json(units_path, {"units": []})
    units: dict[str, Any] = {}
    review_items: list[dict[str, str]] = []

    for unit in units_doc.get("units", []):
        unit_id = str(unit.get("unit_id") or "")
        if not unit_id:
            continue
        endpoint_ids = [
            str(value)
            for value in [
                *(unit.get("ready_endpoint_ids") or []),
                *(unit.get("partial_endpoint_ids") or []),
            ]
        ]
        endpoint_contexts: list[dict[str, Any]] = []
        nodes: dict[str, dict[str, Any]] = {}
        edges: list[dict[str, Any]] = []
        seen_edges: set[tuple[str, str, str, int | None]] = set()
        truncated = False
        needs_review = False
        for endpoint_id in endpoint_ids:
            contract = contracts.get(endpoint_id)
            semantic = endpoint_index.get(endpoint_id)
            if not contract or not semantic:
                needs_review = True
                endpoint_contexts.append(
                    {
                        "endpoint_id": endpoint_id,
                        "needs_review": True,
                        "review_reason": "missing_semantic_endpoint",
                        "nodes": [],
                        "edges": [],
                    }
                )
                continue
            handler_symbol = str(semantic.get("handler_symbol") or "")
            trace = graph.trace_execution(
                handler_symbol,
                max_depth=max_depth,
                max_nodes=max_nodes,
                max_edges=max_edges,
            )
            trace["callers"] = graph.trace_callers(handler_symbol, max_depth=2, limit=20)
            trace["endpoint_id"] = endpoint_id
            trace["method"] = contract.get("method")
            trace["path"] = contract.get("absolute_path") or contract.get("path")
            endpoint_contexts.append(trace)
            truncated = truncated or bool(trace.get("truncated"))
            needs_review = needs_review or bool(trace.get("needs_review"))
            for node in trace.get("nodes", []):
                nodes.setdefault(str(node["id"]), node)
            for edge in trace.get("edges", []):
                key = (str(edge["source"]), str(edge["target"]), str(edge["relation"]), edge.get("line"))
                if key in seen_edges:
                    continue
                seen_edges.add(key)
                if len(edges) < max_edges:
                    edges.append(edge)
                else:
                    truncated = True
        unit_context = {
            "unit_id": unit_id,
            "name": unit.get("name", ""),
            "endpoints": endpoint_contexts,
            "nodes": _rank_nodes(list(nodes.values()))[:max_nodes],
            "edges": edges[:max_edges],
            "truncated": truncated or len(nodes) > max_nodes or len(edges) > max_edges,
            "needs_review": needs_review,
        }
        if not unit_context["edges"]:
            unit_context["needs_review"] = True
            unit_context["review_reason"] = "no_execution_edges"
        if unit_context.get("needs_review"):
            reason = str(unit_context.get("review_reason") or "partial_or_unresolved_execution_context")
            review_items.append(
                {
                    "type": "execution_context_review",
                    "context": f"{unit_context['name'] or unit_id}: {reason}.",
                }
            )
        units[unit_id] = unit_context

    context = {
        "schema_version": "1.0",
        "source": "semantic_ir",
        "limits": {"max_depth": max_depth, "max_nodes": max_nodes, "max_edges": max_edges},
        "units": units,
        "review_items": review_items,
    }
    _write_context(run_dir, context)
    return context


class ExecutionGraph:
    def __init__(self, database_path: Path):
        self.database_path = database_path
        self.symbols: dict[str, dict[str, Any]] = {}
        self.calls_by_caller: dict[str, list[dict[str, Any]]] = {}
        self.calls_by_callee: dict[str, list[dict[str, Any]]] = {}
        self.type_relations_by_source: dict[str, list[dict[str, Any]]] = {}
        self._load()

    def trace_execution(
        self,
        handler_symbol_id: str,
        *,
        max_depth: int = DEFAULT_MAX_DEPTH,
        max_nodes: int = DEFAULT_MAX_NODES,
        max_edges: int = DEFAULT_MAX_EDGES,
    ) -> dict[str, Any]:
        if not handler_symbol_id:
            return {"handler_symbol": "", "nodes": [], "edges": [], "needs_review": True, "truncated": False}
        nodes: dict[str, dict[str, Any]] = {}
        edges: list[dict[str, Any]] = []
        seen_edges: set[tuple[str, str, str, int | None]] = set()
        visited: set[str] = set()
        queue: deque[tuple[str, int]] = deque([(handler_symbol_id, 0)])
        truncated = False
        needs_review = False

        while queue:
            current, depth = queue.popleft()
            nodes.setdefault(current, self._node(current))
            if current in visited:
                continue
            visited.add(current)
            if depth >= max_depth:
                continue
            adjacent = sorted(
                self.calls_by_caller.get(current, []),
                key=lambda item: _call_priority(item),
            )
            for call in adjacent:
                target = str(call.get("callee_symbol_id") or "")
                if not target:
                    continue
                edge = self._edge(call)
                key = (edge["source"], edge["target"], edge["relation"], edge.get("line"))
                if key not in seen_edges:
                    seen_edges.add(key)
                    if len(edges) >= max_edges:
                        truncated = True
                        continue
                    edges.append(edge)
                nodes.setdefault(target, self._node(target))
                needs_review = needs_review or edge["resolution"] != "resolved" or target.startswith("java:unresolved:")
                if len(nodes) >= max_nodes:
                    truncated = True
                    continue
                if target not in visited:
                    queue.append((target, depth + 1))

        return {
            "handler_symbol": handler_symbol_id,
            "nodes": _rank_nodes(list(nodes.values()))[:max_nodes],
            "edges": edges[:max_edges],
            "truncated": truncated or len(nodes) > max_nodes or len(edges) > max_edges,
            "needs_review": needs_review or not edges,
        }

    def trace_callers(self, symbol_id: str, *, max_depth: int = 2, limit: int = 40) -> dict[str, Any]:
        nodes: dict[str, dict[str, Any]] = {}
        edges: list[dict[str, Any]] = []
        queue: deque[tuple[str, int]] = deque([(symbol_id, 0)])
        visited: set[str] = set()
        while queue and len(nodes) < limit:
            current, depth = queue.popleft()
            nodes.setdefault(current, self._node(current))
            if current in visited or depth >= max_depth:
                continue
            visited.add(current)
            for call in self.calls_by_callee.get(current, []):
                edge = self._edge(call)
                edges.append(edge)
                source = edge["source"]
                nodes.setdefault(source, self._node(source))
                if source not in visited:
                    queue.append((source, depth + 1))
        return {"nodes": _rank_nodes(list(nodes.values()))[:limit], "edges": edges[:limit], "truncated": len(nodes) >= limit}

    def _load(self) -> None:
        uri = f"file:{self.database_path.resolve()}?mode=ro"
        with sqlite3.connect(uri, uri=True) as connection:
            for (record_json,) in connection.execute("SELECT record_json FROM symbols"):
                record = json.loads(record_json)
                self.symbols[str(record["symbol_id"])] = record
            for (record_json,) in connection.execute("SELECT record_json FROM calls"):
                record = json.loads(record_json)
                caller = str(record.get("caller_symbol_id") or "")
                callee = str(record.get("callee_symbol_id") or "")
                self.calls_by_caller.setdefault(caller, []).append(record)
                self.calls_by_callee.setdefault(callee, []).append(record)
            for (record_json,) in connection.execute("SELECT record_json FROM type_relations"):
                record = json.loads(record_json)
                self.type_relations_by_source.setdefault(str(record.get("source_symbol_id") or ""), []).append(record)

    def _node(self, symbol_id: str) -> dict[str, Any]:
        symbol = self.symbols.get(symbol_id)
        if not symbol:
            return {
                "id": symbol_id,
                "kind": "boundary",
                "name": symbol_id.rsplit(":", 1)[-1].rsplit(".", 1)[-1],
                "qualified_name": symbol_id,
                "source_file": None,
                "line": None,
                "resolution": "unresolved" if symbol_id.startswith("java:unresolved:") else "partial",
                "needs_review": True,
            }
        return {
            "id": symbol_id,
            "kind": symbol.get("kind"),
            "name": symbol.get("simple_name") or symbol.get("qualified_name") or symbol_id,
            "qualified_name": symbol.get("qualified_name") or symbol_id,
            "source_file": symbol.get("source_file"),
            "line": symbol.get("start_line"),
            "resolution": symbol.get("resolution") or "partial",
            "needs_review": symbol.get("resolution") != "resolved",
        }

    @staticmethod
    def _edge(call: dict[str, Any]) -> dict[str, Any]:
        resolution = str(call.get("resolution") or "partial")
        return {
            "source": str(call.get("caller_symbol_id") or ""),
            "target": str(call.get("callee_symbol_id") or ""),
            "relation": "throws" if call.get("thrown") else "calls",
            "call_name": call.get("call_name"),
            "source_file": call.get("source_file"),
            "line": call.get("start_line"),
            "resolution": resolution,
            "evidence_kind": call.get("evidence_kind"),
            "needs_review": resolution != "resolved" or str(call.get("callee_symbol_id") or "").startswith("java:unresolved:"),
        }


def _endpoint_index(semantic_endpoints: list[dict[str, Any]], contracts: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    by_pair = {
        (str(item.get("method")), str(item.get("path") or item.get("absolute_path"))): endpoint_id
        for endpoint_id, item in contracts.items()
    }
    result: dict[str, dict[str, Any]] = {}
    for endpoint in semantic_endpoints:
        key = (str(endpoint.get("method")), str(endpoint.get("path")))
        endpoint_id = by_pair.get(key)
        if endpoint_id:
            result[endpoint_id] = endpoint
    return result


def _load_contracts(run_dir: Path) -> dict[str, dict[str, Any]]:
    snapshot = _read_json(run_dir / "contract_snapshot.json", {})
    rows = snapshot.get("contracts")
    if not isinstance(rows, list):
        rows = _read_json(run_dir / "endpoint_contract_matrix.json", {"endpoints": []}).get("endpoints", [])
    return {str(item.get("endpoint_id")): item for item in rows if item.get("endpoint_id")}


def _call_priority(call: dict[str, Any]) -> tuple[int, str, int]:
    resolution_rank = {"resolved": 0, "partial": 1, "unresolved": 2}.get(str(call.get("resolution")), 3)
    evidence_rank = 0 if call.get("evidence_kind") == "ast_invocation" else 1
    return (resolution_rank, str(call.get("source_file") or ""), int(call.get("start_line") or 0) + evidence_rank)


def _rank_nodes(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        nodes,
        key=lambda item: (
            1 if item.get("kind") == "boundary" else 0,
            str(item.get("source_file") or ""),
            int(item.get("line") or 0),
            str(item.get("id") or ""),
        ),
    )


def _read_json(path: Path, fallback: Any) -> Any:
    if not path.exists():
        return fallback
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return fallback


def _write_context(run_dir: Path, context: dict[str, Any]) -> None:
    (run_dir / "execution_context.json").write_text(
        json.dumps(context, indent=2, ensure_ascii=True),
        encoding="utf-8",
    )
