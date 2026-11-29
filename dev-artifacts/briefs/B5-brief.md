# B5 — Timers + waiting list: build brief

Source of truth: `CLAUDE.md`; dev plan §4 (B5 row); `docs/architecture/setuhaul-architecture.md` §11 (timers) and §6e (gate / yard alerts); `docs/architecture/setuhaul-architecture-detailed.md` View 2 "Alerts raised by the sweeper", View 3 (waiting list), View 6 (WAITLISTED / OFFERED, HELD → EXPIRED, REQUESTED overdue, NO_SHOW), "Proposed defaults"; `dev-artifacts/handoff/carry-forward.md`. Builds on B1–B4 (capacity service: `expire_hold`, `hold_window`, `mark_no_show`; escalations; ledger).

**Done when (automated tests):** every timer in architecture §11 is covered with a fake clock: advance time, assert state. Waiting list: slot freed → offer → accept / expire → next in line.

## Migration 0006
`ops_alerts` (`alert_id`, `alert_type`, `shipment_id` FK nullable, `facility_id` FK, `dock_id` FK nullable, `raised_at`, `cleared_at` nullable, `details` jsonb (structured, no free text), `dedupe_key` unique). One open alert per condition; it clears itself when the condition is resolved (e.g. dock-in recorded). Alert types: `NOT_AT_GATE`, `LONG_YARD_WAIT`, `UNLOAD_OVERRUN` (+ `NEXT_BOOKING_AT_RISK` on the following booking on that dock), `GATE_OUT_MISSING`, `DRIVER_REPORT_NOT_RECORDED`, `DRIVER_STAFF_TIME_GAP`, `PICKUP_OVERDUE` (board alert; also escalation E3). Alerts are for the board (B7); they are not escalations, except where stated.

## Sweeper (`src/setuhaul/sweeper/`)
**The sweeper is capacity-critical.** An unexpired-but-unswept HELD claim keeps its slot blocked, so hold expiry must run on every sweep. Idempotency keys for sweeper calls must identify the attempt, not just the claim (e.g. `sweep:expire:<claim_id>:<expires_at>`). B4 doesn't store transient refusals such as `NOT_EXPIRED`, but keep keys attempt-specific anyway. Use B4's connection-level `*_in_tx` functions when a job must change a claim and write something else in one transaction.

`run_once(engine, clock, settings) -> SweepReport` runs every job; each item in its own transaction; rows picked with `FOR UPDATE SKIP LOCKED` so two sweepers never double-process (test two parallel `run_once`). CLI `python -m setuhaul.cli sweeper --interval <s>` (interval from config) loops `run_once` with `SystemClock`. Every action: audit + outbox in the same transaction, spans with `shipment_id`. All thresholds from `config.py` (most already exist from B1).

| Job | Condition | Action |
|---|---|---|
| Hold expiry | HELD and `now ≥ expires_at` | `capacity.expire_hold` → EXPIRED, outbox `SLOT_FREED` |
| Overdue request | REQUESTED and `now ≥ requested_at + request_overdue_min` | escalation **E8** once (dedupe); **never** cancels or changes the claim |
| Cancel prompt expiry | unused `cancel_confirmations` past `expires_at` | mark expired (add `expired_at` or similar), outbox `CANCEL_PROMPT_EXPIRED` (chat later says "No changes made") — booking untouched |
| Waiting-list offers | see below | |
| Pickup overdue | shipment PLANNED / ASSIGNED, current check VALID, `now ≥ planned_departure_ts + pickup_overdue_min`, no ACCEPTED pickup event, no `actual_departure_ts` | escalation **E3** (`PICKUP_OVERDUE`) once + alert `PICKUP_OVERDUE`; cleared when a pickup is accepted |
| No-show | CONFIRMED claim, no gate-in (no `facility_events` GATE_IN, no `facility_checkins.gate_in_ts`), `now ≥ slot_start + grace` (`NO_SHOW_GRACE_MIN` facility rule if active, else `facilities.checkin_grace_min`) | `capacity.mark_no_show`, outbox `NO_SHOW` (ops rebooks via the approval queue in B7) |
| Not at gate | CONFIRMED, `now ≥ slot_start − arrive_by_buffer_min`, no gate-in | alert `NOT_AT_GATE` (cleared on gate-in or no-show) |
| Long yard wait | gate-in, no dock-in, `now ≥ gate_in + yard_wait_alert_min` | alert |
| Unload overrun | dock-in (or unload start), no unload end, `now ≥ dock_in + expected_unload_min + unload_overrun_min` | alert + `NEXT_BOOKING_AT_RISK` alert for the next active claim on the same dock |
| Gate-out missing | unload end, no gate-out, `now ≥ unload_end + gate_out_missing_min` | alert |
| Driver report not recorded | `driver_facility_reports` row (GATE_IN / DOCK_IN / DELIVERED→UNLOAD_END) with no matching staff `facility_events` step after `driver_report_unrecorded_min` | alert |
| Driver vs staff gap | both exist and differ by more than `driver_staff_gap_min` | alert (kept as evidence; does not clear) |

Official stage times come from `facility_events` (not undone; latest per step) with `facility_checkins` as fallback for seeded rows. **The sweeper never moves a facility stage** — it only reads them.

## Waiting list (`src/setuhaul/waitlist/service.py`)
- `join_waitlist(shipment_id, facility_id, window_start, window_end, idempotency_key)` → WAITING with its position (FIFO by `joined_at`, id). Refuse with `WINDOW_AVAILABLE` if the window currently has a free feasible slot for this shipment (the caller should hold instead), `ORDER_NOT_BOOKABLE` like B4, `ALREADY_WAITING` on duplicates (existing partial unique index).
- `leave_waitlist(entry_id)` → CANCELLED.
- Sweeper job `process_waitlists`: for each window with WAITING entries and no current OFFERED entry, if a free slot in the window is feasible for the first in line (B3 + claims), make the offer: OFFERED, `offer_expires_at = now + waitlist_offer_min`, `offered_slot_id` (informational — **an offer reserves nothing**), outbox `WAITLIST_OFFER`. If the window is no longer feasible for that shipment (e.g. new ETA), mark the entry EXPIRED with reason `NOT_FEASIBLE`, outbox, and move to the next.
- Offer expiry (sweeper): OFFERED and `now ≥ offer_expires_at` → EXPIRED, next in line gets an offer in the same run.
- `accept_offer(entry_id, idempotency_key)`: entry OFFERED and not expired → `capacity.hold_window(...)` for that window → HELD → entry ACCEPTED (same transaction where possible; if the hold returns `WINDOW_TAKEN`, the entry goes back to WAITING keeping its place and the result says so). Expired offer → `OFFER_EXPIRED`.
- `decline_offer(entry_id)` → DECLINED; next in line is offered on the next sweep (or immediately — document).
- Entries for shipments that become CANCELLED / COMPLETED or get a confirmed booking in that window → CANCELLED by the sweeper.

## Tests (real PostgreSQL, FakeClock)
One test per timer row: before threshold nothing happens, at/after it the action happens exactly once (run the sweeper twice), and the clearing condition clears alerts. Hold expiry frees the slot and the waiting list offers it. Offer → accept (HELD), offer → expire → next driver offered, offer → decline → next, accept after a competing hold took the slot → `WINDOW_TAKEN` and back to WAITING. Overdue request is escalated once and the claim is still REQUESTED. No-show uses the facility rule grace (Jaipur 30, Gurugram 20). A driver report never changes a stage. Two sweepers in parallel → no duplicate escalations, alerts or offers. Invariant check (no double booking) after every test.

## Out of scope
Recording facility events (B7), notifications delivery (B11), chat tools (B8).
