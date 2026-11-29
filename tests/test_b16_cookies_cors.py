"""B16 WP1: cookies, CSRF, Origin check, CORS, bearer callers, client IP, traceparent, docs toggle, problem+json.
(Rules R7 and R9.) Real PostgreSQL via the ops fixtures; no browser."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from starlette.requests import Request

from setuhaul.api import create_app
from setuhaul.api.deps import client_ip
from setuhaul.config import Settings
from setuhaul.tracing import configure_tracing
from tests.ops_fixtures import *  # noqa: F401,F403
from tests.ops_fixtures import FAST_SETTINGS, NOW, PASSWORD, Api, key

V1 = "/api/v1"


def app_with(ops_engine, clock, **kw):
    return create_app(engine=ops_engine, clock=clock, settings=Settings(**FAST_SETTINGS, **kw))


# ------------------------------------------------------------------------------------------------ cookies and CSRF

def test_login_sets_session_and_csrf_cookies_with_the_right_flags(app, ops_engine):
    api = Api(app, ops_engine, "ck-ops-1", "OPS")
    r = api.client.post(f"{V1}/auth/login", json={"username": api.username, "password": PASSWORD})
    assert r.status_code == 200
    cookies = r.headers.get_list("set-cookie")
    session = next(c for c in cookies if c.startswith("setuhaul_session="))
    csrf = next(c for c in cookies if c.startswith("setuhaul_csrf="))
    assert "httponly" in session.lower() and "httponly" not in csrf.lower()
    assert "samesite=lax" in session.lower() and "samesite=lax" in csrf.lower()
    assert csrf.split(";")[0].split("=", 1)[1] == r.json()["csrf_token"]
    me = api.client.get(f"{V1}/auth/me")
    assert me.status_code == 200 and any(c.startswith("setuhaul_csrf=") for c in me.headers.get_list("set-cookie"))


def test_production_and_cross_site_cookies_are_secure(ops_engine, clock):
    prod = app_with(ops_engine, clock, app_env="production", session_secret="x" * 40)
    api = Api(prod, ops_engine, "ck-ops-2", "OPS")
    r = api.client.post(f"{V1}/auth/login", json={"username": api.username, "password": PASSWORD})
    cookies = " ".join(r.headers.get_list("set-cookie")).lower()
    assert cookies.count("secure") >= 2
    cross = app_with(ops_engine, clock, cookie_cross_site=True, cors_allowed_origins=["https://ui.example.com"])
    api = Api(cross, ops_engine, "ck-ops-3", "OPS")
    r = api.client.post(f"{V1}/auth/login", json={"username": api.username, "password": PASSWORD})
    cookies = " ".join(r.headers.get_list("set-cookie")).lower()
    assert cookies.count("samesite=none") >= 2 and cookies.count("secure") >= 2


def test_csrf_missing_wrong_and_forged_cookie_are_refused(make_api):
    ops = make_api("OPS")
    body = {"shipment_id": "SHP-NONE", "departure_local": "2026-08-04T09:00"}
    h = {"Idempotency-Key": key("c")}
    assert ops.client.post(f"{V1}/ops/pickups", json=body, headers=h).status_code == 403  # no header
    assert ops.client.post(f"{V1}/ops/pickups", json=body, headers={**h, "X-CSRF-Token": "wrong"}).status_code == 403
    # a forged double-submit cookie with a matching forged header cannot pass: the session's own token decides
    ops.client.cookies.set("setuhaul_csrf", "forged")
    r = ops.client.post(f"{V1}/ops/pickups", json=body, headers={**h, "X-CSRF-Token": "forged"})
    assert r.status_code == 403 and r.json()["outcome"] == "CSRF_FAILED"
    assert r.headers["content-type"].startswith("application/problem+json")
    ok = ops.client.post(f"{V1}/ops/pickups", json=body, headers={**h, "X-CSRF-Token": ops.csrf})
    assert ok.status_code != 403  # passes the CSRF gate (the shipment is unknown, so a service answer follows)


# ------------------------------------------------------------------------------------------------ Origin and CORS

def test_origin_check_refuses_a_foreign_origin_on_unsafe_methods(make_api):
    ops = make_api("OPS")
    h = {"Idempotency-Key": key("o"), "X-CSRF-Token": ops.csrf}
    r = ops.client.post(f"{V1}/ops/pickups", json={"shipment_id": "X"}, headers={**h, "Origin": "https://evil.example"})
    assert r.status_code == 403 and r.json()["outcome"] == "ORIGIN_REFUSED"
    assert r.headers["content-type"].startswith("application/problem+json") and r.headers["x-request-id"]
    own = ops.client.post(f"{V1}/ops/pickups", json={"shipment_id": "X"}, headers={**h, "Origin": "http://testserver"})
    assert own.json().get("outcome") != "ORIGIN_REFUSED"
    # safe methods are not judged by Origin
    assert ops.client.get(f"{V1}/auth/me", headers={"Origin": "https://evil.example"}).status_code == 200


def test_cors_only_when_configured_and_only_for_the_allow_list(ops_engine, clock, app):
    pre = {"Origin": "https://ui.example.com", "Access-Control-Request-Method": "POST",
           "Access-Control-Request-Headers": "x-csrf-token,idempotency-key,traceparent,content-type"}
    assert "access-control-allow-origin" not in TestClient(app).options(f"{V1}/auth/login", headers=pre).headers
    cors = app_with(ops_engine, clock, cors_allowed_origins=["https://ui.example.com"])
    c = TestClient(cors)
    r = c.options(f"{V1}/auth/login", headers=pre)
    assert r.headers["access-control-allow-origin"] == "https://ui.example.com"
    assert r.headers["access-control-allow-credentials"] == "true"
    assert r.headers["access-control-max-age"] == "600"
    assert set(r.headers["access-control-allow-methods"].replace(" ", "").split(",")) == {"GET", "POST"}
    other = c.options(f"{V1}/auth/login", headers={**pre, "Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in other.headers
    g = c.get(f"{V1}/config", headers={"Origin": "https://ui.example.com"})
    assert g.headers["access-control-allow-origin"] == "https://ui.example.com"
    assert "x-request-id" in g.headers["access-control-expose-headers"].lower()
    # an allowed foreign origin passes the Origin check; a stranger does not
    assert c.post(f"{V1}/auth/login", json={"username": "u", "password": "p"},
                  headers={"Origin": "https://ui.example.com"}).status_code == 401
    assert c.post(f"{V1}/auth/login", json={"username": "u", "password": "p"},
                  headers={"Origin": "https://evil.example"}).status_code == 403


@pytest.mark.parametrize("bad", ["*", "ui.example.com", "https://ui.example.com/", "https://ui.example.com/path", "javascript:x"])
def test_startup_refuses_wildcard_and_malformed_origins(bad):
    with pytest.raises(ValueError):
        Settings(**FAST_SETTINGS, cors_allowed_origins=[bad])


# ------------------------------------------------------------------------------------------------ bearer callers

def test_bearer_session_works_without_csrf_and_a_bad_token_is_unauthenticated(app, ops_engine):
    api = Api(app, ops_engine, "ck-ops-4", "OPS")
    r = api.client.post(f"{V1}/auth/login", json={"username": api.username, "password": PASSWORD})
    token = api.client.cookies.get("setuhaul_session")
    assert r.status_code == 200 and token
    server = TestClient(app)  # a server-side caller: no cookie jar, no CSRF, no Origin
    ok = server.post(f"{V1}/ops/pickups", json={"shipment_id": "NOPE", "departure_local": "2026-08-04T09:00"},
                     headers={"Authorization": f"Bearer {token}", "Idempotency-Key": key("b")})
    assert ok.status_code not in (401, 403)
    assert server.get(f"{V1}/auth/me", headers={"Authorization": f"Bearer {token}"}).json()["username"] == api.username
    bad = server.get(f"{V1}/auth/me", headers={"Authorization": "Bearer not-a-real-session-value"})
    assert bad.status_code == 401 and bad.json()["outcome"] == "UNAUTHENTICATED"
    # the same call with the cookie but no CSRF header is refused: CSRF is skipped only for bearer callers
    assert api.client.post(f"{V1}/ops/pickups", json={"shipment_id": "NOPE"}, headers={"Idempotency-Key": key("b")}).status_code == 403


# ------------------------------------------------------------------------------------------------ client ip, tracing, docs

def _req(host, headers=()):
    return Request({"type": "http", "method": "GET", "path": "/", "headers": list(headers), "client": (host, 1)})


def test_client_ip_ignores_forwarded_headers_and_junk():
    xff = [(b"x-forwarded-for", b"6.6.6.6")]
    assert client_ip(_req("10.1.2.3", xff)) == "10.1.2.3"  # uvicorn rewrites client only for FORWARDED_ALLOW_IPS peers
    assert client_ip(_req("testclient")) == "unknown"


def test_traceparent_is_continued_and_a_malformed_one_starts_a_new_trace(make_api):
    exp = InMemorySpanExporter()
    configure_tracing(exp)
    ops = make_api("OPS")
    tid = "0af7651916cd43dd8448eb211c80319c"
    exp.clear()
    ops.client.get(f"{V1}/auth/me", headers={"traceparent": f"00-{tid}-b7ad6b7169203331-01", "X-Request-ID": "req-trace-0001"})
    root = next(s for s in exp.get_finished_spans() if s.name == "http.request")
    assert f"{root.context.trace_id:032x}" == tid and root.attributes["request_id"] == "req-trace-0001"
    exp.clear()
    ops.client.get(f"{V1}/auth/me", headers={"traceparent": "garbage"})
    root = next(s for s in exp.get_finished_spans() if s.name == "http.request")
    assert f"{root.context.trace_id:032x}" != tid
    configure_tracing(None)


def test_docs_are_on_by_default_and_off_by_config(app, ops_engine, clock):
    c = TestClient(app)
    assert c.get("/api/docs").status_code == 200
    spec = c.get("/api/openapi.json").json()
    assert spec["info"]["title"] == "SetuHaul API" and "cookieAuth" in spec["components"]["securitySchemes"]
    assert c.get("/api/redoc").status_code == 404
    off = TestClient(app_with(ops_engine, clock, api_docs_enabled=False))
    assert off.get("/api/docs").status_code == 404 and off.get("/api/openapi.json").status_code == 404


def test_errors_under_v1_are_problem_json_and_the_legacy_alias_keeps_its_shape(app, ops_engine):
    c = TestClient(app)
    r = c.get(f"{V1}/ops/board")
    assert r.status_code == 401 and r.headers["content-type"].startswith("application/problem+json")
    body = r.json()
    assert body["outcome"] == "UNAUTHENTICATED" and body["status"] == 401 and body["request_id"] and "reasons" in body
    assert c.get(f"{V1}/nope").json()["outcome"] == "NOT_FOUND"
    v = c.post(f"{V1}/auth/login", json={"username": 5})
    assert v.status_code == 422 and v.json()["outcome"] == "INVALID_REQUEST" and "5" not in " ".join(v.json()["reasons"])
    assert c.get("/api/ops/board").json() == {"detail": {"outcome": "UNAUTHENTICATED"}}  # legacy alias unchanged
