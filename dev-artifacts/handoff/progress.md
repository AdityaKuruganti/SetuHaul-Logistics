# SetuHaul — build progress

Living file. Update the status row when a block's "Done when" gate passes, and append a section per finished block. Block definitions: [docs/architecture/setuhaul-dev-plan.md](../../docs/architecture/setuhaul-dev-plan.md) §4.

Status values: **Not started** · **In progress** · **Done** (gate passed as automated tests).

## Block status

| Block | Name | Status | Notes |
|---|---|---|---|
| B1 | Data foundation | Done | 57 tests green; reviewed |
| B2 | Orders + pickups | Done | 68 tests green; reviewed |
| B3 | Feasibility + ETA | Done | 102 tests green; reviewed |
| B4 | Capacity core | Done | Brief: [B4-brief.md](../briefs/B4-brief.md). Integrity gate green (304 passed, recorded at B4.1) |
| B4.1 | Multi-slot bookings (runs) + slot size | Done | Added after the Q1 answer: [B4.1-brief.md](../briefs/B4.1-brief.md) |
| B5 | Timers + waiting list | Done | [B5-brief.md](../briefs/B5-brief.md) |
| B6 | Scheduling + priority reschedule | Done | [B6-brief.md](../briefs/B6-brief.md) |
| B7a | Ops backend | Done | [B7-brief.md](../briefs/B7-brief.md) |
| B7b | Ops console UI | Done | Same brief as B7a |
| B8 | Agent tools | Done | [B8-brief.md](../briefs/B8-brief.md) |
| B9 | LangGraph graph + LLM adapter | Done | Fake LLM in all tests. 9 real-model evals skipped until `.env` is switched |
| B10 | Channel + orchestrator + driver chat | Done | Handover-code sign-in (replaces phone OTP). Security review fixes applied |
| B11 | Notifications (minimal) | Done | Relay, fake consignee email. Real providers cut |
| B12a | Replay + spike harness | Done | 13 e2e tests pass |
| B12b | Re-run through intake and relay | Done | Integrity gate 304 passed; tests/e2e 19 passed; spike green with 2 extra seeds; Q12 regression check passed. Full-suite run is the one remaining check |
| B13 | Customer tracking (minimal) | Done | Tracking id this phase; 2 screens. Email sign-in and My orders next phase |
| B14a | Tracing + cost backend | Done | |
| B14b | Cost and trace screens | Done | |
| B15 | Packaging + AWS deploy | Built, not deployed | Compose smoke run and `terraform plan` not run |
| B16 | API split + static UI (`api`, Caddy `web`, `/driver` chat) | Built | Browser and security tests green (handoff record: 80 passed). Full suite run and 100× integrity gate still to run. See section B16 below |
| B17a | Viewable handover code and tracking id (0015, 0016) | Built | `tests/test_viewable_secrets.py` |
| B17b | Suggest best slot, manual slots, Modify, Cancel | Built | `tests/test_slot_suggestions.py`, `tests/frontend/test_suggest_slot.py` |
| B17c | Scheduler merge + driver daily cap | Built | `tests/test_scheduling_merge.py` |
| B17d | LLM tool upgrade (ops engine, dock-pinned options) | Built | `tests/test_agent_option_dock.py` |
| B17e | Hard delete of a shipment (0017) | Built | `tests/test_delete_shipment.py` + two frontend test files |
| B17f | Delivery and truck exit, ops catch-up | Built | `tests/test_facility_catch_up.py`, `tests/frontend/test_facility_panel_ui.py` |
| B17g | AWS deploy files (Terraform, scripts) | Built, not deployed | `tests/test_b16_terraform.py`; `terraform plan` / `apply` by the user |

Status values for the B16 and B17 rows describe the code and the test files. The full suite (run alone) and the 100× integrity gate have not been run since these changes; see [handoff.md](handoff.md).

**Phase 1 (Deterministic core: B2, B3, B4).** B2, B3 and B4 are done (B4.1 added). Phase exit gate: concurrency integrity test green at N = 50, repeated 100 runs, and every order check, feasibility rule and booking transition tested.

**Later phases.** Phase 2 (B5, B6, B7) done. Phase 3 (B8, B9) done; real-model evals not run. Phase 4 (B10, B11, B13) done. Phase 5: B12b and B14 done; B15 built, not deployed.

Full suite: 227 tests pass (orchestrator run). Per block, by test file: B1 57, B2 68 (`test_orders`, `test_orders_review`, `test_pickups`), B3 102 (`test_feasibility_rules`, `test_feasibility_boundaries`, `test_eta`, `test_feasibility_seeded`).

## B1 — Data foundation

Brief: [B1-brief.md](../briefs/B1-brief.md). Gate: fresh DB + seed in one command; constraint tests green.

### What was built

- Migration `0001`: supplied schema ported to PostgreSQL with table and column names kept (18 tables, 4 views, all CHECKs, FKs, indexes). Timestamps are `timestamptz`, open and close times are `time`, facility rule dates are `date`, 0/1 flags are `boolean`.
- Migration `0002`: 13 new tables (`order_checks`, `pickup_events`, `facility_events`, `driver_facility_reports`, `customer_accounts`, `customer_users`, `usage_events`, `price_book`, `capacity_claims`, `waitlist_entries`, `escalations`, `outbox`, `audit_log`). Key constraints include `ux_active_claim_per_slot`, the append-only triggers on `usage_events` and `audit_log`, and the `price_book` no-overlap exclusion.
- Seed loader from `SetuHaul_Data_Package/setuhaul_freight_operations.db` (read-only). Supplied table counts match the SQLite snapshot. Derived rows: 13 `customer_accounts` (one per customer name) and 14 `capacity_claims` (from the active appointments). No prices and no customer users are seeded.
- One-command reset: `python -m setuhaul.cli reset-db --yes`.
- Settings in `config.py`: database URLs and every timer and threshold from the proposed defaults.
- Clock protocol (system and fake), OpenTelemetry tracing helper that always sets `shipment_id`, usage meter `record_usage`, and `price_for` lookup.
- Thin repositories for the new tables (data access only).
- Test suite on real PostgreSQL: migrations up and down, seed counts and type conversion, constraints, clock, metering, pricing, tracing, one-command reset.

### Review outcome

An independent review found 2 major gaps in the tests and constraints. Both were fixed, and the suite is green at 57 tests.

1. **Rebook-swap test passed for the wrong reason.** The test never actually exercised `ux_booked_claim_per_shipment`. Fix: tests now assert the exact constraint name for every constraint, so a violation is only accepted when it is the expected one.
2. **A claim's facility and window were not tied to its slot.** Fix: composite foreign keys added, so a claim cannot point at a facility or window that differs from its slot.

Also hardened: metering rejects free text and PII-shaped values; append-only tables reject TRUNCATE; `reset-db` has a safety guard (refuses a non-`_test` database unless `--yes`).

## B2 — Orders + pickups

Brief: [B2-brief.md](../briefs/B2-brief.md). Gate: every order check and pickup rule has a passing case; re-import is idempotent; two sources agreeing gives one IN_TRANSIT; disagreement escalates without overwriting.

### What was built

- Migration `0003`: drops NOT NULL on seven `shipments` columns (orders can arrive before driver and truck). Adds `order_import_rejections`, `pickup_events.outcome` and `conflict_escalation_id`, a unique index on the normalised order reference, and a partial unique index so a shipment has at most one ACCEPTED pickup. Details: [detailed doc, B2 additions](../../docs/architecture/setuhaul-architecture-detailed.md#b2-additions).
- Feed contracts (pydantic): `PlanningOrder`, `CarrierAssignment`, optional `CarrierDriver` and `CarrierVehicle`. Fixture feeds are JSON under `tests/fixtures/feeds/`.
- Order import (`orders/importer.py`): `import_planning` and `import_carrier`. Upsert per shipment, one savepoint per row, advisory lock per shipment. Rejections (`ORDER_ID_MISSING`, `ORDER_ID_DUPLICATE`, `DESTINATION_UNKNOWN`, `FIELD_VALUE_REJECTED`, `SHIPMENT_NOT_EDITABLE`, `SHIPMENT_UNKNOWN`, `ASSIGNMENT_REFERENCE_UNKNOWN`) go to `order_import_rejections` and raise E1. Status only moves forward (PLANNED, then ASSIGNED, then IN_TRANSIT from the pickup service). Identical re-import is a no-op.
- Order checks (`orders/checks.py`): pure `evaluate_order` plus `run_checks`, which writes a new current `order_checks` row only when the result, failures or priority flag change. Six hard codes: `ORDER_ID_MISSING`, `ORDER_ID_DUPLICATE`, `DESTINATION_UNKNOWN_OR_INACTIVE`, `LOAD_DETAILS_MISSING`, `DRIVER_MISSING_OR_INACTIVE`, `TRUCK_MISSING_INACTIVE_OR_UNFIT`. Priority is soft: a missing value becomes NORMAL with `PRIORITY_DEFAULTED` (ops alert via outbox). A later real value clears the flag. A later import that omits a priority keeps the last real value.
- Escalation helper (`escalations.py`): `raise_escalation`, idempotent on `dedupe_key`, writes audit and outbox in the caller's transaction. Hand-off record is structured facts only.
- Escalations used: **E1** (rejected feed row, failed order check), **E2** (a booked shipment's truck becomes unfit; the booking itself is not touched), **E3** (pickup order mismatch or source conflict).
- Pickup tracking (`pickups/service.py`): `record_pickup` from `CARRIER_FEED`, `DRIVER_CHAT` or `OPS_MANUAL`. Outcomes `ACCEPTED`, `CORROBORATED`, `CONFLICT`, `ORDER_MISMATCH`. Shipment row locked (`FOR UPDATE`). Same idempotency key replays the original result. Nothing is overwritten.
- CLI `run-checks` runs the checks for every shipment. `reset-db --yes` also runs them.
- Seed result: 21 of 21 seeded orders VALID (checked against the dev DB), no priority defaulted, no rejections.

### Review outcome

An independent review found 3 major issues. All were fixed, plus minor items.

1. **Auto-resolve hid ops' in-progress work.** Fix: check escalations are auto-resolved only when OPEN and unassigned. Anything in progress or owned by an assignee is left to ops.
2. **A priority re-sent after a pickup was rejected.** Fix: a real priority value is accepted in any non-terminal status. Other planning changes after ASSIGNED are still locked.
3. **Concurrent imports of the same order created false rejections.** Fix: advisory lock per shipment in the importer, and a unique violation maps to `ORDER_ID_DUPLICATE` only on the order-reference constraint names. A duplicate on `shipments_pkey` is raised as a bug, not a bad value.

Cross-block notes for B4 and B8 are in [carry-forward.md](carry-forward.md).

## B3 — Feasibility + ETA

Brief: [B3-brief.md](../briefs/B3-brief.md). Gate: each feasibility rule has a pass and a fail case built from the real seed rows; no DB writes in B3.

### What was built

- `feasibility/facts.py`: frozen dataclasses and read-only loaders (`load_shipment`, `load_slot`, `load_slots`, `load_dock`, `load_docks`, `load_dock_events`, `load_facility`, `load_facility_facts`, `load_rules`, `load_eta_updates`, `load_facts`). No writes.
- `feasibility/rules.py`: pure rule functions, one per rule, returning reason codes. No I/O and no clock.
- `feasibility/engine.py`: `check_slot` returns `FeasibilityResult(feasible, needs_manual_approval, reasons, warnings, invalid_rule_ids)`. `evaluate_slots` checks many slots in deterministic order (start, dock, slot). This is the call B4 and B6 will use.
- `feasibility/recheck.py`: `recheck_slot` reloads the slot, its dock and that dock's events fresh, then runs the engine. B4 calls it after locking the slot.
- `eta/service.py`: pure `estimate_eta` returning `EtaEstimate(point, earliest, latest, confidence, source)`.
- Settings in `config.py` under the B3 section: `unload_fit_mode`, `eta_uncertainty_min_high/medium/low`.

**Reason codes** (full list in [detailed doc, Feasibility reason codes (B3)](../../docs/architecture/setuhaul-architecture-detailed.md#feasibility-reason-codes-b3)):
- Hard (`reasons`, make the slot infeasible): 18 rule codes (`UNLOAD_EXCEEDS_SLOT` is hard only in `WITHIN_SLOT` mode) plus 2 lookup codes (`DOCK_NOT_FOUND`, `SLOT_NOT_FOUND`).
- Warning (`warnings`, feasible): `CAPACITY_REDUCED`, `UNLOAD_EXCEEDS_SLOT` (default mode), `ETA_LOW_CONFIDENCE`.
- Needs manual approval: `AFTER_LAST_NEW_START` (feasible stays true, `needs_manual_approval` is set, and the code is also listed in `warnings`).

**ETA sources** (first match wins):

| Order | Source | Point | Confidence |
|---|---|---|---|
| 1 | Latest `eta_updates` row (driver or ops) | `declared_eta_ts` | from the row |
| 2 | `DEPARTURE_ADJUSTED` | original ETA shifted by departure delay (both ways) | MEDIUM |
| 3 | `DEPARTED_NO_PLAN` | original ETA, departed but no planned departure to measure against | MEDIUM |
| 4 | `NOT_DEPARTED` | original ETA shifted by time past planned departure | LOW |
| 5 | `ORIGINAL_PLAN` | original ETA | HIGH |

Range is point ± the width for the confidence level (0 / 15 / 30 min by default). An IN_TRANSIT truck's earliest is never before now. The planner's `latest_eta_ts` is ignored (open question Q6).

### Review outcome

An independent review ran mutation testing. It found 9 untested boundaries. 35 boundary tests were added, and no mutations survive.

Other fixes from the review:
- `REOPENED` now ends only an open-ended blocking event that started strictly earlier. A `REOPENED` at the same instant does not cancel the block (fails closed).
- A malformed `HEAVY_DOCK_REQUIRED_KG` or `LAST_NEW_START_TIME` value fails closed: a hard `RULE_CONFIG_INVALID` and an ERROR log line, not a crash or a silent pass.
- `FACILITY_INACTIVE` added as a hard rule.
- B4-facing loaders added: `load_slot`, `load_facility_facts`, `recheck_slot`.

### Seeded data findings (for ops, no data changed)

- Seeded report at 08:00: only SHP1003's booking is feasible. 13 of the 14 current bookings fail `ETA_TOO_LATE` (open questions Q5).
- SHP1005 (20 500 kg) is on D3 and SHP1014 (21 000 kg) is pending on D1. Both Jaipur docks have a 20 000 kg maximum (open question Q7).

## B4 — Capacity core

Brief: [B4-brief.md](../briefs/B4-brief.md).

- **Built:** capacity service in `src/setuhaul/capacity/` (`service.py`, `states.py`, `results.py`, `queries.py`, `invariants.py`); idempotency in `idempotency.py`; migration `0004` (`idempotency_keys`, `cancel_confirmations`, `capacity_claims.replaces_claim_id`). Holds, requests, confirm / reject, release, expiry, cancel with token, rebook swap, ops first-slot booking, each in one transaction with `audit_log` and `outbox`.
- **Done-when evidence:** state-machine tests (`test_capacity_states.py`), holds, bookings, cancel, idempotency, atomicity and seeded-claim tests (`tests/test_capacity_*.py`). Concurrency integrity test (N = 50 parallel holds → one HELD). Integrity gate `INTEGRITY_TEST_REPETITIONS=100 pytest -m integrity_gate` last recorded green at 304 passed (at B4.1).

## B4.1 — Multi-slot bookings and slot size

Brief: [B4.1-brief.md](../briefs/B4.1-brief.md). Driven by open question Q1 (answered 2026-11-26).

- **Built:** migration `0005` (`capacity_claims.booking_ref`, `run_index`, `run_length`; seeded rows backfilled as runs of 1). Slot generator `src/setuhaul/slots/generator.py` with CLI `generate-slots`. Run-aware feasibility (`check_run`, `recheck_run`, `find_runs`) in `feasibility/`. `capacity/report.py` (`booking_fit_report`) with CLI `check-bookings`. Settings `dock_turnover_buffer_min` (5), `slot_minutes_default` (15), `slot_minutes_by_facility`; `unload_fit_mode` default `WITHIN_SLOT`.
- **Done-when evidence:** `test_capacity_runs.py` and `test_capacity_slots.py` (run sizing, holds that fail on a taken middle slot, runs stopping at blocks and closing time, group rollback). Overlapping-runs integrity test `test_integrity_50_parallel_overlapping_runs_on_one_dock` in the gate; gate green at 304 passed. Seeded bookings kept and flagged, not changed.

## B5 — Timers and waiting list

Brief: [B5-brief.md](../briefs/B5-brief.md).

- **Built:** migration `0006` (`ops_alerts`). Sweeper in `src/setuhaul/sweeper/` (`runner.py` with `run_once`, `jobs.py`, `alerts.py`, `stages.py`, `waitlist_jobs.py`; CLI `sweeper`, loop or `--once`). Covers hold expiry, overdue request (E8, never cancels), cancel-prompt expiry, waiting-list offers and expiry, pickup overdue (E3), no-show, not at gate, yard wait, unload overrun, gate-out missing, driver report not recorded, driver vs staff gap, `BOOKING_UNFIT`. Waiting list in `waitlist/service.py`; the offer goes to the first driver in line whose load fits (Q9 working assumption).
- **Done-when evidence:** `test_sweeper_timers.py` (one test per timer: before, at and after the threshold, run twice), `test_waitlist.py` (offer, accept, expire, decline, WINDOW_TAKEN), `test_sweeper_runner.py` and `test_sweeper_review.py` (parallel sweepers, no duplicate action).

## B6 — Scheduling and priority reschedule

Brief: [B6-brief.md](../briefs/B6-brief.md). No migration.

- **Built:** `scheduling/ranking.py` (fit tier, then earliest start, then priority; max 3; overlap penalty). `scheduling/facility.py` (`facility_schedule`, read-only). `scheduling/moves.py` (`propose_priority_moves`, read-only, with exclusion reasons). `capacity/reschedule.py` (`priority_reschedule`, one transaction, fixed lock order, audit `PRIORITY_RESCHEDULE`).
- **Done-when evidence:** `test_scheduling_reschedule.py` (rule matrix: unloading excluded, no confirmed alternative excluded, moved today excluded, PRIORITY_DEFAULTED never moved, gate or under 60 min needs a reason, failed re-check rolls back, race with a driver hold gives one winner). `test_scheduling_moves.py`, `test_scheduling_ranking.py`, `test_scheduling_review.py`.

## B7a — Ops backend

Brief: [B7-brief.md](../briefs/B7-brief.md) (part a).

- **Built:** facility stages in `facility/service.py` (`record_step`: only the next valid step, late entry needs a reason, undo within 2 min, unexpected truck → E11, driver reports never move a stage). Auth: migration `0007` (`ops_users`, `facility_events.is_unbooked`, `details`) and `0009` (`ops_sessions`, `login_attempts`); CLI `create-user`. Ops command API `src/setuhaul/api/ops.py` (JSON under `/api/ops`). Read models in `ops_views/` (board, queues, timeline, gate). Request root-span middleware `api/middleware.py`.
- **Done-when evidence:** `test_ops_flows.py` (routing test: every trigger E1 to E11 lands in the escalation queue with its hand-off record, requests land in the approval queue; `test_ops_only_mvp_end_to_end_over_http` covers import → book → confirm → pickup → gate-in → dock-in → unload end → priority reschedule). `test_ops_api.py`, `test_facility.py`, `test_ops_review.py`.

## B7b — Ops console UI

Same brief as B7a (part b).

- **Built:** Jinja2 + HTMX routes in `web/routes.py` with templates for sign-in, orders and pickups board, approval queue, dock timeline, Gate and docks, escalation queue (screens 1–6). The shipment page (later) gained the handover-code and tracking-id panels from B10 and B13.
- **Done-when evidence:** `test_ops_ui.py` (sign-in flow, each screen renders for each allowed role, staff screens limited to the facility, redirect and 403 rules).

## B8 — Agent tools

Brief: [B8-brief.md](../briefs/B8-brief.md).

- **Built:** `src/setuhaul/agent_tools/`: 15 tools (`tools.py`), typed inputs and outputs (`schemas.py`), registry with `call_tool` and `json_schemas` (`registry.py`), `ToolContext` (`context.py`), `is_explicit_yes` (`yes.py`). Ownership check on every call. Each call runs in a span with `shipment_id`, `thread_id`, tool name and outcome. No LLM here.
- **Done-when evidence:** `test_agent_tools.py` (valid call → typed result; another driver's shipment → refused; malformed args → schema error; idempotent replay; `report_facility_status` changes no stage). Handoff records 102 tests with tracing green after the fix round.

## B9 — LangGraph conversation graph and LLM adapter

Brief: [B9-brief.md](../briefs/B9-brief.md).

- **Built:** `src/setuhaul/agent/` (`graph.py` with the node sequence from dev plan §5, `nodes.py`, `guards.py`, `state.py`, `runner.py`, `prompts/system.md` with conduct only, no booking rules). Postgres checkpointer. `src/setuhaul/llm/`: `base.py` interface, `openrouter.py`, `bedrock.py` (Converse API, guardrail hook), `fake.py` (scripted), `factory.py`. Migration `0010` (`thread_controls`). Shown windows expire after 15 min; escalations E5 (safety) and AGENT_UNRESOLVED (loop limits, LLM outage, second guard failure).
- **Done-when evidence:** `test_agent_graph.py` (path tests for each route with the scripted fake LLM, including "which load?", state re-read after an out-of-band change, checkpoint across two messages). `test_llm_adapters.py` (OpenRouter request shape, retries, key never logged; Bedrock tool and usage mapping). Scenario evals in `tests/evals/` are skipped (9) until `.env` is switched to a real model. **Not run against a live model yet.**

## B10 — Channel, orchestrator and driver chat

Brief: [B10-brief.md](../briefs/B10-brief.md).

- **Built:** `src/setuhaul/channel/` (`intake.py`: size check, de-duplication on `message_id`, rate limit (429), one message at a time per thread under an advisory lock, one graph run; `orchestrator.py`; `view.py`). Driver sign-in: `auth/handover.py` (6-digit code, stored hashed, regenerate revokes, attempt limits and lockout) and `auth/signin.py`. `api/driver.py`, `web/driver_routes.py` and driver templates. Ops: "Generate handover code" (`ops/commands.py`, `generate_handover_code`) and takeover commands. Migrations `0011` (`message_intake`, `shipment_access_codes`, `handover_attempts`, `portal_sessions`) and `0012` (truck key, vehicle bound to the session). Security review found 10 issues (XFF trust, advisory locks, session revoke on regenerate, enumeration, intake races, expiry); all fixed.
- **Done-when evidence:** `test_channel.py` (duplicate processed once, two messages on one thread in order, takeover → no LLM call and `TAKEOVER_MESSAGE`, rate limit 429, wrong code and wrong truck refused, expiry after delivery + grace, lockout and its window, regenerate). `test_driver_ui.py` (sign-in, send, reply and booking card; another driver's thread → 403; CSRF; logout revokes).

## B11 — Notifications (minimal)

Brief: [B11-brief.md](../briefs/B11-brief.md).

- **Built:** `src/setuhaul/notify/`: `relay.py` (`relay_once`: batch with `SKIP LOCKED`, retries after 30, 120, 600 s, DEAD after 4 passes → E7 with no message text), `routing.py` (routing table; consignee message carries the tracking id), `channels.py` (`DriverChatChannel` real, `FakeEmailChannel` fake, failing channel for tests), `tracking.py` (`link_for` hook). `outbox_relay` job in `sweeper/runner.py`; CLI `relay`. Migration `0013` (`notifications`, unique on outbox row, channel and recipient). `write_outbox` queues only routed events (Q12).
- **Done-when evidence:** `test_notify.py` (routing table, internal events create no outbox row, two relays in parallel send each recipient once, crash between send and status update does not resend, forced failure → retries → DEAD → one E7, one usage row per attempt with no text). `tests/e2e/test_notifications_flow.py` (6 tests, driver and consignee messages).

## B12a — Replay and spike harness

Brief: [B12-brief.md](../briefs/B12-brief.md). Runbook: [runbook.md](../../docs/dev/runbook.md).

- **Built:** `tests/e2e/` (`harness.py` with `driver_turn` as the seam, `scenarios/*.yaml` (5 scenarios), `test_replay.py`, `test_spike.py`, `test_invariants_after.py`). `src/setuhaul/hardening/checks.py` (`system_invariants`, `format_violations`). CLI `check-invariants` (exit 1 on any violation). Ops runbook `runbook.md`.
- **Done-when evidence:** 13 e2e tests pass (handoff). `system_invariants` runs after the scenarios (`test_invariants_after.py`): double bookings, priority-policy audit (moves per day, defaulted bookings never moved), escalations without a hand-off record, and (after a relay run) outbox rows not terminal.

## B12b — Re-run through intake and relay

- **Built (code in place):** `driver_turn` in `tests/e2e/harness.py` now calls `channel.intake.submit` for handover-code sessions. `system_invariants(..., relay_ran=True)` requires every outbox row to be terminal. `outbox_relay` runs the B13 tracking hook first. `INTERNAL_EVENT_TYPES` in `hardening/checks.py` is checked for fan-out.
- **Done-when evidence:** `test_notifications_flow.py` covers the Q12 regression (ops message during takeover reaches the driver; escalation reaches ops; confirmed, moved and cancelled messages reach the driver only after ops confirms).
- **Gate results:** integrity gate 304 passed; tests/e2e 19 passed; the spike is green with 2 extra `E2E_SEED` values; Q12 regression check passed. Marked Done. The full-suite run is the one remaining check.

## B13 — Customer tracking portal (minimal)

Brief: [B13-brief.md](../briefs/B13-brief.md). Decision Q13 (2026-11-26): tracking id this phase.

- **Built:** migration `0014` (`order_tracking_ids`, `tracking_lookup_attempts`). `src/setuhaul/portal/`: `tracking.py` (`TRK-XXXX-XXXX` from `secrets`, HMAC stored, one active per order, regenerate in one transaction, resolve checks revoke and expiry), `journey.py` (milestones and customer wording), `read.py` (allow-listed fields only), `ratelimit.py`. `web/portal_routes.py`: `GET /track`, `POST /track`, `POST /api/portal/track`, and two templates. Ops: masked tracking-id panel and regenerate on the shipment page (`POST /shipments/{id}/tracking-id`).
- **Deferred:** email + one-time code sign-in, `My orders`, customer admin, CLI `add-customer-user`.
- **Done-when evidence:** `test_portal_b13.py` (golden journeys: normal, delayed, rebooked with held rebook not shown until confirmed, moved for a priority load, rerouted, cancelled, on hold, no-show, delivered; scope: valid id shows only its own order, wrong, sequential, revoked and malformed ids give the same 404, no route takes a shipment id; held and requested windows never shown; the portal code names no internal tables; the (N+1)th lookup → 429; expiry; regenerate revokes the old id; ops masked panel with CSRF).

## B14a — Tracing and cost backend

Brief: [B14-brief.md](../briefs/B14-brief.md).

- **Built:** migration `0008` (`trace_spans`). `src/setuhaul/traces/` (`setup.py`, `exporter.py` (DB store, OTLP optional), `sqlhook.py` (DB time per request, statement type only), `fulfilment.py` (fulfilment cases), `queries.py`, `jobs.py` (retention: spans 30 days, usage 13 months)). `src/setuhaul/costs/` (`price_book.py`, `rollup.py`, `metrics.py` (one docstring per metric with formula and source), `budget.py`). CLI `price-book load` and `prune-traces`. `config/price_book.example.csv` has fake prices only. Infra cost prorated by month over orders active. Driver exception ends at BOOKING_CONFIRMED, BOOKING_MOVED or ESCALATION_RESOLVED; on-time grace 15 min (handoff defaults).
- **Done-when evidence:** `test_b14a_costs.py` (exact roll-up with Decimal, price change applies from its effective date, missing price shows as unpriced, infra allocation, metric tests, retention deletes only old rows, budget alerts once per day and per order and off without a threshold). `test_b14a_traces.py` (self time of a parent with two children is exact, attributes allow-listed, trace completeness for the ops flow plus one chat turn, fulfilment steps and totals exact).

## B14b — Trace explorer and cost screens

- **Built:** `web/trace_routes.py` (`/traces`, request waterfall, chat run view, order trace, `/costs`, per-order cost, price book view) and `api/trace_cost.py`. Access is a setting, `trace_cost_roles` (default `OPS_LEAD`).
- **Done-when evidence:** `test_b14b_screens.py` (OPS_LEAD 200; other roles 403; anonymous redirect; explorer filters; waterfall shows self time and escapes; chat run view shows path, tools, guards and LLM calls with no text; cost KPI and filters).
- **Known:** the nav shows "Traces" to OPS, but the page is 403 unless `trace_cost_roles` includes OPS (kept as ops leads only).

## B15 — Packaging and AWS deployment

Brief: [B15-deploy-brief.md](../briefs/B15-deploy-brief.md). Runbook: [deploy-runbook.md](../../docs/dev/deploy-runbook.md).

- **Built:** `Dockerfile` (two stages, Python 3.14 slim, non-root user `setuhaul`, `/healthz` health check; entrypoint modes `web`, `sweeper`, `relay`, `migrate`, `seed` in `docker/entrypoint.sh`, ASGI app in `docker/asgi.py`). `docker-compose.yml` (postgres, one-off migrate then seed, web, sweeper; `relay` and `otel` profiles). `scripts/local-up.sh` and `scripts/local-up.ps1` (start, wait for `/readyz`, smoke `/login` and `/`). Terraform under `infra/terraform/` (VPC, private RDS PostgreSQL 16, ECS Fargate web behind an ALB, sweeper, optional relay (off by default), ECR, Secrets Manager, least-privilege Bedrock IAM, CloudWatch, optional ADOT). Bedrock adapter passes `guardrailConfig` when configured.
- **Evidence so far:** Bedrock Converse unit tests in `test_llm_adapters.py` (request with tools, usage and guardrail mapping; no network). Image build and `terraform validate` pass (handoff).
- **Status: built, not deployed.** Not run: the compose smoke run and `terraform plan`. Not run either: `terraform apply` (the user runs it with their own credentials). `tflint` is not installed.
- **Known doc gap:** `deploy-runbook.md` and the comment in `docker/entrypoint.sh` say the relay command and `enable_relay` wait for B11. The `relay` CLI command exists now (`cli.py`). The variable still defaults to off.

## Ops console: Suggest best slot and manual slot choice

- **Built:** `GET /ops/shipments/{id}/slot-suggestions?limit=` (`scheduling/suggest.py`, reuses `free_feasible_runs` + `rank_pairs`; reasons come from the ranking factors; no-window answer lists feasibility codes such as `RUN_EXCEEDS_MAX_SLOTS`, `NO_FREE_SLOT`) and `GET /ops/shipments/{id}/slot-picker?day=` (free OPEN slots per dock). `book_initial` takes an optional `slot_count`: `_validate_target` builds exactly that many contiguous slots on one dock and `check_run` / `recheck_run` enforce minimum (`UNLOAD_EXCEEDS_SLOT`) and `max_run_slots` under the same locks. Nothing is reserved by suggesting. UI: `frontend/ops/suggest.js` on Approvals book-first cards and on the shipment page when there is no booking. A taken slot returns 409 (`SLOT_NOT_FREE`), the list refreshes.
- **Update 2026-11-29:** `assign-dock` (the shipment page's Modify) now takes `slot_count` too. Confirm still takes only a start slot, by design.
- **Not done:** a REQUESTED (unconfirmed) booking has no suggest button (use Approvals).
- **Tests:** `tests/test_slot_suggestions.py`, `tests/frontend/test_suggest_slot.py`.

## B16 — API split and static UI

Brief: [B16-api-split-brief.md](../briefs/B16-api-split-brief.md). Contract: [contracts/README.md](../../contracts/README.md).

- **Built:** an `api` service with the JSON API under `/api/v1` (typed contract `contracts/openapi-v1.json`, snapshot-tested). The ops console, the tracking portal and the trace pages are static files under `/app/*` (`frontend/`), served by a Caddy `web` service that also proxies `/api/*`. The Gradio driver chat runs under `/driver/*`. Caddy sends `Cache-Control: no-cache` under `/app/`.
- **Security:** the review's seven fixes are confirmed in code (handoff record).
- **Still open:** the full suite run alone, the 100× integrity gate, `tests/frontend/test_security_proxy.py` against the full compose stack (never run), and a re-run of `test_portal_track`. The legacy server-rendered UI (`src/setuhaul/web`) is removed only after the user confirms (M6).

## B17 — Work after B16 (2026-11-27 to 2026-11-29)

The work items are in the dev plan, section 4b. Decisions are in the architecture detailed doc, section "Design changes made during the build (2026-11-29)".

- **B17a Viewable codes, one tracking id.** Q14 answered 2026-11-27. Encrypted copies (migration 0015) and one tracking id per shipment (migration 0016). Sign-in and lookups still use the hash.
- **B17b Suggest best slot, manual slots, Modify, Cancel.** Ops only. Suggest reserves nothing; Book is the confirmation. Modify is assign-dock with `slot_count`. Cancel needs a reason and sends the driver no message (Q15).
- **B17c Scheduler merge + driver daily cap.** The user's algorithm from `dev-artifacts/reference/Scheduler/` is merged into `scheduling/ranking.py`: every dock is compared at each start, and the score is weighted (weights in Settings). `driver_daily_slot_cap` (8) is enforced in the locked claim path. Priority moves do not apply it (Q17).
- **B17d LLM tool upgrade.** `search_window_options` calls `scheduling.suggest.suggest_slots`, the same engine as the ops button. Option ids pin the dock. The bot cannot stretch a booking's end time.
- **B17e Hard delete.** Migration 0017 (`deleted_shipments`). OPS and OPS_LEAD (Q16). One transaction; audit, usage and trace history kept.
- **B17f Delivery and truck exit.** The shipment-page panel shows the six official steps and the driver's reports, labelled "not official". Ops-only catch-up records missed steps as late entries in one transaction (Q18 covers the driver message it sends).
- **B17g AWS deploy files.** Terraform in `infra/terraform`, scripts in `scripts/`. The user runs `terraform plan` and `apply` with their own credentials.
- **Console and repo.** Flash banner at the top, theme-aware date and time pickers, responsive delete form and Board actions, heartbeat-based sweeper health check. Non-build material moved to `dev-artifacts/`.

**Known limits** (also in [docs/dev/runbook.md](../../docs/dev/runbook.md)): the priority move skips the daily cap; the waiting-list join ignores the dock; alternatives after a failed hold carry no dock; the booking line on the shipment page is blank after completion; STAFF cannot open the shipment page; a catch-up sends the normal unloading-finished message; the sweeper test teardown logs a trace export error.

## Changelog

- 2026-11-24: B1 marked Done. B2 and B3 marked In progress.
- 2026-11-24: B2 marked Done (68 tests). B3 marked Done (102 tests). B4 marked In progress. Phase 1 status recorded.
- 2026-11-24: B1 review detail added (2 gaps). B2 and B3 "What was built" and "Review outcome" sections added.
- 2026-11-26: Docs sync pass. B4, B4.1, B5 to B15 recorded (sections and status table). B4 and B4.1 marked Done (integrity gate 304 passed at B4.1). B12b marked In progress: verify. B15 marked built, not deployed (compose smoke run and `terraform plan` not run). Design changes recorded in the architecture docs: multi-slot runs and slot size, handover-code sign-in, tracking-id customer access this phase, minimal B11, B12a/b split, B15 deploy files.
- 2026-11-26: B12b marked Done (integrity gate 304 passed, tests/e2e 19 passed, spike green with 2 extra seeds, Q12 regression check passed). Full-suite run is the one remaining check.
- 2026-11-29: B16 and B17a to B17g recorded (status table, sections above, dev plan §4b, architecture 2026-11-29 section, open questions Q15 to Q18). Docs were checked against the code; no tests were run in this docs pass. Full suite (alone) and the 100× integrity gate are still to run. Architecture HTML Mermaid copies re-synced from the markdown (m2, m6c and m6d had drifted).
