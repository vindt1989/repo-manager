from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any


class SemanticQueries:
    """Closed, read-only queries over semantic_ir.sqlite."""

    def __init__(self, database_path: Path):
        if not database_path.is_file():
            raise FileNotFoundError(f"Semantic store does not exist: {database_path}")
        self.database_path = database_path

    def symbols(
        self,
        *,
        kind: str | None = None,
        source_file: str | None = None,
        qualified_name_prefix: str | None = None,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        values: list[Any] = []
        if kind:
            clauses.append("kind = ?")
            values.append(kind)
        if source_file:
            clauses.append("source_file = ?")
            values.append(source_file)
        if qualified_name_prefix:
            clauses.append("qualified_name LIKE ? ESCAPE '\\'")
            escaped = qualified_name_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            values.append(f"{escaped}%")
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        return self._records(
            f"SELECT record_json FROM symbols{where} ORDER BY qualified_name LIMIT ?",
            (*values, _bounded_limit(limit)),
        )

    def annotations_for(
        self,
        owner_symbol_id: str,
        *,
        annotation_name: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        if annotation_name:
            return self._records(
                """
                SELECT record_json FROM annotations
                WHERE owner_symbol_id = ?
                  AND (annotation_name = ? OR annotation_name LIKE ?)
                ORDER BY start_line
                LIMIT ?
                """,
                (owner_symbol_id, annotation_name, f"%.{annotation_name}", _bounded_limit(limit)),
            )
        return self._records(
            """
            SELECT record_json FROM annotations
            WHERE owner_symbol_id = ?
            ORDER BY start_line
            LIMIT ?
            """,
            (owner_symbol_id, _bounded_limit(limit)),
        )

    def outgoing_calls(
        self,
        caller_symbol_id: str,
        *,
        include_unresolved: bool = True,
        limit: int = 2000,
    ) -> list[dict[str, Any]]:
        resolution_filter = "" if include_unresolved else " AND resolution = 'resolved'"
        return self._records(
            f"""
            SELECT record_json FROM calls
            WHERE caller_symbol_id = ?{resolution_filter}
            ORDER BY source_file, start_line
            LIMIT ?
            """,
            (caller_symbol_id, _bounded_limit(limit)),
        )

    def incoming_calls(
        self,
        callee_symbol_id: str,
        *,
        limit: int = 2000,
    ) -> list[dict[str, Any]]:
        return self._records(
            """
            SELECT record_json FROM calls
            WHERE callee_symbol_id = ?
            ORDER BY source_file, start_line
            LIMIT ?
            """,
            (callee_symbol_id, _bounded_limit(limit)),
        )

    def type_relations(
        self,
        symbol_id: str,
        *,
        direction: str = "outgoing",
        relation: str | None = None,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        if direction not in {"outgoing", "incoming"}:
            raise ValueError("direction must be 'outgoing' or 'incoming'")
        column = "source_symbol_id" if direction == "outgoing" else "target_symbol_id"
        relation_filter = " AND relation = ?" if relation else ""
        values: tuple[Any, ...] = (
            (symbol_id, relation, _bounded_limit(limit))
            if relation
            else (symbol_id, _bounded_limit(limit))
        )
        return self._records(
            f"""
            SELECT record_json FROM type_relations
            WHERE {column} = ?{relation_filter}
            ORDER BY relation, source_symbol_id, target_symbol_id
            LIMIT ?
            """,
            values,
        )

    def failed_files(self, *, limit: int = 1000) -> list[dict[str, Any]]:
        return self._records(
            """
            SELECT record_json FROM source_files
            WHERE parse_status = 'failed'
            ORDER BY source_file
            LIMIT ?
            """,
            (_bounded_limit(limit),),
        )

    def _records(self, sql: str, parameters: tuple[Any, ...]) -> list[dict[str, Any]]:
        uri = f"file:{self.database_path.resolve()}?mode=ro"
        with sqlite3.connect(uri, uri=True) as connection:
            return [json.loads(row[0]) for row in connection.execute(sql, parameters).fetchall()]


def _bounded_limit(value: int) -> int:
    parsed = int(value)
    if parsed < 1 or parsed > 10_000:
        raise ValueError("limit must be between 1 and 10000")
    return parsed
