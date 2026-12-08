// Approval and booking queue (OPS, OPS_LEAD): confirm, reject, assign another dock / slot, reroute, book first slot.
import { h, clear, field, pill, priorityPill, boot, state, tzOf, time, dateTime, runText, hm, act, flashError, startPolling,
  queryParam, setQuery, facilityFilter } from "./core.js";
import { getApprovalQueue, getBookFirstOptions, getRequestAlternatives, confirmBooking, rejectBooking, assignDock, rerouteBooking, bookInitial } from "./api.js";
import { suggestPanel } from "./suggest.js";

const main = await boot({ key: "approvals", roles: ["OPS", "OPS_LEAD"] });
if (main) run();

function run() {
  const f = { facility_id: queryParam("facility_id") };
  const panel = h("div", { id: "approvals", "data-testid": "approvals" });
  const filters = h("div", { class: "filters" }, facilityFilter(f.facility_id, (v) => { f.facility_id = v; setQuery(f); load(); }, { all: "All" }));
  main.append(h("h1", null, "Approval and booking queue"), filters, panel);

  async function load() {
    try { render(await getApprovalQueue(f)); } catch (err) { flashError(err); }
  }

  const slotText = (o, tz) => `${o.dock_code} · ${runText(o, tz)}` + (o.warnings || []).map((w) => ` ⚠ ${w}`).join("");

  // Fetch the slot options once, the first time `details` is opened; `into` shows a short loading note meanwhile.
  function lazyOptions(details, into, fetchList, paint) {
    let started = false;
    details.addEventListener("toggle", async () => {
      if (!details.open || started) return;
      started = true;
      const note = h("p", { class: "muted" }, "Finding free slots…");
      into.append(note);
      try {
        const res = await fetchList();
        note.remove();
        paint((res && res.options) || []);
      } catch (err) {
        note.remove();
        started = false;
        flashError(err);
      }
    });
  }

  function requestCard(r) {
    const tz = tzOf(r.facility_id);
    const card = h("div", { class: "card item kind-requested" + (r.overdue ? " flag" : ""), "data-claim": r.claim_id, "data-testid": "request-card" },
      h("div", { class: "item-head" }, h("b", { class: "sid" }, r.shipment_id), " ", h("span", { class: "muted" }, `${r.order_reference || ""} · ${r.customer_name || ""}`), " ",
        priorityPill(r.priority_code), r.overdue ? pill("overdue " + hm(r.waiting_min), "err") : pill("waiting " + hm(r.waiting_min), "cyan")),
      h("div", { class: "item-line" }, `Asked for ${r.dock_code} · ${dateTime(r.window_start, tz)} · ${runText(r, tz)}`));

    const confirm = confirmBooking(r.claim_id);
    const confirmBtn = h("button", { type: "button", "data-testid": "confirm" }, "Confirm");
    confirmBtn.addEventListener("click", () => act(confirm, load));
    const reject = rejectBooking(r.claim_id);
    const reason = field("input", { name: "reason", required: true }, { placeholder: "Reason (required)", maxlength: 200 });
    const rejectForm = h("form", { class: "inline" }, reason, h("button", { class: "danger", type: "submit", "data-testid": "reject" }, "Reject"));
    rejectForm.addEventListener("submit", (ev) => { ev.preventDefault(); act(reject, load, { reason: reason.value.trim() }); });
    card.append(h("div", { class: "actions item-actions" }, confirmBtn, rejectForm));

    const more = h("details", { "data-keep": "1" }, h("summary", null, "Assign another dock / slot"));
    const assign = assignDock(r.claim_id);
    const alts = h("div", { "data-testid": "assign-options" });
    more.append(alts);
    lazyOptions(more, alts, () => getRequestAlternatives(r.claim_id), (list) => {
      for (const a of list) {
        const b = h("button", { class: "secondary", type: "button", "data-testid": "assign-option" }, slotText(a, tz));
        b.addEventListener("click", () => act(assign, load, { slot: a.start_slot_id, reason: "Chosen by ops from ranked options" }));
        b.classList.add("opt-chip");
        alts.append(h("div", null, b));
      }
      if (!list.length) alts.append(h("p", { class: "muted" }, "No other free feasible slot right now."));
    });
    const reroute = rerouteBooking(r.claim_id);
    const slot = field("input", { name: "target_start_slot_id", required: true }, { placeholder: "Slot id at another facility" });
    const rReason = field("input", { name: "reason", required: true }, { placeholder: "Reason", maxlength: 200 });
    const rForm = h("form", { class: "inline" }, slot, rReason, h("button", { class: "secondary", type: "submit" }, "Reroute facility"));
    rForm.addEventListener("submit", (ev) => { ev.preventDefault(); act(reroute, load, { slot: slot.value.trim(), reason: rReason.value.trim() }); });
    more.append(rForm);
    card.append(more);
    return card;
  }

  function bookFirstCard(o) {
    const tz = tzOf(o.facility_id);
    const run = bookInitial(o.shipment_id);
    const card = h("div", { class: "card item kind-needed" + (o.overdue ? " flag" : ""), "data-shipment": o.shipment_id, "data-testid": "book-first-card" },
      h("div", { class: "item-head" }, h("b", { class: "sid" }, o.shipment_id), " ",
        h("span", { class: "muted" }, `${o.order_reference || ""} · ${o.customer_name || ""} · ${o.driver_name || "no driver"} · ${o.truck_registration || "no truck"}`), " ",
        priorityPill(o.priority_code), o.priority_defaulted ? pill("priority defaulted", "warn") : null,
        pill("waiting " + hm(o.waiting_min), o.overdue ? "err" : "")),
      h("div", { class: "eyebrow" }, "Book the first slot:"));
    const chips = h("div", { class: "opt-chips" });
    const opts = h("details", { "data-keep": "1", "data-testid": "book-options" }, h("summary", null, "Show options"), chips);
    lazyOptions(opts, chips, () => getBookFirstOptions(o.shipment_id), (list) => {
      for (const opt of list) {
        const b = h("button", { type: "button", class: "opt-chip", "data-testid": "book-option" }, slotText(opt, tz));
        b.addEventListener("click", () => act(run, load, { slot: opt.start_slot_id }));
        chips.append(b);
      }
      if (!list.length) chips.append(h("span", { class: "muted" }, "No free feasible slot. See the dock timeline for priority moves."));
    });
    card.append(opts);
    card.append(suggestPanel(o.shipment_id, { facilityId: o.facility_id, onBooked: load }));
    return card;
  }

  function render(q) {
    const reqs = q.requests || [];
    const first = q.book_first || [];
    clear(panel,
      h("h2", null, `Booking requests to decide (${reqs.length})`),
      ...(reqs.length ? reqs.map(requestCard) : [h("p", { class: "muted" }, "No pending booking requests.")]),
      h("h2", null, `Valid orders without a booking (${first.length})`),
      ...(first.length ? first.map(bookFirstCard) : [h("p", { class: "muted" }, "Every valid order has a booking.")]));
  }

  load();
  startPolling(load, panel);
}
