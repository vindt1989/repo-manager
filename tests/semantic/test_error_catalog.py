from __future__ import annotations

import json
from pathlib import Path

from mars_docagent.error_catalog import build_error_catalog, write_error_catalog


ADVICE_SOURCE = """
package com.example;

@RestControllerAdvice
public class GlobalExceptionHandler {

    @ExceptionHandler(BadCredentialsException.class)
    public ResponseEntity<ErrorResponse> handleAuth(BadCredentialsException ex) {
        ErrorResponse body = new ErrorResponse("APAY_INVALID_CREDENTIALS", "Credenciales inválidas.");
        return new ResponseEntity<>(body, HttpStatus.UNAUTHORIZED);
    }

    @ExceptionHandler(Exception.class)
    public ResponseEntity<ErrorResponse> handleGeneric(Exception ex) {
        return new ResponseEntity<>(
            new ErrorResponse("APAY_INTERNAL_ERROR", "Error interno."),
            HttpStatus.INTERNAL_SERVER_ERROR);
    }
}
"""

ENTRYPOINT_SOURCE = """
package com.example;

public class CustomAuthenticationEntryPoint implements AuthenticationEntryPoint {
    public void commence(HttpServletRequest request) {
        var body = new ErrorResponse(
                "APAY_FORBIDDEN_ACCESS",
                "Acceso denegado.");
        response.setStatus(HttpStatus.FORBIDDEN.value());
    }
}
"""


def _setup(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    semantic = tmp_path / "semantic"
    semantic.mkdir(parents=True)
    (repo / "src").mkdir(parents=True)
    advice_rel = "src/GlobalExceptionHandler.java"
    entry_rel = "src/CustomAuthenticationEntryPoint.java"
    (repo / advice_rel).write_text(ADVICE_SOURCE, encoding="utf-8")
    (repo / entry_rel).write_text(ENTRYPOINT_SOURCE, encoding="utf-8")
    records = [
        {
            "record_type": "annotation",
            "annotation_name": "org.springframework.web.bind.annotation.RestControllerAdvice",
            "source_file": advice_rel,
        },
        {
            "record_type": "type_relation",
            "relation": "implements",
            "target_type": "AuthenticationEntryPoint",
            "target_symbol_id": "java:org.springframework.security.web.AuthenticationEntryPoint",
            "source_file": entry_rel,
        },
    ]
    (semantic / "java-semantic.jsonl").write_text(
        "\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8"
    )
    return semantic, repo


def test_build_error_catalog_extracts_application_codes(tmp_path: Path) -> None:
    semantic, repo = _setup(tmp_path)
    rows = build_error_catalog(semantic, repo)
    by_code = {row["code"]: row for row in rows}

    assert by_code["APAY_INVALID_CREDENTIALS"]["http_status"] == 401
    assert by_code["APAY_INVALID_CREDENTIALS"]["message"] == "Credenciales inválidas."
    assert "BadCredentialsException" in by_code["APAY_INVALID_CREDENTIALS"]["exceptions"]
    assert by_code["APAY_INTERNAL_ERROR"]["http_status"] == 500
    # Security responder outside the advice chain is still captured (multi-line ctor).
    assert by_code["APAY_FORBIDDEN_ACCESS"]["http_status"] == 403


def test_write_error_catalog_emits_artifacts(tmp_path: Path) -> None:
    semantic, repo = _setup(tmp_path)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "error_inventory.json").write_text(json.dumps({"errors": []}), encoding="utf-8")

    rows = write_error_catalog(semantic, repo, run_dir)

    catalog = json.loads((run_dir / "business_error_catalog.json").read_text(encoding="utf-8"))
    assert catalog["count"] == len(rows) >= 3
    inventory = json.loads((run_dir / "error_inventory.json").read_text(encoding="utf-8"))
    assert {row["code"] for row in inventory["business_errors"]} >= {
        "APAY_INVALID_CREDENTIALS",
        "APAY_INTERNAL_ERROR",
        "APAY_FORBIDDEN_ACCESS",
    }
