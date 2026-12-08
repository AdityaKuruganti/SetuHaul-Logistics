# SetuHaul load test report

_Generated 2026-12-07 17:18 UTC from `docs/loadtest/results/`. Run A uses a stand-in LLM, Run B a real OpenRouter model. Counts only: no message text or personal data._

Run key: **A**, **A2**, **A3**, **B** were run on the code **before the fixes**; **AF** and **BF** after (see the next section). A: full scenario, stand-in LLM. A2: drivers and customers only. A3: ops only on A2's orders. B: drivers and customers only, real free model. AF: full scenario, stand-in LLM. BF: full scenario, real free model.

## Before vs after the fixes

Bugs 1 (Approvals queue ran a slot search per order), 2 (chat turns pinned a DB connection for the whole turn) and 5 (hold clock ran while the driver waited on slow replies) were fixed in the working tree. I rebuilt the load images from that tree (`setuhaul:load`, `setuhaul-web:load`, `setuhaul-driver:load`; migration 0020 applied by the DB reset) and re-ran the **full** scenario on the shipped default config (2 workers): 100 orders, 100 drivers, 100 customers, 2 ops users, all at once. Same load-only limits as before. Run labels: **A, B** = before the fixes; **AF, BF** = after (A-fixed, B-fixed).

LLM used: A and AF stand-in (1.5-4 s per call); B and BF the real free model `nvidia/nemotron-3-ultra-550b-a55b:free`.

| | A (before) | A-fixed | B (before) | B-fixed |
|---|---|---|---|---|
| Driver turn p50 / p95 | 192.3 / 240.0 s | 72.3 / 143.7 s | 65.8 / 154.8 s | 98.8 / 155.6 s |
| 5xx (all requests) | 11 | 2 | 16 | 2 |
| Driver turns: timeouts / 5xx | 123 / 11 | 0 / 2 | 0 / 14 | 0 / 2 |
| Approvals read p50 / p95 | 10.0 / 10.0 s | 0.1 / 10.0 s | n/a | 0.1 / 2.6 s |
| Approvals reads timed out | 217 of 217 | 23 of 312 | n/a | 6 of 152 |
| Portal poll p50 / p95 | 10.0 / 10.0 s | 1.2 / 10.0 s | 0.1 / 9.5 s | 0.2 / 10.0 s |
| Portal polls timed out | 8,841 of 9,086 | 688 of 3,625 | 189 of 3,797 | 219 of 1,276 |
| Orders reaching `options_shown` | 97 / 100 | 98 / 100 | 51 / 100 | 0 / 100 |
| Orders reaching `held` | 92 / 100 | 85 / 100 | 26 / 100 | 0 / 100 |
| Orders reaching `requested` | 88 / 100 | 85 / 100 | 16 / 100 | 0 / 100 |
| Orders reaching `confirmed` | 0 / 100 | 77 / 100 | 0 / 100 | 0 / 100 |
| Orders reaching `gate_in` | 0 / 100 | 0 / 100 | 0 / 100 | 0 / 100 |
| Orders reaching `gate_out` | 0 / 100 | 0 / 100 | 0 / 100 | 0 / 100 |
| Holds expired unrequested | 10 | 0 | 32 | 0 |
| Usage metering failures (api log) | n/a | 0 | 30 | 0 |
| Peak DB connections (idle in tx) | 158 (79) | 102 (24) | 156 (72) | 50 (11) |
| Peak api CPU | 325% | 355% | 251% | 267% |
| Integrity | PASS | PASS | PASS | PASS |

How to read it:

- **A to AF (the fair comparison, same LLM).** The ops side works now: Approvals read p50 **0.1 s** (was always timing out at 10 s), **84 bookings confirmed** (was 0) and the whole run, drivers included, finished in **11.7 min** (Run A was stopped at 38 min with nothing confirmed). Driver turn p50 fell from 192 s to 72 s and the 123 client timeouts are gone. 5xx fell from 11 to 2. Pool exhaustion (`QueuePool`) and dropped usage metering are gone (0 in the log). Holds expiring unrequested: 10 to 0. Peak DB connections 158 to 102, idle-in-transaction 79 to 24. Per-order turnaround (AF): options **91 s**, held **3.9 min**, sent to ops **5.1 min**, **ops confirmed 6.3 min** (p90 7.6 min) after the first delay message.
- **Still slow:** driver sign-in burst p50 24 s (A2 had 6 s because the 100 customers were not signing in at the same time), driver turn p50 72 s, and **688 of 3,625 portal polls still hit the 10 s client limit** (mostly in the first 3 minutes). The api is at 355% CPU on 2 workers: the fixes removed the pile-up, not the cost of 300 users starting in the same minute.
- **B to BF is not a like-for-like comparison.** The free model **did not answer at all** during BF (every call hung until the 30 s timeout, 3 tries): the same model answered in about 21 s per call in Run B two and a half hours earlier, and a plain 5-token request I made right after BF also timed out at 60 s and 100 s. So BF measures how SetuHaul behaves when the LLM is down, not model quality or rate limits. Result: 98 of 100 drivers waited about 92 s (3 x 30 s), then were told their request was passed to ops, and **98 `AGENT_UNRESOLVED:LLM_UNAVAILABLE` hand-offs** were opened with a hand-off record. No 429 was seen (the provider hung rather than refusing). No lost holds, no metering loss, no `QueuePool`. A real-model full run needs a second try when the provider is responsive; `--llm openrouter` re-runs it in one command.
- **Not measurable tonight: gate-in to gate-out.** AF ran from 22:25 local time, every window the search found was on the **next facility day** (06:00-10:00), and gate-in only works on the booking day, so no stage updates were possible (0 gate-in). The stage numbers from the first round (A3: 6 stages, p50 0.15-0.2 s, no errors) still stand; stage code was not changed. Confirmation-to-visible at the portal also worked in AF (customers saw the confirmed window at their next poll).
- **Integrity after the fixes: all 8 checks pass in AF and BF.** No slot with more than one active claim (310 claim rows in AF); every CONFIRMED booking has an ops actor; every hold ended as requested or cancelled (AF: 0 expired, 50 cancelled by swaps/cancels, 310 reached REQUESTED or later; the hold-clock fix means none timed out while the driver waited); no driver over the daily cap (peak 4 of 8 slots); no orphans; stages untouched by drivers; spans and usage rows for all 100 shipments with no free text; the portal never returned another customer's data (AF: 92 of 100 probes got the 404, 8 timed out under load; BF: 100 of 100 got the 404).
- **Races (AF):** the two ops users hit the same item 5 times; the loser got **HTTP 409 INVALID_STATE** each time, never a 500. 29 further refusals were clean 422 NOT_FEASIBLE on legacy seeded bookings (a harness retry loop). 2 approve calls hit the harness 10 s timeout during the first minute.

New findings from this round: see "New issues after the fixes" at the end.

## First round (before the fixes): summary

**Verdict.** With 100 drivers, 100 customers and 2 ops users on the stack as shipped (2 api workers, DB pool 10+60 per worker), SetuHaul **does not hold up**. The capacity rules held (no double booking, nothing confirmed without ops), but the system became unusable for ops and very slow for drivers. Two code paths cause it (details under "Issues found"):

1. **The Approvals queue does a slot search for every unbooked order on every call.** With 100 open orders one call takes 12-35 s of CPU and keeps running after the browser gives up. Two ops users polling it starve the whole api.
2. **Every driver chat turn pins a database connection for its whole length, LLM call included.** About 100 turns at once exhaust the pool and some drivers get HTTP 500.

What we ran (all over real HTTP, load stack on :8200, own database `setuhaul_load_test`; each run starts from a freshly reset DB):

| Run | What | Result in one line |
|---|---|---|
| **A** | full scenario, stand-in LLM, 2 workers: 100 drivers + 100 customers + 2 ops | **Collapsed.** 0 of 100 orders confirmed in 38 min. All 217 Approvals reads timed out; 97% of portal polls timed out; driver turn p50 192 s. Stopped by me at 38 min |
| **A2** | same, but **no ops users** (isolates the driver side) | 10.5 min. Driver turn p50 38 s / p95 141 s; 41 HTTP 500s (pool exhaustion). 88 of 100 got options, 83 a hold, 73 sent to ops |
| **A3** | **ops only** on A2's 73 requested orders (2 ops users, 100 customers polling) | Approvals read p50 11.7 s (p95 25 s). 62 confirmed, 7 rejected on purpose, 26 clean race replies. 18 trucks driven gate-in to gate-out (17 reached gate-out) before I stopped it at the time box |
| **B** | real free model (`nvidia/nemotron-3-ultra-550b-a55b:free`), 100 drivers + 100 customers, no ops | LLM call avg 21 s (max 90 s), no 429 or provider error surfaced. Driver turn p50 66 s / p95 155 s. **72 of 100 drivers were handed to ops** because the output guard rejected the model's replies |

Turnaround and efficiency per request (stand-in LLM, A2 drivers/customers, A3 ops):

| Request | n | OK | p50 | p95 | Note |
|---|---|---|---|---|---|
| Driver sign-in | 100 | 100 | 6.2 s | 20.8 s | CPU-bound password check, burst of 100 |
| Driver message turn (A2) | 384 | 343 | 38 s | 141 s | stand-in LLM is 1.5-4 s per call, so 3 calls = 5-12 s; the rest is queueing. 41 x 5xx |
| Driver message turn (B, real LLM) | 251 | 237 | 66 s | 155 s | 14 x 5xx |
| Portal poll (A3, quiet system) | 9,332 | 9,332 | 0.19 s | 0.45 s | 0 errors; confirmed window visible at the next poll |
| Portal poll (A2, drivers active) | 3,664 | 3,314 | 0.16 s | 10 s (client limit) | 350 timeouts |
| Cross-customer probe | 100 per run | refused 100 / 100 | 0.15-0.28 s | 0.4-3 s | always a 404; never another customer's data |
| Ops approve | 88 | 62 + 7 reject | 0.2 s | 0.4 s | the write is fast; the queue read is the problem |
| Ops Approvals read | 163 (A3) | 163 | **11.7 s** | **25 s** | in A (with drivers active) 217 of 217 timed out |
| Ops stage updates (6 stages) | 107 | 107 | 0.15-0.2 s | 0.2-0.5 s | no errors |
| Default portal limiter (60 s probe) | 38 | 10 x 200, 28 x 429 | 0.06 s | | 0 x 5xx: the limiter answers cleanly |

Per-order turnaround (stand-in LLM, A2 for the driver steps): delay reported to options shown **84 s** median, to held **3.6 min**, to sent to ops **4.9 min** (p90 5.8 min). Ops confirmed: **12.3 min** median after the ops users started, p90 16 min, with 69 requests queued (A3). Gate-in to gate-out **4.1 min** median (n=17). In Run A, where everything ran at once, the same driver steps took 3.4 / 10.1 / 14.2 min and nothing was confirmed.

Integrity (queried in the DB after each run): **all checks passed in A, A2, A3 and B.** Zero slots with more than one active claim; every CONFIRMED booking has an ops actor in the audit log; every hold ended as expired, requested or cancelled; the per-driver cap (8 slots/day) was never exceeded (peak 4); no orphan claims; stages monotonic and set only by ops; usage and trace rows present for all 100 shipments, no free text in usage. See the per-run tables below.

Limits raised on the load stack only (all 300 simulated users share one IP; real users would not): portal lookup limit `TRACKING_LOOKUP_RATE_PER_MIN` 10 to 100,000; `HANDOVER_CLIENT_MAX_ATTEMPTS` 20 to 1,000 (counts failed sign-ins only). `driver_msg_rate_per_min` (10) is per driver and left at the default. A separate 60 s probe at the default limit shows 429 with no 5xx.

Setup changes in the load DB only (not code): facility closing time moved to 23:59 and 16 extra STANDARD docks added so windows exist for the rest of the day. Driver IDs, trucks and orders are synthetic. Only 2 facilities exist in the seed data, so the 100 orders go to those two (60/40).

Not done: a run of the **full** scenario on the real LLM (ops users included), and a "tuned" run with more workers or a bigger pool. Run A already shows the Approvals read costs 12-35 s of single-thread CPU per call, which more workers would not shorten. Run B had no ops users for the same reason. See recommendations.

## Who talks to what

```mermaid
flowchart LR
  D["100 drivers<br/>(chat turns)"] --> API
  C["100 customers<br/>(portal sign-in + polls)"] --> WEB
  O["2 ops users<br/>(approve, gate stages)"] --> WEB
  WEB["web :8200"] --> API["api :8201"]
  API --> CH["driver chat<br/>(LangGraph)"]
  CH --> LLM["LLM<br/>A: stand-in / B: OpenRouter"]
  API --> PG[("PostgreSQL<br/>setuhaul_load_test")]
  CH --> PG
```

## Headline (all runs)

|  | Run A | Run A2 | Run A3 | Run AF | Run B | Run BF |
|---|---|---|---|---|---|---|
| Duration | 38.2min | 10.5min | 24.1min | 11.7min | 10.2min | 4.0min |
| Requests | 10,624 | 4,709 | 10,070 | 5,476 | 4,597 | 2,091 |
| Success % (no 5xx, timeout, error or unexpected 4xx) | 11.60% | 91.65% | 100.00% | 85.79% | 95.54% | 88.81% |
| 5xx | 11 | 43 | 0 | 2 | 16 | 2 |
| Requests per second | 4.6 | 7.5 | 7.0 | 7.8 | 7.5 | 8.6 |
| `driver.signin` p50 / p95 (ms) | 15,023 / 72,357 | 6,182 / 20,824 | n/a | 24,471 / 58,920 | 3,366 / 32,114 | 2,129 / 6,324 |
| `driver.turn` p50 / p95 (ms) | 192,342 / 240,022 | 38,383 / 141,150 | n/a | 72,316 / 143,727 | 65,844 / 154,816 | 98,816 / 155,608 |
| `portal.signin` p50 / p95 (ms) | 445 / 2,779 | 389 / 2,933 | 235 / 808 | 5,362 / 10,027 | 222 / 843 | 260 / 779 |
| `portal.poll` p50 / p95 (ms) | 10,015 / 10,023 | 161 / 10,013 | 193 / 450 | 1,193 / 10,022 | 106 / 9,538 | 225 / 10,020 |
| `portal.cross_probe` p50 / p95 (ms) | 284 / 3,014 | 214 / 3,408 | 145 / 617 | 2,100 / 10,017 | 118 / 410 | 130 / 476 |
| `ops.list_approvals` p50 / p95 (ms) | 10,015 / 10,023 | n/a | 11,691 / 25,187 | 113 / 10,016 | n/a | 102 / 2,650 |
| `ops.approve` p50 / p95 (ms) | n/a | n/a | 215 / 427 | 673 / 2,971 | n/a | 282 / 836 |
| Orders reaching confirmed | 0 / 100 | 0 / 100 | 62 / 69 | 77 / 102 | 0 / 99 | 0 / 102 |
| Integrity | PASS | PASS | PASS | PASS | PASS | PASS |
| LLM cost | 0.0000 | 0.0000 | 0.0000 | 0.0000 | 0.0000 | 0.0000 |

Success % counts a request as good unless it is a 5xx, a timeout, a transport error or an unexpected 4xx. Cross-customer probe refusals and ops race-loser replies (409/410/412/422) are expected 4xx.

- Run A: 0 orders, 0 ops users, started n/a, LLM models seen in metering: loadfake-1.
- Run A2: 0 orders, 0 ops users, started n/a, LLM models seen in metering: loadfake-1.
- Run A3: 0 orders, 0 ops users, started n/a, LLM models seen in metering: loadfake-1.
- Run AF: 0 orders, 0 ops users, started n/a, LLM models seen in metering: loadfake-1.
- Run B: 0 orders, 0 ops users, started n/a, LLM models seen in metering: nvidia/nemotron-3-ultra-550b-a55b:free.
- Run BF: 0 orders, 0 ops users, started n/a, LLM models seen in metering: n/a.

## Run A (before fixes)

### Latency by kind

| kind | count | ok | 4xx (by code) | 5xx | timeouts/errors | p50 ms | p90 ms | p95 ms | p99 ms | max ms | rps |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `driver.signin` | 100 | 100 | 0 (-) | 0 | 0 | 15,023 | 71,836 | 72,357 | 73,508 | 74,179 | 0.77 |
| `driver.turn` | 417 | 283 | 0 (-) | 11 | 123 | 192,342 | 240,017 | 240,022 | 240,028 | 240,069 | 0.19 |
| `ops.list_approvals` | 217 | 0 | 0 (-) | 0 | 217 | 10,015 | 10,022 | 10,023 | 10,024 | 10,029 | 0.10 |
| `portal.cross_probe` | 100 | 0 | 100 (404:100) | 0 | 0 | 284 | 1,948 | 3,014 | 6,290 | 7,263 | 2.32 |
| `portal.poll` | 9086 | 245 | 0 (-) | 0 | 8841 | 10,015 | 10,022 | 10,023 | 10,026 | 10,073 | 3.99 |
| `portal.signin` | 100 | 100 | 0 (-) | 0 | 0 | 445 | 1,744 | 2,779 | 7,276 | 7,339 | 2.79 |
| `driver.chat` | 387 | 376 | 0 (-) | 0 | 11 | 64,405 | 189,110 | 214,437 | 240,010 | 240,016 | 0.18 |
| `ops.gate` | 215 | 26 | 0 (-) | 0 | 189 | 10,014 | 10,021 | 10,022 | 10,025 | 10,036 | 0.10 |
| `ops.login` | 2 | 2 | 0 (-) | 0 | 0 | 1,259 | 1,677 | 1,730 | 1,772 | 1,782 | 3.41 |

### Turnaround per order (funnel)

| step (time since delay_reported) | orders reached | median | p90 |
|---|---|---|---|
| `delay_reported` | 100 / 100 (100%) | - | - |
| `options_shown` | 97 / 100 (97%) | 3.4min | 5.6min |
| `held` | 92 / 100 (92%) | 10.1min | 18.1min |
| `requested` | 88 / 100 (88%) | 14.2min | 24.4min |
| `confirmed` | 0 / 100 (0%) | n/a | n/a |
| `gate_in` | 0 / 100 (0%) | n/a | n/a |
| `gate_out` | 0 / 100 (0%) | n/a | n/a |

### Concurrency

- Ops approvals: no `ops.approve` requests recorded.
- Contested windows (slots claimed by more than one shipment): 20.
- Slots left with more than one active claim: 0 (must be 0).
- Database peaks: 158 connections, 75 active, 79 idle in transaction, 72 waiting on locks (max 72 ungranted lock rows at once); 308 samples.
- Peak CPU: loadstk-api-1 325%, loadstk-sweeper-1 126%, loadstk-driver-chat-1 117%, loadstk-web-1 18%.
- Peak memory: loadstk-api-1 539 MB, loadstk-driver-chat-1 126 MB, loadstk-sweeper-1 84 MB, loadstk-web-1 43 MB.

### Customer portal

- Poll latency: p50 10,015 ms, p95 10,023 ms over 9,086 polls.
- Confirmed to visible lag: no `portal_seen` events.
- Cross-customer probes refused: **100 / 100**.
- Violations recorded by the actors: **0**.

### Integrity

| check | result | meaning | counts | offender ids |
|---|---|---|---|---|
| `double_booking` | PASS | no slot has more than one active claim (319 claim rows) | slots_with_multiple_active_claims=0, slots_with_multiple_active_appointments=0, shipments_with_two_confirmed_bookings=0, unique_index_present=1, contested_slots=20 | - |
| `confirmed_by_ops` | PASS | every confirmed booking has an ops actor in the audit log | confirmed_claims=0, without_ops_actor=0, confirm_audit_by_non_ops_actor=0 | - |
| `holds_resolved` | PASS | every hold resolved (grace 120s) | holds_total=319, expired=10, released=0, cancelled=37, requested_or_later=309, still_held_within_grace=0, held_past_expiry=0 | - |
| `driver_daily_cap` | PASS | no driver above 8 slots per local day | cap=8, driver_days_checked=81, peak_slots_per_driver_day=4, over_cap=0 | - |
| `orphans_and_consistency` | PASS | claims, slots and appointments agree (after checker fix) | claims_checked=319, claims_with_appointment=81, orphan_claims=0, claim_appointment_mismatch=0, active_appointment_without_claim=0 | - |
| `stages` | PASS | stages monotonic; only staff/ops set stages | stage_events=0, shipments_with_stages=0, driver_reports=19, non_monotonic_shipments=0, events_set_by_driver=0, status_moved_by_report_only=0 | - |
| `metering_and_traces` | PASS | usage and spans present for every shipment; no free text in usage | shipments=100, with_usage=100, with_spans=100, usage_rows=19583, span_rows=116229, usage_rows_with_free_text=0 | - |
| `escalations` | PASS | 16 escalations raised | total=22, trigger_E8=12, trigger_E9=10 | - |

LLM cost: 0.0000; tokens in 1,200,600, out 63,903; unpriced usage rows 2670. Summed from `usage_events` x `price_book`.

Escalations by trigger: E8 x12, E9 x10.

## Run A2 (before fixes)

### Latency by kind

| kind | count | ok | 4xx (by code) | 5xx | timeouts/errors | p50 ms | p90 ms | p95 ms | p99 ms | max ms | rps |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `driver.signin` | 100 | 100 | 0 (-) | 0 | 0 | 6,182 | 20,027 | 20,824 | 22,073 | 22,415 | 1.30 |
| `driver.turn` | 384 | 343 | 0 (-) | 41 | 0 | 38,383 | 117,291 | 141,150 | 176,675 | 187,333 | 0.85 |
| `portal.cross_probe` | 100 | 0 | 100 (404:100) | 0 | 0 | 214 | 2,860 | 3,408 | 3,491 | 3,501 | 2.89 |
| `portal.poll` | 3664 | 3314 | 0 (-) | 0 | 350 | 161 | 7,823 | 10,013 | 10,020 | 10,029 | 5.91 |
| `portal.signin` | 100 | 100 | 0 (-) | 0 | 0 | 389 | 2,602 | 2,933 | 3,141 | 3,433 | 3.13 |
| `driver.chat` | 361 | 359 | 0 (-) | 2 | 0 | 516 | 21,327 | 53,091 | 58,560 | 65,195 | 0.80 |

### Turnaround per order (funnel)

| step (time since delay_reported) | orders reached | median | p90 |
|---|---|---|---|
| `delay_reported` | 100 / 100 (100%) | - | - |
| `options_shown` | 88 / 100 (88%) | 83.8s | 2.5min |
| `held` | 83 / 100 (83%) | 3.6min | 5.5min |
| `requested` | 73 / 100 (73%) | 4.9min | 5.8min |
| `confirmed` | 0 / 100 (0%) | n/a | n/a |
| `gate_in` | 0 / 100 (0%) | n/a | n/a |
| `gate_out` | 0 / 100 (0%) | n/a | n/a |

### Concurrency

- Ops approvals: no `ops.approve` requests recorded.
- Contested windows (slots claimed by more than one shipment): 15.
- Slots left with more than one active claim: 0 (must be 0).
- Database peaks: 157 connections, 45 active, 72 idle in transaction, 41 waiting on locks (max 41 ungranted lock rows at once); 87 samples.
- Peak CPU: loadstk-api-1 295%, loadstk-driver-chat-1 121%, loadstk-sweeper-1 113%, loadstk-web-1 24%.
- Peak memory: loadstk-api-1 440 MB, loadstk-driver-chat-1 126 MB, loadstk-sweeper-1 96 MB, loadstk-web-1 42 MB.

### Customer portal

- Poll latency: p50 161 ms, p95 10,013 ms over 3,664 polls.
- Confirmed to visible lag: no `portal_seen` events.
- Cross-customer probes refused: **100 / 100**.
- Violations recorded by the actors: **0**.

### Integrity

| check | result | meaning | counts | offender ids |
|---|---|---|---|---|
| `double_booking` | PASS | no slot has more than one active claim | slots_with_multiple_active_claims=0, slots_with_multiple_active_appointments=0, shipments_with_two_confirmed_bookings=0, unique_index_present=1, contested_slots=15 | - |
| `confirmed_by_ops` | PASS | every confirmed booking has an ops actor in the audit log | confirmed_claims=0, without_ops_actor=0, confirm_audit_by_non_ops_actor=0 | - |
| `holds_resolved` | PASS | every hold resolved (grace 120s) | holds_total=280, expired=0, released=0, cancelled=22, requested_or_later=245, still_held_within_grace=35, held_past_expiry=0 | - |
| `driver_daily_cap` | PASS | no driver above 8 slots per local day | cap=8, driver_days_checked=77, peak_slots_per_driver_day=4, over_cap=0 | - |
| `orphans_and_consistency` | PASS | claims, slots and appointments agree | claims_checked=83, missing_shipments=0, orphan_claims=0, claim_appointment_mismatch=0, status_inconsistent=0, active_appointment_without_claim=0 | - |
| `stages` | PASS | stages monotonic; only staff/ops set stages | stage_events=0, shipments_with_stages=0, driver_reports=17, non_monotonic_shipments=0, events_set_by_driver=0, status_moved_by_report_only=0 | - |
| `metering_and_traces` | PASS | usage and spans present for every shipment; no free text in usage | shipments=100, with_usage=100, with_spans=100, usage_rows=12586, span_rows=88614, usage_rows_with_free_text=0 | - |
| `escalations` | PASS | 6 escalations raised | total=6, trigger_E9=6 | - |

LLM cost: 0.0000; tokens in 1,012,500, out 54,423; unpriced usage rows 2256. Summed from `usage_events` x `price_book`.

Escalations by trigger: E9 x6.

## Run A3 (before fixes)

### Latency by kind

| kind | count | ok | 4xx (by code) | 5xx | timeouts/errors | p50 ms | p90 ms | p95 ms | p99 ms | max ms | rps |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `ops.approve` | 88 | 62 | 26 (409:5, 422:21) | 0 | 0 | 215 | 351 | 427 | 739 | 782 | 0.09 |
| `ops.list_approvals` | 163 | 163 | 0 (-) | 0 | 0 | 11,691 | 20,646 | 25,187 | 30,163 | 32,949 | 0.11 |
| `portal.cross_probe` | 100 | 0 | 100 (404:100) | 0 | 0 | 145 | 503 | 617 | 929 | 1,400 | 3.37 |
| `portal.poll` | 9332 | 9332 | 0 (-) | 0 | 0 | 193 | 357 | 450 | 888 | 3,973 | 6.51 |
| `portal.signin` | 100 | 100 | 0 (-) | 0 | 0 | 235 | 692 | 808 | 1,516 | 1,978 | 3.41 |
| `ops.gate` | 171 | 171 | 0 (-) | 0 | 0 | 80 | 138 | 205 | 318 | 365 | 0.12 |
| `ops.login` | 2 | 2 | 0 (-) | 0 | 0 | 495 | 606 | 620 | 631 | 634 | 5.78 |
| `ops.reject` | 7 | 7 | 0 (-) | 0 | 0 | 159 | 256 | 263 | 268 | 270 | 0.01 |
| `ops.stage.DOCK_IN` | 18 | 18 | 0 (-) | 0 | 0 | 193 | 261 | 281 | 324 | 335 | 0.01 |
| `ops.stage.GATE_IN` | 18 | 18 | 0 (-) | 0 | 0 | 171 | 296 | 501 | 601 | 626 | 0.01 |
| `ops.stage.GATE_OUT` | 17 | 17 | 0 (-) | 0 | 0 | 150 | 189 | 194 | 204 | 207 | 0.02 |
| `ops.stage.SEND_TO_DOCK` | 18 | 18 | 0 (-) | 0 | 0 | 185 | 302 | 376 | 476 | 501 | 0.01 |
| `ops.stage.UNLOAD_END` | 18 | 18 | 0 (-) | 0 | 0 | 196 | 310 | 426 | 529 | 555 | 0.02 |
| `ops.stage.UNLOAD_START` | 18 | 18 | 0 (-) | 0 | 0 | 158 | 255 | 270 | 279 | 282 | 0.01 |

### Turnaround per order (funnel)

| step (time since delay_reported) | orders reached | median | p90 |
|---|---|---|---|
| `delay_reported` | 0 / 69 (0%) | - | - |
| `options_shown` | 0 / 69 (0%) | n/a | n/a |
| `held` | 0 / 69 (0%) | n/a | n/a |
| `requested` | 0 / 69 (0%) | n/a | n/a |
| `confirmed` | 62 / 69 (90%) | n/a | n/a |
| `gate_in` | 18 / 69 (26%) | n/a | n/a |
| `gate_out` | 17 / 69 (25%) | n/a | n/a |

### Concurrency

- Ops approvals: **62 won**, **26 lost** the race; losers received: HTTP 409 x5, HTTP 422 x21. 5xx: 0.
- Contested windows (slots claimed by more than one shipment): 15.
- Slots left with more than one active claim: 0 (must be 0).
- Database peaks: 39 connections, 22 active, 8 idle in transaction, 19 waiting on locks (max 19 ungranted lock rows at once); 198 samples.
- Peak CPU: loadstk-api-1 249%, loadstk-driver-chat-1 104%, loadstk-sweeper-1 97%, loadstk-web-1 18%.
- Peak memory: loadstk-api-1 274 MB, loadstk-driver-chat-1 124 MB, loadstk-sweeper-1 97 MB, loadstk-web-1 27 MB.

### Customer portal

- Poll latency: p50 193 ms, p95 450 ms over 9,332 polls.
- Confirmed to visible lag: median 0.0s, p90 0.0s (62 orders seen).
- Cross-customer probes refused: **100 / 100**.
- Violations recorded by the actors: **0**.

### Integrity

| check | result | meaning | counts | offender ids |
|---|---|---|---|---|
| `double_booking` | PASS | no slot has more than one active claim | slots_with_multiple_active_claims=0, slots_with_multiple_active_appointments=0, shipments_with_two_confirmed_bookings=0, unique_index_present=1, contested_slots=15 | - |
| `confirmed_by_ops` | PASS | every confirmed booking has an ops actor in the audit log | confirmed_claims=208, without_ops_actor=0, confirm_audit_by_non_ops_actor=0 | - |
| `holds_resolved` | PASS | every hold resolved (grace 120s) | holds_total=280, expired=35, released=0, cancelled=22, requested_or_later=245, still_held_within_grace=0, held_past_expiry=0 | - |
| `driver_daily_cap` | PASS | no driver above 8 slots per local day | cap=8, driver_days_checked=44, peak_slots_per_driver_day=4, over_cap=0 | - |
| `orphans_and_consistency` | PASS | claims, slots and appointments agree | claims_checked=83, missing_shipments=0, orphan_claims=0, claim_appointment_mismatch=0, status_inconsistent=0, active_appointment_without_claim=0 | - |
| `stages` | PASS | stages monotonic; only staff/ops set stages | stage_events=125, shipments_with_stages=18, driver_reports=17, non_monotonic_shipments=0, events_set_by_driver=0, status_moved_by_report_only=0 | - |
| `metering_and_traces` | PASS | usage and spans present for every shipment; no free text in usage | shipments=100, with_usage=100, with_spans=100, usage_rows=22794, span_rows=175209, usage_rows_with_free_text=0 | - |
| `escalations` | PASS | 6 escalations raised | total=6, trigger_E9=6 | - |

LLM cost: 0.0000; tokens in 1,012,500, out 54,423; unpriced usage rows 2256. Summed from `usage_events` x `price_book`.

Escalations by trigger: E9 x6.

## Run AF (after fixes)

### Latency by kind

| kind | count | ok | 4xx (by code) | 5xx | timeouts/errors | p50 ms | p90 ms | p95 ms | p99 ms | max ms | rps |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `driver.signin` | 100 | 100 | 0 (-) | 0 | 0 | 24,471 | 48,628 | 58,920 | 86,008 | 86,798 | 0.70 |
| `driver.turn` | 425 | 423 | 0 (-) | 2 | 0 | 72,316 | 121,518 | 143,727 | 160,838 | 167,623 | 0.82 |
| `ops.approve` | 120 | 84 | 34 (409:5, 422:29) | 0 | 2 | 673 | 2,289 | 2,971 | 9,818 | 10,014 | 0.23 |
| `ops.list_approvals` | 312 | 289 | 0 (-) | 0 | 23 | 113 | 1,621 | 10,016 | 10,024 | 10,028 | 0.44 |
| `portal.cross_probe` | 100 | 0 | 92 (404:92) | 0 | 8 | 2,100 | 7,697 | 10,017 | 10,044 | 10,050 | 1.54 |
| `portal.poll` | 3625 | 2937 | 0 (-) | 0 | 688 | 1,193 | 10,018 | 10,022 | 10,029 | 10,062 | 5.25 |
| `portal.signin` | 134 | 100 | 0 (-) | 0 | 34 | 5,362 | 10,023 | 10,027 | 10,043 | 10,048 | 2.11 |
| `driver.chat` | 403 | 403 | 0 (-) | 0 | 0 | 1,994 | 13,987 | 19,307 | 34,692 | 41,535 | 0.78 |
| `ops.gate` | 251 | 230 | 0 (-) | 0 | 21 | 102 | 6,012 | 10,016 | 10,024 | 10,033 | 0.36 |
| `ops.login` | 2 | 2 | 0 (-) | 0 | 0 | 877 | 1,001 | 1,016 | 1,029 | 1,032 | 33.80 |
| `ops.reject` | 4 | 4 | 0 (-) | 0 | 0 | 670 | 1,203 | 1,234 | 1,258 | 1,264 | 0.03 |

### Turnaround per order (funnel)

| step (time since delay_reported) | orders reached | median | p90 |
|---|---|---|---|
| `delay_reported` | 100 / 102 (98%) | - | - |
| `options_shown` | 98 / 102 (96%) | 91.4s | 2.1min |
| `held` | 85 / 102 (83%) | 3.9min | 6.6min |
| `requested` | 85 / 102 (83%) | 5.1min | 7.0min |
| `confirmed` | 77 / 102 (75%) | 6.3min | 7.6min |
| `gate_in` | 0 / 102 (0%) | n/a | n/a |
| `gate_out` | 0 / 102 (0%) | n/a | n/a |

### Concurrency

- Ops approvals: **84 won**, **34 lost** the race; losers received: HTTP 409 x5, HTTP 422 x29. 5xx: 0.
- Contested windows (slots claimed by more than one shipment): 25.
- Slots left with more than one active claim: 0 (must be 0).
- Database peaks: 102 connections, 50 active, 24 idle in transaction, 46 waiting on locks (max 46 ungranted lock rows at once); 94 samples.
- Peak CPU: loadstk-api-1 355%, loadstk-driver-chat-1 137%, loadstk-sweeper-1 109%, loadstk-web-1 45%.
- Peak memory: loadstk-api-1 504 MB, loadstk-driver-chat-1 147 MB, loadstk-sweeper-1 99 MB, loadstk-web-1 43 MB.

### Customer portal

- Poll latency: p50 1,193 ms, p95 10,022 ms over 3,625 polls.
- Confirmed to visible lag: median 0.0s, p90 0.0s (77 orders seen).
- Cross-customer probes refused: **92 / 100**.
- Violations recorded by the actors: **0**.

### Integrity

| check | result | meaning | counts | offender ids |
|---|---|---|---|---|
| `double_booking` | PASS | no slot has more than one active claim | slots_with_multiple_active_claims=0, slots_with_multiple_active_appointments=0, shipments_with_two_confirmed_bookings=0, unique_index_present=1, contested_slots=25 | - |
| `confirmed_by_ops` | PASS | every confirmed booking has an ops actor in the audit log | confirmed_claims=280, without_ops_actor=0, confirm_audit_by_non_ops_actor=0 | - |
| `holds_resolved` | PASS | every hold resolved (grace 120s) | holds_total=310, expired=0, released=0, cancelled=50, requested_or_later=310, still_held_within_grace=0, held_past_expiry=0 | - |
| `driver_daily_cap` | PASS | no driver above 8 slots per local day | cap=8, driver_days_checked=76, peak_slots_per_driver_day=4, over_cap=0 | - |
| `orphans_and_consistency` | PASS | claims, slots and appointments agree | claims_checked=92, missing_shipments=0, orphan_claims=0, claim_appointment_mismatch=0, status_inconsistent=0, active_appointment_without_claim=0 | - |
| `stages` | PASS | stages monotonic; only staff/ops set stages | stage_events=0, shipments_with_stages=0, driver_reports=15, non_monotonic_shipments=0, events_set_by_driver=0, status_moved_by_report_only=0 | - |
| `metering_and_traces` | PASS | usage and spans present for every shipment; no free text in usage | shipments=100, with_usage=100, with_spans=100, usage_rows=15378, span_rows=109646, usage_rows_with_free_text=0 | - |
| `escalations` | PASS | 7 escalations raised | total=7, trigger_E9=7 | - |

LLM cost: 0.0000; tokens in 1,338,300, out 70,592; unpriced usage rows 2974. Summed from `usage_events` x `price_book`.

Escalations by trigger: E9 x7.

## Run B (before fixes)

### Latency by kind

| kind | count | ok | 4xx (by code) | 5xx | timeouts/errors | p50 ms | p90 ms | p95 ms | p99 ms | max ms | rps |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `driver.signin` | 100 | 99 | 0 (-) | 1 | 0 | 3,366 | 28,627 | 32,114 | 36,275 | 37,088 | 1.07 |
| `driver.turn` | 251 | 237 | 0 (-) | 14 | 0 | 65,844 | 131,672 | 154,816 | 175,559 | 182,937 | 0.45 |
| `portal.cross_probe` | 100 | 0 | 100 (404:100) | 0 | 0 | 118 | 300 | 410 | 564 | 631 | 3.50 |
| `portal.poll` | 3797 | 3608 | 0 (-) | 0 | 189 | 106 | 472 | 9,538 | 10,019 | 10,028 | 6.32 |
| `portal.signin` | 100 | 100 | 0 (-) | 0 | 0 | 222 | 710 | 843 | 1,061 | 1,658 | 3.51 |
| `driver.chat` | 249 | 248 | 0 (-) | 1 | 0 | 102 | 1,701 | 38,230 | 39,499 | 40,148 | 0.44 |

### Turnaround per order (funnel)

| step (time since delay_reported) | orders reached | median | p90 |
|---|---|---|---|
| `delay_reported` | 99 / 99 (100%) | - | - |
| `options_shown` | 51 / 99 (52%) | 86.8s | 2.5min |
| `held` | 26 / 99 (26%) | 3.2min | 5.5min |
| `requested` | 16 / 99 (16%) | 4.2min | 5.2min |
| `confirmed` | 0 / 99 (0%) | n/a | n/a |
| `gate_in` | 0 / 99 (0%) | n/a | n/a |
| `gate_out` | 0 / 99 (0%) | n/a | n/a |

### Concurrency

- Ops approvals: no `ops.approve` requests recorded.
- Contested windows (slots claimed by more than one shipment): 3.
- Slots left with more than one active claim: 0 (must be 0).
- Database peaks: 156 connections, 13 active, 72 idle in transaction, 11 waiting on locks (max 11 ungranted lock rows at once); 86 samples.
- Peak CPU: loadstk-api-1 251%, loadstk-sweeper-1 89%, loadstk-driver-chat-1 89%, loadstk-web-1 15%.
- Peak memory: loadstk-api-1 429 MB, loadstk-driver-chat-1 126 MB, loadstk-sweeper-1 81 MB, loadstk-web-1 41 MB.

### Customer portal

- Poll latency: p50 106 ms, p95 9,538 ms over 3,797 polls.
- Confirmed to visible lag: no `portal_seen` events.
- Cross-customer probes refused: **100 / 100**.
- Violations recorded by the actors: **0**.

### Integrity

| check | result | meaning | counts | offender ids |
|---|---|---|---|---|
| `double_booking` | PASS | no slot has more than one active claim | slots_with_multiple_active_claims=0, slots_with_multiple_active_appointments=0, shipments_with_two_confirmed_bookings=0, unique_index_present=1, contested_slots=3 | - |
| `confirmed_by_ops` | PASS | every confirmed booking has an ops actor in the audit log | confirmed_claims=0, without_ops_actor=0, confirm_audit_by_non_ops_actor=0 | - |
| `holds_resolved` | PASS | every hold resolved (grace 120s) | holds_total=86, expired=32, released=0, cancelled=3, requested_or_later=54, still_held_within_grace=0, held_past_expiry=0 | - |
| `driver_daily_cap` | PASS | no driver above 8 slots per local day | cap=8, driver_days_checked=15, peak_slots_per_driver_day=4, over_cap=0 | - |
| `orphans_and_consistency` | PASS | claims, slots and appointments agree | claims_checked=26, missing_shipments=0, orphan_claims=0, claim_appointment_mismatch=0, status_inconsistent=0, active_appointment_without_claim=0 | - |
| `stages` | PASS | stages monotonic; only staff/ops set stages | stage_events=0, shipments_with_stages=0, driver_reports=1, non_monotonic_shipments=0, events_set_by_driver=0, status_moved_by_report_only=0 | - |
| `metering_and_traces` | PASS | usage and spans present for every shipment; no free text in usage | shipments=100, with_usage=100, with_spans=100, usage_rows=9566, span_rows=68027, usage_rows_with_free_text=0 | - |
| `escalations` | PASS | 73 escalations raised | total=73, trigger_E10=72, trigger_E9=1 | - |

LLM cost: 0.0000; tokens in 5,473,683, out 260,455; unpriced usage rows 1376. Summed from `usage_events` x `price_book`.

Escalations by trigger: E10 x72, E9 x1.

## Run BF (after fixes)

### Latency by kind

| kind | count | ok | 4xx (by code) | 5xx | timeouts/errors | p50 ms | p90 ms | p95 ms | p99 ms | max ms | rps |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `driver.signin` | 100 | 100 | 0 (-) | 0 | 0 | 2,129 | 5,096 | 6,324 | 50,547 | 51,383 | 0.94 |
| `driver.turn` | 100 | 98 | 0 (-) | 2 | 0 | 98,816 | 146,008 | 155,608 | 158,200 | 159,329 | 0.47 |
| `ops.approve` | 16 | 0 | 16 (422:16) | 0 | 0 | 282 | 597 | 836 | 1,372 | 1,506 | 0.81 |
| `ops.list_approvals` | 152 | 146 | 0 (-) | 0 | 6 | 102 | 338 | 2,650 | 10,021 | 10,062 | 0.63 |
| `portal.cross_probe` | 100 | 0 | 100 (404:100) | 0 | 0 | 130 | 411 | 476 | 790 | 830 | 3.47 |
| `portal.poll` | 1276 | 1057 | 0 (-) | 0 | 219 | 225 | 10,014 | 10,020 | 10,028 | 10,040 | 5.50 |
| `portal.signin` | 100 | 100 | 0 (-) | 0 | 0 | 260 | 583 | 779 | 1,092 | 1,394 | 3.45 |
| `driver.chat` | 100 | 100 | 0 (-) | 0 | 0 | 300 | 6,794 | 7,349 | 8,187 | 28,535 | 0.47 |
| `ops.gate` | 143 | 136 | 0 (-) | 0 | 7 | 97 | 357 | 2,075 | 10,021 | 10,045 | 0.59 |
| `ops.login` | 2 | 2 | 0 (-) | 0 | 0 | 1,346 | 1,442 | 1,454 | 1,464 | 1,466 | 457.98 |
| `ops.reject` | 2 | 2 | 0 (-) | 0 | 0 | 327 | 411 | 422 | 430 | 432 | 1.26 |

### Turnaround per order (funnel)

| step (time since delay_reported) | orders reached | median | p90 |
|---|---|---|---|
| `delay_reported` | 100 / 102 (98%) | - | - |
| `options_shown` | 0 / 102 (0%) | n/a | n/a |
| `held` | 0 / 102 (0%) | n/a | n/a |
| `requested` | 0 / 102 (0%) | n/a | n/a |
| `confirmed` | 0 / 102 (0%) | n/a | n/a |
| `gate_in` | 0 / 102 (0%) | n/a | n/a |
| `gate_out` | 0 / 102 (0%) | n/a | n/a |

### Concurrency

- Ops approvals: **0 won**, **16 lost** the race; losers received: HTTP 422 x16. 5xx: 0.
- Contested windows (slots claimed by more than one shipment): 0.
- Slots left with more than one active claim: 0 (must be 0).
- Database peaks: 50 connections, 27 active, 11 idle in transaction, 22 waiting on locks (max 22 ungranted lock rows at once); 33 samples.
- Peak CPU: loadstk-api-1 267%, loadstk-sweeper-1 91%, loadstk-driver-chat-1 82%, loadstk-web-1 23%.
- Peak memory: loadstk-api-1 428 MB, loadstk-driver-chat-1 139 MB, loadstk-sweeper-1 75 MB, loadstk-web-1 42 MB.

### Customer portal

- Poll latency: p50 225 ms, p95 10,020 ms over 1,276 polls.
- Confirmed to visible lag: no `portal_seen` events.
- Cross-customer probes refused: **100 / 100**.
- Violations recorded by the actors: **0**.

### Integrity

| check | result | meaning | counts | offender ids |
|---|---|---|---|---|
| `double_booking` | PASS | no slot has more than one active claim | slots_with_multiple_active_claims=0, slots_with_multiple_active_appointments=0, shipments_with_two_confirmed_bookings=0, unique_index_present=1, contested_slots=0 | - |
| `confirmed_by_ops` | PASS | every confirmed booking has an ops actor in the audit log | confirmed_claims=0, without_ops_actor=0, confirm_audit_by_non_ops_actor=0 | - |
| `holds_resolved` | PASS | every hold resolved (grace 120s) | holds_total=0, expired=0, released=0, cancelled=0, requested_or_later=0, still_held_within_grace=0, held_past_expiry=0 | - |
| `driver_daily_cap` | PASS | no driver above 8 slots per local day | cap=8, driver_days_checked=0, peak_slots_per_driver_day=0, over_cap=0 | - |
| `orphans_and_consistency` | PASS | claims, slots and appointments agree | claims_checked=0, missing_shipments=0, orphan_claims=0, claim_appointment_mismatch=0, status_inconsistent=0, active_appointment_without_claim=0 | - |
| `stages` | PASS | stages monotonic; only staff/ops set stages | stage_events=0, shipments_with_stages=0, driver_reports=0, non_monotonic_shipments=0, events_set_by_driver=0, status_moved_by_report_only=0 | - |
| `metering_and_traces` | PASS | usage and spans present for every shipment; no free text in usage | shipments=100, with_usage=100, with_spans=100, usage_rows=2454, span_rows=20322, usage_rows_with_free_text=0 | - |
| `escalations` | PASS | 98 escalations raised | total=98, trigger_E10=98 | - |

LLM cost: 0.0000; tokens in 0, out 0; unpriced usage rows 0. Summed from `usage_events` x `price_book`.

Escalations by trigger: E10 x98.

## Issues found

Auto-listed from events, 5xx counts and integrity results:

- Run A: 5xx by kind: `driver.turn` x11
- Run A2: 5xx by kind: `driver.turn` x41, `driver.chat` x2
- Run AF: 5xx by kind: `driver.turn` x2
- Run B: 5xx by kind: `driver.signin` x1, `driver.turn` x14, `driver.chat` x1
- Run BF: 5xx by kind: `driver.turn` x2

## Lead notes and recommendations (first round, before the fixes)

### Parallel-handling story

```mermaid
flowchart LR
  P["100 drivers + 100 customers + 2 ops"] --> Q["Approvals read: ~0.2 s CPU per open order, every call"]
  P --> R["each chat turn pins 1 DB connection incl. LLM wait"]
  Q --> S["api CPU 250-325%, calls abandoned by the client keep running"]
  R --> T["pool 10+60 per worker used up"]
  S --> U["portal polls, ops reads, driver turns time out"]
  T --> V["HTTP 500 on driver messages, portal lookups and usage metering"]
```

- **What held:** the money path. 319 claim rows in Run A, 280 in A3: the unique-slot index and the locked claim path never let two active claims share a slot, even with 20 contested windows. Losers always got a clear answer: drivers who lost a window were told "no longer available" and offered a new search (about 30 of 47 contested picks in A2 got that message; the other 17 got a 5xx). The two ops users raced on the same queue: the 5 losers got **HTTP 409 INVALID_STATE**, never a 500.
- **What did not hold:** latency and availability. Ops could not work the queue at all while drivers were active. Under pool exhaustion some replies were HTTP 500 or 502/503 with no driver-friendly message (the driver app shows a generic error).
- **Graceful?** Partly. Business refusals (race, window gone, not feasible, unknown tracking id, rate limit) are clean 4xx with outcome codes. Overload failures are not: they surface as raw 500s and as client timeouts of 10 s to 4 min, and the server keeps working on requests nobody waits for.
- **Resources:** api container peak CPU 250-325% (of 8 cores), 270-540 MB; Postgres peaks of 150-160 connections with 56-79 sitting idle in transaction; the sweeper reached 126% CPU in Run A. The load DB shares the Postgres container with the live orbit app, so orbit-pg CPU rose during the runs (the live app's own containers were not touched).
- **LLM cost:** 0 (stand-in) and 0 (free model; the price book has no row for it, so 1,376 usage rows are "unpriced"). Run B used 5.47M input and 0.26M output tokens.
- **Trace and metering completeness:** spans and usage rows exist for all 100 shipments in every run, but **usage metering is lossy under pool pressure**: the log shows "graph metering failed for LLM_INPUT_TOKENS" 30 times in Run B (rows dropped, run continues). Real cost would be under-reported under load.

### Issues found (no code was changed for these; the user decides)

| # | Severity | Where | What | Repro |
|---|---|---|---|---|
| 1 | High | `src/setuhaul/ops_views/queues.py` lines 73-79 and 90-101 (`approval_queue`, called by `GET /api/v1/ops/approval-queue`, `api/ops.py:492`) | One `slot_options()` (load facts + feasible-run search + ranking, about 0.35 s CPU each) per unbooked order and per requested booking, on every call, all inside one open DB connection. Cost grows with open orders: 100 orders = 12-35 s per call. The connection shows as `idle in transaction / ClientRead` because Python is busy, not because of a lock. Requests the client gave up on keep computing (47-61 active queries seen), which starves everything. | Seed 100 valid orders without bookings, log in as OPS, `GET /api/v1/ops/approval-queue`: 20+ s. Two users reloading it every few seconds drives the api to 250%+ CPU |
| 2 | High | `src/setuhaul/agent/runner.py:67-72` (`run_turn`), pool in `config.py:23-24` | A session advisory lock is taken on `engine.connect()` and the connection stays checked out, with an open transaction, for the whole turn including every LLM call. In-flight turns x 1 connection (plus tool connections) per worker must stay under 70, else the 30 s pool wait ends in `QueuePool limit ... timed out` | Start 100 drivers within 60 s (Run A2): 17 x HTTP 500, 18 x 502, 6 x 503 on `/driver/messages`; portal lookups fail at `portal/ratelimit.py:24`; usage rows dropped at `agent/nodes.py:106` |
| 3 | Medium | same as 2 | With the real model (avg 21 s per call) a turn pins its connection about 10x longer than with the stand-in, so the limit is reached with far fewer drivers | Run B: 14 x 5xx on 251 turns |
| 4 | Medium | agent output guard (`agent/guards.py`) with the free model | 72 of 100 drivers got "passed to the ops team" (E10 `AGENT_UNRESOLVED:OUTPUT_GUARD`) on their first messages; the model's replies were rejected by the guard. 72 open hand-offs for ops. Which rule fires is visible per run in the chat run view; I did not dig further (no message text is stored) | Run B, `escalations` table |
| 5 | Medium | `POST /driver/signin` | Burst of 100 sign-ins: p50 6.2 s, p95 20.8 s on 2 workers (password hashing is CPU-bound, 3 candidates each) | Run A2 |
| 6 | Low | holds vs slow turns | The 10-minute hold clock runs while a driver waits on slow replies: holds expired unrequested: 10 in A, 35 in the A2 orders, 32 in B | Run A |
| 7 | Info | Gate and docks view | Only windows starting within about 2 h can be gated in, so only 18 of 62 confirmed trucks could be driven through the stages in the time box. By design; plan test data accordingly | Run A3 |
| 8 | Info | harness | The ops actor retried a legacy seeded booking (SHP1014) 21 times and got a clean 422 NOT_FEASIBLE each time. A checker false positive on multi-slot claim rows was fixed in `checks.py` (only the first claim row of a booking has an appointment) | n/a |

### Recommendations

1. **Approvals queue:** return the queue without options (the function already has `with_options`) and load alternatives per item on demand; cap or cache searches; stop work when the client disconnects.
2. **Chat turns:** do not hold a pooled connection across LLM calls. Take the per-thread lock in a short transaction with a state flag, or use a small separate pool and wait for it with a bounded queue. Return 429/503 with `Retry-After` and a plain driver message instead of 500 when busy.
3. **Pool and workers:** size pool x workers against peak concurrent turns; raise only after fixing 1 and 2, and re-run this test.
4. **Metering:** write usage rows outside the request's pool, or queue them, so overload cannot silently drop them.
5. **Driver messages:** when a turn fails, the driver should be told to try again in a minute (and the message not lost).
6. **Real model:** check why the output guard rejects the free model's replies before relying on it; the hand-off rate was 72%.
7. **Re-run:** `docker compose` stack and runner are in the repo; after fixes run the one-line command in `scripts/loadtest/README.md` and compare.

### Limits of this test

One machine (8 cores, 5.7 GB for Docker) runs the clients, the app and Postgres, and the DB server is shared with the live orbit app. Orders are synthetic and all hit two facilities. All simulated users share one IP. Run A2/A3 are one split of what Run A did together. Numbers are one run each, not averages.

### After the fixes: what still limits throughput, and new issues

What still limits throughput (AF, default config):

1. **CPU of the two api worker processes** (355% peak, sweeper 108%, driver-chat 137%). Sign-in hashing (3 password checks per driver sign-in, plus tracking-id hashing for 100 customers) and the LangGraph turn itself are CPU-bound in Python. Burst of 300 users in one minute: sign-in p50 24 s, portal poll p95 10 s in the first minutes. More workers (the machine has 8 cores) or a smaller burst is the next lever; I did not run a tuned config.
2. **Driver turn latency 72 s p50** with a 1.5-4 s stand-in LLM (about 3 calls = 5-12 s of waiting): the rest is queueing for CPU.
3. **LLM provider.** With a real model each turn also pins a worker thread for 20-90 s; see N2.
4. **One machine** shares CPU with Postgres and the client.

| # | Severity | Where | What | Repro |
|---|---|---|---|---|
| N1 | Low | `src/setuhaul/agent/runner.py:50` (`make_checkpointer`, called from `api/driver.py:99` on the first chat request) | Cold-start race: with 2 workers on a fresh database both run the checkpoint table setup at once and one fails with `UniqueViolation checkpoint_migrations_pkey`, so the **first chat request per worker returns HTTP 500** (2 per run in AF and BF; probably part of the 5xx in the first round too). Once per deploy. Fix: run the checkpoint setup in the migrate step | Fresh DB, 2 workers, first two driver messages at the same time |
| N2 | Medium | chat turns are sync endpoints (`api/driver.py:162`) | When the LLM hangs, each turn holds a worker thread for about 92 s. In BF, 98 blocked turns coincided with 219 of 1,276 portal polls and 6 of 152 Approvals reads timing out although api CPU was only 267%. Likely thread-pool starvation (default 40 threads per worker); I did not confirm it in code. Fix idea: bound concurrent chat turns and answer 503 early, or run chat turns in their own worker pool | Run BF |
| N3 | Medium | LLM fallback | Behaves gracefully (driver told the request went to ops, hand-off record opened) but only after about 92 s, and every new message waits another 92 s. No circuit breaker: during an outage each driver keeps tying up a thread. Add a fast-fail after repeated LLM_TIMEOUTs | Run BF |
| N4 | Info | harness | The ops actor retries legacy seeded bookings (29 clean 422s in AF); `ops.py` unchanged since the lazy options endpoints are not needed to confirm | AF |

### Updated recommendations

1. Done in the tree (bugs 1, 2, 5): re-run confirmed they hold. Keep this scenario as the regression test (`scripts/loadtest/README.md`).
2. Do N1 (move checkpoint setup to migrate) and N2/N3 (bound and fast-fail chat turns) before real traffic with a real LLM.
3. Then re-run with `--workers 4` and a smaller burst (ramp 180 s) to see the next ceiling.
4. Re-run `--llm openrouter` (full scenario) when the provider answers, to get real-model turnaround and rate-limit behaviour.
5. Run the stage part during the working day (windows must fall on the same facility day).
