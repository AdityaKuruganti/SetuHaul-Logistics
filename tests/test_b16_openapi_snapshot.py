"""B16 C1: the published contract equals the schema generated from the live app (it cannot drift), and it has the
shape the front end relies on."""
from __future__ import annotations

import json

from setuhaul.api.contract import CONTRACT_PATH, render_openapi


def test_committed_contract_equals_generated_schema():
    assert CONTRACT_PATH.exists(), "run: python -m setuhaul.cli openapi > contracts/openapi-v1.json"
    assert CONTRACT_PATH.read_text(encoding="utf-8") == render_openapi(), (
        "contracts/openapi-v1.json is stale: regenerate it with `python -m setuhaul.cli openapi > "
        "contracts/openapi-v1.json` and tell the lead (the file is binding for the front end)")


def test_contract_covers_every_ui_endpoint_with_response_models():
    spec = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
    assert spec["info"]["title"] == "SetuHaul API" and spec["info"]["version"] == "1"
    must = ["/api/v1/config", "/api/v1/auth/login", "/api/v1/auth/me", "/api/v1/ops/facilities", "/api/v1/ops/board",
            "/api/v1/ops/pickups", "/api/v1/ops/approval-queue", "/api/v1/ops/views/shipment/{shipment_id}",
            "/api/v1/ops/shipments/{shipment_id}/tracking-id", "/api/v1/ops/timeline",
            "/api/v1/ops/shipments/{shipment_id}/handover-code", "/api/v1/ops/shipments/{shipment_id}/handover-code/regenerate",
            "/api/v1/ops/views/gate-card/{shipment_id}", "/api/v1/ops/views/escalations", "/api/v1/ops/traces/cases",
            "/api/v1/ops/costs/prices", "/api/v1/ops/customers", "/api/v1/driver/signin", "/api/v1/driver/me",
            "/api/v1/driver/chat", "/api/v1/portal/track"]
    for path in must:
        assert path in spec["paths"], path
    assert all(p.startswith("/api/v1/") or p in ("/healthz", "/readyz") for p in spec["paths"])  # no legacy alias
    for path, ops in spec["paths"].items():
        for method, op in ops.items():
            ok = op["responses"].get("200") or op["responses"].get("201")
            assert ok and "content" in ok, f"{method.upper()} {path} has no typed success response"


def test_no_free_form_success_response():
    """Every 2xx JSON body is a named, typed model (no bare `object` / additionalProperties-only schema)."""
    spec = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
    schemas = spec["components"]["schemas"]

    def untyped(s):
        if not s:
            return True
        if "$ref" in s:
            t = schemas[s["$ref"].split("/")[-1]]
            return t.get("type") == "object" and not t.get("properties")
        if s.get("type") == "array":
            return untyped(s.get("items"))
        return s.get("type") == "object" and not s.get("properties")

    for path, ops in spec["paths"].items():
        for method, op in ops.items():
            for code, resp in op["responses"].items():
                if code.startswith("2") and "content" in resp:
                    schema = resp["content"].get("application/json", {}).get("schema")
                    if schema is not None:
                        assert not untyped(schema), f"{method.upper()} {path} {code} is untyped"
