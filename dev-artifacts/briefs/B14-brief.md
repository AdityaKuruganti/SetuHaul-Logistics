# B14 — Request tracing + cost and effectiveness: build brief (must-have for the demo)

> **User priority (2026-11-26):** tracing **each request** is as crucial for the demo as cost. B14 delivers both: a **Trace explorer** (every request, end to end, as a span waterfall) and the cost and effectiveness screen. They are linked: from a request to its order's cost, and from an order's cost to its requests.

Source of truth: `CLAUDE.md` (trace and meter; prices only in the versioned `price_book`; no message text or personal data in usage events); dev plan §4 (B14 row) and §8 (screen 12); `docs/architecture/setuhaul-architecture.md` §13a–13d (stages, how usage becomes cost, metrics, screen wireframe + rules); `docs/architecture/setuhaul-architecture-detailed.md` View 8 and the retention default. Builds on everything: `usage_events`, `price_book`, `pricing.price_for`, `tracing.start_span` (shipment_id on every span), ops minutes from B7, LLM tokens from B9, notifications from B11.

**Done when (automated tests):**
- **Trace completeness:** replay one order end to end → every expected component appears in its trace with `shipment_id`.
- **Cost:** known usage × known prices → exact roll-up. A price change applies only from its effective date.
- **Metrics:** tests on fixture data.
- **Budget alert:** fires in a test.
- **Every order** has a complete trace and a cost summary.

## 0. Request tracing (every request, end to end)
- **Root span per request.**
  - Every HTTP request (ops console, ops API, driver chat, customer portal, health checks excluded) gets a root span from a FastAPI middleware. That includes HTMX partials.
  - The same applies to every chat message (one per graph run), every sweeper job item, every outbox delivery and every CLI import run.
  - Each root span gets a **request id**: incoming `X-Request-ID` if valid, else generated. It is returned in the response header and shown in the UI footer and error pages.
  - Root attributes: route template (not the raw path with ids), method, status code, latency, actor role (not the name), `shipment_id` / `thread_id` when known, outcome code.
- **Children nest under the root** with OTel parent/child context, so one request shows as a tree:
  - each service call (capacity op, feasibility check, ETA, scheduling);
  - DB transactions;
  - graph nodes;
  - each tool call (tool name, outcome code, duration);
  - each LLM call (provider, model, input / output tokens, latency, retries, guard outcome, Bedrock guardrail intervention);
  - notifications.
  - Use SQLAlchemy instrumentation for DB time per request (statement *names / types* only, no parameters or SQL text containing data).
- **Linking:** a span carries `shipment_id` once the request touches an order, and every child under it carries it too, so an order's view lists all its requests. Usage events carry `request_id` and `span_id` so cost attaches to the exact request.
- **Trace explorer screen** (ops console, OPS_LEAD; OPS may see it too — make it a role setting):
  - **Request list:** time, request id, kind (HTTP / chat / sweeper / relay / import), route or operation, actor role, shipment, status, latency, LLM tokens, cost. Filter by request id, shipment id, thread id, kind, status, error only, slow only (> config ms), and time range.
  - **Request detail:** a **waterfall** of the span tree with bar widths by time; per span its attributes, outcome, tokens and cost; errors highlighted with the exception type (no stack locals, no data).
  - **Order view:** every request for a `shipment_id` in time order (the "per-order trace" of §13d), with cost per request and in total.
  - **Chat run view:** graph path taken (node sequence), tool calls with outcomes, guard blocks and reasons, LLM calls with tokens. This is the main demo view for the chatbot.
- **Time per step and overall (user, 2026-11-26):**
  - Every span shows its **duration** and its **self time** (duration minus its children), so the waterfall shows where the time went.
  - Every request shows its **total time**, split by category: app code / DB / LLM / tools / waiting (queue or lock waits).
  - Both are stored, not computed in the browser.
- **Fulfilment time (end to end, across requests):** a *fulfilment case* follows one business request from start to done. It spans several HTTP and chat requests and includes human waiting time. Cases:

  | Case | Starts | Ends |
  |---|---|---|
  | Driver exception | First driver message reporting a delay or breakdown | Booking confirmed by ops, escalation resolved, or the driver says no change |
  | Booking request | `request_booking` | Ops confirm / reject |
  | Escalation | Raised | Resolved |
  | Order | Created | Delivered (unload end) or cancelled |
  | Pickup | Planned departure | Pickup recorded |

  - Each case shows its **total fulfilment time** and a **step timeline** (e.g. agent 12 s → waiting for ops 14 min → ops action 40 s → driver notified 2 s), linked to the requests (traces) inside it.
  - Build the cases from spans, `audit_log` and outbox timestamps. Add a `fulfilment_cases` view or table if needed.
  - Show the p50 / p95 per case type, the open cases ageing, and the slowest cases on the explorer.
  - Tests: a fixture with known timestamps gives exact step durations and totals, and the self time of a parent with two children is exact.
- **Error and latency tracking:** p50 / p95 latency per route and operation, error rate per route, slowest requests, recent errors — as a small panel on the explorer.
- **OTel export:** the same spans export to an OTLP collector when configured (AWS X-Ray via ADOT in the cloud — B15), so the in-app explorer and X-Ray show the same trace ids. Put the W3C `traceparent` id on the root span and show it in the UI so a request can be found in X-Ray too.

## 1. Span store you can query
OpenTelemetry stays the API. Add a **DB span exporter** (batch processor → `trace_spans` table, migration in B14's turn): `trace_id` (W3C), `span_id`, `parent_span_id`, `request_id`, `kind`, `trace_key` (= `shipment_id` or `none`), `thread_id`, `component`, `operation`, `started_at`, `duration_ms`, `status`, `attributes` jsonb (allow-listed keys only, same token rules as metering — no text, no PII). Exporters are configurable: `db` (default), `otlp` (for AWS X-Ray / CloudWatch through the ADOT collector in the cloud), `console`, `none`; several can run at once. Retention job (sweeper or CLI): delete spans older than `trace_retention_days` (30); usage events are kept 13 months (`usage_retention_months`). Audit every component's spans: add any missing `start_span` calls so each stage in §13a emits `component` + `operation` (import, checks, capacity ops, scheduling, sweeper jobs, facility steps, graph runs / nodes / tools, notifications, portal views).

## 2. Price book
- CLI `price-book load <csv>` loads versioned rows from a **data file** (`config/price_book.example.csv` with clearly fake example prices). Prices never go in code.
- Ops leads can view prices and add a new version on the screen.
- The `price_book` exclusion constraint keeps versions from overlapping.
- Units:
  - `LLM_INPUT_TOKENS` and `LLM_OUTPUT_TOKENS`, per model and provider, priced per 1M.
  - `NOTIFICATION_MESSAGE`, per channel.
  - `OPS_MINUTES`, as a loaded hourly rate (optional; always shown in minutes).
  - `API_CALL`.
  - `INFRA_MONTH`: the monthly bill, allocated per order and shown as *allocated*.

## 3. Roll-ups (`src/setuhaul/costs/rollup.py`)
- Pure functions plus SQL: cost = Σ usage × the price effective at `occurred_at`.
- Roll-ups by order, component, facility, customer (via `customer_accounts`) and day, in facility-local days.
- Infra allocation for a period = the bill ÷ the orders active in that period, kept separate from metered cost.
- Missing price → the cost is shown as "unpriced", never 0, and counted in a data-quality figure.
- Materialise daily aggregates in a `cost_daily` table (refreshed by CLI or sweeper) only if a query is too slow. Correctness first.

## 4. Effectiveness metrics (`costs/metrics.py`)
Use the architecture §13c definitions exactly:
- automation rate
- escalation rate and reasons
- ops minutes per order
- time to confirm (count over 30 min)
- LLM cost per resolved exception
- guard block rate (from spans)
- double bookings and priority-policy violations (from the invariant queries + audit; must be 0)
- on-time arrival
- detention minutes
- driver-vs-staff gaps and late entries
- notification failure rate

Each metric has a docstring with its formula and its data source.

## 5. Budget alerts
- **Daily LLM spend** over `budget_daily_llm` → an `ops_alerts` row `BUDGET_DAILY_LLM` (once per day) and an outbox event.
- **An order's cost** over `budget_cost_per_order` → an alert `ORDER_COST_HIGH`.
- Both thresholds live in config, and the client sets them. With no threshold set, the alert is off.
- The checks run in the sweeper.

## 6. Cost and effectiveness screen (screen 12, ops console, **OPS_LEAD only**)
- Jinja + HTMX, matching the §13d wireframe:
  - KPI tiles: cost per order, LLM share, ops minutes per order, automation, escalations, on-time.
  - Cost by component (horizontal bars).
  - Most expensive orders.
  - Clicking an order opens its **per-order trace**: a time-ordered list of every component with usage and cost.
- Filters: facility, customer, date range.
- Load the dataviz skill guidance before building the charts: consistent palette, light and dark, accessible labels.
- Read-only. STAFF and OPS get 403.

## Tests
- **Cost:** exact cost roll-up with Decimal arithmetic. A price version change mid-day prices old usage at the old price.
- **Missing price:** shows as unpriced, never 0.
- **Infra allocation.**
- **Metric fixtures:** one test per metric.
- **Budget alerts:** they fire once per day / once per order, and stay off when no threshold is set.
- **Trace completeness:** run the ops-only MVP flow plus one chat turn with the fake LLM and a notification. Assert that the order's `trace_spans` contain every expected component, and that every span and usage row has the `shipment_id`.
- **Privacy:** span attributes and usage rows contain no text or PII; reuse the metering token rule.
- **Screen:** smoke test (OPS_LEAD 200, OPS 403); the per-order trace renders.
- **Retention:** the job deletes only old spans.
