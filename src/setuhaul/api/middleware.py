"""Request tracing middleware (user priority): one ROOT span per HTTP request.

Attributes on the root span `http.request`: request_id (incoming `X-Request-ID` when well formed, else generated;
always returned as a response header), http.route (the route TEMPLATE, never the raw path with ids), http.method,
http.status_code, latency_ms, actor_role (set by the auth dependency), shipment_id (set as soon as a handler knows
it; "none" otherwise). Service calls made while handling the request nest as child spans (the span context follows
the request into the threadpool). /healthz and /readyz are not traced. No request bodies, headers other than the id,
cookies, usernames or message text are recorded.

Pure ASGI (not BaseHTTPMiddleware) so the context is not split across tasks.
"""
from __future__ import annotations

import re
import time
import uuid
from urllib.parse import urlsplit

from setuhaul.tracing import start_root_span

REQUEST_ID_RE = re.compile(r"[A-Za-z0-9._:-]{8,64}")  # matched with fullmatch
SHIPMENT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,31}")
EXCLUDED_PATHS = frozenset({"/healthz", "/readyz"})
SCOPE_KEY = "setuhaul"


def context(scope) -> dict:
    return scope.setdefault(SCOPE_KEY, {"role": None, "shipment_id": None, "span": None})


def note_shipment(scope, shipment_id: str | None) -> None:
    """Called by handlers / dependencies once the shipment is known: the root span and every child span started
    afterwards carry it."""
    if not shipment_id or not isinstance(shipment_id, str) or not SHIPMENT_ID_RE.fullmatch(shipment_id):
        return  # never put an unvalidated (user-supplied) id on a span
    ctx = context(scope)
    ctx["shipment_id"] = shipment_id
    if ctx.get("span") is not None:
        ctx["span"].set_attribute("shipment_id", shipment_id)


def note_role(scope, role: str | None) -> None:
    ctx = context(scope)
    ctx["role"] = role


def _route_template(scope, route) -> str:
    """The route TEMPLATE with its mount prefix: routers are included under /api/v1 and /api, and the matched route only
    knows its own relative path."""
    path = getattr(route, "path", None)
    if not path:
        return "unmatched"
    raw = scope.get("path", "")
    if raw.startswith("/api/") and not path.startswith("/api"):
        return ("/api/v1" if raw.startswith("/api/v1/") else "/api") + path
    return path


class RequestTracingMiddleware:
    def __init__(self, app, excluded: frozenset[str] = EXCLUDED_PATHS):
        self.app, self.excluded = app, excluded

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] in self.excluded:
            return await self.app(scope, receive, send)
        incoming = dict(scope["headers"]).get(b"x-request-id", b"").decode("latin-1")
        request_id = incoming if REQUEST_ID_RE.fullmatch(incoming) else uuid.uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id
        traceparent = dict(scope["headers"]).get(b"traceparent", b"").decode("latin-1")
        ctx = context(scope)
        status = 500
        started = time.perf_counter()

        async def send_with_id(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = [(k, v) for k, v in message.get("headers", [])
                           if k.lower() not in (b"x-request-id", b"x-content-type-options")]
                headers.append((b"x-request-id", request_id.encode()))
                headers.append((b"x-content-type-options", b"nosniff"))
                if (ctx.get("role") or any(k.lower() == b"set-cookie" for k, _ in headers)) and not any(k.lower() == b"cache-control" for k, _ in headers):
                    headers.append((b"cache-control", b"no-store"))  # an authenticated answer is never cached
                message = {**message, "headers": headers}
            await send(message)

        with start_root_span("http.request", kind="http", request_id=request_id, parent_traceparent=traceparent or None,
                             **{"http.method": scope["method"]}) as span:
            ctx["span"] = span
            try:
                await self.app(scope, receive, send_with_id)
            except Exception as exc:
                span.record_exception(exc)
                span.set_attribute("error", True)
                raise
            finally:
                route = scope.get("route")
                span.set_attribute("http.route", _route_template(scope, route))
                span.set_attribute("http.status_code", status)
                if status >= 500:
                    span.set_attribute("error", True)
                span.set_attribute("outcome", "OK" if status < 400 else "CLIENT_ERROR" if status < 500 else "SERVER_ERROR")
                span.set_attribute("latency_ms", round((time.perf_counter() - started) * 1000, 2))
                span.set_attribute("actor_role", ctx.get("role") or "anonymous")
                if ctx.get("shipment_id"):
                    span.set_attribute("shipment_id", ctx["shipment_id"])


SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin_key(scheme: str, netloc: str) -> tuple[str, str, int] | None:
    """(scheme, host, port) with the default port filled in; None when it cannot be parsed."""
    scheme = scheme.lower()
    if scheme not in _DEFAULT_PORTS:
        return None
    try:
        parts = urlsplit(f"{scheme}://{netloc}")
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    if not host or parts.username is not None or parts.path:
        return None
    return scheme, host.lower(), port or _DEFAULT_PORTS[scheme]


class OriginCheckMiddleware:
    """An unsafe method whose `Origin` header is present and is neither this service's own origin nor one of the
    configured `cors_allowed_origins` gets 403 ORIGIN_REFUSED. Origins are compared as scheme + host + port. The own
    origin is the request's scheme (`scope["scheme"]`: uvicorn sets it from X-Forwarded-Proto only for a peer in
    FORWARDED_ALLOW_IPS, so a client cannot choose it) plus its Host; in production an http own origin is not accepted.
    `Origin: null` is refused; a request without an Origin header (a script, a server-side test) is not judged here:
    CSRF is the session-bound token check. Pure ASGI, sits inside tracing."""

    def __init__(self, app, allowed: frozenset[str] = frozenset(), production: bool = False):
        self.app, self.production = app, production
        self.allowed = frozenset(k for k in (_origin_key(o.split("://", 1)[0], o.split("://", 1)[-1]) for o in allowed) if k)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["method"] not in SAFE_METHODS:
            headers = dict(scope["headers"])
            origin = headers.get(b"origin")
            if origin is not None:
                value = origin.decode("latin-1")
                host = headers.get(b"host", b"").decode("latin-1")
                scheme = scope.get("scheme", "http")
                theirs = _origin_key(*value.split("://", 1)) if "://" in value else None
                own = _origin_key(scheme, host) if host and not (self.production and scheme == "http") else None
                if theirs is None or (theirs not in self.allowed and theirs != own):
                    from setuhaul.api.errors import problem  # local: errors imports FastAPI
                    rid = scope.get("state", {}).get("request_id", "")
                    return await problem(403, "ORIGIN_REFUSED", [], request_id=rid)(scope, receive, send)
        await self.app(scope, receive, send)


BEARER_RE = re.compile(r"[A-Za-z0-9._~+/=-]{8,4096}")  # the signed session value (itsdangerous / base64)


class BearerSessionMiddleware:
    """A non-browser caller (a server-side UI such as Gradio) may send the session as `Authorization: Bearer <value>`,
    where <value> is the `setuhaul_session` cookie value it got from sign-in. It is mapped to the session cookie so the
    same signed session, revocation and roles apply. CSRF is not required for such a request (CSRF only protects
    ambient cookies; a page on another site cannot add an Authorization header). Must sit OUTSIDE SessionMiddleware."""

    def __init__(self, app, cookie_name: str = "setuhaul_session"):
        self.app, self.cookie = app, cookie_name

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = list(scope["headers"])
            auth = next((v.decode("latin-1") for k, v in headers if k == b"authorization"), "")
            if auth[:7].lower() == "bearer " and BEARER_RE.fullmatch(auth[7:].strip()):
                token = auth[7:].strip()
                headers = [(k, v) for k, v in headers if k not in (b"cookie", b"authorization")]
                headers.append((b"cookie", f"{self.cookie}={token}".encode("latin-1")))
                scope = {**scope, "headers": headers, "bearer_auth": True}
        await self.app(scope, receive, send)
