"""B16 security review fixes: login lockout normalisation, trusted-proxy client ip / scheme, untrusted traceparent,
session revocation on re-login, Origin scheme check, global security headers."""
from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import text
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from setuhaul.api import create_app
from setuhaul.config import Settings
from setuhaul.tracing import configure_tracing
from tests.ops_fixtures import *  # noqa: F401,F403
from tests.ops_fixtures import FAST_SETTINGS, PASSWORD, Api

V1 = "/api/v1"


def app_with(ops_engine, clock, **kw):
    return create_app(engine=ops_engine, clock=clock, settings=Settings(**FAST_SETTINGS, **kw))


# ------------------------------------------------------------------------------------------------ 1 login lockout

def test_username_spelling_variants_share_one_lockout_budget(app, make_api):
    api = make_api("OPS", login=False)
    c = TestClient(app)
    n = Settings(**FAST_SETTINGS).login_max_failures
    variants = [api.username, api.username + " ", " " + api.username, api.username.upper()]
    for i in range(n):
        r = c.post(f"{V1}/auth/login", json={"username": variants[i % len(variants)], "password": "wrong-password"})
        assert r.status_code == 401
    for v in variants:  # the budget is spent whatever the spelling, even for the right password
        assert c.post(f"{V1}/auth/login", json={"username": v, "password": PASSWORD}).status_code == 429


# ------------------------------------------------------------------------------------------------ 2 client ip / scheme

def _seen(trusted: str, peer: str, xff: str, proto: str | None = None) -> dict:
    """What the app sees behind uvicorn's ProxyHeadersMiddleware (the same class `uvicorn --forwarded-allow-ips` wraps)."""
    seen = {}

    async def app(scope, receive, send):
        seen.update(client=scope["client"][0], scheme=scope["scheme"])

    headers = [(b"x-forwarded-for", xff.encode())] + ([(b"x-forwarded-proto", proto.encode())] if proto else [])
    asyncio.run(ProxyHeadersMiddleware(app, trusted_hosts=trusted)(
        {"type": "http", "client": (peer, 1), "scheme": "http", "headers": headers}, None, None))
    return seen


@pytest.mark.parametrize("trusted", ["10.0.0.5", "10.0.0.0/24"])
def test_forwarded_headers_are_honoured_only_from_trusted_proxy_cidrs(trusted):
    """uvicorn (installed version) does the trusted-proxy match, CIDR ranges included, and takes the rightmost
    untrusted X-Forwarded-For entry; the app reads scope['client'] / scope['scheme'] only."""
    assert _seen(trusted, "203.0.113.9", "6.6.6.6", "https") == {"client": "203.0.113.9", "scheme": "http"}
    assert _seen(trusted, "10.0.0.5", "6.6.6.6, 198.51.100.7", "https") == {"client": "198.51.100.7", "scheme": "https"}


def test_entrypoint_hands_trust_to_uvicorn_forwarded_allow_ips():
    from pathlib import Path
    sh = (Path(__file__).resolve().parents[1] / "docker" / "entrypoint.sh").read_text()
    assert "--forwarded-allow-ips" in sh and "FORWARDED_ALLOW_IPS" in sh and "forwarded-allow-ips=*" not in sh


# ------------------------------------------------------------------------------------------------ 3 traceparent

def test_anonymous_traceparent_keeps_only_the_trace_id_and_is_always_recorded(app):
    exp = InMemorySpanExporter()
    configure_tracing(exp)
    try:
        tid, parent = "0af7651916cd43dd8448eb211c80319c", "b7ad6b7169203331"
        TestClient(app).get(f"{V1}/auth/me", headers={"traceparent": f"00-{tid}-{parent}-00"})  # flags 00: "do not sample"
        roots = [s for s in exp.get_finished_spans() if s.name == "http.request"]
        assert len(roots) == 1  # still recorded
        root = roots[0]
        assert f"{root.context.trace_id:032x}" == tid  # correlation kept
        assert root.parent is not None and f"{root.parent.span_id:016x}" != parent  # remote parent id ignored
        assert root.context.trace_flags.sampled
    finally:
        configure_tracing(None)


# ------------------------------------------------------------------------------------------------ 4 re-login

def test_relogin_revokes_the_previous_session(app, ops_engine):
    api = Api(app, ops_engine, "sec-ops-1", "OPS")
    assert api.client.post(f"{V1}/auth/login", json={"username": api.username, "password": PASSWORD}).status_code == 200
    old = api.client.cookies.get("setuhaul_session")
    assert api.client.post(f"{V1}/auth/login", json={"username": api.username, "password": PASSWORD}).status_code == 200
    assert api.client.cookies.get("setuhaul_session") != old
    assert api.client.get(f"{V1}/auth/me").status_code == 200
    replay = TestClient(app)
    assert replay.get(f"{V1}/auth/me", headers={"Authorization": f"Bearer {old}"}).status_code == 401  # revoked in the DB
    with ops_engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM ops_sessions WHERE revoked_at IS NOT NULL")).scalar_one() >= 1


# ------------------------------------------------------------------------------------------------ 6 origin scheme

BODY = {"username": "nobody", "password": "x"}


def _post(c, origin, base="http://testserver"):
    return c.post(f"{base}{V1}/auth/login", json=BODY, headers={"Origin": origin}).status_code


def test_origin_scheme_and_port_must_match_in_development(app, ops_engine, clock):
    c = TestClient(app)
    assert _post(c, "http://testserver") == 401  # same origin
    assert _post(c, "https://testserver") == 403  # scheme differs
    assert _post(c, "http://testserver:8080") == 403  # port differs
    assert _post(c, "null") == 403 and _post(c, "http://evil.example") == 403
    cross = TestClient(app_with(ops_engine, clock, cors_allowed_origins=["https://ui.example.com"]))
    assert _post(cross, "https://ui.example.com") == 401
    assert _post(cross, "http://ui.example.com") == 403  # allowlist is scheme-exact
    assert cross.post(f"{V1}/auth/login", json=BODY).status_code == 401  # no Origin header: not judged here


def test_production_refuses_an_http_own_origin_but_honours_https(ops_engine, clock):
    prod = TestClient(app_with(ops_engine, clock, app_env="production", session_secret="x" * 40))
    assert _post(prod, "http://testserver") == 403
    assert _post(prod, "https://testserver", base="https://testserver") == 401
    assert _post(prod, "http://testserver", base="https://testserver") == 403
    # a request that merely claims https by header is not https: uvicorn only applies it for a trusted proxy peer
    r = prod.post(f"http://testserver{V1}/auth/login", json=BODY,
                  headers={"Origin": "https://testserver", "X-Forwarded-Proto": "https"})
    assert r.status_code == 403


# ------------------------------------------------------------------------------------------------ 7 headers

def test_security_headers(make_api, app):
    ops = make_api("OPS")
    me = ops.client.get(f"{V1}/auth/me")
    assert me.headers["cache-control"] == "no-store" and me.headers["x-content-type-options"] == "nosniff"
    anon = TestClient(app).get(f"{V1}/ops/board")
    assert anon.status_code == 401 and anon.headers["x-content-type-options"] == "nosniff"
    assert "no-store" not in anon.headers.get("cache-control", "")
    assert TestClient(app).get("/api/openapi.json").headers["x-content-type-options"] == "nosniff"
