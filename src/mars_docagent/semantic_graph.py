from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable


# The closed set of semantic relations. Imports/references are intentionally
# excluded so they cannot dominate queries (Repo Manager 1.0 §12.2).
ALLOWED_RELATIONS = {
    "declares",
    "handles",
    "calls",
    "returns",
    "accepts",
    "serializes",
    "deserializes",
    "validates",
    "throws",
    "maps_exception",
    "reads",
    "writes",
    "persists",
    "publishes",
    "consumes",
    "tested_by",
    "secured_by",
    "belongs_to",
    "inherits",
    "implements",
}
MAX_NODES = 400
MAX_EDGES = 1200


@dataclass(frozen=True)
class GraphEdge:
    source: str
    target: str
    relation: str
    evidence: str
    confidence: str
    producer: str
    source_file: str | None
    line: int | None

    def as_row(self) -> tuple[Any, ...]:
        return (
            self.source,
            self.target,
            self.relation,
            self.evidence,
            self.confidence,
            self.producer,
            self.source_file,
            self.line,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "relation": self.relation,
            "evidence": self.evidence,
            "confidence": self.confidence,
            "producer": self.producer,
            "source_file": self.source_file,
            "line": self.line,
        }


def endpoint_node_id(method: str, path: str) -> str:
    return f"endpoint:{method} {path}"


def schema_node_id(name: str) -> str:
    return f"schema:{name}"


def module_node_id(name: str) -> str:
    return f"module:{name}"


def build_semantic_graph(
    semantic_store: Path,
    endpoints: Iterable[Any],
    *,
    request_contracts: dict[tuple[str, str], Any] | None = None,
    response_contracts: dict[tuple[str, str], Any] | None = None,
    security_contracts: dict[tuple[str, str], Any] | None = None,
    error_contracts: dict[tuple[str, str], Any] | None = None,
    output_path: Path,
) -> Path:
    edges: list[GraphEdge] = []
    for relation in _ir_relations(semantic_store):
        edges.append(relation)
    for endpoint in endpoints:
        key = (endpoint.method, endpoint.absolute_path)
        node = endpoint_node_id(endpoint.method, endpoint.absolute_path)
        edges.extend(_endpoint_edges(node, endpoint))
        edges.extend(_request_edges(node, _get(request_contracts, key)))
        edges.extend(_response_edges(node, _get(response_contracts, key)))
        edges.extend(_security_edges(node, _get(security_contracts, key)))
        edges.extend(_error_edges(node, _get(error_contracts, key)))
    edges.extend(_test_edges(semantic_store, endpoints))
    _persist(output_path, edges)
    return output_path


def _ir_relations(semantic_store: Path) -> list[GraphEdge]:
    edges: list[GraphEdge] = []
    uri = f"file:{semantic_store.resolve()}?mode=ro"
    with sqlite3.connect(uri, uri=True) as connection:
        for (record_json,) in connection.execute("SELECT record_json FROM type_relations"):
            record = json.loads(record_json)
            relation = record.get("relation")
            if relation not in {"inherits", "implements", "extends"}:
                continue
            edges.append(
                GraphEdge(
                    source=str(record["source_symbol_id"]),
                    target=str(record["target_symbol_id"]),
                    relation="inherits" if relation in {"inherits", "extends"} else "implements",
                    evidence=f"{record.get('source_file')}:{record.get('start_line')}",
                    confidence=str(record.get("resolution") or "partial"),
                    producer="semantic_ir",
                    source_file=record.get("source_file"),
                    line=record.get("start_line"),
                )
            )
    return edges


def _endpoint_edges(node: str, endpoint: Any) -> list[GraphEdge]:
    module = str(endpoint.source_file or "").split("/", 1)[0]
    edges = [
        GraphEdge(
            source=node,
            target=endpoint.runtime_handler_symbol,
            relation="handles",
            evidence=f"{endpoint.source_file}:{endpoint.start_line}",
            confidence=endpoint.confidence,
            producer="framework_adapter",
            source_file=endpoint.source_file,
            line=endpoint.start_line,
        )
    ]
    if module:
        edges.append(
            GraphEdge(node, module_node_id(module), "belongs_to", module, "observed", "framework_adapter", endpoint.source_file, None)
        )
    return edges


def _request_edges(node: str, request: Any) -> list[GraphEdge]:
    if request is None or request.status in {"none", "unresolved"} or not request.schema_name:
        return []
    relation = "deserializes" if request.body_kind in {"command_json", "json_string"} else "accepts"
    edges = [
        GraphEdge(
            node,
            schema_node_id(request.schema_name),
            relation,
            _evidence(request.evidence),
            request.status,
            "request_tracer",
            None,
            None,
        )
    ]
    if any(getattr(field, "rules", ()) or getattr(field, "required", None) for field in request.fields):
        edges.append(
            GraphEdge(node, schema_node_id(request.schema_name), "validates", _evidence(request.evidence), request.status, "request_tracer", None, None)
        )
    return edges


def _response_edges(node: str, response: Any) -> list[GraphEdge]:
    if response is None or response.status in {"none", "unresolved"} or not response.schema_name:
        return []
    relation = "serializes" if response.serialization_trace is not None else "returns"
    target = response.item_schema or response.schema_name
    return [
        GraphEdge(
            node,
            schema_node_id(str(target)),
            relation,
            _evidence(response.evidence),
            response.status,
            "response_tracer",
            None,
            None,
        )
    ]


def _security_edges(node: str, security: Any) -> list[GraphEdge]:
    if security is None or security.status == "unknown" or not security.authenticated:
        return []
    target = f"auth:{security.authentication_mechanism}:{security.authorization.kind}"
    return [
        GraphEdge(
            node,
            target,
            "secured_by",
            _evidence(security.evidence),
            security.status,
            "security_model",
            None,
            None,
        )
    ]


def _error_edges(node: str, error: Any) -> list[GraphEdge]:
    if error is None:
        return []
    edges: list[GraphEdge] = []
    for path in error.errors:
        target = path.exception_type or f"error:{path.category}:{path.http_status}"
        edges.append(
            GraphEdge(
                node,
                target,
                "throws",
                _evidence(path.source_chain),
                path.status,
                "error_tracer",
                None,
                None,
            )
        )
        if path.http_status is not None and path.exception_type:
            edges.append(
                GraphEdge(
                    target,
                    f"status:{path.http_status}",
                    "maps_exception",
                    _evidence(path.source_chain),
                    path.status,
                    "error_tracer",
                    None,
                    None,
                )
            )
    return edges


def _test_edges(semantic_store: Path, endpoints: Iterable[Any]) -> list[GraphEdge]:
    handlers = {endpoint.runtime_handler_symbol for endpoint in endpoints}
    handler_to_node = {
        endpoint.runtime_handler_symbol: endpoint_node_id(endpoint.method, endpoint.absolute_path)
        for endpoint in endpoints
    }
    edges: list[GraphEdge] = []
    uri = f"file:{semantic_store.resolve()}?mode=ro"
    with sqlite3.connect(uri, uri=True) as connection:
        for (record_json,) in connection.execute("SELECT record_json FROM calls"):
            record = json.loads(record_json)
            callee = str(record.get("callee_symbol_id") or "")
            source_file = str(record.get("source_file") or "")
            if callee not in handlers or "/test/" not in source_file:
                continue
            edges.append(
                GraphEdge(
                    handler_to_node[callee],
                    f"test:{record.get('caller_symbol_id')}",
                    "tested_by",
                    f"{source_file}:{record.get('start_line')}",
                    "observed",
                    "test_link",
                    source_file,
                    record.get("start_line"),
                )
            )
    return edges


def _persist(output_path: Path, edges: list[GraphEdge]) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.exists():
        output_path.unlink()
    with sqlite3.connect(output_path) as connection:
        connection.execute(
            """
            CREATE TABLE relations (
                source TEXT NOT NULL,
                target TEXT NOT NULL,
                relation TEXT NOT NULL,
                evidence TEXT,
                confidence TEXT,
                producer TEXT,
                source_file TEXT,
                line INTEGER
            )
            """
        )
        seen: set[tuple[str, str, str]] = set()
        rows = []
        for edge in edges:
            if edge.relation not in ALLOWED_RELATIONS:
                raise ValueError(f"relation outside policy: {edge.relation}")
            key = (edge.source, edge.target, edge.relation)
            if key in seen:
                continue
            seen.add(key)
            rows.append(edge.as_row())
        connection.executemany(
            "INSERT INTO relations (source, target, relation, evidence, confidence, producer, source_file, line)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        connection.execute("CREATE INDEX idx_relations_source ON relations(source)")
        connection.execute("CREATE INDEX idx_relations_target ON relations(target)")
        connection.execute("CREATE INDEX idx_relations_relation ON relations(relation)")


class SemanticGraph:
    """Typed, bounded subgraph queries over the unified semantic graph.

    The LLM never proposes SQL; it calls these closed query methods (Repo Manager 1.0 §12.3).
    """

    def __init__(self, database_path: Path):
        if not database_path.is_file():
            raise FileNotFoundError(f"Semantic graph does not exist: {database_path}")
        self.database_path = database_path

    def trace_request(self, endpoint_id: str) -> dict[str, Any]:
        return self._subgraph(endpoint_id, {"accepts", "deserializes", "validates"})

    def trace_response(self, endpoint_id: str) -> dict[str, Any]:
        return self._subgraph(endpoint_id, {"returns", "serializes"})

    def trace_errors(self, endpoint_id: str) -> dict[str, Any]:
        return self._subgraph(endpoint_id, {"throws", "maps_exception"}, depth=2)

    def trace_security(self, endpoint_id: str) -> dict[str, Any]:
        return self._subgraph(endpoint_id, {"secured_by"})

    def find_tests(self, endpoint_id: str) -> dict[str, Any]:
        return self._subgraph(endpoint_id, {"tested_by"})

    def trace_flow(self, seed_endpoint_ids: list[str]) -> dict[str, Any]:
        relations = {"handles", "calls", "accepts", "returns", "deserializes", "serializes"}
        nodes: set[str] = set(seed_endpoint_ids)
        edges: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str]] = set()
        adjacency = self._adjacency(relations)
        for seed in seed_endpoint_ids:
            for edge in adjacency.get(seed, []):
                key = (edge["source"], edge["target"], edge["relation"])
                if key in seen or len(edges) >= MAX_EDGES:
                    continue
                seen.add(key)
                edges.append(edge)
                nodes.update((edge["source"], edge["target"]))
        # Connect endpoints that share a schema (a common integration handoff).
        shared = _shared_schema_links(seed_endpoint_ids, adjacency)
        for edge in shared:
            key = (edge["source"], edge["target"], edge["relation"])
            if key not in seen and len(edges) < MAX_EDGES:
                seen.add(key)
                edges.append(edge)
                nodes.update((edge["source"], edge["target"]))
        return _bounded(nodes, edges)

    def compare_modules(self, module_ids: list[str]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        with self._connect() as connection:
            for module in module_ids:
                node = module if module.startswith("module:") else module_node_id(module)
                endpoints = [
                    row[0]
                    for row in connection.execute(
                        "SELECT source FROM relations WHERE relation='belongs_to' AND target=?",
                        (node,),
                    )
                ]
                placeholders = ",".join("?" for _ in endpoints) or "''"
                schema_count = connection.execute(
                    f"SELECT COUNT(DISTINCT target) FROM relations WHERE relation IN ('accepts','returns','deserializes','serializes') AND source IN ({placeholders})",
                    endpoints,
                ).fetchone()[0]
                error_count = connection.execute(
                    f"SELECT COUNT(*) FROM relations WHERE relation='throws' AND source IN ({placeholders})",
                    endpoints,
                ).fetchone()[0]
                result[node] = {
                    "endpoint_count": len(endpoints),
                    "schema_count": schema_count,
                    "error_edge_count": error_count,
                }
        return {"modules": result}

    def _subgraph(self, start: str, relations: set[str], *, depth: int = 1) -> dict[str, Any]:
        unknown = relations - ALLOWED_RELATIONS
        if unknown:
            raise ValueError(f"relations outside policy: {sorted(unknown)}")
        # Per-endpoint traces follow outgoing edges only, so shared targets (e.g.
        # an exception mapped by many endpoints) never pull in sibling endpoints.
        adjacency = self._adjacency(relations, bidirectional=False)
        nodes: set[str] = {start}
        edges: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str]] = set()
        frontier = [start]
        for _ in range(depth):
            nxt: list[str] = []
            for current in frontier:
                for edge in adjacency.get(current, []):
                    key = (edge["source"], edge["target"], edge["relation"])
                    if key in seen or len(edges) >= MAX_EDGES:
                        continue
                    seen.add(key)
                    edges.append(edge)
                    neighbor = edge["target"]
                    if neighbor not in nodes and len(nodes) < MAX_NODES:
                        nodes.add(neighbor)
                        nxt.append(neighbor)
            frontier = nxt
        return _bounded(nodes, edges)

    def _adjacency(self, relations: set[str], *, bidirectional: bool = True) -> dict[str, list[dict[str, Any]]]:
        placeholders = ",".join("?" for _ in relations)
        result: dict[str, list[dict[str, Any]]] = {}
        with self._connect() as connection:
            cursor = connection.execute(
                f"SELECT source, target, relation, evidence, confidence, producer FROM relations WHERE relation IN ({placeholders})",
                sorted(relations),
            )
            for source, target, relation, evidence, confidence, producer in cursor:
                edge = {
                    "source": source,
                    "target": target,
                    "relation": relation,
                    "evidence": evidence,
                    "confidence": confidence,
                    "producer": producer,
                }
                result.setdefault(source, []).append(edge)
                if bidirectional:
                    result.setdefault(target, []).append(edge)
        return result

    def _connect(self) -> sqlite3.Connection:
        uri = f"file:{self.database_path.resolve()}?mode=ro"
        return sqlite3.connect(uri, uri=True)


def _shared_schema_links(
    seeds: list[str],
    adjacency: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    schema_of: dict[str, set[str]] = {}
    for seed in seeds:
        for edge in adjacency.get(seed, []):
            if edge["source"] == seed and edge["target"].startswith("schema:"):
                schema_of.setdefault(edge["target"], set()).add(seed)
    links: list[dict[str, Any]] = []
    for schema, endpoints in schema_of.items():
        for endpoint in sorted(endpoints):
            links.append(
                {
                    "source": endpoint,
                    "target": schema,
                    "relation": "accepts" if any(
                        e["relation"] in {"accepts", "deserializes"}
                        for e in adjacency.get(endpoint, [])
                        if e["target"] == schema
                    ) else "returns",
                    "evidence": "shared_schema",
                    "confidence": "supported",
                    "producer": "semantic_graph",
                }
            )
    return links


def _bounded(nodes: set[str], edges: list[dict[str, Any]]) -> dict[str, Any]:
    truncated = len(nodes) >= MAX_NODES or len(edges) >= MAX_EDGES
    return {
        "nodes": sorted(nodes),
        "edges": sorted(edges, key=lambda item: (item["source"], item["target"], item["relation"])),
        "truncated": truncated,
    }


def _evidence(values: Iterable[str]) -> str:
    for value in values:
        return str(value)
    return ""


def _get(mapping: dict[tuple[str, str], Any] | None, key: tuple[str, str]) -> Any:
    return mapping.get(key) if mapping else None
