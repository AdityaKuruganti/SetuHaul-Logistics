# Decision evidence (samples behind the decision register)

All output below is real: from the seeded data (`SetuHaul_Data_Package`, snapshot time 4 Aug 2026 08:00 IST) or from tests run on 2026-11-29. Raw engine output: `decision-evidence-raw.txt` (made by `tests/test_submission_evidence.py`). Chat bot wording in the sample chats is the system prompt's rule (`src/setuhaul/agent/prompts/system.md`); the fake-LLM runs script only the tool path, code decides every outcome.

## D1. Three example chats: what we ask before showing options

Fields the tools need (`src/setuhaul/agent_tools/schemas.py`): which load (`shipment_id`, from the sign-in session or asked), a new arrival time (`declared_eta_ts` OR `delay_minutes`, exactly one), confidence, reason code (optional), earliest/latest wanted (optional). Nothing else is asked.

**Chat 1 - everything given (SHP1006, THR001).**
- Driver: "Traffic after Shahpura. Reaching around 11:20. Any slot after 12?"
- Bot calls `record_eta_update(declared_eta_ts=11:20, reason=TRAFFIC)` then `search_window_options` straight away (reads only, reserves nothing).
- Bot: 3 windows with dock, start-end, slot count. "Nothing is reserved yet. Which one?"

**Chat 2 - ETA missing or vague (SHP1013, THR003).**
- Driver: "I am late by one hour."
- Bot asks one question: "Does one hour mean your new arrival time is 11:00, or may the delay continue for another hour?" (seed agent message MSG006).
- Driver: "11:00." -> ETA recorded (confidence as the driver sounds; the seed row is LOW); options carry the warning `ETA_LOW_CONFIDENCE` (tier 1, ranked lower). Seed message MSG005 has `requires_human_review = 1`.

**Chat 3 - which load? (DRV004, THR010).**
- Driver: "I will be late by 45 minutes." The driver has SHP1004 and SHP1020.
- Bot: "You have two shipments assigned today. Are you referring to ORD-260804-004 or the later ORD-260804-020?" (seed MSG017). No tool that changes anything runs until the load is known. In the product the thread is bound to the load by the handover-code session (`channel/orchestrator.py`); with several open loads and no session, `shipment_id` stays NULL and the graph asks "which load?".

## D2. Message-to-rows trace for an unclear case (THR010, "late by 45 minutes")

| Step | Rows touched | Rule |
|---|---|---|
| 1 | `drivers` DRV004 found from the signed-in session (handover code + truck number), never from message text | `auth/handover.py` |
| 2 | `shipments WHERE driver_id = DRV004 AND status NOT IN (COMPLETED, CANCELLED)` returns SHP1004 and SHP1020 (data audit Q10) | `channel/orchestrator.resolve_thread` |
| 3 | Two open loads -> `chat_threads.shipment_id = NULL` (seed THR010 has exactly this) and a `driver_exceptions` row with `shipment_id NULL`, `NEEDS_INFORMATION` (EXC010) | no guessing |
| 4 | Bot asks which order reference; the answer binds the load; the appointment is then `shipments -> capacity_claims / appointments WHERE shipment_id = ... AND is_current` | one active booking per shipment (unique index) |
| 5 | `message_intake` row keyed on `message_id` is written first, so a redelivery is not processed twice | `channel/intake.py` |

## D3. ETA rule on two messages (real engine output)

Rule (`src/setuhaul/eta/service.py`): latest driver/ops update wins; else original ETA shifted by actual departure delay (MEDIUM); else late-not-departed (LOW); else plan (HIGH). Range = point +/- 0 (HIGH), 15 (MEDIUM), 30 (LOW) min, all configurable. A truck in transit cannot arrive in the past.

| Message | Plan ETA | Result |
|---|---|---|
| SHP1006 "Reaching around 11:20" | 10:20 | point 11:20, range 11:20-11:20, HIGH, source DRIVER_DECLARED |
| SHP1013 "late by one hour" | 10:00 | point 11:00, range 10:30-11:30, LOW, source DRIVER_DECLARED |

Feasibility uses the LATEST end of the range plus a 10-min arrive-by buffer. LOW confidence adds the warning `ETA_LOW_CONFIDENCE`.

## D4. Feasibility check run on three shipments (seed, rule `WITHIN_SLOT`)

| Shipment (seeded booking) | Feasible | Reasons |
|---|---|---|
| SHP1003 (CONFIRMED, SLOT-JAI-002) | yes | none |
| SHP1005 (CONFIRMED, SLOT-JAI-030, D3) | no | OVERWEIGHT_FOR_DOCK, DOCK_EVENT_BLOCKS, UNLOAD_EXCEEDS_SLOT, ETA_TOO_LATE |
| SHP1014 (PENDING, SLOT-JAI-004, D1) | no | OVERWEIGHT_FOR_DOCK, UNLOAD_EXCEEDS_SLOT, ETA_TOO_LATE |

Check list (`feasibility/rules.py`): facility, dock active, dock type and reefer/heavy rules, load weight <= dock max, no blocking dock event, slot OPEN, inside operating hours, unload + 5-min buffer fits the run, not after the last new start (21:00 needs manual approval), ETA latest + 10 min <= start, slot not in the past. The same data audit queries (Q02, Q03, Q04, Q07) prove these defects exist in the supplied bookings.

## D5. What "available" means

A slot is available when it is OPEN, has no blocking dock event, and has no claim in HELD / REQUESTED / CONFIRMED / IN_PROGRESS. A held slot is NOT available to others. This differs from the supplied view `v_slot_availability`, which ignores holds: test `test_search_ignores_held_slots_unlike_the_supplied_view`. State needed: table `capacity_claims` (status, `expires_at`) plus partial unique index `ux_active_claim_per_slot`.

## D6. States, who moves them, what the driver sees

See table in `docs/architecture/setuhaul-architecture-detailed.md` ("States, where they live, and what the driver hears"). Code: `src/setuhaul/capacity/states.py` (`TRANSITIONS` names the operation allowed for each move). Test: `tests/test_capacity_states.py`.

## D7. Policy tested on competing trucks (real output, seed 08:00)

Standard-dock trucks asking at the same time: SHP1006 (HIGH), SHP1012 (NORMAL), SHP1013 (NORMAL, LOW ETA), SHP1014 (CRITICAL). Ranked options (reserve nothing):

| Truck | ETA | Top option | Tier |
|---|---|---|---|
| SHP1006 | 11:20 HIGH | D2 12:00-13:00 | 0 |
| SHP1012 | 11:10 HIGH | D2 12:00-13:00 | 0 |
| SHP1013 | 11:00 LOW | D2 12:00-14:00 (2 slots) | 1 (low-confidence ETA) |
| SHP1014 | 11:25 HIGH | D2 12:00-14:00 (2 slots, 21 t load) | 0 |

All four are offered the same window. The first valid hold wins; the others get `WINDOW_TAKEN` with fresh alternatives. Test on this: 50 parallel holds on one slot give exactly 1 HELD (`integrity-proof-output.txt`). Priority only orders the options shown; the system never pre-empts. Ops can use the priority reschedule (tests `tests/test_scheduling_reschedule.py`).

## D8. Facility-wide recalculation (partial)

`scheduling/facility.py` builds a per-dock sequence of all trucks from structured data and `scheduling/ranking.py` scores options (fit tier, then wait slots x 1.0 + idle tail x 0.1 + misuse penalty for reefer/heavy docks, then earliest start, then priority). Rule: recalculated on demand (ops screen, suggest endpoint, each search). Fixed work: IN_PROGRESS and CONFIRMED bookings. Objective: earliest feasible start with least idle dock time, never wasting scarce docks. Replay: the D7 table above is one replay at 08:00. Not built: automatic re-planning that moves confirmed bookings; ops does that with the priority reschedule.

## D9. Replayed cases (one each)

| Case | Replay | Result |
|---|---|---|
| Stale option | `test_window_taken_returns_alternatives_and_changes_nothing`, `test_unique_index_is_the_safety_net_when_the_snapshot_is_stale` | `WINDOW_TAKEN` + alternatives, nothing written. Options older than 15 min must be searched again (`agent_option_max_age_min`) |
| Cancellation | `test_cancel_confirmed_with_explicit_yes`, `test_cancel_needs_explicit_yes_true` | token (5 min) + explicit YES checked in code; swap is the default |
| Duplicate message | `test_duplicate_client_message_is_processed_once_and_returns_the_same_reply`, `test_parallel_redelivery_runs_the_graph_once` | one graph run, same reply |
| Retry | `test_replay_returns_same_result_with_no_second_effect`, `test_same_key_retried_concurrently_makes_one_claim`, `test_a_failed_turn_can_be_redelivered` | same idempotency key = same result, no second effect |

Targeted run on 2026-11-29 of the files holding these tests (channel, idempotency, cancel, holds, states, ranking, reschedule, sweeper timers, ETA, feasibility rules, waitlist, suggestions): **415 passed**.

## D10. No feasible slot

Real engine output for SHP1015 (reefer, ETA 18:30): reasons `ETA_TOO_LATE, DOCK_TYPE_MISMATCH, REEFER_REQUIRED, DOCK_EVENT_BLOCKS, SLOT_NOT_OPEN`; data audit Q19 shows 0 OPEN reefer slots after 18:30. The run in `scenario-run-output.txt` ends in an E4 escalation with this hand-off record (structured facts only, no free text): trigger E4, summary NO_WINDOW, ETA range, open claims (none), booking snapshot, driver message ids, recent tool results (`search_window_options -> NO_FEASIBLE_WINDOW, ETA_TOO_LATE`).

Driver message sent (config `agent_reply_escalated`): "I've passed this to the SetuHaul ops team with everything you told me. They will contact you shortly."

## D11. Two refusal messages in plain words

1. Window taken (tool outcome `WINDOW_TAKEN` with alternatives; the wording is written by the LLM from the tool result, so this is an example, not fixed text): "Sorry, that window was just taken by another booking. These are the closest ones that still fit: ..." No other driver or truck is named (prompt rule).
2. Nothing fits (E4, fixed text from config): "I've passed this to the SetuHaul ops team with everything you told me. They will contact you shortly."

Also fixed texts: waiting list lost ("The window offered to you is no longer available. You keep your place in line."), cancel prompt expired ("The cancel request timed out. Your booking is unchanged."). Gap: an ops rejection (`BOOKING_REJECTED`) has no notification route yet; the driver learns it in chat when asked.

## D12/D13

D12 list is in the pack. D13: `integrity-proof-output.txt` (64 passed).
