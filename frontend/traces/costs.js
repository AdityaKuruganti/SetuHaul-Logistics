// Cost and effectiveness (screen 12): KPI tiles, cost by component bars, infra (kept apart), most expensive orders.
// Money is shown exactly as the api's strings; a missing price is "unpriced", never 0.
import { apiGet } from "/app/shared/api.js";
import { clear, h } from "/app/shared/dom.js";
import { boot, cell, link, money, num, orderLink, pct, problemText, table } from "/app/traces/lib.js";

boot("costs", async (main) => {
  const [facilities, customers] = await Promise.all([
    apiGet("/api/v1/ops/facilities").catch(() => []),
    apiGet("/api/v1/ops/customers").then((r) => r.customers || []).catch(() => []),
  ]);
  const facility = h("select", { name: "facility_id", id: "c-facility" }, h("option", { value: "" }, "All"),
    facilities.map((f) => h("option", { value: f.facility_id }, f.facility_name)));
  const customer = h("select", { name: "customer_account_id", id: "c-customer" }, h("option", { value: "" }, "All"),
    customers.map((c) => h("option", { value: c.customer_account_id }, c.customer_name)));
  const from = h("input", { type: "date", name: "start", id: "c-from" });
  const to = h("input", { type: "date", name: "end", id: "c-to" });
  const body = h("div", { id: "cost-body" });

  async function load() {
    const q = new URLSearchParams();
    if (facility.value) q.set("facility_id", facility.value);
    if (customer.value) q.set("customer_account_id", customer.value);
    if (from.value) q.set("start_local", `${from.value}T00:00`);
    if (to.value) q.set("end_local", `${to.value}T23:59`);
    try {
      render(await apiGet(`/api/v1/ops/costs/summary?${q}`));
    } catch (err) {
      clear(body, h("div", { class: "flash err", role: "alert", "data-testid": "page-error" }, problemText(err)));
    }
  }

  function render(s) {
    const k = s.kpis || {};
    const comps = Object.entries(s.cost_by_component || {});
    const total = comps.reduce((a, [, c]) => a + (Number(c.cost) || 0), 0);
    const infra = s.infra_allocated || {};
    const dq = s.data_quality || {};
    const cur = (s.currencies || []).join(", ") || "none yet";
    const tile = (title, value, sub, id) => h("div", { class: "card kpi", "data-testid": id }, h("div", { class: "muted" }, title), h("b", null, value), sub ? h("div", { class: "muted" }, sub) : null);
    clear(body,
      h("p", { class: "muted" }, `Window ${String((s.window || {}).start || "").slice(0, 10)} to ${String((s.window || {}).end || "").slice(0, 10)} · currency ${cur}`),
      dq.unpriced_rows ? h("div", { class: "banner", "data-testid": "unpriced-banner" }, `Data quality: ${dq.unpriced_rows} usage row(s) have no price and are shown as unpriced, not zero.`) : null,
      h("div", { class: "tiles", id: "kpis" },
        tile("Cost per order", money(k.cost_per_order), `${k.orders ?? 0} order(s), metered ${money(k.metered_cost)}`, "kpi-cost-per-order"),
        tile("LLM share of cost", pct(k.llm_share), "", "kpi-llm-share"),
        tile("Ops minutes per order", num(k.ops_minutes_per_order), "", "kpi-ops-minutes"),
        tile("Automation rate", pct(k.automation_rate), "", "kpi-automation"),
        tile("Escalations per 100 orders", num(k.escalations_per_100_orders), "", "kpi-escalations"),
        tile("On-time arrival", pct(k.on_time_rate), "", "kpi-on-time")),
      h("div", { class: "split" },
        h("section", { class: "card", id: "by-component" }, h("h2", null, "Cost by component"),
          comps.length ? comps.map(([name, c]) => h("div", { class: "hbar", "data-testid": "component-bar" },
            h("span", { class: "lbl" }, name),
            h("span", { class: "track2" }, h("span", { class: "fill", style: { width: `${total > 0 ? Math.min(100, (Number(c.cost) / total) * 100) : 0}%` } })),
            h("span", { class: "val" }, money(c.cost), c.unpriced_rows ? h("span", { class: "pill warn" }, ` ${c.unpriced_rows} unpriced`) : null)))
            : h("p", { class: "muted" }, "No usage recorded in this window."),
          h("h3", null, "Infrastructure (allocated, kept apart)"),
          h("p", { "data-testid": "infra" }, infra.bill === null || infra.bill === undefined
            ? (infra.note || "No infrastructure price set: shown as unpriced.")
            : `Bill ${money(infra.bill)} · per order ${money(infra.per_order)} (allocated)`)),
        h("section", { class: "card", id: "expensive" }, h("h2", null, "Most expensive orders"),
          table(["Order", "Cost", "Trace"], (s.most_expensive_orders || []).map((o) => h("tr", null,
            cell(link("/app/traces/order-cost.html", o.shipment_id, o.shipment_id)),
            cell(money(o.cost), o.unpriced_rows ? h("span", { class: "pill warn" }, " unpriced rows") : null),
            cell(orderLink(o.shipment_id, "requests")))), "No orders with usage in this window."))));
  }

  clear(main, h("h1", null, "Cost and effectiveness"),
    h("form", { class: "filters", on: { submit: (ev) => { ev.preventDefault(); load(); } } },
      h("label", { for: "c-facility" }, "Facility", facility), h("label", { for: "c-customer" }, "Customer", customer),
      h("label", { for: "c-from" }, "From", from), h("label", { for: "c-to" }, "To", to),
      h("button", { type: "submit", "data-testid": "filter-submit" }, "Filter"), " ", h("a", { href: "/app/traces/prices.html" }, "Price book")),
    body);
  await load();
});
