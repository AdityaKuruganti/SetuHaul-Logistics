# B6 — Scheduling + priority reschedule: build brief

Source of truth: `CLAUDE.md` ("Priority" and "Priority reschedule" rules); dev plan §4 (B6 row); `docs/architecture/setuhaul-architecture.md` §9a–9b; `docs/architecture/setuhaul-architecture-detailed.md` View 5 + "Priority reschedule rules", design choice #8 and #15; `dev-artifacts/handoff/carry-forward.md` (dock-overlap note). Builds on B1–B4 (capacity service internals and locking path, B3 feasibility, B2 order checks / `priority_defaulted`).

**Done when (automated tests):** every row of the §9b rules has a test; the rule matrix passes: unloading excluded; no confirmed alternative excluded; moved today excluded; **priority defaulted excluded**; at gate / under 60 min only with a written reason; any failed re-check → **full rollback** (proven).

**No migration in B6** (B5 owns 0006, running in parallel). Count moves from `audit_log` (action `PRIORITY_RESCHEDULE`, per moved shipment, per facility-local day).

## 1. Option ranking (`src/setuhaul/scheduling/ranking.py`)
`rank_options(windows, shipment, settings) -> list[RankedOption]` over B4's `search_windows` output, trimmed to `max_options_shown` (3). Sort key: **fit tier** (no warnings < warnings < needs manual approval) → **earliest start** → **priority** (meaningful when ranking (shipment, window) pairs facility-wide; a no-op for one shipment's options). Fit warnings include B3's warnings and an **overlap penalty** when the unload would run past slot end into the next active claim on that dock (carry-forward). Each option carries a transparent `score` dict (components) so ops and the agent can explain it. Pure function + a read-only helper that gathers the inputs.

## 2. Facility schedule (`scheduling/facility.py`)
`facility_schedule(conn, facility_id, now)` — read-only: every truck relevant to the facility today (in dock = fixed, yard waiting early / late, in transit with latest ETA, confirmed and pending bookings, blocked slots, dock events) → a proposed sequence per dock with a transparent score (dispatch rule: fit → earliest ETA → priority desc). In-progress unloads are fixed. This is advice for ops; it never writes.

## 3. `propose_priority_moves(conn, priority_shipment_id, facility_id, now, settings)` — read-only
For a HIGH / CRITICAL shipment P with no feasible free window, list candidate bookings N that could give P a slot:
- N's slot is feasible for P (B3, P's ETA), N is CONFIRMED (not IN_PROGRESS), N's priority strictly lower than P's.
- **Excluded** (returned with an `excluded_reason` so ops can see why): `IN_PROGRESS` / unloading; `PRIORITY_DEFAULTED` on N's current check; no free feasible **alternative** slot for N (from the earliest feasible time for N's ETA, at the same facility); already moved `max_moves_per_booking_per_day` times today.
- **Needs written reason** (`needs_reason=True`): N's truck at the gate / in the yard (gate-in recorded) or `slot_start − now < reschedule_notice_min` (60).
- Ranking (transparent score): lower priority first → no reason needed first → smallest delay for N (alternative start − current start) → later N ETA first. Each candidate includes its proposed alternative slot (earliest feasible).

## 4. `priority_reschedule(...)` — the one write (in `src/setuhaul/capacity/` next to B4's operations, reusing its locking, idempotency runner, connection-level transition functions and ledger helpers — B4's public ops own their transaction, so compose from its conn-level layer, never call two Engine-level ops in sequence)
Inputs: ops actor (refuse non-OPS), `priority_shipment_id` (P), `moved_claim_id` (N's CONFIRMED claim), `alternative_slot_id` (for N), optional `reason` (text, required when needed), `idempotency_key`.
**One transaction:**
1. Lock both shipment rows and all involved slots **in a fixed order** (sorted ids) to avoid deadlocks.
2. Re-check everything under lock: P's order VALID and priority > N's; N not defaulted, not IN_PROGRESS, moves today < limit; reason present if at gate / under 60 min; N's alternative slot free and feasible for N (`recheck_slot`); N's current slot feasible for P (`recheck_slot`).
3. N: cancel old appointment (CANCELLED, `cancellation_reason = PRIORITY_RESCHEDULE`, `is_current = false`) and old claim **first**, then new claim + appointment CONFIRMED on the alternative slot (`replaced_appointment_id` = old, `replaces_claim_id`, `booking_source MANUAL_OVERRIDE`).
4. P: release / cancel any HELD, REQUESTED or CONFIRMED claim P already has (CONFIRMED → CANCELLED `REBOOK_SWAP`, linked), then claim + appointment CONFIRMED on N's old slot (`booking_source MANUAL_OVERRIDE`).
5. `audit_log` action `PRIORITY_RESCHEDULE` (who, reason, P, N, from/to slots), outbox `BOOKING_MOVED` for N (payload: new window, dock, arrive-by, reason code `RESCHEDULED_BY_FACILITY` — never P's identity or priority) and `BOOKING_CONFIRMED` for P.
Any failed check → refuse with a typed reason and **nothing changes**. Idempotent replay returns the original result.

## Tests (real PostgreSQL, FakeClock)
Rule matrix: one test per exclusion / needs-reason row (pass and fail), using seeded and synthetic bookings (e.g. SHP1009 CRITICAL vs SHP1014 / NORMAL / LOW bookings at Jaipur). Happy path end state (N moved with a confirmed alternative, P confirmed on N's old slot, both history rows, audit + outbox). Rollback: force a failure after step 3 (e.g. alternative slot taken by a concurrent hold just before commit, or a monkeypatched failing re-check for P) → every row unchanged. Concurrency: priority_reschedule racing a driver `hold_window` on the alternative slot → exactly one wins, no double booking. Moves-per-day limit across the local-day boundary. Ranking: deterministic order, fit tiers, overlap penalty, max 3. Invariant check after every test.

## Out of scope
API / UI (B7), chat escalation of PRIORITY_NO_WINDOW (B8), notifications (B11).
