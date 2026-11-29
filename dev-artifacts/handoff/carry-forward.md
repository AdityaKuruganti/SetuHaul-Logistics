# Carry-forward notes for later blocks

Facts learned in earlier blocks that later briefs must respect.

## From the B1 review (for B3, B4, B6)
- `v_slot_availability` is the supplied view and reads **only** `appointments`. A slot with a HELD claim shows as AVAILABLE. Availability for search, hold and ranking must come from `capacity_claims` (active statuses HELD / REQUESTED / CONFIRMED / IN_PROGRESS) plus slot status and dock events. Never use the view for this.
- `appointments` and `capacity_claims` have independent unique indexes. Every appointment write must go through the capacity service's claim path in the same transaction. Nothing writes `appointments` directly.
- The partial unique indexes are **not deferrable**. In a rebook swap, cancel the old claim and appointment **before** confirming the new ones, inside one transaction.
- Map a DB error to `WINDOW_TAKEN` only on SQLSTATE 23505 with the expected constraint name (helper `db.is_unique_violation`). Never map on `IntegrityError` alone, because the append-only triggers raise 23000 and FK errors raise 23503.
- Connection pool settings live in config. Size them for the 50-parallel-holds integrity test.
- The `price_book` exclusion treats NULL and '' as the same provider, model or channel.

## From the B2 review (for B4, B8)
- B4's claim transaction must lock the shipment row (`FOR UPDATE`) and read the current `order_checks` row (`FOR SHARE`), so a concurrent driver or truck change can't slip between the check and the hold. `run_checks` locks the shipment row first.
- Import rows take `pg_advisory_xact_lock(hashtext('shipment:<id>'))`. Escalation keys starting `E1:CHECK:` / `E2:CHECK:` belong to the order checks and are auto-resolved by them. B4 must use its own key prefixes.
- A planning change to `destination_facility_id` on an ASSIGNED order with a live appointment is not flagged anywhere yet. B4 should treat a booking whose slot facility ≠ the shipment's destination as needing ops (escalation), never silently keep it.
- `pickup_events.reported_order_reference` is driver free text, truncated to 64 characters on storage. B8 must validate its format.

## From the B3 review (for B4, B6)
- Under `unload_fit_mode = START_WINDOW`, an unload can run past its slot's end and into the next slot on the same dock. The claim index protects slot rows, not the dock's real timeline. B6's ranking must score that overlap (and B4 may warn about it). Nothing in B3 checks it.
- B4 must re-check the slot it locks with fresh dock events (`recheck_slot`), not reuse the unlocked pre-read.
- `REEFER_REQUIRED` is a physical rule and applies whether or not RULE003 is active (Gurugram has a reefer dock but no RULE003 row).

## From B4.1 (multi-slot runs) — mandatory for B5, B6, B7, B8 and later
- **One booking is a run**: k consecutive slots on one dock. The claim rows share a `booking_ref` (= the primary row's `claim_id`). Only the primary (`run_index = 0`) carries the appointment, the idempotency key and `replaces_claim_id`. The appointment's slot is the run's first slot. Pass the primary `claim_id` around as "the booking".
- The fit rule (user decision, Q1): `expected_unload_min + dock_turnover_buffer_min (5)` must fit in the run. `unload_fit_mode` defaults to `WITHIN_SLOT`.
- Changed signatures:
  - `hold_window[_in_tx](…, facility_id, window_start, window_end=None)`: the run length comes from the load.
  - `confirm_booking[_in_tx](…, target_start_slot_id=)`, `reassign_booking[_in_tx](…, target_start_slot_id=)` and `book_initial[_in_tx](…, start_slot_id=)`.
  - `CapacityResult` has `slot_count` and `slot_ids`; `window_start` / `window_end` are the run's.
  - `WindowOption` has `slot_count`, and `search_windows` returns one option per feasible run start.
- New: `feasibility.check_run`, `recheck_run`, `build_run`, `find_runs`; `capacity.queries.evaluate_runs`, `runs_at`; `slots.generate_slots` + CLI `generate-slots`; `capacity.report.booking_fit_report(conn, now)` + CLI `check-bookings`. New settings: `dock_turnover_buffer_min`, `slot_minutes_default`, `slot_minutes_by_facility`, `hold_lock_retries`, `hold_lock_backoff_ms`.
- **Seeded bookings are kept and flagged** (user decision). 9 seeded CONFIRMED / REQUESTED bookings don't fit the new rule. **B5's sweeper raises an ops alert `BOOKING_UNFIT`** for each, using `booking_fit_report` (structural reasons only), and **B7's board and dock timeline show it**.
- Waiting list and priority reschedule work on runs. A window = a run start at a facility. A run for one shipment may be longer or shorter than another's. **B6:** the priority load P needs a run starting at the moved booking N's start on N's dock, and that run must fit P's load once N's whole run is freed. If it doesn't fit, N is not a candidate (excluded with a reason).
- **Lock order:** idempotency advisory lock → shipment rows (sorted) → booking rows → slot rows in ascending `(slot_start_ts, slot_id)`.
- The integrity gate is now `INTEGRITY_TEST_REPETITIONS=100 pytest -m integrity_gate` (202 tests, about 5 min).

## From B7a (pending fixes routed to B4.1 and B5 review rounds)
- `facility_events.is_unbooked` marks an unexpected-truck gate-in. Every reader of official gate-in must add `AND NOT is_unbooked`: B4 `_cancel_block_reasons`, B5 `sweeper/stages.py`, and any later reader (B13 journey, B14 metrics).
- Shipment stage `WAITING` is never set; AT_GATE covers the yard.
- Ops/facility commands store idempotent results under `idempotency_keys` with prefix `b7:`.
- (from B6, for the B4.1 fix round) `capacity/reschedule.py` registers `S.ALLOWED["priority_reschedule"]` and adds `priority_reschedule` to 3 `states.TRANSITIONS` entries at import time. Move these into `states.py` / `service.py` permanently.
- **Migration numbers (several blocks run in parallel):** take the **next free number at the moment you create the file**, with `down_revision` = the current `alembic heads`. Re-check that there is a single head before you report. If another agent took the number, renumber yours. Expected: B14a `trace_spans` and B7a `ops_sessions` + login attempts take 0008 / 0009 in whichever order they land; B9 `thread_controls` takes the next one.
- Seeded `facility_checkins` are back-filled into `facility_events` at seed time, so the in-flight trucks (SHP1002 at a dock, SHP1003-1005 in the yard) appear on the gate screen.

## From the B6 review (for B11, B13, B14)
- `BOOKING_RELEASED_FOR_MOVE` is **internal**: never fan it out to drivers. B11 fans out only `BOOKING_MOVED` and `BOOKING_CONFIRMED` for a reschedule.
- `audit_log` rows on a moved shipment carry `priority_shipment_id` and ops free-text reasons. **No driver-, customer- or portal-facing code may read `audit_log`** (B10, B13). B14 may read it for internal ops-lead screens only.

## From B8 (for B9)
- Entry point: `agent_tools.call_tool(ctx, name, raw_args)` never raises. `registry.json_schemas()` binds the tools to the LLM, and `registry.llm_view(name, output)` is the only output the LLM sees (it hides the cancel token).
- B9 fills `ToolContext`:
  - `explicit_yes`, from `is_explicit_yes` on the current driver message;
  - `pending_cancel_token`, kept in graph state;
  - `shipment_id`, the load the thread is bound to;
  - `recent_tool_results`.
- `encode_option_id` / `decode_option_id` are exported for the `shown_options` guard.
- Tools meter themselves (`agent_tool` / `tool_call`). B9 meters only its LLM calls and graph nodes.
- Tool output times are in facility local time, so the HH:MM guard compares against those.
