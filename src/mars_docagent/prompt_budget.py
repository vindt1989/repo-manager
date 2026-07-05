from __future__ import annotations

import json
from typing import Any


def bounded_json(
    value: Any,
    *,
    max_chars: int = 60000,
    max_items: int = 8,
    max_string_chars: int = 320,
) -> str:
    full = json.dumps(value, ensure_ascii=True, separators=(",", ":"))
    if len(full) <= max_chars:
        return full

    compact = _compact(
        value,
        max_items=max_items,
        max_string_chars=max_string_chars,
        depth=0,
        max_depth=6,
    )
    payload = json.dumps(compact, ensure_ascii=True, separators=(",", ":"))
    if len(payload) <= max_chars:
        return payload

    compact = _compact(
        value,
        max_items=3,
        max_string_chars=160,
        depth=0,
        max_depth=4,
    )
    payload = json.dumps(compact, ensure_ascii=True, separators=(",", ":"))
    if len(payload) <= max_chars:
        return payload
    return json.dumps(
        {
            "_truncated": True,
            "_reason": "prompt_budget",
            "_original_chars": len(full),
            "summary": payload[: max(0, max_chars - 120)],
        },
        ensure_ascii=True,
        separators=(",", ":"),
    )


def _compact(
    value: Any,
    *,
    max_items: int,
    max_string_chars: int,
    depth: int,
    max_depth: int,
) -> Any:
    if depth >= max_depth:
        if isinstance(value, (list, dict)):
            return {"_truncated": True, "_type": type(value).__name__, "_count": len(value)}
        return value
    if isinstance(value, str):
        if len(value) <= max_string_chars:
            return value
        return value[:max_string_chars] + "…"
    if isinstance(value, list):
        rows = [
            _compact(
                item,
                max_items=max_items,
                max_string_chars=max_string_chars,
                depth=depth + 1,
                max_depth=max_depth,
            )
            for item in value[:max_items]
        ]
        if len(value) > max_items:
            rows.append({"_truncated_items": len(value) - max_items})
        return rows
    if isinstance(value, dict):
        return {
            str(key): _compact(
                item,
                max_items=max_items,
                max_string_chars=max_string_chars,
                depth=depth + 1,
                max_depth=max_depth,
            )
            for key, item in value.items()
        }
    return value
