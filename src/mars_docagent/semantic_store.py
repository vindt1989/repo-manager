from __future__ import annotations

import json
import sqlite3
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator

from ._version import PIPELINE_VERSION
from .semantic_ir import SemanticRecordError, semantic_record_id, validate_semantic_record


SCHEMA_VERSION = PIPELINE_VERSION


@dataclass(frozen=True)
class IngestionReport:
    database_path: Path
    input_path: Path
    records_read: int
    records_stored: int
    records_rejected: int
    counts: dict[str, int]
    resolution_counts: dict[str, int]

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "database_path": str(self.database_path),
            "input_path": str(self.input_path),
            "records_read": self.records_read,
            "records_stored": self.records_stored,
            "records_rejected": self.records_rejected,
            "counts": self.counts,
            "resolution_counts": self.resolution_counts,
        }


def initialize_semantic_store(database_path: Path) -> sqlite3.Connection:
    database_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database_path)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS metadata (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS source_files (
            source_file TEXT PRIMARY KEY,
            parse_status TEXT NOT NULL,
            problems_json TEXT NOT NULL,
            record_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS symbols (
            symbol_id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            qualified_name TEXT NOT NULL,
            simple_name TEXT,
            source_file TEXT NOT NULL,
            start_line INTEGER,
            end_line INTEGER,
            resolution TEXT NOT NULL,
            record_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS annotations (
            record_id TEXT PRIMARY KEY,
            owner_symbol_id TEXT NOT NULL,
            annotation_name TEXT NOT NULL,
            expression TEXT NOT NULL,
            source_file TEXT NOT NULL,
            start_line INTEGER,
            resolution TEXT NOT NULL,
            record_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS calls (
            record_id TEXT PRIMARY KEY,
            caller_symbol_id TEXT NOT NULL,
            callee_symbol_id TEXT NOT NULL,
            call_name TEXT,
            source_file TEXT NOT NULL,
            start_line INTEGER,
            resolution TEXT NOT NULL,
            evidence_kind TEXT NOT NULL,
            record_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS type_relations (
            record_id TEXT PRIMARY KEY,
            source_symbol_id TEXT NOT NULL,
            target_symbol_id TEXT NOT NULL,
            relation TEXT NOT NULL,
            source_file TEXT NOT NULL,
            start_line INTEGER,
            resolution TEXT NOT NULL,
            record_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS ingestion_errors (
            line_number INTEGER PRIMARY KEY,
            error TEXT NOT NULL,
            raw_line TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_symbols_file ON symbols(source_file);
        CREATE INDEX IF NOT EXISTS idx_symbols_kind ON symbols(kind);
        CREATE INDEX IF NOT EXISTS idx_annotations_owner ON annotations(owner_symbol_id);
        CREATE INDEX IF NOT EXISTS idx_annotations_name ON annotations(annotation_name);
        CREATE INDEX IF NOT EXISTS idx_calls_caller ON calls(caller_symbol_id);
        CREATE INDEX IF NOT EXISTS idx_calls_callee ON calls(callee_symbol_id);
        CREATE INDEX IF NOT EXISTS idx_relations_source ON type_relations(source_symbol_id);
        CREATE INDEX IF NOT EXISTS idx_relations_target ON type_relations(target_symbol_id);
        """
    )
    connection.execute(
        "INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)",
        ("schema_version", SCHEMA_VERSION),
    )
    connection.commit()
    return connection


def ingest_semantic_jsonl(
    input_path: Path,
    database_path: Path,
    *,
    batch_size: int = 500,
) -> IngestionReport:
    if not input_path.is_file():
        raise FileNotFoundError(f"Semantic JSONL does not exist: {input_path}")
    connection = initialize_semantic_store(database_path)
    counts: Counter[str] = Counter()
    resolutions: Counter[str] = Counter()
    records_read = stored = rejected = 0
    pending = 0
    try:
        connection.execute("BEGIN")
        for line_number, raw_line in _jsonl_lines(input_path):
            records_read += 1
            try:
                parsed = json.loads(raw_line)
                record = validate_semantic_record(parsed)
                if record["record_type"] != "summary":
                    _store_record(connection, record)
                    counts[record["record_type"]] += 1
                    if record.get("resolution"):
                        resolutions[str(record["resolution"])] += 1
                else:
                    _store_summary(connection, record)
                    counts["summary"] += 1
                stored += 1
            except (json.JSONDecodeError, SemanticRecordError, TypeError, ValueError) as error:
                connection.execute(
                    "INSERT OR REPLACE INTO ingestion_errors(line_number, error, raw_line) VALUES (?, ?, ?)",
                    (line_number, str(error), raw_line[:20000]),
                )
                rejected += 1
            pending += 1
            if pending >= batch_size:
                connection.commit()
                connection.execute("BEGIN")
                pending = 0
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    return IngestionReport(
        database_path=database_path,
        input_path=input_path,
        records_read=records_read,
        records_stored=stored,
        records_rejected=rejected,
        counts=dict(sorted(counts.items())),
        resolution_counts=dict(sorted(resolutions.items())),
    )


def semantic_store_metrics(database_path: Path) -> dict[str, Any]:
    with sqlite3.connect(database_path) as connection:
        counts = {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("source_files", "symbols", "annotations", "calls", "type_relations", "ingestion_errors")
        }
        files = connection.execute(
            """
            SELECT
                COUNT(*),
                SUM(CASE WHEN parse_status IN ('parsed', 'partial') THEN 1 ELSE 0 END),
                SUM(CASE WHEN parse_status = 'failed' THEN 1 ELSE 0 END)
            FROM source_files
            """
        ).fetchone()
        resolutions = dict(
            connection.execute(
                """
                SELECT resolution, SUM(total) FROM (
                    SELECT resolution, COUNT(*) AS total FROM symbols GROUP BY resolution
                    UNION ALL
                    SELECT resolution, COUNT(*) AS total FROM annotations GROUP BY resolution
                    UNION ALL
                    SELECT resolution, COUNT(*) AS total FROM calls GROUP BY resolution
                    UNION ALL
                    SELECT resolution, COUNT(*) AS total FROM type_relations GROUP BY resolution
                ) GROUP BY resolution
                """
            ).fetchall()
        )
        symbol_resolutions = dict(
            connection.execute(
                "SELECT resolution, COUNT(*) FROM symbols GROUP BY resolution"
            ).fetchall()
        )
    total_resolved_entities = sum(resolutions.values())
    total_symbols = sum(symbol_resolutions.values())
    return {
        "schema_version": SCHEMA_VERSION,
        "counts": counts,
        "java_files": {"total": files[0] or 0, "parseable": files[1] or 0, "failed": files[2] or 0},
        "parse_coverage": (files[1] or 0) / files[0] if files[0] else 1.0,
        "resolution_counts": resolutions,
        "resolution_coverage": resolutions.get("resolved", 0) / total_resolved_entities if total_resolved_entities else 1.0,
        "symbol_resolution_counts": symbol_resolutions,
        "symbol_resolution_coverage": symbol_resolutions.get("resolved", 0) / total_symbols if total_symbols else 1.0,
    }


def _jsonl_lines(path: Path) -> Iterator[tuple[int, str]]:
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            stripped = line.strip()
            if stripped:
                yield line_number, stripped


def _store_record(connection: sqlite3.Connection, record: dict[str, Any]) -> None:
    record_type = record["record_type"]
    record_json = json.dumps(record, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    if record_type == "file":
        connection.execute(
            """
            INSERT OR REPLACE INTO source_files(source_file, parse_status, problems_json, record_json)
            VALUES (?, ?, ?, ?)
            """,
            (
                record["source_file"],
                record["parse_status"],
                json.dumps(record.get("problems", []), ensure_ascii=False),
                record_json,
            ),
        )
    elif record_type == "symbol":
        connection.execute(
            """
            INSERT OR REPLACE INTO symbols(
                symbol_id, kind, qualified_name, simple_name, source_file,
                start_line, end_line, resolution, record_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record["symbol_id"],
                record["kind"],
                record["qualified_name"],
                record.get("simple_name"),
                record["source_file"],
                record.get("start_line"),
                record.get("end_line"),
                record["resolution"],
                record_json,
            ),
        )
    elif record_type == "annotation":
        connection.execute(
            """
            INSERT OR REPLACE INTO annotations(
                record_id, owner_symbol_id, annotation_name, expression,
                source_file, start_line, resolution, record_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                semantic_record_id(record),
                record["owner_symbol_id"],
                record["annotation_name"],
                record["expression"],
                record["source_file"],
                record.get("start_line"),
                record["resolution"],
                record_json,
            ),
        )
    elif record_type == "call":
        connection.execute(
            """
            INSERT OR REPLACE INTO calls(
                record_id, caller_symbol_id, callee_symbol_id, call_name,
                source_file, start_line, resolution, evidence_kind, record_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                semantic_record_id(record),
                record["caller_symbol_id"],
                record["callee_symbol_id"],
                record.get("call_name"),
                record["source_file"],
                record.get("start_line"),
                record["resolution"],
                record["evidence_kind"],
                record_json,
            ),
        )
    elif record_type == "type_relation":
        connection.execute(
            """
            INSERT OR REPLACE INTO type_relations(
                record_id, source_symbol_id, target_symbol_id, relation,
                source_file, start_line, resolution, record_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                semantic_record_id(record),
                record["source_symbol_id"],
                record["target_symbol_id"],
                record["relation"],
                record["source_file"],
                record.get("start_line"),
                record["resolution"],
                record_json,
            ),
        )


def _store_summary(connection: sqlite3.Connection, record: dict[str, Any]) -> None:
    event = str(record.get("event") or "summary")
    connection.execute(
        "INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)",
        (f"frontend_{event}", json.dumps(record, ensure_ascii=False, separators=(",", ":"), sort_keys=True)),
    )
