from __future__ import annotations

import json

from mars_docagent.prompt_budget import bounded_json


def test_bounded_json_preserves_small_payload() -> None:
    value = {"items": [{"id": "a"}, {"id": "b"}]}
    assert json.loads(bounded_json(value, max_chars=1000)) == value


def test_bounded_json_limits_large_evidence_and_remains_valid_json() -> None:
    value = {
        "evidence_items": [
            {
                "investigation_id": f"inv-{index}",
                "nodes": [{"id": f"node-{node}", "description": "x" * 500} for node in range(30)],
            }
            for index in range(20)
        ]
    }
    payload = bounded_json(value, max_chars=5000)
    parsed = json.loads(payload)
    assert len(payload) <= 5000
    assert isinstance(parsed, dict)
    assert "_truncated" in payload
