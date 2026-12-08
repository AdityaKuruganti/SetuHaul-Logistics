// Data access for the ops console: plain async functions over /api/v1 (views never build URLs themselves).
// Commands are built with core.command() so each form render holds its own idempotency key.
import { apiGet } from "/app/shared/api.js";
import { command, enc } from "./core.js";

const qs = (params) => {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params || {})) if (v !== undefined && v !== null && v !== "") q.set(k, v);
  const s = q.toString();
  return s ? "?" + s : "";
};
const B = "/api/v1/ops";

// ----- reads
export const getBoard = (p) => apiGet(`${B}/board${qs(p)}`);
export const getApprovalQueue = (p) => apiGet(`${B}/approval-queue${qs(p)}`);
// Slot searches are costly: the queue lists items only; options/alternatives are fetched per item, when a card is opened.
export const getBookFirstOptions = (shipmentId) => apiGet(`${B}/approval-queue/orders/${enc(shipmentId)}/options`);
export const getRequestAlternatives = (claimId) => apiGet(`${B}/approval-queue/requests/${enc(claimId)}/alternatives`);
export const getShipmentView =(id) => apiGet(`${B}/views/shipment/${enc(id)}`);
export const getTimeline = (p) => apiGet(`${B}/timeline${qs(p)}`);
export const getGate = (facilityId) => apiGet(`${B}/facility/${enc(facilityId)}/gate`);
export const findTruck = (q, facilityId) => apiGet(`${B}/facility/find${qs({ q, facility_id: facilityId })}`);
export const getGateCard = (shipmentId, facilityId) =>
  apiGet(`${B}/views/gate-card/${enc(shipmentId)}${qs({ facility_id: facilityId })}`);
export const getEscalationView = (p) => apiGet(`${B}/views/escalations${qs(p)}`);

// ----- commands (each returns a runner: run(extra) -> api result)
export const markPickup = (shipmentId) => command(`${B}/pickups`, (x) => ({ shipment_id: shipmentId, ...x }));
export const confirmBooking = (claimId) => command(`${B}/bookings/${enc(claimId)}/confirm`, {});
export const rejectBooking = (claimId) => command(`${B}/bookings/${enc(claimId)}/reject`, (x) => ({ reason: x.reason }));
export const assignDock = (claimId) =>
  command(`${B}/bookings/${enc(claimId)}/assign-dock`, (x) => ({ reason: x.reason, target_start_slot_id: x.slot, ...(x.slot_count ? { slot_count: x.slot_count } : {}) }));
export const cancelBooking = (claimId) => command(`${B}/bookings/${enc(claimId)}/cancel`, (x) => ({ reason: x.reason }));
export const rerouteBooking = (claimId) =>
  command(`${B}/bookings/${enc(claimId)}/reroute`, (x) => ({ reason: x.reason, target_start_slot_id: x.slot }));
export const bookInitial = (shipmentId) =>
  command(`${B}/bookings/book-initial`, (x) => ({ shipment_id: shipmentId, start_slot_id: x.slot, ...(x.slot_count ? { slot_count: x.slot_count } : {}) }));
export const getSlotSuggestions = (id, limit = 5) => apiGet(`${B}/shipments/${enc(id)}/slot-suggestions${qs({ limit })}`);
export const getSlotPicker = (id, day) => apiGet(`${B}/shipments/${enc(id)}/slot-picker${qs({ day })}`);
export const handoverCode = (shipmentId) => command(`${B}/shipments/${enc(shipmentId)}/handover-code`, {});
export const trackingId = (shipmentId) => command(`${B}/shipments/${enc(shipmentId)}/tracking-id`, {});
export const readHandoverCode = (id) => apiGet(`${B}/shipments/${enc(id)}/handover-code`);
export const readTrackingId = (id) => apiGet(`${B}/shipments/${enc(id)}/tracking-id`);
export const regenerateHandoverCode = (id) => command(`${B}/shipments/${enc(id)}/handover-code/regenerate`, (x) => ({ reason: x.reason }));
export const deleteShipment = (id) =>
  command(`${B}/shipments/${enc(id)}/delete`, (x) => ({ reason: x.reason, confirm_shipment_id: x.confirm }));
export const reschedule = () => command(`${B}/priority/reschedule`, (x) => x);
export const facilityStep = () => command(`${B}/facility/steps`, (x) => x);
export const undoStep = () => command(`${B}/facility/steps/undo`, (x) => x);
export const unexpectedTruck = () => command(`${B}/facility/unexpected-truck`, (x) => x);
export const takeEscalation = (id) => command(`${B}/escalations/${enc(id)}/take`, {});
export const resolveEscalation = (id) => command(`${B}/escalations/${enc(id)}/resolve`, (x) => x);
export const takeoverThread = (id) => command(`${B}/threads/${enc(id)}/takeover`, {});
export const releaseThread = (id) => command(`${B}/threads/${enc(id)}/release`, {});
export const opsMessage = (id) => command(`${B}/threads/${enc(id)}/messages`, (x) => ({ message: x.message }));
export const getFacilityPanel = (shipmentId) => apiGet(`${B}/views/facility-panel/${enc(shipmentId)}`);
export const facilityCatchUp = () => command(`${B}/facility/steps/catch-up`, (x) => x);
