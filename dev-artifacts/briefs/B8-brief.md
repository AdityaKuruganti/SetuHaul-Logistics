# B8 — Agent tools: build brief

Source of truth: `CLAUDE.md`; dev plan §4 (B8 row), §5 (graph and guards that call these tools), §6 scenario table; `docs/architecture/setuhaul-architecture-detailed.md` View 1 (tool list, "Who decides what"), View 3–5 (tool calls in the sequences), View 2 (`confirm_pickup`, `report_facility_status`), "Escalation triggers"; `dev-artifacts/handoff/carry-forward.md`. Builds on B2–B6 (pickups, order checks, ETA, capacity `*_in_tx` + Engine ops, waiting list, ranking, escalations).

**Done when (automated tests, no LLM):** all 15 tools contract-tested: valid call → typed result; another driver's shipment → refused; malformed args → schema error.

## Shape (`src/setuhaul/agent_tools/`)
- `context.py`: `ToolContext` (frozen): `engine`, `clock`, `settings`, authenticated `driver_id`, `thread_id`, `message_id` (the driver message that started this turn), `turn_call_index`, `explicit_yes: bool` (set by **code** in B9's `tool_guard` from the current driver message; never by the LLM), `pending_cancel_token: str | None`.
- `schemas.py`: one pydantic input model and one output model per tool. Inputs are what the LLM may fill (strict: `extra="forbid"`, enums, bounded strings, ISO datetimes with offset). The LLM never supplies `driver_id`, `explicit_yes`, idempotency keys or tokens it hasn't been shown.
- `registry.py`: `TOOLS: dict[name, ToolSpec(name, description_for_llm, input_model, output_model, fn, writes: bool)]` and `json_schemas()` for binding to the LLM in B9. Descriptions explain *what the tool does*, not booking policy.
- `tools.py`: the 15 functions `fn(ctx, args) -> output_model`. Every call: validate args (→ `SCHEMA_ERROR` result with field errors, no exception to the caller), **ownership check** (shipment / claim / token / waitlist entry must belong to `ctx.driver_id` → `NOT_YOUR_SHIPMENT`), span with `shipment_id` + `thread_id` + tool name, deterministic idempotency key for writes = `chat:{message_id}:{tool}:{sha256(canonical args)[:16]}`.
- `yes.py`: `is_explicit_yes(text) -> bool`. Strict: after trimming whitespace and trailing punctuation, case-insensitive match against `settings.explicit_yes_tokens` (default `["yes"]`; a proposal for the client — Hindi "haan" etc. is a config change, not code). "ok", "sure", "yes but…", "y" → False. Used by B9's guard.

## The 15 tools

| Tool | Writes | Calls | Output (driver-safe fields only) |
|---|---|---|---|
| `get_driver_context` | no | DB | Driver's open shipments (not COMPLETED / CANCELLED, plus recently cancelled with a flag), each with order reference, destination facility, status, current booking summary. Two or more open → `needs_shipment_choice` (the "which load?" case, seed DRV004) |
| `get_booking_status` | no | DB, B3 ETA | Booking state (none / held + expires_at / requested / confirmed / in progress / completed / cancelled), window, **dock only when CONFIRMED or later**, arrive-by, latest ETA + source, waiting-list position or open offer, pending cancel prompt |
| `confirm_pickup` | yes | B2 `record_pickup` (`DRIVER_CHAT`) | ACCEPTED / CORROBORATED / CONFLICT / ORDER_MISMATCH (+ escalation id). Validate `reported_order_reference` format (pattern from config, ≤ 64 chars) |
| `record_eta_update` | yes | `eta_updates` insert (`DRIVER_DECLARED`, `reported_by_driver_id`) | New effective ETA (B3) + booking risk. Inputs: `declared_eta_ts` **or** `delay_minutes` (bounded by config), `confidence`, `delay_reason_code` (enum), optional short `note` (≤ 200 chars, stored as-is in the supplied `note` column; never put into usage events) |
| `check_booking_risk` | no | B3 `recheck_slot` on the current booking with the latest ETA | OK / AT_RISK + reason codes |
| `search_window_options` | no | B4 `search_windows` + B6 `rank_options` | Up to `max_options_shown` options, each with an `option_id` (opaque, encodes facility + window), window times, warnings; `NO_FEASIBLE_WINDOW` with reasons. **Reserves nothing** |
| `hold_window` | yes | B4 `hold_window` | HELD (claim id, expires_at) / WINDOW_TAKEN + alternatives / NOT_FEASIBLE / REQUEST_PENDING… Input `option_id` (must be one returned to this driver in this thread — B9 keeps `shown_options`; the tool re-validates it decodes to the driver's shipment facility) |
| `request_booking` | yes | B4 `request_booking` | REQUESTED ("sent to ops, not confirmed") / HOLD_EXPIRED / NOT_FEASIBLE |
| `release_hold` | yes | B4 `release_hold` | RELEASED / INVALID_STATE |
| `prepare_cancel` | yes | B4 `prepare_cancel` | Token + expiry + impact summary, or ESCALATE (after slot start / at gate) with escalation id. The token goes into B9 state, not to the LLM's free choice |
| `cancel_booking` | yes | B4 `cancel_booking(token, explicit_yes=ctx.explicit_yes)` | CANCELLED (+ escalation if left without a slot) / TOKEN_INVALID / refused when `ctx.explicit_yes` is False — the tool takes **no** yes/no argument from the LLM; it uses `ctx.pending_cancel_token` |
| `join_waitlist` | yes | B5 `join_waitlist` | WAITING + position / WINDOW_AVAILABLE / ALREADY_WAITING |
| `accept_offer` | yes | B5 `accept_offer` | HELD / OFFER_EXPIRED / WINDOW_TAKEN |
| `report_facility_status` | yes | `driver_facility_reports` insert | Recorded with the driver's time ("noted at HH:MM and shared with ops"). Status GATE_IN / DOCK_IN / DELIVERED, optional dock code (validated against the facility's docks). **Never** touches `facility_events`, `facility_checkins`, shipment status or claims |
| `escalate_to_ops` | yes | B2 `raise_escalation` | Escalation id. Input: `trigger_code` limited to what the agent may raise (E4 no feasible window incl. `PRIORITY_NO_WINDOW`, E5 safety / breakdown not fixed, E6 after 21:00, E7 conflicting data, E10 person requested / objection to a move, plus `AGENT_UNRESOLVED`), `summary_code`, structured `facts` (validated keys), `options_tried`. The tool **builds the hand-off record from DB state** (shipment, booking snapshot, latest ETA, open claims, recent tool results passed in by B9) + `thread_id` and the driver message ids (ops reads the conversation in the console; no free text copied into the record beyond the agent's short summary) |

Outputs are pydantic models with an `outcome` code and only driver-safe fields: never another driver's data, other loads' priorities, internal escalation reasons, or other customers.

## Tests (pytest, real PostgreSQL, FakeClock, no LLM)
Per tool: valid call → typed result (+ DB side effects for writes); another driver's shipment / claim / token / entry → `NOT_YOUR_SHIPMENT`, nothing written; malformed args (missing field, wrong enum, extra field, bad datetime, overlong string) → `SCHEMA_ERROR`, nothing written; idempotent replay of a write with the same `message_id` → same result, one effect. Specific: ambiguous shipment (DRV004 has SHP1004 and SHP1020); `report_facility_status` changes no stage / claim / checkin; `cancel_booking` with `explicit_yes=False` or no token → refused, booking unchanged; `is_explicit_yes` table ("YES", "yes.", " Yes ", "ok", "okay yes?", "y", "yes but wait", "") ; `hold_window` with an option_id not shown / for another facility → refused; dock hidden before CONFIRMED; seeded cancelled shipment (SHP1019 / THR012) → status says cancelled, no booking tools succeed; `escalate_to_ops` hand-off contains booking snapshot and thread id. Invariant check after write tests.

## Out of scope
The graph, prompts, guards and LLM (B9); channel and auth (B10).

## Updates since this brief was written (2026-11-26) — these take precedence
- **Bookings are runs** (B4.1; see carry-forward "From B4.1"). An `option_id` encodes facility + `window_start` (the run start). The run length follows from the load. `hold_window(…, facility_id, window_start)`. Status outputs show the run window (start–end), `slot_count`, and the dock only once CONFIRMED.
- **Waiting list:** B5's service does not check entry ownership. `join_waitlist` / `accept_offer` tools must check that the entry's shipment belongs to `ctx.driver_id`, and pass the driver as actor.
- Capacity driver ops check ownership themselves too (`NOT_YOUR_BOOKING`). Map that to the tool's `NOT_YOUR_SHIPMENT`.
- **Unbooked gate-ins:** `facility_events.is_unbooked` gate-ins never count as official.
- **Request tracing (user priority):** every tool call runs in a span (tool name, outcome code, duration, `shipment_id`, `thread_id`; no text or PII). B9 nests these under the graph run.
- Escalation trigger codes: use the B2 helper and codes already in use (E1–E11). The agent may raise E4, E5, E6, E7 and E10 (plus `AGENT_UNRESOLVED` mapped to E10 or a documented code). Check `escalations` CHECK constraints in migrations for allowed values.
