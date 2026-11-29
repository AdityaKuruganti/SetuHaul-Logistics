"""Attach the HTML console to the app: static files, routes, and HTML error pages that show the request id.
JSON API errors (paths under /api) keep their exact shape."""
from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from setuhaul.api import errors as api_errors
from setuhaul.web.driver_routes import router as driver_router
from setuhaul.web.portal_routes import router as portal_router
from setuhaul.web.routes import router
from setuhaul.web.trace_routes import router as trace_router
from setuhaul.web.support import WEB_DIR, WebRedirect, render

TITLES = {401: "Sign in required", 403: "Not allowed", 404: "Page not found", 422: "Check the request",
          500: "Something went wrong"}


def _is_api(request: Request) -> bool:
    return request.url.path.startswith("/api/") or request.url.path in ("/healthz", "/readyz")


def _error_page(request: Request, status: int, message: str):
    user = getattr(request.state, "user", None)
    ctx = {"status": status, "title": TITLES.get(status, "Error"), "message": message, "user": user,
           "csrf": request.session.get("csrf", "") if "session" in request.scope else "", "poll": 0, "flash": None,
           "request_id": getattr(request.state, "request_id", ""), "active": ""}
    resp = render(request, "error.html", ctx, status=status)
    if ctx["request_id"]:
        resp.headers["X-Request-ID"] = ctx["request_id"]
    return resp


def install_web(app: FastAPI) -> None:
    app.mount("/static", StaticFiles(directory=str(WEB_DIR / "static")), name="static")
    app.include_router(router)
    app.include_router(trace_router)  # B14b: trace and cost screens
    app.include_router(driver_router)  # B10: driver app
    app.include_router(portal_router)  # B13: customer tracking portal (tracking id, read-only)

    @app.exception_handler(WebRedirect)
    async def redirect(request: Request, exc: WebRedirect):
        if request.headers.get("hx-request"):
            return Response(status_code=204, headers={"HX-Redirect": exc.url})
        return RedirectResponse(exc.url, status_code=303)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        if _is_api(request):
            return await api_errors.http_exception(request, exc)
        return _error_page(request, exc.status_code, exc.detail if isinstance(exc.detail, str) else "Request refused.")

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if _is_api(request):
            return await api_errors.validation_error(request, exc)
        return _error_page(request, 422, "Some fields are missing or invalid.")

    @app.exception_handler(Exception)
    async def crash(request: Request, exc: Exception):
        if _is_api(request):
            return await api_errors.crash(request, exc)
        return _error_page(request, 500, "The error has been logged. Quote the request id below when you report it.")
