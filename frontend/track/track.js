// Customer tracking: read-only. The tracking id lives in the `trackingId` variable only (refresh), never in the URL,
// history or storage. Rendering uses an explicit allow-list of journey fields; anything else in the response is ignored.
import { apiPost } from "/app/shared/api.js";
import { clear, h } from "/app/shared/dom.js";
import { pollSeconds } from "/app/shared/config.js";

const NOT_FOUND = "We could not find an order for that tracking id. Check the id and try again.";
const BUSY = "Too many lookups. Please wait a few minutes and try again.";
const NETWORK = "We could not reach the server. Please try again.";

const trackView = document.getElementById("track-view");
const journeyView = document.getElementById("journey-view");
const another = document.getElementById("track-another");

let trackingId = null;
let timer = null;
let refreshMs = 30000;

const str = (v) => (typeof v === "string" ? v : "");
const ico = (name, extra = "") => h("span", { class: `ico ico-${name} ${extra}`.trim(), "aria-hidden": "true" });
const cls = (v) => str(v).toLowerCase().replace(/[^a-z_]/g, "");

function errorText(err) {
  if (err && err.status === 429) return BUSY;
  if (err && err.status === 0) return NETWORK;
  return NOT_FOUND; // wrong, unknown, expired, malformed: one identical message
}

function stopRefresh() {
  if (timer) clearInterval(timer);
  timer = null;
}

function showForm(message) {
  stopRefresh();
  trackingId = null;
  clear(journeyView);
  another.classList.add("hidden");
  const input = h("input", { name: "tracking_id", "data-testid": "track-id", autocapitalize: "characters", spellcheck: "false",
    maxlength: "32", required: true, autocomplete: "off", placeholder: "TRK-XXXX-XXXX", id: "tracking-id" });
  const error = h("div", { class: "flash err track-err hidden", role: "alert", id: "track-error", "data-testid": "track-error" });
  const form = h("form", { class: "portal-form track-hero", autocomplete: "off", on: { submit: (ev) => { ev.preventDefault(); lookup(input, error); } } },
    h("span", { class: "track-mark", "aria-hidden": "true" }, ico("route", "ico-lg")),
    h("h1", { class: "gradient-text" }, "Track your order"),
    h("p", { class: "muted" }, "Enter the tracking id from your delivery message, for example TRK-7K2M-9PQ4."),
    error,
    h("label", { for: "tracking-id", class: "track-field" }, "Tracking id", input),
    h("button", { class: "big", type: "submit", "data-testid": "track-submit" }, ico("search", "ico-sm"), " Track"));
  clear(trackView, form);
  if (message) { error.textContent = message; error.classList.remove("hidden"); }
  input.focus();
}

async function lookup(input, error) {
  const id = input.value.trim();
  error.classList.add("hidden");
  try {
    const journey = await apiPost("/api/v1/portal/track", { tracking_id: id });
    trackingId = id;
    input.value = "";
    clear(trackView);
    another.classList.remove("hidden");
    renderJourney(journey);
    startRefresh();
  } catch (err) {
    error.textContent = errorText(err);
    error.classList.remove("hidden");
  }
}

function startRefresh() {
  stopRefresh();
  timer = setInterval(refresh, refreshMs);
}

async function refresh() {
  if (!trackingId || document.hidden) return;
  try {
    renderJourney(await apiPost("/api/v1/portal/track", { tracking_id: trackingId }));
  } catch (err) {
    if (err && err.status === 0) return; // keep what we have on a network blip
    showForm(errorText(err));
  }
}

const NODE_ICON = { done: "check", current: "truck", hold: "clock", pending: "" };

function renderJourney(j) {
  const win = j && typeof j.window === "object" && j.window ? j.window : null;
  const milestones = Array.isArray(j && j.milestones) ? j.milestones : [];
  const changes = Array.isArray(j && j.window_changes) ? j.window_changes : [];
  const state = cls(j.state);
  clear(journeyView,
    h("section", { class: "track-card track-status", "aria-label": "Order status", "data-testid": "journey-status" },
      h("p", { class: "muted track-ids mono", "data-testid": "journey-ids" }, `Tracking ID: ${str(j.tracking_id) || str(trackingId)} · Order ${str(j.order_reference)}`),
      h("h1", { class: "track-order" }, `Order ${str(j.order_reference)}`),
      h("p", { class: `headline pill-line state-${state}`, id: "headline" },
        h("span", { class: `pill ${["delayed", "missed", "cancelled"].includes(state) ? "err" : state === "on_hold" ? "warn" : state === "delivered" ? "violet" : "ok"}` }, str(j.headline))),
      win
        ? h("div", { class: "boarding-pass" },
            h("span", { class: "eyebrow" }, "Delivery window:"),
            h("strong", { class: "bp-window mono" }, str(win.label)),
            h("span", { class: "bp-where" }, ico("dock", "ico-sm"), ` at ${str(win.facility)}`))
        : h("p", { class: "muted" }, `Delivering to ${str(j.facility)}`),
      str(j.expected) ? h("p", { class: "track-eta" }, ico("clock", "ico-sm"), " ", str(j.expected), " ",
        j.delayed === true ? h("span", { class: "pill late warn" }, "delayed") : null) : null,
      str(j.missed_note) ? h("p", { class: "flash err track-note" }, str(j.missed_note)) : null),
    h("section", { class: "track-card", "aria-label": "Journey" },
      h("h2", null, "Journey"),
      h("ol", { class: "journey" }, milestones.map((m) => {
        const st = cls(m && m.state);
        return h("li", { class: `m-${st}` },
          h("span", { class: "dot" }, NODE_ICON[st] ? ico(NODE_ICON[st], "ico-sm") : null),
          h("div", null, h("strong", null, str(m && m.title)),
            str(m && m.time) ? h("small", { class: "mono" }, str(m.time)) : null,
            str(m && m.detail) ? h("small", null, str(m.detail)) : null));
      }))),
    changes.length ? h("section", { class: "track-card", "aria-label": "Window changes" },
      h("h2", null, "Delivery window changes"),
      h("ul", { class: "changes" }, changes.map((c) =>
        h("li", null, h("strong", null, str(c && c.text)),
          h("small", null, `${str(c && c.when)} · now ${str(c && c.new_window)} at ${str(c && c.facility)}`))))) : null,
    h("p", { class: "muted track-updated" }, `Updated ${str(j.updated_at)}`));
}

another.addEventListener("click", (ev) => { ev.preventDefault(); showForm(null); });
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
pollSeconds("portal_refresh_s").then((s) => { refreshMs = s * 1000; if (timer) startRefresh(); });
showForm(null);
