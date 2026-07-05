from __future__ import annotations

import json
import queue
import shutil
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mars_docagent.delivery import recover_and_assemble_run
from mars_docagent.llm_writer import write_slices_with_llm
from mars_docagent.orchestrator import run_documentation_graph
from mars_docagent.run_logging import append_run_log, read_run_logs


class RunConflictError(Exception):
    pass


class V2RunManager:
    def __init__(self, vault_dir: Path) -> None:
        self.vault_dir = vault_dir.resolve()
        self.vault_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._cancel_event = threading.Event()
        self._active_run_id: str | None = None
        self._events: queue.Queue[dict[str, Any]] = queue.Queue()
        self._cleanup_orphaned_runs()

    def start(self, config: dict[str, Any]) -> dict[str, Any]:
        config = self._normalize_config(config)
        repo = Path(str(config.get("repo_path", ""))).expanduser().resolve()
        if not repo.is_dir():
            raise ValueError(f"Repository directory not found: {repo}")
        with self._lock:
            if self._thread and self._thread.is_alive():
                raise RunConflictError("A run is already active")
            run_id = "run-" + datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f")
            run_dir = self.vault_dir / "runs" / run_id
            run_dir.mkdir(parents=True, exist_ok=False)
            self._cancel_event = threading.Event()
            self._active_run_id = run_id
            self._write_ui_state(run_dir, status="running", stage="accepted", config=config, repo_path=str(repo))
            self.emit({"type": "run_accepted", "run_id": run_id, "repo_path": str(repo), "mode": config["mode"], "documentation_type": config["documentation_type"]})
            thread = threading.Thread(target=self._worker, args=(repo, config, self._cancel_event, run_id), daemon=True)
            self._thread = thread
            thread.start()
        return {"accepted": True, "run_id": run_id, "repo_path": str(repo)}

    def retry_failed(self, run_id: str, config: dict[str, Any]) -> dict[str, Any]:
        config = self._normalize_config(config)
        run_dir = self._run_dir(run_id)
        failed = self._read_json(run_dir / "failed_slices.json", {"slices": []}).get("slices", [])
        failed = [
            item
            for item in failed
            if isinstance(item, dict)
            and item.get("slice_id")
            and self._read_json(run_dir / "llm_traces" / f"{item['slice_id']}.json", {}).get("status", "failed") == "failed"
        ]
        pending = self._read_json(run_dir / "pending_slices.json", {"slices": []}).get("slices", [])
        slice_ids = list(
            dict.fromkeys(
                [str(item) for item in pending if item]
                + [str(item["slice_id"]) for item in failed if isinstance(item, dict) and item.get("slice_id")]
            )
        )
        if not slice_ids:
            raise ValueError("This run has no failed or pending slices")
        spent_tokens, spent_calls = self._llm_spend(run_dir)
        additional_tokens = int(config.get("llm_additional_token_budget", 200000))
        additional_calls = int(config.get("llm_additional_calls", 75))
        config["llm_token_budget"] = spent_tokens + additional_tokens
        config["llm_max_calls"] = spent_calls + additional_calls
        config["llm_continuation"] = {
            "spent_tokens": spent_tokens,
            "spent_calls": spent_calls,
            "additional_token_budget": additional_tokens,
            "additional_calls": additional_calls,
        }
        with self._lock:
            if self._thread and self._thread.is_alive():
                raise RunConflictError("A run is already active")
            self._cancel_event = threading.Event()
            self._active_run_id = run_id
            self._write_ui_state(run_dir, status="running", stage="llm", config=config)
            self._thread = threading.Thread(
                target=self._llm_worker,
                args=(run_dir, config, self._cancel_event, slice_ids),
                daemon=True,
            )
            self._thread.start()
        return {
            "accepted": True,
            "run_id": run_id,
            "slice_ids": slice_ids,
            "additional_token_budget": additional_tokens,
            "additional_calls": additional_calls,
            "total_token_ceiling": config["llm_token_budget"],
            "total_call_ceiling": config["llm_max_calls"],
        }

    def resume(self, run_id: str) -> dict[str, Any]:
        run_dir = self._run_dir(run_id)
        ui_state = self._read_json(run_dir / "ui_state.json", {})
        config = self._normalize_config(dict(ui_state.get("config") or {}))
        repo = Path(str(ui_state.get("repo_path") or config.get("repo_path") or "")).expanduser().resolve()
        if not repo.is_dir():
            raise ValueError(f"Repository directory not found: {repo}")
        with self._lock:
            if self._thread and self._thread.is_alive():
                raise RunConflictError("A run is already active")
            self._cancel_event = threading.Event()
            self._active_run_id = run_id
            self._write_ui_state(
                run_dir,
                status="running",
                stage="resuming",
                config=config,
                repo_path=str(repo),
            )
            self.emit({"type": "run_resumed", "run_id": run_id})
            self._thread = threading.Thread(
                target=self._worker,
                args=(repo, config, self._cancel_event, run_id),
                daemon=True,
            )
            self._thread.start()
        return {"accepted": True, "run_id": run_id, "resumed": True}

    def cancel(self) -> dict[str, Any]:
        with self._lock:
            if not self._thread or not self._thread.is_alive():
                return {"cancelled": False}
            self._cancel_event.set()
            run_id = self._active_run_id
        self.emit({"type": "run_cancel_requested", "run_id": run_id})
        return {"cancelled": True, "run_id": run_id}

    def stream(self):
        while True:
            try:
                yield self._events.get(timeout=15)
            except queue.Empty:
                yield {"type": "heartbeat", "ts": self._now()}

    def logs(self, run_id: str, *, limit: int = 2000) -> list[dict[str, Any]]:
        return read_run_logs(self._run_dir(run_id), limit=limit)

    def list_runs(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        runs_dir = self.vault_dir / "runs"
        if not runs_dir.exists():
            return rows
        for run_dir in sorted(runs_dir.glob("run-*"), reverse=True):
            rows.append(self.status(run_dir.name))
        return rows

    def status(self, run_id: str) -> dict[str, Any]:
        run_dir = self._run_dir(run_id)
        metadata = self._read_json(run_dir / "metadata.json", {})
        ui_state = self._read_json(run_dir / "ui_state.json", {})
        publication = self._read_json(run_dir / "publication_report.json", {})
        budget = self._read_json(run_dir / "context_budget_report.json", {"packs": []})
        coherence = self._read_json(run_dir / "coherence_report.json", {})
        llm_report = self._read_json(run_dir / "llm_write_report.json", {})
        final_gate = self._read_json(run_dir / "final_quality_gate.json", {})
        final_document = self._read_json(run_dir / "final_document_report.json", {})
        run_state = self._read_json(run_dir / "run_state.json", {})
        trace_dir = run_dir / "llm_traces"
        completed = []
        failed_traces = []
        trace_tokens = 0
        trace_calls = 0
        trace_status: dict[str, str] = {}
        if trace_dir.exists():
            for trace_path in sorted(trace_dir.glob("*.json")):
                trace = self._read_json(trace_path, {})
                trace_status[trace_path.stem] = str(trace.get("status") or "")
                trace_tokens += (trace.get("usage") or {}).get("total_tokens", 0)
                trace_calls += len(trace.get("attempts", []))
                if trace.get("status") == "completed":
                    completed.append(trace_path.stem)
                elif trace.get("status") == "failed":
                    failed_traces.append({"slice_id": trace_path.stem, "error": json.dumps((trace.get("validation") or {}).get("errors", []))})
        failed_state = self._read_json(run_dir / "failed_slices.json", {"slices": []}).get("slices", []) if trace_dir.exists() else []
        failed_state = [
            item
            for item in failed_state
            if isinstance(item, dict)
            and item.get("slice_id")
            and trace_status.get(str(item["slice_id"]), "failed") == "failed"
        ]
        failed_by_id = {str(item.get("slice_id")): item for item in failed_state + failed_traces if isinstance(item, dict) and item.get("slice_id")}
        failed = [failed_by_id[key] for key in sorted(failed_by_id)]
        pending = self._read_json(run_dir / "pending_slices.json", {"slices": []}).get("slices", [])
        artifacts = self._artifact_list(run_dir)
        status = ui_state.get("status", "completed" if metadata else "unknown")
        stage = ui_state.get("stage", "complete" if metadata else "unknown")
        if final_gate.get("stopped_by_guard") and status == "completed_with_backlog":
            status = "quality_stopped"
            stage = "llm_stopped"
        stop_reason = final_gate.get("stop_reason") or llm_report.get("stop_reason")
        configured_call_budget = int(ui_state.get("config", {}).get("llm_max_calls", 0))
        configured_token_budget = int(ui_state.get("config", {}).get("llm_token_budget", 0))
        if final_gate.get("stopped_by_guard") and not stop_reason:
            if configured_call_budget and max(trace_calls, int(llm_report.get("calls", 0))) >= configured_call_budget:
                stop_reason = "call_budget"
            elif configured_token_budget and max(trace_tokens, (llm_report.get("usage") or {}).get("total_tokens", 0)) >= configured_token_budget:
                stop_reason = "token_budget"
            else:
                stop_reason = "quality_guard"
        # A run that completes with a non-empty backlog (real public endpoints we
        # could not fully document) still produces a downloadable guide for the
        # endpoints that passed. Whether download is safe is already encoded in
        # download_allowed / final_document.ok — don't additionally require the
        # exact "completed" status, or the Download button vanishes on every
        # backlog run.
        succeeded = status in {"completed", "completed_with_backlog"}
        documentation_type = str(ui_state.get("config", {}).get("documentation_type") or "integration")
        guide_name = "end-to-end-guide.md" if documentation_type == "complete" else "integration-guide.md"
        is_v22 = run_state.get("schema_version") == "1.0"
        if is_v22:
            production_ready = bool(
                succeeded
                and run_state.get("download_allowed")
                and (run_dir / "public_docs" / guide_name).exists()
            )
        else:
            production_ready = bool(
                succeeded
                and final_gate.get("ok")
                and final_document.get("ok")
                and (run_dir / "public_docs" / guide_name).exists()
            )
        return {
            "run_id": run_id,
            "run_dir": str(run_dir),
            "repo_name": metadata.get("repo_name") or ui_state.get("repo_name") or "repository",
            "repo_path": metadata.get("repo_path") or ui_state.get("repo_path"),
            "status": status,
            "stage": stage,
            "stop_reason": stop_reason,
            "created_at": ui_state.get("created_at"),
            "updated_at": ui_state.get("updated_at"),
            "documentation_type": str(ui_state.get("config", {}).get("documentation_type") or "integration"),
            "config": ui_state.get("config", {}),
            "metrics": {
                "files_indexed": metadata.get("files_indexed", 0),
                "endpoints_detected": metadata.get("endpoints_detected", 0),
                "schemas_detected": metadata.get("schemas_detected", 0),
                "public_ready": publication.get("public_ready", metadata.get("public_ready", 0)),
                "public_degraded": final_document.get("degraded_endpoints", publication.get("by_publish_status", {}).get("partial", 0)),
                "public_excluded": final_document.get(
                    "excluded_endpoints",
                    sum(
                        count
                        for key, count in publication.get("by_publish_status", {}).items()
                        if key != "ready"
                    ),
                ),
                "slices": metadata.get("documentation_slices", 0),
                "context_packs": len(budget.get("packs", [])),
                "coherence_ok": coherence.get("ok"),
                "llm_completed": len(completed),
                "llm_failed": len(failed),
                "llm_tokens": max(trace_tokens, (llm_report.get("usage") or {}).get("total_tokens", 0)),
                "llm_calls": max(trace_calls, int(llm_report.get("calls", 0))),
                "llm_call_budget": configured_call_budget,
                "llm_token_budget": int(ui_state.get("config", {}).get("llm_token_budget", 0)),
                "llm_pending": len(pending),
                "graphify_coverage": metadata.get("graphify_coverage", 0.0),
                "graphify_coverage_ok": metadata.get("graphify_coverage_ok", False),
            },
            "production_ready": production_ready,
            "graphify": self._read_json(run_dir / "graphify_summary.json", {}),
            "publication": publication,
            "budget": budget,
            "coherence": coherence,
            "final_document": final_document,
            "completed_slices": completed,
            "failed_slices": failed,
            "pending_slices": pending,
            "artifacts": artifacts,
            "v22": self._v22_data(run_dir, run_state),
        }

    def artifact_path(self, run_id: str, relative: str) -> Path:
        run_dir = self._run_dir(run_id)
        path = (run_dir / relative).resolve()
        if run_dir not in path.parents or not path.is_file():
            raise FileNotFoundError(relative)
        return path

    def delete(self, run_id: str) -> None:
        with self._lock:
            if self._active_run_id == run_id and self._thread and self._thread.is_alive():
                raise RunConflictError("Cannot delete an active run")
        shutil.rmtree(self._run_dir(run_id))

    def emit(self, event: dict[str, Any]) -> None:
        event.setdefault("ts", self._now())
        run_id = event.get("run_id") or self._active_run_id
        if run_id:
            run_dir = self.vault_dir / "runs" / str(run_id)
            if run_dir.exists():
                append_run_log(run_dir, event)
        self._events.put(event)

    def _worker(self, repo: Path, config: dict[str, Any], cancel_event: threading.Event, run_id: str) -> None:
        run_dir: Path | None = self.vault_dir / "runs" / run_id

        # Maps Repo Manager 1.0 event types to stage names written to ui_state.json
        _V22_STAGE_MAP = {
            "understanding_started": "understanding",
            "understanding_completed": "functional_slicing",
            "functional_slicing_completed": "utility_gate",
            "llm_started": "llm",
        }

        def on_event(event: dict[str, Any]) -> None:
            nonlocal run_dir
            event_run_id = event.get("run_id")
            if event_run_id:
                self._active_run_id = str(event_run_id)
                run_dir = self.vault_dir / "runs" / str(event_run_id)
                stage_update: str | None = None
                if event.get("type") == "phase":
                    stage_update = str(event.get("name") or "deterministic")
                else:
                    stage_update = _V22_STAGE_MAP.get(str(event.get("type", "")))
                if stage_update and run_dir.exists():
                    self._write_ui_state(
                        run_dir,
                        status="running",
                        stage=stage_update,
                        config=config,
                        repo_path=str(repo),
                    )
            self.emit(event)

        try:
            result = run_documentation_graph(
                repo=repo,
                vault_dir=self.vault_dir,
                run_id=run_id,
                config=config,
                event_callback=on_event,
                cancel_event=cancel_event,
            )
            status = str(result.get("status") or "completed")
            stage = "complete" if status in {"completed", "completed_with_backlog"} else status
            self._write_ui_state(run_dir, status=status, stage=stage, config=config, repo_path=str(repo))
            event_type = "run_completed" if status in {"completed", "completed_with_backlog"} else "run_stopped"
            self.emit({"type": event_type, "run_id": run_id, "status": status})
        except InterruptedError:
            if run_dir:
                self._write_ui_state(run_dir, status="cancelled", stage="cancelled", config=config, repo_path=str(repo))
            self.emit({"type": "run_cancelled", "run_id": self._active_run_id})
        except Exception as exc:
            if run_dir:
                self._write_ui_state(run_dir, status="failed", stage="failed", config=config, error=str(exc), repo_path=str(repo))
            self.emit({"type": "run_failed", "run_id": self._active_run_id, "error": str(exc)})
        finally:
            with self._lock:
                self._thread = None

    def _llm_worker(
        self,
        run_dir: Path,
        config: dict[str, Any],
        cancel_event: threading.Event,
        slice_ids: list[str] | None,
    ) -> None:
        run_id = run_dir.name
        try:
            self._active_run_id = run_id
            self._write_ui_state(run_dir, status="running", stage="llm", config=config)
            self.emit({"type": "llm_started", "run_id": run_id, "retry": bool(slice_ids)})
            report = write_slices_with_llm(
                run_dir,
                slice_ids=slice_ids,
                model=str(config.get("model") or "") or None,
                temperature=float(config.get("temperature", 0)),
                max_tokens=int(config.get("max_tokens", 3200)),
                timeout_seconds=int(config.get("timeout_seconds", 240)),
                max_retries=int(config.get("llm_retries", 1)),
                max_total_tokens=int(config.get("llm_token_budget", 500000)),
                max_calls=int(config.get("llm_max_calls", 150)),
                writing_instructions=str(config.get("writing_instructions") or ""),
                documentation_type=str(config.get("documentation_type") or "integration"),
                event_callback=self.emit,
                cancel_event=cancel_event,
            )
            repo_root = Path(str(self._read_json(run_dir / "metadata.json", {}).get("repo_path") or self._read_json(run_dir / "ui_state.json", {}).get("repo_path")))
            delivery_report = recover_and_assemble_run(
                run_dir, repo_root, documentation_type=str(config.get("documentation_type") or "integration")
            )
            current_failed = self._read_json(run_dir / "failed_slices.json", {"slices": []}).get("slices", [])
            current_pending = self._read_json(run_dir / "pending_slices.json", {"slices": []}).get("slices", [])
            if report.get("cancelled") or cancel_event.is_set():
                status = "cancelled"
            elif report.get("stopped_by_guard"):
                status = "llm_incomplete"
            elif current_failed or current_pending:
                status = "llm_incomplete"
            elif not delivery_report.get("ok"):
                status = "assembly_failed"
            else:
                status = "completed"
            (run_dir / "final_quality_gate.json").write_text(
                json.dumps(
                    {
                        "ok": status == "completed",
                        "status": status,
                        "llm_completed": len(report["completed"]),
                        "llm_failed": len(current_failed),
                        "llm_pending": len(current_pending),
                        "llm_calls": report.get("calls", 0),
                        "llm_tokens": (report.get("usage") or {}).get("total_tokens", 0),
                        "token_budget": report.get("token_budget"),
                        "stopped_by_guard": report.get("stopped_by_guard", False),
                        "stop_reason": report.get("stop_reason"),
                        "final_document_ok": delivery_report.get("ok", False),
                        "published_endpoints": delivery_report.get("published_endpoints", 0),
                        "degraded_endpoints": delivery_report.get("degraded_endpoints", 0),
                        "excluded_endpoints": delivery_report.get("excluded_endpoints", 0),
                        "publication_policy": "Only deterministically validated slices are included; failed slices remain backlog.",
                    },
                    indent=2,
                    ensure_ascii=True,
                ),
                encoding="utf-8",
            )
            stage = {
                "cancelled": "cancelled",
                "llm_incomplete": "llm",
                "assembly_failed": "assembly_failed",
                "completed": "complete",
            }[status]
            self._write_ui_state(run_dir, status=status, stage=stage, config=config)
            event_type = "run_cancelled" if status == "cancelled" else ("run_stopped" if status != "completed" else "run_completed")
            self.emit(
                {
                    "type": event_type,
                    "run_id": run_id,
                    "completed": len(report["completed"]),
                    "failed": len(current_failed),
                    "pending": len(current_pending),
                    "status": status,
                }
            )
        except Exception as exc:
            self._write_ui_state(run_dir, status="failed", stage="llm", config=config, error=str(exc))
            self.emit({"type": "run_failed", "run_id": run_id, "error": str(exc)})
        finally:
            with self._lock:
                self._thread = None

    def _run_dir(self, run_id: str) -> Path:
        path = (self.vault_dir / "runs" / run_id).resolve()
        if not path.is_dir():
            raise FileNotFoundError(run_id)
        return path

    def _write_ui_state(
        self,
        run_dir: Path,
        *,
        status: str,
        stage: str,
        config: dict[str, Any],
        error: str = "",
        repo_path: str | None = None,
    ) -> None:
        previous = self._read_json(run_dir / "ui_state.json", {})
        data = {
            "status": status,
            "stage": stage,
            "error": error,
            "repo_path": repo_path or previous.get("repo_path"),
            "repo_name": Path(repo_path).name if repo_path else previous.get("repo_name"),
            "config": config,
            "created_at": previous.get("created_at") or self._now(),
            "updated_at": self._now(),
        }
        (run_dir / "ui_state.json").write_text(json.dumps(data, indent=2, ensure_ascii=True), encoding="utf-8")

    def _artifact_list(self, run_dir: Path) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for path in sorted(run_dir.rglob("*")):
            if not path.is_file() or path.name.startswith("."):
                continue
            relative = path.relative_to(run_dir).as_posix()
            if relative.startswith("llm_traces/"):
                continue
            rows.append({"path": relative, "size_bytes": path.stat().st_size, "kind": path.suffix.lstrip(".") or "file"})
        return rows

    @staticmethod
    def _read_json(path: Path, fallback: Any) -> Any:
        if not path.exists():
            return fallback
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return fallback

    @staticmethod
    def _now() -> str:
        return datetime.now(UTC).isoformat()

    @staticmethod
    def _normalize_config(config: dict[str, Any]) -> dict[str, Any]:
        mode = str(config.get("mode") or "user")
        normalized = dict(config)
        normalized["mode"] = mode
        # Documentation type: integration guide (default) vs. complete/end-to-end.
        # Only selectable in user mode; advanced runs stay on the integration path.
        doc_type = str(config.get("documentation_type") or "integration").lower()
        if doc_type not in {"integration", "complete"} or mode != "user":
            doc_type = "integration"
        normalized["documentation_type"] = doc_type
        normalized.setdefault("public_endpoint_coverage_threshold", 0.90)
        normalized.setdefault("error_coverage_threshold", 0.90)
        normalized.setdefault("max_inference_ratio", 0.05)
        if mode == "user":
            normalized.update(
                {
                    "run_llm": True,
                    "graph_provider": "hybrid",
                    "require_graphify": True,
                    "graphify_retries": 2,
                    "graphify_min_coverage": 0.9,
                    "graphify_max_chunk_files": 1200,
                    "llm_retries": 1,
                    "llm_token_budget": 500000,
                    "llm_max_calls": 150,
                    "temperature": 0,
                    "max_tokens": min(4000, max(1200, int(config.get("max_tokens") or 3200))),
                    "timeout_seconds": max(240, int(config.get("timeout_seconds") or 240)),
                }
            )
        else:
            normalized.setdefault("run_llm", True)
            normalized.setdefault("graph_provider", "hybrid")
            normalized.setdefault("require_graphify", False)
            normalized.setdefault("graphify_retries", 2)
            normalized.setdefault("graphify_min_coverage", 0.8)
            normalized.setdefault("graphify_max_chunk_files", 1200)
            normalized.setdefault("llm_retries", 1)
            normalized.setdefault("llm_token_budget", 500000)
            normalized.setdefault("llm_max_calls", 150)
            normalized.setdefault("llm_additional_token_budget", 200000)
            normalized.setdefault("llm_additional_calls", 75)
        # Repo Manager 1.0 semantic backbone: drive contracts from the semantic IR, skip the
        # graphify requirement, and size budgets for DeepSeek rather than Qwen.
        if mode == "user":
            normalized.setdefault("semantic", True)
        if normalized.get("semantic"):
            normalized["graph_provider"] = "internal"
            normalized["require_graphify"] = False
            normalized["max_tokens"] = max(32000, int(config.get("max_tokens") or 0))
            # Budget floors are ceilings, not targets: a run stops once every flow is
            # written, so small repos are unaffected. Raised so large repos (hundreds
            # of endpoints/flows) have room to finish the understanding loop AND the
            # per-flow writing without hitting the guard.
            normalized["llm_token_budget"] = max(16_000_000, int(config.get("llm_token_budget") or 0))
            normalized["llm_max_calls"] = max(800, int(config.get("llm_max_calls") or 0))
        return normalized

    def _cleanup_orphaned_runs(self) -> None:
        """Mark runs left in 'running' state without an active thread as 'interrupted'."""
        runs_dir = self.vault_dir / "runs"
        if not runs_dir.exists():
            return
        for run_dir in runs_dir.glob("run-*"):
            ui_path = run_dir / "ui_state.json"
            if not ui_path.exists():
                continue
            try:
                data = json.loads(ui_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            if data.get("status") == "running":
                data["status"] = "interrupted"
                data["stage"] = "interrupted"
                data["error"] = "Process was interrupted before completion."
                data["updated_at"] = self._now()
                try:
                    ui_path.write_text(json.dumps(data, indent=2, ensure_ascii=True), encoding="utf-8")
                except OSError:
                    pass

    def _v22_data(self, run_dir: Path, run_state: dict[str, Any]) -> dict[str, Any] | None:
        """Extract Repo Manager 1.0-specific metrics from run artefacts. Returns None for Repo Manager 1.0 runs."""
        if run_state.get("schema_version") != "1.0" and not (run_dir / "system_understanding.json").exists():
            return None
        audit = self._read_json(run_dir / "audit_report.json", {})
        critical = self._read_json(run_dir / "critical_quality_report.json", {})
        understanding = self._read_json(run_dir / "system_understanding.json", {})
        units_doc = self._read_json(run_dir / "documentation_units.json", {})
        factual_statuses = {"observed", "supported"}
        all_claims: list[dict[str, Any]] = []
        for field in ("systems", "components", "public_surfaces", "functional_areas",
                      "flows", "data_concepts", "external_dependencies"):
            all_claims.extend(understanding.get(field) or [])
        claims_factual = sum(1 for c in all_claims if c.get("status") in factual_statuses)
        sections_audit = audit.get("sections") or {}
        critical_gates = critical.get("gates") or {}
        return {
            "audit_health": audit.get("overall_health") or run_state.get("audit_health"),
            "utility_threshold_passed": run_state.get("utility_threshold_passed"),
            "audit_blockers": len(audit.get("blockers") or []),
            "audit_warnings": len(audit.get("warnings") or []),
            "understanding_readiness": understanding.get("documentation_readiness"),
            "understanding_claims_total": len(all_claims),
            "understanding_claims_factual": claims_factual,
            "understanding_open_questions": len(understanding.get("open_questions") or []),
            "units_count": len(units_doc.get("units") or []),
            "avg_utility_score": sections_audit.get("avg_utility_score"),
            "pct_utility_gte_threshold": sections_audit.get("pct_utility_gte_threshold"),
            "coherence_fails": len(sections_audit.get("coherence_fails") or []),
            "degraded_sections": len(sections_audit.get("degraded_sections") or []),
            "llm_deferred": len(run_state.get("llm_deferred") or []),
            "critical_quality_passed": critical.get("ok"),
            "public_endpoint_coverage": (critical_gates.get("public_endpoint_coverage") or {}).get("actual"),
            "success_and_error_coverage": (critical_gates.get("success_and_error_coverage") or {}).get("actual"),
            "inference_ratio": (critical_gates.get("inference_ratio") or {}).get("actual"),
            "contractual_inference_count": (critical_gates.get("contractual_inference") or {}).get("count"),
        }

    def _llm_spend(self, run_dir: Path) -> tuple[int, int]:
        tokens = 0
        calls = 0
        for trace_path in (run_dir / "llm_traces").glob("*.json"):
            trace = self._read_json(trace_path, {})
            tokens += int((trace.get("usage") or {}).get("total_tokens", 0))
            calls += len(trace.get("attempts") or [])
        return tokens, calls
