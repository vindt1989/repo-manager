from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

from .contracts import validate_contract
from .semantic_store import IngestionReport, ingest_semantic_jsonl, semantic_store_metrics
from .settings import env_value
from ._version import PIPELINE_VERSION


EventCallback = Callable[[dict[str, Any]], None]


@dataclass(frozen=True)
class SemanticFrontendConfig:
    executable: Path | None = None
    timeout_seconds: int = 900
    max_files: int = 0
    source_roots_file: Path | None = None


@dataclass(frozen=True)
class SemanticFrontendResult:
    status: str
    jsonl_path: Path
    database_path: Path
    summary_path: Path
    duration_seconds: float
    ingestion: IngestionReport
    metrics: dict[str, Any]
    stdout: str
    stderr: str


def run_java_semantic_frontend(
    repo_path: Path,
    output_dir: Path,
    *,
    config: SemanticFrontendConfig | None = None,
    event_callback: EventCallback | None = None,
) -> SemanticFrontendResult:
    config = config or SemanticFrontendConfig()
    repo = repo_path.resolve()
    if not repo.is_dir():
        raise FileNotFoundError(f"Repository does not exist: {repo}")
    output_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = output_dir / "java-semantic.jsonl"
    database_path = output_dir / "semantic_ir.sqlite"
    summary_path = output_dir / "semantic_summary.json"
    executable = _resolve_executable(config.executable)
    command = [
        str(executable),
        "--repo",
        str(repo),
        "--output-jsonl",
        str(jsonl_path),
        "--max-files",
        str(config.max_files),
        "--timeout",
        str(config.timeout_seconds),
    ]
    if config.source_roots_file:
        command.extend(["--source-roots-file", str(config.source_roots_file.resolve())])

    _emit(event_callback, "semantic_frontend_started", repo=str(repo), executable=str(executable))
    started = time.monotonic()
    try:
        completed = subprocess.run(
            command,
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=config.timeout_seconds,
            check=False,
            env=_java_environment(),
        )
    except subprocess.TimeoutExpired as error:
        _emit(event_callback, "semantic_frontend_failed", reason="timeout", timeout_seconds=config.timeout_seconds)
        raise TimeoutError(f"Java semantic frontend exceeded {config.timeout_seconds}s") from error
    duration = time.monotonic() - started
    if completed.returncode != 0:
        _emit(
            event_callback,
            "semantic_frontend_failed",
            reason="process_error",
            returncode=completed.returncode,
            stderr=completed.stderr[-4000:],
        )
        raise RuntimeError(
            f"Java semantic frontend failed with exit code {completed.returncode}: {completed.stderr[-4000:]}"
        )
    if not jsonl_path.is_file():
        raise RuntimeError("Java semantic frontend exited successfully without producing JSONL")

    ingestion = ingest_semantic_jsonl(jsonl_path, database_path)
    metrics = semantic_store_metrics(database_path)
    status = "ok"
    if (
        ingestion.records_rejected
        or metrics["java_files"]["failed"]
        or metrics["symbol_resolution_coverage"] < 0.9
    ):
        status = "partial"
    summary = {
        "schema_version": PIPELINE_VERSION,
        "pipeline_version": PIPELINE_VERSION,
        "status": status,
        "repo_path": str(repo),
        "duration_seconds": round(duration, 3),
        "artifacts": {
            "jsonl": str(jsonl_path),
            "database": str(database_path),
        },
        "ingestion": ingestion.as_dict(),
        "metrics": metrics,
        "process": {
            "returncode": completed.returncode,
            "stdout_tail": completed.stdout[-4000:],
            "stderr_tail": completed.stderr[-4000:],
        },
    }
    validate_contract("semantic_summary", summary)
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    _emit(
        event_callback,
        "semantic_frontend_completed",
        status=status,
        duration_seconds=round(duration, 3),
        files=metrics["java_files"]["total"],
        parse_coverage=metrics["parse_coverage"],
        resolution_coverage=metrics["resolution_coverage"],
        symbol_resolution_coverage=metrics["symbol_resolution_coverage"],
    )
    return SemanticFrontendResult(
        status=status,
        jsonl_path=jsonl_path,
        database_path=database_path,
        summary_path=summary_path,
        duration_seconds=duration,
        ingestion=ingestion,
        metrics=metrics,
        stdout=completed.stdout,
        stderr=completed.stderr,
    )


def _resolve_executable(explicit: Path | None) -> Path:
    if explicit:
        candidate = explicit.expanduser().resolve()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
        raise FileNotFoundError(f"Semantic frontend executable is not executable: {candidate}")
    environment = env_value("REPO_MANAGER_JAVA_SEMANTIC")
    candidates: Sequence[Path | str] = (
        Path(environment).expanduser() if environment else "",
        "repo-manager-java-semantic",
        Path(__file__).resolve().parents[2]
        / "semantic-frontends"
        / "java"
        / "build"
        / "install"
        / "repo-manager-java-semantic"
        / "bin"
        / "repo-manager-java-semantic",
    )
    for candidate in candidates:
        if not candidate:
            continue
        resolved = shutil.which(str(candidate))
        if resolved:
            return Path(resolved).resolve()
        path = Path(candidate)
        if path.is_file() and os.access(path, os.X_OK):
            return path.resolve()
    raise FileNotFoundError(
        "repo-manager-java-semantic was not found. Build it with "
        "semantic-frontends/java/gradlew installDist or set REPO_MANAGER_JAVA_SEMANTIC."
    )


def _java_environment() -> dict[str, str]:
    environment = {**os.environ, "LC_ALL": "C.UTF-8"}
    homebrew_jdk = Path("/opt/homebrew/opt/openjdk@21")
    if "JAVA_HOME" not in environment and homebrew_jdk.is_dir():
        environment["JAVA_HOME"] = str(homebrew_jdk)
        environment["PATH"] = f"{homebrew_jdk / 'bin'}:{environment.get('PATH', '')}"
    return environment


def _emit(callback: EventCallback | None, event: str, **payload: Any) -> None:
    if callback:
        callback({"event": event, **payload})
