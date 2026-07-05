from __future__ import annotations

import json
from pathlib import Path

from mars_docagent.context_packer import build_context_packs
from mars_docagent.models import EndpointContract


def test_context_packer_splits_for_output_budget(tmp_path: Path) -> None:
    contracts = [
        EndpointContract(
            endpoint_id=f"ep-{index}",
            method="GET",
            path=f"/v1/items/{index}",
            absolute_path=f"/v1/items/{index}",
            visibility="public",
            publish_status="ready",
            code_detected=True,
            runtime_exposed=True,
            openapi_verified=True,
            partner_supported=True,
            contract_complete=True,
            auth="declared",
            status_codes=["200"],
        )
        for index in range(14)
    ]
    slice_data = {
        "slice_id": "items",
        "objective": "Document items.",
        "endpoint_ids": [item.endpoint_id for item in contracts],
        "endpoints": [],
        "non_publishable_limitations": [],
    }

    report = build_context_packs(
        [slice_data],
        contracts,
        {},
        {},
        tmp_path,
        max_endpoints_per_pack=4,
        max_output_tokens=4000,
    )

    assert len(report["packs"]) >= 4
    assert all(item["endpoint_count"] <= 4 for item in report["packs"])
    assert all(item["estimated_output_tokens"] <= 3200 for item in report["packs"])
    for item in report["packs"]:
        pack = json.loads((tmp_path / item["path"]).read_text(encoding="utf-8"))
        assert len(pack["endpoints_ready"]) <= 4
