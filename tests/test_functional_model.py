from __future__ import annotations

from mars_docagent.functional_model import build_functional_model, derive_unit_flows


def _ep(method, path, eid, status="ready"):
    return {"method": method, "path": path, "endpoint_id": eid, "publish_status": status}


def _crud(resource):
    return [
        _ep("POST", f"/api/{resource}", "c1"),
        _ep("GET", f"/api/{resource}", "c2"),
        _ep("GET", f"/api/{resource}/{{id}}", "c3"),
        _ep("PUT", f"/api/{resource}/{{id}}", "c4"),
        _ep("DELETE", f"/api/{resource}/{{id}}", "c5"),
    ]


def test_derive_unit_flows_orders_lifecycle():
    flows = derive_unit_flows(_crud("owners"))
    assert flows == ["Owner lifecycle: Create → List → Retrieve → Update → Delete"]


def test_singular_and_humanize_in_flow_label():
    flows = derive_unit_flows(_crud("pettypes"))
    assert flows[0].startswith("Pettype lifecycle:")


def test_build_functional_model_has_flows_and_capabilities():
    fm = build_functional_model(_crud("owners") + _crud("pets"), product_name="petclinic")
    assert fm["schema_version"] == "1.0"
    assert len(fm["capabilities"]) == 2
    assert len(fm["flows"]) == 2
    steps = fm["flows"][0]["steps"]
    assert [s["order"] for s in steps] == sorted(s["order"] for s in steps)
    assert all(s["endpoint_ids"] for s in steps)
    assert fm["flows"][0]["status"] == "observed"


def test_single_endpoint_resource_emits_use_case():
    flows = derive_unit_flows([_ep("POST", "/api/users", "u1")])
    assert flows == ["User use case: Create User"]
