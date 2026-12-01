// Shared fetch wrapper. The browser calls the api directly: relative /api/v1/... (or <meta name="api-base"> cross-origin).
// Adds: CSRF header (readable csrf cookie), W3C traceparent + X-Request-ID, JSON, credentials. Never retries a POST.
export class ApiError extends Error {
  constructor(status, code, message, extra = {}) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.reasons = extra.reasons || [];
    this.requestId = extra.requestId || null;
    this.body = extra.body || null;
  }
}

const CSRF_COOKIES = ["setuhaul_csrf", "setuhaul_driver_csrf"];

function apiBase() {
  const meta = document.querySelector('meta[name="api-base"]');
  return meta ? (meta.getAttribute("content") || "").replace(/\/$/, "") : "";
}

function readCookie(name) {
  for (const part of document.cookie.split(";")) {
    const [k, ...v] = part.trim().split("=");
    if (k === name) return decodeURIComponent(v.join("="));
  }
  return null;
}

function hex(bytes) {
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

export function newTraceparent() {
  const trace = crypto.getRandomValues(new Uint8Array(16));
  const span = crypto.getRandomValues(new Uint8Array(8));
  if (!trace.some(Boolean)) trace[15] = 1;
  if (!span.some(Boolean)) span[7] = 1;
  return `00-${hex(trace)}-${hex(span)}-01`;
}

// crypto.randomUUID exists only in secure contexts (HTTPS or localhost); getRandomValues works everywhere.
export function uuid() {
  if (typeof crypto.randomUUID === "function") return crypto.randomUUID();
  const b = crypto.getRandomValues(new Uint8Array(16));
  b[6] = (b[6] & 0x0f) | 0x40;
  b[8] = (b[8] & 0x3f) | 0x80;
  const s = hex(b);
  return `${s.slice(0, 8)}-${s.slice(8, 12)}-${s.slice(12, 16)}-${s.slice(16, 20)}-${s.slice(20)}`;
}

export function newIdempotencyKey() {
  return uuid();
}

export function redirectToLogin() {
  const here = location.pathname + location.search;
  location.assign("/app/login?next=" + encodeURIComponent(here));
}

function buildHeaders(unsafe, idempotencyKey) {
  const out = {
    Accept: "application/json, application/problem+json",
    traceparent: newTraceparent(),
    "X-Request-ID": uuid(),
  };
  if (unsafe) {
    out["Content-Type"] = "application/json";
    for (const name of CSRF_COOKIES) {
      const token = readCookie(name);
      if (token) { out["X-CSRF-Token"] = token; break; }
    }
    if (idempotencyKey) out["Idempotency-Key"] = idempotencyKey;
  }
  return out;
}

async function toError(res) {
  let body = null;
  try { body = await res.json(); } catch { /* not JSON */ }
  const d = body && body.detail;
  const detail = typeof d === "string" ? d : d && d.outcome;
  const code = (body && body.outcome) || detail || (body && body.title) || `HTTP_${res.status}`;
  const reasons = (body && (body.reasons || (d && d.reasons))) || [];
  const message = (body && (body.title || body.message)) || reasons.join("; ") || String(code);
  return new ApiError(res.status, String(code), message, {
    reasons, body, requestId: (body && body.request_id) || res.headers.get("X-Request-ID"),
  });
}

async function send(method, path, body, { signal, idempotencyKey } = {}) {
  const unsafe = method !== "GET";
  let res;
  try {
    res = await fetch(apiBase() + path, {
      method, credentials: "include", cache: "no-store", signal,
      headers: buildHeaders(unsafe, idempotencyKey),
      body: unsafe ? JSON.stringify(body ?? {}) : undefined,
    });
  } catch (err) {
    if (err && err.name === "AbortError") throw err;
    throw new ApiError(0, "NETWORK", "Could not reach the server.");
  }
  if (res.status === 401) {
    redirectToLogin();
    throw await toError(res);
  }
  if (!res.ok) throw await toError(res);
  if (res.status === 204) return null;
  return res.json();
}

export function apiGet(path, { signal } = {}) {
  return send("GET", path, undefined, { signal });
}

export function apiPost(path, body, { idempotencyKey } = {}) {
  return send("POST", path, body, { idempotencyKey });
}
