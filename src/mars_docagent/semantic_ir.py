from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Mapping


RECORD_TYPES = {"summary", "file", "symbol", "annotation", "call", "type_relation"}
RESOLUTION_STATES = {"resolved", "partial", "unresolved"}


class SemanticRecordError(ValueError):
    """Raised when a semantic frontend record cannot be trusted."""


@dataclass(frozen=True)
class SourceLocation:
    source_file: str
    start_line: int | None = None
    start_column: int | None = None
    end_line: int | None = None
    end_column: int | None = None


def canonical_source_path(value: object) -> str:
    raw = str(value or "").replace("\\", "/").strip()
    while raw.startswith("./"):
        raw = raw[2:]
    normalized = str(PurePosixPath(raw)) if raw else ""
    if not normalized or normalized == "." or normalized.startswith("../") or normalized.startswith("/"):
        raise SemanticRecordError(f"source_file must be a repository-relative path: {value!r}")
    return normalized


def validate_semantic_record(raw: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise SemanticRecordError("record must be a JSON object")
    record = dict(raw)
    record_type = str(record.get("record_type") or "")
    if record_type not in RECORD_TYPES:
        raise SemanticRecordError(f"unsupported record_type: {record_type!r}")
    if record_type not in {"summary"}:
        record["source_file"] = canonical_source_path(record.get("source_file"))
    if record_type == "file":
        _require(record, "parse_status")
        problems = record.get("problems", [])
        if not isinstance(problems, list):
            raise SemanticRecordError("file.problems must be an array")
    elif record_type == "symbol":
        _require(record, "symbol_id", "kind", "qualified_name", "resolution")
        _validate_resolution(record)
    elif record_type == "annotation":
        _require(record, "owner_symbol_id", "annotation_name", "expression", "resolution")
        _validate_resolution(record)
    elif record_type == "call":
        _require(record, "caller_symbol_id", "callee_symbol_id", "resolution", "evidence_kind")
        _validate_resolution(record)
    elif record_type == "type_relation":
        _require(record, "source_symbol_id", "target_symbol_id", "relation", "resolution")
        _validate_resolution(record)
    return record


def semantic_record_id(record: Mapping[str, Any]) -> str:
    identity_fields = {
        "file": ("source_file",),
        "symbol": ("symbol_id",),
        "annotation": (
            "owner_symbol_id",
            "annotation_name",
            "source_file",
            "start_line",
            "start_column",
            "target_kind",
            "target_name",
            "target_index",
        ),
        "call": ("caller_symbol_id", "callee_symbol_id", "source_file", "start_line", "start_column"),
        "type_relation": ("source_symbol_id", "target_symbol_id", "relation", "source_file", "start_line"),
        "summary": ("event",),
    }
    record_type = str(record["record_type"])
    identity = [record_type, *(record.get(field) for field in identity_fields[record_type])]
    canonical = json.dumps(identity, ensure_ascii=False, separators=(",", ":"), sort_keys=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def source_location(record: Mapping[str, Any]) -> SourceLocation:
    return SourceLocation(
        source_file=canonical_source_path(record.get("source_file")),
        start_line=_optional_positive_int(record.get("start_line")),
        start_column=_optional_positive_int(record.get("start_column")),
        end_line=_optional_positive_int(record.get("end_line")),
        end_column=_optional_positive_int(record.get("end_column")),
    )


def _require(record: Mapping[str, Any], *fields: str) -> None:
    missing = [field for field in fields if record.get(field) in (None, "")]
    if missing:
        raise SemanticRecordError(f"{record.get('record_type')} missing required fields: {', '.join(missing)}")


def _validate_resolution(record: Mapping[str, Any]) -> None:
    resolution = str(record.get("resolution"))
    if resolution not in RESOLUTION_STATES:
        raise SemanticRecordError(f"invalid resolution state: {resolution!r}")


def _optional_positive_int(value: object) -> int | None:
    if value is None:
        return None
    parsed = int(value)
    if parsed < 1:
        raise SemanticRecordError(f"source positions must be positive: {value!r}")
    return parsed
