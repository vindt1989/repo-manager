from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Iterable

from mars_docagent.models import Endpoint, TestEvidence


TEST_PATH_MARKERS = ("/src/test/", "src/test/", "/test/", "tests/")


def extract_test_evidence(repo_path: Path, indexed_paths: Iterable[str], endpoints: list[Endpoint], output_dir: Path) -> dict[tuple[str, str], TestEvidence]:
    repo = repo_path.resolve()
    test_files = [relative for relative in indexed_paths if _is_test_file(relative)]
    result: dict[tuple[str, str], TestEvidence] = {}
    for endpoint in endpoints:
        matches = _matches_for_endpoint(repo, test_files, endpoint)
        result[(endpoint.method, endpoint.path)] = TestEvidence(
            method=endpoint.method,
            path=endpoint.path,
            level=_level(matches),
            files=sorted({item["file"] for item in matches}),
            reasons=sorted({item["reason"] for item in matches}),
        )
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "test_evidence.json").write_text(
        json.dumps({"endpoints": [item.to_dict() for item in result.values()]}, indent=2, ensure_ascii=True),
        encoding="utf-8",
    )
    return result


def _matches_for_endpoint(repo: Path, test_files: list[str], endpoint: Endpoint) -> list[dict[str, str]]:
    matches: list[dict[str, str]] = []
    concrete_path = _path_pattern(endpoint.path)
    for relative in test_files:
        path = repo / relative
        try:
            content = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if concrete_path.search(content) and _method_pattern(endpoint.method).search(content) and _asserts_status(content, endpoint.status_codes):
            matches.append({"file": relative, "reason": "direct_path_method_status"})
        elif concrete_path.search(content) and _method_pattern(endpoint.method).search(content):
            matches.append({"file": relative, "reason": "direct_path_method"})
        elif endpoint.operation_id and endpoint.operation_id in content:
            matches.append({"file": relative, "reason": "operation_id"})
        elif endpoint.source_file.rsplit("/", 1)[-1].replace(".java", "") in content:
            matches.append({"file": relative, "reason": "module_related"})
    return matches


def _level(matches: list[dict[str, str]]) -> str:
    reasons = {item["reason"] for item in matches}
    if "direct_path_method_status" in reasons:
        return "direct"
    if "direct_path_method" in reasons:
        return "indirect"
    if "operation_id" in reasons or "module_related" in reasons:
        return "module_related"
    return "none"


def _is_test_file(relative: str) -> bool:
    lower = relative.lower()
    return any(marker in lower for marker in TEST_PATH_MARKERS) or lower.endswith(("test.java", "tests.java", "_test.py", "test.py"))


def _path_pattern(path: str) -> re.Pattern[str]:
    escaped = re.escape(path)
    escaped = re.sub(r"\\\{[^}]+\\\}", r"[^/\"']+", escaped)
    return re.compile(escaped)


def _method_pattern(method: str) -> re.Pattern[str]:
    return re.compile(rf"\b{re.escape(method.lower())}\s*\(|\b{re.escape(method.upper())}\b|\.{re.escape(method.lower())}\s*\(", re.IGNORECASE)


def _asserts_status(content: str, status_codes: list[str]) -> bool:
    if not status_codes:
        return False
    status_aliases = {
        "200": ("isOk", "SC_OK", "OK"),
        "201": ("isCreated", "SC_CREATED", "CREATED"),
        "202": ("isAccepted", "SC_ACCEPTED", "ACCEPTED"),
        "204": ("isNoContent", "SC_NO_CONTENT", "NO_CONTENT"),
        "400": ("isBadRequest", "SC_BAD_REQUEST", "BAD_REQUEST"),
        "401": ("isUnauthorized", "SC_UNAUTHORIZED", "UNAUTHORIZED"),
        "403": ("isForbidden", "SC_FORBIDDEN", "FORBIDDEN"),
        "404": ("isNotFound", "SC_NOT_FOUND", "NOT_FOUND"),
        "409": ("isConflict", "SC_CONFLICT", "CONFLICT"),
        "500": ("isInternalServerError", "SC_INTERNAL_SERVER_ERROR", "INTERNAL_SERVER_ERROR"),
    }
    status_seen = any(code in content or any(alias in content for alias in status_aliases.get(code, ())) for code in status_codes)
    return status_seen and any(token in content for token in ("status", "statusCode", "andExpect", "assertThat"))
