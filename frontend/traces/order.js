// Order trace: every request of one shipment plus its fulfilment cases.
import { apiGet } from "/app/shared/api.js";
import { clear, h } from "/app/shared/dom.js";
import { boot, cell, ncell, label, ldt, link, ms, money, num, okId, param, reqLink, secs, statusPill, table } from "/app/traces/lib.js";

boot("traces", async (main) => {
  const id = param("id");
  if (!okId(id)) { clear(main, h("div", { class: "flash err", role: "alert" }, "No order id given.")); return; }
  const v = await apiGet(`/api/v1/ops/traces/orders/${encodeURIComponent(id)}`);
  const reqs = v.requests || [];
  const cases = v.cases || [];
  clear(main,
    h("p", null, h("a", { href: "/app/traces/" }, "Trace explorer"), " · ", link("/app/traces/order-cost.html", v.shipment_id, "Cost of this order")),
    h("h1", null, "Order trace ", h("code", null, v.shipment_id)),
    h("p", null, `${reqs.length} request(s) · total time ${ms(v.total_ms)} · total cost ${money(v.total_cost)}`),
    table(["Time", "Request id", "Kind", "Operation", "Status", "Latency", "Tokens", "Cost"],
      reqs.map((r) => h("tr", null, cell(ldt(r.started_at)),
        cell(reqLink(r.request_id), r.kind === "chat" ? [" ", link("/app/traces/chat.html", r.request_id, "chat run")] : null),
        cell(r.kind), cell(r.route), cell(statusPill(r.status)), ncell(ms(r.duration_ms)), ncell(num(r.llm_tokens)), ncell(money(r.cost)))),
      "No requests recorded for this order.", { id: "order-requests" }, [5, 6, 7]),
    h("h2", null, "Fulfilment cases"),
    cases.length ? cases.map((c) => h("div", { class: "card case-card", "data-testid": "case-card" },
      h("b", null, label(c.case_type)), ` · ${c.outcome || "open"} · total ${secs(c.total_seconds !== null && c.total_seconds !== undefined ? c.total_seconds : c.age_seconds)}`,
      c.total_seconds === null || c.total_seconds === undefined ? " (open)" : null,
      h("ol", { class: "steps" }, (c.steps || []).map((s) => h("li", { class: s.waiting ? "waiting" : null }, `${label(s.step)} · +${secs(s.seconds_since_previous)}`, s.waiting ? h("span", { class: "pill warn" }, "waiting") : null))),
      (c.request_ids || []).length ? h("p", { class: "muted" }, "Requests: ", c.request_ids.map((rid) => [reqLink(rid), " "])) : null))
      : h("p", { class: "muted" }, "No fulfilment cases for this order yet."));
});
