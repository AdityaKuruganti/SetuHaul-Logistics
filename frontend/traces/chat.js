// Chat run view: graph path, tool calls, guard blocks, LLM calls. Names, outcomes and counts only; no message text.
import { apiGet } from "/app/shared/api.js";
import { clear, h } from "/app/shared/dom.js";
import { boot, cell, ncell, link, ms, money, num, okId, param, table } from "/app/traces/lib.js";

boot("traces", async (main) => {
  const id = param("id");
  if (!okId(id)) { clear(main, h("div", { class: "flash err", role: "alert" }, "No request id given.")); return; }
  const v = await apiGet(`/api/v1/ops/traces/chat/${encodeURIComponent(id)}`);
  const path = v.graph_path || [];
  clear(main,
    h("p", null, h("a", { href: "/app/traces/" }, "Trace explorer"), " · ", link("/app/traces/request.html", v.request_id, "Full waterfall")),
    h("h1", null, "Chat run ", h("code", null, v.request_id)),
    h("p", null, `Total ${ms(v.total_ms)} · cost ${money(v.cost)}. Node names, outcomes and counts only: message text is never shown here.`),
    h("div", { class: "card", id: "path" }, h("h2", null, "Graph path"),
      path.length ? h("ol", { class: "path" }, path.map((n) => h("li", null, h("span", { class: "pill cyan" }, n))))
        : h("p", { class: "muted" }, "No graph nodes recorded for this request.")),
    h("div", { class: "card", id: "tools" }, h("h2", null, "Tool calls"),
      table(["Tool", "Outcome", "Duration"], (v.tool_calls || []).map((t) => h("tr", null, cell(t.tool), cell(t.outcome || ""), ncell(ms(t.duration_ms)))), "No tool calls.", {}, [2])),
    h("div", { class: "card", id: "guards" }, h("h2", null, "Guard blocks"),
      table(["Guard", "Reason"], (v.guard_blocks || []).map((g) => h("tr", null, cell(g.guard), cell(h("span", { class: "pill err" }, g.reason || "BLOCKED")))), "No guard blocked anything.")),
    h("div", { class: "card", id: "llm" }, h("h2", null, "LLM calls"),
      table(["Provider", "Model", "Input tokens", "Output tokens", "Latency", "Retries", "Guardrail"],
        (v.llm_calls || []).map((c) => h("tr", null, cell(c.provider || ""), cell(c.model || ""), ncell(num(c.input_tokens)), ncell(num(c.output_tokens)),
          ncell(ms(c.duration_ms)), ncell(c.retries === null || c.retries === undefined ? "" : String(c.retries)), cell(c.guardrail_intervened ? "intervened" : ""))), "No LLM calls.", {}, [2, 3, 4, 5])));
});
