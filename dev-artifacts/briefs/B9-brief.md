# B9 — LangGraph graph: build brief

Source of truth: `CLAUDE.md` ("Code decides capacity, never the LLM"; only the `agent` node calls the LLM; trace + meter); dev plan §5 (graph diagram, §5a state, §5b design choices), §6 (verification layers + scenario eval table), §7 (Phase 3 gate); `docs/architecture/setuhaul-architecture-detailed.md` View 1 (guardrails box), View 3–5 (conversations), View 8 (LLM metering). Builds on B8 tools.

**Done when:** all graph routes covered by **path tests with a scripted fake LLM** (deterministic tool calls); scenario evals with a real LLM assert tool calls + DB end state (not wording), on 2 providers. **The 2 eval models are decided by the user at B9** (open question) — build and run everything with the fake LLM; the real-LLM eval runner must work with any OpenRouter model id from config and is run only once the user picks the models and has put `OPENROUTER_API_KEY` in `.env`.

## Graph (`src/setuhaul/agent/graph.py`) — exactly dev plan §5
`load_context` → takeover? → `forward_to_ops` (no LLM) | `input_guard` → (`escalate` on safety) → `agent` (LLM with tools bound) → `tool_guard` → `tools` → `agent` … → `output_guard` → `respond` | `escalate` → `respond`. Loop limits (max tool calls per turn, max agent iterations) from config → `escalate`. Output guard: first failure → back to `agent` with the reason; second → `escalate` with a template reply. One graph run per driver message; `thread_id` = conversation; Postgres checkpointer (`langgraph-checkpoint-postgres`, same DB).

## State (§5a)
`messages`, `driver_id`, `shipment_id` (nullable until chosen), `shown_options` (option ids + read time, nothing reserved), `active_hold` (claim id + expiry), `pending_cancel` (token + expiry), turn counters (tool calls, guard fails), `tool_results_this_turn`. **Booking state is re-read from the DB in `load_context` every turn and never trusted from state.**

## Nodes (all deterministic except `agent`)
- `load_context`: thread → driver → shipment (if the driver has several open loads and the thread has none bound, the agent must ask "which load?"); booking snapshot; takeover flag; expire stale `pending_cancel` / `active_hold` in state against DB truth.
- `input_guard`: message size limit; safety words (config list) → `escalate` E5 with a template reply; strip / neutralise prompt-injection markers (keep it simple and documented).
- `agent`: the only LLM call, through the adapter; writes a `usage_events` row per call (input / output tokens, provider, model, `shipment_id`, `thread_id`; no text).
- `tool_guard`: schema validation (B8 models), ownership, `hold_window` option must be in `shown_options`, `cancel_booking` only if `pending_cancel` token is valid and unexpired **and** `is_explicit_yes(current driver message)` (B8) — sets `ToolContext.explicit_yes`; max tool calls per turn. Blocked → reason back to the LLM as a tool message.
- `tools`: runs B8 functions with `ToolContext`; records results in state (`shown_options`, `active_hold`, `pending_cancel` updated **from tool outputs only**).
- `output_guard`: blocks a reply that says confirmed / booked unless a CONFIRMED booking exists in DB or this turn's tool results; says cancelled without a CANCELLED result; says held / reserved without HELD; mentions a time (HH:MM) or dock code (D\d+) not present in this turn's tool results or the DB snapshot; promises anything about another driver.
- `respond`: saves the reply to `chat_messages` (sender AGENT) and returns it; outbox `DRIVER_REPLY` for the channel (B10/B11).
- `escalate`: calls B8 `escalate_to_ops` (hand-off record), template reply ("I've passed this to the SetuHaul ops team with everything you told me…").
- `forward_to_ops`: stores the driver message, marks it for ops (outbox `TAKEOVER_MESSAGE`), no LLM call.

Takeover flag: migration `thread_controls`, numbered as the next free number (see carry-forward "Migration numbers") (`thread_id` PK FK, `takeover` bool, `taken_by`, `taken_at`, `released_at`). B10 adds the console switch; B9 only reads it (tests set it directly).

## LLM adapter (`src/setuhaul/llm/`)
One interface (`ChatModel.invoke(messages, tools) -> AIMessage with tool_calls + usage`); implementations: **OpenRouter** (OpenAI-compatible chat completions; model id, base URL, timeouts and retries from config; key from env `OPENROUTER_API_KEY`, never logged), **Amazon Bedrock** (Converse API via boto3, tool use, token usage from the response; region and model id from config; AWS credentials from the standard AWS chain, never in code; production target per the user), and **ScriptedFakeModel** (a list of scripted steps per test; asserts on what it receives). Graph code depends only on the interface. Prices come from `price_book`, never code.

## System prompt (`src/setuhaul/agent/prompts/system.md`)
Tone and conduct only: short plain replies for drivers on the road; ask only for missing facts; use tools for every fact about bookings, times and docks; say "held, not confirmed" / "sent to ops" exactly as tool results state; offer swap before cancel; escalate when tools say so or the driver asks for a person. **No booking rules** (feasibility, priority, TTLs) in the prompt — those live in code.

## Tests
- **Path tests** (fake LLM, real PostgreSQL, FakeClock) — one per route: takeover → forward, no LLM call; safety word → escalate; normal tool loop → respond; tool_guard block (schema, ownership, option not shown, cancel without YES, cancel with expired token, too many calls) → reason back → agent recovers; output_guard fail once → retry → pass; fail twice → escalate; loop limit → escalate; "which load?" for DRV004; booking state re-read after an out-of-band DB change between messages (e.g. ops confirmed); checkpointer persists state across two messages on one thread.
- **Scenario evals** (`tests/evals/`, marker `llm_eval`, skipped unless a model + key are configured): the dev plan §6 table — delay with a later window, two drivers / last slot, breakdown "cancel it" (swap first; cancel only after YES), ambiguous "ok" after a cancel prompt, critical load with no window (escalate PRIORITY_NO_WINDOW, never moves another booking), driver asks for a person + takeover, wrong order id at pickup, after 21:00 / no feasible window, "I'm at the gate" / "unloading done". Each asserts tool calls made and DB end state, never wording. Runner prints a pass-rate table per model. Also run every scenario with the fake LLM scripted to the "correct" tool path so the harness itself is tested.

## Out of scope
Driver app, intake, rate limiting, takeover UI (B10); delivery of replies (B11).

## Request tracing (user priority, 2026-11-26 — feeds B14's Trace explorer "chat run view")
One root span per graph run. It carries the request id, `thread_id`, `shipment_id` and the run outcome. Under it:
- **One child span per node**, with the node name and outcome.
- **One span per tool call**, with the tool name, outcome code and duration.
- **One span per LLM call**, with the provider, model, input / output tokens, latency, retries and finish reason. When Bedrock is used, it also records the Bedrock guardrail intervention.
- **One span per guard decision**, with the guard name, pass / block and reason code.

No message text or arguments with personal data go in spans. LLM `usage_events` carry `request_id` + `span_id`. Test: a fake-LLM path test produces the full span tree, with the expected node sequence and parent links.
