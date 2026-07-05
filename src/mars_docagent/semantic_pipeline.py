from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .error_tracer import compute_error_coverage, trace_error_contracts
from .frameworks import (
    JaxRsFrameworkAdapter,
    OpenApiFrameworkAdapter,
    SpringFrameworkAdapter,
)
from .frameworks.base import reconcile_endpoint_surfaces
from .request_tracer import trace_request_contracts
from .response_tracer import trace_response_contracts
from .security_model import trace_security_contracts
from .semantic_frontend import SemanticFrontendConfig, run_java_semantic_frontend
from .semantic_graph import build_semantic_graph
from ._version import PIPELINE_VERSION


WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
USEFUL_REQUEST = {"complete", "command_json", "multipart", "primitive", "binary"}
USEFUL_RESPONSE = {"complete"}


@dataclass
class SemanticExtractionResult:
    pipeline_version: str
    repo_path: str
    semantic_store: str
    semantic_graph: str
    endpoint_count: int
    coverage: dict[str, Any]
    artifacts: dict[str, str] = field(default_factory=dict)


def run_semantic_extraction(
    repo_path: Path,
    output_dir: Path,
    *,
    java_executable: Path,
    timeout_seconds: int = 900,
) -> SemanticExtractionResult:
    """Run the full deterministic Repo Manager 1.0 extraction chain (no LLM).

    semantic frontend -> framework endpoints -> request/response/security/error
    contracts -> unified semantic graph -> coverage summary. This is the
    evidence substrate the LLM understanding loop (B09+) consumes.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    frontend = run_java_semantic_frontend(
        repo_path,
        output_dir,
        config=SemanticFrontendConfig(executable=java_executable, timeout_seconds=timeout_seconds),
    )
    db = frontend.database_path

    endpoints = reconcile_endpoint_surfaces(
        [
            *SpringFrameworkAdapter(repo_path=repo_path).extract_endpoints(db),
            *JaxRsFrameworkAdapter().extract_endpoints(db),
            *OpenApiFrameworkAdapter(repo_path).extract_endpoints(db),
        ]
    )

    request = {(c.endpoint_method, c.endpoint_path): c for c in trace_request_contracts(endpoints, db)}
    response = {(c.endpoint_method, c.endpoint_path): c for c in trace_response_contracts(endpoints, db)}
    security = {
        (c.endpoint_method, c.endpoint_path): c
        for c in trace_security_contracts(endpoints, db, repo_path=repo_path)
    }
    errors = {
        (c.endpoint_method, c.endpoint_path): c
        for c in trace_error_contracts(
            endpoints,
            db,
            security_contracts=security,
            response_contracts=response,
            request_contracts=request,
        )
    }

    graph_path = build_semantic_graph(
        db,
        endpoints,
        request_contracts=request,
        response_contracts=response,
        security_contracts=security,
        error_contracts=errors,
        output_path=output_dir / "semantic_graph.sqlite",
    )

    coverage = _coverage(endpoints, request, response, security, errors)
    artifacts = _write_artifacts(output_dir, endpoints, request, response, security, errors, coverage)
    artifacts["semantic_graph"] = str(graph_path)

    result = SemanticExtractionResult(
        pipeline_version=PIPELINE_VERSION,
        repo_path=str(repo_path),
        semantic_store=str(db),
        semantic_graph=str(graph_path),
        endpoint_count=len(endpoints),
        coverage=coverage,
        artifacts=artifacts,
    )
    (output_dir / "semantic_extraction.json").write_text(
        json.dumps(asdict(result), indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return result


def _coverage(
    endpoints: list[Any],
    request: dict[tuple[str, str], Any],
    response: dict[tuple[str, str], Any],
    security: dict[tuple[str, str], Any],
    errors: dict[tuple[str, str], Any],
) -> dict[str, Any]:
    total = len(endpoints) or 1
    writes = [e for e in endpoints if e.method in WRITE_METHODS]
    # A write request is "useful" when it has a real body contract or has been
    # resolved to having no body (e.g. DELETE by id); only partial/dynamic/
    # unresolved bodies count against coverage.
    request_useful = sum(
        1
        for e in writes
        if (c := request.get((e.method, e.absolute_path))) and (c.status in USEFUL_REQUEST or c.status == "none")
    )
    response_useful = sum(
        1
        for e in endpoints
        if (c := response.get((e.method, e.absolute_path))) and (c.status in USEFUL_RESPONSE or c.status == "none")
    )
    security_resolved = sum(
        1
        for e in endpoints
        if (c := security.get((e.method, e.absolute_path))) and c.status != "unknown"
    )
    public = sum(1 for c in security.values() if c.public)
    error_coverage = compute_error_coverage(errors.values(), security_contracts=security)
    return {
        "schema_version": PIPELINE_VERSION,
        "endpoints_detected": len(endpoints),
        "endpoints_public": public,
        "write_endpoints": len(writes),
        "request_useful_coverage": (request_useful / len(writes)) if writes else 1.0,
        "response_useful_coverage": response_useful / total,
        "security_requirement_coverage": security_resolved / total,
        "success_status_coverage": error_coverage["success_status_coverage"],
        "security_error_coverage": error_coverage["security_error_coverage"],
        "functional_error_coverage": error_coverage["functional_error_coverage"],
        "error_payload_coverage": error_coverage["error_payload_coverage"],
    }


def _write_artifacts(
    output_dir: Path,
    endpoints: list[Any],
    request: dict[tuple[str, str], Any],
    response: dict[tuple[str, str], Any],
    security: dict[tuple[str, str], Any],
    errors: dict[tuple[str, str], Any],
    coverage: dict[str, Any],
) -> dict[str, str]:
    files = {
        "endpoints": [
            {
                "method": e.method,
                "path": e.absolute_path,
                "handler_symbol": e.runtime_handler_symbol,
                "source": e.source,
                "source_file": e.source_file,
                "line": e.start_line,
            }
            for e in endpoints
        ],
        "request_contracts": [c.to_dict() for c in request.values()],
        "response_contracts": [c.to_dict() for c in response.values()],
        "security_contracts": [c.to_dict() for c in security.values()],
        "error_contracts": [c.to_dict() for c in errors.values()],
        "coverage_v24": coverage,
    }
    artifacts: dict[str, str] = {}
    for name, payload in files.items():
        path = output_dir / f"{name}.json"
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=False, default=_json_default), encoding="utf-8")
        artifacts[name] = str(path)
    return artifacts


def _json_default(value: Any) -> Any:
    if hasattr(value, "to_dict"):
        return value.to_dict()
    if hasattr(value, "__dict__"):
        return value.__dict__
    return str(value)
