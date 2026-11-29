# B2 — Orders + pickups: build brief

Source of truth: `CLAUDE.md`; dev plan §4 (B2 row); `docs/architecture/setuhaul-architecture-detailed.md` View 2 ("Order checks", "How a pickup is recorded", board columns), "Escalation triggers", design choices #12–#15; `docs/dev/open-questions.md` (Q3). Builds on B1 (`docs/dev/B1-brief.md`, `src/setuhaul/`, `migrations/`).

**Done when (automated tests):** every order check and pickup rule has a passing case. Specifically:
- Fixture feeds in → expected `order_checks` rows out: VALID, INVALID + reason, PRIORITY_DEFAULTED.
- Re-import of the same feed is idempotent (no new rows, no changed rows, no new escalations).
- Pickup: two sources agree → IN_TRANSIT (once); disagree → escalation, nothing overwritten.

## Scope

### 1. Feed contracts (upstream is not built; we define what we read)
- `PlanningOrder` (pydantic): `shipment_id`, `order_reference` (may be missing), `origin_name`, `origin_city`, `destination_facility_id`, `customer_name`, `product_category`, `load_weight_kg?`, `pallet_count?`, `required_dock_type?`, `temperature_control_required?`, `priority_code?`, `planned_departure_ts`, `original_eta_ts`, `expected_unload_min?`, `cancelled: bool = False`.
- `CarrierAssignment`: `shipment_id`, `carrier_id`, `driver_id`, `vehicle_id`, optional `departed_at` (carrier "departed" status → a `CARRIER_FEED` pickup event), optional `reported_order_reference`.
- Drivers / vehicles / carriers referenced by assignments must exist (the import may upsert them from an optional `drivers` / `vehicles` section of the carrier feed; keep it simple).
- Fixture feeds as JSON files under `tests/fixtures/feeds/`.

### 2. Migration 0003
See open question Q3: drop NOT NULL on `shipments.carrier_id`, `driver_id`, `vehicle_id`, `load_weight_kg`, `required_dock_type`, `temperature_control_required`, `expected_unload_min` (keep names, CHECKs, FKs; drop the `required_dock_type` DEFAULT so a missing value stays NULL, not ANY). `priority_code` stays NOT NULL (missing → NORMAL + flag).
New table `order_import_rejections` (id, `received_at`, `feed`, `shipment_id` text nullable no FK, `order_reference`, `reason` code, `payload` jsonb). Add `pickup_events.outcome` (ACCEPTED / CORROBORATED / CONFLICT / ORDER_MISMATCH) and `pickup_events.conflict_escalation_id` nullable. Downgrade reverses exactly (it may fail if NULLs exist — document that).

### 3. Order import (`src/setuhaul/orders/importer.py`)
- `import_planning(conn, clock, orders)` and `import_carrier(conn, clock, assignments)`; read-only towards upstream; **upsert** shipments by `shipment_id`. Each order in its own transaction (one bad row never blocks others). Upsert `customer_accounts` from `customer_name`.
- Missing `order_reference`, or an `order_reference` already owned by a different `shipment_id` → no shipment write; row in `order_import_rejections`; escalation **E1** (dedupe key by feed + shipment + reason).
- New order → `current_status = PLANNED`; driver + truck assigned → `ASSIGNED` (only from PLANNED). Never move a status backwards; never touch IN_TRANSIT or later from the import. `cancelled=True` → `CANCELLED` (releasing slots is B4; just record, audit, outbox `ORDER_CANCELLED`).
- After every write that changes checked data, run the checks (below). Idempotent: identical feed data → no update, no new check row, no audit row.
- `audit_log` + `outbox` written in the same transaction as the change (`ORDER_CREATED`, `ORDER_UPDATED`, `ORDER_CHECKED`, `ORDER_CANCELLED`). Spans via `tracing.start_span(..., shipment_id=...)`.

### 4. Order checks (`src/setuhaul/orders/checks.py`)
Pure function `evaluate_order(facts) -> CheckResult` + `run_checks(conn, clock, shipment_id)` that writes `order_checks` (new current row only when the result or failures change; previous `is_current = false`).
Hard checks (codes): `ORDER_ID_MISSING`, `ORDER_ID_DUPLICATE` (normally caught at import), `DESTINATION_UNKNOWN_OR_INACTIVE`, `LOAD_DETAILS_MISSING` (which fields), `DRIVER_MISSING_OR_INACTIVE` (`drivers.driver_status = ACTIVE`), `TRUCK_MISSING_INACTIVE_OR_UNFIT` (`vehicles.active_flag`, `capacity_kg ≥ load_weight_kg`, `refrigeration_capable` when `temperature_control_required`).
Soft: priority missing in the feed → store NORMAL, `priority_defaulted = true`, result still VALID if hard checks pass; ops alert = outbox `PRIORITY_DEFAULTED`. A later import with a priority value clears the flag (new check row). If planning sent a real priority earlier and a later import omits it, keep the last real value and leave the flag off (only a shipment that never had a real value is defaulted). Document this choice.
- INVALID → escalation **E1** (dedupe per shipment + failure set).
- Re-check when driver or truck changes. If the shipment has a current active appointment (PENDING_CONFIRMATION/CONFIRMED/IN_PROGRESS) and the new truck fails the checks → escalation **E2** (not E1). Do not touch the booking (B4 owns bookings).
- Seed: run checks for every seeded shipment (CLI `run-checks`, also called at the end of `reset-db`), and report the counts. Expected: all seeded orders VALID (verify, don't assume).

### 5. Escalation helper (`src/setuhaul/escalations.py`) — shared by later blocks
`raise_escalation(conn, clock, *, trigger_code, trigger_detail, shipment_id, handoff: dict, dedupe_key, driver_id=None, thread_id=None) -> escalation_id` — idempotent on `dedupe_key` (returns existing open one), writes `audit_log` + outbox `ESCALATION_RAISED` in the caller's transaction. Hand-off record schema (pydantic): `trigger_code`, `summary_code`, `facts` (dict of structured facts, no free text from drivers), `options_tried` (list), `created_at`.

### 6. Pickup tracking (`src/setuhaul/pickups/service.py`)
`record_pickup(conn, clock, *, shipment_id, source, departure_ts, reported_order_reference, recorded_by, idempotency_key)`; sources `CARRIER_FEED`, `DRIVER_CHAT`, `OPS_MANUAL`. Rules:
- Same `idempotency_key` → return the original result, no new row.
- `reported_order_reference` given and ≠ shipment's `order_reference` → store event with outcome `ORDER_MISMATCH`, escalation **E3**, nothing else changes.
- First accepted event and shipment in PLANNED/ASSIGNED → outcome ACCEPTED, set `actual_departure_ts`, `current_status = IN_TRANSIT`, audit + outbox `PICKUP_RECORDED`.
- A later event from a **different source** within `settings.pickup_conflict_min` (30) of the accepted departure → CORROBORATED, no change. Further away → CONFLICT, escalation **E3**, **nothing overwritten**.
- Same source again with a different time → CONFLICT too (no silent overwrite).
- Order checks must be VALID to accept a pickup? **No** — record it (the truck physically left) but if the order is INVALID raise E1 dedupe as usual. Document.
- Driver-chat ownership (driver owns shipment) is B8's job; this service takes `recorded_by`.
- Pickup overdue is B5 (sweeper) — out of scope.
- Row lock the shipment (`SELECT … FOR UPDATE`) inside the transaction so two simultaneous pickup reports can't both be ACCEPTED; add a test with 2 parallel calls.

## Tests (pytest, real PostgreSQL, FakeClock)
Table-driven: one fixture feed per check (pass + fail each), PRIORITY_DEFAULTED set and cleared, re-import idempotency (row counts + `updated_at` unchanged), duplicate/missing order id → rejection + E1, driver/truck change re-check (VALID→INVALID with E1; booked shipment → E2), pickup: single source accepted, two agree, two disagree, order mismatch, idempotency key replay, parallel pickups → exactly one ACCEPTED, audit/outbox rows written in the same transaction (rollback test), spans carry shipment_id. Seed check run: all seeded shipments get a current `order_checks` row.

## Out of scope
Booking/claims (B4), sweeper timers (B5), API endpoints / UI (B7), chat tools (B8), ETA recalculation (B3 computes ETA on read from `actual_departure_ts`).
