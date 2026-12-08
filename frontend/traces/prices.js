// Price book: versioned prices. Estimated rows (assumed rates) carry an "estimated" pill and a note; the form adds a
// new version (applies only from its effective date). Prices can also be loaded with the price-book CLI.
import { apiGet, apiPost } from "/app/shared/api.js";
import { clear, h } from "/app/shared/dom.js";
import { boot, cell, ncell, ldt, problemText, table } from "/app/traces/lib.js";

const UNITS = ["LLM_INPUT_TOKENS", "LLM_OUTPUT_TOKENS", "NOTIFICATION_MESSAGE", "OPS_MINUTES", "API_CALL", "INFRA_MONTH"];

boot("prices", async (main) => {
  const list = h("div", { id: "price-list" });
  const msg = h("div", { id: "price-msg", "aria-live": "polite" });

  async function load() {
    const { prices = [] } = await apiGet("/api/v1/ops/costs/prices");
    clear(list, table(["Unit", "Provider", "Model", "Channel", "Price", "Per", "Currency", "From", "To", "", "Note"],
      prices.map((p) => h("tr", { "data-testid": "price-row" }, cell(p.unit), cell(p.provider || ""), cell(p.model || ""), cell(p.channel || ""),
        ncell(String(p.unit_price)), ncell(String(p.per_quantity)), cell(p.currency), cell(ldt(p.effective_from)),
        cell(p.effective_to ? ldt(p.effective_to) : "open"),
        cell(p.current ? h("span", { class: "pill ok" }, "current") : "", p.is_estimate ? [" ", h("span", { class: "pill warn", "data-testid": "estimated-pill" }, "estimated")] : null),
        cell(p.note || ""))),
      "No prices loaded. Usage is shown as unpriced until a price book is loaded.", { id: "prices" }, [4, 5]));
  }

  const f = {
    unit: h("select", { name: "unit", id: "p-unit" }, UNITS.map((u) => h("option", { value: u }, u))),
    provider: h("input", { type: "text", name: "provider", id: "p-provider" }),
    model: h("input", { type: "text", name: "model", id: "p-model" }),
    channel: h("input", { type: "text", name: "channel", id: "p-channel" }),
    price: h("input", { type: "text", name: "unit_price", id: "p-price", inputmode: "decimal", required: true }),
    per: h("input", { type: "text", name: "per_quantity", id: "p-per", inputmode: "decimal", value: "1", required: true }),
    currency: h("input", { type: "text", name: "currency", id: "p-currency", value: "USD", required: true }),
    from: h("input", { type: "datetime-local", name: "effective_from", id: "p-from", required: true }),
    estimate: h("input", { type: "checkbox", name: "is_estimate", id: "p-estimate" }),
    note: h("input", { type: "text", name: "note", id: "p-note", maxlength: "500" }),
  };
  const form = h("form", { class: "filters price-form", id: "price-form", on: { submit: async (ev) => {
    ev.preventDefault();
    const body = { unit: f.unit.value, unit_price: f.price.value.trim(), per_quantity: f.per.value.trim(), currency: f.currency.value.trim(),
      effective_from: new Date(f.from.value).toISOString(), provider: f.provider.value.trim() || null, model: f.model.value.trim() || null,
      channel: f.channel.value.trim() || null, is_estimate: f.estimate.checked, note: f.note.value.trim() || null };
    try {
      await apiPost("/api/v1/ops/costs/prices", body);
      clear(msg, h("div", { class: "flash ok", role: "status" }, "Price version added."));
      await load();
    } catch (err) {
      clear(msg, h("div", { class: "flash err", role: "alert", "data-testid": "page-error" }, problemText(err)));
    }
  } } },
  h("label", { for: "p-unit" }, "Unit", f.unit), h("label", { for: "p-provider" }, "Provider", f.provider),
  h("label", { for: "p-model" }, "Model", f.model), h("label", { for: "p-channel" }, "Channel", f.channel),
  h("label", { for: "p-price" }, "Price", f.price), h("label", { for: "p-per" }, "Per quantity", f.per),
  h("label", { for: "p-currency" }, "Currency", f.currency), h("label", { for: "p-from" }, "Effective from", f.from),
  h("label", { for: "p-estimate" }, f.estimate, " Estimated (assumed rate)"), h("label", { for: "p-note" }, "Note", f.note),
  h("button", { type: "submit", "data-testid": "price-add" }, "Add price version"));

  clear(main,
    h("p", null, h("a", { href: "/app/traces/costs.html" }, "Cost and effectiveness")),
    h("h1", null, "Price book"),
    h("p", { class: "muted" }, "Versioned prices; a new version applies only from its effective date. Estimated = an assumed rate, not a published price or an actual bill."),
    h("div", { class: "card price-card" }, h("div", { class: "eyebrow" }, "Price book"), h("h2", null, "Add a price version"), form), msg, list);
  await load();
});
