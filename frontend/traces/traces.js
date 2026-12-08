// Trace explorer: request list + filters, error/latency panel, fulfilment-case stats.
import { apiGet } from "/app/shared/api.js";
import { clear, h } from "/app/shared/dom.js";
import { boot, cell, ncell, ldt, ms, money, num, orderLink, pct, problemText, reqLink, secs, statusPill, table, label } from "/app/traces/lib.js";

const KINDS = ["http", "chat", "sweeper", "relay", "import"];
const CASE_TYPES = ["DRIVER_EXCEPTION", "BOOKING_REQUEST", "ESCALATION", "ORDER", "PICKUP"];
const PAGE = 50;

boot("traces", async (main, config) => {
  const inputs = {
    request_id: h("input", { name: "request_id", id: "f-request" }),
    shipment_id: h("input", { name: "shipment_id", id: "f-shipment" }),
    thread_id: h("input", { name: "thread_id", id: "f-thread" }),
    kind: h("select", { name: "kind", id: "f-kind" }, h("option", { value: "" }, "All"), KINDS.map((k) => h("option", { value: k }, k))),
    status: h("select", { name: "status", id: "f-status" }, h("option", { value: "" }, "All"), h("option", { value: "OK" }, "OK"), h("option", { value: "ERROR" }, "ERROR")),
    start_local: h("input", { type: "datetime-local", name: "start", id: "f-start" }),
    end_local: h("input", { type: "datetime-local", name: "end", id: "f-end" }),
    errors_only: h("input", { type: "checkbox", name: "errors_only", id: "f-errors" }),
    slow_only: h("input", { type: "checkbox", name: "slow_only", id: "f-slow" }),
  };
  let page = 0;
  let slowMs = null;
  const listBox = h("div", { id: "requests-box" });
  const pager = h("p", { id: "pager", class: "pager" });
  const panel = h("div", { class: "card", id: "latency", "data-testid": "latency-panel" }, h("span", { class: "muted" }, "Loading error and latency panel."));
  const cases = h("div", { class: "card", id: "cases", "data-testid": "cases-panel" }, h("span", { class: "muted" }, "Loading fulfilment cases."));

  const query = () => {
    const q = new URLSearchParams({ limit: String(PAGE + 1), offset: String(page * PAGE) });
    for (const k of ["request_id", "shipment_id", "thread_id", "kind", "status", "start_local", "end_local"]) {
      const v = inputs[k].value.trim();
      if (v) q.set(k, v);
    }
    if (inputs.errors_only.checked) q.set("errors_only", "true");
    if (inputs.slow_only.checked) q.set("slow_only", "true");
    return q;
  };

  async function loadList() {
    try {
      const res = await apiGet(`/api/v1/ops/traces/requests?${query()}`);
      slowMs = res.slow_ms;
      const rows = res.requests || [];
      const more = rows.length > PAGE;
      clear(listBox, table(["Time", "Request id", "Kind", "Route or operation", "Role", "Shipment", "Status", "Latency", "LLM tokens", "Cost"],
        rows.slice(0, PAGE).map((r) => h("tr", { "data-testid": "request-row" },
          cell(ldt(r.started_at)), cell(reqLink(r.request_id)), cell(r.kind), cell(r.route), cell(r.actor_role || ""),
          cell(r.trace_key && r.trace_key !== "none" ? orderLink(r.trace_key) : ""),
          cell(statusPill(r.status, r.error_type)),
          ncell(ms(r.duration_ms), slowMs !== null && Number(r.duration_ms) > slowMs ? h("span", { class: "pill warn" }, "slow") : null),
          ncell(num(r.llm_tokens)),
          ncell(money(r.cost), r.unpriced_rows ? h("span", { class: "pill warn" }, ` ${r.unpriced_rows} unpriced`) : null))),
        "No requests match these filters.", { id: "requests" }, [7, 8, 9]));
      clear(pager,
        page > 0 ? h("button", { class: "secondary", type: "button", on: { click: () => { page -= 1; loadList(); } } }, "Newer") : null, " ",
        more ? h("button", { class: "secondary", type: "button", on: { click: () => { page += 1; loadList(); } } }, "Older") : null);
    } catch (err) {
      clear(listBox, h("div", { class: "flash err", role: "alert", "data-testid": "page-error" }, problemText(err)));
    }
  }

  async function loadPanel() {
    try {
      const p = await apiGet("/api/v1/ops/traces/panel");
      const routes = p.routes || [];
      clear(panel, h("h2", null, "Errors and latency"),
        routes.length ? [
          table(["Route", "n", "p50", "p95", "Errors"], routes.map((r) => h("tr", null, cell(r.route), ncell(r.requests), ncell(ms(r.p50_ms)), ncell(ms(r.p95_ms)), ncell(pct(r.error_rate)))), "", {}, [1, 2, 3, 4]),
          h("h3", null, "Slowest"),
          h("ul", null, (p.slowest || []).map((r) => h("li", null, reqLink(r.request_id), ` ${r.route} ${ms(r.duration_ms)}`))),
          h("h3", null, "Recent errors"),
          h("ul", null, (p.recent_errors || []).length ? p.recent_errors.map((r) => h("li", null, reqLink(r.request_id), ` ${r.route} ${r.error_type || ""}`)) : [h("li", { class: "muted" }, "None.")]),
        ] : h("p", { class: "muted" }, "No requests recorded yet."));
    } catch (err) { clear(panel, h("p", { class: "muted" }, problemText(err))); }
  }

  async function loadCases() {
    try {
      const res = await apiGet("/api/v1/ops/traces/cases?with_stats=true");
      const st = res.stats || {};
      clear(cases, h("h2", null, "Fulfilment cases (30 days)"),
        table(["Case", "Closed", "Open", "p50", "p95", "Ageing"], CASE_TYPES.map((t) => {
          const s = st[t];
          return h("tr", null, cell(label(t)), s ? [ncell(s.closed), ncell(s.open), ncell(secs(s.p50_seconds)), ncell(secs(s.p95_seconds)), ncell(s.ageing_open)]
            : h("td", { colspan: "5", class: "muted" }, "none"));
        }), "", {}, [1, 2, 3, 4, 5]),
        h("h3", null, "Slowest cases"),
        h("ol", null, (st.slowest || []).length ? st.slowest.map((c) => h("li", null, `${label(c.case_type)} `, c.shipment_id ? orderLink(c.shipment_id) : null, `: ${secs(c.total_seconds)}`))
          : [h("li", { class: "muted" }, "No closed cases yet.")]));
    } catch (err) { clear(cases, h("p", { class: "muted" }, problemText(err))); }
  }

  const form = h("form", { class: "filters", on: { submit: (ev) => { ev.preventDefault(); page = 0; loadList(); } } },
    h("label", { for: "f-request" }, "Request id", inputs.request_id),
    h("label", { for: "f-shipment" }, "Shipment", inputs.shipment_id),
    h("label", { for: "f-thread" }, "Thread", inputs.thread_id),
    h("label", { for: "f-kind" }, "Kind", inputs.kind),
    h("label", { for: "f-status" }, "Status", inputs.status),
    h("label", { for: "f-start" }, "From", inputs.start_local),
    h("label", { for: "f-end" }, "To", inputs.end_local),
    h("label", { for: "f-errors" }, h("span", null, "Errors only"), inputs.errors_only),
    h("label", { for: "f-slow" }, h("span", null, "Slow only"), inputs.slow_only),
    h("button", { type: "submit", "data-testid": "filter-submit" }, "Filter"));

  clear(main, h("h1", null, "Trace explorer"), form,
    h("div", { class: "split traces-split" }, h("section", null, listBox, pager), h("aside", { class: "grid-2" }, panel, cases)));
  await Promise.all([loadList(), loadPanel(), loadCases()]);
  const every = Math.max(5, Number(config.console_poll_seconds || 15)) * 3000;
  setInterval(() => { if (!document.hidden) loadPanel(); }, every);
});
