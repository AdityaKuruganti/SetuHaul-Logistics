// "Suggest best slot" + "Choose slots manually" (ops). Suggesting reserves nothing; the Book button is ops's explicit
// confirmation (book_initial with an idempotency key). All capacity rules are decided by the api, never here.
import { ApiError } from "/app/shared/api.js";
import { h, clear, runText, dateTime, time, tzOf, showFlash, messageText, flashError } from "./core.js";
import { bookInitial, assignDock, getShipmentView, getSlotSuggestions, getSlotPicker } from "./api.js";

const REASON_TEXT = {
  DRIVER_DAILY_SLOTS_EXCEEDED: "This driver would be over the daily slot limit across all their bookings that day.",
  RUN_EXCEEDS_MAX_SLOTS: "The load needs more consecutive slots than the maximum run allows.",
  UNLOAD_EXCEEDS_SLOT: "The window is shorter than the unload plus turnover buffer needs.",
  RUN_NOT_CONTIGUOUS: "Not enough consecutive free slots on one dock from that start.",
  RUN_TOO_SHORT: "The dock has too few consecutive slots from that start.",
  SLOT_NOT_FREE: "A slot in that window is already taken.",
  NO_FREE_SLOT: "Feasible windows exist but every one is already booked or held.",
  NO_SLOTS_IN_HORIZON: "There are no slots in the search horizon.",
  NO_FEASIBLE_WINDOW: "No window passes the dock rules.",
  ETA_TOO_LATE: "The truck's latest ETA is after the window.",
  OUTSIDE_OPERATING_HOURS: "The window is outside the facility's operating hours.",
  DOCK_TYPE_MISMATCH: "The dock type does not match the load.",
  REEFER_REQUIRED: "The load needs a refrigerated dock.",
  HEAVY_DOCK_REQUIRED: "The load needs a heavy-duty dock.",
  OVERWEIGHT_FOR_DOCK: "The load is too heavy for this dock.",
  SLOT_NOT_OPEN: "A slot in that window is not open.",
  SLOT_IN_PAST: "The window is in the past.",
  LOAD_DETAILS_MISSING: "Load details (weight, unload time) are missing.",
  ORDER_INVALID: "The order failed its checks.",
};
export const reasonText = (code) => (REASON_TEXT[code] ? `${REASON_TEXT[code]} (${code})` : code);

const localDay = (iso, tz) => {
  try { return new Intl.DateTimeFormat("en-CA", { timeZone: tz }).format(new Date(iso)); } catch { return String(iso).slice(0, 10); }
};

/** "Booked: DOCK-1, 10:30–11:45 · 5 slots (5×15 min). Confirmed by ops." (the run text comes from the api result). */
export const bookedText = (res, tz, verb = "Booked") =>
  `${verb}: ${res.dock_code || "dock"}, ${runText(res, tz)}. Confirmed by ops.`;

/** The control for one shipment: a Suggest button, the ranked list and the manual picker. `onBooked` runs after a
 *  booking. With `claimId` (Modify) a pick swaps the existing booking through the ops reassign path (the old run is
 *  freed only if the new run is secured, one locked transaction) and the list opens at once. */
export function suggestPanel(shipmentId, { facilityId, onBooked, claimId, onCancel } = {}) {
  const root = h("div", { class: "suggest", "data-testid": "suggest-panel" });
  const out = h("div", { "data-testid": "suggest-out" });
  const btn = h("button", { type: "button", class: "primary", "data-testid": "suggest-btn" }, "Suggest best slot");
  root.append(btn, out);
  root.button = btn;  // a caller may move the button elsewhere (shipment page: into the Booking row); results stay in `root`
  const book = claimId ? assignDock(claimId) : bookInitial(shipmentId);

  async function doBook(extra, refresh) {
    try {
      const res = await book(claimId ? { ...extra, reason: "Modified by ops from the shipment page" } : extra);
      if (res === null) return;
      let said = messageText(res.outcome, "Booked.");
      try {  // the command answer carries no window: read the booking it created
        const v = await getShipmentView(shipmentId);
        if (v.booking) said = bookedText(v.booking, v.ship.timezone || tzOf(v.booking.facility_id || facilityId), claimId ? "Booking changed" : "Booked");
      } catch { /* the plain outcome sentence stands */ }
      showFlash(true, said);
      clear(out);
      if (onBooked) await onBooked(res);
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        showFlash(false, "That slot was just taken. The list is refreshed.", { detail: (err.reasons || []).join("; ") || undefined });
        await refresh();
      } else if (err instanceof ApiError && err.status === 422 && (err.reasons || []).length) {
        showFlash(false, "That choice is not allowed.", { detail: err.reasons.map(reasonText).join(" ") });
      } else flashError(err);
    }
  }

  async function show() {
    let s;
    try { s = await getSlotSuggestions(shipmentId, 5); } catch (err) { flashError(err); return; }
    const tz = tzOf((s.options[0] && s.options[0].facility_id) || facilityId);
    const box = h("details", { class: "card suggest-list", open: true, "data-keep": "1", "data-testid": "suggest-list" },
      h("summary", null, s.feasible ? `Suggested slots (${s.options.length})` : "No feasible slot"));
    if (!s.feasible) {
      box.append(h("p", { class: "muted", "data-testid": "suggest-none" }, "No feasible slot right now."),
        h("ul", { "data-testid": "suggest-reasons" }, ...(s.reasons || []).map((r) => h("li", null, reasonText(r)))));
    }
    for (const o of s.options) {
      const row = h("div", { class: "card opt-card" + (o.rank === 1 ? " best" : ""), "data-testid": "suggest-option", "data-slot": o.start_slot_id },
        h("div", null, o.rank === 1 ? h("span", { class: "pill ok", "data-testid": "best-badge" }, "Best") : null, " ",
          h("b", { class: "mono" }, `${o.dock_code} · ${dateTime(o.window_start, tz)}`), " ", h("span", { class: "mono" }, runText(o, tz))),
        h("div", { class: "muted" }, `${o.slack_min} min slack · ` + (o.reasons || []).join(", ")
          + ((o.warnings || []).length ? ` · warnings: ${o.warnings.join(", ")}` : "")));
      const b = h("button", { type: "button", "data-testid": "book-suggested" }, "Book this slot");
      b.addEventListener("click", () => doBook({ slot: o.start_slot_id }, show));
      row.append(b);
      box.append(row);
    }
    box.append(manualPanel(shipmentId, doBook, show));
    if (onCancel) {
      const back = h("button", { type: "button", class: "secondary", "data-testid": "modify-close" }, "Keep the current booking");
      back.addEventListener("click", onCancel);
      box.append(back);
    }
    clear(out, box);
  }
  btn.addEventListener("click", show);
  if (claimId) { btn.hidden = true; show(); }
  return root;
}

function manualPanel(shipmentId, doBook, refresh) {
  const wrap = h("details", { "data-testid": "manual-panel", "data-keep": "1" }, h("summary", null, "Choose slots manually"));
  const dock = h("select", { "data-testid": "manual-dock" });
  const date = h("input", { type: "date", "data-testid": "manual-date" });
  const start = h("select", { "data-testid": "manual-start" });
  const count = h("input", { type: "number", min: 1, step: 1, "data-testid": "manual-count" });
  const preview = h("p", { "data-testid": "manual-preview", class: "muted" }, "Open to load the free slots.");
  const go = h("button", { type: "button", "data-testid": "manual-book", disabled: true }, "Book these slots");
  let pick = null;
  let tz;
  let countTouched = false;

  const docks = () => (pick ? pick.docks.find((d) => d.dock_id === dock.value) : null);
  const dayStarts = () => ((docks() && docks().slots) || []).filter((s) => localDay(s.start, tz) === date.value);

  /** Consecutive free slots from the chosen start (UI hint only: the api enforces every rule). */
  function run(n) {
    const slots = (docks() && docks().slots) || [];
    let i = slots.findIndex((s) => s.slot_id === start.value);
    if (i < 0) return [];
    const out = [slots[i]];
    while (out.length < n && slots[i + 1] && slots[i + 1].start === slots[i].end) { out.push(slots[i + 1]); i += 1; }
    return out;
  }
  function minCount() {
    const need = pick.required_min;
    if (need === null || need === undefined) return 1;
    const slots = run(pick.max_run_slots);
    let total = 0;
    for (let k = 0; k < slots.length; k += 1) {
      total += (new Date(slots[k].end) - new Date(slots[k].start)) / 60000;
      if (total >= need) return k + 1;
    }
    return null;
  }
  function update() {
    const min = start.value ? minCount() : null;
    if (!countTouched && min) count.value = min;
    const n = Number(count.value) || 0;
    const r = start.value ? run(n) : [];
    if (pick) count.max = pick.max_run_slots;
    if (!start.value) { preview.textContent = "No free slot on this dock and day."; go.disabled = true; return; }
    if (n < 1 || r.length < n) {
      preview.textContent = `Only ${r.length} consecutive free slot${r.length === 1 ? "" : "s"} from ${time(r[0] && r[0].start, tz)}.`;
      go.disabled = true;
      return;
    }
    const mins = Math.round((new Date(r[n - 1].end) - new Date(r[0].start)) / 60000);
    let note = "";
    if (min && n < min) note = ` Shorter than the ${min} slots this load needs: the api will refuse it.`;
    if (pick && n > pick.max_run_slots) note = ` More than the maximum of ${pick.max_run_slots} slots: the api will refuse it.`;
    preview.textContent = `${time(r[0].start, tz)}–${time(r[n - 1].end, tz)} · ${n} slot${n > 1 ? "s" : ""} (${mins} min).${note}`;
    go.disabled = false;
  }
  function fillStarts() {
    clear(start);
    for (const s of dayStarts()) start.append(h("option", { value: s.slot_id }, time(s.start, tz)));
    countTouched = false;
    update();
  }
  async function load(day) {
    try { pick = await getSlotPicker(shipmentId, day); } catch (err) { flashError(err); return; }
    tz = pick.timezone;
    if (!date.value) date.value = pick.day;
    if (!dock.options.length) for (const d of pick.docks) dock.append(h("option", { value: d.dock_id }, `${d.dock_code} (${d.dock_type})`));
    fillStarts();
  }
  wrap.addEventListener("toggle", () => { if (wrap.open && !pick) load(); });
  dock.addEventListener("change", fillStarts);
  date.addEventListener("change", () => load(date.value));
  start.addEventListener("change", () => { countTouched = false; update(); });
  count.addEventListener("input", () => { countTouched = true; update(); });
  go.addEventListener("click", () => doBook({ slot: start.value, slot_count: Number(count.value) }, async () => { await load(date.value); await refresh(); }));
  wrap.append(h("div", { class: "inline" }, h("label", null, "Dock ", dock), h("label", null, "Date ", date),
    h("label", null, "Start ", start), h("label", null, "Slots ", count)), preview, go);
  return wrap;
}
