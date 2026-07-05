from __future__ import annotations

import argparse
import json
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from mars_docagent.api_extractor import extract_api_inventory
from mars_docagent.claims import write_slice_sections_and_claims
from mars_docagent.context_packer import build_context_packs
from mars_docagent.example_generator import generate_examples
from mars_docagent.fingerprint import build_repo_fingerprint
from mars_docagent.graphify_adapter import normalize_graphify_file, run_graphify_optional, write_graphify_skipped
from mars_docagent.indexer import index_repository
from mars_docagent.llm_writer import write_slices_with_llm
from mars_docagent.models import repo_name
from mars_docagent.publication_gate import build_contract_matrix
from mars_docagent.prepublish import scan_for_publication, write_prepublication_report
from mars_docagent.renderer import render_outputs
from mars_docagent.run_state import write_run_state
from mars_docagent.schema_extractor import extract_schema_catalog
from mars_docagent.settings import env_value, float_env, int_env
from mars_docagent.snapshots import write_contract_snapshot, write_repo_snapshot
from mars_docagent.slicing import build_documentation_slices
from mars_docagent.structural_graph import build_structural_graph
from mars_docagent.test_evidence import extract_test_evidence


def main(argv: list[str] | None = None) -> int:
    from mars_docagent.env_config import load_env_file

    load_env_file()
    parser = argparse.ArgumentParser(prog="repo-manager")
    subparsers = parser.add_subparsers(dest="command", required=True)
    analyze = subparsers.add_parser("analyze", help="Analyze a local repository deterministically.")
    analyze.add_argument("repo_path", help="Repository directory to analyze.")
    analyze.add_argument("--vault-dir", default=env_value("REPO_MANAGER_VAULT_DIR", "vault"), help="Local vault directory.")
    analyze.add_argument("--vertical", default="generic", help="Business vertical hint.")
    analyze.add_argument("--graphify-json", default=None, help="Optional existing graphify-out/graph.json to normalize.")
    analyze.add_argument("--graph-provider", choices=("internal", "hybrid"), default=env_value("REPO_MANAGER_GRAPH_PROVIDER", "internal"), help="Use only internal graph or add optional Graphify extraction.")
    analyze.add_argument("--graphify-bin", default=env_value("REPO_MANAGER_GRAPHIFY_BIN", "graphify"), help="Graphify executable name/path when graph-provider=hybrid.")
    analyze.add_argument("--graphify-timeout", type=int, default=int_env("REPO_MANAGER_GRAPHIFY_TIMEOUT", 120), help="Graphify timeout in seconds.")
    analyze.add_argument("--graphify-retries", type=int, default=int_env("REPO_MANAGER_GRAPHIFY_RETRIES", 2), help="Graphify retries before recursive chunking.")
    analyze.add_argument("--graphify-min-coverage", type=float, default=float_env("REPO_MANAGER_GRAPHIFY_MIN_COVERAGE", 0.9), help="Minimum Graphify coverage for production readiness.")
    analyze.add_argument("--graphify-max-chunk-files", type=int, default=int_env("REPO_MANAGER_GRAPHIFY_MAX_CHUNK_FILES", 1200), help="Maximum files in an initial Graphify chunk.")
    analyze.add_argument("--require-graphify", action="store_true", help="Mark the run non-production-ready when Graphify coverage is insufficient.")
    prepublish = subparsers.add_parser("prepublish-check", help="Scan a repository before publishing it.")
    prepublish.add_argument("repo_path", nargs="?", default=".", help="Repository directory to scan.")
    prepublish.add_argument("--output", default=None, help="Optional JSON report path.")
    write_slices = subparsers.add_parser("write-slices", help="Write public slice sections with an LLM from context packs.")
    write_slices.add_argument("run_dir", help="Existing deterministic run directory.")
    write_slices.add_argument("--slice-id", action="append", default=None, help="Slice id to write. Can be repeated.")
    write_slices.add_argument("--limit", type=int, default=None, help="Maximum number of selected slices to write.")
    write_slices.add_argument("--model", default=None, help="LiteLLM model alias. Defaults to REPO_MANAGER_WRITER_MODEL or legacy MARS_WRITER_MODEL.")
    write_slices.add_argument("--temperature", type=float, default=0.2, help="LLM temperature.")
    write_slices.add_argument("--max-tokens", type=int, default=4096, help="Maximum output tokens.")
    write_slices.add_argument("--timeout", type=int, default=180, help="Provider timeout in seconds.")
    run = subparsers.add_parser("run", help="Run the checkpointed Repo Manager 1.0 orchestration pipeline.")
    run.add_argument("repo_path", help="Repository directory to document.")
    run.add_argument("--vault-dir", default=env_value("REPO_MANAGER_VAULT_DIR", "vault"))
    run.add_argument("--vertical", default="generic")
    run.add_argument("--graph-provider", choices=("internal", "hybrid"), default="hybrid")
    run.add_argument("--require-graphify", action="store_true")
    run.add_argument("--no-llm", action="store_true")
    run.add_argument("--semantic", action="store_true", help="Use the semantic backbone for contracts (path-agnostic).")
    run.add_argument("--llm-token-budget", type=int, default=None, help="Total LLM token budget for the writing phase.")
    run.add_argument("--llm-max-calls", type=int, default=None, help="Maximum LLM calls for the writing phase.")
    run.add_argument("--model", default=None)
    args = parser.parse_args(argv)

    if args.command == "analyze":
        result = analyze_repository(
            Path(args.repo_path),
            Path(args.vault_dir),
            args.vertical,
            graphify_json=Path(args.graphify_json) if args.graphify_json else None,
            graph_provider=args.graph_provider,
            graphify_bin=args.graphify_bin,
            graphify_timeout=args.graphify_timeout,
            graphify_retries=args.graphify_retries,
            graphify_min_coverage=args.graphify_min_coverage,
            graphify_max_chunk_files=args.graphify_max_chunk_files,
            require_graphify=args.require_graphify,
        )
        print(json.dumps(result, indent=2, ensure_ascii=True))
        return 0
    if args.command == "prepublish-check":
        if args.output:
            report = write_prepublication_report(Path(args.repo_path), Path(args.output))
        else:
            report = scan_for_publication(Path(args.repo_path))
        print(json.dumps(report, indent=2, ensure_ascii=True))
        return 0 if report["ok"] else 1
    if args.command == "write-slices":
        report = write_slices_with_llm(
            Path(args.run_dir),
            slice_ids=args.slice_id,
            limit=args.limit,
            model=args.model,
            temperature=args.temperature,
            max_tokens=args.max_tokens,
            timeout_seconds=args.timeout,
        )
        print(json.dumps(report, indent=2, ensure_ascii=True))
        return 0 if not report["failed"] else 1
    if args.command == "run":
        from datetime import UTC

        from mars_docagent.orchestrator import run_documentation_graph

        run_id = "run-" + datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f")
        result = run_documentation_graph(
            repo=Path(args.repo_path).resolve(),
            vault_dir=Path(args.vault_dir).resolve(),
            run_id=run_id,
            config={
                "vertical": args.vertical,
                "graph_provider": args.graph_provider,
                "require_graphify": args.require_graphify,
                "run_llm": not args.no_llm,
                "semantic": args.semantic,
                "model": args.model or "",
                **({"llm_token_budget": args.llm_token_budget} if args.llm_token_budget else {}),
                **({"llm_max_calls": args.llm_max_calls} if args.llm_max_calls else {}),
            },
        )
        print(json.dumps(result, indent=2, ensure_ascii=True))
        return 0 if result.get("status") in {
            "completed",
            "completed_with_backlog",
            "critical_quality_blocked",
        } else 1
    return 2


def analyze_repository(
    repo_path: Path,
    vault_dir: Path,
    vertical: str = "generic",
    graphify_json: Path | None = None,
    graph_provider: str = "internal",
    graphify_bin: str = "graphify",
    graphify_timeout: int = 120,
    graphify_retries: int = 2,
    graphify_min_coverage: float = 0.9,
    graphify_max_chunk_files: int = 1200,
    require_graphify: bool = False,
    documentation_type: str = "integration",
    event_callback: Callable[[dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
    run_id: str | None = None,
) -> dict[str, object]:
    repo = repo_path.resolve()
    run_id = run_id or "run-" + datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir = vault_dir.resolve() / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    def emit(phase: int, name: str, **payload: Any) -> None:
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("run cancelled")
        if event_callback:
            event_callback({"type": "phase", "phase": phase, "name": name, "run_id": run_id, **payload})

    emit(1, "indexing")
    indexed = index_repository(repo, run_dir)
    repo_snapshot = write_repo_snapshot(run_dir, repo, indexed)
    emit(2, "technical_extraction", files_indexed=len(indexed))
    endpoints = extract_api_inventory(repo, [item.path for item in indexed], run_dir)
    build_repo_fingerprint(repo, indexed, endpoints, run_dir, snapshot_id=str(repo_snapshot["snapshot_id"]))
    schemas = extract_schema_catalog(repo, [item.path for item in indexed], run_dir)
    test_evidence = extract_test_evidence(repo, [item.path for item in indexed], endpoints, run_dir)
    emit(3, "structural_graph", endpoints_detected=len(endpoints), schemas_detected=len(schemas))
    structural_graph = build_structural_graph(indexed, endpoints, run_dir, schemas=schemas, test_evidence=test_evidence)
    graphify_summary = None
    if graphify_json:
        graphify_summary = normalize_graphify_file(graphify_json, run_dir, repo_root=repo)["summary"]
    elif graph_provider == "hybrid":
        graphify_summary = run_graphify_optional(
            repo,
            run_dir,
            executable=graphify_bin,
            timeout_seconds=graphify_timeout,
            max_retries=graphify_retries,
            min_coverage=graphify_min_coverage,
            max_chunk_files=graphify_max_chunk_files,
            event_callback=event_callback,
        )
    else:
        graphify_summary = write_graphify_skipped(run_dir)
    emit(4, "contract_matrix")
    contracts = build_contract_matrix(endpoints, run_dir, test_evidence=test_evidence, schemas=schemas, repo_root=repo)
    contract_snapshot = write_contract_snapshot(run_dir, contracts)
    examples = generate_examples(contracts, schemas, run_dir)
    emit(5, "documentation_slices", public_ready=len([item for item in contracts if item.publish_status == "ready"]))
    slices = build_documentation_slices(contracts, schemas, examples, run_dir)
    emit(6, "context_packing", slices=len(slices))
    context_budget = build_context_packs(slices, contracts, schemas, examples, run_dir)
    emit(8, "claims_and_coherence", context_packs=len(context_budget["packs"]))
    coherence_report = write_slice_sections_and_claims(slices, contracts, schemas, examples, run_dir)
    emit(9, "assembly")
    render_outputs(contracts, run_dir, repo_name(repo), schemas=schemas, examples=examples, documentation_type=documentation_type)
    completed_slices = [item["slice_id"] for item in slices]
    write_run_state(
        run_dir,
        run_id=run_id,
        repo_path=repo,
        phase=10,
        indexed=indexed,
        completed_slices=completed_slices,
        failed_slices=[],
        pending_slices=[],
    )

    metadata = {
        "run_id": run_id,
        "repo_name": repo_name(repo),
        "repo_path": str(repo),
        "vertical": vertical,
        "files_indexed": len(indexed),
        "endpoints_detected": len(endpoints),
        "schemas_detected": len(schemas),
        "test_evidence_direct": len([item for item in test_evidence.values() if item.level == "direct"]),
        "graph_nodes": structural_graph["summary"]["nodes"],
        "graph_links": structural_graph["summary"]["links"],
        "graphify_links": graphify_summary["links"] if graphify_summary else None,
        "graphify_status": graphify_summary.get("status", "provided_json") if graphify_summary else None,
        "public_ready": len([item for item in contracts if item.publish_status == "ready"]),
        "examples_generated": len(examples),
        "documentation_slices": len(slices),
        "context_packs": len(context_budget["packs"]),
        "coherence_ok": coherence_report["ok"],
        "graphify_coverage": graphify_summary.get("coverage", 0.0) if graphify_summary else 0.0,
        "graphify_coverage_ok": bool(graphify_summary and graphify_summary.get("coverage_ok")),
        "graphify_merge_usable": bool(graphify_summary and graphify_summary.get("merge_usable")),
        "repo_snapshot_id": repo_snapshot["snapshot_id"],
        "contract_version": contract_snapshot["contract_version"],
        "production_ready": bool(
            coherence_report["ok"]
            and (
                not require_graphify
                or (
                    graphify_summary
                    and graphify_summary.get("coverage_ok")
                    and graphify_summary.get("merge_usable")
                )
            )
        ),
    }
    (run_dir / "metadata.json").write_text(json.dumps(metadata, indent=2, ensure_ascii=True), encoding="utf-8")
    (run_dir / "production_gate.json").write_text(
        json.dumps(
            {
                "ok": metadata["production_ready"],
                "coherence_ok": coherence_report["ok"],
                "graphify_required": require_graphify,
                "graphify_coverage": metadata["graphify_coverage"],
                "graphify_coverage_ok": metadata["graphify_coverage_ok"],
                "graphify_merge_usable": metadata["graphify_merge_usable"],
                "reasons": [
                    reason
                    for condition, reason in (
                        (not coherence_report["ok"], "deterministic_coherence_failed"),
                        (require_graphify and not metadata["graphify_coverage_ok"], "graphify_coverage_below_policy"),
                        (require_graphify and not metadata["graphify_merge_usable"], "graphify_merge_not_usable"),
                    )
                    if condition
                ],
            },
            indent=2,
            ensure_ascii=True,
        ),
        encoding="utf-8",
    )
    emit(10, "deterministic_complete", **metadata)
    return {"run_id": run_id, "run_dir": str(run_dir), **metadata}


if __name__ == "__main__":
    raise SystemExit(main())
