// Gate and docks (OPS, OPS_LEAD, STAFF): one next-step button per card, undo, late entry with a reason, different dock,
// unexpected truck, find a truck. Driver reports are shown beside the official staff times and never move a stage.
import { h, clear, field, pill, boot, state, tzOf, time, dateTime, hm, act, flashError, startPolling,
  queryParam, setQuery, facilityFilter, label, pretty } from "./core.js";
import { getGate, findTruck, getGateCard, facilityStep, undoStep, unexpectedTruck } from "./api.js";

const main = await boot({ key: "gate", roles: ["OPS", "OPS_LEAD", "STAFF"] });
if (main) run();

function run() {
  if (!state.facilities.length) { main.append(h("p", { class: "muted" }, "No facility available.")); return; }
  const f = { facility_id: queryParam("facility_id") };
  if (!state.tz[f.facility_id]) f.facility_id = state.facilities[0].facility_id;
  const steps = (state.cfg.enums && state.cfg.enums.step_labels) || {};
  const stepLabel = (s) => steps[s] || label(s);
  const title = h("h1", null, "Gate and docks");
  const found = h("div", { id: "find-results", "data-testid": "find-results" });
  const board = h("div", { id: "gate-board", "data-testid": "gate-board" });
  const detail = h("div", { id: "detail", "aria-live": "polite", "data-testid": "gate-detail" });
  let openCard = null;
  let tz = tzOf(f.facility_id);

  // filters: facility (only when there is a choice) + find a truck
  const q = field("input", { id: "q", name: "q", autocomplete: "off" }, { placeholder: "Truck number, order id or driver" });
  const findForm = h("form", null, h("label", null, "Find a truck", q));
  const filters = h("div", { class: "filters" });
  if (state.facilities.length > 1) filters.append(facilityFilter(f.facility_id, (v) => { f.facility_id = v; setQuery(f); openCard = null; clear(detail); clear(found); load(); }));
  filters.append(findForm);
  let timer = null;
  const doFind = async () => {
    const text = q.value.trim();
    if (!text) { clear(found); return; }
    try {
      const hits = await findTruck(text, f.facility_id);
      clear(found, h("div", { class: "card" }, ...(hits.length ? hits.map((t) => {
        const b = h("button", { class: "secondary", type: "button", "data-testid": "find-open" }, "Open");
        b.addEventListener("click", () => openDetail(t.shipment_id));
        return h("div", null, h("b", { class: "plate" }, t.registration_number || "—"), ` ${t.shipment_id} · ${t.order_reference || ""} · ${t.driver_name || "—"} `,
          pill(t.current_status || ""), " ", b);
      }) : [h("p", { class: "muted" }, `No truck matches “${text}” at this facility.`)])));
    } catch (err) { flashError(err); }
  };
  findForm.addEventListener("submit", (ev) => { ev.preventDefault(); doFind(); });
  q.addEventListener("keyup", () => { clearTimeout(timer); timer = setTimeout(doFind, 400); });

  // unexpected truck
  const uRun = unexpectedTruck();
  const uFields = [["truck_registration", "Truck number"], ["order_reference", "Order id"], ["carrier_name", "Carrier"], ["driver_name", "Driver"]]
    .map(([name, text]) => [name, field("input", { name }, { maxlength: 64 }), text]);
  const uForm = h("form", { class: "filters", "data-testid": "unexpected-form" },
    ...uFields.map(([, inp, text]) => h("label", null, text, inp)),
    h("button", { class: "danger", type: "submit", "data-testid": "unexpected-submit" }, "Record unexpected truck"));
  uForm.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const details = {};
    for (const [name, inp] of uFields) if (inp.value.trim()) details[name] = inp.value.trim();
    const res = await act(uRun, load, { facility_id: f.facility_id, details });
    if (res) for (const [, inp] of uFields) inp.value = "";
  });
  const unexpected = h("div", { class: "card" }, h("details", null,
    h("summary", null, h("b", null, "Unexpected truck"), " (no booking found)"), uForm,
    h("p", { class: "muted" }, "The truck is recorded at the gate and ops is alerted. The gate never creates a booking.")));

  main.append(title, filters, found, board, unexpected, detail);

  async function load() {
    try {
      const g = await getGate(f.facility_id);
      tz = tzOf(f.facility_id);
      const fac = state.facilities.find((x) => x.facility_id === f.facility_id);
      clear(title, `Gate and docks · ${fac ? fac.facility_name : f.facility_id} `, h("small", { class: "muted" }, time(g.now, tz)));
      renderBoard(g);
      if (openCard) await openDetail(openCard, true);
    } catch (err) { flashError(err); }
  }

  function renderBoard(g) {
    const kids = [];
    const alerts = g.alerts || [];
    const unexp = g.unexpected_trucks || [];
    if (alerts.length || unexp.length) {
      kids.push(h("div", { class: "banner", role: "alert", id: "alerts", "data-testid": "gate-alerts" },
        ...alerts.map((a) => h("div", null, `⚠ ${label(a.alert_type)}${a.shipment_id ? " · " + a.shipment_id : ""}`)),
        ...unexp.map((u) => {
          const d = u.details || {};
          const who = u.shipment_id || Object.values(d.identity && typeof d.identity === "object" ? d.identity : d).map(pretty).join(" · ");
          return h("div", { "data-testid": "unexpected-alert" }, `⚠ unexpected truck at ${time(u.event_ts, tz)}${who ? " · " + who : ""}`);
        })));
    }
    const cols = [["expected", "Expected"], ["in_yard", "In yard"], ["at_dock", "At dock"], ["leaving", "Leaving"]];
    kids.push(h("div", { class: "cols" }, ...cols.map(([key, text]) => {
      const list = g[key] || [];
      return h("section", { class: "lane lane-" + key, "aria-label": text, id: "col-" + key, "data-testid": "col-" + key },
        h("h2", null, `${text} · ${list.length}`),
        ...(list.length ? list.map((c) => card(key, c)) : [h("p", { class: "muted" }, "Nobody here.")]),
        key === "leaving" ? h("p", { class: "muted" }, "Closed today: ", h("b", null, g.closed_today ?? 0)) : null);
    })));
    if (state.me.role !== "STAFF") kids.push(h("p", { class: "muted", "data-testid": "gate-not-listed" }, "A truck not listed here? Open its shipment page (Delivery and truck exit) from the Board to record delivery or truck exit."));
    clear(board, ...kids);
  }

  function card(key, c) {
    const el = h("article", { class: "card gcard" + (c.gap_flag || c.overrun ? " flag" : ""), "data-shipment": c.shipment_id,
      "data-next": c.next_step || "", "data-testid": "gate-card" },
      h("div", { class: "gc-head" }, h("b", { class: "plate" }, c.truck_registration || "—"), h("span", { class: "mono sid-sm" }, c.shipment_id), c.gap_flag ? pill("driver/staff gap", "err") : null),
      h("div", { class: "muted" }, `${c.order_reference || ""} · ${c.driver_name || "—"}`));
    if (c.booked_dock_code) el.append(h("div", { class: "gc-line" }, `Booked ${c.booked_dock_code} · ${time(c.window_start, tz)}–${time(c.window_end, tz)}`));
    if (key === "expected") {
      el.append(h("div", null, `ETA ${c.eta && c.eta.point ? time(c.eta.point, tz) : "—"} · arrive by ${time(c.arrive_by, tz)} `,
        c.minutes_to_window !== null && c.minutes_to_window !== undefined && c.minutes_to_window < 0 ? pill("late", "err") : null));
    } else if (key === "in_yard") {
      el.append(h("div", null, `Waiting ${hm(c.wait_min)} `, c.wait_min >= 30 ? pill("long wait", "err") : null, c.sent_dock_id ? " · sent to dock" : ""));
    } else if (key === "at_dock") {
      el.append(h("div", null, `Unloading ${hm(c.unload_elapsed_min)} of expected ${c.unload_expected_min ?? "—"} min `, c.overrun ? pill("over expected", "err") : null));
    } else el.append(h("div", null, `Unloaded ${hm(c.since_min)} ago`));
    for (const t of c.times || []) {
      if (!t.driver_ts) continue;
      el.append(h("div", { class: "muted", "data-testid": "driver-report" },
        `${stepLabel(t.step)}: staff ${t.staff_ts ? time(t.staff_ts, tz) : "—"} · driver ${time(t.driver_ts, tz)}`,
        t.gap_flag ? pill(`gap ${t.gap_min} min`, "err") : null));
    }
    if (c.next_step) {
      const run = facilityStep();
      const b = h("button", { class: "big", type: "button", "data-testid": "next-step" },
        stepLabel(c.next_step) + (c.next_step === "SEND_TO_DOCK" && c.booked_dock_code ? " " + c.booked_dock_code : ""));
      b.addEventListener("click", () => act(run, load, { shipment_id: c.shipment_id, step: c.next_step, facility_id: f.facility_id }));
      el.append(b);
    }
    const d = h("button", { class: "secondary", type: "button", "data-testid": "details" }, "Details");
    d.addEventListener("click", () => openDetail(c.shipment_id));
    el.append(h("p", null, d));
    return el;
  }

  async function openDetail(shipmentId, quiet) {
    try {
      const { card: c, docks } = await getGateCard(shipmentId, f.facility_id);
      openCard = shipmentId;
      renderDetail(c, docks || []);
    } catch (err) { if (!quiet) flashError(err); else { openCard = null; clear(detail); } }
  }

  function renderDetail(c, docks) {
    const close = h("button", { class: "secondary", type: "button" }, "Close");
    close.addEventListener("click", () => { openCard = null; clear(detail); });
    const el = h("div", { class: "card", id: "card-detail", "data-shipment": c.shipment_id, "data-testid": "card-detail" },
      h("h2", { class: "detail-title" }, h("span", { class: "plate" }, c.truck_registration || "—"), ` · ${c.shipment_id} `, close),
      h("dl", { class: "kv" }, h("dt", null, "Order"), h("dd", null, c.order_reference || "—"),
        h("dt", null, "Driver"), h("dd", null, c.driver_name || "—"),
        h("dt", null, "Booking"), h("dd", null, c.booked_dock_code
          ? `${c.booked_dock_code} · ${time(c.window_start, tz)}–${time(c.window_end, tz)} (${c.claim_status})` : "none found")));

    const rows = (c.times || []).map((t) => h("tr", null, h("td", null, stepLabel(t.step)),
      h("td", null, t.staff_ts ? time(t.staff_ts, tz) : "—",
        t.staff_by ? [h("br"), h("small", { class: "muted" }, `${t.staff_source} · user ${t.staff_by}`), t.is_late_entry ? [" ", pill("late entry", "warn")] : null] : null),
      h("td", null, t.driver_ts ? time(t.driver_ts, tz) : "—", t.driver_dock_code ? h("small", { class: "muted" }, ` dock ${t.driver_dock_code}`) : null),
      h("td", null, t.gap_min !== null && t.gap_min !== undefined ? [`${t.gap_min} min `, t.gap_flag ? pill("flag", "err") : null] : "—")));
    if (!rows.length) rows.push(h("tr", null, field("td", { class: "muted" }, { colspan: 4 }, "No steps recorded yet.")));
    el.append(h("h2", null, "Staff and driver times"),
      h("p", { class: "muted" }, "Driver reports sit beside the official staff time; they never move a stage."),
      h("table", null, h("thead", null, h("tr", null, ...["Step", "Staff (official)", "Driver reported", "Gap"].map((x) => h("th", null, x)))), h("tbody", null, ...rows)));

    el.append(h("h2", null, "History"));
    for (const x of c.history || []) {
      el.append(h("div", null, `${time(x.event_ts, tz)} · ${stepLabel(x.step)} · ${x.source} (user ${x.recorded_by})${x.late_reason ? " · late: " + x.late_reason : ""}`));
    }
    if (!(c.history || []).length) el.append(h("p", { class: "muted" }, "Nothing yet."));

    if (c.undo_available) {
      const run = undoStep();
      const b = h("button", { class: "danger", type: "button", "data-testid": "undo" }, `Undo last step (${stepLabel(c.last_step)})`);
      b.addEventListener("click", () => act(run, load, { shipment_id: c.shipment_id }));
      el.append(b);
    }
    if (c.next_step) {
      const base = { shipment_id: c.shipment_id, step: c.next_step, facility_id: f.facility_id };
      const lateRun = facilityStep();
      const when = field("input", { type: "datetime-local", name: "event_local", required: true }, {});
      const why = field("input", { name: "late_reason", required: true }, { maxlength: 200 });
      const lf = h("form", { class: "filters", "data-testid": "late-form" }, h("label", null, "Time it happened", when),
        h("label", null, "Reason (required)", why), h("button", { type: "submit", "data-testid": "late-submit" }, "Record late entry"));
      lf.addEventListener("submit", (ev) => { ev.preventDefault(); act(lateRun, load, { ...base, event_local: when.value, late_reason: why.value.trim() }); });
      el.append(h("h2", null, `Happened earlier? (${stepLabel(c.next_step)})`), lf);
      if (["SEND_TO_DOCK", "DOCK_IN"].includes(c.next_step)) {
        const dockRun = facilityStep();
        const dock = h("select", { name: "dock_id" }, ...docks.map((d) => h("option", { value: d.dock_id }, d.dock_code)));
        const dr = field("input", { name: "dock_reason", required: true }, { maxlength: 200 });
        const df = h("form", { class: "filters", "data-testid": "dock-form" }, h("label", null, "Dock", dock), h("label", null, "Reason (required)", dr),
          h("button", { type: "submit" }, `${stepLabel(c.next_step)} at this dock`));
        df.addEventListener("submit", (ev) => { ev.preventDefault(); act(dockRun, load, { ...base, dock_id: dock.value, dock_reason: dr.value.trim() }); });
        el.append(h("h2", null, "Different dock"), df, h("p", { class: "muted" }, "If another booking is using that dock now, ops is alerted."));
      }
    }
    if (c.uncarded) el.append(h("p", { class: "muted" }, "No booking here today: tapping Gate in records an unexpected truck and alerts ops."));
    clear(detail, el);
  }

  load();
  startPolling(load, board);
}
