# SetuHaul — Solution Architecture (diagrams)

Delay-exception chatbot for truck drivers, with a capacity layer that cannot double-book a dock.
Full written rationale: [setuhaul-architecture-detailed.md](setuhaul-architecture-detailed.md).

**Colour key** (used in every flowchart)

```mermaid
flowchart LR
    K1["Upstream<br/>not built here"]:::ext
    K2["LLM<br/>chatbot"]:::llm
    K3["Deterministic<br/>code"]:::code
    K4[("Data<br/>PostgreSQL")]:::data
    K5["People<br/>ops team, drivers"]:::human
    K6["Escalation /<br/>blocked"]:::alert

    classDef ext fill:#f3f4f6,stroke:#6b7280,stroke-dasharray:4 3,color:#111827
    classDef llm fill:#ede9fe,stroke:#7c3aed,color:#111827
    classDef code fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef data fill:#dcfce7,stroke:#16a34a,color:#111827
    classDef human fill:#fef3c7,stroke:#d97706,color:#111827
    classDef alert fill:#fee2e2,stroke:#dc2626,color:#111827
```

---

## 1. Design decisions

```mermaid
flowchart LR
    SH(("SetuHaul<br/>design")):::human

    subgraph CD["Channel and data"]
        D1["Driver chat app<br/>web / mobile<br/>sign in: handover code + truck"]:::human
        D2[("PostgreSQL<br/>system of record")]:::data
        D17["One trace per order<br/>+ cost metering"]:::code
    end
    subgraph CB["Chatbot"]
        D3["Tool-calling agent"]:::llm
        D4["LLM provider-agnostic<br/>AWS: Bedrock Nova Pro"]:::llm
    end
    subgraph BR["Booking rules"]
        D5["Driver holds a time window<br/>a run of consecutive slots on one dock<br/>ops assigns the dock"]:::code
        D6["Showing reserves nothing<br/>pick = 10 min hold<br/>counted from when driver is told, max 15 min"]:::code
        D7["First valid hold wins"]:::code
        D8["Cancel: swap by default<br/>cancel-only after YES"]:::code
    end
    subgraph OP["Ops"]
        D9["Ops confirms every booking"]:::human
        D10["Approval queue +<br/>escalation queue"]:::human
        D11["Priority reschedule<br/>by ops only"]:::human
        D12["Ops can reroute facility"]:::human
    end
    subgraph OR["Orders"]
        D13["Planning + carriers<br/>upstream"]:::ext
        D14["Book only valid orders<br/>with driver + truck"]:::code
        D15["Pickup from carrier feed,<br/>driver chat or ops"]:::code
        D16["Customer tracking portal<br/>tracking id this phase · read-only journey"]:::human
    end

    SH --> CD
    SH --> CB
    SH --> BR
    SH --> OP
    SH --> OR

    classDef ext fill:#f3f4f6,stroke:#6b7280,stroke-dasharray:4 3,color:#111827
    classDef llm fill:#ede9fe,stroke:#7c3aed,color:#111827
    classDef code fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef data fill:#dcfce7,stroke:#16a34a,color:#111827
    classDef human fill:#fef3c7,stroke:#d97706,color:#111827
```

---

## 2. Big picture

```mermaid
flowchart LR
    P["Planning and carriers<br/>create order + set priority,<br/>assign driver + truck"]:::ext
    G["Order checks"]:::code
    D["Driver"]:::human
    A["SetuHaul chatbot"]:::llm
    R["Rules and capacity engine"]:::code
    B[("Booking record<br/>never promised twice")]:::data
    subgraph O["SetuHaul ops team"]
        OB["Orders and<br/>pickups board"]:::human
        OA["Approval and booking"]:::human
        OE["Escalation"]:::alert
    end
    N["Updates to driver<br/>and consignee"]:::code

    P -- "new order" --> G
    G -- "valid" --> OB
    G -- "invalid" --> OE
    G --> B
    OB -- "book first slot" --> OA
    D <--> A
    A -- "what fits?" --> R
    A -- "hold · request · cancel after YES" --> R
    A -- "pickup confirmed" --> B
    R <--> B
    R -- "every booking request" --> OA
    A -- "can't handle it" --> OE
    OA -- "confirm · reassign · reroute · reschedule" --> B
    OE -- "decide or take over chat" --> A
    B --> N
    B -- "journey, read-only" --> CT["Customer tracking<br/>portal"]:::human
    N -- "tracking id" --> CT

    classDef ext fill:#f3f4f6,stroke:#6b7280,stroke-dasharray:4 3,color:#111827
    classDef llm fill:#ede9fe,stroke:#7c3aed,color:#111827
    classDef code fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef data fill:#dcfce7,stroke:#16a34a,color:#111827
    classDef human fill:#fef3c7,stroke:#d97706,color:#111827
    classDef alert fill:#fee2e2,stroke:#dc2626,color:#111827
```

---

## 3. System components

Guardrails are plain code. A driver who asks for a person goes to ops without the model being asked. The dock timeline also shows completed (unloaded) bookings, and driver chat labels say who wrote each message.

```mermaid
flowchart TB
    DRV["Driver chat app<br/>sign in: handover code + truck"]:::human
    OPSC["Ops console<br/>orders board · queues<br/>dock timeline · gate and docks<br/>chat takeover"]:::human
    CONS["Customer / consignee"]:::human
    CPORT["Customer tracking portal<br/>track your order · order journey<br/>(my orders: next phase)"]:::human

    subgraph UP["Upstream (not built here)"]
        TMS["Planning / transport system<br/>orders"]:::ext
        DISP["Carrier dispatch<br/>driver + truck · departed"]:::ext
    end
    IMP["Order import + checks"]:::code

    subgraph EDGE["Edge"]
        API["API gateway<br/>auth · rate limit"]:::code
        INTAKE["Message intake<br/>idempotency · duplicates"]:::code
    end

    subgraph CONV["Conversation layer"]
        ORCH["Conversation orchestrator<br/>thread → driver → shipment"]:::code
        AGENT["Tool-calling agent<br/>LLM adapter"]:::llm
        MEM[("Conversation state")]:::data
        GR["Guardrails (code)<br/>input: asks for a person → E10<br/>tool · output · history cleaning"]:::code
    end

    subgraph TOOLS["Business tools"]
        TL["get_driver_context · get_booking_status<br/>confirm_pickup · record_eta_update<br/>check_booking_risk · search_window_options<br/>hold_window · request_booking · release_hold<br/>prepare_cancel · cancel_booking<br/>join_waitlist · accept_offer<br/>report_facility_status · escalate_to_ops"]:::code
    end

    subgraph LOGIC["Scheduling logic"]
        ETA["ETA service"]:::code
        FEAS["Feasibility engine"]:::code
        CAP["Capacity service"]:::code
        SCHED["Facility scheduling tool"]:::code
        WL["Waiting list"]:::code
        SWEEP["Expiry sweeper"]:::code
    end

    subgraph DATA["PostgreSQL"]
        OPSDB[("Operational tables")]:::data
        CONVDB[("Conversation tables")]:::data
        NEWDB[("order_checks · pickup_events<br/>facility_events · driver_facility_reports<br/>capacity_claims · waitlist_entries<br/>escalations · outbox · audit_log<br/>customer_accounts · customer_users<br/>usage_events · price_book<br/>shipment_access_codes · order_tracking_ids · portal_sessions")]:::data
    end

    subgraph OPSQ["Ops queues"]
        APPQ["Approval and booking"]:::human
        ESCQ["Escalation"]:::alert
    end

    OPS["Ops team"]:::human
    OBS["Tracing + usage meter<br/>every component · trace id = shipment_id"]:::code
    NOTIF["Notification service<br/>outbox relay · driver chat<br/>consignee email (fake sender)"]:::code

    TMS --> IMP
    DISP --> IMP
    IMP --> OPSDB
    IMP --> NEWDB
    IMP -- "valid order" --> APPQ
    IMP -- "invalid order" --> ESCQ

    DRV --> API --> INTAKE --> ORCH
    ORCH <--> AGENT
    ORCH <--> MEM
    ORCH --> CONVDB
    AGENT --> GR --> TL
    TL --> ETA
    TL --> FEAS
    TL --> CAP
    TL --> SCHED
    TL --> WL
    CAP --> FEAS
    SCHED --> FEAS
    WL --> CAP
    CAP -- "slot freed" --> WL
    SWEEP --> CAP
    SWEEP --> WL
    ETA --> OPSDB
    FEAS --> OPSDB
    CAP --> OPSDB
    CAP --> NEWDB
    WL --> NEWDB

    CAP -- "booking request" --> APPQ
    TL -- "escalate_to_ops" --> ESCQ
    SWEEP -- "overdue" --> ESCQ
    APPQ --> OPSC
    ESCQ --> OPSC
    OPSDB -- "board" --> OPSC
    SCHED -- "proposals" --> OPSC
    OPS --- OPSC
    OPSC --> API
    API -- "ops commands" --> CAP
    OPSC -- "takeover" --> ORCH

    NEWDB -- "outbox" --> NOTIF
    OBS -- "usage_events" --> NEWDB
    OBS -- "cost and effectiveness" --> OPSC
    NOTIF --> DRV
    NOTIF -- "update + tracking id" --> CONS
    CONS --- CPORT
    CPORT -- "one order per tracking id, read-only" --> API
    API -- "journey view" --> OPSDB

    classDef ext fill:#f3f4f6,stroke:#6b7280,stroke-dasharray:4 3,color:#111827
    classDef llm fill:#ede9fe,stroke:#7c3aed,color:#111827
    classDef code fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef data fill:#dcfce7,stroke:#16a34a,color:#111827
    classDef human fill:#fef3c7,stroke:#d97706,color:#111827
    classDef alert fill:#fee2e2,stroke:#dc2626,color:#111827
```

---

## 4. Who decides what

Green tick = does. Red cross = never does.

```mermaid
flowchart TB
    subgraph L1["Planning + carriers (upstream)"]
        direction LR
        L1Y["✔ create order<br/>✔ set priority<br/>✔ assign driver + truck"]:::ext
    end
    subgraph L2["Order checks"]
        direction LR
        L2Y["✔ validate every order<br/>✔ block booking until valid"]:::code
        L2N["✘ edit order data"]:::alert
    end
    subgraph L3["Chatbot (LLM)"]
        direction LR
        L3Y["✔ read free text<br/>✔ ask missing facts<br/>✔ pick tools · explain"]:::llm
        L3N["✘ invent availability<br/>✘ say confirmed<br/>✘ cancel without YES<br/>✘ say passed to ops unless it was"]:::alert
    end
    subgraph L4["Guardrails + tools"]
        direction LR
        L4Y["✔ check schema + ownership<br/>✔ typed, idempotent results<br/>✔ person request → ops, in code"]:::code
        L4N["✘ change outcomes<br/>✘ read vague text"]:::alert
    end
    subgraph L5["Feasibility + capacity + scheduling"]
        direction LR
        L5Y["✔ compatibility · timing<br/>✔ atomic claim<br/>✔ rank options"]:::code
        L5N["✘ trust LLM output<br/>✘ commit on its own"]:::alert
    end
    subgraph L6["PostgreSQL"]
        direction LR
        L6Y["✔ single source of truth<br/>✔ unique claim per slot"]:::data
        L6N["✘ conflicting commits"]:::alert
    end
    subgraph L7["Ops team"]
        direction LR
        L7Y["✔ book · confirm · reject<br/>✔ assign dock · reroute<br/>✔ priority reschedule · escalations"]:::human
        L7N["✘ leave the loop on risk<br/>✘ move a driver with no alternative<br/>✘ set or change order priority"]:::alert
    end

    L1 --> L2 --> L3 --> L4 --> L5 --> L6
    L7 --> L5

    classDef ext fill:#f3f4f6,stroke:#6b7280,stroke-dasharray:4 3,color:#111827
    classDef llm fill:#ede9fe,stroke:#7c3aed,color:#111827
    classDef code fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef data fill:#dcfce7,stroke:#16a34a,color:#111827
    classDef human fill:#fef3c7,stroke:#d97706,color:#111827
    classDef alert fill:#fee2e2,stroke:#dc2626,color:#111827
```

---

## 5. Ops work: approval vs escalation

```mermaid
flowchart LR
    subgraph IN1["Normal path"]
        I1["Valid new order<br/>driver + truck assigned"]:::code
        I2["Driver booking request<br/>incl. rebooks"]:::code
        I3["Priority load<br/>needs room"]:::code
    end
    subgraph IN2["Exceptions"]
        E1["Invalid order"]:::alert
        E2["New truck doesn't<br/>fit booked dock"]:::alert
        E3["Pickup overdue ·<br/>order id mismatch"]:::alert
        E4["No feasible window"]:::alert
        E5["Safety · breakdown<br/>not fixed"]:::alert
        E6["Start after 21:00"]:::alert
        E7["Conflicting data ·<br/>failed message OM004"]:::alert
        E8["Request pending<br/>over 30 min"]:::alert
        E9["Cancel leaves load<br/>without slot"]:::alert
        E10["Objection to a move ·<br/>driver asks for a person"]:::alert
        E11["Unexpected truck ·<br/>wrong dock at facility"]:::alert
    end

    APPQ["Approval and<br/>booking queue"]:::human
    ESCQ["Escalation queue<br/>+ full hand-off record"]:::alert

    subgraph ACT["Ops actions"]
        A1["Book first dock slot"]:::human
        A2["Confirm / reject"]:::human
        A3["Assign or change dock"]:::human
        A4["Reroute facility"]:::human
        A5["Priority reschedule"]:::human
        A6["Take over the chat"]:::human
        A7["Send back to planning"]:::human
    end

    I1 --> APPQ
    I2 --> APPQ
    I3 --> APPQ
    E1 --> ESCQ
    E2 --> ESCQ
    E3 --> ESCQ
    E4 --> ESCQ
    E5 --> ESCQ
    E6 --> ESCQ
    E7 --> ESCQ
    E8 --> ESCQ
    E9 --> ESCQ
    E10 --> ESCQ
    E11 --> ESCQ

    APPQ --> A1
    APPQ --> A2
    APPQ --> A3
    APPQ --> A4
    APPQ --> A5
    ESCQ --> A3
    ESCQ --> A4
    ESCQ --> A5
    ESCQ --> A6
    ESCQ --> A7

    classDef code fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef human fill:#fef3c7,stroke:#d97706,color:#111827
    classDef alert fill:#fee2e2,stroke:#dc2626,color:#111827
```

---

## 6. Orders, pickups and arrivals

### 6a. Order lifecycle

```mermaid
stateDiagram-v2
    direction LR

    RECEIVED: Received (PLANNED)
    INVALID: Invalid, booking blocked
    VALID: Valid, ready to book
    BOOKED: Dock booked (ASSIGNED)
    IN_TRANSIT: Picked up (IN_TRANSIT)
    AT_GATE: At gate / yard (AT_GATE, WAITING)
    IN_DOCK: Unloading (IN_DOCK)

    [*] --> RECEIVED: planning creates order
    RECEIVED --> VALID: all checks pass
    RECEIVED --> INVALID: a check fails
    INVALID --> RECEIVED: corrected by planning
    VALID --> BOOKED: ops books first slot
    BOOKED --> BOOKED: driver or truck changed, re-checked
    BOOKED --> IN_TRANSIT: pickup recorded
    IN_TRANSIT --> AT_GATE: gate-in
    AT_GATE --> IN_DOCK: dock-in
    IN_DOCK --> COMPLETED: unload finished
    VALID --> CANCELLED: cancelled upstream
    BOOKED --> CANCELLED: cancelled upstream, slot freed
    COMPLETED --> [*]
    CANCELLED --> [*]
```

### 6b. Order checks before any booking

```mermaid
flowchart LR
    NEW["New order"]:::ext --> K1{"Order id<br/>present + unique?"}:::code
    K1 -- yes --> K2{"Destination<br/>active?"}:::code
    K2 -- yes --> K3{"Load details<br/>dock type · reefer<br/>weight · unload min?"}:::code
    K3 -- yes --> K4{"Priority<br/>set?"}:::code
    K4 -- yes --> K5{"Driver assigned<br/>+ active?"}:::code
    K5 -- yes --> K6{"Truck assigned, active,<br/>fits the load?"}:::code
    K6 -- yes --> OK["VALID<br/>ops can book"]:::human
    K1 -- no --> BAD["INVALID<br/>booking blocked<br/>escalate · fix in planning"]:::alert
    K2 -- no --> BAD
    K3 -- no --> BAD
    K4 -- no --> DEF["Default NORMAL<br/>flag PRIORITY_DEFAULTED<br/>alert ops · planning re-sends"]:::human
    DEF --> K5
    K5 -- no --> BAD
    K6 -- no --> BAD

    classDef ext fill:#f3f4f6,stroke:#6b7280,stroke-dasharray:4 3,color:#111827
    classDef code fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef human fill:#fef3c7,stroke:#d97706,color:#111827
    classDef alert fill:#fee2e2,stroke:#dc2626,color:#111827
```

### 6c. Pickup tracking (no GPS)

```mermaid
flowchart LR
    S1["Carrier feed<br/>departed"]:::ext --> PE[("pickup_events<br/>source kept")]:::data
    S2["Driver chat<br/>confirm_pickup<br/>order id checked"]:::llm --> PE
    S3["Ops manual mark<br/>origin phoned"]:::human --> PE
    PE --> CK{"Sources agree?<br/>same order id<br/>times within 30 min"}:::code
    CK -- yes --> IT["IN_TRANSIT<br/>departure time set<br/>ETA recalculated"]:::code
    CK -- no --> ESC["Escalation<br/>nothing overwritten"]:::alert
    OD["Sweeper<br/>planned departure + 30 min<br/>no pickup"]:::code --> ESC

    classDef ext fill:#f3f4f6,stroke:#6b7280,stroke-dasharray:4 3,color:#111827
    classDef llm fill:#ede9fe,stroke:#7c3aed,color:#111827
    classDef code fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef data fill:#dcfce7,stroke:#16a34a,color:#111827
    classDef human fill:#fef3c7,stroke:#d97706,color:#111827
    classDef alert fill:#fee2e2,stroke:#dc2626,color:#111827
```

### 6d. Orders and pickups board

```mermaid
flowchart LR
    P["Planning import"]:::ext -- "order id · customer<br/>destination · priority" --> BD
    C["Carrier import"]:::ext -- "driver · truck" --> BD
    OC[("order_checks")]:::data -- "valid / invalid + reason" --> BD
    PK[("pickup_events")]:::data -- "planned vs actual pickup<br/>who recorded it" --> BD
    EU[("eta_updates")]:::data -- "latest ETA + source" --> BD
    AP[("appointments")]:::data -- "dock booking + status" --> BD
    BD["Orders and pickups board<br/>ops console"]:::human --> AL["Alerts<br/>invalid order<br/>priority defaulted<br/>valid but not booked<br/>pickup overdue<br/>pickup conflict"]:::alert

    classDef ext fill:#f3f4f6,stroke:#6b7280,stroke-dasharray:4 3,color:#111827
    classDef data fill:#dcfce7,stroke:#16a34a,color:#111827
    classDef human fill:#fef3c7,stroke:#d97706,color:#111827
    classDef alert fill:#fee2e2,stroke:#dc2626,color:#111827
```

### 6e. Gate, yard and dock tracking (no GPS)

Gate / dock staff or ops record the **official** stage. Drivers can also report gate-in, dock-in and delivered from the chat: their own timestamp is kept and shown to ops next to the staff record, for fair transparency. A driver report alerts ops if staff haven't recorded that step within 10 min, and a gap of more than 15 min between the two times is flagged. Only staff / ops records move the stage.

```mermaid
flowchart LR
    F1["Gate staff"]:::human --> UI["Gate and docks screen<br/>one tap per step<br/>server time stamped"]:::code
    F2["Dock staff"]:::human --> UI
    F3["Ops<br/>facility phoned"]:::human --> UI
    UI --> SQ{"Step valid?<br/>next in sequence<br/>booked truck · right dock"}:::code
    SQ -- yes --> FE[("facility_events<br/>who · when · source")]:::data
    SQ -- "unexpected truck<br/>or wrong dock" --> ESC["Escalation"]:::alert
    FE --> FC[("facility_checkins<br/>current state")]:::data
    FC --> G1["Gate-in → AT_GATE"]:::code
    FC --> G2["Dock-in → IN_DOCK<br/>booking IN_PROGRESS"]:::code
    FC --> G3["Unload end → COMPLETED<br/>dock free on timeline"]:::code
    FC --> G4["Gate-out → visit closed"]:::code
    G1 --> NT["Driver told<br/>wait in yard · go to dock<br/>unloading done"]:::code
    G2 --> NT
    G3 --> NT
    DS["Driver chat<br/>report_facility_status<br/>gate-in · dock-in · delivered"]:::llm --> SG[("driver_facility_reports<br/>driver's own time kept")]:::data
    SG --> SW
    SG --> CMP{"Driver vs staff time<br/>over 15 min apart?"}:::code
    FE --> CMP
    CMP -- yes --> GAP["Gap flagged on the card<br/>kept for detention · disputes"]:::alert
    SW["Sweeper"]:::code --> AL["Alerts on Gate and docks<br/>not at gate by arrive-by time<br/>driver reported a step, staff not in 10 min<br/>yard wait over 30 min<br/>unload over expected + 15 min<br/>no gate-out 30 min after unload"]:::alert
    classDef ext fill:#f3f4f6,stroke:#6b7280,stroke-dasharray:4 3,color:#111827
    classDef llm fill:#ede9fe,stroke:#7c3aed,color:#111827
    classDef code fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef data fill:#dcfce7,stroke:#16a34a,color:#111827
    classDef human fill:#fef3c7,stroke:#d97706,color:#111827
    classDef alert fill:#fee2e2,stroke:#dc2626,color:#111827
```

### 6f. Ops console sections

```mermaid
flowchart TB
    OC["Ops console<br/>one login · normal view"]:::human
    OC --> S1["Orders and pickups board"]:::human
    OC --> S2["Approval and booking queue"]:::human
    OC --> S3["Escalation queue<br/>+ chat takeover"]:::alert
    OC --> S4["Dock timeline<br/>bookings per dock · completed (unloaded)<br/>priority proposals"]:::human
    OC --> S5["Gate and docks<br/>expected · in yard · at dock · leaving"]:::human
    OC --> S6["Cost and effectiveness<br/>ops leads only"]:::code
    S5 --> A1["Record gate-in · send to dock<br/>dock-in · unload start / end<br/>gate-out"]:::code
    S5 --> A3["Unexpected truck ·<br/>wrong dock → escalate"]:::alert
    S5 --> A2["Correct a step<br/>undo 2 min · late entry + reason"]:::code
    S2 --> A4["Suggest best slot · Book<br/>one option per start time<br/>Modify · Cancel (reason) · suggest reserves nothing"]:::human
    OC --> S7["Shipment page<br/>delivery and truck exit panel<br/>viewable handover code + tracking id"]:::human
    S7 --> A5["Mark delivered · truck left<br/>catch-up records missed steps<br/>as late entries, with a reason"]:::code
    S7 --> A6["Delete shipment (OPS, OPS_LEAD)<br/>typed id + reason · tombstone"]:::alert
    classDef ext fill:#f3f4f6,stroke:#6b7280,stroke-dasharray:4 3,color:#111827
    classDef llm fill:#ede9fe,stroke:#7c3aed,color:#111827
    classDef code fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef data fill:#dcfce7,stroke:#16a34a,color:#111827
    classDef human fill:#fef3c7,stroke:#d97706,color:#111827
    classDef alert fill:#fee2e2,stroke:#dc2626,color:#111827
```

### 6g. Gate and docks screen (staff recording)

One truck card moves left to right; each card shows one button, the next valid step.

```mermaid
flowchart LR
    A["Expected<br/>[Gate in]"]:::human --> B["In yard<br/>[Send to dock D4]"]:::human
    B --> C["Called to dock<br/>[Dock in]"]:::human
    C --> D["At dock<br/>[Start unload]"]:::human
    D --> E["Unloading<br/>[Unload done]"]:::human
    E --> F["Leaving<br/>[Gate out]"]:::human
    F --> G["Visit closed"]:::code
    B -. "driver: go to D4" .-> N1["Driver notified"]:::code
    E -. "driver: unloading done" .-> N1
    classDef ext fill:#f3f4f6,stroke:#6b7280,stroke-dasharray:4 3,color:#111827
    classDef llm fill:#ede9fe,stroke:#7c3aed,color:#111827
    classDef code fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef data fill:#dcfce7,stroke:#16a34a,color:#111827
    classDef human fill:#fef3c7,stroke:#d97706,color:#111827
    classDef alert fill:#fee2e2,stroke:#dc2626,color:#111827
```

```text
┌─────────────────────────────────────────────────────────────────────────────┐
│ Gate and docks · Jaipur DC ▾          14:32      [ Search truck / order id ] │
├─────────────────────────────────────────────────────────────────────────────┤
│ ⚠ SHP1009 not at gate (arrive-by 14:20)   ⚠ D2 unload +18 min over expected  │
│ ⚠ TRK-15 driver reported gate-in 14:22, not recorded by gate                 │
├──────────────────┬──────────────────┬──────────────────┬─────────────────────┤
│ EXPECTED · 6     │ IN YARD · 3      │ AT DOCK · 4      │ LEAVING · 2         │
├──────────────────┼──────────────────┼──────────────────┼─────────────────────┤
│ TRK-07 SHP1009   │ TRK-12 SHP1014   │ D2 TRK-03        │ TRK-21 SHP1002      │
│ CRITICAL         │ waiting 0:34 ⚠   │ SHP1005          │ unloaded 14:05      │
│ 14:30 · Dock D2  │ booked D4 15:00  │ unloading 0:58   │                     │
│ ETA 14:45        │                  │ expected 0:40 ⚠  │                     │
│ [ Gate in ]      │ [ Send to D4 ]   │ [ Unload done ]  │ [ Gate out ]        │
├──────────────────┼──────────────────┼──────────────────┼─────────────────────┤
│ …                │ …                │ …                │ Closed today: 11    │
└──────────────────┴──────────────────┴──────────────────┴─────────────────────┘
  [ Unexpected truck ]                       Tap a card → history · undo · late entry
```

| Rule | Why |
|---|---|
| **One big button per card**: only the next valid step (Gate in → Send to dock → Dock in → Start unload → Unload done → Gate out) | Fast at a busy gate; steps can't be skipped or done out of order |
| **Time = server time at the tap**, nothing typed | Removes guesswork and back-filled times |
| **Undo** within 2 min | Mis-taps are fixed without ops |
| **Late entry**: "Happened earlier?" lets staff pick a past time only with a reason; flagged `LATE_ENTRY` | Honest record; recording lag can be measured per facility and shift |
| **Find a truck** by truck number, order id or driver name | Staff identify the truck in front of them, not a booking id |
| **Unexpected truck** (no booking here today) → recorded as unbooked gate-in + escalation | Never turned away silently, never booked by the gate |
| **Wrong dock**: dock-in at a dock other than the assigned one needs a reason → escalation if it clashes with another booking | Keeps the dock timeline true |
| **Driver is notified** on Send to dock and Unload done | The driver learns from the gate, not by asking the chatbot |
| **Driver's reported times on the card**: "Driver: at gate 14:22 · at dock 14:51 · delivered 15:30" next to the staff times; alert if staff haven't recorded that step within 10 min; gap over 15 min flagged | Fair transparency: both sides' times are on record for detention and disputes; the stage still moves only from staff taps |
| **Tablet and phone friendly**, large buttons; works in the normal console login | One app; gate and dock staff use the device they have |
| **Every tap** writes `facility_events` (who, when, source `FACILITY_STAFF` or `OPS_MANUAL`) and updates `facility_checkins` | Full audit trail; the booking state moves only from these records |
| **Only people move a stage**: the sweeper never writes one, driver reports never do, and a delivery catch-up (ops only) records each missed step as a late entry with a reason | The official record stays with gate and dock staff or ops |

---

## 7. Two drivers, one window

### 7a. The race

```mermaid
sequenceDiagram
    autonumber
    actor A as Driver A
    actor B as Driver B
    participant AG as Chatbot
    participant CAP as Capacity service
    participant DB as PostgreSQL
    participant SW as Sweeper
    actor OPS as Ops team

    A->>AG: "Anything after 18:00?"
    AG->>CAP: search_window_options
    CAP->>DB: plain read, no lock
    CAP-->>AG: 18:00–19:00 (1 slot left), 19:00–20:00
    AG-->>A: "Two windows fit. Nothing reserved yet."
    B->>AG: "Anything after 18:00?"
    AG-->>B: "Two windows fit. Nothing reserved yet."

    par Both pick within seconds
        A->>AG: "Take 18:00"
        AG->>CAP: hold_window(A, idem key)
    and
        B->>AG: "Take it"
        AG->>CAP: hold_window(B, idem key)
    end

    Note over CAP,DB: One transaction per hold<br/>re-check · lock slot SKIP LOCKED · insert claim<br/>unique index: one active claim per slot
    CAP->>DB: A locks slot, inserts claim C1
    DB-->>CAP: COMMIT
    CAP->>DB: B finds no free slot
    DB-->>CAP: ROLLBACK
    AG-->>A: "Held 10 min from this reply (max 15). Not confirmed yet. Send to ops?"
    AG-->>B: "Just taken. 19:00 is open, or join the waiting list."
    B->>AG: "Waiting list"

    alt A requests
        A->>AG: "Yes"
        AG->>CAP: request_booking(C1)
        CAP-->>OPS: approval queue
        OPS->>CAP: assign dock D4, confirm
        CAP-->>A: "Confirmed: Dock D4, 18:00. Gate by 17:50."
    else A's hold expires
        SW->>CAP: C1 expired
        CAP-->>B: "18:00 is free. Accept within 3 min?"
    end
```

### 7b. Why it cannot double-book

```mermaid
flowchart LR
    G1["Reading is not reserving<br/>only an explicit pick writes"]:::code --> GOAL
    G2["One transaction per claim<br/>re-check + lock slot"]:::code --> GOAL
    G3[("Partial unique index<br/>one active claim per slot")]:::data --> GOAL
    G4["Idempotency key<br/>retries return same result"]:::code --> GOAL
    G5["Ops changes use<br/>the same locked path"]:::human --> GOAL
    G6["Integrity test<br/>N parallel holds = 1 HELD"]:::code --> GOAL
    G7["Driver daily cap<br/>checked under a driver lock,<br/>inside the same transaction"]:::code --> GOAL
    GOAL(("No double<br/>booking")):::data

    classDef code fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef data fill:#dcfce7,stroke:#16a34a,color:#111827
    classDef human fill:#fef3c7,stroke:#d97706,color:#111827
```

### 7c. Lock order inside one claim

Every claim, hold, move or cancel takes its locks in this order, so two paths can never wait on each other in a loop.

```mermaid
flowchart TB
    L1["1 Idempotency key lock<br/>same key, same answer"]:::code --> L2
    L2[("2 Shipment row<br/>FOR UPDATE")]:::data --> L3
    L3[("3 Booking rows<br/>moves only: reassign, cancel, swap")]:::data --> L4
    L4["4 Driver lock<br/>daily slot cap, one per driver"]:::code --> L5
    L5[("5 Slot rows<br/>ascending start, then slot id")]:::data --> L6
    L6["Check again · insert or move the claim<br/>audit + outbox in the same transaction"]:::code --> L7
    L7(("COMMIT, or ROLLBACK<br/>nothing half-written")):::data

    classDef code fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef data fill:#dcfce7,stroke:#16a34a,color:#111827
```

---

## 8. Breakdown: rebook or cancel

### 8a. The conversation

```mermaid
sequenceDiagram
    autonumber
    actor D as Driver
    participant AG as Chatbot
    participant CAP as Capacity service
    participant WL as Waiting list
    actor OPS as Ops team

    D->>AG: "Engine trouble. Can't make 14:00. Cancel it."
    AG->>CAP: get_booking_status
    CAP-->>AG: CONFIRMED, D2, 14:00
    AG-->>D: "Find a new window and keep 14:00 until it's confirmed, or cancel only?"

    alt Rebook (default)
        D->>AG: "Fixed, 2 h late. Find something."
        AG->>CAP: search · hold · request 16:00
        CAP-->>OPS: approval queue
        OPS->>CAP: confirm 16:00
        Note over CAP: one transaction<br/>new CONFIRMED + old CANCELLED (REBOOK_SWAP)
        CAP->>WL: 14:00 freed
        CAP-->>D: "Confirmed 16:00, Dock D4. 14:00 released."
    else Cancel only
        D->>AG: "Just cancel."
        AG->>CAP: prepare_cancel
        AG-->>D: "Frees 14:00, can't be undone. Reply YES."
        D->>AG: "YES"
        AG->>CAP: cancel_booking(confirmation id)
        CAP->>WL: 14:00 freed
        CAP-->>OPS: escalation, load without slot
        AG-->>D: "Cancelled. Ops will replan and message you."
    else No reply
        AG-->>D: "No change. 14:00 still booked."
    end
```

### 8b. Cancellation rules

```mermaid
flowchart TD
    Q["Driver wants to cancel"]:::human --> S{"Booking state?"}:::code
    S -- "held" --> H["release_hold<br/>immediate"]:::code
    S -- "requested" --> RQ["Confirm prompt → YES<br/>withdraw request"]:::code
    S -- "confirmed,<br/>before slot start" --> CF{"Swap or<br/>cancel only?"}:::code
    S -- "after slot start<br/>or at dock" --> ES["Escalate to ops<br/>penalty / detention"]:::alert
    CF -- "swap (default)" --> SW["Keep old slot until<br/>new one is confirmed"]:::code
    CF -- "cancel only" --> CP["prepare_cancel →<br/>YES within 5 min"]:::code
    CP -- "YES" --> FR["Slot freed → waiting list<br/>load without slot → escalation"]:::alert
    CP -- "no reply" --> NC["No change"]:::code

    classDef code fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef human fill:#fef3c7,stroke:#d97706,color:#111827
    classDef alert fill:#fee2e2,stroke:#dc2626,color:#111827
```

---

## 9. Ops priority reschedule

### 9a. The flow

```mermaid
sequenceDiagram
    autonumber
    actor P as Driver P (CRITICAL)
    participant AG as Chatbot
    participant CAP as Capacity service
    participant SCH as Scheduling tool
    actor OPS as Ops team
    actor N as Driver N (NORMAL)

    P->>AG: "Delayed. Can reach Jaipur DC by 18:00."
    AG->>CAP: search_window_options
    CAP-->>AG: NO_FEASIBLE_WINDOW
    AG->>CAP: escalate_to_ops
    AG-->>P: "Passed to ops to make room. I'll update you."
    OPS->>SCH: propose_priority_moves
    SCH-->>OPS: ranked candidates (SHP-N first)
    OPS->>CAP: priority_reschedule(N → 19:00 D4, P → 18:00 D2)
    Note over CAP: one transaction<br/>lock both slots · re-check both trucks<br/>log PRIORITY_RESCHEDULE
    CAP-->>N: "Moved to 19:00, Dock D4, for an urgent delivery."
    CAP-->>P: "Confirmed: 18:00, Dock D2."
    opt N objects
        N->>AG: "I have a 21:00 pickup."
        AG->>CAP: escalate_to_ops
        AG-->>N: "Passed to ops. 19:00 stays confirmed."
    end
```

### 9b. Who can be moved

```mermaid
flowchart TD
    T["Priority load,<br/>no feasible window"]:::alert --> SC["Scheduling tool<br/>ranks candidates"]:::code
    SC --> F0{"Priority<br/>defaulted?"}:::code
    F0 -- yes --> X["Excluded"]:::alert
    F0 -- no --> F1{"Unloading?"}:::code
    F1 -- yes --> X
    F1 -- no --> F2{"Confirmed alternative<br/>slot exists?"}:::code
    F2 -- no --> X
    F2 -- yes --> F3{"Already moved<br/>today?"}:::code
    F3 -- yes --> X
    F3 -- no --> F4{"At gate, or under<br/>60 min to slot?"}:::code
    F4 -- yes --> WR["Only with a<br/>written reason"]:::human
    F4 -- no --> CA["Candidate"]:::code
    WR --> AP["Ops approves"]:::human
    CA --> AP
    AP --> TX["One transaction<br/>move + give slot + log"]:::code
    TX --> NT["Moved driver told<br/>new slot + reason"]:::code
    NT -- "objects" --> ESC["Escalation"]:::alert

    classDef code fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef human fill:#fef3c7,stroke:#d97706,color:#111827
    classDef alert fill:#fee2e2,stroke:#dc2626,color:#111827
```

---

## 10. Booking states

### 10a. State machine

```mermaid
stateDiagram-v2
    direction LR

    SHOWN: Shown, nothing reserved
    WAITLISTED: Waiting list
    OFFERED: Offered, time-boxed
    HELD: Held, 10 min, max 15 min
    REQUESTED: Requested (PENDING_CONFIRMATION)
    CONFIRMED: Confirmed by ops
    IN_PROGRESS: Unloading

    [*] --> CONFIRMED: ops books first slot for valid order
    [*] --> SHOWN: chatbot lists windows
    SHOWN --> HELD: driver picks, claim succeeds
    SHOWN --> SHOWN: taken, new options
    SHOWN --> WAITLISTED: joins waiting list
    WAITLISTED --> OFFERED: window frees
    OFFERED --> HELD: accepts in time
    OFFERED --> [*]: declined or expired
    HELD --> REQUESTED: driver requests
    HELD --> EXPIRED: TTL passes
    HELD --> RELEASED: driver lets go
    REQUESTED --> CONFIRMED: ops confirms + assigns dock
    REQUESTED --> REJECTED: ops rejects
    REQUESTED --> REQUESTED: overdue, escalated
    REQUESTED --> CANCELLED: driver withdraws after YES
    CONFIRMED --> CONFIRMED: ops modifies (same path as reassign), reroutes or reschedules
    CONFIRMED --> IN_PROGRESS: gate-in + dock-in
    CONFIRMED --> CANCELLED: swap, cancel after YES, ops cancel with reason, or order cancelled
    CONFIRMED --> NO_SHOW: grace passes
    IN_PROGRESS --> COMPLETED: unload finished
    REJECTED --> SHOWN: reason + new options
    EXPIRED --> [*]
    RELEASED --> [*]
    CANCELLED --> [*]
    NO_SHOW --> [*]
    COMPLETED --> [*]
```

### 10b. Where each state lives

Blue = uses dock capacity. Grey = does not.

```mermaid
flowchart LR
    SH["Shown"]:::free --> CS[("conversation state")]:::data
    WO["Waitlisted · Offered"]:::free --> WE[("waitlist_entries")]:::data
    HE["Held"]:::busy --> CC[("capacity_claims")]:::data
    RQ["Requested"]:::busy --> CC
    RQ --> AP[("appointments")]:::data
    CO["Confirmed"]:::busy --> AP
    IP["Unloading"]:::busy --> AP
    IP --> FC[("facility_checkins")]:::data
    EN["Expired · Released · Rejected<br/>Cancelled · No-show · Completed"]:::free --> HI[("history kept<br/>is_current = 0")]:::data

    classDef busy fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef free fill:#f3f4f6,stroke:#6b7280,color:#111827
    classDef data fill:#dcfce7,stroke:#16a34a,color:#111827
```

---

## 11. Proposed timers and limits (to confirm with the client)

```mermaid
flowchart LR
    subgraph TM["Timers"]
        T1["Hold<br/>10 min after driver is told<br/>max 15 min"]:::code
        T2["Ops confirmation<br/>escalate after 30 min"]:::code
        T3["Waiting-list offer<br/>3 min"]:::code
        T4["Cancel prompt<br/>5 min"]:::code
        T5["Pickup overdue<br/>planned + 30 min"]:::code
        T6["Arrive-by<br/>10 min before window"]:::code
        T7["Yard wait alert<br/>gate-in + 30 min"]:::code
        T8["Unload overrun alert<br/>expected + 15 min"]:::code
        T9["Gate-out missing<br/>unload end + 30 min"]:::code
        T10["Driver report not recorded<br/>by staff 10 min"]:::code
        T11["Driver vs staff time gap<br/>flag over 15 min"]:::code
        T12["No-show<br/>slot start + facility check-in grace<br/>(30 min in the supplied seed)"]:::code
        T13["Sweeper health<br/>a sweep finished in the last 3 min"]:::code
    end
    subgraph LM["Limits"]
        L1["Slot size 15 · 30 · 60 min per facility<br/>booking = consecutive slots that fit unload + 5 min<br/>max 8 slots per booking"]:::code
        L2["Options shown to the driver<br/>max 3 (ops suggestion list: up to 5)"]:::code
        L3["Driver cancel<br/>before slot start only"]:::code
        L4["Priority move<br/>at gate or within 60 min of slot<br/>only with written reason"]:::code
        L5["Moves per booking<br/>max 1 per day"]:::code
        L6["Pickup conflict<br/>times over 30 min apart"]:::code
        L7["Driver daily cap<br/>max 8 slots per driver per local day<br/>0 or none = off · not applied to priority moves"]:::code
        L8["Option ranking weights<br/>wait 1.0 per slot · idle 0.1 per slot<br/>misuse penalty: reefer 6 · heavy 8"]:::code
    end

    classDef code fill:#dbeafe,stroke:#2563eb,color:#111827
```

---

## 12. Customer order tracking

A third interface: the customer / consignee follows each order from creation to delivery. Read-only; it never changes anything.

### 12a. Journey milestones

```mermaid
flowchart LR
    J1["1 Order created<br/>planning import"]:::ext --> J2["2 Order confirmed<br/>order checks passed"]:::code
    J2 --> J3["3 Delivery window booked<br/>date · window · facility"]:::code
    J3 --> J4["4 Picked up<br/>departure time"]:::code
    J4 --> J5["5 On the way<br/>latest ETA · delay shown"]:::code
    J5 --> J6["6 Arrived at facility<br/>gate-in"]:::code
    J6 --> J7["7 Unloading started<br/>dock-in"]:::code
    J7 --> J8["8 Delivered<br/>unload finished"]:::data
    J2 -. "check failed" .-> H["On hold<br/>order being updated"]:::alert
    J5 -. "window changed<br/>new window + plain reason" .-> WC["Window changed<br/>listed in the journey"]:::code
    J3 -. "cancelled upstream" .-> X["Cancelled"]:::alert
    classDef ext fill:#f3f4f6,stroke:#6b7280,stroke-dasharray:4 3,color:#111827
    classDef llm fill:#ede9fe,stroke:#7c3aed,color:#111827
    classDef code fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef data fill:#dcfce7,stroke:#16a34a,color:#111827
    classDef human fill:#fef3c7,stroke:#d97706,color:#111827
    classDef alert fill:#fee2e2,stroke:#dc2626,color:#111827
```

### 12b. Where the journey comes from and who can see it

```mermaid
flowchart LR
    subgraph SRC["Existing records (read-only)"]
        A1[("shipments<br/>order_checks")]:::data
        A2[("appointments<br/>incl. history")]:::data
        A3[("pickup_events<br/>eta_updates")]:::data
        A4[("facility_events")]:::data
    end
    JB["Journey builder<br/>records → milestones<br/>customer wording only"]:::code
    A1 --> JB
    A2 --> JB
    A3 --> JB
    A4 --> JB
    TK[("order_tracking_ids<br/>hashed · one active per order")]:::data --> API
    CA[("customer_accounts<br/>customer_users<br/>next phase")]:::ext -.-> API
    JB --> API["API gateway<br/>one order per tracking id"]:::code
    API --> P["Customer tracking portal<br/>Track your order · Order journey<br/>My orders: next phase"]:::human
    C["Customer / consignee"]:::human --> P
    N["Notification<br/>with tracking id"]:::code --> P
    classDef ext fill:#f3f4f6,stroke:#6b7280,stroke-dasharray:4 3,color:#111827
    classDef llm fill:#ede9fe,stroke:#7c3aed,color:#111827
    classDef code fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef data fill:#dcfce7,stroke:#16a34a,color:#111827
    classDef human fill:#fef3c7,stroke:#d97706,color:#111827
    classDef alert fill:#fee2e2,stroke:#dc2626,color:#111827
```

### 12c. Shown vs never shown

```mermaid
flowchart LR
    subgraph SHOW["Shown to the customer"]
        direction TB
        Y1["Order id · route · facility"]:::code
        Y2["Each milestone:<br/>planned vs actual time"]:::code
        Y3["Confirmed delivery window only"]:::code
        Y4["Latest ETA · delayed flag"]:::code
        Y5["Window changes with a plain reason<br/>running late · rescheduled by facility<br/>facility changed · cancelled"]:::code
        Y6["Carrier name"]:::code
    end
    subgraph HIDE["Never shown"]
        direction TB
        Z1["Driver name, phone · truck number"]:::alert
        Z2["Held / requested windows<br/>until ops confirms"]:::alert
        Z3["Chat content · driver reports"]:::alert
        Z4["Priority level · whose load<br/>caused a reschedule"]:::alert
        Z5["Escalations · check failure reasons<br/>staff names · late-entry flags"]:::alert
        Z6["Other customers' orders"]:::alert
    end
    classDef ext fill:#f3f4f6,stroke:#6b7280,stroke-dasharray:4 3,color:#111827
    classDef llm fill:#ede9fe,stroke:#7c3aed,color:#111827
    classDef code fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef data fill:#dcfce7,stroke:#16a34a,color:#111827
    classDef human fill:#fef3c7,stroke:#d97706,color:#111827
    classDef alert fill:#fee2e2,stroke:#dc2626,color:#111827
```

### 12d. Screens (wireframe)

```text
Track your order (this phase)
┌────────────────────────────────────────────────┐
│ Tracking id  [ TRK-XXXX-XXXX ]     [ Track ]    │
└────────────────────────────────────────────────┘
  unknown, expired or revoked id → the same "not found" page

My orders (next phase)                             [ Search order id ]
┌──────────┬────────────────────────┬──────────────────┬──────────────────────────┐
│ Order    │ Route                  │ Delivery window  │ Status                   │
├──────────┼────────────────────────┼──────────────────┼──────────────────────────┤
│ SHP1009  │ Neemrana → Jaipur DC   │ 4 Aug 18:00–19:00│ On the way · ETA 17:40 ⚠ │
│ SHP1014  │ Gurugram → Jaipur DC   │ 4 Aug 15:00–16:00│ Arrived at facility      │
│ SHP1002  │ Manesar → Jaipur DC    │ 4 Aug 13:00–14:00│ Delivered 14:05          │
└──────────┴────────────────────────┴──────────────────┴──────────────────────────┘
                         click a row ▼
Order SHP1009 · Neemrana → Jaipur DC                 updated 14:31
  ● Order created              3 Aug 16:20
  ● Order confirmed            3 Aug 16:21
  ● Delivery window booked     4 Aug 16:00–17:00
  ● Picked up                  4 Aug 10:05   (planned 09:30)
  ● Delivery window changed    Running late → 18:00–19:00
  ◉ On the way                 expected 17:40
  ○ Arrived at facility
  ○ Unloading started
  ○ Delivered
```

| Rule | Why |
|---|---|
| **This phase:** the customer enters a **tracking id** (random, unguessable, stored hashed; exactly one per order, ever: no regenerate). **Next phase:** email + one-time code sign-in, one customer account with several users | No passwords to manage; no sign-in needed to follow one order |
| Every consignee message carries the **tracking id** of that one order; read-only; the id expires 7 days after delivery | One id opens one order; a wrong, old or expired id gets the same "not found" page |
| Each lookup is checked in the API (id hash, revoked and expiry checks) and rate-limited per client; in the next phase users see only their own customer's orders | No guessing, no leakage between orders |
| Only **confirmed** windows are shown; while a rebook is held or pending, the old confirmed window stays | The customer is never promised something ops hasn't confirmed |
| Read-only: no actions on the portal | Changes stay with planning, drivers and ops |
| Refreshes every 60 s and shows "updated hh:mm"; times in facility local time | Fresh enough without push infrastructure |

---

## 13. Cost and effectiveness tracing

Every order carries **one trace id (`shipment_id`)** through every component, from import to delivery. Each component records **spans** (what ran, how long, result) and **usage events** (units that cost money). Prices turn usage into cost per order, component, facility, customer and day.

### 13a. Components an order touches, stage by stage

```mermaid
flowchart LR
    subgraph ST1["1 · Order intake"]
        direction TB
        C1["Order import + checks"]:::code
        C2["Orders board<br/>invalid-order handling"]:::human
    end
    subgraph ST2["2 · Dock booking"]
        direction TB
        C3["Approval queue<br/>ops books first slot"]:::human
        C4["Capacity service<br/>scheduling tool"]:::code
    end
    subgraph ST3["3 · Pickup"]
        direction TB
        C5["Carrier feed · driver chat<br/>ops mark"]:::code
        C6["ETA service"]:::code
    end
    subgraph ST4["4 · In transit"]
        direction TB
        C7["Driver chat → LangGraph agent<br/>LLM calls · tools"]:::llm
        C8["Capacity · waiting list<br/>sweeper"]:::code
        C9["Escalations · takeover"]:::alert
    end
    subgraph ST5["5 · At facility"]
        direction TB
        C10["Gate and docks taps<br/>driver reports"]:::human
        C11["Facility alerts"]:::code
    end
    subgraph ST6["6 · Delivered"]
        direction TB
        C12["Notifications<br/>driver · customer"]:::code
        C13["Customer portal views"]:::human
    end
    ST1 --> ST2 --> ST3 --> ST4 --> ST5 --> ST6
    T[("One trace per order<br/>trace id = shipment_id<br/>spans + usage_events")]:::data
    ST6 -.-> T
    classDef ext fill:#f3f4f6,stroke:#6b7280,stroke-dasharray:4 3,color:#111827
    classDef llm fill:#ede9fe,stroke:#7c3aed,color:#111827
    classDef code fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef data fill:#dcfce7,stroke:#16a34a,color:#111827
    classDef human fill:#fef3c7,stroke:#d97706,color:#111827
    classDef alert fill:#fee2e2,stroke:#dc2626,color:#111827
```

| Stage | Components | Metered (cost) | Effectiveness signals |
|---|---|---|---|
| 1 · Order intake | Order import + checks, orders board | Import runs; ops minutes on invalid orders | Invalid-order rate; time from received to valid |
| 2 · Dock booking | Approval queue, capacity service, scheduling tool | Ops minutes per booking; capacity transactions | Time from valid to booked; valid-but-not-booked count |
| 3 · Pickup | Carrier feed, driver chat (`confirm_pickup`), ops mark, ETA service | LLM tokens for pickup chats; ops minutes on manual marks | Pickup overdue rate; source conflicts |
| 4 · In transit | Driver chat, orchestrator, LangGraph agent, tools, capacity, waiting list, sweeper, escalations, takeover | **LLM tokens** (by model); graph runs; tool calls; **ops minutes** on approvals, escalations and takeovers; notifications | Exceptions resolved without ops; escalation rate + reasons; time to confirm; guard blocks; rebooks; priority moves |
| 5 · At facility | Gate and docks screen, driver reports, facility alerts | Staff taps; LLM tokens for driver reports | On-time arrival vs confirmed window; yard wait (detention); unload overrun; driver-vs-staff gaps; late entries |
| 6 · Delivered | Notification service, customer portal | **SMS / email / push** per channel; portal page views | Notification failure rate; portal use |

### 13b. How usage becomes cost

```mermaid
flowchart LR
    subgraph EMIT["Every component"]
        direction TB
        E1["Spans<br/>component · operation<br/>duration · status"]:::code
        E2["Usage events<br/>unit · quantity"]:::code
    end
    G["LangGraph agent node<br/>token counts from<br/>each LLM response"]:::llm --> E2
    N["Notification service<br/>one per message sent"]:::code --> E2
    Q["Ops queues · takeover<br/>opened → resolved minutes"]:::human --> E2
    E1 --> TS[("Trace store<br/>OpenTelemetry")]:::data
    E2 --> UE[("usage_events")]:::data
    PB[("price_book<br/>versioned unit prices")]:::data --> RU
    INF["Monthly infra bill<br/>allocated per order"]:::ext --> RU
    UE --> RU["Cost roll-ups<br/>per order · component<br/>facility · customer · day"]:::code
    TS --> RU
    RU --> DSH["Cost and effectiveness<br/>ops console · ops leads"]:::human
    RU --> BA["Budget alerts<br/>daily LLM spend<br/>cost per order"]:::alert
    classDef ext fill:#f3f4f6,stroke:#6b7280,stroke-dasharray:4 3,color:#111827
    classDef llm fill:#ede9fe,stroke:#7c3aed,color:#111827
    classDef code fill:#dbeafe,stroke:#2563eb,color:#111827
    classDef data fill:#dcfce7,stroke:#16a34a,color:#111827
    classDef human fill:#fef3c7,stroke:#d97706,color:#111827
    classDef alert fill:#fee2e2,stroke:#dc2626,color:#111827
```

| Cost item | Unit | Captured where | Priced how |
|---|---|---|---|
| LLM | Input and output tokens per agent call, with model and provider | Agent node reads the token counts on each LLM response and writes a usage event tagged with `shipment_id` and `thread_id` | Price per million tokens per model, from `price_book` |
| Graph and tools | Graph runs, node steps, tool calls, guard blocks, retries | Spans from every graph node and tool | No direct price; used for effectiveness and to explain LLM cost |
| Notifications | Messages per channel (SMS, email, push), including failed | Notification service, one event per message | Unit price per channel |
| Ops time | Minutes from queue item opened to resolved; takeover duration | Approval and escalation queues, takeover switch | Optional loaded hourly rate; always shown in minutes |
| Gate and docks | Staff taps per order | Gate and docks screen | Counted, not priced |
| Infrastructure | Compute, database, storage, trace store | Monthly bill | Allocated per order (bill ÷ orders), shown separately as *allocated* |
| External APIs | Calls to any paid API (e.g. a routing or maps API if the ETA service uses one) | The calling component | Unit price per call |

### 13c. Effectiveness metrics

| Metric | Definition | Answers |
|---|---|---|
| Automation rate | Driver exceptions resolved without an escalation | Is the chatbot doing the work? |
| Escalation rate and reasons | Escalations per 100 orders, by trigger | Where humans are still needed |
| Ops minutes per order | Sum of ops time across queues and takeovers | The biggest cost after LLM, usually |
| Time to confirm | Booking request → ops confirmation; count over 30 min | Ops responsiveness |
| LLM cost per resolved exception | LLM cost ÷ exceptions resolved | Chatbot cost-efficiency; compare models |
| Guard block rate | tool_guard / output_guard blocks per 100 graph runs | Prompt or model quality |
| Double bookings · priority-policy violations | Must be 0 | Core safety |
| On-time arrival | Gate-in within the confirmed window | Outcome for the customer |
| Detention minutes | Yard wait beyond 30 min | Cost the brief warns about |
| Driver-vs-staff gaps · late entries | Per facility and shift | Recording discipline |
| Notification failure rate | Failed ÷ sent, by channel | Messages that never arrived |

### 13d. Cost and effectiveness screen (ops console, ops leads)

```text
Cost and effectiveness · all facilities ▾ · Today ▾              (illustrative numbers)
┌──────────────┬──────────────┬──────────────┬──────────────┬──────────────┬──────────┐
│ Cost / order │ LLM share    │ Ops min/order│ Automation   │ Escalations  │ On-time  │
│ ₹ 42         │ 38 %         │ 6.5          │ 71 %         │ 9 / 100      │ 88 %     │
└──────────────┴──────────────┴──────────────┴──────────────┴──────────────┴──────────┘
Cost by component                       Most expensive orders
 LLM (agent)      ██████████ 38 %        SHP1015  ₹ 310  no feasible window · 3 escalations
 Ops time         ████████   31 %        SHP1009  ₹ 190  priority reschedule
 Notifications    ████       16 %        SHP1019  ₹ 160  conflicting data
 Infra (alloc.)   ███        12 %        … click an order ▼
 Other            █           3 %
Order SHP1015 · trace
  09:10  Order import + checks     VALID                        —
  09:12  Approval queue            ops 4 min                    ₹ 20
  13:40  Driver chat · agent ×6    9.2k tokens · 11 tool calls  ₹ 38
  13:52  Escalation · no window    ops 18 min · takeover        ₹ 120
  14:05  Notifications             2 SMS · 3 push               ₹ 6
  …      Gate and docks            6 taps · gap 4 min           —
```

| Rule | Why |
|---|---|
| One trace id per order: `shipment_id`, passed to every component, graph run and notification | Everything about one order can be pulled together |
| Every block emits spans and usage events from the day it is built | Cost tracking is not retro-fitted at the end |
| Prices live in a versioned `price_book`, never in code | Price changes don't need a release; old orders keep the price that applied |
| Usage events are append-only and never hold message text or personal data | Safe to keep and analyse |
| Cost and effectiveness screen is for **ops leads only** | Cost data is not for every console user |
| Budget alerts: daily LLM spend over budget; an order whose cost is over its threshold | Runaway cost is caught the same day |
