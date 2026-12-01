# SetuHaul submission pack

Delay-exception chatbot for truck drivers + a dock-capacity system that cannot double-book. All evidence below was produced by running the code (29 Nov 2026).

## Where to find each item

| # | Item | Section | Evidence files (`docs/submission/` unless noted) |
|---|---|---|---|
| 1 | Problem Definition Sheet + data audit | 1 | `data-audit-queries.sql`, `data-audit-results.txt`, `run_data_audit.py` |
| 2 | Decision register (13 decisions) | 2 | `decision-evidence.md`, `decision-evidence-raw.txt` |
| 3 | Working prototype + library versions | 3 | `README.md` (Library versions), repo root |
| 4 | Scenario run ending in ONE escalation | 4 | `scenario-run-output.txt`, `scripts/demo_scenario.py` |
| 5 | Integrity proof (no double booking) | 5 | `integrity-proof-output.txt`, `tests/test_capacity_concurrency.py` |
| 6 | One-page client readout (+ optional scheduling tool) | 6 | this file, section 6 |

---

## 1. Problem Definition Sheet and data audit

**Problem**
- Trucks run late. Drivers message in free text; ops juggles slots by phone and email.
- Risks today: two trucks on one slot, wrong promises to drivers, bookings that can never be met.

**Users**
- Truck driver (chat). Ops team (confirms, escalations, gate and docks). Gate/dock staff. Customer (read-only tracking).

**Success measures**
- Zero double-booked slots (proved by test, section 5).
- Nothing called "confirmed" until ops confirms.
- Every unsafe or unresolved case reaches ops with a full hand-off record.
- Cost and trace per order (`shipment_id` is the trace id).

**Scope in**
- Driver chat with LLM; capacity layer (feasibility, holds, bookings, priority reschedule); ops console; customer portal; notifications (minimal); tracing and cost; AWS Terraform.

**Scope out**
- Live GPS, real SMS/email providers, multi-facility optimisation, carrier selection, upstream planning (we import orders read-only).

**Constraints**
- Data: 21 shipments, 106 slots (60 min; heavy dock 90), two facilities; no GPS.
- Code decides capacity; the LLM never does. Timers are proposals to confirm with the client.

**Data audit** (22 queries, run read-only on the supplied SQLite file; 19 issues proved in the table below, 3 checks that came back clean or are boundary notes)

| # | Issue | Query | Result | What we did |
|---|---|---|---|---|
| 1 | Slot straddles a dock outage but is OPEN | Q01 | 1 row: SLOT-JAI-030 (D3, breakdown from 09:15) | Feasibility checks dock events, not slot status (`DOCK_EVENT_BLOCKS`) |
| 2 | Active bookings on a broken or slowed dock | Q02 | 3: APT1005, APT1002, APT1004 | Flagged `BOOKING_UNFIT`; ops decides, data not changed |
| 3 | Load heavier than dock max | Q03 | 2: SHP1005 (20,500 on 20,000), SHP1014 (21,000 on 20,000) | `OVERWEIGHT_FOR_DOCK` rule; ops reassigns |
| 4 | Unload longer than slot | Q04 | 4: SHP1002, 1005, 1009, 1014 | Multi-slot runs sized to unload |
| 5 | Unload + 5 min buffer does not fit slot | Q05 | 10 bookings | Client rule (5-min buffer) built; seeded ones flagged |
| 6 | Overrun collides with next booking | Q06 | 2: APT1014A into APT1017 (15 min), APT1002 into APT1004 (10 min) | `OVERLAPS_NEXT_BOOKING` warning lowers rank; overrun alert |
| 7 | Slot starts before declared ETA | Q07 | 6: SHP1004, 1005, 1006, 1014, 1015, 1017 | `ETA_TOO_LATE` hard rule; options re-searched |
| 8 | In-flight shipments with no active booking | Q08 | 4: SHP1012, 1016, 1018, 1021 | Shown on ops board; agent offers options |
| 9 | Duplicate driver message (same text, new external id) | Q09 | 2: MSG001 / MSG015 | Idempotent `message_intake` keyed on message id, not on `is_duplicate` flag |
| 10 | Driver with two live loads | Q10 | 4 drivers (DRV003, 004, 006, 007) | Thread bound to load by session; else "which load?" |
| 11 | Ambiguous shipment (DRV004, THR010) | Q11 | 1 thread, `shipment_id` NULL | Agent asks for order reference before any tool acts |
| 12 | Missing contact email CON005; OM004 sent to an unknown address and FAILED | Q12 | 1 + 1 | Failed send is never a confirmation; E7 escalation |
| 13 | Uncertain ETAs | Q13 | 2 LOW (SHP1013, SHP1017); 2 messages flagged for review | LOW = +/-30 min range plus warning |
| 14 | ETA changed on shipment with no `eta_updates` row | Q14 | 4: SHP1002, 1009, 1010, 1011 | We ignore `latest_eta_ts`; use updates, then departure shift, then plan |
| 15 | Truck shared by two drivers | Q15 | 2: VEH008, VEH012 | Truck is checked per shipment at sign-in |
| 16 | Driver booked in overlapping windows | Q16 | 1: DRV007 (APT1007 vs APT1016A) | Driver daily slot cap (default 8 slots per driver per day), enforced in code in the locked claim path (hold, book, confirm with a new start, Modify) and used to filter suggestions; refusal `DRIVER_DAILY_SLOTS_EXCEEDED`. A priority move is exempt so the moved driver always gets a confirmed alternative |
| 17 | Gap in partial unique indexes: nothing stops a booking on a BLOCKED slot or an overweight dock | Q17 | 0 today, but not enforced | Capacity layer checks slot status and rules before every claim |
| 18 | Gurgaon has 1 rule vs 5 for Jaipur; slots do not cover opening hours | Q21 | 1 vs 5 rules; slots 09-18 vs open 07-21 | Rules are per facility; missing rule = rule not applied (flagged) |
| 19 | No feasible slot exists | Q19 | 0 OPEN reefer slots after 18:30 (SHP1015) | Escalation E4 with hand-off (section 4) |

Clean or boundary checks: Q18 (no overlapping slots on a dock), Q20 (all timestamps +05:30), Q22 (slots start exactly at 21:00; allowed, but a long load there passes close).
Open question not decided by data: should unload fit inside the slot? Client answered yes (open question Q1).

---

## 2. Decision register

Each row: decision | our answer | why | evidence. Longer samples are in `decision-evidence.md` (sections D1 to D13).

| # | Decision | Our answer | Why | Evidence |
|---|---|---|---|---|
| 1 | What to collect first | Which load, and a new arrival time (time or delay minutes + how sure). Nothing else | Fewest questions for a driver on the road; code needs only these to search | D1: three chats; `agent_tools/schemas.py` |
| 2 | Link chat to driver, shipment, appointment | Driver and load come from the handover-code + truck-number session, never from text; several loads and no session = thread without shipment, bot asks | Free text cannot be trusted to name a load | D2 trace of THR010; `channel/orchestrator.py`; `tests/test_channel.py` |
| 3 | Revised ETA and certainty | Latest update wins, else departure shift (MEDIUM), else plan (HIGH). Range +/-0, 15, 30 min | Declared times are the only signal (no GPS); certainty widens the safety margin | D3: SHP1006 11:20 HIGH; SHP1013 11:00 LOW, 10:30-11:30; `eta/service.py`; `tests/test_eta.py` |
| 4 | What makes a slot feasible | Dock type and weight, no dock event, slot open, hours, unload + 5 min fits, ETA latest + 10 min <= start, not past 21:00 without approval | Plain rules in code; each failure has a reason code | D4: SHP1003 yes; SHP1005, SHP1014 no; `feasibility/rules.py` |
| 5 | "Available" while another driver decides | Open slot with no active claim. A held slot is not available to others | Holds must block capacity or two drivers get the same slot | D5; `test_search_ignores_held_slots_unlike_the_supplied_view`; `ux_active_claim_per_slot` |
| 6 | Option to hold to request to confirmed | Shown (nothing reserved) -> HELD (driver pick, 10 min) -> REQUESTED (driver sends to ops) -> CONFIRMED (ops only) | Only ops may promise. Driver hears "held, not confirmed" until then | D6; `capacity/states.py`; `tests/test_capacity_states.py` |
| 7 | Simultaneous requests, short capacity | First valid hold wins. Options are ranked by fit, then a weighted score (wait + keeping reefer/heavy docks free + idle time) and priority; every free dock is compared at each start time. The system never pre-empts. Ops can reschedule for HIGH/CRITICAL with a confirmed alternative | Simple, provable, fair for automation | D7: four competing trucks; `scheduling/ranking.py`; `tests/test_scheduling_ranking.py`; `test_scheduling_reschedule.py` |
| 8 | Facility schedule recalculation (optional) | On demand per search or ops view. Confirmed and in-progress bookings are fixed. Objective: earliest feasible start, least idle dock, keep reefer/heavy docks free | Deterministic and explainable | D8; `scheduling/facility.py`. Partial: no automatic re-planning of confirmed bookings |
| 9 | Stale options, cancellations, duplicates, retries | Stale: re-search, `WINDOW_TAKEN` + alternatives. Cancel: swap by default, YES token (5 min). Duplicate: message id guard. Retry: idempotency key | A driver must never lose a slot by accident or be booked twice | D9: one replay per case; 415 targeted tests passed |
| 10 | No feasible slot | Escalate E4 to ops with a hand-off record; driver told ops will contact them | A human decides what code cannot | D10; section 4 run |
| 11 | Preferred slot not granted | Say plainly what happened and offer the nearest options, or hand over. Never name other drivers | Honest, short, no blame | D11: two messages. Gap: ops rejection has no push message yet |
| 12 | Human approval or takeover | See list below | High-risk or unclear cases | `docs/architecture/setuhaul-architecture-detailed.md` (escalation triggers) |
| 13 | Prove no double booking | 50 parallel holds on one slot give exactly 1 HELD, repeated | Test, not argument | Section 5 |

**Decision 12: who decides what, with trigger**
- Every booking: ops confirms (always).
- E1 invalid order (missing/duplicate id, no driver or truck). E2 new truck unfit for booked dock.
- E3 pickup overdue (30 min) or order id mismatch. E4 no feasible window, or start after 21:00 / HIGH or CRITICAL with no window.
- E5 safety or breakdown not fixed (safety words). E6 start after 21:00 manual approval. E7 conflicting data, failed notification (4 tries).
- E8 request pending over 30 min (flag only, never auto-cancelled). E9 cancel leaves load without slot, or cancel after slot start.
- E10 driver objects to a move or asks for a person. E11 unexpected truck or wrong dock at gate.
- Priority reschedule: ops only; at gate or under 60 min needs a written reason; max one move per booking per day; defaulted priority is never moved.
- Ops can take over a chat at any time; the bot then stays silent.
- Ops-only, audited actions: permanent delete of a shipment (typed id + reason; OPS and OPS_LEAD) and delivery catch-up for steps nobody tapped (reason required; recorded as late entries). Official gate and dock steps are recorded by staff or ops only; driver reports never move a stage.

---

## 3. Working prototype

- **Repo:** this folder. Start at `README.md` (setup, layout, **Library versions** table). Build notes and status: `dev-artifacts/handoff/progress.md`. Design: `docs/architecture/`.
- **Run (3 commands, Windows, Docker Desktop):**
  1. `docker compose up -d` (PostgreSQL 16 on 5433)
  2. `py -3.14 -m venv .venv` then `.venv\Scripts\python -m pip install -e ".[dev]"`, then `.venv\Scripts\python -m setuhaul.cli reset-db --yes` (migrate, seed from the SQLite snapshot, order checks)
  3. `.venv\Scripts\python -m setuhaul.cli serve --host 127.0.0.1 --port 8000`
- **Built:**
  - Driver chat: LangGraph agent, 15 typed tools, guardrails, handover-code sign-in, Gradio driver app. Its slot tool uses the same ranking engine as the ops "Suggest best slot" button, and an offered option pins the exact dock.
  - Capacity layer: feasibility, holds, bookings, cancel, waiting list, priority reschedule, sweeper timers, driver daily slot cap.
  - Ops console: approval and escalation queues, orders and pickups board, suggest/manual/modify/cancel booking, gate and docks, delivery and truck-exit panel with catch-up, shipment delete, dock timeline, traces and costs. Customer tracking portal (read-only).
  - Escalation with hand-off records; minimal notifications; trace spans and usage/cost per order.
  - Deploy: Docker images and Terraform for AWS (ECS Fargate, RDS, ALB, Bedrock; default region ap-southeast-2). Runbook: `docs/dev/deploy-runbook.md`.
  - Folder layout: build and run files at the root; briefs, handoff notes, sample orders and reference material in `dev-artifacts/`.
- **Tests:** real PostgreSQL, fake LLM for repeatable runs. Full suite not re-run for this pack; the targeted runs below are.

---

## 4. Scenario run ending in ONE escalation

- Script: `scripts/demo_scenario.py` (test `tests/e2e/test_demo_scenario.py`). Output: `scenario-run-output.txt`. Fake scripted LLM (no network); every outcome comes from real code and a scratch PostgreSQL database.
- Order A (normal): driver reports delay -> options searched -> window **held** -> "send it to ops" -> **requested** -> ops confirms -> driver notified "Ops has confirmed ... dock D1, 08:00 to 09:00. Please be at the gate by 07:50."
- Order B (CRITICAL, ETA 12:30, last free slot 12:00): driver reports delay -> `search_window_options` = `NO_FEASIBLE_WINDOW (ETA_TOO_LATE)` -> `escalate_to_ops`.
- End state: **exactly 1 escalation** (E4, summary NO_WINDOW, status OPEN) with hand-off: ETA range, open claims, booking snapshot, driver message ids, tool results. After-run audit passed (no double claim; nothing said "confirmed" without an ops-confirmed row; trace and cost per order).
- Command: `.venv\Scripts\python scripts\demo_scenario.py` (result: 1 passed).

---

## 5. Integrity proof

- **Tested** (`tests/test_capacity_concurrency.py`, marker `integrity_gate`): 50 parallel threads, each its own connection, start together on a barrier.
  - 50 holds on one free slot: exactly 1 HELD and 49 WINDOW_TAKEN, losers leave no claim, audit or outbox row.
  - 50 parallel overlapping runs on one dock; ops moves and reschedules racing holds; rival on the middle slot of a run; stale-snapshot test.
- **Command:** `INTEGRITY_TEST_REPETITIONS=20 .venv/Scripts/python -m pytest -p no:cacheprovider -m integrity_gate`
- **Result:** **64 passed, 1519 deselected, 0 failed** in 286 s (20 repetitions of each of the three 50-thread tests, plus 4 parametrised safety-net cases). Output: `integrity-proof-output.txt`. The project's own gate asks for 100 repetitions; 20 were run here.
- **Mechanism:**
  - One DB transaction per claim; lock order idempotency advisory lock -> shipment row -> claim row -> slot rows (`SELECT ... FOR UPDATE`, `SKIP LOCKED` in search) in `src/setuhaul/capacity/service.py`.
  - Partial unique index `ux_active_claim_per_slot` on `capacity_claims(slot_id)` where status in HELD, REQUESTED, CONFIRMED, IN_PROGRESS (migration `0002_new_tables.py`, kept by `0005_multi_slot_runs.py`). Even a stale snapshot cannot insert a second claim.
  - Idempotency keys (`idempotency_keys` table): same key + same request returns the stored result; reuse with a different request is refused.
  - Ops changes use the same locked path.

---

## 6. Client readout (one page)

**Policy**
- The bot reads delays, asks for what is missing, shows windows. Showing options reserves nothing.
- A driver pick is a 10-minute hold. The driver then asks ops to book it. **Ops confirms every booking**; the driver is told "held" or "sent to ops" until then.
- The bot never invents availability, never says "confirmed" without a confirmed record, never discusses other drivers.
- Cancel: a swap is offered first; cancel-only needs an explicit YES within 5 minutes. After slot start, cancel goes to ops.
- One driver may hold at most 8 slots per day (code-enforced; a setting). Ops-only priority moves are exempt so the moved driver is never left without a slot.
- Ops can delete a shipment permanently (typed id + reason, audit kept) and record missed delivery steps with a reason; both are logged.
- Priority comes from planning, not ops. Missing = NORMAL, flagged, never moved for another load. Ops-only priority reschedule: the moved driver always gets a confirmed alternative in the same step; at gate or under 60 min only with a written reason; one move per booking per day.
- Escalation to ops (E1 to E11): invalid order, truck mismatch, overdue pickup, no feasible window, safety or breakdown, start after 21:00, conflicting data or failed message, request pending over 30 min, cancel leaving no slot, driver objection or asks for a person, unexpected truck at gate.
- Customers see their own order only, confirmed windows only.

**Limits**
- No GPS: ETA comes from declared updates (+/-15 or 30 min when unsure).
- Slots: 15-min default (seed keeps 60/90); a booking is one run of at most 8 consecutive slots on one dock; one facility per booking.
- Quality depends on the LLM model chosen; code protects outcomes, wording may vary.
- All timers (hold 10 min, pending 30 min, cancel 5 min, 60-min move notice) are proposals to confirm; they are settings, not constants.
- Notifications are minimal: driver chat and a fake consignee email sender. No real SMS or email. No rejection push message yet.
- Facility-wide scheduling suggests and ranks; it does not re-plan confirmed bookings by itself.
- The waiting list ignores the dock; alternatives offered after a failed hold carry no dock.
- A catch-up of missed delivery steps sends the driver the normal "unloading finished" message.
- Seeded data has defects (section 1); they are reported, not silently fixed.

**Risks and mitigations**
- Double booking: row locks + unique index + idempotency; 64-test integrity run.
- Wrong promise: only ops confirms; replies that claim something no tool returned are blocked.
- LLM hallucination or prompt injection: tools are typed, no driver id or YES field for the model, driver text treated as data.
- Stale options: re-search after 15 min; `WINDOW_TAKEN` returns alternatives.
- Data quality: audit found 19 issues; checks run before booking; ops board flags unfit bookings.
- Personal data in logs: usage events carry no message text or personal data; handover codes and tracking ids are hashed and stored encrypted for ops view.
- Cost: every order is traced and metered against a versioned price book; daily budget alerts are configurable.
- Single region: one AWS region, one database; backup and failover not designed.

**Optional scheduling tool:** the ranking engine (`scheduling/ranking.py`, `facility.py`, "suggest slots" in the ops console) plus ops priority reschedule. It reads structured data only and never books by itself.
