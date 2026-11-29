# B12 — End-to-end replay, spike + hardening: build brief (priority after B14)

Source of truth: `CLAUDE.md` (no double booking; ops confirms; priority rules; trace + meter); dev plan §4 (B12 row), §6 (layer T6), §7 (Phase 5 gate); architecture §7 (two drivers, last slot), §8 (breakdown), §9 (priority load); `carry-forward.md` (lock order, `BOOKING_RELEASED_FOR_MOVE` internal, `AND NOT is_unbooked`). Builds on B2–B9 and B14 (`trace_spans`, metrics). B10 / B11 are used **when present** (see staging below).

**Done when (automated, marker `e2e`):**
- Spike replay (20–35 driver messages in 30 simulated min, fake LLM) ends with **0 double bookings**, **0 priority-policy violations**, every escalation has a hand-off record.
- The data-package scenario replay passes (ops-only MVP flow + chat flows).
- Every replayed order has a complete trace (B14 completeness check) and a cost summary.
- `docs/dev/runbook.md` written (ops runbook, not deploy — deploy is `B15` / `deploy-runbook.md`).

**Staging (so B12 is not blocked by B10 / B11):** B12a now: drive messages through one `driver_turn(engine, clock, thread_id, text, message_id)` seam that calls the B9 graph directly. When B10 lands, the seam switches to B10 `intake.submit(...)` (one-line change) and B12b re-runs the spike through it and through the B11 relay. Both runs use the same scenario files.

## Files
- `tests/e2e/` (new): `harness.py` (seed reset, FakeClock, scripted fake LLM per scenario, `driver_turn`, ops actions via B7a `ops/commands.py`, sweeper via `sweeper.runner.run_once`), `scenarios/*.yaml` (data-driven steps: at time T, driver X says / ops does / sweeper runs; expected DB end state), `test_replay.py`, `test_spike.py`, `test_invariants_after.py`.
- Reuse: `capacity/invariants.py` (double-booking + run invariants), B6 policy checks (moves per day, PRIORITY_DEFAULTED never moved, under-60-min reason), `costs/` from B14, `tracing` spans.
- `src/setuhaul/hardening/checks.py` (new, small): `system_invariants(conn) -> list[Violation]` wrapping the existing invariant queries + priority-policy audit + "escalation without hand-off record" + "outbox row not terminal after relay". CLI `check-invariants` (exit code ≠ 0 on any violation) — reused by B15 smoke.
- `docs/dev/runbook.md`.

## Tasks
1. Harness + seam as above; fake LLM scripted per step to the "correct" tool path (re-use B9 `ScriptedFakeModel`).
2. Replay scenarios from the data package: ops-only MVP (import → book first slot → confirm → pickup → gate-in → dock-in → unload end → priority reschedule); delay → hold → request → ops confirm; two drivers / last slot; breakdown "cancel it" (swap first, YES path); critical load with no window → E4 escalation; seeded in-flight trucks SHP1002–SHP1005.
3. Spike: 30 messages across ≥ 8 drivers in 30 simulated min, ≥ 5 competing for the same last run; run turns **in parallel threads** (real concurrency, max workers from config) interleaved with sweeper ticks and ops confirms. Seeded RNG; seed printed on failure.
4. After every scenario: `system_invariants` must be empty; assert drivers / customers never received `BOOKING_RELEASED_FOR_MOVE` and no reply said "confirmed" without a CONFIRMED row.
5. Hardening pass (fix only what the replay finds; anything touching capacity goes to a `dev-worker` with its own test). Record findings in the runbook "known limits".
6. Runbook: start / stop, sweeper, reset-db, check-invariants, check-bookings, what each ops alert / escalation trigger means and the first action, how to find a request in the Trace explorer by request id, budget alerts.

## Rules that apply
Code decides capacity (harness never writes claims directly; only services); ops confirms every booking (spike asserts nothing becomes CONFIRMED without an ops actor in `audit_log`); trace with `shipment_id` (completeness asserted); config not constants (spike size, workers, window → `settings.e2e_*` or test params).

## Do NOT touch
Capacity / reschedule logic except a reviewed fix with a failing test first; `SetuHaul_Data_Package/`; B9 prompts.

## Token budget
Develop against one scenario at a time (`pytest tests/e2e -k <name>`). Spike runs once per change at full size. One full suite + `INTEGRITY_TEST_REPETITIONS=100 pytest -m integrity_gate` at the end of the block. Review: only `hardening/checks.py` and any capacity fix.
