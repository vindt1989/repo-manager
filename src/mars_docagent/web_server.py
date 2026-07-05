from __future__ import annotations

import json
import ipaddress
import shutil
import tempfile
from pathlib import Path

from flask import Flask, Response, abort, jsonify, request, send_file, send_from_directory

from mars_docagent._version import PIPELINE_VERSION, PRODUCT_NAME, PRODUCT_VERSION
from mars_docagent.settings import env_value, int_env
from mars_docagent.web_manager import RunConflictError, V2RunManager


def create_app(*, vault_dir: Path | None = None) -> Flask:
    static_dir = Path(__file__).parent / "web"
    app = Flask(__name__, static_folder=None)
    manager = V2RunManager(vault_dir or Path(env_value("REPO_MANAGER_VAULT_DIR", "vault") or "vault"))

    @app.before_request
    def local_requests_only():
        if _request_allowed(request.remote_addr):
            return
        if env_value("REPO_MANAGER_ALLOW_PRIVATE_CLIENTS", "0") == "1" and _private_client(request.remote_addr):
            return
        else:
            abort(403)

    @app.get("/")
    def index():
        response = send_from_directory(static_dir, "index.html", max_age=0)
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        return response

    @app.get("/health")
    def health():
        return jsonify({"status": "ok", "product": PRODUCT_NAME, "version": PRODUCT_VERSION, "pipeline": PIPELINE_VERSION})

    @app.post("/api/runs")
    def start_run():
        try:
            return jsonify(manager.start(request.get_json(silent=True) or {})), 202
        except RunConflictError as exc:
            return jsonify({"error": str(exc), "code": "RUN_CONFLICT"}), 409
        except ValueError as exc:
            return jsonify({"error": str(exc), "code": "INVALID_REQUEST"}), 400

    @app.get("/api/events")
    def events():
        def generate():
            for event in manager.stream():
                yield f"data: {json.dumps(event, ensure_ascii=True)}\n\n"

        return Response(generate(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/api/runs/cancel")
    def cancel():
        return jsonify(manager.cancel())

    @app.get("/api/runs")
    def list_runs():
        return jsonify({"runs": manager.list_runs()})

    @app.get("/api/runs/<run_id>")
    def run_status(run_id: str):
        try:
            return jsonify(manager.status(run_id))
        except FileNotFoundError:
            return jsonify({"error": "Run not found"}), 404

    @app.get("/api/runs/<run_id>/logs")
    def run_logs(run_id: str):
        try:
            return jsonify({"logs": manager.logs(run_id, limit=min(10000, int(request.args.get("limit", "2000"))))})
        except FileNotFoundError:
            return jsonify({"error": "Run not found"}), 404

    @app.post("/api/runs/<run_id>/retry-failed")
    def retry_failed(run_id: str):
        try:
            return jsonify(manager.retry_failed(run_id, request.get_json(silent=True) or {})), 202
        except FileNotFoundError:
            return jsonify({"error": "Run not found"}), 404
        except RunConflictError as exc:
            return jsonify({"error": str(exc), "code": "RUN_CONFLICT"}), 409
        except ValueError as exc:
            return jsonify({"error": str(exc), "code": "INVALID_REQUEST"}), 400

    @app.post("/api/runs/<run_id>/resume")
    def resume_run(run_id: str):
        try:
            return jsonify(manager.resume(run_id)), 202
        except FileNotFoundError:
            return jsonify({"error": "Run not found"}), 404
        except RunConflictError as exc:
            return jsonify({"error": str(exc), "code": "RUN_CONFLICT"}), 409
        except ValueError as exc:
            return jsonify({"error": str(exc), "code": "INVALID_REQUEST"}), 400

    @app.delete("/api/runs/<run_id>")
    def delete_run(run_id: str):
        try:
            manager.delete(run_id)
            return jsonify({"deleted": True})
        except FileNotFoundError:
            return jsonify({"error": "Run not found"}), 404
        except RunConflictError as exc:
            return jsonify({"error": str(exc)}), 409

    @app.get("/api/runs/<run_id>/artifacts/<path:relative>")
    def artifact(run_id: str, relative: str):
        try:
            path = manager.artifact_path(run_id, relative)
            return send_file(path, as_attachment=request.args.get("download") == "1")
        except FileNotFoundError:
            return jsonify({"error": "Artifact not found"}), 404

    @app.get("/api/runs/<run_id>/download")
    def download(run_id: str):
        try:
            status = manager.status(run_id)
        except FileNotFoundError:
            return jsonify({"error": "Run not found"}), 404
        is_complete = status.get("documentation_type") == "complete"
        guide_name = "end-to-end-guide.md" if is_complete else "integration-guide.md"
        document = Path(status["run_dir"]) / "public_docs" / guide_name
        if not status.get("production_ready") or not document.is_file():
            label = "end-to-end guide" if is_complete else "integration guide"
            return jsonify({"error": f"Validated {label} is not available"}), 409
        return send_file(
            document,
            as_attachment=True,
            download_name=f"{status['repo_name']}-{guide_name}",
            mimetype="text/markdown",
        )

    @app.get("/api/runs/<run_id>/download-bundle")
    def download_bundle(run_id: str):
        try:
            status = manager.status(run_id)
        except FileNotFoundError:
            return jsonify({"error": "Run not found"}), 404
        archive_root = Path(tempfile.mkdtemp(prefix="repo-manager-"))
        archive_base = archive_root / f"{status['repo_name']}-{run_id}"
        archive = shutil.make_archive(str(archive_base), "zip", Path(status["run_dir"]))
        return send_file(archive, as_attachment=True, download_name=Path(archive).name)

    return app


app = create_app()


def _request_allowed(remote_addr: str | None) -> bool:
    return remote_addr in {"127.0.0.1", "::1"}


def _private_client(remote_addr: str | None) -> bool:
    if not remote_addr:
        return False
    try:
        address = ipaddress.ip_address(remote_addr)
    except ValueError:
        return False
    return address.is_private or address.is_loopback


def main() -> None:
    from mars_docagent.env_config import load_env_file

    load_env_file()
    app.run(
        host=env_value("REPO_MANAGER_UI_HOST", "127.0.0.1") or "127.0.0.1",
        port=int_env("REPO_MANAGER_UI_PORT", 8010),
        threaded=True,
        debug=False,
    )


if __name__ == "__main__":
    main()
