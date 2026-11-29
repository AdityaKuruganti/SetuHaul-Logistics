"""FastAPI app factory. `create_app(engine, clock, settings)` so tests inject a FakeClock and their own database;
`python -m setuhaul.cli serve` builds it from settings with the SystemClock.

B16: every router is mounted under `/api/v1` (in the OpenAPI schema) and, hidden, under `/api` (so the legacy pages and
the older tests keep working until step M6). Sessions are signed HttpOnly cookies; CSRF is a session-bound token; an
Origin check and an optional strict CORS allow-list guard the browser calls."""
from __future__ import annotations

from fastapi import APIRouter, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from sqlalchemy import Engine, text
from starlette.middleware.sessions import SessionMiddleware

from setuhaul import db
from setuhaul.api import schemas as m
from setuhaul.api.auth_routes import router as auth_router
from setuhaul.api.driver import router as driver_router
from setuhaul.api.errors import install_api_errors
from setuhaul.api.middleware import BearerSessionMiddleware, OriginCheckMiddleware, RequestTracingMiddleware
from setuhaul.api.ops import router as ops_router
from setuhaul.api.portal import router as portal_router
from setuhaul.api.public import router as public_router
from setuhaul.api.trace_cost import router as trace_cost_router
from setuhaul.clock import Clock, SystemClock
from setuhaul.config import Settings, get_settings

DEV_SECRET = "dev-only-change-me"
V1 = "/api/v1"
# operations that need no session (everything else is documented with the cookie + CSRF header schemes)
PUBLIC_OPERATIONS = frozenset({(f"{V1}/config", "get"), (f"{V1}/auth/login", "post"), (f"{V1}/driver/signin", "post"),
                               (f"{V1}/portal/track", "post"), ("/healthz", "get"), ("/readyz", "get")})
CORS_HEADERS = ["Content-Type", "X-CSRF-Token", "Idempotency-Key", "X-Request-ID", "traceparent"]


def _migration_head() -> str | None:
    """The single alembic head of the shipped migrations, or None when they are not on disk (then skip the check)."""
    try:
        from pathlib import Path

        from alembic.config import Config
        from alembic.script import ScriptDirectory
        root = Path(__file__).resolve().parents[3]
        cfg = Config(str(root / "alembic.ini"))
        cfg.set_main_option("script_location", str(root / "migrations"))
        return ScriptDirectory.from_config(cfg).get_current_head()
    except Exception:  # noqa: BLE001
        return None


def _openapi(app: FastAPI) -> dict:
    """The schema of the /api/v1 routes (the hidden /api alias is not in it) plus the auth schemes, so Swagger's
    'try it out' works after sign-in: the HttpOnly session cookie, and the X-CSRF-Token header for unsafe methods
    (take it from `csrf_token` in the sign-in answer). Non-browser callers may use `Authorization: Bearer`."""
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(title="SetuHaul API", version="1", routes=app.routes,
                         description="Delay-exception chatbot and dock-capacity system. Browser calls: cookie session "
                                     "+ X-CSRF-Token on unsafe methods. Server-side callers: Authorization: Bearer "
                                     "<session cookie value> (no CSRF header needed).")
    comps = schema.setdefault("components", {}).setdefault("securitySchemes", {})
    comps["cookieAuth"] = {"type": "apiKey", "in": "cookie", "name": "setuhaul_session"}
    comps["csrfHeader"] = {"type": "apiKey", "in": "header", "name": "X-CSRF-Token"}
    comps["bearerSession"] = {"type": "http", "scheme": "bearer",
                              "description": "The setuhaul_session cookie value, for non-browser callers (no CSRF)."}
    for path, ops in schema["paths"].items():
        for method, op in ops.items():
            if (path, method) in PUBLIC_OPERATIONS:
                continue
            unsafe = method not in ("get", "head", "options")
            op["security"] = ([{"cookieAuth": [], "csrfHeader": []}, {"bearerSession": []}] if unsafe
                              else [{"cookieAuth": []}, {"bearerSession": []}])
    app.openapi_schema = schema
    return schema


def create_app(engine: Engine | None = None, clock: Clock | None = None, settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    if settings.app_env == "production" and (settings.session_secret == DEV_SECRET or len(settings.session_secret) < 32):
        raise RuntimeError("SESSION_SECRET must be set to a long random value in production")
    docs = settings.docs_enabled
    app = FastAPI(title="SetuHaul API", version="1", docs_url="/api/docs" if docs else None, redoc_url=None,
                  openapi_url="/api/openapi.json" if docs else None)
    app.openapi = lambda: _openapi(app)  # type: ignore[method-assign]
    app.state.engine = engine or db.make_engine()
    app.state.clock = clock or SystemClock()
    app.state.settings = settings

    # order matters: the last middleware added is the outermost. Inner -> outer: session, origin check, tracing (so every
    # refusal carries a request id), CORS (answers preflights first), bearer (maps Authorization to the session cookie).
    cross = settings.cookie_cross_site
    app.add_middleware(SessionMiddleware, secret_key=settings.session_secret, max_age=settings.session_max_age_min * 60,
                       same_site="none" if cross else "lax", https_only=cross or settings.app_env == "production",
                       session_cookie="setuhaul_session")
    app.add_middleware(OriginCheckMiddleware, allowed=frozenset(settings.cors_allowed_origins),
                       production=settings.app_env == "production")
    app.add_middleware(RequestTracingMiddleware)
    if settings.cors_allowed_origins:
        app.add_middleware(CORSMiddleware, allow_origins=list(settings.cors_allowed_origins), allow_credentials=True,
                           allow_methods=["GET", "POST"], allow_headers=CORS_HEADERS, expose_headers=["X-Request-ID"],
                           max_age=600)
    app.add_middleware(BearerSessionMiddleware)

    @app.get("/healthz", response_model=m.Health, tags=["health"])
    def healthz() -> dict:
        return {"status": "ok"}

    @app.get("/readyz", response_model=m.Health, tags=["health"], responses={503: {"model": m.Health}})
    def readyz(request: Request):
        try:
            with request.app.state.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
                head = _migration_head()
                if head is not None:  # B15: ready only when the schema is at the code's migration head
                    current = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
                    if current != head:
                        return JSONResponse({"status": "migrations_pending"}, status_code=503)
        except Exception:  # noqa: BLE001 - readiness reports any DB failure the same way
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return {"status": "ready"}

    install_api_errors(app)

    routers: list[APIRouter] = [public_router, auth_router, ops_router, trace_cost_router, driver_router, portal_router]
    for r in routers:
        app.include_router(r, prefix=V1)
        app.include_router(r, prefix="/api", include_in_schema=False)  # legacy alias, removed at M6
    if settings.legacy_html_enabled:
        from setuhaul.web.install import install_web  # HTML console (B7b), removed at M6
        install_web(app)
    return app
