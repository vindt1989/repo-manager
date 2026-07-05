from __future__ import annotations

import hashlib
import gzip
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any, Callable


GRAPHIFY_RELATIONS = {"calls", "contains", "implements", "imports", "inherits", "method", "references"}
IGNORED = {".git", ".venv", "venv", "node_modules", "target", "build", "dist", "graphify-out", "__pycache__"}
GRAPHIFY_SUFFIXES = {".java", ".kt", ".kts", ".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".cs", ".rb", ".php", ".scala"}


def normalize_graphify_file(graph_path: Path, output_dir: Path, repo_root: Path | None = None) -> dict[str, Any]:
    data = json.loads(graph_path.read_text(encoding="utf-8"))
    normalized = normalize_graphify_graph(data, repo_root=repo_root)
    output_dir.mkdir(parents=True, exist_ok=True)
    _write_json(output_dir / "graphify_graph_normalized.json", normalized["graph"])
    _write_json(output_dir / "graphify_summary.json", normalized["summary"])
    return normalized


def run_graphify_optional(
    repo_path: Path,
    output_dir: Path,
    *,
    executable: str = "graphify",
    timeout_seconds: int = 120,
    max_retries: int = 2,
    min_coverage: float = 0.9,
    max_chunk_files: int = 1200,
    event_callback: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    resolved = _resolve_executable(executable)
    if not resolved:
        candidates = ", ".join(dict.fromkeys([executable, "graphify", "graphifyy"]))
        return _write_fallback_summary(output_dir, "not_available", f"Executable not found: {candidates}", min_coverage=min_coverage)

    repo = repo_path.resolve()
    source_files = _source_files(repo)
    attempts: list[dict[str, Any]] = []
    for attempt in range(1, max_retries + 2):
        _emit(event_callback, "graphify_attempt", scope="full", attempt=attempt, files=len(source_files))
        result = _run_scope(repo, source_files, resolved, timeout_seconds)
        attempts.append({"scope": "full", "attempt": attempt, **result["record"]})
        if result["status"] == "ok":
            return _finalize_graphify(
                output_dir,
                result["normalized"],
                status="ok",
                executable=resolved,
                source_files=source_files,
                covered_files=source_files,
                chunks=attempts,
                min_coverage=min_coverage,
            )

    chunks = _initial_chunks(repo, source_files, max_chunk_files)
    successful: list[dict[str, Any]] = []
    covered: set[str] = set()
    checkpoint_dir = output_dir / "graphify_chunks"
    checkpoint_dir.mkdir(parents=True, exist_ok=True)
    queue: list[tuple[str, list[str], int]] = [(chunk_id, files, 0) for chunk_id, files in chunks]
    while queue:
        chunk_id, files, depth = queue.pop(0)
        checkpoint = checkpoint_dir / f"{chunk_id}.json.gz"
        legacy_checkpoint = checkpoint_dir / f"{chunk_id}.json"
        checkpoint_to_read = checkpoint if checkpoint.exists() else legacy_checkpoint
        if checkpoint_to_read.exists():
            try:
                cached = (
                    _read_gzip_json(checkpoint_to_read)
                    if checkpoint_to_read.suffix == ".gz"
                    else json.loads(checkpoint_to_read.read_text(encoding="utf-8"))
                )
                if cached.get("files") == files and cached.get("normalized"):
                    successful.append(cached["normalized"])
                    covered.update(files)
                    attempts.append({"scope": chunk_id, "attempt": 0, "depth": depth, "status": "resumed", "files": len(files)})
                    _emit(event_callback, "graphify_chunk_resumed", chunk_id=chunk_id, files=len(files), depth=depth)
                    continue
            except (json.JSONDecodeError, OSError):
                checkpoint_to_read.unlink()
        _emit(event_callback, "graphify_chunk_started", chunk_id=chunk_id, files=len(files), depth=depth)
        result = _run_scope(repo, files, resolved, timeout_seconds)
        attempts.append({"scope": chunk_id, "attempt": 1, "depth": depth, **result["record"]})
        if result["status"] == "ok":
            successful.append(result["normalized"])
            covered.update(files)
            _write_gzip_json(checkpoint, {"chunk_id": chunk_id, "files": files, "normalized": result["normalized"]})
            _emit(event_callback, "graphify_chunk_completed", chunk_id=chunk_id, files=len(files))
            continue
        if len(files) > 1:
            midpoint = max(1, len(files) // 2)
            queue.insert(0, (f"{chunk_id}-b", files[midpoint:], depth + 1))
            queue.insert(0, (f"{chunk_id}-a", files[:midpoint], depth + 1))
            _emit(event_callback, "graphify_chunk_split", chunk_id=chunk_id, children=2, reason=result["status"])
        else:
            _emit(event_callback, "graphify_chunk_failed", chunk_id=chunk_id, file=files[0], reason=result["record"].get("message"))

    merged = _merge_normalized(successful)
    coverage = len(covered) / len(source_files) if source_files else 1.0
    status = "chunked_ok" if coverage >= min_coverage else "partial"
    return _finalize_graphify(
        output_dir,
        merged,
        status=status,
        executable=resolved,
        source_files=source_files,
        covered_files=sorted(covered),
        chunks=attempts,
        min_coverage=min_coverage,
    )


def write_graphify_skipped(output_dir: Path, reason: str = "internal graph provider selected") -> dict[str, Any]:
    return _write_fallback_summary(output_dir, "skipped", reason, min_coverage=0.0)


def normalize_graphify_graph(data: dict[str, Any], repo_root: Path | None = None) -> dict[str, Any]:
    raw_nodes = data.get("nodes", [])
    raw_links = data.get("links", [])
    if not isinstance(raw_nodes, list) or not isinstance(raw_links, list):
        raise ValueError("Graphify graph must contain list fields: nodes and links")

    nodes = [_normalize_node(node, repo_root) for node in raw_nodes if isinstance(node, dict)]
    node_ids = {node["id"] for node in nodes}
    links: list[dict[str, Any]] = []
    duplicate_keys: set[tuple[str, str, str]] = set()
    duplicate_count = dangling_count = self_loops = 0
    relation_counts: Counter[str] = Counter()
    for raw in raw_links:
        if not isinstance(raw, dict):
            continue
        relation = str(raw.get("relation") or raw.get("type") or "unknown")
        source = _normalize_pathish(raw.get("source") or raw.get("from") or "", repo_root)
        target = _normalize_pathish(raw.get("target") or raw.get("to") or "", repo_root)
        if not source or not target:
            continue
        key = (source, target, relation)
        if key in duplicate_keys:
            duplicate_count += 1
            continue
        duplicate_keys.add(key)
        self_loops += int(source == target)
        dangling_count += int(source not in node_ids or target not in node_ids)
        relation_counts[relation] += 1
        links.append({"source": source, "target": target, "relation": relation, "provider": "graphify", "confidence": str(raw.get("confidence") or "unknown").lower()})

    nodes = sorted(_dedupe(nodes, lambda item: str(item["id"])), key=lambda item: item["id"])
    links = sorted(_dedupe(links, lambda item: f"{item['source']}|{item['target']}|{item['relation']}"), key=lambda item: (item["source"], item["target"], item["relation"]))
    graph = {"schema_version": "0.2", "provider": "graphify", "nodes": nodes, "links": links}
    summary = {
        "provider": "graphify",
        "nodes": len(nodes),
        "links": len(links),
        "relations": dict(sorted(relation_counts.items())),
        "dangling_links": dangling_count,
        "boundary_nodes": len({value for link in links for value in (link["source"], link["target"]) if value not in node_ids}),
        "self_loops": self_loops,
        "duplicate_links_removed": duplicate_count,
        "canonical_hash": _canonical_hash(graph),
        "known_relation_links": sum(relation_counts[relation] for relation in GRAPHIFY_RELATIONS),
        "valid": bool(nodes),
    }
    return {"graph": graph, "summary": summary}


def merge_graphify_enrichment(output_dir: Path) -> dict[str, Any]:
    graphify_path = output_dir / "graphify_graph_normalized.json"
    structural_path = output_dir / "structural_graph.json"
    if not graphify_path.exists() or not structural_path.exists():
        return {"merged_links": 0, "mapped_files": 0}
    graphify = json.loads(graphify_path.read_text(encoding="utf-8"))
    structural = json.loads(structural_path.read_text(encoding="utf-8"))
    internal_files = {
        _canonical_repo_path(str(node.get("path") or "")): str(node["id"])
        for node in structural.get("nodes", [])
        if node.get("type") == "file" and node.get("path")
    }
    graph_nodes = list(graphify.get("nodes", []))
    inferred_paths = _infer_graphify_paths(graph_nodes, set(internal_files))
    id_map: dict[str, str] = {}
    added_nodes: list[dict[str, Any]] = []
    added_links: list[dict[str, Any]] = []
    mapped_files = 0
    for node in graphify.get("nodes", []):
        raw_id = str(node["id"])
        graph_id = f"graphify:{hashlib.sha1(raw_id.encode()).hexdigest()[:16]}"
        id_map[raw_id] = graph_id
        added_nodes.append({**node, "id": graph_id, "provider": "graphify"})
        path = _canonical_repo_path(str(node.get("path") or inferred_paths.get(raw_id) or ""))
        added_nodes[-1]["path"] = path
        if path in internal_files:
            added_links.append({"source": internal_files[path], "target": graph_id, "relation": "graphify_symbol", "provider": "graphify", "confidence": "mapped"})
            mapped_files += 1
    for link in graphify.get("links", []):
        source = id_map.get(str(link["source"]))
        target = id_map.get(str(link["target"]))
        if source and target:
            added_links.append({**link, "source": source, "target": target})
    structural["nodes"] = _dedupe(structural.get("nodes", []) + added_nodes, lambda item: str(item["id"]))
    structural["links"] = _dedupe(structural.get("links", []) + added_links, lambda item: f"{item['source']}|{item['target']}|{item['relation']}")
    structural["summary"]["nodes"] = len(structural["nodes"])
    structural["summary"]["links"] = len(structural["links"])
    structural["summary"]["graphify_links"] = len(added_links)
    _write_json(structural_path, structural)
    _append_dependencies(output_dir / "dependencies.sqlite", added_links)
    graphify_with_paths = {**graphify, "nodes": [{**node, "path": _canonical_repo_path(str(node.get("path") or inferred_paths.get(str(node["id"])) or ""))} for node in graph_nodes]}
    endpoint_metrics = _enrich_endpoint_dependencies(output_dir / "endpoint_dependency_map.json", graphify_with_paths)
    enrichment = {
        "merged_links": len(added_links),
        "mapped_files": mapped_files,
        "endpoints_enriched": endpoint_metrics["endpoints_enriched"],
        "usable": mapped_files > 0 and endpoint_metrics["endpoints_enriched"] > 0,
        "relations": dict(Counter(link["relation"] for link in added_links)),
    }
    _write_json(output_dir / "graphify_enrichment.json", enrichment)
    return enrichment


def _run_scope(repo: Path, files: list[str], executable: str, timeout_seconds: int) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="mars-graphify-") as tmp:
        temp_root = Path(tmp)
        repo_copy = temp_root / repo.name
        repo_copy.mkdir()
        for relative in files:
            source = repo / relative
            if source.is_file():
                target = repo_copy / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
        try:
            completed = subprocess.run(
                [executable, "update", str(repo_copy), "--no-cluster"],
                cwd=temp_root,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return {"status": "timeout", "record": {"status": "timeout", "files": len(files), "message": f"Exceeded {timeout_seconds}s"}}
        if completed.returncode != 0:
            return {"status": "failed", "record": {"status": "failed", "files": len(files), "message": _trim_process_output(completed.stderr or completed.stdout)}}
        graph_path = repo_copy / "graphify-out" / "graph.json"
        if not graph_path.exists():
            return {"status": "missing_graph", "record": {"status": "missing_graph", "files": len(files), "message": "graph.json not produced"}}
        try:
            normalized = normalize_graphify_graph(json.loads(graph_path.read_text(encoding="utf-8")), repo_root=repo_copy)
        except (json.JSONDecodeError, ValueError) as exc:
            return {"status": "invalid_graph", "record": {"status": "invalid_graph", "files": len(files), "message": str(exc)}}
        return {"status": "ok", "normalized": normalized, "record": {"status": "ok", "files": len(files), "nodes": normalized["summary"]["nodes"], "links": normalized["summary"]["links"]}}


def _finalize_graphify(
    output_dir: Path,
    normalized: dict[str, Any],
    *,
    status: str,
    executable: str,
    source_files: list[str],
    covered_files: list[str],
    chunks: list[dict[str, Any]],
    min_coverage: float,
) -> dict[str, Any]:
    coverage = len(covered_files) / len(source_files) if source_files else 1.0
    summary = {
        **normalized["summary"],
        "status": status,
        "executable": executable,
        "source_files": len(source_files),
        "covered_files": len(covered_files),
        "coverage": round(coverage, 6),
        "min_coverage": min_coverage,
        "coverage_ok": coverage >= min_coverage,
        "chunks_total": len([item for item in chunks if item.get("scope") != "full"]),
        "chunks_failed": len([item for item in chunks if item.get("scope") != "full" and item.get("status") != "ok"]),
    }
    _write_json(output_dir / "graphify_graph_normalized.json", normalized["graph"])
    _write_json(output_dir / "graphify_summary.json", summary)
    _write_json(output_dir / "graphify_chunks.json", {"chunks": chunks})
    _write_json(output_dir / "graphify_coverage.json", {"coverage": coverage, "covered_files": covered_files, "uncovered_files": sorted(set(source_files) - set(covered_files)), "min_coverage": min_coverage, "ok": coverage >= min_coverage})
    _write_boundary_map(output_dir / "graphify_boundary_map.json", normalized["graph"])
    enrichment = merge_graphify_enrichment(output_dir)
    summary["mapped_files"] = enrichment.get("mapped_files", 0)
    summary["endpoints_enriched"] = enrichment.get("endpoints_enriched", 0)
    summary["merge_usable"] = enrichment.get("usable", False)
    summary["production_usable"] = bool(summary["coverage_ok"] and summary["merge_usable"])
    _write_json(output_dir / "graphify_summary.json", summary)
    return summary


def _merge_normalized(items: list[dict[str, Any]]) -> dict[str, Any]:
    nodes = _dedupe([node for item in items for node in item["graph"]["nodes"]], lambda item: str(item["id"]))
    links = _dedupe([link for item in items for link in item["graph"]["links"]], lambda item: f"{item['source']}|{item['target']}|{item['relation']}")
    return normalize_graphify_graph({"nodes": nodes, "links": links})


def _initial_chunks(repo: Path, files: list[str], max_chunk_files: int) -> list[tuple[str, list[str]]]:
    grouped: dict[str, list[str]] = {}
    for relative in files:
        key = relative.split("/", 1)[0] if "/" in relative else "root"
        grouped.setdefault(key, []).append(relative)
    chunks: list[tuple[str, list[str]]] = []
    for key, values in sorted(grouped.items()):
        for index in range(0, len(values), max_chunk_files):
            suffix = index // max_chunk_files + 1
            chunks.append((f"{_slug(key)}-{suffix:02d}", values[index : index + max_chunk_files]))
    return chunks


def _source_files(repo: Path) -> list[str]:
    return [
        path.relative_to(repo).as_posix()
        for path in sorted(repo.rglob("*"))
        if path.is_file()
        and path.suffix.lower() in GRAPHIFY_SUFFIXES
        and not any(part in IGNORED for part in path.relative_to(repo).parts)
    ]


def _resolve_executable(requested: str) -> str | None:
    for candidate in dict.fromkeys([requested, "graphify", "graphifyy"]):
        if not candidate:
            continue
        if resolved := shutil.which(candidate):
            return resolved
        sibling = Path(sys.executable).parent / candidate
        if sibling.is_file() and sibling.stat().st_mode & 0o111:
            return str(sibling)
    return None


def _write_fallback_summary(output_dir: Path, status: str, message: str, *, min_coverage: float) -> dict[str, Any]:
    summary = {"provider": "graphify", "status": status, "valid": False, "nodes": 0, "links": 0, "coverage": 0.0, "min_coverage": min_coverage, "coverage_ok": False, "message": message}
    output_dir.mkdir(parents=True, exist_ok=True)
    _write_json(output_dir / "graphify_summary.json", summary)
    _write_json(output_dir / "graphify_coverage.json", {"coverage": 0.0, "covered_files": [], "uncovered_files": [], "min_coverage": min_coverage, "ok": False})
    return summary


def _append_dependencies(path: Path, links: list[dict[str, Any]]) -> None:
    if not path.exists():
        return
    with sqlite3.connect(path) as conn:
        conn.executemany(
            "insert into dependencies(source, target, relation, provider, confidence) values (?, ?, ?, ?, ?)",
            [(str(link["source"]), str(link["target"]), str(link["relation"]), str(link.get("provider", "graphify")), str(link.get("confidence", "unknown"))) for link in links],
        )
        conn.commit()


def _write_boundary_map(path: Path, graph: dict[str, Any]) -> None:
    node_ids = {str(node["id"]) for node in graph.get("nodes", [])}
    unresolved_count = 0
    unresolved_sample: list[dict[str, Any]] = []
    boundary_nodes: set[str] = set()
    digest = hashlib.sha256()
    for link in graph.get("links", []):
        missing = [str(value) for value in (link["source"], link["target"]) if str(value) not in node_ids]
        if not missing:
            continue
        edge = {
            "source": link["source"],
            "target": link["target"],
            "relation": link["relation"],
            "missing": missing,
        }
        unresolved_count += 1
        boundary_nodes.update(missing)
        digest.update(json.dumps(edge, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8"))
        if len(unresolved_sample) < 1000:
            unresolved_sample.append(edge)
    sorted_boundary_nodes = sorted(boundary_nodes)
    _write_json(
        path,
        {
            "boundary_node_count": len(sorted_boundary_nodes),
            "boundary_nodes_sample": sorted_boundary_nodes[:5000],
            "boundary_nodes_truncated": len(sorted_boundary_nodes) > 5000,
            "unresolved_edge_count": unresolved_count,
            "unresolved_edges_sample": unresolved_sample,
            "unresolved_edges_truncated": unresolved_count > len(unresolved_sample),
            "unresolved_edges_sha256": digest.hexdigest(),
            "resolved": unresolved_count == 0,
        },
    )


def _enrich_endpoint_dependencies(path: Path, graphify: dict[str, Any]) -> dict[str, int]:
    if not path.exists():
        return {"endpoints_enriched": 0}
    data = json.loads(path.read_text(encoding="utf-8"))
    graph_node_paths = {str(node["id"]): _canonical_repo_path(str(node.get("path") or "")) for node in graphify.get("nodes", [])}
    incoming: dict[str, set[str]] = {}
    outgoing: dict[str, set[str]] = {}
    for link in graphify.get("links", []):
        source_path = graph_node_paths.get(str(link["source"]), "")
        target_path = graph_node_paths.get(str(link["target"]), "")
        relation = str(link["relation"])
        if source_path:
            outgoing.setdefault(source_path, set()).add(relation)
        if target_path:
            incoming.setdefault(target_path, set()).add(relation)
    for endpoint in data.get("endpoints", {}).values():
        source_file = _canonical_repo_path(str(endpoint.get("source_file") or ""))
        endpoint["incoming"] = sorted(set(endpoint.get("incoming", [])) | incoming.get(source_file, set()))
        endpoint["outgoing"] = sorted(set(endpoint.get("outgoing", [])) | outgoing.get(source_file, set()))
        endpoint["graphify_enriched"] = source_file in incoming or source_file in outgoing
    _write_json(path, data)
    return {"endpoints_enriched": len([item for item in data.get("endpoints", {}).values() if item.get("graphify_enriched")])}


def _normalize_node(raw: dict[str, Any], repo_root: Path | None) -> dict[str, Any]:
    raw_id = _normalize_pathish(raw.get("id") or raw.get("name") or raw.get("path") or "", repo_root)
    path = _normalize_pathish(raw.get("path") or raw.get("file") or raw.get("source") or "", repo_root)
    return {"id": raw_id, "type": str(raw.get("type") or raw.get("kind") or "unknown"), "label": str(raw.get("label") or raw.get("name") or path or raw_id), "path": path, "provider": "graphify"}


def _normalize_pathish(value: object, repo_root: Path | None) -> str:
    text = str(value).replace("\\", "/").strip()
    if repo_root and text:
        for root in sorted({repo_root.as_posix(), repo_root.resolve().as_posix()}, key=len, reverse=True):
            text = text.replace(root + "/", "")
            if text == root:
                return ""
    return _canonical_repo_path(text)


def _canonical_repo_path(value: str) -> str:
    text = value.replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    return "/".join(part for part in text.split("/") if part not in {"", "."})


def _infer_graphify_paths(nodes: list[dict[str, Any]], internal_paths: set[str]) -> dict[str, str]:
    by_stem: dict[str, list[str]] = {}
    for path in internal_paths:
        stem = Path(path).stem.lower()
        by_stem.setdefault(stem, []).append(path)
    result: dict[str, str] = {}
    for node in nodes:
        node_id = str(node.get("id") or "").lower()
        label = str(node.get("label") or "").lower()
        candidates: set[str] = set()
        for stem, paths in by_stem.items():
            if node_id == stem or node_id.endswith("_" + stem) or label == stem:
                candidates.update(paths)
        if len(candidates) == 1:
            result[str(node["id"])] = next(iter(candidates))
    return result


def _dedupe(items: list[dict[str, Any]], key: Callable[[dict[str, Any]], str]) -> list[dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for item in items:
        result.setdefault(key(item), item)
    return list(result.values())


def _canonical_hash(value: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


def _trim_process_output(value: str, limit: int = 1200) -> str:
    value = value.strip()
    return value if len(value) <= limit else value[:limit] + "...<truncated>"


def _slug(value: str) -> str:
    return "".join(char if char.isalnum() else "-" for char in value.lower()).strip("-") or "root"


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, separators=(",", ":"), ensure_ascii=True), encoding="utf-8")


def _write_gzip_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8", compresslevel=6) as handle:
        json.dump(value, handle, separators=(",", ":"), ensure_ascii=True)


def _read_gzip_json(path: Path) -> dict[str, Any]:
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        return json.load(handle)


def _emit(callback: Callable[[dict[str, Any]], None] | None, event_type: str, **payload: Any) -> None:
    if callback:
        callback({"type": event_type, **payload})
