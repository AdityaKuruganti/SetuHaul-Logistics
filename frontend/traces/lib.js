// Shared helpers for the traces and costs screens (OPS_LEAD / config.trace_cost_roles only).
// No message text is ever requested or shown here: the api returns names, outcomes, counts and timings only.
import { apiGet, ApiError } from "/app/shared/api.js";
import { clear, h } from "/app/shared/dom.js";
import { getConfig } from "/app/shared/config.js";

// ---- formatting: money stays a string (no float maths); null/"" is "unpriced", never 0.
export function money(value, currency) {
  if (value === null || value === undefined || value === "") return "unpriced";
  const s = String(value);
  if (!/^-?\d+(\.\d+)?$/.test(s)) return s;
  const [whole, frac = ""] = s.split(".");
  let f = frac.padEnd(4, "0");
  if (f.length > 4) f = f.slice(0, 4) + f.slice(4).replace(/0+$/, "");
  return `${whole}.${f}` + (currency ? ` ${currency}` : "");
}
export const pct = (v) => (v === null || v === undefined ? "n/a" : `${(Number(v) * 100).toFixed(1)}%`);
export const num = (v) => (v === null || v === undefined ? "n/a" : String(Number(Number(v).toFixed(1))));
export function ms(v) {
  if (v === null || v === undefined) return "";
  const n = Number(v);
  return n >= 1000 ? `${(n / 1000).toFixed(2)} s` : `${n.toFixed(1)} ms`;
}
export function secs(v) {
  if (v === null || v === undefined) return "open";
  const s = Math.round(Number(v));
  if (s >= 3600) return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
  return s >= 60 ? `${Math.floor(s / 60)}m ${s % 60}s` : `${s}s`;
}
let zone = "Asia/Kolkata";
export function ldt(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  try {
    return new Intl.DateTimeFormat("en-GB", { timeZone: zone, day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", hour12: false }).format(d);
  } catch { return d.toISOString().slice(0, 16).replace("T", " "); }
}
export const label = (s) => String(s || "").toLowerCase().replaceAll("_", " ");

// ---- links built only from validated ids
const ID = /^[A-Za-z0-9_.:\-]{1,128}$/;
export const okId = (v) => typeof v === "string" && ID.test(v);
export const link = (path, id, text, attrs) =>
  okId(id) ? h("a", { href: `${path}?id=${encodeURIComponent(id)}`, ...attrs }, text ?? id) : h("span", attrs, text ?? String(id ?? ""));
export const reqLink = (id) => link("/app/traces/request.html", id, h("code", null, id));
export const orderLink = (id, text) => link("/app/traces/order.html", id, text);

export const statusPill = (status, errorType) => [
  h("span", { class: `pill ${status === "ERROR" ? "err" : "ok"}` }, status || ""),
  errorType ? ` ${errorType}` : null,
];

export function param(name) {
  return new URLSearchParams(location.search).get(name) || "";
}

export function cell(...children) { return h("td", null, ...children); }
export function table(head, rows, empty, attrs = {}) {
  const body = rows.length ? rows : [h("tr", null, h("td", { colspan: String(head.length), class: "muted" }, empty))];
  return h("div", { class: "scroll" }, h("table", attrs, h("thead", null, h("tr", null, head.map((t) => h("th", null, t)))), h("tbody", null, body)));
}

export function problemText(err) {
  if (err instanceof ApiError) {
    if (err.status === 403) return "Your role cannot open this screen. Traces and costs are for the operations lead.";
    if (err.status === 404) return "Not found. The id may be wrong or its data may have been removed.";
    if (err.status === 422) return err.reasons.length ? err.reasons.join("; ") : "Please check the filters.";
    if (err.status === 0) return "Could not reach the server.";
    return err.message || "Something went wrong.";
  }
  return "Something went wrong.";
}

const NAV = [["traces", "Traces", "/app/traces/"], ["costs", "Costs", "/app/traces/costs.html"], ["prices", "Price book", "/app/traces/prices.html"]];

// boot(active, render): draws the header, checks the role, then calls render(main, config). Errors become a flash message.
export async function boot(active, render) {
  const config = await getConfig();
  zone = config.default_timezone || zone;
  const nav = document.getElementById("nav");
  const main = document.getElementById("app");
  let me = null;
  try {
    me = await apiGet("/api/v1/auth/me");
  } catch (err) {
    clear(main, h("div", { class: "flash err", role: "alert", "data-testid": "access-denied" }, problemText(err)));
    return;
  }
  clear(nav, h("strong", null, "SetuHaul"),
    h("nav", { "aria-label": "Main" },
      h("a", { href: "/app/ops/board.html", "data-testid": "nav-ops" }, "Ops console"),
      NAV.map(([key, text, href]) => h("a", { href, class: key === active ? "active" : null, "data-testid": `nav-${key}` }, text))),
    h("span", { class: "who" }, me.display_name || me.username || "", " ", h("span", { class: "pill" }, me.role)));
  if (!(config.trace_cost_roles || []).includes(me.role)) {
    clear(main, h("div", { class: "flash err", role: "alert", "data-testid": "access-denied" },
      "Your role cannot open this screen. Traces and costs are for the operations lead."));
    return;
  }
  try {
    await render(main, config);
  } catch (err) {
    if (err && err.name === "AbortError") return;
    clear(main, h("div", { class: "flash err", role: "alert", "data-testid": "page-error" }, problemText(err)));
  }
}
