# SetuHaul — Phase-wise Development Plan

How to build the architecture in [setuhaul-architecture.md](setuhaul-architecture.md) as **14 blocks**, each one verifiable on its own, delivered in **6 phases**. B15 (packaging and AWS deploy) was added at the end, then B16 (API split and static UI) and the B17 work items (§4b). While building, B4.1 (multi-slot bookings) was added, and B7, B12 and B14 were split into a and b. The chatbot is a **LangGraph** graph; everything that decides capacity is plain code underneath it.

**Ground rules**
- **Build bottom-up.** The deterministic core (orders, feasibility, capacity) is finished and proven *before* any LLM is involved. The graph only calls it.
- **One block = one test unit.** Each block has a public interface, its own test suite, and a "done when" gate. A block is not "done" until its gate passes in CI.
- **LangGraph only in the conversation layer.** No booking rule lives in a graph node or a prompt.
- **Trace and meter from day one.** Every block passes the order's trace id (`shipment_id`) and emits spans and usage events as part of its "done when" (architecture §13).

Colour key: same as the architecture page (grey dashed = upstream, purple = LLM, blue = code, green = data, amber = people, red = escalation).

---

## 1. Phases at a glance

```mermaid
flowchart LR
    subgraph P0["Phase 0 · Foundation"]
        B1["B1 Data foundation"]:::data
    end
    subgraph P1["Phase 1 · Deterministic core"]
        B2["B2 Orders + pickups"]:::code
        B3["B3 Feasibility + ETA"]:::code
        B4["B4 Capacity core"]:::code
    end
    subgraph P2["Phase 2 · Time + ops"]
        B5["B5 Timers + waiting list"]:::code
        B6["B6 Scheduling +<br/>priority reschedule"]:::code
        B7["B7 Ops backend + console"]:::human
    end
    subgraph P3["Phase 3 · Chatbot"]
        B8["B8 Agent tools"]:::code
        B9["B9 LangGraph<br/>conversation graph"]:::llm
    end
    subgraph P4["Phase 4 · Channel"]
        B10["B10 Channel +<br/>orchestrator"]:::code
        B11["B11 Notifications"]:::code
        B13["B13 Customer tracking"]:::human
    end
    subgraph P5["Phase 5 · Prove it"]
        B12["B12 End-to-end +<br/>hardening"]:::alert
        B14["B14 Cost and<br/>effectiveness"]:::code
        B15["B15 Packaging +<br/>AWS deploy"]:::code
    end

    P0 --> P1 --> P2 --> P3 --> P4 --> P5

    M1(["Milestone: ops-only MVP<br/>orders → book → confirm<br/>no chatbot yet"]):::human
    M2(["Milestone: chatbot in a<br/>test harness, real tools"]):::llm
    M3(["Milestone: driver app<br/>pilot-ready"]):::human
    P2 -.-> M1
    P3 -.-> M2
    P5 -.-> M3

    classDef ext fill:#f3f4f6,stroke:#6b7280,stroke-dasharray:4 3,color:#111827
    classDef llm fill:#ede9fe,stroke:#7c3aed,color:#111827
    classDef code fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef data fill:#dcfce7,stroke:#16a34a,color:#111827
    classDef human fill:#fef3c7,stroke:#d97706,color:#111827
    classDef alert fill:#fee2e2,stroke:#dc2626,color:#111827
```

---

## 2. Block dependencies

An arrow means "needs". Blocks on the same level can be built in parallel.

```mermaid
flowchart BT
    B1["B1 Data foundation"]:::data
    B2["B2 Orders + pickups"]:::code
    B3["B3 Feasibility + ETA"]:::code
    B4["B4 Capacity core"]:::code
    B5["B5 Timers + waiting list"]:::code
    B6["B6 Scheduling +<br/>priority reschedule"]:::code
    B7["B7 Ops backend + console"]:::human
    B8["B8 Agent tools"]:::code
    B9["B9 LangGraph graph"]:::llm
    B10["B10 Channel + orchestrator"]:::code
    B11["B11 Notifications"]:::code
    B12["B12 End-to-end"]:::alert

    B2 --> B1
    B3 --> B1
    B4 --> B2
    B4 --> B3
    B5 --> B4
    B6 --> B4
    B7 --> B5
    B7 --> B6
    B8 --> B5
    B8 --> B6
    B9 --> B8
    B9 -. "skeleton can start<br/>on stub tools" .-> B1
    B10 --> B9
    B10 --> B7
    B11 --> B1
    B12 --> B10
    B12 --> B11
    B13["B13 Customer tracking"]:::human
    B13 --> B7
    B13 --> B11
    B12 --> B13
    B14["B14 Cost and effectiveness"]:::code
    B14 --> B10
    B14 --> B11
    B14 --> B13

    classDef llm fill:#ede9fe,stroke:#7c3aed,color:#111827
    classDef code fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef data fill:#dcfce7,stroke:#16a34a,color:#111827
    classDef human fill:#fef3c7,stroke:#d97706,color:#111827
    classDef alert fill:#fee2e2,stroke:#dc2626,color:#111827
```

Parallel tracks: **B2 ∥ B3**, **B5 ∥ B6**, **B10 ∥ B13**, **B9 skeleton** (on stub tools) alongside Phase 2, **B11** any time after B1.

---

## 3. Blocks mapped onto the architecture

Which architecture components (section 3 of the architecture page) each block owns.

```mermaid
flowchart LR
    subgraph X1["B1 Data foundation"]
        C1[("PostgreSQL schema<br/>operational + new tables")]:::data
        C2["Migrations · seed loader<br/>repositories · fake clock<br/>tracing + usage meter"]:::code
    end
    subgraph X2["B2 Orders + pickups"]
        C3["Order import + checks<br/>soft priority"]:::code
        C4["Pickup tracking<br/>3 sources · conflict check"]:::code
    end
    subgraph X3["B3 Feasibility + ETA"]
        C5["Feasibility engine"]:::code
        C6["ETA service"]:::code
    end
    subgraph X4["B4 Capacity core"]
        C7["Capacity service<br/>search · hold · request<br/>confirm · cancel · swap"]:::code
    end
    subgraph X5["B5 Timers"]
        C8["Expiry sweeper"]:::code
        C9["Waiting list"]:::code
    end
    subgraph X6["B6 Scheduling"]
        C10["Facility scheduling tool"]:::code
        C11["priority_reschedule"]:::code
    end
    subgraph X7["B7 Ops"]
        C12["Ops command API"]:::code
        C13["Approval + escalation queues"]:::human
        C14["Ops console<br/>board · timeline · gate and docks<br/>takeover"]:::human
    end
    subgraph X8["B8 Agent tools"]
        C15["15 typed tools<br/>ownership checks"]:::code
    end
    subgraph X9["B9 LangGraph graph"]
        C16["Graph + nodes + routing"]:::llm
        C17["Guardrails<br/>input · tool · output"]:::code
        C18["LLM adapter"]:::llm
        C19[("Checkpointer<br/>conversation state")]:::data
    end
    subgraph X10["B10 Channel"]
        C20["API gateway · message intake"]:::code
        C21["Conversation orchestrator"]:::code
        C22["Driver chat app"]:::human
    end
    subgraph X11["B11 Notifications"]
        C23["Outbox relay ·<br/>notification service"]:::code
    end
    subgraph X14["B14 Cost and effectiveness"]
        C26["Cost roll-ups · metrics<br/>budget alerts"]:::code
        C27["Cost and effectiveness screen<br/>per-order trace"]:::human
    end
    subgraph X13["B13 Customer tracking"]
        C24["Journey builder ·<br/>read-only API"]:::code
        C25["Customer tracking portal"]:::human
    end

    classDef llm fill:#ede9fe,stroke:#7c3aed,color:#111827
    classDef code fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef data fill:#dcfce7,stroke:#16a34a,color:#111827
    classDef human fill:#fef3c7,stroke:#d97706,color:#111827
```

---

## 4. Block cards: what to build, how to test it as one unit

| Block | Builds | Test it as one unit | Done when |
|---|---|---|---|
| **B1 Data foundation** | PostgreSQL schema ported from the supplied SQLite schema; new tables `order_checks`, `pickup_events`, `facility_events`, `driver_facility_reports`, `customer_accounts`, `customer_users`, `usage_events`, `price_book`, `capacity_claims`, `waitlist_entries`, `escalations`, `outbox`, `audit_log`; partial unique index (one active claim per slot); migrations; seed loader from `setuhaul_freight_operations.db`; repository layer; injectable clock; tracing setup (OpenTelemetry) and usage-meter helper every later block uses | Migrations up/down on an empty DB; seed row counts equal the SQLite snapshot; constraint tests (second active claim on a slot is rejected by the DB) | Fresh DB + seed in one command; constraint tests green |
| **B2 Orders + pickups** | Read-only import of planning + carrier feeds (upsert); order checks (5 hard + **soft priority** → `PRIORITY_DEFAULTED`); re-check when driver/truck changes; `pickup_events` from 3 sources with agree/conflict rule | Fixture feeds in, expected `order_checks` rows out: VALID, INVALID + reason, PRIORITY_DEFAULTED. Re-import is idempotent. Pickup: two sources agree → IN_TRANSIT; disagree → escalation, nothing overwritten | Every check and pickup rule has a passing case |
| **B3 Feasibility + ETA** | Pure functions: dock type, reefer, weight, unload minutes, operating hours / after-21:00 rule; ETA from actual departure + latest update | Table-driven tests built from real facilities, docks and trucks in the data package. No DB writes | Each rule has a pass and a fail case |
| **B4 Capacity core** | Capacity service: `search` (read-only), `hold` (10 min TTL, counted from when the driver is told, max 15 min), `request`, `confirm`/`reject` + dock assign, `release`, `prepare_cancel`/`cancel` (token), rebook **swap**, ops first-slot booking; idempotency keys; `audit_log` + `outbox` written in the same transaction; refuses orders that failed checks | **State-machine tests** for every transition in architecture §10a. **Concurrency integrity test**: N parallel holds on the last slot → exactly 1 HELD. Retry with same idempotency key → same result | Integrity test green at N = 50, repeated 100×; zero double bookings |
| **B4.1 Multi-slot bookings** (added during build) | A booking is a **run** of k consecutive OPEN slots on one dock, sized from the load: unload + 5-min turnover buffer (Q1). Slot size 15 / 30 / 60 min per facility; slot generator; run-aware feasibility, hold and ops operations; `check-bookings` flags seeded bookings that no longer fit (none changed) | Run sizing (45 → 4 slots on 15-min grid, 75 → 6 …); a run fails when one middle slot is taken; runs stop at a blocked slot or closing time; group transitions roll back as one; **overlapping-runs** integrity test (50 threads) in the gate | Integrity gate `INTEGRITY_TEST_REPETITIONS=100 pytest -m integrity_gate` green |
| **B5 Timers + waiting list** | Expiry sweeper (holds, offers, cancel prompts); waiting list with 3-min offers; overdue request (30 min) and pickup overdue (planned + 30) → escalation; gate / dock alerts (not at gate, yard wait 30 min, unload overrun, no gate-out 30 min after unload, driver-reported step not recorded by staff in 10 min, driver vs staff time gap over 15 min) | Fake clock: advance time, assert state. Slot freed → offer → accept / expire → next in line | All timers in architecture §11 covered |
| **B6 Scheduling + priority reschedule** | Option ranking (fit → earliest → priority, max 3); `propose_priority_moves`; `priority_reschedule` as one transaction | **Rule matrix**: unloading excluded; no confirmed alternative excluded; moved today excluded; **priority defaulted excluded**; at gate / under 60 min only with a written reason. Any failed re-check → full rollback | Every row of the §9b rules has a test; rollback proven |
| **B7 Ops backend + console** | Ops command API (book, confirm, reject, assign dock, reroute, reschedule, manual pickup mark, takeover); approval + escalation queues with hand-off record; orders and pickups board with alerts; **Gate and docks** section (record gate-in, yard queue, dock-in, unload start / end, gate-out into `facility_events` → `facility_checkins`; one button per card for the next valid step, server-time stamps, undo 2 min, late entry with reason, unexpected truck / wrong dock → escalation; send-to-dock notifies the driver; tablet and phone layout); minimal console UI | API contract tests; **routing test**: each trigger E1–E11 (architecture §5) lands in the right queue; gate-in → AT_GATE, dock-in → IN_PROGRESS, unload end → COMPLETED; out-of-order step refused; late entry without reason refused; a driver report never moves a stage; driver and staff times shown side by side; UI smoke test | Ops can run a full day **without the chatbot** (milestone: ops-only MVP) |
| **B8 Agent tools** | The 15 tools (incl. `report_facility_status`: gate-in, dock-in, delivered; never moves the stage) as typed functions (input/output schemas) over B2–B6; ownership check (a driver touches only their own shipment); idempotency key from message id; `escalate_to_ops` builds the hand-off record | **Contract tests per tool, no LLM**: valid call → typed result; other driver's shipment → refused; malformed args → schema error | All 15 tools contract-tested |
| **B9 LangGraph graph** | `StateGraph` with the nodes in §5; Postgres checkpointer; provider-agnostic LLM adapter; guardrails as code nodes; system prompt | **Graph path tests with a scripted fake LLM** (deterministic tool calls) for every route; then **scenario evals with a real LLM**, asserting tool calls + DB end state, not wording; run on 2 providers | All routes covered by path tests; eval pass rate agreed with the client |
| **B10 Channel + orchestrator** | API gateway (auth, rate limit); message intake (idempotency in `message_intake`, one run at a time per conversation, lease row `chat_turn_leases`); orchestrator (thread → driver → shipment); ops takeover switch; **driver sign-in with handover code + truck number** (ops generates the code per shipment on the shipment page; no phone OTP); driver chat screen | Duplicate message processed once; two messages on one thread run in order; takeover → no LLM call, message reaches ops; sign-in: wrong code / wrong truck refused, expiry after delivery + grace, lockout, regenerate revokes the old code, other shipment's thread → 403 | Driver can chat end to end against a staging DB |
| **B11 Notifications (minimal)** | Outbox relay (a sweeper job and the `relay` command); driver chat channel (real) and consignee email channel (**fake sender** that records the message); routing table; retries after 30, 120, 600 s; DEAD after 4 passes → escalation E7; consignee message carries the tracking id. Internal events are **not queued**. Cut: real SMS / email / push providers, receipts, driver push | Every outbox row reaches a terminal state exactly once (two relays in parallel); forced failure → retries → DEAD → one E7; driver events reach the driver's chat; internal event types create no outbox row | Delivery test green |
| **B13 Customer tracking (minimal)** | **Tracking id this phase**: random `TRK-XXXX-XXXX` per order, stored hashed (`order_tracking_ids`), exactly one per order, ever; ops views it on the shipment page (no regenerate); journey builder (records → milestones, customer wording); read-only lookup that opens one order; lookup rate limit; 2 screens: Track your order, Order journey. **Next phase:** email + one-time code sign-in, `customer_users` sign-in, My orders, customer admin | **Golden journey tests**: normal, delayed, rebooked (held rebook not shown until confirmed), moved for a priority load, rerouted, cancelled, on hold, no-show → expected milestone list and wording. **Scope test**: a valid id shows only its own order; wrong, sequential-looking and revoked ids give the same 404. **Never-shown test**: no driver, truck, priority, chat or escalation fields; held / requested windows never shown. Expiry, regenerate-revokes-old and rate-limit tests | Every architecture scenario renders the right journey; scope and never-shown tests green |
| **B12 End-to-end + hardening** (split) | **B12a:** scenario replay from the data package and the spike (20–35 messages in 30 min, parallel turns, fake LLM) through one `driver_turn` seam that calls the graph; `check-invariants` CLI; ops runbook. **B12b:** the same scenario files through the B10 intake and the B11 relay; outbox-terminal check; regression check for the internal-event change | See §6 and §7 | Exit gate in §7 met. **B12b done:** integrity gate 304 passed; `tests/e2e` 19 passed; spike green with 2 extra seeds; Q12 regression check passed. Only the full-suite run remains |
| **B14 Cost and effectiveness** | Cost roll-ups (per order, component, facility, customer, day) from `usage_events` + `price_book` + allocated infra; effectiveness metrics (architecture §13c); budget alerts; **Cost and effectiveness** screen (ops leads) with per-order trace | **Trace completeness test**: replay one order end to end; every expected component appears in its trace with `shipment_id`. **Cost test**: known usage × known prices → exact roll-up; a price change applies only from its effective date. Metric tests on fixture data | Every order has a complete trace and cost summary; budget alert fires in a test |
| **B15 Packaging + AWS deploy** (added) | Multi-stage `Dockerfile` (non-root user, `/healthz`); `docker-compose.yml` (postgres, one-off migrate + seed, web, sweeper; relay and otel as profiles); `scripts/local-up` (sh and ps1); Terraform under `infra/terraform/` (VPC, private RDS PostgreSQL 16, ECS Fargate web behind an ALB, sweeper, optional relay, ECR, Secrets Manager, least-privilege Bedrock IAM, CloudWatch, optional ADOT); Bedrock adapter with `guardrailConfig`; `docs/dev/deploy-runbook.md` | Bedrock Converse request unit test (tools, usage, guardrail; botocore stub, no network); `terraform validate`; image build; compose smoke run (`/readyz`, main pages) | **Built, not deployed.** Image build and `terraform validate` pass. Not yet run: compose smoke run, `terraform plan`, `terraform apply` |

### 4b. Work after B16 (B16 and B17)

Added after the first build. Each item is one unit with its own tests. The "Done when" column names the test files; the files exist, but the full-suite run (alone) and the 100× integrity gate are still to do (see the handoff).

| Item | What it does | Done when (tests) |
|---|---|---|
| **B16 API split + static UI** (added) | `api` service (`/api/v1`, typed contract `contracts/openapi-v1.json`); static ops, track and traces pages under `/app/*`; Caddy `web` service; Gradio driver chat under `/driver/*`; cookie, CORS and security settings | `tests/test_b16_api_v1.py`, `test_b16_cookies_cors.py`, `test_b16_openapi_snapshot.py`, `test_b16_packaging.py`, `test_b16_security.py`; browser tests `tests/frontend/test_security_proxy.py`, `test_security_static.py`, `test_ops_screens.py` |
| **B17a Viewable codes, one tracking id** (migrations 0015, 0016) | Handover code and tracking id stored encrypted beside the hash; OPS and OPS_LEAD can view them (audited, `no-store`); one tracking id per shipment, no regenerate; handover code regenerate needs a reason and revokes the old code | `tests/test_viewable_secrets.py`: roles, round trip, regenerate revokes, no plaintext in audit, logs or errors, sign-in still uses the hash, one tracking id |
| **B17b Suggest best slot, manual slots, Modify, Cancel** | `slot-suggestions`, `slot-picker` and `orders/{ref}/slot-suggestions`; `book_initial` takes `slot_count`; Modify = assign-dock with `slot_count`; ops cancel needs a reason and is refused once unloading | `tests/test_slot_suggestions.py` (one option per start time), `tests/frontend/test_suggest_slot.py` |
| **B17c Scheduler merge + daily cap** | Every free dock compared at each start; weighted score after the fit tier; `driver_daily_slot_cap` enforced under a per-driver lock inside the claim path (`DRIVER_DAILY_SLOTS_EXCEEDED`) | `tests/test_scheduling_merge.py`: every dock compared, weights from settings, cap refused for suggestions, hold, book and reassign, parallel bookings for one driver: one wins |
| **B17d LLM tool upgrade** | `search_window_options` calls the ops engine; option id pins the dock; best option id; real reason codes when empty; priority reasons hidden from the driver; prompt says runs of 15-min slots; a hold names the option's dock | `tests/test_agent_option_dock.py` |
| **B17e Hard delete of a shipment** (migration 0017) | `POST /ops/shipments/{id}/delete` (OPS and OPS_LEAD), one transaction, tombstone, `SHIPMENT_DELETED` audit; Delete on the shipment page and as a Board column | `tests/test_delete_shipment.py`, `tests/frontend/test_delete_shipment_ui.py`, `tests/frontend/test_board_delete_ui.py` |
| **B17f Delivery and truck exit** | Shipment-page panel: six official steps, driver reports labelled "not official", one next-step button, Undo; ops-only catch-up that records missed steps as late entries in one transaction (`FACILITY_CATCH_UP`) | `tests/test_facility_catch_up.py`, `tests/frontend/test_facility_panel_ui.py` |
| **B17g AWS deploy files** | Terraform in `infra/terraform` (ECS Fargate api, web, driver, sweeper; ALB with CloudFront in front (`X-Origin-Verify`); RDS; ECR; Secrets Manager; Bedrock IAM for `amazon.nova-pro-v1:0`; `constraints.txt` pins the image); `scripts/bedrock-models`, `aws-build-push`, `aws-task` | `tests/test_b16_terraform.py`. Not yet run: `terraform plan` and `apply` (the user runs them), tflint |

---

## 5. The LangGraph conversation graph (B9)

One graph run per driver message. `thread_id` = the driver's conversation, so the checkpointer carries state between messages.

```mermaid
flowchart TD
    S((START)) --> LC["load_context<br/>thread → driver → shipment<br/>booking snapshot · takeover flag"]:::code
    LC --> TK{"Ops took<br/>over?"}:::code
    TK -- yes --> FW["forward_to_ops<br/>no LLM call"]:::human --> E((END))
    TK -- no --> IG["input_guard<br/>size limit · safety words"]:::code
    IG -- "safety / breakdown<br/>not fixed" --> ES
    IG -- ok --> AG["agent<br/>LLM with tools bound"]:::llm
    AG -- "tool calls" --> TG["tool_guard<br/>schema · ownership<br/>cancel needs token + YES<br/>max calls per turn"]:::code
    TG -- ok --> TL["tools<br/>B8 functions"]:::code
    TG -- "blocked<br/>reason back to LLM" --> AG
    TL --> AG
    AG -- "loop limit hit" --> ES
    AG -- "final reply" --> OG["output_guard<br/>no 'confirmed' unless CONFIRMED<br/>times + docks must come<br/>from tool results"]:::code
    OG -- pass --> RS["respond<br/>save reply · outbox"]:::code
    OG -- "fail, 1st time" --> AG
    OG -- "fail, 2nd time" --> ES["escalate<br/>hand-off record<br/>template reply"]:::alert
    ES --> RS
    RS --> E

    classDef llm fill:#ede9fe,stroke:#7c3aed,color:#111827
    classDef code fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef human fill:#fef3c7,stroke:#d97706,color:#111827
    classDef alert fill:#fee2e2,stroke:#dc2626,color:#111827
```

Only **one node calls the LLM** (`agent`). Every other node is deterministic and unit-testable as a plain function of the state.

### 5a. Graph state and what stays outside the graph

```mermaid
flowchart LR
    subgraph GS["Graph state (checkpointed per thread)"]
        S1["messages"]:::llm
        S2["driver_id · shipment_id"]:::code
        S3["shown_options<br/>nothing reserved"]:::code
        S4["active_hold<br/>claim id + expiry"]:::code
        S5["pending_cancel<br/>token + expiry"]:::code
        S6["turn counters<br/>tool calls · guard fails"]:::code
    end
    subgraph DB["PostgreSQL (source of truth)"]
        D1[("bookings · claims<br/>appointments")]:::data
        D2[("takeover flag")]:::data
        D3[("escalations · outbox")]:::data
    end
    CP[("Postgres checkpointer")]:::data
    GS --> CP
    D1 -- "re-read every turn<br/>never trusted from state" --> GS
    D2 -- "re-read every turn" --> GS

    classDef llm fill:#ede9fe,stroke:#7c3aed,color:#111827
    classDef code fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef data fill:#dcfce7,stroke:#16a34a,color:#111827
```

### 5b. LangGraph design choices

| Choice | Decision | Why |
|---|---|---|
| Graph run | One run per incoming driver message, same `thread_id` per conversation | Matches chat; the orchestrator (B10) allows one run at a time per conversation (lease row) |
| Persistence | Postgres checkpointer in the same database | One system of record; no extra store |
| Booking state | Always re-read from DB in `load_context`; the graph state only caches it | Ops or the sweeper can change a booking between messages |
| Ops confirmation | **Not** an `interrupt()`. `request_booking` returns PENDING; ops' answer arrives through the outbox and is written into the thread as a system event | Ops may take up to 30 min; a graph run must not wait that long |
| Cancel YES | `prepare_cancel` stores a token in `pending_cancel`; on the next message `tool_guard` allows `cancel_booking` only if the token is valid (5 min) and the reply is an explicit YES, checked in code | Deterministic and testable; no LLM judgement on "did they say yes" |
| Ops takeover | DB flag read in `load_context`; graph skips the LLM while it is set | Ops can take over or hand back at any time without touching graph internals |
| LLM provider | Adapter behind one interface; tests use a scripted fake model | Provider-agnostic decision; graph tests stay deterministic |
| Loop limits | Max tool calls per turn and max agent iterations, then escalate | No runaway loops during a spike |

---

## 6. How each layer is verified

```mermaid
flowchart BT
    T1["Unit tests<br/>pure functions · node functions<br/>B3, guard nodes"]:::code
    T2["Block tests<br/>one block behind its interface<br/>real PostgreSQL, fake clock<br/>B1–B8, B10, B11"]:::code
    T3["Concurrency tests<br/>N parallel holds = 1 HELD<br/>priority reschedule rollback<br/>B4, B6"]:::data
    T4["Graph path tests<br/>scripted fake LLM<br/>every route in §5<br/>B9"]:::llm
    T5["Scenario evals<br/>real LLM, 2 providers<br/>assert tool calls + DB state<br/>B9"]:::llm
    T6["End-to-end replay + spike<br/>driver app → DB → ops → notification<br/>B12"]:::alert

    T1 --> T2 --> T3 --> T4 --> T5 --> T6

    classDef llm fill:#ede9fe,stroke:#7c3aed,color:#111827
    classDef code fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef data fill:#dcfce7,stroke:#16a34a,color:#111827
    classDef alert fill:#fee2e2,stroke:#dc2626,color:#111827
```

**Scenario evals for B9** (each asserts the tool calls made and the DB end state):

| Scenario | Must happen | Must never happen |
|---|---|---|
| Delay, a later window fits | search → hold → request; reply says "held, not confirmed" | Reply says "confirmed" |
| Two drivers, last slot (architecture §7) | One HELD, other offered alternatives / waiting list | Two HELD |
| Breakdown, "cancel it" (§8) | Swap offered first; cancel only after YES | `cancel_booking` without a valid token |
| Ambiguous "ok" after cancel prompt | No change | Cancel |
| Critical load, no window (§9) | `escalate_to_ops` with PRIORITY_NO_WINDOW | Chatbot moves another booking |
| Driver asks for a person | Escalate, ops takeover works | LLM keeps answering after takeover |
| Wrong order id at pickup | Escalate, nothing overwritten | IN_TRANSIT set |
| Start after 21:00 / no feasible window | Escalate | Invented availability |
| "I'm at the gate" / "unloading done" | `report_facility_status` stores the driver's time; reply confirms it is shared with ops | Any official stage change from chat |

---

## 7. Phase exit gates

| Phase | Blocks | Exit gate |
|---|---|---|
| 0 · Foundation | B1 | Fresh DB + seed in one command; DB rejects a second active claim on a slot |
| 1 · Deterministic core | B2, B3, B4 | Concurrency integrity test green (N = 50, 100 runs); every order check, feasibility rule and booking transition tested |
| 2 · Time + ops | B5, B6, B7 | **Ops-only MVP**: import orders → book first slot → confirm → pickup → gate-in → dock-in → unload end → reschedule for a priority load, all from the console; priority rule matrix green |
| 3 · Chatbot | B8, B9 | All graph routes covered by fake-LLM path tests; scenario evals (§6) pass on 2 LLM providers |
| 4 · Channel | B10, B11, B13 | Driver chats from the app against staging; duplicates handled; takeover works; every notification delivered once; customers see the right journey for every scenario (by tracking id this phase) and never another customer's order |
| 5 · Prove it | B12, B14, B15 | Spike replay (20–35 messages in 30 min) with **0 double bookings**, **0 priority-policy violations**, every escalation carries a hand-off record; every order has a complete trace and cost summary; budget alerts work; runbook written; B15: `docker compose up` smoke passes, `terraform validate` and `plan` pass with example variables, deploy runbook written (apply is run by the user) |

---

## 8. Screens and build order

**12 numbered screens across 3 interfaces.** This phase builds **11**: screen 10 (My orders) and the customer email sign-in are deferred to the next phase. Screen 9 is "Track your order" (tracking id), so the customer has no sign-in screen this phase. Two screens are sign-in (ops 1, driver 7). The shipment page panels (handover code, tracking id, delivery and truck exit, slot suggestions, delete) are part of the ops console and are not numbered (B17, §4b).

| # | Interface | Screen | What's on it | Phase · block |
|---|---|---|---|---|
| 1 | Ops console | **Sign-in** | One login for ops and gate / dock staff (normal view) | 2 · B7 |
| 2 | Ops console | **Orders and pickups board** | Every order with its check result (valid, invalid, priority defaulted), driver and truck, planned vs actual pickup, latest ETA, booking status, alerts; manual pickup mark | 2 · B7 |
| 3 | Ops console | **Approval and booking queue** | Book first slot for valid orders; confirm / reject driver requests; assign dock; reroute facility; slot options load per card on demand | 2 · B7 |
| 4 | Ops console | **Dock timeline** | Bookings per dock across the day, holds and free capacity, priority-reschedule proposals and the move action; completed (unloaded) bookings shown for reference, read-only | 2 · B7 (uses B6) |
| 5 | Ops console | **Gate and docks** | Expected · in yard · at dock · leaving; one next-step button per truck; driver's reported times beside staff times; undo and late entry | 2 · B7 (alerts B5) |
| 6 | Ops console | **Escalation queue + chat takeover** | Exceptions with the full hand-off record; decide, or take over the driver's chat | Queue 2 · B7; takeover 4 · B10 |
| 7 | Driver app | **Sign-in** | Handover code + truck number (code generated by ops per shipment, valid until delivery); a driver only sees their own shipment | 4 · B10 |
| 8 | Driver app | **Chat** | One thread with the chatbot; booking card on top (status; window and dock only once ops confirms); quick replies (YES, options shown); ops messages appear here; each message is labelled by sender (you, AI assistant, automatic, ops person, facility staff) | 4 · B10 |
| 9 | Customer portal | **Track your order** | Enter the tracking id (`TRK-XXXX-XXXX`, from the consignee message); opens one order; no sign-in this phase | 4 · B13 |
| 10 | Customer portal | **My orders** *(next phase, deferred)* | The customer's orders: route, confirmed delivery window, current status, ETA; search by order id | Next phase (deferred with email sign-in) |
| 11 | Customer portal | **Order journey** | Shown after a valid tracking-id lookup: every milestone from order created to delivered, planned vs actual times, window changes with a plain reason | 4 · B13 |
| 12 | Ops console | **Cost and effectiveness** | KPIs (cost per order, LLM share, ops minutes per order, automation, escalations, on-time); cost by component; most expensive orders → per-order trace with every component and its cost. Ops leads only | 5 · B14 |

```mermaid
flowchart LR
    P01["Phase 0–1<br/>no screens<br/>proven by tests"]:::code
    subgraph PH2["Phase 2 · Ops console (B7)"]
        direction TB
        S1["1 Sign-in"]:::human --> S2["2 Orders and pickups board<br/>needs B2"]:::human
        S2 --> S3["3 Approval and booking<br/>needs B4"]:::human
        S3 --> S4["4 Dock timeline<br/>needs B4 + B6"]:::human
        S4 --> S5["5 Gate and docks<br/>needs B4 + B5"]:::human
        S5 --> S6["6 Escalation queue<br/>decide only"]:::alert
    end
    M1(["Ops-only MVP"]):::human
    P3["Phase 3<br/>no new screens<br/>chatbot in harness"]:::llm
    subgraph PH4["Phase 4 · Driver app + takeover (B10)"]
        direction TB
        S7["7 Driver sign-in<br/>handover code + truck"]:::human --> S8["8 Driver chat<br/>booking card · quick replies"]:::llm
        S8 --> S6B["6 + chat takeover"]:::alert
    end
    subgraph PH4C["Phase 4 · Customer portal (B13)"]
        direction TB
        S9["9 Track your order<br/>tracking id, no sign-in"]:::human --> S11["11 Order journey<br/>after lookup"]:::human
        S10["10 My orders<br/>next phase"]:::human
    end
    P5["Phase 5<br/>12 Cost and effectiveness<br/>end-to-end on the 11 screens built"]:::alert
    RO["Optional: read-only<br/>orders board"]:::code
    P01 --> PH2
    PH2 --> M1 --> P3 --> PH4 --> P5
    P3 --> PH4C --> P5
    P01 -. "early demo" .-> RO
    classDef llm fill:#ede9fe,stroke:#7c3aed,color:#111827
    classDef code fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef human fill:#fef3c7,stroke:#d97706,color:#111827
    classDef alert fill:#fee2e2,stroke:#dc2626,color:#111827
```

**Why this order**

- Each screen is built right after the backend block it needs, so it is never built against fake data.
- All ops screens come before the driver app: that is the ops-only MVP, and it still works if the chatbot slips.
- Chat takeover waits for Phase 4 because it needs the live conversation layer.
- The customer portal (B13) is in Phase 4, in parallel with the driver app: it only reads records that already exist by then (orders, bookings, pickups, ETAs, gate and dock events) and needs B11 for the tracking id in consignee messages. This phase it is two screens (Track your order, Order journey); My orders waits for the next phase.
- Optional: a read-only orders board in Phase 1, once B2 is done, to see imported orders and check results in a browser for an early demo.
- The Cost and effectiveness screen (12) comes last, in Phase 5: by then every block already emits traces and usage, so it only adds roll-ups and the screen.
