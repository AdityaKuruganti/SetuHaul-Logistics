// Dock timeline (OPS, OPS_LEAD): per-dock slots and bookings for one facility day, BOOKING_UNFIT flags, priority proposals
// with the move form (a written reason when the api says one is needed).
import { h, clear, field, pill, cssName, boot, state, tzOf, time, runText, todayIn, act, flashError, startPolling,
  queryParam, setQuery, facilityFilter } from "./core.js";
import { getTimeline, reschedule } from "./api.js";

const main = await boot({ key: "timeline", roles: ["OPS", "OPS_LEAD"] });
if (main) run();

/** "SHP1013" -> "1013"; "SHP-W5839626-001" -> "001" (the full id stays in the title and for screen readers). */
const shortId = (id) => {
  const s = String(id || "");
  const last = s.split("-").pop();
  return /^SHP/i.test(last) ? last.replace(/^SHP/i, "") || s : last || s;
};

function run() {
  if (!state.facilities.length) { main.append(h("p", { class: "muted" }, "No facilities.")); return; }
  const f = { facility_id: queryParam("facility_id") || state.facilities[0].facility_id, day: queryParam("day") };
  if (!state.tz[f.facility_id]) f.facility_id = state.facilities[0].facility_id;
  if (!f.day) f.day = todayIn(tzOf(f.facility_id));
  const panel = h("div", { id: "timeline", "data-testid": "timeline" });
  const title = h("h1", null, "Dock timeline");
  const day = h("input", { type: "date", name: "day", value: f.day, "data-testid": "timeline-day" });
  const form = h("form", { class: "filters" },
    facilityFilter(f.facility_id, (v) => { f.facility_id = v; f.day = todayIn(tzOf(v)); day.value = f.day; setQuery(f); load(); }),
    h("label", null, "Day", day), h("button", { type: "submit" }, "Show"));
  form.addEventListener("submit", (ev) => { ev.preventDefault(); f.day = day.value; setQuery(f); load(); });
  main.append(title, form, panel);

  async function load() {
    try { render(await getTimeline(f)); } catch (err) { flashError(err); }
  }

  function render(tl) {
    const tz = tl.timezone || tzOf(tl.facility_id);
    const fac = state.facilities.find((x) => x.facility_id === tl.facility_id);
    clear(title, `Dock timeline · ${fac ? fac.facility_name : tl.facility_id}`);
    // Zoom to the hours that have slots (the facility's operating day), whole hours; the full day when there are none.
    const HOUR = 3600000;
    let t0 = new Date(tl.day_start).getTime();
    let tEnd = new Date(tl.day_end).getTime();
    const edges = [];
    for (const d of tl.docks || []) for (const x of [...(d.slots || []), ...(d.bars || [])]) edges.push(new Date(x.start).getTime(), new Date(x.end).getTime());
    const okEdges = edges.filter(Number.isFinite);
    if (okEdges.length) {
      const lo = Math.max(t0, Math.floor((Math.min(...okEdges) - t0) / HOUR) * HOUR + t0);
      const hi = Math.min(tEnd, Math.ceil((Math.max(...okEdges) - t0) / HOUR) * HOUR + t0);
      if (hi - lo >= 2 * HOUR) { t0 = lo; tEnd = hi; }
    }
    const span = tEnd - t0;
    const pos = (start, end) => {
      const l = Math.max(0, (new Date(start).getTime() - t0) / span * 100);
      const r = Math.min(100, (new Date(end).getTime() - t0) / span * 100);
      return { left: l + "%", width: Math.max(0.3, r - l) + "%" };
    };
    const unfit = new Set((tl.unfit_alerts || []).map((a) => a.shipment_id));

    const legend = h("p", { class: "legend", "aria-label": "Legend" },
      ...[["free", "free"], ["held", "held"], ["requested", "requested"], ["confirmed", "booked"], ["progress", "in progress"], ["done", "completed (unloaded)"], ["blocked", "blocked"]]
        .map(([c, t]) => h("span", { style: { "--lg": `var(--${c})` } }, t)),
      h("span", { style: { "--lg": "transparent", "border-color": "var(--rose)" } }, "booking no longer fits (BOOKING_UNFIT)"));
    const banner = (tl.unfit_alerts || []).length
      ? h("div", { class: "banner", role: "alert", "data-testid": "unfit-banner" },
        ...tl.unfit_alerts.map((a) => h("div", null, `⚠ ${a.shipment_id}: booking no longer fits the current rules (BOOKING_UNFIT)`)))
      : null;

    const hours = Math.round(span / HOUR);
    const ruler = h("div", { class: "ruler" });
    for (let i = 0; i <= hours; i += hours > 12 ? 2 : 1) {
      const sp = h("span", null, time(new Date(t0 + i * HOUR).toISOString(), tz));
      sp.style.left = (i / hours * 100) + "%";
      ruler.append(sp);
    }
    const docks = [];
    for (const d of tl.docks || []) {
      const trackEl = h("div", { class: "track" });
      for (const s of d.slots || []) {
        const p = pos(s.start, s.end);
        const el = h("div", { class: "slot " + cssName(s.state), title: `${s.slot_id} · ${s.state}${s.block_reason ? " · " + s.block_reason : ""}` });
        el.style.left = p.left; el.style.width = p.width;
        trackEl.append(el);
      }
      for (const b of d.bars || []) {
        const p = pos(b.start, b.end);
        const star = ["HIGH", "CRITICAL"].includes(b.priority_code) ? " ★" : "";
        const isUnfit = unfit.has(b.shipment_id);
        const el = h("div", { class: `bar ${cssName(b.state)}${isUnfit ? " unfit" : ""}`, "data-booking": b.claim_id,
          title: `${b.shipment_id} · ${b.status} · ${runText({ window_start: b.start, window_end: b.end, slot_count: (b.slot_ids || []).length }, tz)}` }, (isUnfit ? "⚠ " : ""), h("span", { class: "sr-only" }, b.shipment_id || ""), h("span", { class: "bar-label", "aria-hidden": "true" }, shortId(b.shipment_id) + star + ((b.slot_ids || []).length > 1 ? ` · ${b.slot_ids.length} slots` : "")));
        el.style.left = p.left; el.style.width = p.width;
        trackEl.append(el);
      }
      const inactive = d.dock_status && d.dock_status !== "ACTIVE";
      docks.push(h("div", { class: "dockrow", "data-dock": d.dock_code },
        h("b", null, d.dock_code, inactive ? h("br") : null, inactive ? pill(String(d.dock_status).toLowerCase(), "err") : null), trackEl));
      for (const e of d.events || []) {
        docks.push(h("div", { class: "muted", style: { "margin-left": "56px" } },
          `${d.dock_code}: ${String(e.event_type || "").toLowerCase()} ${time(e.event_start_ts, tz)}${e.event_end_ts ? "–" + time(e.event_end_ts, tz) : ""} · ${e.reason || ""}`));
      }
    }

    const proposals = tl.priority_proposals || [];
    const grid = h("div", { class: "tl-grid", style: { "min-width": "720px" } }, ruler, ...docks);
    const nowMs = Date.now();
    if (nowMs >= t0 && nowMs <= t0 + span && f.day === todayIn(tz)) {  // the day shown is today in the facility timezone
      const nl = h("div", { class: "now-line tl-now", "aria-hidden": "true", title: "Now " + time(new Date(nowMs).toISOString(), tz) });
      nl.style.left = `calc(var(--tl-label) + (100% - var(--tl-label)) * ${(nowMs - t0) / span})`;
      grid.append(nl);
    }
    clear(panel, legend, banner, h("div", { class: "scroll tl-scroll" }, grid),
      h("h2", null, "Priority proposals"),
      ...(proposals.length ? proposals.map((p) => proposalCard(p, tz)) : [h("p", { class: "muted" }, "No priority load is waiting without a slot.")]));
  }

  function proposalCard(p, tz) {
    const card = h("div", { class: "card", "data-priority": p.priority_shipment_id, "data-testid": "proposal" },
      h("b", null, p.priority_shipment_id), " needs room. ", ...(p.reasons || []).map((r) => pill(r, "err")));
    const cands = p.candidates || [];
    for (const c of cands) {
      const run = reschedule();
      const alt = c.alternative;
      const reason = field("input", { name: "reason", required: !!c.needs_reason },
        { placeholder: c.needs_reason ? "Written reason (required)" : "Reason (optional)", maxlength: 200 });
      const form = h("form", { class: "inline", "data-moved": c.claim_id },
        h("span", null, "Move ", h("b", null, c.shipment_id), ` (${c.priority_code}, ${c.dock_code} ${time(c.window_start, tz)})` +
          (alt ? ` to ${alt.dock_code} ${time(alt.window_start, tz)}` : "")),
        c.needs_reason ? pill((c.reason_codes || []).join(", ").toLowerCase(), "warn") : null, reason,
        h("button", { type: "submit", "data-testid": "move" }, "Move"));
      form.addEventListener("submit", (ev) => {
        ev.preventDefault();
        act(run, load, { priority_shipment_id: p.priority_shipment_id, moved_claim_id: c.claim_id,
          alternative_slot_id: alt ? alt.start_slot_id : null, reason: reason.value.trim() || null });
      });
      card.append(form);
    }
    if (!cands.length) card.append(h("p", { class: "muted" }, "No booking can be moved for this load."));
    if ((p.excluded || []).length) {
      card.append(h("details", null, h("summary", null, `Not movable (${p.excluded.length})`),
        ...p.excluded.map((c) => h("div", null, `${c.shipment_id} · ${c.dock_code} ${time(c.window_start, tz)}: `, pill(c.excluded_reason)))));
    }
    return card;
  }

  load();
  startPolling(load, panel);
}
