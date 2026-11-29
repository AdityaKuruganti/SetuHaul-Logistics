# B7 — Ops backend + console: build brief

Source of truth: `CLAUDE.md`; dev plan §4 (B7 row), §7 (Phase 2 gate: **ops-only MVP**), §8 (screens 1–6); `docs/architecture/setuhaul-architecture.md` §5 (queues, E1–E11), §6d–6g (board, gate / yard / dock tracking, console sections, Gate and docks screen + rules); `docs/architecture/setuhaul-architecture-detailed.md` View 2 (board columns, "How ops knows a truck reached the gate…", screen rules, sweeper alerts), "Ops work: approval vs escalation"; `dev-artifacts/handoff/carry-forward.md`. Builds on B1–B6.

Front-end stack (user's choice): **FastAPI + Jinja2 + HTMX**, server-rendered, tablet and phone friendly. Load htmx from a pinned CDN URL (cdnjs / unpkg, exact version) or vendor the file under `static/`.

**Done when (automated tests):** API contract tests; **routing test**: each trigger E1–E11 lands in the escalation queue with its hand-off record, and every booking request lands in the approval queue (not escalation); gate-in → AT_GATE, dock-in → IN_PROGRESS, unload end → COMPLETED; out-of-order step refused; late entry without reason refused; **a driver report never moves a stage**; driver and staff times shown side by side; UI smoke test. **Phase 2 gate:** ops can run a full day **without the chatbot**: import orders → book first slot → confirm → pickup → gate-in → dock-in → unload end → reschedule for a priority load, all through the console (HTTP), as one end-to-end test.

Split into two tasks, done in order.

---

## B7a — Backend (services, ops API, auth, queues)

### 1. Facility events service (`src/setuhaul/facility/service.py`)
`record_step(...)` with actor STAFF or OPS (user id), source `FACILITY_STAFF` / `OPS_MANUAL`, `idempotency_key`, one transaction:
- Steps in order: `GATE_IN` → `SEND_TO_DOCK` (dock) → `DOCK_IN` (dock) → `UNLOAD_START` → `UNLOAD_END` → `GATE_OUT` (`YARD_QUEUE` is recorded with gate-in: the truck is in the yard until sent to a dock). Only the **next valid step** is accepted; anything else → `OUT_OF_ORDER`, nothing written.
- Time = server clock at the tap. **Late entry**: a past time (≥ the previous step's time, ≤ now) only with a reason → `is_late_entry`, flagged `LATE_ENTRY`; without reason → refused (DB CHECK already exists).
- Writes `facility_events` (who, when, source) and upserts `facility_checkins` (current-state row: step timestamps, `actual_dock_id`, `queue_state`, `arrival_state` EARLY / ON_TIME / LATE vs the confirmed window, `queue_position` within the facility yard). Moves stages: gate-in → shipment `AT_GATE` (then `WAITING` in yard per the supplied enum), dock-in → `IN_DOCK` + claim/appointment `IN_PROGRESS` (B4 `start_unloading`), unload end → `COMPLETED` + claim `COMPLETED` (B4 `complete`), gate-out → visit closed. Claim transitions must run **in the same transaction** (use B4's connection-level functions).
- Outbox: `DRIVER_SEND_TO_DOCK` (dock code), `DRIVER_UNLOAD_DONE`, `FACILITY_STEP_RECORDED` (for the customer journey later).
- **Booked truck**: the shipment must have a CONFIRMED / IN_PROGRESS claim at this facility for today. Otherwise gate-in is an **unexpected truck**: record an unbooked gate-in (`facility_events` with `shipment_id` if identified, else null + identifying details in a structured field) and escalation **E11**; never create a booking.
- **Wrong dock**: dock-in at a dock other than the assigned / sent one needs a reason; if that dock has another active claim overlapping now → escalation **E11**. Record the actual dock.
- **Undo** within `undo_window_min` (2) of the tap, same user or ops, latest step only: set `undone_at/undone_by`, restore `facility_checkins` and the shipment stage, and reverse the claim transition (IN_PROGRESS → CONFIRMED, COMPLETED → IN_PROGRESS) through an explicit, audited `undo_*` transition in the capacity service, allowed only inside the undo window. After the window → `UNDO_WINDOW_PASSED`.
- `find_truck(query)` by truck registration, order id or driver name (facility-scoped).
- **Driver reports** (`driver_facility_reports`, written by B8 later) are read and shown beside staff times; nothing here lets them move a stage. Add a test that inserts driver reports and asserts no stage, claim or checkin changes.

### 2. Auth (`src/setuhaul/auth/`) — migration `0007`
`ops_users` (`user_id`, `username` unique, `display_name`, `role` OPS / OPS_LEAD / STAFF, `facility_id` nullable (staff's facility), `password_hash` (stdlib `hashlib.scrypt` with salt, or a vetted library), `active_flag`, `created_at`). Signed session cookie (itsdangerous or Starlette `SessionMiddleware` with a secret from settings / `.env`, never in code). CLI `create-user`. Role rules: STAFF → Gate and docks (+ read-only board) for their facility; OPS → all ops screens and commands; OPS_LEAD → OPS + cost screen (B14). CSRF protection on form posts (token in session + hidden field / HTMX header).

### 3. Ops command API (`src/setuhaul/api/ops.py`, FastAPI, JSON under `/api/ops/...`)
Thin layer over the services; no business rules in routes. Commands: book first slot (`book_initial`), confirm (optional target dock / facility), reject (reason), assign dock (`reassign_booking`), reroute, priority reschedule (B6) + `propose_priority_moves`, manual pickup mark (B2 `record_pickup` source `OPS_MANUAL`), facility steps / undo / late entry / unexpected truck, escalation actions (take → IN_PROGRESS with assignee, resolve with resolution code + note). Idempotency key from a request header (client-generated per form render). Every command: span with `shipment_id`; ops minutes metering (queue item opened → resolved) via `metering.record_usage` unit `OPS_MINUTES`. Typed error responses (map service result codes to 409 / 422 / 403).

### 4. Read models (`src/setuhaul/ops_views/`) — read-only queries
- **Orders and pickups board**: every order with check result (valid / invalid + reason / priority defaulted), driver and truck, planned vs actual pickup + source, latest ETA (B3) + source, booking status (claims), alerts (`ops_alerts` + computed "valid but not booked"), stage. Filters: facility, status, alert.
- **Approval queue**: valid orders without a booking (book first slot), REQUESTED claims (confirm / reject / assign dock / reroute) with B6 ranked alternatives, oldest first, overdue flag (B5).
- **Escalation queue**: OPEN / IN_PROGRESS escalations with the hand-off record, trigger, age.
- **Dock timeline**: per facility and day, per dock: slots with claim state (held / requested / confirmed / in progress / free / blocked), dock events, B6 facility schedule and priority proposals.
- **Gate and docks**: Expected (confirmed bookings due in the next 2 h with latest ETA and arrive-by), In yard (wait time), At dock (unload timer vs expected), Leaving, Closed today count; alerts banner; per card the next valid step, staff times, driver-reported times side by side, gap flag.

### Tests (B7a)
API contract tests for every command (happy path, refusal codes, auth: anonymous → 401, STAFF on ops command → 403); routing test E1–E11 (produce each trigger through its real producer where one exists — order checks, pickup conflict, sweeper overdue request, cancel E9, facility E11 — and directly via `raise_escalation` for triggers whose producer is B8; assert queue placement + hand-off present); facility step matrix (each step valid / out of order / late entry with and without reason / undo inside and after window / unexpected truck / wrong dock with clash); stage + claim transitions in one transaction (rollback test); driver report never moves a stage; **ops-only MVP end-to-end** over HTTP with FakeClock.

---

## B7b — Console UI (Jinja2 + HTMX)

Screens 1–6 (escalation takeover button is B10; show the queue + decide only): **Sign-in**, **Orders and pickups board**, **Approval and booking queue**, **Dock timeline**, **Gate and docks**, **Escalation queue**. Server-rendered templates calling the B7a read models and commands (HTMX partial swaps for actions; forms post to HTML routes that call the same services as the JSON API — no logic duplicated in templates). Gate and docks per the wireframe in architecture §6g: four columns, one big next-step button per card, alerts banner, search, unexpected-truck button, card detail with history, undo, late entry form with reason; tablet / phone layout (CSS grid collapsing to one column, large tap targets). Times in facility local time. Refresh via HTMX polling (interval from settings). No priority or internal reasons leak into the customer side (not relevant here, but never put driver free text in HTML without escaping — Jinja autoescape on).

### Tests (B7b)
UI smoke tests with FastAPI `TestClient`: sign-in flow; each screen renders for each allowed role (and 403 / redirect for disallowed); each primary action posts and returns the expected partial; Gate and docks shows the right single button per card state and driver times next to staff times; CSRF rejection; autoescape of hostile strings.

## Out of scope
Chat takeover and driver app (B10), notifications delivery (B11), customer portal (B13), cost screen (B14).

---

## Request tracing hook (user priority, 2026-11-26 — needed by B14's Trace explorer)
B7a adds a FastAPI middleware that opens a **root span per HTTP request** (HTMX partials included; `/healthz` and `/readyz` excluded). It reuses `tracing.start_span`. Each root span carries:
- a request id (incoming `X-Request-ID` if well-formed, else generated), returned as a response header;
- the route template (not the raw path);
- the method, status code, latency and actor role;
- `shipment_id` once known.

Service calls nest as child spans. B14 adds the store and the screens on top. Test: one request produces a root span with these attributes, children are parented to it, and the response carries `X-Request-ID`.
