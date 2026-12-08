// Escalation queue + driver chat thread (OPS, OPS_LEAD): take, resolve, take over the chat, message the driver, release to bot.
import { h, clear, field, pill, select, boot, state, dateTime, hm, act, flashError, startPolling, queryParam, setQuery,
  facilityFilter, pretty } from "./core.js";
import { getEscalationView, takeEscalation, resolveEscalation, takeoverThread, releaseThread, opsMessage } from "./api.js";

const main = await boot({ key: "escalations", roles: ["OPS", "OPS_LEAD"] });
if (main) run();

function run() {
  const f = { facility_id: queryParam("facility_id"), trigger: queryParam("trigger") };
  const enums = state.cfg.enums || {};
  const panel = h("div", { id: "escalations", "data-testid": "escalations" });
  const trig = select("trigger", enums.escalation_triggers || [], f.trigger, { all: "Any" });
  trig.addEventListener("change", () => { f.trigger = trig.value; setQuery(f); load(); });
  main.append(h("h1", null, "Escalation queue"),
    h("div", { class: "filters" }, facilityFilter(f.facility_id, (v) => { f.facility_id = v; setQuery(f); load(); }, { all: "All" }),
      h("label", null, "Trigger", trig)), panel);

  async function load() {
    try { render(await getEscalationView(f)); } catch (err) { flashError(err); }
  }

  function thread(th) {
    const tz = state.cfg.default_timezone;
    const box = h("details", { class: "takeover", "data-keep": th.takeover ? null : "1", "data-thread": th.thread_id, "data-testid": "thread" },
      h("summary", null, "Driver chat", th.takeover ? [" · ", pill("taken over" + (th.taken_by ? ` by user ${th.taken_by}` : ""), "warn")] : null));
    if (th.takeover) box.setAttribute("open", "");
    for (const m of th.messages || []) {
      box.append(h("div", { class: "muted chat-line", "data-testid": "thread-message" }, h("b", null, m.sender_type || ""), ` ${dateTime(m.message_ts, tz)}: ${m.message_text ?? ""}`));
    }
    if (!(th.messages || []).length) box.append(h("div", { class: "muted" }, "No messages yet."));
    if (th.takeover) {
      const send = opsMessage(th.thread_id);
      const msg = field("input", { name: "message", required: true }, { placeholder: "Reply to the driver", maxlength: 1000 });
      const sf = h("form", { class: "inline" }, msg, h("button", { type: "submit", "data-testid": "thread-send" }, "Send"));
      sf.addEventListener("submit", async (ev) => {
        ev.preventDefault();
        const ok = await act(send, load, { message: msg.value.trim() });
        if (ok) msg.value = "";
      });
      const rel = releaseThread(th.thread_id);
      const rb = h("button", { class: "secondary", type: "button", "data-testid": "thread-release" }, "Release to bot");
      rb.addEventListener("click", () => act(rel, load));
      box.append(sf, h("div", null, rb));
    } else {
      const tk = takeoverThread(th.thread_id);
      const b = h("button", { class: "secondary", type: "button", "data-testid": "thread-takeover" }, "Take over chat");
      b.addEventListener("click", () => act(tk, load));
      box.append(b);
    }
    return box;
  }

  function card(e, threads) {
    const ho = e.handoff || {};
    const facts = Object.entries(ho.facts || {});
    const safety = e.trigger_code === "E5";
    const el = h("div", { class: "card item esc " + (safety ? "sev-safety" : "sev-" + (e.status === "OPEN" ? "open" : "taken")), "data-escalation": e.escalation_id, "data-testid": "escalation-card" },
      h("div", { class: "item-head" }, safety ? h("span", { class: "dot-pulse", "aria-hidden": "true" }) : null, pill(e.trigger_code || "", "err"), " ", h("b", null, ho.summary_code || ""),
        e.shipment_id ? [` · ${e.shipment_id} `, h("span", { class: "muted" }, e.order_reference || "")] : null, " ",
        pill(e.status || ""), e.assigned_to ? pill(`user ${e.assigned_to}`) : null, h("span", { class: "age mono" }, ` open ${hm(e.age_min)}`)),
      h("details", { open: true }, h("summary", null, "Hand-off record"),
        h("dl", { class: "kv" }, h("dt", null, "Trigger"), h("dd", null, pretty(e.trigger_detail ?? e.trigger_code)),
          ...facts.flatMap(([k, v]) => [h("dt", null, k), h("dd", null, pretty(v))]),
          ho.options_tried && ho.options_tried.length ? [h("dt", null, "Options tried"), h("dd", null, pretty(ho.options_tried))] : null)));
    const th = threads && threads[e.escalation_id];
    if (th) el.append(thread(th));

    const actions = h("div", { class: "actions item-actions" });
    if (e.status === "OPEN") {
      const take = takeEscalation(e.escalation_id);
      const b = h("button", { class: "secondary", type: "button", "data-testid": "take" }, "Take");
      b.addEventListener("click", () => act(take, load));
      actions.append(b);
    }
    const res = resolveEscalation(e.escalation_id);
    const code = select("resolution_code", enums.resolution_codes || [], "");
    code.setAttribute("aria-label", "Resolution");
    const note = field("input", { name: "note" }, { placeholder: "Note (optional)", maxlength: 500 });
    const rf = h("form", { class: "inline" }, code, note, h("button", { type: "submit", "data-testid": "resolve" }, "Resolve"));
    rf.addEventListener("submit", (ev) => {
      ev.preventDefault();
      act(res, load, { resolution_code: code.value, note: note.value.trim() || null });
    });
    actions.append(rf);
    el.append(actions);
    return el;
  }

  function render(v) {
    const queue = v.queue || [];
    clear(panel, ...(queue.length ? queue.map((e) => card(e, v.threads || {})) : [h("p", { class: "muted" }, "No open escalations.")]));
  }

  load();
  startPolling(load, panel);
}
