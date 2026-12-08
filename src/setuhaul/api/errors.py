"""One place that maps a service result code to an HTTP status (no rules here, only transport)."""
from __future__ import annotations

SUCCESS = frozenset({
    "HELD", "REQUESTED", "CONFIRMED", "REJECTED", "RELEASED", "EXPIRED", "CANCELLED", "CANCEL_PREPARED",
    "IN_PROGRESS", "COMPLETED", "NO_SHOW", "RESCHEDULED", "OK", "RECORDED", "UNDONE", "UNEXPECTED_TRUCK",
})
NOT_FOUND = frozenset({"CLAIM_NOT_FOUND", "SHIPMENT_NOT_FOUND", "NOT_FOUND"})
FORBIDDEN = frozenset({"CATCH_UP_OPS_ONLY", "NOT_YOUR_FACILITY", "UNDO_NOT_ALLOWED", "NOT_YOUR_BOOKING"})
UNPROCESSABLE = frozenset({
    "NOT_FEASIBLE", "ORDER_NOT_BOOKABLE", "LATE_REASON_REQUIRED", "LATE_TIME_INVALID", "WRONG_DOCK_REASON_REQUIRED",
    "INVALID_DOCK", "UNKNOWN_STEP", "REASON_REQUIRED", "NOT_ELIGIBLE", "INVALID_REQUEST",
})
# everything else that is a refusal is a conflict with the current state: WINDOW_TAKEN, SLOT_NOT_FREE, ALREADY_BOOKED,
# INVALID_STATE, OUT_OF_ORDER, OLD_BOOKING_STARTED, IDEMPOTENCY_KEY_REUSED, UNDO_WINDOW_PASSED, NOTHING_TO_UNDO,
# NO_ACTIVE_BOOKING, ALREADY_TAKEN, FACILITY_MISMATCH, ESCALATE, REQUEST_PENDING, ...


def http_status(outcome: str) -> int:
    if outcome in SUCCESS:
        return 200
    if outcome in NOT_FOUND:
        return 404
    if outcome in FORBIDDEN:
        return 403
    if outcome in UNPROCESSABLE:
        return 422
    return 409


# ------------------------------------------------------------------------------------------------ error bodies (B16)
# Under /api/v1 every transport error is `application/problem+json`: {type, title, status, outcome, reasons,
# request_id}. The legacy /api alias keeps its old shapes until M6. Service refusals (a typed result with a 4xx status,
# e.g. WINDOW_TAKEN) are JSON bodies that also carry `outcome` and `reasons`.
import logging  # noqa: E402
import re  # noqa: E402
from http import HTTPStatus  # noqa: E402

from fastapi import FastAPI, Request  # noqa: E402
from fastapi.encoders import jsonable_encoder  # noqa: E402
from fastapi.exceptions import RequestValidationError  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from starlette.exceptions import HTTPException as StarletteHTTPException  # noqa: E402

from sqlalchemy.exc import TimeoutError as SATimeoutError  # noqa: E402

from setuhaul.errors import InputError  # noqa: E402

log = logging.getLogger(__name__)

PROBLEM_JSON = "application/problem+json"
V1_PREFIX = "/api/v1/"
_OUTCOME_RE = re.compile(r"[A-Z][A-Z0-9_]{2,63}")
_BY_STATUS = {400: "INVALID_REQUEST", 401: "UNAUTHENTICATED", 403: "FORBIDDEN", 404: "NOT_FOUND",
              405: "METHOD_NOT_ALLOWED", 409: "CONFLICT", 422: "INVALID_REQUEST", 429: "TOO_MANY_REQUESTS"}


def is_api_path(path: str) -> bool:
    return path.startswith("/api/") or path in ("/healthz", "/readyz")


def is_v1_path(path: str) -> bool:
    return path.startswith(V1_PREFIX)


def request_id_of(request: Request) -> str:
    return getattr(request.state, "request_id", "") or ""


def problem(status: int, outcome: str, reasons: list[str] | None = None, *, request_id: str = "",
            headers: dict[str, str] | None = None) -> JSONResponse:
    try:
        title = HTTPStatus(status).phrase
    except ValueError:
        title = "Error"
    body = {"type": "about:blank", "title": title, "status": status, "outcome": outcome,
            "reasons": reasons or [], "request_id": request_id}
    return JSONResponse(body, status_code=status, media_type=PROBLEM_JSON, headers=headers)


def outcome_and_reasons(status: int, detail) -> tuple[str, list[str]]:
    if isinstance(detail, dict):
        outcome = str(detail.get("outcome") or _BY_STATUS.get(status, f"HTTP_{status}"))
        return outcome, [str(r) for r in (detail.get("reasons") or [])][:20]
    if isinstance(detail, str) and _OUTCOME_RE.fullmatch(detail):
        return detail, []
    return _BY_STATUS.get(status, f"HTTP_{status}"), []


async def http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    headers = getattr(exc, "headers", None)
    if is_v1_path(request.url.path):
        outcome, reasons = outcome_and_reasons(exc.status_code, exc.detail)
        return problem(exc.status_code, outcome, reasons, request_id=request_id_of(request), headers=headers)
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=headers)


async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    if is_v1_path(request.url.path):  # field names and messages only: the submitted values are never echoed back
        reasons = [f"{'.'.join(str(p) for p in e.get('loc', ()) if p != 'body')}: {e.get('msg', 'invalid')}"[:160]
                   for e in exc.errors()][:20]
        return problem(422, "INVALID_REQUEST", reasons, request_id=request_id_of(request))
    return JSONResponse({"detail": jsonable_encoder(exc.errors())}, status_code=422)


async def input_error(request: Request, exc: InputError) -> JSONResponse:
    if is_v1_path(request.url.path):
        return problem(422, "INVALID_REQUEST", [str(exc)[:200]], request_id=request_id_of(request))
    return JSONResponse({"outcome": "INVALID_REQUEST", "reasons": [str(exc)[:200]]}, status_code=422)


async def crash(request: Request, exc: Exception) -> JSONResponse:
    rid = request_id_of(request)
    if is_v1_path(request.url.path):
        return problem(500, "INTERNAL_ERROR", [], request_id=rid)
    return JSONResponse({"outcome": "INTERNAL_ERROR", "request_id": rid}, status_code=500)


async def pool_exhausted(request: Request, exc: Exception) -> JSONResponse:
    """The DB connection pool timed out: a short, retryable 503 with a stable code instead of a 500."""
    from setuhaul.config import get_settings
    log.error("database pool exhausted on %s %s (request_id=%s)", request.method, request.url.path,
              request_id_of(request))
    headers = {"Retry-After": str(get_settings().api_overloaded_retry_after_s)}
    if is_v1_path(request.url.path):
        return problem(503, "SERVICE_OVERLOADED", [], request_id=request_id_of(request), headers=headers)
    return JSONResponse({"outcome": "SERVICE_OVERLOADED", "request_id": request_id_of(request)}, status_code=503,
                        headers=headers)


def install_api_errors(app: FastAPI) -> None:
    app.add_exception_handler(SATimeoutError, pool_exhausted)
    app.add_exception_handler(InputError, input_error)
    app.add_exception_handler(StarletteHTTPException, http_exception)
    app.add_exception_handler(RequestValidationError, validation_error)
    app.add_exception_handler(Exception, crash)
