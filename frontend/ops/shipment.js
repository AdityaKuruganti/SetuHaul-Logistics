// Ops shipment page: header, handover code and customer tracking id (viewable by ops, with copy / generate / regenerate).
import { h, clear, pill, priorityPill, boot, state, dateTime, runText, flashError, queryParam, ensureId, showFlash } from "./core.js";
import { getShipmentView, cancelBooking } from "./api.js";
import { deleteShipmentControl } from "./delete-shipment.js";
import { secretField } from "./secret-field.js";
import { suggestPanel } from "./suggest.js";
import { facilityPanel } from "./facility-panel.js";

const main = await boot({ key: "board", roles: ["OPS", "OPS_LEAD"] });
if (main) run();

async function run() {
  const id = ensureId(queryParam("id"));
  if (!id) {
    main.append(h("p", { class: "muted" }, "No shipment selected."), h("a", { href: "/app/ops/board.html" }, "Back to the board"));
    return;
  }
  const holder = h("div");
  // Back: to the console page we came from, with its filters (core.js records it per tab); else the board.
  const prev = state.prevPage || "";
  const backTo = /^\/app\/ops\/[a-z-]+\.html(\?[^#]*)?$/.test(prev) && !prev.startsWith("/app/ops/shipment.html")
    ? prev : "/app/ops/board.html";
  const back = h("a", { href: backTo, class: "btn secondary back-btn", "data-testid": "back-btn" }, "← Back");
  main.append(back, h("h1", { class: "hero-title" }, `Shipment ${id}`), holder, h("p", null, h("a", { href: "/app/ops/board.html" }, "Back to the board")));

  let view = null;
  // Header line: filled from the tracking panel's own read (no extra audited request).
  const trackText = () => headerTrack;
  const headerTrack = h("span", null, "…");
  const setHeaderTrack = (cur) => {
    headerTrack.textContent = cur.active ? (cur.viewable ? cur.value : "issued (not viewable)") : "none";
    headerTrack.dataset.value = cur.viewable ? cur.value : "";
  };
  const deliveryPanel = facilityPanel(id, { onChange: load });
  let scrolled = false;
  const scrollToDelivery = () => {
    if (scrolled || location.hash !== "#delivery") return;
    scrolled = true;
    deliveryPanel.scrollIntoView({ block: "start" });
  };
  let codePanel = null;
  let trackPanel = null;
  let suggest = null;
  let modifying = false;
  const bookingActions = h("div", { "data-testid": "booking-actions", style: { display: "inline-block", "margin-left": ".5rem" } });
  const suggestHost = h("div", { "data-testid": "suggest-host" });
  holder.after(suggestHost);

  async function load() {
    try { view = await getShipmentView(id); } catch (err) { flashError(err); return; }
    render();
  }

  function render() {
    const s = view.ship;
    const tz = s.timezone || undefined;
    // B17: the current code / tracking id are read on demand (secret-field.js); each widget refreshes itself.
    codePanel = codePanel || secretField("handover", id, { tz, registration: s.registration_number });
    trackPanel = trackPanel || secretField("tracking", id, { tz, onChange: load, onRead: setHeaderTrack });
    const expiry = view.tracking && view.tracking_expires_at ? [h("p", { class: "muted" }, `Tracking id expires ${dateTime(view.tracking_expires_at, tz)}.`)] : [];

    clear(holder,
      h("div", { class: "card hero" },
        h("div", { class: "hero-chips" }, pill(s.current_status || "—", "cyan"), priorityPill(s.priority_code),
          view.booking ? pill(view.booking.status, view.booking.status === "CONFIRMED" ? "ok" : "warn") : pill("no booking", "outline")),
        h("dl", { class: "kv" },
        h("dt", null, "Order"), h("dd", null, `${s.order_reference || "—"} · ${s.customer_name || "—"}`),
        h("dt", null, "Tracking id"), h("dd", { "data-testid": "header-tracking" }, trackText()),
        h("dt", null, "Status"), h("dd", null, s.current_status || "—"),
        h("dt", null, "Driver · truck"), h("dd", null, `${s.driver_name || "—"} · ${s.registration_number || "—"}`),
        h("dt", null, "Delivering to"), h("dd", null, s.facility_name || "—"),
        h("dt", null, "Booking"), h("dd", null,
          h("span", { "data-testid": "booking-window" },
            view.booking ? `${view.booking.dock_code} · ${dateTime(view.booking.window_start, tz)} · ${runText(view.booking, tz)} (${view.booking.status})` : ""),
          " ", bookingActions))),
      h("div", { class: "grid-2 panels" }, deliveryPanel, codePanel, trackPanel, ...expiry, ...[deleteCard = deleteCard || deletePanel()]));
    deliveryPanel.refresh().then(scrollToDelivery);
    deleteCard.control.setAtFacility(["AT_GATE", "WAITING", "IN_DOCK"].includes(s.current_status));
    // No booking: Suggest best slot (reserves nothing; Book is ops's confirmation). A CONFIRMED booking: Modify / Cancel.
    const b = view.booking;
    if (!b) {
      modifying = false;
      suggest = suggest || suggestPanel(id, { onBooked: load });
      // The button sits in the card beside "Booking"; the ranked list and manual picker open below the card.
      clear(bookingActions, suggest.button);
      if (!suggestHost.contains(suggest)) clear(suggestHost, suggest);
      return;
    }
    suggest = null;
    if (!modifying) clear(suggestHost);
    if (b.status === "CONFIRMED" && !modifying) clear(bookingActions, bookingButtons(b));
    else if (b.status !== "CONFIRMED") clear(bookingActions);
  }

  // OPS and OPS_LEAD: permanently remove this shipment and everything that belongs to it (shared control, delete-shipment.js).
  let deleteCard = null;
  function deletePanel() {
    const control = deleteShipmentControl(id, { onDeleted: () => {
      try { sessionStorage.setItem("ops_flash", `Shipment ${id} deleted. Its slots are free again.`); } catch { /* no storage */ }
      showFlash(true, `Shipment ${id} deleted.`);
      location.assign("/app/ops/board.html");
    } });
    const card = h("div", { class: "card", "data-testid": "delete-panel" }, h("h2", null, "Delete shipment"), control);
    card.control = control;
    return card;
  }

  function bookingButtons(b) {
    const modify = h("button", { type: "button", class: "secondary", "data-testid": "modify-booking" }, "Modify");
    modify.addEventListener("click", () => {
      modifying = true;
      clear(bookingActions);
      const done = () => { modifying = false; load(); };
      clear(suggestHost, suggestPanel(id, { facilityId: b.facility_id, claimId: b.claim_id, onBooked: done, onCancel: done }));
    });
    const cancel = h("button", { type: "button", class: "danger", "data-testid": "cancel-booking" }, "Cancel booking");
    const run = cancelBooking(b.claim_id);
    const reason = h("input", { name: "reason", required: true, maxlength: 500, placeholder: "Why? (required)", "aria-label": "Reason for cancelling the booking", "data-testid": "cancel-reason" });
    const sure = h("button", { type: "submit", class: "danger", "data-testid": "cancel-confirm" }, "Confirm: cancel this booking and free its slots");
    const keep = h("button", { type: "button", class: "secondary", "data-testid": "cancel-keep" }, "Keep booking");
    const form = h("form", { class: "inline", hidden: true, "data-testid": "cancel-form" }, reason, sure, keep);
    cancel.addEventListener("click", () => { form.hidden = false; cancel.hidden = true; reason.focus(); });
    keep.addEventListener("click", () => { form.hidden = true; cancel.hidden = false; reason.value = ""; });
    form.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const text = reason.value.trim();
      if (!text) { showFlash(false, "A written reason is required to cancel a booking."); return; }
      try {
        const res = await run({ reason: text });
        if (res === null) return;
        showFlash(true, "Booking cancelled. Its slots are free again.");
        await load();
      } catch (err) { flashError(err); }
    });
    return h("div", { class: "actions" }, modify, cancel, form);
  }

  await load();
}
