// Shipment page panel "Delivery and truck exit" (OPS, OPS_LEAD, STAFF): the six official facility steps with time and who
// recorded them, the driver's own reports beside them (labelled "not official", they never move a stage), the next step as
// one button (same call as the Gate and docks screen), undo, and for ops only a catch-up form for steps nobody tapped.
import { h, clear, field, pill, state, time, label, act, flashError, showFlash, enc } from "./core.js";
import { getFacilityPanel, facilityStep, undoStep, facilityCatchUp } from "./api.js";

const STEPS = ["GATE_IN", "SEND_TO_DOCK", "DOCK_IN", "UNLOAD_START", "UNLOAD_END", "GATE_OUT"];

/** Returns the panel element; `panel.refresh()` re-reads it. `onChange` runs after every recorded action (the page reloads its view). */
export function facilityPanel(shipmentId, { onChange } = {}) {
  const isOps = ["OPS", "OPS_LEAD"].includes(state.me && state.me.role);
  const stepNames = (state.cfg && state.cfg.enums && state.cfg.enums.step_labels) || {};
  const stepLabel = (s) => stepNames[s] || label(s);
  const body = h("div", { "data-testid": "facility-panel-body" });
  const root = h("div", { class: "card", id: "delivery", "data-testid": "facility-panel" },
    h("h2", null, "Delivery and truck exit"), body);
  let view = null;

  // Every action: record, then re-read the panel and let the page reload (booking and shipment status).
  const after = async () => { if (onChange) await onChange(); else await refresh(); };

  async function refresh() {
    try { view = await getFacilityPanel(shipmentId); } catch (err) { flashError(err); return; }
    render();
  }

  function render() {
    const c = view.card;
    const tz = view.timezone || undefined;
    const done = new Map((c.history || []).map((e) => [e.step, e]));
    const kids = [];

    const rows = STEPS.map((s) => {
      const e = done.get(s);
      return h("tr", { "data-step": s, "data-done": e ? "1" : "0", class: e ? "step-done" : "step-todo" }, h("td", null, stepLabel(s)),
        h("td", { class: "mono" }, e ? time(e.event_ts, tz) : h("span", { class: "muted" }, "not recorded"),
          e && e.is_late_entry ? [" ", pill("late entry", "warn")] : null),
        h("td", null, e ? `${e.source} · user ${e.recorded_by}` : "—",
          e && e.late_reason ? [h("br"), h("small", { class: "muted" }, `reason: ${e.late_reason}`)] : null));
    });
    kids.push(h("table", { "data-testid": "panel-steps" },
      h("thead", null, h("tr", null, ...["Step", "Official time", "Recorded by"].map((x) => h("th", null, x)))), h("tbody", null, ...rows)));

    // The driver's own reports: shown apart from the official record, never used to move a stage.
    const reports = c.driver_reports || [];
    if (reports.length) {
      kids.push(h("ul", { class: "muted", "data-testid": "panel-driver-reports" },
        ...reports.map((r) => h("li", null, `driver report (not official): ${label(r.report_type)} at ${time(r.reported_ts, tz)}`
          + (r.reported_dock_code ? ` · dock ${r.reported_dock_code}` : "")))));
    }

    const next = c.next_step;
    if (next) {
      const run = facilityStep();
      const named = { UNLOAD_END: ["Mark delivered (unload done)", "mark-delivered"], GATE_OUT: ["Truck left the facility", "truck-left"] }[next];
      const text = named ? named[0] : stepLabel(next) + (next === "SEND_TO_DOCK" && c.booked_dock_code ? " " + c.booked_dock_code : "");
      const b = h("button", { class: "big primary", type: "button", "data-testid": named ? named[1] : "panel-next-step", "data-step": next }, text);
      b.addEventListener("click", () => act(run, after, { shipment_id: shipmentId, step: next, facility_id: view.facility_id }));
      kids.push(h("p", null, b));
    } else if (view.blocked_reason === "NO_BOOKING") {
      kids.push(h("p", { class: "muted", "data-testid": "panel-blocked" }, "This truck has no confirmed booking, so no steps can be recorded here. ",
        h("a", { href: `/app/ops/gate.html${view.facility_id ? "?facility_id=" + enc(view.facility_id) : ""}` }, "Use Unexpected truck on the Gate and docks screen"), " if it is at the gate."));
    } else if (view.blocked_reason) {
      kids.push(h("p", { class: "muted", "data-testid": "panel-blocked" }, "This shipment is cancelled, so no steps can be recorded."));
    } else {
      kids.push(h("p", { class: "muted", "data-testid": "panel-finished" }, "The truck has left. Nothing more to record."));
    }

    if (c.undo_available) {
      const run = undoStep();
      const b = h("button", { class: "danger", type: "button", "data-testid": "panel-undo" }, `Undo last step (${stepLabel(c.last_step)})`);
      b.addEventListener("click", () => act(run, after, { shipment_id: shipmentId }));
      kids.push(h("p", null, b));
    }
    if (isOps && next) kids.push(catchUp(c, next));
    clear(body, ...kids);
  }

  // Ops only: the truck's earlier steps were never tapped. Records every missing step up to the chosen one, in order, as late entries.
  function catchUp(c, next) {
    const run = facilityCatchUp();
    const options = [["UNLOAD_END", "Delivered (unload done)"], ["GATE_OUT", "Truck left"]]
      .filter(([s]) => STEPS.indexOf(s) >= STEPS.indexOf(next));
    const target = h("select", { name: "target_step", "data-testid": "catchup-target" }, ...options.map(([v, t]) => h("option", { value: v }, t)));
    const when = field("input", { type: "datetime-local", name: "event_local", required: true, "data-testid": "catchup-time" }, {});
    const why = field("input", { name: "reason", required: true, "data-testid": "catchup-reason" }, { maxlength: 200, placeholder: "Why were the steps not tapped?" });
    const dock = h("select", { name: "dock_id", "data-testid": "catchup-dock" }, h("option", { value: "" }, c.booked_dock_code ? `Booked dock (${c.booked_dock_code})` : "Booked dock"),
      ...(view.docks || []).map((d) => h("option", { value: d.dock_id }, d.dock_code)));
    const form = h("form", { class: "filters", "data-testid": "catchup-form" },
      h("p", { class: "muted" }, `Records every missing step from ${stepLabel(next)} up to the one you choose, in order, all at the time you give, as late entries.`),
      h("label", null, "Up to", target), h("label", null, "When it really happened (facility time)", when),
      h("label", null, "Reason (required)", why), h("label", null, "Dock", dock),
      h("button", { type: "submit", "data-testid": "catchup-submit" }, "Record missing steps"));
    form.addEventListener("submit", (ev) => {
      ev.preventDefault();
      if (!why.value.trim()) { showFlash(false, "A written reason is required."); return; }
      act(run, after, { shipment_id: shipmentId, facility_id: view.facility_id, target_step: target.value,
        event_local: when.value, reason: why.value.trim(), ...(dock.value ? { dock_id: dock.value } : {}) });
    });
    return h("details", { "data-keep": "1", "data-testid": "catchup" },
      h("summary", null, "Steps were never tapped? Catch up"), form);
  }

  root.refresh = refresh;
  return root;
}
