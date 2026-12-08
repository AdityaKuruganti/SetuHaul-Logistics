// Request waterfall: span tree with duration, self time, tokens, cost (unpriced is labelled, never 0), time split.
import { apiGet } from "/app/shared/api.js";
import { clear, h } from "/app/shared/dom.js";
import { boot, catLegend, cell, ncell, link, ms, money, num, okId, orderLink, param, statusPill, table, ldt } from "/app/traces/lib.js";

const SPLIT = { app: "app code", db: "DB", llm: "LLM", tool: "tools", wait: "waiting" };
const CATS = new Set(["app", "db", "llm", "tool", "wait"]);

boot("traces", async (main) => {
  const id = param("id");
  if (!okId(id)) { clear(main, h("div", { class: "flash err", role: "alert" }, "No request id given.")); return; }
  const d = await apiGet(`/api/v1/ops/traces/requests/${encodeURIComponent(id)}`);
  const root = d.root || {};
  const total = Number(d.total_ms) || 1;
  const isChat = root.kind === "chat";
  const rows = (d.spans || []).map((s) => {
    const attrs = Object.entries(s.attributes || {});
    const left = Math.min(100, Math.max(0, (Number(s.offset_ms) / total) * 100));
    const width = Math.min(100 - left, Math.max(0.3, (Number(s.duration_ms) / total) * 100));
    return h("tr", { class: s.status === "ERROR" ? "errrow" : null, "data-testid": "span-row" },
      h("td", { style: { "padding-left": `${8 + (Number(s.depth) || 0) * 16}px` } },
        h("b", null, s.component), ` ${s.operation} `, h("span", { class: `pill cat-pill cat-${CATS.has(s.category) ? s.category : "app"}` }, s.category),
        s.status === "ERROR" ? h("span", { class: "pill err" }, `ERROR ${s.error_type || ""}`) : null,
        attrs.length ? h("details", null, h("summary", null, "attributes"),
          h("dl", { class: "attrs" }, attrs.map(([k, v]) => [h("dt", null, k), h("dd", null, typeof v === "object" ? JSON.stringify(v) : String(v))]))) : null),
      ncell(ms(s.duration_ms)), ncell(ms(s.self_ms)), ncell(s.llm_tokens ? num(s.llm_tokens) : ""),
      ncell(s.usage_rows ? [money(s.cost), s.unpriced_rows ? h("span", { class: "pill warn" }, " unpriced") : null] : ""),
      cell(h("div", { class: "wf" }, h("span", { class: `wfbar cat-${CATS.has(s.category) ? s.category : "app"}`,
        style: { left: `${left}%`, width: `${width}%` }, title: ms(s.duration_ms) }))));
  });
  clear(main,
    h("p", null, h("a", { href: "/app/traces/" }, "Trace explorer")),
    h("h1", null, "Request ", h("code", null, d.request_id)),
    h("div", { class: "card req-summary" },
      h("p", { class: "req-head" }, `${root.kind} · ${root.operation} · `, statusPill(root.status), ` · total ${ms(d.total_ms)} · cost ${money(d.cost)}`,
        d.unpriced_rows ? h("span", { class: "pill warn" }, ` ${d.unpriced_rows} unpriced`) : null),
      h("p", { class: "muted" }, "trace id: ", h("code", null, root.trace_id || ""), d.traceparent ? [" · traceparent ", h("code", null, d.traceparent)] : null,
        root.trace_key && root.trace_key !== "none" ? [" · order ", orderLink(root.trace_key), " · ", link("/app/traces/order-cost.html", root.trace_key, "its cost")] : null,
        isChat ? [" · ", link("/app/traces/chat.html", d.request_id, "Chat run view")] : null,
        root.started_at ? ` · started ${ldt(root.started_at)}` : null),
      h("p", { class: "time-split" }, "Time split: ", Object.entries(d.time_split_ms || {}).map(([k, v]) => h("span", { class: `pill cat-pill cat-${CATS.has(k) ? k : "app"}` }, `${SPLIT[k] || k} ${ms(v)}`)))),
    catLegend(Object.entries(SPLIT)),
    table(["Span", "Duration", "Self", "Tokens", "Cost", "Timeline"], rows, "No spans.", { id: "waterfall" }, [1, 2, 3, 4]));
});
