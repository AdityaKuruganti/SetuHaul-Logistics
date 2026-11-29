// Price book: versioned prices (read-only view). New versions are added through the api or the price-book CLI.
import { apiGet } from "/app/shared/api.js";
import { clear, h } from "/app/shared/dom.js";
import { boot, cell, ldt, table } from "/app/traces/lib.js";

boot("prices", async (main) => {
  const { prices = [] } = await apiGet("/api/v1/ops/costs/prices");
  clear(main,
    h("p", null, h("a", { href: "/app/traces/costs.html" }, "Cost and effectiveness")),
    h("h1", null, "Price book"),
    h("p", { class: "muted" }, "Versioned prices; a new version applies only from its effective date."),
    table(["Unit", "Provider", "Model", "Channel", "Price", "Per", "Currency", "From", "To", ""],
      prices.map((p) => h("tr", { "data-testid": "price-row" }, cell(p.unit), cell(p.provider || ""), cell(p.model || ""), cell(p.channel || ""),
        cell(String(p.unit_price)), cell(String(p.per_quantity)), cell(p.currency), cell(ldt(p.effective_from)),
        cell(p.effective_to ? ldt(p.effective_to) : "open"), cell(p.current ? h("span", { class: "pill ok" }, "current") : ""))),
      "No prices loaded. Usage is shown as unpriced until a price book is loaded.", { id: "prices" }));
});
