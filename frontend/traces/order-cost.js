// Per-order cost: every usage row with its priced cost; an unpriced row says "unpriced", never 0.
import { apiGet } from "/app/shared/api.js";
import { clear, h } from "/app/shared/dom.js";
import { boot, cell, ncell, link, ms, money, moneyEst, okId, param, reqLink, table } from "/app/traces/lib.js";

boot("costs", async (main) => {
  const id = param("id");
  if (!okId(id)) { clear(main, h("div", { class: "flash err", role: "alert" }, "No order id given.")); return; }
  const v = await apiGet(`/api/v1/ops/costs/orders/${encodeURIComponent(id)}`);
  const nothingPriced = v.unpriced_rows > 0 && (v.total_cost === null || v.total_cost === undefined || /^0(\.0*)?$/.test(String(v.total_cost)));
  const comps = Object.entries(v.by_component || {});
  const aws = v.aws_share || {};
  clear(main,
    h("p", null, h("a", { href: "/app/traces/costs.html" }, "Cost and effectiveness"), " · ", link("/app/traces/order.html", v.shipment_id, "Requests of this order")),
    h("h1", null, "Per-order cost ", h("code", null, v.shipment_id)),
    h("p", { "data-testid": "order-total" }, nothingPriced ? "Total unpriced" : ["LLM total ", ...moneyEst(v.total_cost, v.total_estimated_cost)],
      v.unpriced_rows ? h("span", { class: "pill warn" }, `${v.unpriced_rows} unpriced row(s)`) : null, ` · request time ${ms(v.request_total_ms)}`),
    h("div", { class: "card comp-card" }, h("h2", null, "By component"),
      comps.length ? comps.map(([n, c]) => h("span", { class: "pill" }, `${n} `, ...moneyEst(c.cost, c.estimated_cost))) : h("span", { class: "muted" }, "No LLM usage recorded.")),
    h("p", { "data-testid": "aws-share" }, `AWS infrastructure share (allocated, ${aws.month || "month"}): `,
      ...moneyEst(aws.cost, aws.estimated ? aws.cost : 0, aws.currency || "USD")),
    table(["Time", "Component", "Unit", "Quantity", "Cost", "Request"], (v.usage || []).map((u) => h("tr", { "data-testid": "usage-row" },
      cell(String(u.at || "").slice(0, 16).replace("T", " ")), cell(u.component), cell(u.unit), ncell(String(u.quantity ?? "")),
      ncell(u.cost !== null && u.cost !== undefined ? moneyEst(u.cost, u.is_estimate ? u.cost : 0, u.currency || "USD") : h("span", { class: "pill warn" }, "unpriced")),
      cell(u.request_id ? reqLink(u.request_id) : ""))), "No usage recorded for this order.", { id: "usage" }, [3, 4]));
});
