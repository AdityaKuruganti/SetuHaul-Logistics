"""B16 browser-test harness (C3). Every browser test is marked `browser` and skips cleanly when Playwright or Chromium
is missing (install: `pip install -e .[browser]` then `python -m playwright install chromium`).

`live_url`: by default an in-process same-origin server (uvicorn in a thread): `/api/*`, `/healthz`, `/readyz` and every
other path go to the api app (real PostgreSQL, fake chat model), `/app/*` is `frontend/` with the production CSP read from
docker/Caddyfile. With `B16_BASE_URL` set, the compose stack at that URL is used instead.
"""
from __future__ import annotations

import os
import re
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from starlette.routing import Mount, Router
from starlette.staticfiles import StaticFiles

from setuhaul.clock import FakeClock
from setuhaul.config import Settings
from tests.agent_rig import saver  # noqa: F401  (module-scoped Postgres checkpointer)
from tests.capacity_fixtures import NOW, World, cap_engine, key, make_world, world  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend"
CADDYFILE = ROOT / "docker" / "Caddyfile"
PASSWORD = "correct-horse-battery"
OPS_ACTOR = SimpleNamespace(user_id="1", role="OPS")


# ------------------------------------------------------------------------------------------------ skipping
def _playwright_problem() -> str | None:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return "playwright is not installed (pip install -e .[browser])"
    try:
        with sync_playwright() as p:
            if not Path(p.chromium.executable_path).exists():
                return "Chromium is not installed (python -m playwright install chromium)"
    except Exception as exc:  # pragma: no cover - environment specific
        return f"playwright cannot start: {exc}"
    return None


_problem_cache: list[str | None] = []


def browser_problem() -> str | None:
    if not _problem_cache:
        _problem_cache.append(_playwright_problem())
    return _problem_cache[0]


def pytest_collection_modifyitems(config, items):
    """Skip `browser` tests (and only those) when Playwright or Chromium is missing; decided once, lazily."""
    browser_items = [i for i in items if i.get_closest_marker("browser")]
    if not browser_items:
        return
    problem = browser_problem()
    if problem:
        skip = pytest.mark.skip(reason=f"browser tests need Playwright: {problem}")
        for item in browser_items:
            item.add_marker(skip)


# ------------------------------------------------------------------------------------------------ server
def csp_from_caddyfile() -> str:
    """The production CSP, so the harness and the Caddy image can never drift apart."""
    m = re.search(r'Content-Security-Policy\s+"([^"]+)"', CADDYFILE.read_text(encoding="utf-8"))
    assert m, "Content-Security-Policy not found in docker/Caddyfile"
    return re.sub(r"\s+", " ", re.sub(r"\{\$[A-Z_]+\}", "", m.group(1))).replace(" ;", ";").strip()


class _TryFilesStatic(StaticFiles):
    """Caddy's `try_files {path} {path}.html {path}/index.html`: `/app/login` serves login.html, `.html` links work too."""

    async def get_response(self, path, scope):
        from starlette.exceptions import HTTPException
        try:
            return await super().get_response(path, scope)
        except HTTPException as exc:
            if exc.status_code != 404 or not path or path.endswith("/") or "." in path.rsplit("/", 1)[-1]:
                raise
            return await super().get_response(path + ".html", scope)


class _StaticWithHeaders:
    """ASGI wrapper: serves frontend/ like the Caddy `/app` block (CSP + hardening headers)."""

    def __init__(self, directory: Path):
        self.inner = _TryFilesStatic(directory=str(directory), html=True)
        self.csp = csp_from_caddyfile()

    async def __call__(self, scope, receive, send):
        async def wrapped(message):
            if message["type"] == "http.response.start":
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() != b"server"]
                headers += [(b"content-security-policy", self.csp.encode()), (b"x-content-type-options", b"nosniff"),
                            (b"referrer-policy", b"no-referrer")]
                message = {**message, "headers": headers}
            await send(message)
        await self.inner(scope, receive, wrapped)


def build_dispatcher(api_app, frontend_dir: Path = FRONTEND):
    """Test-only Starlette dispatcher: `/app/*` -> static frontend, everything else -> the api app."""
    return Router(routes=[Mount("/app", app=_StaticWithHeaders(frontend_dir)), Mount("/", app=api_app)])


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Holder:
    """Lets a test choose the fake LLM's next replies without rebuilding the app."""
    provider = "fake"
    model_id = "scripted"

    def __init__(self):
        from setuhaul.llm import ScriptedFakeModel, say
        self.model = ScriptedFakeModel([say("OK.")] * 50)

    def invoke(self, messages, tools):
        return self.model.invoke(messages, tools)


@pytest.fixture(scope="module")
def stack(cap_engine, saver):
    """The api app on the test DB with a fake chat runner, plus the model holder."""
    from setuhaul.agent import Deps, build_runner
    from setuhaul.api import create_app
    settings = Settings(password_scrypt_n=2**10)
    clock = FakeClock(NOW)
    app = create_app(engine=cap_engine, clock=clock, settings=settings)
    holder = Holder()
    _, app.state.chat_run = build_runner(Deps(cap_engine, clock, settings, holder), saver)
    return SimpleNamespace(app=app, holder=holder, settings=settings, clock=clock, engine=cap_engine)


@pytest.fixture(scope="module")
def live_url(request):
    base = os.environ.get("B16_BASE_URL")
    if base:
        yield base.rstrip("/")
        return
    import uvicorn
    stk = request.getfixturevalue("stack")
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(build_dispatcher(stk.app), host="127.0.0.1", port=port, log_level="warning",
                                           lifespan="off"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    else:
        raise RuntimeError("in-process test server did not start")
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=10)


# ------------------------------------------------------------------------------------------------ data helpers
@pytest.fixture
def db(cap_engine):
    return cap_engine


@pytest.fixture
def clock():
    return FakeClock(NOW)


@pytest.fixture
def ops_user(cap_engine):
    """`ops_user(role, facility_id=None)` -> (username, password)."""
    from setuhaul.auth import create_user

    def make(role: str = "OPS", facility_id: str | None = None):
        name = f"b16-{role.lower()}-{key()}"
        with cap_engine.begin() as conn:
            create_user(conn, FakeClock(NOW), username=name, password=PASSWORD, role=role, facility_id=facility_id)
        return name, PASSWORD
    return make


@pytest.fixture
def signed_in_page(ops_user, live_url):
    """`signed_in_page(page, role, facility_id=None)` signs the ops user in through the login page (fixed C4 test ids)."""
    def sign_in(page, role: str = "OPS", facility_id: str | None = None):
        username, password = ops_user(role, facility_id)
        page.goto(f"{live_url}/app/login")
        page.get_by_test_id("login-username").fill(username)
        page.get_by_test_id("login-password").fill(password)
        page.get_by_test_id("login-submit").click()
        page.wait_for_url(re.compile(r"/app/(?!login)"))
        return username
    return sign_in


@pytest.fixture
def issue_handover(cap_engine, stack):
    """`issue_handover(shipment_id)` -> (code, truck registration)."""
    from setuhaul.ops import commands as cmd

    def issue(shipment_id: str):
        res = cmd.generate_handover_code(cap_engine, stack.clock, stack.settings, user=OPS_ACTOR, shipment_id=shipment_id,
                                         idempotency_key=key("hc"))
        assert res.outcome == "OK", res
        with cap_engine.connect() as c:
            truck = c.execute(text("SELECT v.registration_number FROM shipments s JOIN vehicles v USING (vehicle_id) "
                                   "WHERE s.shipment_id = :s"), {"s": shipment_id}).scalar_one()
        return res.detail["code"], truck
    return issue


@pytest.fixture
def issue_tracking(cap_engine, stack):
    """`issue_tracking(shipment_id)` -> the plain tracking id (shown once; stored hashed)."""
    from setuhaul.portal import tracking

    def issue(shipment_id: str):
        with cap_engine.begin() as c:
            return tracking.issue(c, shipment_id, "b16-harness", stack.clock, stack.settings)
    return issue


@pytest.fixture
def fake_reply(stack):
    """`fake_reply(text)`: the fake LLM's next reply."""
    def set_reply(reply: str):
        from setuhaul.llm import ScriptedFakeModel, say
        stack.holder.model = ScriptedFakeModel([say(reply)] * 50)
    return set_reply


@pytest.fixture(autouse=True)
def zero_double_bookings(request):
    """Callable; for browser tests it also checks at teardown that no double-booking invariant was violated.
    Non-browser tests in this folder (static / packaging checks) never touch the database."""
    if not request.node.get_closest_marker("browser"):
        yield lambda: None
        return
    from setuhaul.capacity import violations
    engine = request.getfixturevalue("cap_engine")

    def check():
        with engine.connect() as c:
            found = violations(c)
        assert found == {}, f"double-booking invariants violated: {found}"
    yield check
    check()


@pytest.fixture
def revoke_sessions(cap_engine):
    """`revoke_sessions()`: ends every ops and portal (driver, customer) session; the next call must land on a login page."""
    def revoke():
        with cap_engine.begin() as c:
            c.execute(text("UPDATE ops_sessions SET revoked_at = now() WHERE revoked_at IS NULL"))
            c.execute(text("UPDATE portal_sessions SET revoked_at = now() WHERE revoked_at IS NULL"))
    return revoke


@pytest.fixture
def plant_canaries(world):
    """`plant_canaries(shipment_id)`: plants everything the customer portal must never show (same helper as B13)."""
    from tests.test_portal_b13 import plant_canaries as plant

    def go(shipment_id: str):
        plant(world, shipment_id)
    return go


@pytest.fixture
def api_calls():
    """`api_calls(page)` -> a live list of {method, path, headers, post_data} for every /api/ request the page makes."""
    def record(page):
        calls: list[dict] = []

        def on_request(req):
            path = "/" + req.url.split("://", 1)[-1].split("/", 1)[-1]
            if path.startswith("/api/"):
                calls.append({"method": req.method, "path": path.split("?")[0], "headers": req.headers,
                              "post_data": req.post_data})
        page.on("request", on_request)
        return calls
    return record
