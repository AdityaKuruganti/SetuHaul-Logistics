// Ops console core: session bootstrap, role nav, formatting, command helpers. Uses only the shared api + dom modules.
import { apiGet, apiPost, ApiError, newIdempotencyKey } from "/app/shared/api.js";
import { h, clear } from "/app/shared/dom.js";
import { getConfig } from "/app/shared/config.js";
import { buildSidebar, mountTopbar } from "/app/shared/shell.js";

export { apiGet, apiPost, h, clear, getConfig };

const OPS_ROLES = ["OPS", "OPS_LEAD"];
const ALL_ROLES = ["OPS", "OPS_LEAD", "STAFF"];
const NAV = [
  { key: "board", label: "Board", href: "/app/ops/board.html", roles: ALL_ROLES, icon: "board" },
  { key: "approvals", label: "Approvals", href: "/app/ops/approvals.html", roles: OPS_ROLES, icon: "check" },
  { key: "timeline", label: "Dock timeline", href: "/app/ops/timeline.html", roles: OPS_ROLES, icon: "timeline" },
  { key: "gate", label: "Gate and docks", href: "/app/ops/gate.html", roles: ALL_ROLES, icon: "gate" },
  { key: "escalations", label: "Escalations", href: "/app/ops/escalations.html", roles: OPS_ROLES, icon: "alert" },
];

export const idKey = newIdempotencyKey;
export const $ = (sel, root = document) => root.querySelector(sel);
export const state = { cfg: null, me: null, facilities: [], tz: {} };
export const tzOf = (facilityId) => state.tz[facilityId] || (state.cfg && state.cfg.default_timezone) || undefined;

// ---------------------------------------------------------------------------------------------- formatting
function fmt(opts, iso, tz) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "—";
  try {
    return new Intl.DateTimeFormat("en-GB", { ...opts, timeZone: tz || undefined }).format(d);
  } catch {
    return new Intl.DateTimeFormat("en-GB", opts).format(d);
  }
}
export const time = (iso, tz) => fmt({ hour: "2-digit", minute: "2-digit", hour12: false }, iso, tz);
export const dateTime = (iso, tz) =>
  fmt({ day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", hour12: false }, iso, tz);
// A booking window: "09:00–10:15 · 5 slots (5×15 min)" (the slot size is derived from the window and slot_count).
export function runText(o, tz) {
  const n = o.slot_count || 1;
  const mins = Math.round((new Date(o.window_end) - new Date(o.window_start)) / 60000);
  const each = Number.isFinite(mins) && mins > 0 ? Math.round(mins / n) : null;
  return `${time(o.window_start, tz)}–${time(o.window_end, tz)} · ${n} slot${n > 1 ? "s" : ""}` + (each ? ` (${n}×${each} min)` : "");
}

export function hm(min) {
  if (min === null || min === undefined || Number.isNaN(Number(min))) return "—";
  const m = Math.round(Number(min));
  return m >= 60 ? `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, "0")}m` : `${m}m`;
}
export function todayIn(tz) {
  try { return new Intl.DateTimeFormat("en-CA", { timeZone: tz }).format(new Date()); } catch { return new Date().toISOString().slice(0, 10); }
}
export const cssName = (s) => String(s || "").toLowerCase().replace(/[^a-z0-9_]/g, "");
// Display names for codes whose automatic lower-cased text is not the wording ops wants.
const DISPLAY_NAMES = { VALID_NOT_BOOKED: "Booking needed" };
export const label = (s) => DISPLAY_NAMES[s] || String(s || "").replace(/_/g, " ").toLowerCase();
export const pretty = (v) => (v !== null && typeof v === "object" ? JSON.stringify(v) : String(v ?? "—"));

// ---------------------------------------------------------------------------------------------- DOM helpers
/** h() plus extra attributes the shared builder does not know (set through setAttribute, text values only). */
export function field(tag, attrs, extra, ...children) {
  const n = h(tag, attrs, ...children);
  for (const [k, v] of Object.entries(extra || {})) n.setAttribute(k, v === true ? "" : String(v));
  return n;
}
export const pill = (text, kind) => h("span", { class: "pill" + (kind ? " " + kind : "") }, text);
export const priorityPill = (code) => pill(code || "—", code === "HIGH" || code === "CRITICAL" ? "warn" : "");
export function select(name, options, selected, { all } = {}) {
  const s = h("select", { name });
  if (all !== undefined) s.append(h("option", { value: "" }, all));
  for (const o of options) {
    const [value, text] = Array.isArray(o) ? o : [o, o];
    const opt = h("option", { value }, text);
    if (String(value) === String(selected ?? "")) opt.selected = true;
    s.append(opt);
  }
  return s;
}
export function facilityFilter(selected, onChange, { all } = {}) {
  const sel = select("facility_id", state.facilities.map((f) => [f.facility_id, f.facility_name]), selected, { all });
  sel.addEventListener("change", () => onChange(sel.value));
  return h("label", null, "Facility", sel);
}

// ---------------------------------------------------------------------------------------------- flash + errors
let flashBox = null;
export function showFlash(ok, text, { detail, requestId } = {}) {
  if (!flashBox) return;
  const kids = [text];
  if (detail) kids.push(h("small", null, detail));
  if (!ok && requestId) kids.push(h("small", null, "Request id: ", h("code", { "data-testid": "flash-request-id" }, requestId)));
  clear(flashBox, h("div", { class: "flash " + (ok ? "ok" : "err"), title: "Click to dismiss", onclick: (ev) => ev.currentTarget.remove(), role: "status", "data-testid": "flash", "data-ok": ok ? "1" : "0" }, ...kids));
}

export function messageText(code, fallback) {
  const msgs = (state.cfg && state.cfg.messages) || {};
  return msgs[code] || fallback || "";
}

/** Show a failed call in the flash area: the api's sentence for its result code, 403 as a clear "Not allowed". */
export function flashError(err) {
  if (err && err.name === "AbortError") return;
  if (!(err instanceof ApiError)) {
    showFlash(false, "Something went wrong. Reload the page and try again.");
    return;
  }
  const known = messageText(err.code, "");
  const reasons = (err.reasons || []).filter((r) => typeof r === "string").join("; ");
  let text = known;
  if (!text && err.status === 403) text = "Not allowed: your role cannot do this.";
  if (!text && err.status === 0) text = "Could not reach the server. Try again.";
  if (!text) text = err.message && err.message !== err.code ? err.message : "Request failed (" + err.status + ").";
  showFlash(false, text, { detail: reasons || undefined, requestId: err.requestId });
}

/**
 * A command with an idempotency key held per form render. A refusal (4xx) rotates the key so a corrected resubmit
 * is a new request; a network or 5xx failure keeps it so a retry replays the same one. POSTs never auto-retry.
 */
export function command(path, buildBody) {
  let key = idKey();
  let busy = false;
  return async function run(extra) {
    if (busy) return null;
    busy = true;
    try {
      const body = typeof buildBody === "function" ? buildBody(extra) : buildBody;
      const p = typeof path === "function" ? path(extra) : path;
      const res = await apiPost(p, body ?? {}, { idempotencyKey: key });
      key = idKey();
      return res;
    } catch (err) {
      if (err instanceof ApiError && err.status >= 400 && err.status < 500) key = idKey();
      throw err;
    } finally {
      busy = false;
    }
  };
}

/** Run a command, show its outcome sentence and refresh the panel. Returns the result, null if busy, undefined on error. */
export async function act(run, refresh, extra) {
  try {
    const res = await run(extra);
    if (res === null) return null;
    showFlash(true, messageText(res.outcome, "Done."));
    if (refresh) await refresh();
    return res;
  } catch (err) {
    flashError(err);
    return undefined;
  }
}

// ---------------------------------------------------------------------------------------------- page bootstrap
function buildHeader(me, cfg, active) {
  const groups = [{ items: NAV.filter((n) => n.roles.includes(me.role)) }];
  if ((cfg.trace_cost_roles || []).includes(me.role)) {
    groups.push({ eyebrow: "Insights", items: [
      { key: "traces", label: "Traces", href: "/app/traces/", icon: "activity" },
      { key: "costs", label: "Cost", href: "/app/traces/costs.html", icon: "coins" },
      { key: "prices", label: "Price book", href: "/app/traces/prices.html", icon: "tag" },
    ] });
  }
  const onLogout = async () => {
    try { await apiPost("/api/v1/auth/logout", {}); } catch { /* the session may already be gone */ }
    location.assign("/app/login");
  };
  return buildSidebar({ tag: me.role === "STAFF" ? "STAFF" : "OPS", groups, active, name: me.display_name || me.username,
    who: `${me.display_name || me.username} · ${me.role}`, onLogout });
}

/**
 * Start a console page: config + signed-in user (a 401 goes to login through the shared wrapper), role check, nav,
 * flash area and facility list. Returns the main element, or null when the role may not see this page.
 */
export async function boot({ key, roles }) {
  const top = $("#top");
  const main = $("#main");
  const [cfg, me] = await Promise.all([getConfig(), apiGet("/api/v1/auth/me")]);
  state.cfg = cfg;
  state.me = me;
  clear(top, ...buildHeader(me, cfg, key));
  mountTopbar(main, { eyebrow: "Operations", tz: () => state.tz[Object.keys(state.tz)[0]] || (cfg && cfg.default_timezone) });
  flashBox = h("div", { id: "flash-box" });
  if (!roles.includes(me.role)) {
    clear(main, h("div", { class: "flash err", role: "alert", "data-testid": "not-allowed" },
      "Not allowed: your role cannot open this screen."));
    return null;
  }
  clear(main, flashBox);
  try {  // remember the page we came from (Referrer-Policy is no-referrer), and record this one (with its filters) on leave
    state.prevPage = sessionStorage.getItem("ops_prev_page") || "";
    addEventListener("pagehide", () => sessionStorage.setItem("ops_prev_page", location.pathname + location.search));
  } catch { state.prevPage = ""; }
  try {  // a message left by the page we came from (e.g. after deleting a shipment)
    const pending = sessionStorage.getItem("ops_flash");
    if (pending) { sessionStorage.removeItem("ops_flash"); showFlash(true, pending); }
  } catch { /* storage unavailable: no message */ }
  try {
    state.facilities = await apiGet("/api/v1/ops/facilities");
    state.tz = Object.fromEntries(state.facilities.map((f) => [f.facility_id, f.timezone]));
  } catch (err) {
    state.facilities = [];
    flashError(err);
  }
  return main;
}

/** Poll `fn` every console_poll_seconds; skipped while hidden, while a field is focused or a details is open. */
export function startPolling(fn, root) {
  document.body.dataset.live = "1";
  const secs = Math.max(2, Number(state.cfg && state.cfg.console_poll_seconds) || 15);
  const tick = () => {
    if (document.hidden) return;
    const a = document.activeElement;
    if (root && a && root.contains(a) && ["INPUT", "SELECT", "TEXTAREA"].includes(a.tagName)) return;
    if (root && root.querySelector("details[data-keep][open]")) return;
    fn().catch(() => {});
  };
  return setInterval(tick, secs * 1000);
}

export const queryParam = (name) => new URLSearchParams(location.search).get(name) || "";
export function setQuery(params) {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v) q.set(k, v);
  history.replaceState(null, "", location.pathname + (q.toString() ? "?" + q : ""));
}
export const ensureId = (value) => (/^[A-Za-z0-9_.:-]{1,80}$/.test(value) ? value : null);
export const enc = encodeURIComponent;
