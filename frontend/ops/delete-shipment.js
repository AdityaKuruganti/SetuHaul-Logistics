// Shared "Delete shipment" control (OPS, OPS_LEAD): a button that opens an inline form. Typing the shipment id arms
// "Delete permanently". Used by the shipment page and the board so both behave identically.
import { h, flashError } from "./core.js";
import { deleteShipment } from "./api.js";

export function deleteShipmentControl(id, { onDeleted, label = "Delete shipment" } = {}) {
  let isOpen = false;
  const open = h("button", { type: "button", class: "danger", "data-testid": "delete-shipment" }, label);
  const reason = h("input", { name: "reason", required: true, maxlength: 500, placeholder: "Why? (required)", "aria-label": "Reason for deleting the shipment", "data-testid": "delete-reason" });
  const typed = h("input", { name: "confirm", autocomplete: "off", placeholder: id, "aria-label": "Type the shipment id to confirm", "data-testid": "delete-confirm-id" });
  const sure = h("button", { type: "submit", class: "danger", disabled: true, "data-testid": "delete-confirm" }, "Delete permanently");
  const keep = h("button", { type: "button", class: "secondary keep", "data-testid": "delete-keep" }, "Keep");
  // Says why "Delete permanently" is still disabled (a disabled button gives no feedback on its own).
  const hint = h("p", { class: "muted", "data-testid": "delete-hint" }, `Enter a reason and type ${id} to enable Delete permanently.`);
  const facilityWarn = h("p", { class: "error", hidden: true, "data-testid": "delete-at-facility-warning" },
    "The truck is currently at the facility. Deleting removes its gate and dock record too.");
  const form = h("form", { class: "delete-form", hidden: true, "data-testid": "delete-form" },
    h("p", { class: "muted" }, "This permanently removes the shipment, its booking, chat and tracking data. Audit history is kept. It cannot be undone."),
    facilityWarn,
    h("label", null, "Reason", reason), h("label", null, "Type the shipment id to confirm", typed),
    h("div", { class: "btn-row" }, sure, keep), hint);
  // Hidden marker: startPolling() skips a refresh while a `details[data-keep]` is open, so an open form is not wiped.
  const marker = h("details", { "data-keep": "1", hidden: true });
  const setOpen = (v) => { isOpen = v; form.hidden = !v; open.hidden = v; marker.open = v; };
  // Case and surrounding spaces don't matter ("shp1004 " matches SHP1004); the api gets the canonical id.
  const matches = () => typed.value.trim().toUpperCase() === String(id).toUpperCase();
  const arm = () => {
    const noReason = !reason.value.trim();
    sure.disabled = !matches() || noReason;
    hint.hidden = !sure.disabled;
    hint.textContent = noReason ? `Enter a reason${matches() ? "" : ` and type ${id}`} to enable Delete permanently.`
      : `Type ${id} to enable Delete permanently.`;
  };
  typed.addEventListener("input", arm);
  reason.addEventListener("input", arm);
  open.addEventListener("click", () => { setOpen(true); reason.focus(); });
  keep.addEventListener("click", () => { setOpen(false); reason.value = ""; typed.value = ""; arm(); });
  const run = deleteShipment(id);
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    if (sure.disabled) return;
    try {
      const res = await run({ reason: reason.value.trim(), confirm: id });
      if (res === null) return;
      if (onDeleted) onDeleted(id);
    } catch (err) {
      flashError(err);
    }
  });
  const wrap = h("div", { "data-testid": "delete-control" }, open, form, marker);
  wrap.isOpen = () => isOpen;
  wrap.setAtFacility = (v) => { facilityWarn.hidden = !v; };
  return wrap;
}
