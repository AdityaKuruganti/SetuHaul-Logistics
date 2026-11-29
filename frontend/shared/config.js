// Public config (poll seconds, message map) from GET /api/v1/config; cached for the page's life.
import { apiGet } from "/app/shared/api.js";

const DEFAULTS = {
  console_poll_seconds: 15, portal_refresh_s: 30, driver_poll_seconds: 5, messages: {},
  trace_cost_roles: ["OPS_LEAD"], default_timezone: "Asia/Kolkata",
};
let cached = null;

export function getConfig() {
  if (!cached) cached = apiGet("/api/v1/config").then((c) => ({ ...DEFAULTS, ...c }), () => ({ ...DEFAULTS }));
  return cached;
}

// kind: "portal_refresh_s" | "console_poll_seconds" | "driver_poll_seconds"
export async function pollSeconds(kind = "portal_refresh_s") {
  const cfg = await getConfig();
  const n = Number(cfg[kind]);
  return n > 0 ? n : DEFAULTS[kind];
}

export async function messageFor(code, fallback = "") {
  const cfg = await getConfig();
  return (cfg.messages && cfg.messages[code]) || fallback || String(code || "");
}
