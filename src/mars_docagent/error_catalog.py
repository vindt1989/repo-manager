"""Build a business-error catalog from the exception-handling advice.

The legacy ``error_inventory.json`` only carried HTTP status codes scraped from
endpoint annotations (empty for services that centralise error handling in a
``@ControllerAdvice``). This module locates the advice class(es) from the
semantic IR and extracts the *application* error codes they emit (e.g.
``APAY_OPERATION_TIMEOUT``), pairing each with the exception it handles, the HTTP
status, a human message and source evidence.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .exception_mapper import STATUS_NAMES, category_for

ADVICE_ANNOTATIONS = {"ControllerAdvice", "RestControllerAdvice"}
# Security components that render error bodies outside the MVC advice chain.
RESPONDER_INTERFACES = ("AuthenticationEntryPoint", "AccessDeniedHandler")
_STATUS_BY_NAME = dict(STATUS_NAMES)

_HANDLER_RE = re.compile(r"@ExceptionHandler\b")
_HANDLED_TYPE_RE = re.compile(r"([A-Za-z_][\w.]*)\.class")
_STATUS_RE = re.compile(r"HttpStatus\.([A-Z_]+)")
_RESPONSE_CTOR_RE = re.compile(r'new\s+\w*Response\w*\s*\(\s*"([A-Za-z][A-Za-z0-9_]*)"\s*(?:,\s*"((?:\\.|[^"\\])*)")?')
_CODE_ASSIGN_RE = re.compile(r'(?:errorCode|code)\s*=\s*"([A-Za-z][A-Za-z0-9_]*)"')


def build_error_catalog(semantic_dir: Path, repo: Path) -> list[dict[str, Any]]:
    """Return one row per (advice class, exception block, application code)."""
    advice_files = _advice_source_files(semantic_dir)
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for relative in sorted(advice_files):
        path = repo / relative
        try:
            text = path.read_text(encoding="utf-8")
        except (FileNotFoundError, UnicodeDecodeError):
            continue
        for block in _handler_blocks(text) or [_Block(text, 1)]:
            exceptions = _handled_exceptions(block.text)
            status_name = _first(_STATUS_RE.findall(block.text))
            status = _STATUS_BY_NAME.get(status_name) if status_name else None
            for code, message in _codes(block.text):
                key = (code, ",".join(exceptions))
                if key in seen:
                    continue
                seen.add(key)
                exception_simple = exceptions[0].rsplit(".", 1)[-1] if exceptions else ""
                rows.append(
                    {
                        "code": code,
                        "http_status": status,
                        "http_status_name": status_name,
                        "exceptions": exceptions,
                        "message": message,
                        "category": category_for(status, exception_simple or code),
                        "source_file": relative,
                        "line": block.line,
                        "evidence": f"{relative}:{block.line}",
                    }
                )
    rows.sort(key=lambda row: (row["http_status"] or 999, row["code"]))
    return rows


def write_error_catalog(semantic_dir: Path, repo: Path, run_dir: Path) -> list[dict[str, Any]]:
    """Persist the business-error catalog and repopulate ``error_inventory.json``."""
    rows = build_error_catalog(semantic_dir, repo)
    (run_dir / "business_error_catalog.json").write_text(
        json.dumps({"errors": rows, "count": len(rows)}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    inventory_path = run_dir / "error_inventory.json"
    inventory: dict[str, Any] = {}
    if inventory_path.is_file():
        try:
            inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            inventory = {}
    inventory.setdefault("errors", [])
    inventory["business_errors"] = rows
    inventory_path.write_text(json.dumps(inventory, indent=2, ensure_ascii=False), encoding="utf-8")
    return rows


class _Block:
    __slots__ = ("text", "line")

    def __init__(self, text: str, line: int) -> None:
        self.text = text
        self.line = line


def _advice_source_files(semantic_dir: Path) -> set[str]:
    jsonl = semantic_dir / "java-semantic.jsonl"
    if not jsonl.is_file():
        return set()
    files: set[str] = set()
    for line in jsonl.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        record_type = record.get("record_type")
        if record_type == "annotation":
            simple = str(record.get("annotation_name") or "").split(".")[-1]
            if simple in ADVICE_ANNOTATIONS and record.get("source_file"):
                files.add(str(record["source_file"]))
        elif record_type == "type_relation" and record.get("relation") == "implements":
            target = str(record.get("target_symbol_id") or "") + str(record.get("target_type") or "")
            if any(name in target for name in RESPONDER_INTERFACES) and record.get("source_file"):
                files.add(str(record["source_file"]))
    return files


def _handler_blocks(text: str) -> list[_Block]:
    starts = [match.start() for match in _HANDLER_RE.finditer(text)]
    if not starts:
        return []
    bounds = starts + [len(text)]
    blocks: list[_Block] = []
    for index, start in enumerate(starts):
        chunk = text[start : bounds[index + 1]]
        line = text.count("\n", 0, start) + 1
        blocks.append(_Block(chunk, line))
    return blocks


def _handled_exceptions(block: str) -> list[str]:
    header = block.split("{", 1)[0]
    return _HANDLED_TYPE_RE.findall(header)


def _codes(block: str) -> list[tuple[str, str]]:
    results: list[tuple[str, str]] = []
    seen: set[str] = set()
    for code, message in _RESPONSE_CTOR_RE.findall(block):
        if code not in seen:
            seen.add(code)
            results.append((code, _unescape(message) if message else ""))
    for code in _CODE_ASSIGN_RE.findall(block):
        if code not in seen:
            seen.add(code)
            results.append((code, ""))
    return results


def _first(values: list[str]) -> str | None:
    return values[0] if values else None


def _unescape(value: str) -> str:
    return value.replace('\\"', '"').replace("\\\\", "\\").replace("\\n", "\n").replace("\\t", "\t")
