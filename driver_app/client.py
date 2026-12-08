"""HTTP client for the api (`/api/v1`). The session token is returned to the caller and never logged or stored here.

Rules: GETs retry on network errors / 502-504; POSTs never retry and always carry an Idempotency-Key; every request
carries a fresh W3C `traceparent`; the caller's real IP goes out as X-Forwarded-For (the api trusts it only from this
service's network via FORWARDED_ALLOW_IPS); the session goes out as `Authorization: Bearer`.
"""
from __future__ import annotations

import secrets
import time
import uuid
from dataclasses import dataclass, field
from http.cookies import SimpleCookie

import httpx

SESSION_COOKIE = "setuhaul_session"
API_PREFIX = "/api/v1"
RETRY_STATUS = frozenset({502, 503, 504})

# One generic sign-in failure: wrong code, wrong truck and lockout all read the same (no extra detail).
SIGNIN_FAILED = "Sign-in failed. Check your handover code and truck number, or try again in a few minutes."
SESSION_ENDED = "Your session has ended. Please sign in again."
GENERIC = "Something went wrong. Please try again in a moment."
FRIENDLY = {
    "UNAUTHENTICATED": SESSION_ENDED,
    "FORBIDDEN": "You cannot open that conversation.",
    "CSRF_FAILED": SESSION_ENDED,
    "RATE_LIMITED": "You are sending messages too fast. Please wait a moment and try again.",
    "TOO_LONG": "That message is too long. Please shorten it.",
    "INVALID": "That message could not be sent. Please check it and try again.",
    "SERVICE_OVERLOADED": "The chat is busy right now. Please send your message again in a moment.",
    "BUSY": "The chat is busy right now. Please send your message again in a moment.",
    "FAILED": "Sorry, I could not process that message. Please send it again.",
}


class ApiError(Exception):
    """A failed call, with text that is safe to show to the driver."""

    def __init__(self, status: int, outcome: str, message: str):
        super().__init__(message)
        self.status, self.outcome, self.message = status, outcome, message

    @property
    def session_ended(self) -> bool:
        return self.status == 401


@dataclass
class SignedIn:
    token: str = field(repr=False)  # never print the session
    shipment_id: str | None = None


def traceparent() -> str:
    return f"00-{secrets.token_hex(16)}-{secrets.token_hex(8)}-01"


def _outcome(r: httpx.Response) -> str:
    try:
        body = r.json()
    except ValueError:
        return ""
    if isinstance(body, dict):
        detail = body.get("detail")
        if isinstance(detail, dict) and "outcome" in detail:
            return str(detail["outcome"])
        return str(body.get("outcome") or "")
    return ""


class ApiClient:
    def __init__(self, base_url: str = "http://api:8000", *, http: httpx.Client | None = None, timeout: float = 10.0,
                 send_timeout: float = 60.0, retries: int = 2):
        self.http = http or httpx.Client(base_url=base_url, timeout=timeout)
        self.base_url = base_url.rstrip("/")
        self.timeout, self.send_timeout, self.retries = timeout, send_timeout, retries

    # ------------------------------------------------------------------ plumbing
    def _headers(self, token: str | None, ip: str | None, idem: str | None) -> dict[str, str]:
        h = {"traceparent": traceparent(), "X-Request-ID": uuid.uuid4().hex, "Accept": "application/json"}
        if token:
            h["Authorization"] = f"Bearer {token}"
        if ip:
            h["X-Forwarded-For"] = ip
        if idem:
            h["Idempotency-Key"] = idem[:128]
        return h

    def _call(self, method: str, path: str, *, token=None, ip=None, json=None, idem=None, timeout=None) -> httpx.Response:
        post = method != "GET"
        idem = (idem or uuid.uuid4().hex) if post else None
        attempts = 1 if post else 1 + self.retries
        last: Exception | None = None
        for n in range(attempts):
            try:
                r = self.http.request(method, API_PREFIX + path, json=json, headers=self._headers(token, ip, idem),
                                      timeout=timeout or self.timeout)
            except httpx.HTTPError as exc:  # network / timeout
                last = exc
            else:
                self.http.cookies.clear()  # the session lives in the caller's state, never in a shared cookie jar
                if post or r.status_code not in RETRY_STATUS or n == attempts - 1:
                    return r
            if n < attempts - 1:
                time.sleep(0.2 * (n + 1))
        raise ApiError(503, "UNREACHABLE", GENERIC) from last

    @staticmethod
    def _fail(r: httpx.Response, *, signin: bool = False) -> ApiError:
        outcome = _outcome(r)
        if signin:
            return ApiError(r.status_code, outcome, SIGNIN_FAILED)
        return ApiError(r.status_code, outcome, FRIENDLY.get(outcome) or (SESSION_ENDED if r.status_code == 401 else GENERIC))

    # ------------------------------------------------------------------ endpoints
    def config(self) -> dict:
        r = self._call("GET", "/config")
        return r.json() if r.status_code == 200 else {}

    def signin(self, code: str, truck: str, *, ip: str | None = None) -> SignedIn:
        r = self._call("POST", "/driver/signin", ip=ip, json={"code": code.strip(), "truck": truck.strip()})
        if r.status_code != 200:
            raise self._fail(r, signin=True)
        token = ""
        for line in r.headers.get_list("set-cookie"):
            jar = SimpleCookie()
            jar.load(line)
            if SESSION_COOKIE in jar:
                token = jar[SESSION_COOKIE].value.strip('"')
        if not token:
            raise ApiError(502, "NO_SESSION", SIGNIN_FAILED)
        return SignedIn(token, r.json().get("shipment_id"))

    def chat(self, token: str, *, ip: str | None = None) -> dict:
        r = self._call("GET", "/driver/chat", token=token, ip=ip)
        if r.status_code != 200:
            raise self._fail(r)
        return r.json()

    def thread_messages(self, token: str, thread_id: str, *, ip: str | None = None) -> dict:
        r = self._call("GET", f"/driver/threads/{thread_id}/messages", token=token, ip=ip)
        if r.status_code != 200:
            raise self._fail(r)
        return r.json()

    def send(self, token: str, text: str, *, client_message_id: str | None = None, ip: str | None = None) -> dict:
        cmid = client_message_id or uuid.uuid4().hex
        r = self._call("POST", "/driver/messages", token=token, ip=ip, idem=cmid, timeout=self.send_timeout,
                       json={"client_message_id": cmid, "text": text})
        if r.status_code != 200:
            raise self._fail(r)
        return r.json()

    def signout(self, token: str, *, ip: str | None = None) -> None:
        try:
            self._call("POST", "/driver/signout", token=token, ip=ip)
        except ApiError:
            pass  # the local session is dropped either way
