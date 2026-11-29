# B4 — Capacity core: build brief

Source of truth: `CLAUDE.md`; dev plan §4 (B4 row) and §7 (Phase 1 gate); `docs/architecture/setuhaul-architecture-detailed.md` View 3 (concurrency), View 4 (rebook / cancel rules), View 6 (state machine + "States, where they live"); `dev-artifacts/handoff/carry-forward.md` (**mandatory**). Builds on B1 (schema, `db.is_unique_violation`), B2 (`order_checks`, `escalations.raise_escalation`), B3 (`feasibility.engine`, `eta.service`).

**Done when (automated tests):**
- State-machine tests for **every** transition in View 6 (legal ones succeed with the right side effects; illegal ones raise `InvalidTransition` and change nothing).
- **Concurrency integrity test:** N = 50 parallel `hold_window` calls on a window with exactly one free compatible slot → exactly 1 HELD, 49 `WINDOW_TAKEN`, invariant queries return zero rows. Green **repeated 100×** (parametrised; the default suite may run fewer repetitions via a setting, but the 100-run gate must be run and reported).
- Retry with the same idempotency key → the same result, no second claim.
- **Zero double bookings** in every test (shared invariant check fixture runs after each test).

## Module
`src/setuhaul/capacity/` — `service.py` (operations), `states.py` (allowed transitions table), `results.py` (typed result objects), `queries.py` (read-only search). **All booking rules live here.** No LLM, no FastAPI routes (B7/B8 call these functions).

Every write operation: one DB transaction; takes `clock`, `settings`, `actor` (`actor_type` DRIVER / OPS / SYSTEM, `actor_ref`), and `idempotency_key`; writes `audit_log` + `outbox` in the same transaction; runs inside `tracing.start_span(..., shipment_id=...)`. Ops-only operations check `actor_type == OPS` in code. Every operation refuses a shipment whose current `order_checks` row is not VALID (PRIORITY_DEFAULTED is still VALID) or whose status is CANCELLED / COMPLETED → `ORDER_NOT_BOOKABLE` with the reason.

## Migration 0004
- `idempotency_keys` (`key` PK, `operation`, `request_hash`, `response` jsonb, `created_at`). Same key + same request → stored response; same key + different request → `IDEMPOTENCY_KEY_REUSED`. Stored in the operation's transaction on success; for outcomes that roll back (e.g. `WINDOW_TAKEN`) store it in a short follow-up transaction.
- `cancel_confirmations` (`token` PK, `claim_id` FK, `shipment_id` FK, `actor_ref`, `created_at`, `expires_at`, `used_at`).
- `capacity_claims.replaces_claim_id` nullable FK (rebook swap link).

## Windows
A **window** = (`facility_id`, `window_start`, `window_end`) equal to a slot's start/end (60-min slots; 90-min on the heavy dock). A hold pins **one** compatible free slot in that window. "Free" = `slot_status OPEN` and no active claim (HELD / REQUESTED / CONFIRMED / IN_PROGRESS) — never `v_slot_availability`.

## Operations

| Operation | Who | Transition | Notes |
|---|---|---|---|
| `search_windows(shipment_id, after, before=None)` | any | — (read only, no locks) | ETA from B3; feasible windows with ≥1 free feasible slot, sorted by start; each with warnings / `needs_manual_approval`. B6 ranks and trims to `max_options_shown` |
| `hold_window(shipment_id, facility_id, window_start, window_end)` | driver / system | → HELD | See algorithm below. If the shipment already has a HELD claim: release it (RELEASED, "picked another window") in the same txn. If it has a REQUESTED claim → `REQUEST_PENDING`. `expires_at = now + hold_ttl_min` |
| `release_hold(claim_id)` | driver | HELD → RELEASED | |
| `expire_hold(claim_id)` | system | HELD → EXPIRED (only if `now ≥ expires_at`) | B5's sweeper calls this; outbox `SLOT_FREED` |
| `request_booking(claim_id)` | driver | HELD → REQUESTED | Expired hold → mark EXPIRED, return `HOLD_EXPIRED`. Re-check feasibility with latest ETA; failure → RELEASED + `NOT_FEASIBLE` (reasons). Creates `appointments` row PENDING_CONFIRMATION, `booking_source` DRIVER_CHAT; if the shipment has a current CONFIRMED booking (rebook) the new appointment has `is_current = false`, `replaced_appointment_id` = old, claim `replaces_claim_id` = old claim. Outbox `BOOKING_REQUESTED` (approval queue) |
| `confirm_booking(claim_id, target_slot_id=None)` | **ops** | REQUESTED → CONFIRMED | Optional dock reassignment or reroute: lock target slot `FOR UPDATE`, must be free + feasible, move claim + appointment to it (reroute to another facility also updates `shipments.destination_facility_id`, audited). Rebook swap: **first** cancel the old appointment (CANCELLED, `REBOOK_SWAP`, `is_current = false`) and old claim (CANCELLED), **then** confirm the new (`is_current = true`) — indexes are not deferrable. Outbox `BOOKING_CONFIRMED` (payload: window, dock, arrive-by = start − `arrive_by_buffer_min`) and `SLOT_FREED` for the old slot |
| `reject_booking(claim_id, reason)` | **ops** | REQUESTED → REJECTED | Appointment REJECTED, `is_current = false`; any old confirmed booking untouched |
| `book_initial(shipment_id, slot_id)` | **ops** | [*] → CONFIRMED | Only when the shipment has no active booking; lock slot, feasibility check; appointment CONFIRMED, `booking_source` PLANNER |
| `prepare_cancel(claim_id)` | driver | — | Allowed for REQUESTED, and CONFIRMED before slot start with no gate-in recorded. Otherwise (slot started, IN_PROGRESS, truck at gate) → `ESCALATE` + escalation **E9**. Returns token (`cancel_token_min`), impact summary |
| `cancel_booking(token, explicit_yes: bool)` | driver | REQUESTED / CONFIRMED → CANCELLED | Token must exist, be unexpired, unused, same actor and claim, and `explicit_yes is True` (computed in code by the caller, never the LLM). Appointment CANCELLED `DRIVER_CANCEL`, `is_current = false`; outbox `SLOT_FREED`; if the shipment is still live with no other active booking → escalation **E9**. Token marked used |
| `start_unloading(claim_id)` / `complete(claim_id)` | system (B7 gate events) | CONFIRMED → IN_PROGRESS → COMPLETED | Appointment status follows |
| `mark_no_show(claim_id)` | system | CONFIRMED → NO_SHOW | Appointment NO_SHOW, `is_current = false` |
| `cancel_for_shipment(shipment_id)` | system / ops | active → CANCELLED | `SHIPMENT_CANCELLED` (order cancelled upstream) |

Overdue REQUESTED (30 min) never auto-cancels — that is B5's escalation, not a transition here.

## Hold algorithm (View 3)
In one transaction: lock the shipment row `FOR UPDATE` (serialises one shipment's requests) → check order → compute ETA and the feasible slot ids in the window via B3 (reads) → `SELECT slot_id FROM appointment_slots WHERE slot_id = ANY(:feasible) AND slot_status = 'OPEN' AND NOT EXISTS (active claim) ORDER BY <dock_code> FOR UPDATE SKIP LOCKED LIMIT 1` → none: `WINDOW_TAKEN` (+ fresh alternatives from `search_windows` after rollback) → re-check the locked slot with fresh dock events via B3's `recheck_slot` (if it now fails, try the next candidate) → insert HELD claim. For `confirm_booking` with a reroute, use B3's `load_facility_facts` for the target facility. A unique violation on `ux_active_claim_per_slot` (checked with `db.is_unique_violation(exc, "ux_active_claim_per_slot")`, never `IntegrityError` alone) → `WINDOW_TAKEN`. Explain in a code comment why the unique index is still needed under READ COMMITTED (the NOT EXISTS subquery can see a stale snapshot after a row lock wait).

## Tests (real PostgreSQL, FakeClock, threads with their own connections for concurrency)
- Fixture factory for synthetic VALID shipments (50+ with drivers/vehicles) at a facility, and a helper to leave exactly one free compatible slot in a window.
- Invariant queries (run after every test): no slot with > 1 active claim; no shipment with > 1 HELD/REQUESTED or > 1 CONFIRMED/IN_PROGRESS; no appointment active without a matching active claim on the same slot; no current active appointments > 1 per shipment.
- Every row of View 6 / the operations table, legal + illegal; expiry boundary (`now == expires_at`); idempotency replay for every write op and key reuse with a different request; swap: old booking stays CONFIRMED until the new one is confirmed, then old CANCELLED `REBOOK_SWAP` in the same transaction; reject leaves the old booking; cancel without token / expired token / used token / `explicit_yes=False` / other driver → refused, booking unchanged; cancel after slot start → E9 escalation, no change; INVALID order refused for hold, request, confirm, book_initial; audit + outbox rows present and rolled back with the transaction; integrity test N=50 × 100 (report wall time) and also 50 parallel holds spread over a window with 3 free slots → exactly 3 HELD.
- Seed sanity: existing seeded claims behave (e.g. `confirm_booking` on seeded REQUESTED claims for APT1013A/APT1014A works or is refused for a stated reason).

## Out of scope
Waiting list and sweeper (B5), ranking and priority reschedule (B6), API/UI (B7), chat tools (B8).
