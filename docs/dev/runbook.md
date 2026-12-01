# SetuHaul ops runbook (B12a)

For the people who run the system day to day. Deployment is in `deploy-runbook.md`. Commands run from the project root with the venv (`.venv\Scripts\python -m setuhaul.cli ...`); `--url` overrides `DATABASE_URL`.

## Start and stop
| Task | Command |
|---|---|
| Database | `docker start setuhaul-postgres` (port 5433) |
| Migrate to head | `... cli migrate` |
| Web app (ops console, driver and customer screens) | `... cli serve --host 127.0.0.1 --port 8000` |
| Sweeper (timers, alerts, waiting-list offers) | `... cli sweeper` (loop) or `... cli sweeper --once` (one sweep). Interval: `SWEEPER_INTERVAL_S` |
| Stop | Ctrl+C on each process. Holds in flight expire by themselves; nothing is lost |
| Create a console user | `... cli create-user --username X --role OPS_LEAD` (password prompted) |

## Reset the database (dev and demo only)
`... cli reset-db --yes` drops, migrates and re-seeds from `SetuHaul_Data_Package`. It refuses a database not ending in `_test` unless `--yes` is given. Never run it on production.

## Health checks
- `... cli check-invariants` prints `OK` or each violation and exits 1. It checks: no double booking (slot, shipment, appointment, dock overlap), at most one priority move per booking per day, no PRIORITY_DEFAULTED booking moved, every escalation has a hand-off record, no internal event (`BOOKING_RELEASED_FOR_MOVE`) marked DELIVERED. Run it after every deploy and before every demo.
- `... cli check-bookings` lists bookings that no longer fit the current rules (the seeded ones are kept and flagged; ops reassigns or accepts them).
- `pytest -m e2e` replays the scenarios and the 30-message spike with the fake LLM (no network, no key).

## Alerts and escalations: what they mean, first action
| Code | Meaning | First action |
|---|---|---|
| E1 / E2 | Order failed the checks (bad or missing data, driver or truck problem) | Open the shipment page, fix with planning or dispatch, re-run checks. Auto-resolves |
| E4 | Driver needs a window and none is feasible, or a priority load has no window | Open the hand-off record, pick a dock/time by hand (Reassign), or move a lower-priority booking (Priority reschedule, with a written reason if at gate or under 60 min) |
| E5 | Safety word in a driver message | Call the driver. Do not leave this to the bot |
| E11 | Unexpected truck at the gate | Gate / dock staff check the booking; ops books or turns away |
| BOOKING_UNFIT | A booking no longer fits dock, weight or unload time | Reassign to a fitting run or accept knowingly |
| PICKUP_OVERDUE, NOT_AT_GATE, LONG_YARD_WAIT, UNLOAD_OVERRUN, GATE_OUT_MISSING | Timer alerts on a truck | Check the Gate and docks screen, call the driver or dock staff |
| DRIVER_REPORT_NOT_RECORDED, DRIVER_STAFF_TIME_GAP | Driver report and the official record disagree | Gate / dock staff record the stage. Driver reports never move a stage by themselves |
| BUDGET_DAILY_LLM, ORDER_COST_HIGH | Cost over budget (`budget_daily_llm`, `budget_cost_per_order`, both unset by default) | Open the cost view for the day or order; check for a looping chat run; raise or lower the budget |

Nothing is confirmed to a driver or customer until ops confirms. A held window expires after the hold TTL (default 10 min) and the slot is released.

## Find a request in the Trace explorer
1. Take the order's `shipment_id` (it is the trace id) or the request id (`X-Request-ID` on web calls; `request_id` on a chat run).
2. Trace explorer: filter by shipment id, then open the request. Spans show app, db, llm, tool and wait time; the cost sits on the request.
3. Chat run view shows the graph path, the LLM calls (model, tokens) and each tool call. Message text is never stored in spans or usage events.
4. The same trace id is in X-Ray when OTLP export is on (the root span carries the W3C `traceparent`).

## Known limits (found by the B12a replay and spike)
- Internal outbox rows: none are written any more. `BOOKING_RELEASED_FOR_MOVE` and the other internal types are not enqueued (Q12; `ledger.INTERNAL_EVENTS` and the routing table). `check-invariants` reports any outbox row of an internal type.
- Ops-only flows (direct service calls) write audit rows but no trace span of their own; HTTP calls and chat runs carry full traces.
- The seeded bookings predate the audit log, so the "confirmed by an ops actor" audit is run on bookings made in a replay only.
- The spike runs the fake LLM; real-model pass rates come from the `llm_eval` suite (skipped without `OPENROUTER_API_KEY`).
- The B12b re-run through the intake and the relay is done (see `dev-artifacts/handoff/progress.md`).

## Known limits (2026-11-29)

- **Priority move and the daily cap.** A priority reschedule does not apply `driver_daily_slot_cap`, so the moved driver always gets a confirmed alternative (Q17).
- **Waiting list and alternatives.** Joining the waiting list ignores the dock. Alternatives offered after a failed hold carry no dock; the next hold takes the first free dock.
- **Shipment page.** The booking line is blank once the booking is completed. STAFF cannot open the shipment page (the Board gives STAFF no link).
- **Delivery catch-up.** A catch-up sends the driver the normal "Unloading is finished" message (Q18).
- **Seed data.** Old seed shipments SHP1001 to SHP1021 stay in the live database; the seed job re-adds any that are not deleted (use Delete on the shipment page, which leaves a tombstone). Test shipments SHP3001 to SHP3005 and SHP4001 to SHP4007 are in `dev-artifacts/sample-orders`.
- **Gate and priority cards.** The Gate and docks page shows the start and end time but not the slot count. The priority-move proposal cards show the start time only.
- **Tests.** The sweeper test teardown logs a trace export error (tests only).
- **Legacy UI.** The server-rendered UI in `src/setuhaul/web` is still in the repo; it is removed only after the user confirms.
