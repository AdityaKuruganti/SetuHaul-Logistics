# SetuHaul — Solution Architecture

Conversational delay-exception service for truck drivers, with a deterministic capacity layer that cannot double-book a dock.

> Based on: FDE Challenge Project Brief and the SetuHaul data package (SQLite snapshot of 4 Aug 2026, schema, data dictionary, ER diagram).
> Nine views (the last two, **customer order tracking** and **cost and effectiveness tracing**, added later): **L0 overview** (for the head of operations and the warehouse planner) → **L1 logical components** → **order lifecycle and checks** → **concurrency sequence** → **cancel and rebook flow** → **ops priority reschedule** → **booking state machine**.

---

## Design choices this architecture rests on

| # | Choice | Decision | Why |
|---|---|---|---|
| 1 | Driver channel | Web/mobile **chat app** talking to the service API | One channel, with authenticated driver identity. |
| 2 | System of record | **PostgreSQL**, seeded from the SQLite snapshot | Real row locks and transactions under spike load (20–35 messages in 30 min). |
| 3 | Agent style | **Tool-calling agent**: the LLM picks tools and writes replies | Messy, multi-turn driver language. All slot decisions sit inside the tools, in code. |
| 4 | LLM | **Provider-agnostic** adapter | The model can be swapped without touching tools or guardrails. |
| 5 | What a driver holds | A **time window** (e.g. 18:00–19:00), not a dock. The window is a **run** of consecutive slots on one dock, long enough for the unload plus a 5-min turnover buffer (see #20) | Ops assigns the dock. Internally the hold pins one run, with one claim row per slot, so the DB can enforce "one claim per slot". |
| 6 | Hold model | Showing options reserves nothing. An explicit pick creates a **short TTL hold**: 10 min, counted from when the driver is told (max 15 min) | Holds don't block capacity for drivers who never decide, and the driver still gets a fair chance to commit. |
| 7 | Who confirms | **SetuHaul ops team** confirms or rejects, assigns the dock, and can **reroute to another facility** | Human authority over final dock and facility allocation. |
| 8 | Contention policy | **First valid hold wins.** Priority shapes option *ranking*. The system never pre-empts on its own. **Ops can reschedule** a lower-priority booking to make room for a priority load, always giving the moved driver a confirmed alternative | Simple, provable and fair for automation. Ranking scarce capacity when rules conflict stays a human decision. |
| 9 | Extras in scope | Ops console, waiting list, facility scheduling tool (used by agent **and** ops) | Covers the brief's optional extension and the "option disappears" scenario. |
| 10 | Driver cancellation | Offered through chat, but **swap is the default**: the current booking stays until a replacement is confirmed. A cancel-only request needs an explicit "yes" to a confirmation prompt | A driver must never end up with no slot because of an ambiguous message. A live shipment left without a slot goes to ops automatically. |
| 11 | Ops work | Two separate queues: **approval and booking** (normal path: initial dock booking, every booking request, priority reschedules) and **escalation** (exceptions the chatbot can't handle) | Confirming bookings is routine work, not a failure. Escalations need a full hand-off record and faster attention. |
| 12 | Planning before pickup | **Upstream, not built here.** The planning / transport system creates the order (origin, destination, goods, priority). Carrier dispatch assigns driver and truck. We import both read-only | Matches the brief ("a carrier assigns a driver and a suitable vehicle"). Keeps carrier selection and network planning out of scope. |
| 13 | Order checks before booking | Every new order goes to ops on the **Orders and pickups board**. A dock slot can be booked **only** after the order passes code checks: valid unique order id, active destination, load details, and **driver and truck assigned** and compatible. The capacity service refuses the booking otherwise, whoever asks. **Priority is a soft check**: if planning omits it, the order defaults to NORMAL, is flagged `PRIORITY_DEFAULTED` and booking goes ahead (see #15) | Without a driver to pick up the goods there is no point booking a slot. Enforcing this in code means a busy coordinator can't skip it. Invalid orders are fixed at the source (planning), not typed in by ops |
| 14 | Pickup tracking | No GPS. Pickup is recorded from the **carrier feed**, the **driver via chatbot** (`confirm_pickup`, order id checked), or **ops manually**. The source of each record is kept | Ops sees which orders have actually left. Overdue pickups and conflicting sources are flagged |
| 15 | Order priority | **Set by planning at order creation**; ops does not set or change it. If missing, default **NORMAL**, flag `PRIORITY_DEFAULTED`, alert ops, and planning re-sends the real value. While defaulted, the booking is **never a move candidate** for another load's priority reschedule | A missing field shouldn't block a load from getting a dock. But a defaulted order might really be urgent, so it must not be bumped on a guess |
| 16 | Gate, dock and unload tracking | No GPS and no yard system assumed. A **Gate and docks** section in the ops console (normal view, same login) where gate / dock staff or ops record gate-in, send to dock, dock-in, unload start / end and gate-out, one tap per step with server-time stamps. **Gate / dock staff own the official record.** Drivers can also report gate-in, dock-in and delivered via chat (`report_facility_status`): kept with their own timestamp beside the staff record for fair transparency, but never moving the official stage. A driver report alerts ops if staff haven't recorded that step in 10 min; a gap over 15 min between the two times is flagged. Every record keeps who and source | One console, no third app. Staff see every truck, so the official record doesn't depend on each driver's timing; drivers still get their own timestamped record for detention and disputes. Sweeper alerts flag any step that should have been recorded but wasn't |
| 17 | Customer order tracking | A third interface, the **customer tracking portal**. This phase a customer enters a **tracking id** and sees that order's *Order journey*, which lists every milestone from order created to delivered. **Read-only**, one order per id. Every consignee message carries the id. Email sign-in and *My orders* come in the next phase (see #21) | Customers stop phoning ops for status. Built only from records the system already keeps, in customer wording; internal details (driver, truck, priority, escalations) never leave the system |
| 18 | Cost and effectiveness tracing | **One trace id per order (`shipment_id`)** through every component. Every component emits spans and **usage events** (LLM tokens, messages sent, ops minutes, paid API calls); a versioned `price_book` turns usage into cost per order, component, facility, customer and day. A **Cost and effectiveness** screen in the ops console (ops leads only) with a per-order trace; budget alerts on daily LLM spend and cost per order | You can see what each order cost, which component spent it, and whether the spend worked (automation, escalations, on-time arrival). Built in from day one, not retro-fitted |
| 19 | Driver sign-in | **Handover code + truck number.** At consignment handover ops generates a 6-digit code for that shipment on the shipment page. The code is kept encrypted so ops can view it again (2026-11-27 amendment); Generate works only while none exists, and Regenerate (written reason) revokes the old code and open sessions. The driver enters the code and the truck registration; both must match the shipment's assigned truck. No phone number or one-time code for drivers | Decided by the user (open question Q10, 2026-11-26), replacing phone OTP. The code is tied to one shipment and valid until delivery, so it can't be reused for another load. Repeated failures lock the sign-in out for a while |
| 20 | Slot size and multi-slot bookings | Slot size is set per facility (15, 30 or 60 min; default 15). A booking is one run of consecutive free slots on one dock that covers the unload time plus a 5-min turnover buffer. The seeded day keeps its supplied 60 / 90-min slots | Answer to Q1 (2026-11-26): unloading must finish inside the booked time, at least 5 min before the run ends. A load longer than one slot takes consecutive slots on the same dock. Each slot still has at most one active claim. Max 8 slots per booking (`max_run_slots`, 2026-11-29) |
| 21 | Customer access this phase | **One tracking id per order, ever** (random, stored hashed, kept encrypted so ops can view it; no regenerate, a second Generate returns 409 `ALREADY_ISSUED`). The customer enters it and sees one order's journey, read-only. Email + one-time code sign-in and *My orders* are the next phase | Decided by the user (open question Q13, 2026-11-26). Customers see status without setting up an account; the next phase adds sign-in in front of the same journey code |
| 22 | Ops slot choice (2026-11-29) | Ops gets **Suggest best slot** (ranked runs, reserves nothing), a manual slot picker, and on a booking **Modify** (atomic move to another run) and **Cancel** (written reason; refused once unloading has started or finished). Book is the ops confirmation. An ops cancel sends the driver no message | Ops decides the run length and the dock; the same locks and rules as the driver path apply. Open question Q15 covers the message |
| 23 | One scoring engine for ops and chat (2026-11-29) | The driver's `search_window_options` and the ops Suggest button call the same function. An option id pins the exact dock. Order: fit tier, then weighted score (wait, scarce-dock misuse, idle time), then start, then priority | The chatbot and ops cannot disagree on what fits, and the same score explains both |
| 24 | Driver daily slot cap (2026-11-29) | At most 8 slots per driver per facility-local day (`driver_daily_slot_cap`; 0 or none = off), enforced in code inside the locked claim path. Refused with `DRIVER_DAILY_SLOTS_EXCEEDED` | One driver cannot take a whole day's capacity. Priority moves do not apply it (open question Q17) |
| 25 | Hard delete of a shipment (2026-11-29) | OPS and OPS_LEAD can permanently delete a shipment at any stage: typed id and written reason, one transaction, its slots freed, and a tombstone so the seed job does not bring it back. Audit, usage and trace history is kept | Ops needs to clear test and wrong orders without leaving ghost rows. Open question Q16 covers who may delete |
| 26 | Delivery and truck exit (2026-11-29) | Gate and dock staff or ops record the six official steps, with one next-step button and undo. Ops can catch up missed steps as late entries with a reason, in one transaction. Driver reports stay labelled "not official" and never move a stage | Official times stay honest and a driver message cannot change the dock record. Open question Q18 covers the catch-up message |
| 27 | AWS region and HTTPS (2026-12-06) | Sydney (`ap-southeast-2`) for the stack and Bedrock. HTTPS through CloudFront on the default `*.cloudfront.net` certificate. The ALB accepts only requests carrying CloudFront's secret `X-Origin-Verify` header | `ap-south-1` is blocked for this account. No own domain is needed. The ALB DNS name no longer works on its own |
| 28 | LLM on AWS (2026-12-06) | Amazon Bedrock (Converse API) with `amazon.nova-pro-v1:0`, set by `llm_model_id`. OpenRouter stays the option for local and dev. The adapter is unchanged | Nova Micro got the ETA arithmetic wrong and ignored "after" times. Nova Lite left held slots unasked |
| 29 | Chatbot guards in code (2026-12-06) | A driver's request for a person goes to ops in code (E10). A false "passed to ops" claim is checked and trimmed. Earlier hand-offs are removed from the history sent to the model | The model copied earlier escalations into later replies. Code decides what counts as a hand-off |

---

## View 0 — The big picture (non-technical)

```mermaid
flowchart LR
    D["Driver<br/>confirms pickup,<br/>reports a delay or breakdown,<br/>asks for a new slot,<br/>checks status, cancels"]
    A["SetuHaul chatbot<br/>understands the message,<br/>asks only for missing facts,<br/>explains options"]
    R["Rules and capacity engine<br/>(code, not AI)<br/>finds arrival windows that<br/>really fit this truck and load"]
    B[("One booking record<br/>a window can never be<br/>promised twice")]
    subgraph O["SetuHaul ops team"]
        OB["Orders and pickups board<br/>every order from creation to unloading<br/>which orders are picked up, which are late"]
        OA["Approval and booking<br/>(normal path)<br/>book first dock slot, confirm or reject,<br/>assign dock and facility,<br/>reschedule for priority loads"]
        OE["Escalation<br/>(exceptions)<br/>no safe option, safety,<br/>disputes, driver asks for a person"]
    end
    N["Updates<br/>to driver and consignee"]
    P["Planning and carriers<br/>(upstream, not built here)<br/>create the order,<br/>assign driver and truck"]
    G["Order checks (code)<br/>valid order id · destination<br/>load details · priority<br/>driver and truck assigned"]

    P -- "every new order" --> G
    G -- "order record" --> B
    G -- "valid: shown to ops" --> OB
    G -- "invalid: booking blocked,<br/>fix at source" --> OE
    OB -- "valid orders<br/>ready to book" --> OA
    D <--> A
    A -- "pickup confirmed<br/>(order id checked)" --> B
    A -- "what fits?" --> R
    R -- "feasible windows" --> A
    A -- "driver picks one: short hold" --> R
    A -- "cancel: only after the<br/>driver says yes" --> R
    R <--> B
    R -- "every booking request" --> OA
    A -- "can't handle it:<br/>full hand-off" --> OE
    OA -- "confirm / reassign / reroute" --> B
    OE -- "decide, or take over the chat" --> A
    B --> N
```

**In one sentence:** the assistant talks, the rules engine decides what is possible, the database guarantees nothing is promised twice, and the ops team makes the final call.

---

## View 1 — Logical components

```mermaid
flowchart TB
    %% ================= Actors =================
    DRV["Driver chat app<br/>web / mobile<br/>sign in: handover code + truck number"]
    OPSC["Ops console<br/>orders and pickups board<br/>approval queue · escalation queue<br/>dock timeline · chat takeover<br/>manual pickup mark<br/>gate and docks: gate-in · dock-in · unload end"]
    CONS["Consignee / customer"]
    CPORT["Customer tracking portal<br/>track your order · order journey (this phase)<br/>my orders: next phase · read-only, one order per tracking id"]

    %% ================= Upstream =================
    subgraph UP["Upstream — owned outside this system"]
        TMS["Planning / transport system<br/>creates orders: order id · origin · destination<br/>goods · priority · planned departure · original ETA"]
        DISP["Carrier dispatch<br/>assigns driver + truck per order<br/>departure status"]
    end
    IMP["Order import and checks<br/>read-only feed · upserts orders, drivers, trucks<br/>order id unique · destination active<br/>load details · priority<br/>driver + truck assigned, active, compatible<br/>re-checks when driver or truck changes"]

    %% ================= Edge =================
    subgraph EDGE["Edge"]
        API["API gateway<br/>auth (driver_id, ops role) · rate limit"]
        INTAKE["Message intake<br/>client message id → idempotency<br/>duplicate filter (is_duplicate)"]
    end

    %% ================= Conversation =================
    subgraph CONV["Conversation layer — the only place an LLM runs"]
        ORCH["Conversation orchestrator<br/>binds thread → driver → shipment<br/>asks 'which load?' when driver has two<br/>turn loop · timeouts · retries"]
        AGENT["Tool-calling agent<br/>LLM via provider-agnostic adapter (Bedrock Nova Pro on AWS)<br/>reads free text · asks questions · explains"]
        MEM[("Conversation state<br/>collected facts · open option set<br/>pending clarifications")]
        GR["Guardrails<br/>input: injection / abuse / PII<br/>person request → E10, in code<br/>tool: typed schema + permission check<br/>cancel needs a redeemed confirmation<br/>output: no slot, hold, 'confirmed' or 'cancelled'<br/>claim without a matching tool result"]
    end

    %% ================= Tools =================
    subgraph TOOLS["Business tools — typed, deterministic, idempotent"]
        TL["get_driver_context · get_booking_status<br/>confirm_pickup · record_eta_update<br/>check_booking_risk<br/>search_window_options · hold_window<br/>request_booking · release_hold<br/>prepare_cancel · cancel_booking<br/>join_waitlist · accept_offer<br/>report_facility_status · escalate_to_ops"]
    end

    %% ================= Scheduling logic =================
    subgraph LOGIC["Scheduling logic — code decides, never the LLM"]
        ETA["ETA service<br/>driver statement → ETA range + confidence<br/>repair time ≠ arrival time"]
        FEAS["Feasibility engine<br/>dock type · reefer · weight · unload length<br/>operating hours · RULE005 after 21:00<br/>dock breakdown / maintenance · grace"]
        CAP["Capacity service<br/>book · hold · request · release · cancel · swap<br/>reroute · priority reschedule<br/>books only orders that passed checks<br/>one DB transaction per change<br/>re-checks feasibility at every commit"]
        SCHED["Facility scheduling tool<br/>reads all trucks at one facility<br/>dispatch rule + transparent score<br/>in-progress unloads fixed<br/>suggests whom to move for a priority load"]
        WL["Waiting-list manager<br/>FIFO per window · time-boxed offers"]
        SWEEP["Expiry sweeper (scheduled)<br/>hold TTL · overdue requests → escalate<br/>offer expiry · no-show after grace<br/>pickup overdue after planned departure<br/>not at gate · driver report not recorded<br/>driver vs staff time gap · long yard wait · unload overrun · gate-out missing"]
    end

    %% ================= Data =================
    subgraph DATA["PostgreSQL — system of record"]
        OPSDB[("Operational<br/>shipments · eta_updates · docks<br/>appointment_slots · appointments<br/>dock_status_events · facility_rules<br/>facility_checkins")]
        CONVDB[("Conversation<br/>chat_threads · chat_messages<br/>driver_exceptions")]
        NEWDB[("Added for this design<br/>order_checks · pickup_events (with source)<br/>facility_events (with source) · driver_facility_reports<br/>customer_accounts · customer_users<br/>usage_events · price_book<br/>capacity_claims — holds, unique per slot<br/>waitlist_entries · escalations<br/>outbox · audit_log")]
    end

    %% ================= Ops queues =================
    subgraph OPSQ["Ops work queues (stored in PostgreSQL)"]
        APPQ["Approval and booking queue — normal path<br/>initial dock booking for valid orders<br/>(driver + truck assigned)<br/>every booking request<br/>confirm / reject · assign dock<br/>reroute facility · priority reschedule"]
        ESCQ["Escalation queue — exceptions<br/>invalid order · pickup overdue · order id mismatch<br/>no feasible window, incl. priority loads<br/>safety · after 21:00 · conflicting data<br/>person requested · overdue request<br/>shipment left without a slot<br/>cancel after slot start · objection to a move"]
    end

    %% ================= Human + outbound =================
    OPS["Ops team (human in the loop)<br/>works both queues<br/>takes over the chat when needed"]
    OBS["Tracing + usage meter<br/>every component<br/>trace id = shipment_id"]
    NOTIF["Notification service<br/>driver push · consignee email / SMS<br/>delivery status tracked<br/>FAILED ≠ confirmed"]

    %% ================= Flows =================
    TMS --> IMP
    DISP --> IMP
    IMP --> OPSDB
    IMP --> NEWDB
    IMP -- "valid order, ready to book" --> APPQ
    IMP -- "invalid order or<br/>new truck doesn't fit" --> ESCQ
    OPSDB -- "orders · pickups · ETAs<br/>bookings (board)" --> OPSC

    DRV --> API --> INTAKE --> ORCH
    ORCH <--> AGENT
    ORCH <--> MEM
    AGENT -- "tool call" --> GR --> TL
    TL --> ETA
    TL --> FEAS
    TL --> CAP
    TL --> SCHED
    TL --> WL
    CAP --> FEAS
    SCHED --> FEAS
    WL --> CAP
    CAP -- "slot freed by cancel,<br/>expiry or rebook" --> WL
    SWEEP --> CAP
    SWEEP --> WL

    ETA --> OPSDB
    FEAS --> OPSDB
    CAP --> OPSDB
    CAP --> NEWDB
    WL --> NEWDB
    ORCH --> CONVDB

    CAP -- "approval: every<br/>booking request" --> APPQ
    TL -- "escalation: escalate_to_ops<br/>+ full hand-off record" --> ESCQ
    CAP -- "cancel leaves shipment<br/>without a slot" --> ESCQ
    SWEEP -- "request or pickup overdue" --> ESCQ
    APPQ --> OPSC
    ESCQ --> OPSC

    OPS --- OPSC
    OPSC --> API
    API -- "ops commands: book · confirm · reject<br/>reassign · reroute · priority reschedule<br/>manual pickup mark · gate / dock / unload events" --> CAP
    SCHED -- "proposed sequence +<br/>candidates to move" --> OPSC
    OPSC -- "takeover: ops replies<br/>in the driver thread" --> ORCH

    NEWDB -- "outbox events" --> NOTIF
    OBS -- "usage_events" --> NEWDB
    OBS -- "cost and effectiveness<br/>(ops leads)" --> OPSC
    NOTIF --> DRV
    NOTIF -- "update + tracking id" --> CONS
    CONS --- CPORT
    CPORT -- "one order per tracking id, read-only" --> API
    API -- "journey view" --> OPSDB
```

### Who decides what

| Layer | Does | Never does |
|---|---|---|
| **Planning / transport system** (upstream) | Creates the order: order id, origin, destination, goods, priority, planned departure, original ETA | — (not built here; we read it) |
| **Carrier dispatch** (upstream) | Assigns driver and truck to each order, sends departure status | — (not built here; we read it) |
| **Order import and checks** | Validates every new order, shows it to ops, blocks booking until it passes, re-checks when driver or truck changes | Edit order data itself. Fixes go back to planning |
| **Agent (LLM)** | Reads free text, asks for missing facts, chooses which tool to call, explains results in plain words | Invents availability, decides feasibility, ranks scarce capacity, says "confirmed", cancels without the driver's explicit "yes" |
| **Guardrails** | Validates every tool call (schema, the driver owns that shipment), blocks replies that claim something no tool returned; sends a driver's request for a person to ops in code (E10) | Change business outcomes |
| **Business tools** | Typed, idempotent entry points that return structured results (`HELD`, `WINDOW_TAKEN`, `NO_FEASIBLE_WINDOW`…) | Interpret vague language |
| **Feasibility + capacity** | Compatibility, timing, rules and the atomic claim, all in code | Use an LLM output as truth |
| **Scheduling tool** | Facility-wide ranking/sequence from structured data only | Read free text, or commit bookings itself |
| **PostgreSQL** | Single source of truth. Unique indexes make a double claim impossible | Allow conflicting commits |
| **Customer / consignee** | Follows their own orders' journey on the tracking portal | Change anything, or see driver, truck, priority, escalations or other customers' orders |
| **Ops team** | Watch orders and pickups on the board, mark pickups the origin reports by phone, book the initial dock slot for valid orders, confirm/reject, assign dock, reroute facility, reschedule for priority loads, after-hours approvals, safety, disputes, no-slot cases | Leave the loop on high-risk decisions, or move a driver without a confirmed alternative |

### Ops work: approval vs escalation

| Queue | When it is used | What ops does | Driver hears |
|---|---|---|---|
| **Approval and booking** (normal path) | Initial dock booking for each order that passed the checks (driver and truck assigned). Every booking request (`request_booking`), including rebooks. Priority reschedules | Book, confirm or reject, assign the dock, reroute to another facility, move a lower-priority booking for a priority load | "Sent to SetuHaul ops, waiting for confirmation", then the result. A moved driver gets the new slot and the reason |
| **Escalation** (exceptions) | The chatbot can't produce a safe outcome (triggers below) | Decides, or takes over the chat. Gets the conversation, collected facts and options already tried, so the driver is never asked again | "I've passed this to the SetuHaul ops team with everything you told me. A coordinator will reply here." |

**Escalation triggers**

| Trigger | Example in the seed data |
|---|---|
| Order fails the checks (missing or duplicate order id, unknown destination, missing load details, no driver or truck) | Booking stays blocked until planning sends a corrected order |
| Driver or truck changed after booking and the new truck doesn't fit the booked dock | e.g. a non-reefer truck assigned to a reefer load |
| Pickup overdue: planned departure passed with no pickup record | Arrival is at risk before the driver has messaged |
| Order id given by the driver at pickup doesn't match the assigned order, or pickup sources disagree | Nothing is recorded until ops resolves it |
| No feasible window after the ETA | `SHP1015` reefer load, reefer dock under maintenance (`THR005`) |
| A HIGH or CRITICAL load has no feasible window (ops may start a priority reschedule) | `SHP1009` critical load competing with `SHP1014` |
| A driver objects to being moved for a priority load | Their new slot stays confirmed until ops replies |
| Driver safety, breakdown not fixed, emergency | Any "accident / unsafe" message |
| Start after 21:00 (`RULE005`) | Needs manual approval |
| Contradictory data (shipment cancelled, ETA conflicts) | `SHP1019 / THR012` |
| Request overdue for confirmation | Pending for more than 30 min, flagged and never auto-cancelled |
| Outbound message failed | `OM004`: a failed email is not a confirmation |
| Driver cancels and the shipment is still moving with no slot | Raised automatically by `cancel_booking` |
| Cancel requested after the slot has started, or truck already at the dock | Possible penalty or detention: a human decision |
| Unexpected truck at the gate (no booking there today), or truck docked at a different dock than assigned and it clashes with another booking | Recorded by gate / dock staff; ops decides |
| Driver asks for a human, or the agent can't resolve after N clarification turns | — |

---

## View 2 — Order lifecycle: from new order to unloading

Every order goes to ops the moment it is created. A dock slot can be booked only once the order passes all checks, **including a driver and truck assigned**. Then pickup is tracked so ops knows which orders have actually left.

```mermaid
stateDiagram-v2
    direction LR

    RECEIVED: Received from planning
    INVALID: Invalid — booking blocked
    VALID: Valid — ready to book
    BOOKED: Dock slot booked
    IN_TRANSIT: Picked up, in transit
    AT_GATE: At gate or waiting in yard
    IN_DOCK: Unloading

    [*] --> RECEIVED: planning creates the order, shown on ops board
    RECEIVED --> VALID: all checks pass, incl. driver and truck assigned
    RECEIVED --> INVALID: a check fails, escalated to ops
    INVALID --> RECEIVED: planning re-sends the corrected order
    VALID --> BOOKED: ops books the first dock slot
    BOOKED --> BOOKED: driver or truck changed, checks re-run, escalate if it no longer fits
    BOOKED --> IN_TRANSIT: pickup recorded by carrier feed, driver chat or ops
    IN_TRANSIT --> AT_GATE: gate-in recorded
    AT_GATE --> IN_DOCK: dock-in recorded
    IN_DOCK --> COMPLETED: unload finished
    VALID --> CANCELLED: order cancelled upstream
    BOOKED --> CANCELLED: order cancelled upstream, slot released
    COMPLETED --> [*]
    CANCELLED --> [*]

    note right of BOOKED
        Pickup overdue alert when the planned
        departure passes with no pickup record.
    end note
    note left of IN_TRANSIT
        From here the driver uses the chatbot
        for delays, rebooking and cancels.
    end note
```

**Order checks: all must pass before a dock slot can be booked, except priority, which is a soft check** (enforced by the capacity service, not only by ops)

| Check | Data | Why |
|---|---|---|
| Order id present and unique | `shipments.order_reference` | The key for pickup confirmation and the driver chat. A duplicate means two loads could claim one booking |
| Destination exists and is active | `destination_facility_id` → `facilities.active_flag` | You can't book a dock at an unknown or closed facility |
| Load details known | `required_dock_type`, `temperature_control_required`, `load_weight_kg`, `expected_unload_min` | Without them, nobody can tell which docks fit |
| Priority set (soft) | `priority_code` | Needed for ranking options and for priority reschedules. **If missing, booking is not blocked**: default NORMAL, flag `PRIORITY_DEFAULTED` in `order_checks`, alert ops; the next planning import with a value clears the flag. While flagged, the booking can't be moved for another load's priority reschedule |
| Driver assigned and active | `driver_id` → `drivers.driver_status = ACTIVE` | No driver to pick up the goods means no point booking a slot |
| Truck assigned, active and fit for the load | `vehicle_id` → `vehicles` (`active_flag`, `capacity_kg ≥ load`, `refrigeration_capable` if reefer) | A truck that can't carry the load, or reach a compatible dock, makes the booking useless |

**How a pickup is recorded (no GPS)**

| Source | How | Recorded as |
|---|---|---|
| Carrier feed | "Departed" status arrives through the order import | `pickup_events` source `CARRIER_FEED` |
| Driver via chatbot | "Loaded, leaving Neemrana now." `confirm_pickup` checks the order id belongs to this driver, then sets `actual_departure_ts` and status `IN_TRANSIT`, and recalculates the ETA from the real departure | source `DRIVER_CHAT` |
| Ops manually | Origin phones in. Ops marks it on the board | source `OPS_MANUAL`, with who marked it |

If sources disagree (e.g. a different order id, or departure times far apart), nothing is overwritten. It goes to the escalation queue.

**What the Orders and pickups board shows ops**

| Column | Source |
|---|---|
| Order id, customer, destination, priority | Planning import |
| Check result (valid / invalid + reason) | `order_checks` |
| Driver and truck assigned | Carrier dispatch import |
| Planned vs actual pickup, and who recorded it | `planned_departure_ts`, `pickup_events` |
| Stage (received → … → completed) | `current_status` + bookings |
| Latest ETA and its source | `eta_updates` |
| Dock booking and status | `appointments` |
| Alerts: invalid order, priority defaulted, valid but not yet booked, pickup overdue, pickup conflict | checks + sweeper |

| Lifecycle stage | `shipments.current_status` in the supplied schema |
|---|---|
| Received / Invalid / Valid | `PLANNED` or `ASSIGNED`, plus the result in `order_checks` |
| Dock slot booked | `ASSIGNED` with a current appointment |
| Picked up, in transit | `IN_TRANSIT` (`actual_departure_ts` set) |
| At gate or waiting in yard | `AT_GATE` / `WAITING` |
| Unloading / Completed / Cancelled | `IN_DOCK` / `COMPLETED` / `CANCELLED` |

**How ops knows a truck reached the gate, the dock, and finished unloading (no GPS)**

| Source | How | Recorded as |
|---|---|---|
| Gate / dock staff | Record each step in the console's **Gate and docks** section: gate-in, yard queue, dock-in (actual dock), unload start / end, gate-out | `facility_events` source `FACILITY_STAFF`, with who recorded it |
| Ops manually | The facility phones in; ops records it in the same section | source `OPS_MANUAL` |
| Driver via chatbot | "Reached the gate", "at Dock D4", "unloading done" → `report_facility_status` (GATE_IN, DOCK_IN or DELIVERED), ownership checked | `driver_facility_reports` with the driver's own timestamp; shown beside the staff record; **never moves the official stage** |

**Drivers report too, for fair transparency; staff keep the official record.** The chatbot replies "Noted at 14:22 and shared with SetuHaul ops." The Gate and docks card shows the driver's time next to the staff time. If staff haven't recorded the step within 10 min, ops is alerted. If both exist and differ by more than 15 min, the gap is flagged and kept as evidence for detention charges or disputes. No official stage changes from chat. Responsibility sits with gate / dock staff so the record doesn't depend on each driver remembering to update.

Recorded events update `facility_checkins` (the current-state row in the supplied schema) and move the stages: gate-in → `AT_GATE`, yard queue → `WAITING`, dock-in → `IN_DOCK` with the booking `IN_PROGRESS`, unload end → `COMPLETED` and the dock shows free on the timeline. The driver is told the dock to go to and when unloading is recorded as done.

**What the Gate and docks section shows**

| Column | Content |
|---|---|
| Expected | Confirmed bookings due in the next 2 h, with latest ETA and arrive-by time |
| In yard | Trucks gated in but not yet at a dock, with wait time |
| At dock | Dock, unload start, expected end (`expected_unload_min`) and a timer |
| Leaving | Unloaded, waiting for gate-out |
| Closed today | Count, with unload end and gate-out times on tap |

**Screen rules** (wireframe in the diagrams page, §6g–6i)

| Rule | Why |
|---|---|
| One big button per truck card: only the next valid step (Gate in → Send to dock → Dock in → Start unload → Unload done → Gate out) | Fast at a busy gate; steps can't be skipped or done out of order |
| Time = server time at the tap; nothing typed | No guessed or back-filled times |
| Undo within 2 min | Mis-taps fixed without ops |
| Late entry ("Happened earlier?") only with a reason, flagged `LATE_ENTRY` | Honest record; recording lag measured per facility and shift |
| Find a truck by truck number, order id or driver name | Staff identify the truck in front of them |
| Unexpected truck (no booking here today) → unbooked gate-in + escalation | Never turned away silently, never booked by the gate |
| Dock-in at a dock other than the assigned one needs a reason → escalation if it clashes with another booking | Keeps the dock timeline true |
| Send to dock and Unload done notify the driver | The driver learns from the gate, not by asking the chatbot |
| The driver's reported times show on the card beside the staff times; a gap over 15 min is flagged | Fair transparency for both sides |
| Tablet and phone layout, large buttons, normal console login | One app on whatever device the gate has |

**Alerts raised by the sweeper on this section**

| Alert | When |
|---|---|
| Not at gate | Arrive-by time (window start − 10 min) passed with no gate-in; the existing no-show rule applies after grace |
| Long yard wait | Gate-in + 30 min with no dock-in (detention risk) |
| Unload overrunning | Dock-in + `expected_unload_min` + 15 min with no unload end; the next booking on that dock is flagged at risk |
| Gate-out missing | Unload end + 30 min with no gate-out |
| Driver report not recorded | Driver reported gate-in, dock-in or delivered; staff haven't recorded that step within 10 min |
| Driver vs staff time gap | Both recorded, more than 15 min apart: flagged on the card, kept for detention / disputes |
| Unexpected truck / wrong dock | Recorded by staff → escalation queue |

These alerts are also the check on the staff themselves: a step that should have happened but wasn't recorded shows up on the screen and to ops.

---

## View 3 — Two drivers, one window (concurrency)

The brief's core failure case: two conversations see the same free capacity and both say "take it".

```mermaid
sequenceDiagram
    autonumber
    actor A as Driver A (SHP-A)
    actor B as Driver B (SHP-B)
    participant AG as Agent + guardrails
    participant CAP as Capacity service
    participant DB as PostgreSQL
    participant SW as Sweeper
    actor OPS as Ops team

    A->>AG: "Tyre fixed, ~90 min late. Anything after 18:00?"
    AG->>CAP: search_window_options(SHP-A, after 18:00)
    CAP->>DB: read compatible free slots (plain read, no lock)
    DB-->>CAP: 18:00–19:00 has 1 free STANDARD slot
    CAP-->>AG: options [18:00–19:00, 19:00–20:00]
    AG-->>A: "Two windows fit your truck. Nothing is reserved until you pick one."

    B->>AG: "Anything after 18:00?"
    AG->>CAP: search_window_options(SHP-B, after 18:00)
    CAP-->>AG: options [18:00–19:00, 19:00–20:00]
    AG-->>B: "Two windows fit. Nothing is reserved until you pick one."

    par Both pick within seconds
        A->>AG: "Take 18:00"
        AG->>CAP: hold_window(SHP-A, 18:00–19:00, idem_key A-7)
    and
        B->>AG: "Take it"
        AG->>CAP: hold_window(SHP-B, 18:00–19:00, idem_key B-3)
    end

    Note over CAP,DB: Each hold is ONE transaction<br/>1. re-check feasibility against latest ETA, rules, dock events<br/>2. SELECT a compatible free slot in the window<br/>   FOR UPDATE SKIP LOCKED LIMIT 1<br/>3. INSERT capacity_claims (HELD, expires_at = now + 10 min, restarted when the driver is told, max 15 min from creation)<br/>Partial unique index: one active claim per slot

    CAP->>DB: txn A locks slot D2 18:00 and inserts claim C1
    DB-->>CAP: COMMIT
    CAP->>DB: txn B finds no unlocked free slot in window
    DB-->>CAP: 0 rows, ROLLBACK
    CAP-->>AG: A gets HELD (C1, expires 10 min after the driver is told, max 15 min)
    CAP-->>AG: B gets WINDOW_TAKEN + fresh alternatives

    AG-->>A: "18:00–19:00 is held for you for 10 minutes from this message, max 15 minutes. It is NOT confirmed yet. Shall I send it to SetuHaul ops?"
    AG-->>B: "Another truck took the last 18:00–19:00 place a moment ago. 19:00–20:00 is open, or I can put you on the waiting list for 18:00."
    B->>AG: "Put me on the waiting list"
    AG->>CAP: join_waitlist(SHP-B, 18:00–19:00)

    alt A requests the booking
        A->>AG: "Yes, request it"
        AG->>CAP: request_booking(C1)
        CAP->>DB: re-check feasibility, claim REQUESTED, appointment PENDING_CONFIRMATION
        CAP-->>OPS: request in ops queue + scheduling-tool proposal
        OPS->>CAP: assign dock D4, confirm
        CAP->>DB: move claim to D4 slot, appointment CONFIRMED, old booking released (rebook swap)
        CAP-->>A: "Confirmed by SetuHaul ops. Dock D4, 18:00. Be at the gate by 17:50."
    else A goes silent and the hold expires
        SW->>CAP: C1 past expires_at
        CAP->>DB: claim EXPIRED, slot free
        CAP-->>B: "The 18:00 window you waited for is free. Accept within 3 minutes?"
    end
```

**Why this cannot double-book**

1. **Reading is not reserving.** Options are a plain read. Only `hold_window` writes, and only after an explicit pick.
2. **One transaction per claim.** Feasibility is re-checked and the slot is locked inside the same transaction that writes the claim.
3. **Database safety net.** Even if two transactions somehow targeted the same slot, the partial unique index on `capacity_claims(slot_id) WHERE status IN (HELD, REQUESTED, CONFIRMED, IN_PROGRESS)` rejects the second insert. The service maps `unique_violation` to `WINDOW_TAKEN`.
4. **Retries are safe.** Every write tool takes an idempotency key, so a repeated chat message or network retry returns the original result instead of a second claim.
5. **Ops changes go through the same path.** Assigning a different dock, or rerouting to another facility, is a lock-target-then-move transaction in the capacity service. It never edits rows directly.
6. **Proof.** An integrity test fires N concurrent `hold_window` calls at one window holding one slot. Pass = exactly one `HELD`, N−1 `WINDOW_TAKEN`, zero rows from the invariant queries.
7. **One lock order (2026-11-29).** Idempotency key, then the shipment row, then booking rows (moves only), then a per-driver lock for the daily slot cap, then slot rows in time order (architecture §7c). The cap is checked under the driver lock, so two parallel bookings for one driver cannot both pass it.

---

## View 4 — Breakdown: rebook or cancel

A driver with a confirmed slot breaks down. The chatbot offers a swap first, so the driver keeps a slot. A cancel-only request goes through a confirm-first step that code enforces, not the LLM.

```mermaid
sequenceDiagram
    autonumber
    actor D as Driver (SHP-X)
    participant AG as Chatbot agent + guardrails
    participant CAP as Capacity service
    participant DB as PostgreSQL
    participant WL as Waiting list
    actor OPS as Ops team

    D->>AG: "Engine trouble near Neemrana. I can't make my 14:00. Cancel it."
    AG->>CAP: get_booking_status(SHP-X)
    CAP-->>AG: CONFIRMED, Dock D2, 14:00–15:00
    AG-->>D: "Is the truck fixed, and when can you reach the gate? I can find a new window and keep your 14:00 until the new one is confirmed, or cancel only."

    alt Rebook (default, a swap)
        D->>AG: "Fixed. About 2 hours late. Find me something."
        AG->>CAP: record_eta_update + search_window_options(after 16:00)
        CAP-->>AG: options [16:00–17:00, 17:00–18:00]
        D->>AG: "16:00"
        AG->>CAP: hold_window then request_booking
        CAP-->>OPS: approval queue, a rebook request linked to the current booking
        AG-->>D: "16:00 is requested. Your 14:00 stays booked until ops confirms the new one."
        OPS->>CAP: confirm 16:00, assign dock
        CAP->>DB: ONE transaction, new appointment CONFIRMED<br/>and old 14:00 CANCELLED (reason REBOOK_SWAP)
        CAP->>WL: 14:00 window freed
        CAP-->>D: "Confirmed: 16:00, Dock D4. Your 14:00 is released. Be at the gate by 15:50."
    else Cancel only
        D->>AG: "No, just cancel it."
        AG->>CAP: prepare_cancel(SHP-X, appointment)
        CAP-->>AG: confirmation_id, expires in 5 min, impact summary
        AG-->>D: "This frees your 14:00 slot at Dock D2 and cannot be undone. Your load will have no slot until ops replans it. Reply YES to cancel."
        D->>AG: "YES"
        AG->>CAP: cancel_booking(confirmation_id, idem_key)
        Note over CAP,DB: Code checks the confirmation_id is unexpired,<br/>belongs to this driver and appointment,<br/>and was answered with an explicit yes.<br/>Slot already started or truck at dock means escalate instead.
        CAP->>DB: appointment CANCELLED (DRIVER_CANCEL), is_current = 0<br/>claim released, SLOT_FREED event in outbox
        CAP->>WL: 14:00 window freed, offer to first in line
        CAP-->>OPS: escalation queue, shipment in transit without a slot
        AG-->>D: "Cancelled. Your 14:00 is released. SetuHaul ops will replan your delivery and message you here."
    else Driver unsure or no reply
        Note over AG,CAP: confirmation_id expires, booking unchanged
        AG-->>D: "No changes made. Your 14:00 is still booked."
    end
```

**Cancellation rules**

| Booking state | Driver can… | How |
|---|---|---|
| Held | Release at once (nothing has been promised yet) | `release_hold` |
| Requested | Withdraw the request after an explicit "yes" | `prepare_cancel` → `cancel_booking`. Removed from the approval queue |
| Confirmed, before slot start | Swap (default) or cancel after an explicit "yes" | Swap: old booking cancelled in the same transaction that confirms the new one. Cancel: escalation raised if the shipment still needs a slot |
| Confirmed, after slot start / in progress | Not by chatbot | Escalated: possible penalty or detention, a human decision |

---

## View 5 — Ops priority reschedule

A CRITICAL load is delayed and no free window fits. The chatbot cannot move anyone. It escalates. Ops uses the scheduling tool's suggestion, approves a move, and the capacity service swaps both bookings in one transaction.

```mermaid
sequenceDiagram
    autonumber
    actor P as Driver P (SHP-P, CRITICAL)
    participant AG as Chatbot agent
    participant CAP as Capacity service
    participant SCH as Scheduling tool
    participant DB as PostgreSQL
    actor OPS as Ops team
    actor N as Driver N (SHP-N, NORMAL)

    P->>AG: "Delayed at the toll. I can reach Jaipur DC by 18:00."
    AG->>CAP: record_eta_update + search_window_options(SHP-P, after 18:00)
    CAP-->>AG: NO_FEASIBLE_WINDOW before 21:00
    AG->>CAP: escalate_to_ops(PRIORITY_NO_WINDOW, hand-off record)
    AG-->>P: "No free window fits yet. Your load is urgent, so I've passed it to SetuHaul ops to make room. I'll update you here."
    CAP-->>OPS: escalation queue, CRITICAL load with no window

    OPS->>SCH: propose_priority_moves(SHP-P, FAC-JAI-01)
    SCH->>DB: read all trucks, slots, ETAs, check-ins (structured data only)
    SCH-->>OPS: ranked candidates with scores<br/>1. SHP-N NORMAL, 18:00 D2, not yet at gate, alternative 19:00 D4<br/>2. SHP-L LOW, 18:00 D1, alternative 20:00 D1
    Note over SCH,OPS: Excluded automatically: trucks unloading,<br/>bookings with no alternative slot,<br/>bookings already moved today.<br/>Trucks already at the gate need a written reason.

    OPS->>CAP: priority_reschedule(move SHP-N to 19:00 D4, give 18:00 D2 to SHP-P, reason)
    Note over CAP,DB: ONE transaction<br/>1. lock both slots<br/>2. re-check feasibility for BOTH trucks<br/>3. SHP-N new appointment 19:00 D4 CONFIRMED,<br/>   old one CANCELLED (PRIORITY_RESCHEDULE, replaced_appointment_id)<br/>4. SHP-P appointment 18:00 D2 CONFIRMED<br/>5. audit_log (who, why) + outbox events<br/>Any check fails and the whole move rolls back
    CAP->>DB: COMMIT

    CAP-->>N: "SetuHaul ops moved your 18:00 slot to make room for an urgent delivery. Your new confirmed slot is 19:00, Dock D4. Be at the gate by 18:50. Reply here if this doesn't work."
    CAP-->>P: "Confirmed by SetuHaul ops: 18:00, Dock D2. Be at the gate by 17:50."

    opt Driver N objects
        N->>AG: "I can't wait until 19:00, I have another pickup at 21:00."
        AG->>CAP: escalate_to_ops(RESCHEDULE_OBJECTION, constraint)
        AG-->>N: "I've passed your 21:00 pickup to ops. Your 19:00 slot stays confirmed until they reply."
    end
```

Driver messages from `CAP` are delivered through the notification service into the driver's chat thread.

**Priority reschedule rules**

| Rule | Why |
|---|---|
| Only ops can move another driver's booking. The chatbot and the scheduling tool only suggest | Ranking scarce capacity when rules conflict is a human decision (brief: "The agent never decides alone") |
| Never move a booking that is unloading (`IN_PROGRESS`) | Work in progress is fixed |
| Never move a booking whose priority is defaulted (`PRIORITY_DEFAULTED`) until planning sends the real value | It may really be urgent; don't bump it on a guess |
| Moving a truck already at the gate or in the yard needs a written reason | It creates detention, which is the cost the brief warns about |
| The moved driver always gets a **confirmed** alternative in the same transaction | No driver is left without a slot halfway through |
| No moves within 60 min of slot start unless ops records a reason (proposed) | The driver is already planning around that time |
| A booking is moved at most once per day (proposed) | Fairness, so the same low-priority truck is not bumped repeatedly |
| Every move is logged with `PRIORITY_RESCHEDULE`, who approved it and why | Evidence for the brief's "priority-policy violations" measure |
| An objection from the moved driver goes to the escalation queue | A person decides, with the driver's constraint attached |

---

## View 6 — Booking state machine

```mermaid
stateDiagram-v2
    direction LR

    SHOWN: Shown — nothing reserved
    WAITLISTED: Waiting list — reserves nothing
    OFFERED: Offered — time-boxed
    HELD: Held — 10 min TTL from when the driver is told, max 15 min
    REQUESTED: Requested — waiting for ops
    CONFIRMED: Confirmed by ops
    IN_PROGRESS: At dock / unloading

    [*] --> CONFIRMED: ops books initial dock slot for a valid order (driver and truck assigned)
    [*] --> SHOWN: agent lists feasible windows
    SHOWN --> HELD: driver explicitly picks, atomic claim succeeds
    SHOWN --> SHOWN: window taken, fresh alternatives shown
    SHOWN --> WAITLISTED: driver joins waiting list
    WAITLISTED --> OFFERED: window frees, driver is first in line
    OFFERED --> HELD: driver accepts in time
    OFFERED --> [*]: declined or offer expires, next driver offered

    HELD --> REQUESTED: driver requests booking, feasibility re-checked
    HELD --> EXPIRED: TTL passes, sweeper releases
    HELD --> RELEASED: driver declines or picks another window

    REQUESTED --> CONFIRMED: ops assigns dock and facility, confirms
    REQUESTED --> REJECTED: ops rejects with a reason
    REQUESTED --> REQUESTED: overdue 30 min, escalated, never auto-cancelled
    REQUESTED --> CANCELLED: driver withdraws after explicit YES

    CONFIRMED --> CONFIRMED: ops reassigns dock, reroutes facility or moves it for a priority load, driver notified
    CONFIRMED --> IN_PROGRESS: gate-in and dock-in recorded
    CONFIRMED --> CANCELLED: rebook swap, driver cancel after explicit YES, or shipment cancelled
    CONFIRMED --> NO_SHOW: grace period passes without check-in
    IN_PROGRESS --> COMPLETED: unload finished

    EXPIRED --> [*]
    RELEASED --> [*]
    REJECTED --> SHOWN: reason given, new options offered
    CANCELLED --> [*]
    NO_SHOW --> [*]
    COMPLETED --> [*]

    note right of HELD
        Slot capacity is consumed from HELD
        through IN_PROGRESS.
        One active claim per slot (DB-enforced).
    end note
    note left of CONFIRMED
        The driver's current booking stays valid
        until its replacement is CONFIRMED.
    end note
    note right of CANCELLED
        Driver cancel needs a confirmation prompt.
        The booking is unchanged until the driver says YES.
        A shipment left without a slot is escalated to ops.
        The freed slot goes to the waiting list.
    end note
```

### States, where they live, and what the driver hears

| State | Stored in | Consumes capacity? | Moved by | Driver hears |
|---|---|---|---|---|
| Shown | conversation state (option set + read time) | No | Agent → `search_window_options` | "These windows fit. Nothing is reserved yet." |
| Waitlisted / Offered | `waitlist_entries` | No / No (offer converts to a hold on accept) | Driver; sweeper moves offers on | "You're 1st in line" / "It's free, accept within 3 min?" |
| Held | `capacity_claims` | **Yes** | Driver pick → capacity service | "Held for 10 min from this reply (max 15 min), not confirmed yet." |
| Requested | `capacity_claims` + `appointments` = `PENDING_CONFIRMATION` | **Yes** | Driver → capacity service | "Sent to SetuHaul ops, waiting for confirmation." |
| Confirmed | `appointments` = `CONFIRMED` (initial booking source `PLANNER`, rebooks `DRIVER_CHAT`) | **Yes** | **Ops only**: initial booking, confirm, reassign, reroute, priority reschedule | "Confirmed: Dock D4, 18:00, be at the gate by 17:50." If moved: the new slot and the reason |
| In progress / Completed | `appointments`, `facility_checkins` | Yes / No | Gate / dock staff or ops in the Gate and docks section (gate-in, dock-in, unload end); driver reports are kept beside them but never move the stage | "Go to Dock D4." / "Unloading recorded as done." |
| Cancelled | `appointments` = `CANCELLED` with reason `REBOOK_SWAP`, `DRIVER_CANCEL`, `PRIORITY_RESCHEDULE` or `SHIPMENT_CANCELLED` (history kept, `is_current = 0`, linked by `replaced_appointment_id`) | No | Capacity service on rebook swap; driver after explicit YES; ops | "Cancelled. Your 14:00 is released." plus what happens next (new slot, or ops will replan) |
| Expired / Released / Rejected / No-show | `capacity_claims`, `appointments` (kept as history, `is_current = 0`) | No | Sweeper / driver / ops | A plain reason, plus next options or a hand-off |

---

## View 7 — Customer order tracking

In this phase the customer / consignee opens the **customer tracking portal** and enters the **tracking id** of one order (see the Access table below). The portal shows that order's **journey**: every milestone from order created to delivered. *My orders* and email sign-in come in the next phase. It is read-only and built by a **journey builder** that maps records the system already keeps into customer wording.

**Milestones and where each comes from**

| # | Milestone shown | Source | Shown as |
|---|---|---|---|
| 1 | Order created | planning import (`shipments`) | Date and time |
| 2 | Order confirmed | `order_checks` = VALID | Date and time. If a check fails: "On hold: order details being updated" (no internal reason) |
| 3 | Delivery window booked | `appointments` = CONFIRMED | Date, window, facility. **Only confirmed windows**: a held or pending rebook is not shown, the old confirmed window stays |
| 4 | Picked up | `pickup_events` (agreed sources) | Actual vs planned departure |
| 5 | On the way | latest `eta_updates` | "Expected 17:40", flagged *delayed* if after the window start |
| 6 | Arrived at facility | `facility_events` gate-in | Time |
| 7 | Unloading started | `facility_events` dock-in / unload start | Time |
| 8 | Delivered | `facility_events` unload end | Time; journey complete |
| — | Delivery window changed | `appointments` history (`replaced_appointment_id`) | Listed in time order with a plain reason |
| — | Cancelled | `appointments` / `shipments` CANCELLED | "Cancelled" |

**Internal reason → customer wording**

| Internal | Customer sees |
|---|---|
| `REBOOK_SWAP` after a driver delay or breakdown | "Delivery window changed: running late" |
| `PRIORITY_RESCHEDULE`, ops reassign | "Delivery window changed: rescheduled by facility" (never whose load or why) |
| Reroute to another facility | "Delivery facility changed" + the new facility |
| `NO_SHOW` | "Missed delivery window: SetuHaul is rebooking" |
| `SHIPMENT_CANCELLED` | "Cancelled" |
| Order check failed | "On hold: order details being updated" |
| `PRIORITY_DEFAULTED`, escalations, driver reports, late entries | Nothing shown |

**Never shown**: driver name and phone, truck number, chat content, driver reports, priority level, escalations and their reasons, staff names, held or requested windows, other customers' orders.

**Access**

| Rule | Why |
|---|---|
| **This phase:** a tracking id (`TRK-XXXX-XXXX`, random, stored as an HMAC in `order_tracking_ids`, exactly one per order, ever). Ops views it; there is no regenerate and no second id. **Next phase:** email + one-time code sign-in; a customer account can have several users (`customer_accounts`, `customer_users`, mapped from the planning import's customer) | No passwords; no sign-in needed to follow one order |
| Every consignee message carries the tracking id of that one order, read-only, expiring 7 days after delivery. An unknown, expired or revoked id gets the same "not found" page | One id opens one order; no existence leak |
| The API checks every request against the user's customer | One customer can never load another's order, even by guessing an id |
| Refreshes every 60 s and shows "updated hh:mm"; times in facility local time | Fresh enough without push |

---

## View 8 — Cost and effectiveness tracing

Every order gets **one trace id, its `shipment_id`**, passed through every component: order import, capacity service, every LangGraph run (in the run's metadata, with the `thread_id`), every tool call, ops queue item, facility event and notification. That gives two records per order:

- **Spans**: what ran, how long it took, and the result. Stored in an OpenTelemetry trace store.
- **Usage events**: units that cost money, in the append-only `usage_events` table. No message text or personal data.

**What is metered**

| Cost item | Unit | Captured where | Priced how |
|---|---|---|---|
| LLM | Input and output tokens per agent call, with model and provider | The `agent` node reads the token counts on each LLM response and writes a usage event | Price per million tokens per model (`price_book`) |
| Graph and tools | Runs, node steps, tool calls, guard blocks, retries | Spans | Not priced; explains LLM cost and quality |
| Notifications | Messages per channel (SMS, email, push), failed included | Notification service | Unit price per channel |
| Ops time | Minutes from queue item opened to resolved; takeover duration | Approval and escalation queues, takeover switch | Optional loaded hourly rate; always shown in minutes |
| Gate and docks | Staff taps | Gate and docks screen | Counted, not priced |
| Infrastructure | Compute, database, storage, trace store | Monthly bill | Allocated per order, shown separately as *allocated* |
| External APIs | Calls to any paid API (e.g. routing, if the ETA service uses one) | The calling component | Unit price per call |

Prices live in a versioned `price_book` (unit, price, effective from). A price change never re-prices old orders.

**Order stages and what each one shows**

| Stage | Components involved | Cost signals | Effectiveness signals |
|---|---|---|---|
| Order intake | Order import + checks, orders board | Ops minutes on invalid orders | Invalid-order rate; received → valid time |
| Dock booking | Approval queue, capacity service, scheduling tool | Ops minutes per booking | Valid → booked time; valid-but-not-booked count |
| Pickup | Carrier feed, `confirm_pickup`, ops mark, ETA service | LLM tokens; ops minutes on manual marks | Pickup overdue rate; source conflicts |
| In transit | Driver chat, orchestrator, LangGraph agent, tools, capacity, waiting list, sweeper, escalations, takeover | **LLM tokens**, **ops minutes**, notifications | Exceptions resolved without ops; escalation rate and reasons; time to confirm; guard blocks; rebooks; priority moves |
| At facility | Gate and docks, driver reports, facility alerts | Staff taps; LLM tokens for driver reports | On-time arrival; yard wait (detention); unload overrun; driver-vs-staff gaps; late entries |
| Delivered | Notifications, customer portal | **SMS / email / push** | Notification failure rate; portal use |

**Effectiveness metrics**

| Metric | Definition |
|---|---|
| Automation rate | Driver exceptions resolved without escalation |
| Escalation rate and reasons | Escalations per 100 orders, by trigger |
| Ops minutes per order | All ops time across queues and takeovers |
| Time to confirm | Booking request → ops confirmation; count over 30 min |
| LLM cost per resolved exception | LLM cost ÷ exceptions resolved (compare models and prompts) |
| Guard block rate | `tool_guard` / `output_guard` blocks per 100 graph runs |
| Double bookings · priority-policy violations | Must be 0 |
| On-time arrival | Gate-in within the confirmed window |
| Detention minutes | Yard wait beyond 30 min |
| Driver-vs-staff gaps · late entries | Per facility and shift |
| Notification failure rate | Failed ÷ sent, by channel |

**Cost and effectiveness screen** (ops console, **ops leads only**): KPI tiles (cost per order, LLM share, ops minutes per order, automation, escalations, on-time), cost by component, most expensive orders, and a click-through **per-order trace** listing every component the order touched with its usage and cost. Filters: facility, customer, date range.

---

## Proposed defaults to confirm with the client

| Setting | Proposed | Note |
|---|---|---|
| Hold TTL | 10 min (`hold_ttl_min`), counted from when the driver is told | Long enough to decide, short enough not to strand capacity during a spike |
| Hold maximum | 15 min from creation (`hold_max_total_seconds`; default hold TTL + 5 min) | Caps the restart, so a hold cannot be kept alive indefinitely |
| Pending ops confirmation before escalation | 30 min | Flags it for ops. It never auto-cancels a booking |
| Waiting-list offer window | 3 min | Then the next driver in line is offered the window |
| Arrive-by buffer | 10 min before window start | Shown with every confirmation |
| Slot size | 15 min by default; 30 or 60 min per facility (`slot_minutes_by_facility`) | A booking is a run of consecutive slots on one dock. The seeded day keeps its 60 / 90-min slots |
| Turnover buffer and unload fit | Unload must finish at least 5 min before the run ends (`dock_turnover_buffer_min`); `WITHIN_SLOT` mode | Answer to Q1 (2026-11-26). `START_WINDOW` stays as an option |
| Handover code validity | Until gate-out + 120 min (`handover_code_grace_min`) | Proposed; confirm with the client |
| Handover sign-in lockout | 5 failed attempts within 15 min (`handover_code_max_attempts`, `handover_code_lockout_window_min`), per code and per client and truck | Stops guessing of the 6-digit code |
| Driver message rate | 10 messages per minute (`driver_msg_rate_per_min`) | Limits runaway chat loops and their cost |
| Chat turn lease | 180 s (`chat_turn_lease_seconds`); a second message waits up to 30 s (`chat_turn_wait_seconds`), polling every 25 ms (`chat_turn_poll_ms`) | One run at a time per conversation. No DB connection is held while the LLM runs |
| Overload response | 503 `SERVICE_OVERLOADED` with `Retry-After` 5 s (`api_overloaded_retry_after_s`) | Sent when the DB pool is exhausted; the driver sees "chat is busy, please send again" |
| Approval list read timeout | 8000 ms (`ops_read_statement_timeout_ms`) | Past it the list returns 503 `READ_TIMEOUT`. Slot options load per card, not in the list |
| LLM model (AWS) | `amazon.nova-pro-v1:0` (`llm_model_id`) | Chosen 2026-12-06; see the section below. Changing it is configuration |
| Agent history sent per call | 40 messages (`agent_history_messages`), after history cleaning | Earlier hand-offs and escalation calls are removed first |
| LLM calls per driver message | 8 (`agent_max_iterations`) | Past this the turn escalates as AGENT_UNRESOLVED |
| Person-request phrases | "talk to ops", "call me", "human agent" and similar (`agent_human_request_phrases`) | Matched in code; the LLM is not asked |
| Max options shown | 3 to the driver (`max_options_shown`); ops suggestion list 5 by default, up to 10 | Ranked by fit tier, then weighted score, then earliest start, then priority (2026-11-29 merge). One option per start time (2026-12-06) |
| Max slots per booking | 8 (`max_run_slots`) | Longer loads are refused with `RUN_EXCEEDS_MAX_SLOTS`, for drivers and ops alike |
| Driver daily slot cap | 8 slots per driver per facility-local day (`driver_daily_slot_cap`; 0 or none = off) | Refused with `DRIVER_DAILY_SLOTS_EXCEEDED`. Priority moves do not apply it (Q17) |
| Option ranking weights | Wait 1.0 per slot (`rank_w_wait`); idle 0.1 per slot (`rank_w_idle`); reefer misuse 6 (`rank_reefer_misuse_penalty`); heavy misuse 8 (`rank_heavy_misuse_penalty`) | Keeps scarce reefer and heavy docks free for loads that need them. Idle time separates equal options but never beats an earlier start |
| No-show grace | Facility check-in grace after slot start (`checkin_grace_min`, 30 in the supplied seed); a `NO_SHOW_GRACE_MIN` rule can override it on its date | Confirm with the client per facility |
| Sweeper health | Heartbeat file written after each finished sweep; unhealthy after 3 min without one | Container check only; the sweeper has no HTTP port |
| Load balancer idle timeout | 300 s (`alb_idle_timeout_s`) | Gradio streams over SSE and websockets |
| Cancel confirmation prompt | Expires after 5 min | No reply means no change |
| Driver cancel cut-off | Before slot start | After that, cancellation goes to ops (penalty and detention questions) |
| Pickup overdue alert | 30 min after planned departure with no pickup record | Gives the origin some slack before ops is alerted |
| Pickup conflict tolerance | Departure times from two sources more than 30 min apart | Treated as a conflict and escalated |
| Priority reschedule notice | Not within 60 min of slot start without a recorded reason | Protects drivers already planning around the slot |
| Moves per booking | At most 1 per day | Stops the same low-priority truck from being bumped repeatedly |
| Long yard wait alert | Gate-in + 30 min with no dock-in | Detention risk |
| Unload overrun alert | Expected unload time + 15 min | The next booking on that dock is at risk |
| Gate-out missing alert | Unload end + 30 min | Truck may have left unrecorded |
| Driver report not recorded alert | 10 min | Truck may be waiting, or unloading done, without a staff record |
| Driver vs staff time gap flag | Over 15 min | Evidence for detention charges and disputes |
| Undo window on the Gate and docks screen | 2 min | Fixes mis-taps |
| Tracking id expiry | 7 days after delivery (`tracking_link_expiry_days`) | Long enough for delivery queries |
| Tracking lookups | 10 per minute per client (`tracking_lookup_rate_per_min`) | Proposed; confirm with the client |
| Customer portal refresh | Every 60 s | No push infrastructure needed |
| Daily LLM spend alert | Budget set by the client | Catches runaway prompts or loops the same day |
| Cost-per-order alert | Threshold set by the client | Flags unusually expensive orders for review |
| Usage and trace retention | 13 months usage events; 30 days full traces | Year-on-year cost comparison; traces for recent triage |

---

## Design changes made during the build (2026-11-26)

Several decisions were made by the user while the blocks were being built. The diagrams and tables above are updated to match. This section gives the reasons and the rules the code follows.

### Multi-slot bookings and slot size

Open question Q1 was answered by the user. Unloading must finish inside the booked time, at least 5 minutes before the slot ends, so the next truck on the dock can start. If one slot is too short, the driver books consecutive slots on the same dock.

- Slot size is set per facility: 15, 30 or 60 minutes (default 15). The seeded day keeps its supplied slots, and new days are generated at the facility's size.
- A **run** is the smallest number of consecutive OPEN slots on one dock whose total length covers the unload time plus the 5-minute buffer. A hold locks the run in time order, and the run's claim rows share one booking reference and one status.
- The one-active-claim-per-slot index still protects every slot, so two runs can't overlap on the same dock.
- Seeded bookings are not changed. Bookings that no longer fit the rule are flagged by the `check-bookings` command and by a `BOOKING_UNFIT` alert. Ops decides whether to reassign them.

### Driver sign-in with a handover code

Phone OTP is gone for drivers (Q10).

> **Updated 2026-11-27 and 2026-11-29:** the code is now kept encrypted so ops can view it. Where the bullets below say the code is shown once, or that regenerating is the only way to see a new one, the 2026-11-29 section governs.

- At handover, ops opens the shipment page and generates a 6-digit handover code. It is shown once. Only a salted hash is stored (`shipment_access_codes`).
- The driver signs in with that code and the truck registration. Both must match the shipment's assigned truck.
- The code is valid until gate-out plus a grace period (120 min, proposed).
- Failed attempts are counted per code and per client and truck. After 5 failures within 15 minutes, the sign-in is locked for that window.
- A successful sign-in opens a server-side session (`portal_sessions`) bound to that one shipment. The session ends if the shipment's truck changes.
- Regenerating the code revokes the old code and all open driver sessions for that shipment.
- After sign-in, the chat shows quick actions built by code from the booking's state. Showing an option still reserves nothing.

### Customer access this phase: tracking id

Phone and email sign-in for customers is deferred (Q13).

> **Updated 2026-11-27 and 2026-11-29:** a shipment gets exactly one tracking id, ever, and there is no regenerate. Ops can view the id. Where the bullets below say otherwise, the 2026-11-29 section governs.

- Each order gets a tracking id, `TRK-XXXX-XXXX`: 8 characters from a 32-symbol alphabet, drawn from a cryptographic random source. It is never derived from the shipment id or the order reference. Only a keyed hash is stored (`order_tracking_ids`), and there is one active id per order.
- Ops sees a masked id on the shipment page and can regenerate it. Regenerating revokes the old id.
- The customer enters the id on "Track your order" and sees one order's journey. The result is read-only and shows confirmed windows only. An unknown, expired or revoked id gets the same "not found" page.
- Lookups are rate-limited per client. The id expires 7 days after delivery.
- Screen count: the portal builds 2 screens (Track your order, Order journey). Email + one-time code sign-in, "My orders" and customer admin are the next phase.

### Notifications in this phase (B11, minimal)

- The outbox relay runs as a sweeper job and as its own `relay` command. Every queued row ends DELIVERED or DEAD.
- Two channels: driver chat (real; the message is written into the driver's thread) and consignee email (a fake sender that records the message).
- Each recipient gets a row in `notifications` (unique per outbox row, channel and recipient). A message already sent is never sent again, even after a crash or with two relays running.
- A failed send is retried after 30, 120 and 600 seconds. After 4 failed passes the row is DEAD and escalation E7 is raised, with no message text.
- Internal events, such as `BOOKING_RELEASED_FOR_MOVE`, are not queued at all (Q12).
- Cut to a later phase: real SMS, email and push providers, delivery receipts, driver push, channel preferences and message templates.

### Block split and deployment

- **B12 is split.** B12a is the replay and spike harness. It drives each message through one seam that calls the conversation graph directly. B12b sends the same scenario files through the real message intake (B10) and the notification relay (B11), and checks that every outbox row reached a terminal state.
- **B15 (packaging and AWS deploy)** adds: one Dockerfile (Python 3.14 slim, non-root user, `/healthz` health check); a `docker-compose.yml` for local runs (postgres, one-off migrate and seed, web, sweeper, with relay and OTLP collector as optional profiles); Terraform under `infra/terraform/` for AWS (VPC, private RDS PostgreSQL 16, ECS Fargate web behind an ALB, sweeper, optional relay, ECR, Secrets Manager, least-privilege Bedrock IAM, CloudWatch logs, optional ADOT sidecar). The user runs `terraform apply` with their own credentials. The steps are in `docs/dev/deploy-runbook.md`.

## Design changes made during the build (2026-11-29)

This round covers viewable codes, ops slot choice, one scoring engine, the driver daily cap, hard delete, delivery catch-up and the AWS deploy files. The rules below are the ones the code follows. Open questions Q15 to Q18 (in `dev-artifacts/handoff/open-questions.md`) hold the points the user still has to decide.

### Viewable handover code and one tracking id (migrations 0015 and 0016)

- Ops asked to see the current code and tracking id again (Q14, answered 2026-11-27). Both are stored encrypted (Fernet, authenticated) next to the hash. Sign-in, lockout and the customer lookup still use the hash only.
- The key is `SECRET_BOX_KEY`; when it is unset, the key is derived from the session secret. Trade-off: a database dump plus the key now yields live codes and ids (before, a dump gave hashes only). Keep the key out of the database and backups. A changed key makes old ciphertexts unreadable, never wrong.
- Reads: `GET /api/v1/ops/shipments/{id}/handover-code` and `.../tracking-id`, for OPS and OPS_LEAD only, sent with `Cache-Control: no-store`. Each read is audited without the value.
- Handover code: Generate works only while no code is active (409 `ALREADY_ACTIVE`). Regenerate needs a written reason and revokes the old code and the shipment's open driver sessions.
- Tracking id: one per shipment, ever. There is no regenerate route. A second Generate returns 409 `ALREADY_ISSUED`. Migration 0016 makes the unique index cover the whole shipment and keeps the active row where old regenerates left several.
- Rows issued before 0015 have no ciphertext. The code shows "regenerate to view"; a tracking id shows "issued (not viewable)" and cannot be re-issued.
- Plaintext never goes to logs, spans, usage events, audit payloads or error bodies.

### Ops slot choice: Suggest, manual slots, Modify and Cancel

- **Suggest best slot** sits on the Booking row of the shipment card, with the results opening below it. The book-first cards in the approval queue have it too. It shows a ranked list of runs and reserves nothing. **Book** is the ops confirmation and takes a start slot and a run length (`book_initial` with `slot_count`).
- **Manual picker**: `GET .../slot-picker?day=` lists the free OPEN slots per dock for one local day. Ops can pick any run from 1 to 8 slots. A taken slot returns 409 `SLOT_NOT_FREE` and the list refreshes.
- **Modify** is `assign-dock` with `slot_count`: one locked transaction moves the booking to the new run and releases the old one. Confirm takes only a start slot, so it cannot change the length.
- **Cancel** needs a written reason and is refused (409 `INVALID_STATE`) once unloading has started or finished. It frees every slot of the run. It sends the driver no message (Q15).
- The Board's Booking column shows the booking date, dock, window and run length. Until ops confirms, it shows "Awaiting ops" with no dock or time.
- Read-only suggestion endpoints: `GET .../shipments/{id}/slot-suggestions` and `GET /api/v1/ops/orders/{order_reference}/slot-suggestions`. The second returns 404 `ORDER_NOT_FOUND` or 409 `ORDER_REFERENCE_AMBIGUOUS`.

### One scoring engine for ops and the driver bot

- The driver's `search_window_options` calls the same `suggest_slots` function as the ops button, so the two cannot disagree.
- An option id is `OPT-` plus base64url of `[facility, start UTC, dock]`. It pins the exact dock. Old two-part ids still decode, to the first free dock.
- Each option carries its rank, dock, date, slot count, slot length, run length and reasons. `best_option_id` names the first one.
- Priority-related reasons are hidden from the driver. With no options, the driver gets the real feasibility codes.
- The bot cannot stretch or shorten a booking's end. It offers another listed option or escalates. A held or requested window is not confirmed; ops can change the dock when they confirm.

### Scheduler merge and the driver daily cap

- Every free dock is compared at each start time. The score comes after the fit tier: wait slots × `rank_w_wait` (1.0), plus the reefer misuse penalty (6) or the heavy misuse penalty (8) when a load takes a scarce dock it does not need, plus idle slots × `rank_w_idle` (0.1). Ties fall back to the earlier start, then priority, then dock code. All weights are settings.
- Driver cap: at most `driver_daily_slot_cap` slots (8; 0 or none = off) per driver per facility-local day. It is enforced in code in the locked claim path, in this order: shipment row, then a per-driver advisory lock, then slot rows. The shipment's own booking is not counted. A refusal is `NOT_FEASIBLE` with `DRIVER_DAILY_SLOTS_EXCEEDED`.
- The cap covers holds, ops first bookings, ops changes of slot (confirm with another start, and assign-dock / Modify) and the suggestions. Priority moves do not apply it (Q17), so the moved driver always gets a confirmed alternative.

### Hard delete of a shipment (migration 0017)

- Who: OPS and OPS_LEAD (the user's call; Q16). Any stage, including while the truck is at the gate or unloading.
- Body: `{reason, confirm_shipment_id}`. The id must repeat the path id (422 `CONFIRMATION_MISMATCH` otherwise). The console compares the typed id case-insensitively, then sends the canonical id.
- One transaction. The shipment row is locked first. Then every row that belongs to the shipment goes: claims, appointments, gate and dock events, alerts, escalations, chat threads and messages, LangGraph checkpoints, idempotency answers, access codes, tracking ids, pickups and facility reports. Its slots become free.
- Kept: `audit_log`, `usage_events` and `trace_spans`. One `SHIPMENT_DELETED` audit row records the stage at delete, the actor role and row counts. It holds no message text or personal data.
- A tombstone row in `deleted_shipments` makes the seed loader skip that id on every run. A deliberate planning import of the same id clears the tombstone and re-creates the order.
- A claim command that races a delete returns `CLAIM_NOT_FOUND` rather than an exception.

### Delivery and truck exit

- Shipment page panel (`GET /api/v1/ops/views/facility-panel/{id}`): the six official steps with time and who recorded them, the driver's reports beneath them labelled "not official", one next-step button (**Mark delivered** = `UNLOAD_END`, **Truck left the facility** = `GATE_OUT`) and Undo.
- Catch-up, ops only: `POST /api/v1/ops/facility/steps/catch-up` records every missing step up to the target, in order, as late entries with the written reason, in one transaction, audited as `FACILITY_CATCH_UP`. Refused with nothing recorded: `NO_BOOKING`, `TARGET_ALREADY_DONE`, `LATE_TIME_INVALID`, `REASON_REQUIRED`, `SHIPMENT_CANCELLED`. STAFF get 403.
- The Board row has a **Delivery…** link that opens the panel.
- Only gate and dock staff or ops move a stage. The sweeper never writes one, and a driver report never moves one. A catch-up sends the driver the normal "Unloading is finished" message (Q18).

### How a booking's slots are released

| Release | Who or what | Result |
|---|---|---|
| Hold passes 10 min after the driver is told, or 15 min from creation (`hold_ttl_min`, `hold_max_total_seconds`) | Sweeper | HELD → EXPIRED; slots free |
| Driver lets go of a hold | Driver | HELD → RELEASED |
| Ops rejects a request | Ops | REQUESTED → REJECTED |
| Ops cancels (written reason) | Ops | CANCELLED; whole run freed; no driver message |
| Driver cancels after a YES | Driver (cancel token, 5 min) | CONFIRMED → CANCELLED |
| Swap to a new window | Confirm of the new run, same transaction | Old run CANCELLED (`REBOOK_SWAP`) |
| Priority move | Ops (priority reschedule) | Moved booking CANCELLED (`PRIORITY_RESCHEDULE`); moved driver gets a new confirmed run |
| Dock-in, then unload end | Staff or ops (Gate and docks) | IN_PROGRESS on dock-in; COMPLETED on unload end |
| No-show | Sweeper, after the facility check-in grace | CONFIRMED → NO_SHOW |
| Order cancelled | Cancel for the shipment | CANCELLED (`SHIPMENT_CANCELLED`) |
| Shipment deleted | Ops (hard delete) | Rows removed; slots free |

### Console (2026-11-29)

- The alert label "Booking needed" is shown for `VALID_NOT_BOOKED`; the code is unchanged.
- Flash messages are a fixed banner at the top of the window; click to dismiss.
- Date and time pickers follow the light or dark theme.
- The delete form and the Board Actions column adapt to narrow screens. The Keep button is light green.
- Slot display on the Board, the approval queue, the shipment page and the timeline: `09:00–10:15 · 5 slots (5×15 min)`. The Gate and docks page still shows start and end only (no slot count); the priority-move proposal cards show the start time only.
- Caddy sends `Cache-Control: no-cache` under `/app/`. The sweeper health check reads a heartbeat file.

### Repo layout and AWS deploy (B17)

> **Updated 2026-12-06:** the region, the LLM, the CloudFront front door and the image pins changed. The 2026-12-06 section governs where this one differs.

- Non-build material moved to `dev-artifacts/` (briefs, handoff, sample orders, reference, scratch). `docs/` keeps the architecture, the runbooks and the submission pack.
- Terraform in `infra/terraform`, for AWS region `ap-southeast-2` in the examples. ECS Fargate services: `api`, `web` (Caddy serving the static UI), `driver` (Gradio chat under `/driver`) and `sweeper`, plus an optional `relay` (off by default). A one-off `migrate` task runs migrate, seed and slot generation. ALB: `/api/*`, `/healthz` and `/readyz` go to api, and `/driver/*` to driver. Unmatched paths go to the default route: `api` by default (it serves the legacy pages), or `web` when `default_route` is set to `web`. RDS PostgreSQL 16, ECR, and Secrets Manager for the database URL, session secret, `SECRET_BOX_KEY`, tracking-id secret and the OpenRouter key. Bedrock IAM is least privilege (the cross-region `apac.`, `us.`, `eu.` and `global.` model ids are handled). An optional bedrock-runtime VPC endpoint. `web` and `driver` get no secrets and no database access. `api`, `sweeper`, `relay` and `migrate` get the database URL. The driver service calls the API over internal service discovery.
- Helper scripts: `scripts/bedrock-models`, `scripts/aws-build-push` and `scripts/aws-task` (PowerShell and bash).
- Status: `tests/test_b16_terraform.py` checks the structure (no database access from web or driver, ALB rules, api environment). `terraform plan` and `terraform apply` are run by the user with their own credentials. tflint has not been run.

### Known limits (2026-11-29)

- The priority move does not apply the daily cap (Q17).
- The waiting-list join ignores the dock. Alternatives after a failed hold carry no dock, so the next hold takes the first free dock.
- The booking line on the shipment page is blank once the booking is completed.
- STAFF cannot open the shipment page.
- A delivery catch-up sends the driver the normal unloading-finished message (Q18).
- Old seed shipments SHP1001 to SHP1021 are still in the live database, and the seed job re-adds any that are not deleted. Test shipments SHP3001 to SHP3005 and SHP4001 to SHP4007 are in `dev-artifacts/sample-orders`.
- The legacy server-rendered UI (`src/setuhaul/web`) is still in the repo. It is removed only after the user confirms.
- The sweeper test teardown logs a trace export error (tests only).

## Design changes made during the build (2026-12-06)

This round covers the AWS deploy (region, HTTPS, the LLM model, image pins), the chatbot guards and history cleaning, one slot suggestion per start time, driver chat labels, the completed state on the dock timeline and the seed job. The rules below are the ones the code follows. The AWS page (`setuhaul-aws-deployment-architecture.html`) shows the same deploy as diagrams.

### AWS deploy: region, HTTPS and the origin lock

| Part | What is set | Why |
|---|---|---|
| Region | `ap-southeast-2` (Sydney) for the stack and for Bedrock | `ap-south-1` (Mumbai) is blocked for this account |
| HTTPS | CloudFront in front of the ALB, on the default `*.cloudfront.net` certificate. Switched on by `enable_cloudfront` | HTTPS without an own domain. An own domain would need an ACM certificate on the ALB instead |
| Caching | Off (managed CachingDisabled policy). All viewer headers are forwarded, Host included | The app is dynamic. Redirects and absolute links use the CloudFront name |
| Origin lock | CloudFront adds a secret `X-Origin-Verify` header (random 40 characters, kept in Terraform state). Every ALB rule needs it; without it the ALB answers 403 | The ALB DNS name no longer works directly. Only CloudFront traffic reaches the app |
| CORS | The CloudFront origin is added to the allowed origins automatically | Console sign-in and form posts pass the origin check |
| Compute | ECS Fargate services `api`, `web`, `driver`, `sweeper`, plus a one-off `migrate` task. No EC2 instances | Containers only; no servers to patch |
| Data and secrets | RDS PostgreSQL 16 (private), ECR images, Secrets Manager | Keys and the database URL stay out of images and code |
| Service discovery | Cloud Map name `api.setuhaul-demo.internal:8000`, used by the driver service | Driver-to-api calls stay inside the VPC |

- Secrets Manager holds the database URL, the session secret, `SECRET_BOX_KEY` and the tracking-id secret. The OpenRouter key is read only when that provider is set up.
- Source: `infra/terraform/cloudfront.tf`, `alb.tf` and `docs/dev/deploy-runbook.md`.

### LLM on AWS: Bedrock with Nova Pro

On AWS the LLM adapter calls Amazon Bedrock through the Converse API, and the model is set by `llm_model_id`. The adapter is still provider-agnostic. OpenRouter remains the option for local and dev runs. Tools, guardrails and prompts do not change between providers.

| Model | Result | Reason |
|---|---|---|
| `amazon.nova-micro-v1:0` (Nova Micro) | Rejected | Wrong ETA arithmetic, and it ignored "after" times the driver gave |
| Nova Lite | Rejected | Left held slots unasked |
| `amazon.nova-pro-v1:0` (Nova Pro) | Chosen, used on AWS | Set as `llm_model_id` |

Changing the model is a configuration change, not a code change. `scripts/bedrock-models` lists the model ids the account can use.

### Dependency pins for the image

- `constraints.txt` pins the exact version of every Python package the image installs. The Dockerfile runs `pip install -c constraints.txt .`.
- Reason: an unpinned FastAPI upgrade broke `/readyz`.
- Regenerate the file only from a tested environment, as its header says. Do not edit it by hand.

### Chatbot guards and history cleaning (code, not the LLM)

The graph's guards are plain code. The prompt asks for the right behaviour, but the guards enforce it.

| Guard | When it fires | What happens |
|---|---|---|
| `input_guard`: person request | The message contains a phrase from `agent_human_request_phrases` (for example "talk to ops" or "call me"). The "Talk to ops" quick action is the same | Escalates E10 in code. The LLM is not asked |
| `output_guard`: false hand-off | The reply says the request was passed to ops, but `escalate_to_ops` did not return ESCALATED in this turn | The false sentence is trimmed (`drop_false_escalation`) so the rest goes out. If nothing else is left, the reply is blocked |
| `output_guard`: promised call | The reply promises a call or contact from ops with no escalation this turn (`PROMISES_ESCALATION_WITHOUT_CALL`) | Blocked. The agent is asked to escalate, or to ask instead |
| `output_guard`: internal codes | The reply shows a trigger code (E4, E10, AGENT_UNRESOLVED) or a tool name (`SHOWS_INTERNAL_CODES`) | Blocked |
| `output_guard`: other drivers | The reply mentions or promises anything about another driver or truck (`MENTIONS_ANOTHER_DRIVER`) | Blocked |
| `output_guard`: existing checks | Confirmed, cancelled or held claims with no matching result; times or docks not in the tool results; an empty reply | Blocked, as before |

- A blocked draft gets a [CHECK] note and the agent writes again (`agent_output_guard_retries`). After the last retry the turn escalates as AGENT_UNRESOLVED with reason OUTPUT_GUARD.
- Reasoning blocks (`<thinking>` and similar) are stripped before any check, and never shown.
- A hand-off is claimed only by a turn that really called `escalate_to_ops`. Earlier turns do not count.

**History cleaning before each LLM call.** The model copied earlier escalations into every later reply. So, before each call:

- Earlier turns that ended in the fixed hand-off reply are dropped whole (driver message, tool calls and drafts).
- Earlier `escalate_to_ops` calls and their results are removed.
- Blocked drafts and their [CHECK] notes are removed.
- The current turn is not changed.

**`escalate_to_ops` never refuses the hand-off.** A fact or option that is not on the allow-list, or is free text, is dropped. The hand-off goes ahead with the rest of the record.

**Prompt rules** (`agent/prompts/system.md`):

- A declared arrival time ("after 7:30 pm") is recorded with `record_eta_update` (declared time), then `search_window_options` runs with `after` set to that time.
- An order not cleared for booking (ORDER_CHECK_MISSING, ORDER_CHECK_FAILED, ORDER_NOT_BOOKABLE) goes to ops with trigger E7.
- An ETA refused as ETA_IN_PAST: ask for today's arrival time.
- Trigger codes and tool names are never shown to the driver.
- Only a turn that called `escalate_to_ops` may say the request was passed to ops.

### Driver chat sender labels

Each message is labelled by who wrote it. The labels are set in one place, `src/setuhaul/channel/view.py`.

| Label | Who wrote it |
|---|---|
| You | The driver |
| SetuHaul assistant (AI) | The LLM's reply |
| SetuHaul assistant (automatic) | A configured fixed reply (hand-off, hand-off failed, too long, takeover, failed, busy), matched by its text |
| SetuHaul ops (person) | An ops user, after Take over |
| SetuHaul (automatic) | A system notification |
| Facility staff (person) | Gate or dock staff |

### One slot suggestion per start time

- `suggest_slots(..., distinct_starts=True)` keeps only the best-ranked dock for each start time. Each option is therefore a different time, and the dock shown is the one ranked first for that time.
- It is used by the driver tool `search_window_options` and by the ops "Suggested slots" list (`.../shipments/{id}/slot-suggestions` and `.../orders/{order_reference}/slot-suggestions`).
- Ops can still pick any dock with "Choose slots manually".
- Reason: the driver picks a time and ops assigns the dock, so one time shown on several docks was confusing.
- Source: `src/setuhaul/scheduling/suggest.py`, `src/setuhaul/api/ops.py`.

### Dock timeline: completed bookings

- The dock timeline also shows COMPLETED (unloaded) bookings, as a purple "completed (unloaded)" bar, for past reference. It is read-only.
- Each slot shows its active claim. If there is none, it shows the latest COMPLETED one, so a slot that was re-booked shows the new booking.
- One facility is shown per day. Any past, present or future day can be chosen.
- Source: `src/setuhaul/ops_views/timeline.py`, `frontend/ops/timeline.js`.

### Seed runs order checks

- `setuhaul.cli seed` (also run by the AWS migrate task) now runs the order checks for every shipment. It is idempotent: a check row is written only when the outcome changes.
- Before this, seeded orders had no order check on AWS, so every booking was refused with ORDER_CHECK_MISSING.

### Known limits (2026-12-06)

- `price_book` has no prices seeded. Cost screens show no money for LLM calls until a Nova Pro price is entered as a versioned row.
- The OpenRouter key is optional on AWS. It is needed only if `llm_provider` is set to `openrouter`.

## Design changes made during the build (2026-12-07)

This round covers the hold clock, one run per chat conversation, and the approvals list. The rules below are the ones the code follows.

### Hold clock

- A pick is a 10 min hold. The clock starts when the agent's reply telling the driver about the hold is stored, not when the pick is made (`hold_ttl_min`, 10).
- The clock is capped at `hold_max_total_seconds` (default 15 min, which is the hold TTL plus 5 min), counted from creation. The sweeper expires the hold at whichever comes first.

### One run per conversation

- Each chat turn takes a lease row in `chat_turn_leases` (migration 0020) for its conversation, so only one run is active per conversation. This replaces the Postgres advisory lock that was held on a connection.
- No DB connection is held while the LLM runs. The lease lasts `chat_turn_lease_seconds` (180). A second message waits up to `chat_turn_wait_seconds` (30), polling every `chat_turn_poll_ms` (25). If it is still busy after that, the message is kept and the driver is told the chat is busy and to send again; the lease holder renews it every 60 s, and a crashed holder's lease is taken over once it expires.
- When the DB pool is exhausted, the API answers 503 `SERVICE_OVERLOADED` with `Retry-After` (`api_overloaded_retry_after_s`, 5). The driver sees "chat is busy, please send again."

### Approvals list

- The approval list does not compute slot options for each item. It shows the queue, and each card loads its options on demand: `GET /api/v1/ops/approval-queue/orders/{shipment_id}/options` for an order, and `GET /api/v1/ops/approval-queue/requests/{claim_id}/alternatives` for a booking request.
- The list read has a statement timeout (`ops_read_statement_timeout_ms`, 8000 ms). Past it the API returns 503 `READ_TIMEOUT`.

## Data model as built (B1)

Migration `0001` ports the 18 supplied tables and 4 views with their names. Migration `0002` adds the 13 tables below. Source: `migrations/versions/0002_new_tables.py`.

| Table | Purpose | Key constraint |
|---|---|---|
| `order_checks` | Result of the order checks per shipment; `is_current` marks the latest | One current row per shipment (`ux_order_checks_current_per_shipment`) |
| `pickup_events` | Departure records from carrier feed, driver chat or ops | `idempotency_key` unique |
| `facility_events` | Official gate and dock stage record (`GATE_IN` to `GATE_OUT`); `shipment_id` null for an unexpected truck | Late entry requires a reason (`ck_facility_event_late_reason`) |
| `driver_facility_reports` | Driver's own gate / dock / delivered reports, stored beside the official record | `idempotency_key` unique; no column touches a stage |
| `customer_accounts` | One account per customer name | `customer_name` unique |
| `customer_users` | Customer portal sign-in users | Unique on `lower(email)` |
| `usage_events` | Metering rows (tokens, notifications, ops minutes, API calls) | Append-only: UPDATE, DELETE and TRUNCATE rejected by trigger |
| `price_book` | Versioned unit prices; no prices seeded | No overlapping effective range per (unit, provider, model, channel) (`price_book_no_overlap`) |
| `capacity_claims` | Holds, requests and bookings on a slot | One active claim per slot (`ux_active_claim_per_slot`); one pending and one booked claim per shipment; composite FKs keep facility and window equal to the slot |
| `waitlist_entries` | Drivers waiting for a window, with 3-min offers | One WAITING or OFFERED entry per (shipment, facility, window start) |
| `escalations` | Hand-offs to ops with trigger E1 to E11 and a hand-off record | `trigger_code` checked against E1 to E11; `dedupe_key` unique |
| `outbox` | Events waiting for the notification relay | `dedupe_key` unique; index on (status, available_at) |
| `audit_log` | Who changed what, with before and after values | Append-only: UPDATE, DELETE and TRUNCATE rejected by trigger |

### B2 additions

Migration `0003` (`migrations/versions/0003_orders_pickups.py`). Open question Q3.

| Change | Detail |
|---|---|
| `shipments` NOT NULL dropped | `carrier_id`, `driver_id`, `vehicle_id`, `load_weight_kg`, `required_dock_type`, `temperature_control_required`, `expected_unload_min`. Names, CHECKs and FKs kept |
| `shipments.required_dock_type` default | `DEFAULT 'ANY'` dropped, so a missing value stays NULL |
| `order_import_rejections` (new table) | `id`, `received_at`, `feed` (PLANNING or CARRIER), `shipment_id` (no FK), `order_reference`, `reason`, `payload` (jsonb) |
| `ux_shipments_order_reference_norm` (new) | Unique on `upper(btrim(order_reference))` |
| `pickup_events.outcome` (new) | ACCEPTED, CORROBORATED, CONFLICT or ORDER_MISMATCH |
| `pickup_events.conflict_escalation_id` (new) | Nullable FK to `escalations` |
| `ux_pickup_one_accepted_per_shipment` (new) | Partial unique on `shipment_id` where `outcome = 'ACCEPTED'` |
| Downgrade | Fails if a restored NOT NULL column holds NULL. Drops the rejections table and the pickup columns (their data is lost) |

### Feasibility reason codes (B3)

Source: `src/setuhaul/feasibility/rules.py` and `engine.py`. Hard codes go to `reasons`, warnings to `warnings`.

| Code | Kind | Meaning |
|---|---|---|
| `WRONG_FACILITY` | hard | Slot is not at the shipment's destination (or the reroute target) |
| `FACILITY_INACTIVE` | hard | Facility is not active |
| `RULE_CONFIG_INVALID` | hard | An active heavy-dock or last-start rule has a value that cannot be parsed (fails closed) |
| `LOAD_DETAILS_MISSING` | hard | Load weight, dock type, reefer flag or unload minutes missing |
| `DRIVER_NOT_ASSIGNED` | hard | No driver on the shipment |
| `DOCK_TYPE_MISMATCH` | hard | Required dock type is not ANY and differs from the dock's type |
| `REEFER_REQUIRED` | hard | Temperature-controlled load on a dock without refrigeration (applies with or without RULE003) |
| `HEAVY_DOCK_REQUIRED` | hard | Load above the heavy-dock limit (RULE004) on a dock that is not HEAVY |
| `OVERWEIGHT_FOR_DOCK` | hard | Load weight above the dock's maximum vehicle weight (Q4) |
| `TRUCK_UNFIT` | hard | Truck missing or inactive, below load capacity, or not refrigerated for a reefer load |
| `DOCK_NOT_ACTIVE` | hard | Dock status is not ACTIVE |
| `SLOT_NOT_OPEN` | hard | Slot status is not OPEN |
| `DOCK_EVENT_BLOCKS` | hard | Breakdown, maintenance, manual block or out-of-service overlaps the slot; a later REOPENED ends an open-ended block |
| `OUTSIDE_OPERATING_HOURS` | hard | Slot starts before opening, or at or after closing (facility local time) |
| `UNLOAD_PAST_CLOSE` | hard | Slot start plus unload time runs past closing |
| `UNLOAD_EXCEEDS_SLOT` | warning; hard in `WITHIN_SLOT` mode | Unload is longer than the slot (Q1) |
| `ETA_TOO_LATE` | hard | Latest ETA plus arrive-by buffer is after slot start |
| `SLOT_IN_PAST` | hard | Slot starts before now |
| `DOCK_NOT_FOUND` | hard (lookup) | Slot's dock could not be loaded |
| `SLOT_NOT_FOUND` | hard (lookup) | Slot id not found on re-check |
| `CAPACITY_REDUCED` | warning | Capacity reduction event overlaps the slot |
| `ETA_LOW_CONFIDENCE` | warning | ETA confidence is LOW |
| `AFTER_LAST_NEW_START` | needs manual approval | Slot starts after the last new-start time (21:00 itself is allowed). Still feasible; ops approval needed |

---

## Data model additions after B2

Migrations `0004` to `0017`, in order. Source: `migrations/versions/`.

| Migration | Change | Block |
|---|---|---|
| 0004 | `idempotency_keys`, `cancel_confirmations`, `capacity_claims.replaces_claim_id` | B4 |
| 0005 | Runs: `capacity_claims.booking_ref`, `run_index`, `run_length` (one row per slot of a booking) | B4.1 |
| 0006 | `ops_alerts` (one open alert per condition) | B5 |
| 0007 | `ops_users`; `facility_events.is_unbooked` and `details` | B7a |
| 0008 | `trace_spans` (span store) | B14a |
| 0009 | `ops_sessions`, `login_attempts` | B7a |
| 0010 | `thread_controls` (takeover switch) | B9 / B10 |
| 0011 | `message_intake`, `shipment_access_codes`, `handover_attempts`, `portal_sessions` | B10 |
| 0012 | `handover_attempts.truck_key` (hashed truck, no plain number); `portal_sessions.vehicle_id` | B10 review |
| 0013 | `notifications` (one row per outbox event, channel and recipient) | B11 |
| 0014 | `order_tracking_ids` (hashed, one active per order); `tracking_lookup_attempts` | B13 |
| 0015 | `shipment_access_codes.code_cipher` and `order_tracking_ids.id_cipher` (encrypted copies, so ops can view them) | B17 (2026-11-27) |
| 0016 | One tracking id per shipment: full unique index on `order_tracking_ids(shipment_id)`; older duplicate rows removed | B17 (2026-11-27) |
| 0017 | `deleted_shipments` (tombstones for hard-deleted shipments) | B17 (2026-11-29) |
