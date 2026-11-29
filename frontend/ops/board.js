// Orders and pickups board (OPS, OPS_LEAD, STAFF). Replaces /board, /board/rows, /board/pickup.
import { h, clear, field, pill, priorityPill, select, label, boot, state, tzOf, time, dateTime, runText, act, startPolling,
  queryParam, setQuery, enc, ensureId, flashError, showFlash } from "./core.js";
import { getBoard, markPickup } from "./api.js";
import { secretsDetails } from "./secret-field.js";
import { deleteShipmentControl } from "./delete-shipment.js";

const main = await boot({ key: "board", roles: ["OPS", "OPS_LEAD", "STAFF"] });
if (main) run();

function run() {
  const isStaff = state.me.role === "STAFF";
  const isLead = ["OPS", "OPS_LEAD"].includes(state.me.role);  // may delete (the ops team); STAFF may not
  const f = { facility_id: queryParam("facility_id"), status: queryParam("status"), alert: queryParam("alert") };
  const rows = h("div", { id: "board-rows", "data-testid": "board-rows" });
  const enums = state.cfg.enums || {};

  const form = h("form", { class: "filters" });
  const fac = select("facility_id", state.facilities.map((x) => [x.facility_id, x.facility_name]), f.facility_id, { all: "All" });
  const status = select("status", enums.board_statuses || [], f.status, { all: "Any" });
  const alert = select("alert", (enums.board_alerts || []).map((a) => [a, label(a)]), f.alert, { all: "Any" });
  if (!isStaff) form.append(h("label", null, "Facility", fac));
  form.append(h("label", null, "Status", status), h("label", null, "Alert", alert), h("button", { type: "submit" }, "Filter"));
  form.addEventListener("submit", (ev) => {
    ev.preventDefault();
    Object.assign(f, { facility_id: isStaff ? "" : fac.value, status: status.value, alert: alert.value });
    setQuery(f);
    load();
  });
  main.append(h("h1", null, "Orders and pickups"), form, rows);

  async function load() {
    try {
      render(await getBoard(f));
    } catch (err) {
      flashError(err);
    }
  }

  function render(list) {
    const body = h("tbody");
    for (const r of list) body.append(row(r));
    if (!list.length) body.append(h("tr", null, field("td", { class: "muted" }, { colspan: isLead ? 9 : 8 }, "No orders match.")));
    clear(rows, h("div", { class: "scroll" }, h("table", { class: "board" },
      h("thead", null, h("tr", null, ...["Order", "Check", "Driver · truck", "Pickup", "ETA", "Booking", "Alerts", "Stage", ...(isLead ? ["Actions"] : [])].map((t) => h("th", null, t)))),
      body)));
  }

  function trackingLine(r) {
    if (r.tracking_id) {
      const copy = h("button", { type: "button", class: "secondary", "data-testid": "row-tracking-copy" }, "Copy");
      copy.addEventListener("click", async () => {
        try { await navigator.clipboard.writeText(r.tracking_id); copy.textContent = "Copied"; } catch { copy.textContent = "Copy failed"; }
        setTimeout(() => { copy.textContent = "Copy"; }, 1500);
      });
      return h("span", null, "Tracking ", h("code", { "data-testid": "row-tracking-id" }, r.tracking_id), " ", copy);
    }
    return h("span", { class: "muted", "data-testid": "row-tracking-none" }, r.tracking_legacy ? "Tracking id: issued (not viewable)" : "Tracking id: none");
  }

  function row(r) {
    const tz = tzOf(r.facility_id);
    const check = r.check || {};
    const id = ensureId(r.shipment_id);
    const idCell = !isStaff && id ? h("a", { href: "/app/ops/shipment.html?id=" + enc(id) }, r.shipment_id) : r.shipment_id;
    const first = h("td", null, h("b", null, idCell), h("br"),
      h("span", { class: "muted" }, `${r.order_reference || ""} · ${r.customer_name || ""}`), h("br"),
      priorityPill(r.priority_code), check.priority_defaulted ? pill("priority defaulted", "warn") : null);
    if (!isStaff) first.append(h("br"), trackingLine(r));
    if (!isStaff && id) first.append(secretsDetails(id, tz));  // handover code + tracking id, read when opened
    const checkCell = h("td", null);
    if (check.result === "VALID") checkCell.append(pill("valid", "ok"));
    else {
      checkCell.append(pill((check.result || "unchecked").toLowerCase(), "err"));
      for (const c of check.reasons || []) checkCell.append(h("br"), h("small", null, c));
    }
    const pk = r.pickup || {};
    const pickup = h("td", null, `planned ${dateTime(pk.planned_ts, tz)}`, h("br"));
    if (pk.actual_ts) pickup.append(`actual ${dateTime(pk.actual_ts, tz)} `, pill(pk.source || "seed"));
    else if (!isStaff && ["PLANNED", "ASSIGNED"].includes(r.stage) && check.result === "VALID") pickup.append(pickupForm(r));
    else pickup.append(h("span", { class: "muted" }, "not picked up"));
    const eta = r.eta
      ? h("td", null, time(r.eta.point, tz) + " ", pill(r.eta.confidence), h("br"), h("small", { class: "muted" }, r.eta.source))
      : h("td", null, "—");
    const bk = r.booking;
    const booking = h("td", null, pill(r.booking_status || "NOT_BOOKED", r.booking_status === "CONFIRMED" ? "ok" : ""));
    if (bk) booking.append(h("br"), `${bk.dock_code} · ${dateTime(bk.window_start, tz)} · ${runText(bk, tz)}`);
    const alerts = h("td", null);
    for (const a of r.alerts || []) alerts.append(pill(label(a),
      ["BOOKING_UNFIT", "NOT_AT_GATE", "PICKUP_OVERDUE", "UNLOAD_OVERRUN", "GATE_OUT_MISSING"].includes(a) ? "err" : "warn"));
    if (!(r.alerts || []).length) alerts.append(h("span", { class: "muted" }, "none"));
    const tr = h("tr", { "data-shipment": r.shipment_id, "data-testid": "board-row" }, first, checkCell,
      h("td", null, r.driver_name || "—", h("br"), h("span", { class: "muted" }, r.truck_registration || "—")),
      pickup, eta, booking, alerts, h("td", null, r.stage || "—"));
    if (isLead) {
      let ctl = null;
      if (id) {
        ctl = deleteShipmentControl(id, { label: "Delete", onDeleted: () => {
          showFlash(true, `Shipment ${id} deleted.`);
          load();
        } });
        ctl.setAtFacility(["AT_GATE", "WAITING", "IN_DOCK"].includes(r.stage));
      }
      const delivery = id ? h("a", { href: "/app/ops/shipment.html?id=" + enc(id) + "#delivery", class: "secondary", "data-testid": "row-delivery", title: "Record delivery done or truck left" }, "Delivery…") : null;
      tr.append(h("td", { "data-testid": "row-actions", class: "actions-cell" }, delivery, ctl));
    }
    return tr;
  }

  function pickupForm(r) {
    const run = markPickup(r.shipment_id);
    const when = field("input", { type: "datetime-local", name: "departure_local", required: true }, { "aria-label": "Departure time (facility local)" });
    const ref = field("input", { name: "reported_order_reference" }, { placeholder: "Order id reported (optional)", maxlength: 64 });
    const form = h("form", { class: "inline" }, when, ref, h("button", { type: "submit", "data-testid": "mark-pickup" }, "Mark picked up"));
    form.addEventListener("submit", (ev) => {
      ev.preventDefault();
      const extra = { departure_local: when.value };
      if (ref.value.trim()) extra.reported_order_reference = ref.value.trim();
      act(run, load, extra);
    });
    return h("details", { "data-keep": "1" }, h("summary", null, "Mark pickup"), form);
  }

  load();
  startPolling(load, rows);
}
