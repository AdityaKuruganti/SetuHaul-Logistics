# B1 — Data foundation: build brief

Source of truth: `CLAUDE.md`, `docs/architecture/setuhaul-dev-plan.md` §4 (B1 row) and §7 (Phase 0 gate), `docs/architecture/setuhaul-architecture-detailed.md` (Views 2, 3, 6, 8 and "Proposed defaults"), `SetuHaul_Data_Package/`.

**Done when (must pass as automated tests):**
1. Fresh DB + seed in **one command**.
2. Migrations go **up and down** on an empty DB (upgrade head → downgrade base → upgrade head).
3. Seed row counts **equal the SQLite snapshot** for every supplied table.
4. Constraint tests green: the DB **rejects a second active claim on a slot** (`capacity_claims`), plus the supplied `ux_active_appointment_per_slot` / `ux_current_active_appointment_per_shipment`.

## Stack (confirmed by the user)

Python 3.14 (`py -3.14`, Windows) · FastAPI (not needed in B1 beyond a dependency) · PostgreSQL 16 in **Docker Compose** · **SQLAlchemy 2.0 Core** (no ORM) + **psycopg 3** · **Alembic** · **pytest** · OpenTelemetry SDK · pydantic-settings. LangGraph/OpenRouter are later blocks: do not add LLM code in B1.

## Layout

```
pyproject.toml            # deps + pytest config; package installable with pip install -e .[dev]
docker-compose.yml        # postgres:16, host port 5433, db setuhaul + setuhaul_test (init script)
.env.example              # DATABASE_URL, TEST_DATABASE_URL, thresholds (no secrets committed)
alembic.ini, migrations/  # 0001 supplied schema, 0002 new tables
src/setuhaul/
  config.py               # Settings (pydantic-settings): DB URLs + every timer/threshold from
                          # "Proposed defaults" (hold_ttl_min=10, request_overdue_min=30,
                          # waitlist_offer_min=3, arrive_by_buffer_min=10, cancel_token_min=5,
                          # pickup_overdue_min=30, pickup_conflict_min=30, reschedule_notice_min=60,
                          # max_moves_per_booking_per_day=1, yard_wait_alert_min=30,
                          # unload_overrun_min=15, gate_out_missing_min=30,
                          # driver_report_unrecorded_min=10, driver_staff_gap_min=15,
                          # undo_window_min=2, tracking_link_expiry_days=7, max_options_shown=3)
  db.py                   # engine factory, transaction helper
  clock.py                # Clock protocol; SystemClock; FakeClock (set/advance), tz-aware
  tracing.py              # OpenTelemetry setup + span helper that always sets shipment_id
                          # (trace id) attribute; in-memory exporter usable in tests
  metering.py             # record_usage(conn, ...) -> usage_events; rejects free text / PII
  repositories/           # thin Core repos for the new tables (insert/get/list helpers only;
                          # no booking rules — those are B4)
  seed/loader.py          # SQLite snapshot -> PostgreSQL
  cli.py                  # `python -m setuhaul.cli reset-db` = drop+create DB, alembic upgrade
                          # head, seed. Also `migrate`, `seed`.
tests/                    # pytest; real PostgreSQL (TEST_DATABASE_URL); no mocks of the DB
```

## Migration 0001 — supplied schema, ported

Port every table, index and view from `SetuHaul_Data_Package/setuhaul_schema_and_seed.sql` **keeping table and column names**. Type mapping:
- ISO-8601 text timestamps (`+05:30`) → `timestamptz`. Time-of-day columns (`open_time`, `close_time`) → `time`. Inspect `facility_rules.effective_from/to` and other text dates in the actual data and pick `timestamptz` or `date` accordingly.
- 0/1 integer flags → `boolean` (drop the `IN (0,1)` checks; update partial indexes, e.g. `WHERE is_current`).
- Keep every other `CHECK` (status enums), FK, `UNIQUE`, both partial unique indexes, the other indexes, and the 4 views (`v_latest_eta`, `v_slot_availability`, `v_inbound_operational_state`, `v_current_facility_queue`) with equivalent PostgreSQL SQL.
- Downgrade drops everything 0001 created.

## Migration 0002 — new tables

Use `text` ids where the supplied tables do; new append-heavy tables may use `bigint generated always as identity`. All timestamps `timestamptz`. Every table that relates to an order carries `shipment_id` (the trace id). Enums as `CHECK (... IN (...))` like the supplied schema.

| Table | Key columns and constraints |
|---|---|
| `order_checks` | id; `shipment_id` FK; `checked_at`; `result` VALID/INVALID; `priority_defaulted` bool; `failures` jsonb (list of check codes + reason); `is_current` bool; partial unique: one current row per shipment |
| `pickup_events` | id; `shipment_id` FK; `source` CARRIER_FEED/DRIVER_CHAT/OPS_MANUAL; `reported_order_reference`; `departure_ts`; `recorded_by`; `recorded_at`; `idempotency_key` unique (nullable) |
| `facility_events` | id; `shipment_id` FK (nullable for an unexpected truck); `facility_id` FK; `event_type` GATE_IN/YARD_QUEUE/SEND_TO_DOCK/DOCK_IN/UNLOAD_START/UNLOAD_END/GATE_OUT; `dock_id` FK nullable; `event_ts`; `recorded_at`; `source` FACILITY_STAFF/OPS_MANUAL; `recorded_by` not null; `is_late_entry` bool + `late_reason` (CHECK: late entry ⇒ reason not null); `undone_at`, `undone_by` |
| `driver_facility_reports` | id; `shipment_id` FK; `driver_id` FK; `facility_id` FK; `report_type` GATE_IN/DOCK_IN/DELIVERED; `reported_ts` (driver's time); `received_at`; `reported_dock_code` nullable; `chat_message_id` nullable; `idempotency_key` unique. **No column or trigger here may touch stages.** |
| `customer_accounts` | `customer_account_id`; `customer_name` unique (matches `shipments.customer_name`); `active_flag`; `created_at` |
| `customer_users` | id; `customer_account_id` FK; `email` (unique on `lower(email)`); `display_name`; `active_flag`; `created_at`; `last_login_at` |
| `usage_events` | id; `occurred_at`; `shipment_id` nullable (trace id); `thread_id` nullable; `component`; `unit` (e.g. LLM_INPUT_TOKENS, LLM_OUTPUT_TOKENS, NOTIFICATION_MESSAGE, OPS_MINUTES, API_CALL); `quantity` numeric ≥ 0; `provider`, `model`, `channel` nullable; `attributes` jsonb. **Append-only**: trigger raises on UPDATE/DELETE |
| `price_book` | id; `unit`; `provider`, `model`, `channel` nullable; `unit_price` numeric ≥ 0; `per_quantity` numeric > 0; `currency`; `effective_from`; `effective_to` nullable; no overlapping effective ranges for the same (unit, provider, model, channel) — use an exclusion constraint (`btree_gist`) or equivalent. **Seed no prices** (prices never in code) |
| `capacity_claims` | `claim_id` (uuid or text); `shipment_id` FK; `slot_id` FK; `facility_id` FK; `window_start`, `window_end`; `status` HELD/REQUESTED/CONFIRMED/IN_PROGRESS/EXPIRED/RELEASED/REJECTED/CANCELLED/COMPLETED/NO_SHOW; `appointment_id` FK nullable; `idempotency_key` unique (nullable); `held_at`, `expires_at` (CHECK: HELD ⇒ expires_at not null), `requested_at`, `confirmed_at`, `ended_at`, `end_reason`; `created_by_type` DRIVER/OPS/SYSTEM; `created_by_ref`; `created_at`, `updated_at`. **`ux_active_claim_per_slot`**: unique (`slot_id`) WHERE status IN (HELD, REQUESTED, CONFIRMED, IN_PROGRESS). Also: at most one HELD/REQUESTED per shipment, at most one CONFIRMED/IN_PROGRESS per shipment (a rebook swap holds a new window while the old one stays CONFIRMED) |
| `waitlist_entries` | id; `shipment_id` FK; `facility_id` FK; `window_start`, `window_end`; `status` WAITING/OFFERED/ACCEPTED/DECLINED/EXPIRED/CANCELLED; `joined_at`; `offered_at`, `offer_expires_at`, `offered_slot_id` FK nullable; `idempotency_key` unique; partial unique: one WAITING/OFFERED entry per (shipment, facility, window_start) |
| `escalations` | `escalation_id`; `shipment_id`, `thread_id`, `driver_id` nullable FKs; `trigger_code` CHECK in E1..E11 (architecture §5: E1 invalid order, E2 new truck doesn't fit, E3 pickup overdue / order id mismatch / pickup conflict, E4 no feasible window incl. priority load, E5 safety / breakdown, E6 after 21:00, E7 conflicting data / failed message, E8 request pending > 30 min, E9 cancel leaves load without slot / cancel after slot start, E10 objection to a move / person requested, E11 unexpected truck / wrong dock); `trigger_detail` text code; `handoff` jsonb not null; `status` OPEN/IN_PROGRESS/RESOLVED; `opened_at`, `assigned_to`, `resolved_at`, `resolution`; `dedupe_key` unique nullable |
| `outbox` | id; `event_type`; `aggregate_type`, `aggregate_id`; `shipment_id` (trace); `payload` jsonb; `created_at`; `available_at`; `status` PENDING/DELIVERED/FAILED/DEAD; `attempts` int; `last_error`; `delivered_at`; `dedupe_key` unique nullable; index on (status, available_at) |
| `audit_log` | id; `occurred_at`; `actor_type` DRIVER/OPS/STAFF/SYSTEM/AGENT; `actor_ref`; `action`; `entity_type`, `entity_id`; `shipment_id`; `reason`; `before`, `after` jsonb. **Append-only** trigger |

Downgrade drops everything 0002 created (and only that).

## Seed loader

- Read `SetuHaul_Data_Package/setuhaul_freight_operations.db` with stdlib `sqlite3` (read-only URI `mode=ro`). Insert every supplied table in FK order, converting types as above. Never modify the SQLite file.
- Idempotent: re-running on a seeded DB must not duplicate rows (truncate-and-load or `ON CONFLICT DO NOTHING`).
- Derived rows (document them in the loader):
  - `customer_accounts`: one per distinct `shipments.customer_name`. No `customer_users` (the data has no customer emails).
  - `capacity_claims`: one per appointment whose status is PENDING_CONFIRMATION/CONFIRMED/IN_PROGRESS (→ REQUESTED/CONFIRMED/IN_PROGRESS), so claim occupancy matches the seeded bookings. If the seed makes any claim constraint fail, stop and report it — don't weaken the constraint.
- Supplied-table counts after seeding must equal SQLite counts exactly (expected: carriers 4, drivers 15, vehicle_types 5, vehicles 15, facilities 2, docks 9, facility_contacts 5, facility_rules 6, shipments 21, eta_updates 12, appointment_slots 106, appointments 20, dock_status_events 3, facility_checkins 5, chat_threads 12, chat_messages 20, driver_exceptions 10, operational_messages 5 — assert against SQLite at test time, not hard-coded).

## Clock, tracing, metering

- Every module that needs "now" takes a `Clock`; nothing in `src/` calls `datetime.now()` directly except `SystemClock`.
- `tracing.start_span(name, shipment_id=..., **attrs)` context manager; `shipment_id` attribute always present (None allowed only for non-order work and then explicitly `"none"`). Configurable exporter; tests use the in-memory exporter.
- `metering.record_usage(conn, clock, *, component, unit, quantity, shipment_id=None, thread_id=None, provider=None, model=None, channel=None, attributes=None)`: writes one `usage_events` row in the caller's transaction. `attributes` keys must be in an allow-list (e.g. `graph_run_id`, `node`, `tool`, `status`, `retry`); reject other keys and any string value longer than 64 chars → no message text or personal data.
- `pricing.price_for(conn, unit, at, provider=None, model=None, channel=None)` returns the row effective at `at` (or None).

## Tests (pytest, real PostgreSQL)

- `test_migrations.py`: empty DB → upgrade head → downgrade base (no tables/views/functions left) → upgrade head.
- `test_seed.py`: counts equal SQLite for every supplied table; spot-check type conversion (a timestamptz value equals the SQLite +05:30 value; booleans); loader idempotent; views return rows.
- `test_constraints.py`: second active claim on a slot rejected (`UniqueViolation`); after the first is EXPIRED/RELEASED a new HELD claim on that slot is accepted; HELD without `expires_at` rejected; second HELD for the same shipment rejected; supplied appointment partial indexes still enforced; `usage_events` and `audit_log` UPDATE/DELETE rejected; late `facility_events` entry without reason rejected; overlapping `price_book` ranges rejected.
- `test_clock.py`, `test_metering.py` (attribute allow-list, long strings rejected, row written with shipment_id), `test_pricing.py` (price change applies only from its effective date), `test_tracing.py` (span carries shipment_id).
- `test_one_command.py` (or equivalent): `reset-db` against the test DB produces a migrated, seeded DB.
- Test fixtures: create the test DB schema once per session via Alembic; isolate each test (transaction rollback or truncate).

## Out of scope for B1

Booking rules, feasibility, holds logic, API endpoints, LLM, UI. Repositories are plain data access.
