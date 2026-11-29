# B3 — Feasibility + ETA: build brief

Source of truth: `CLAUDE.md`; dev plan §4 (B3 row); `docs/architecture/setuhaul-architecture-detailed.md` (View 1 feasibility/ETA boxes, "Proposed defaults"); `SetuHaul_Data_Package/setuhaul_database_guide.md` §5–6; `docs/dev/open-questions.md` (Q1, Q2, Q4). Builds on B1.

**Done when (automated tests):** each rule has a pass and a fail case, table-driven, built from the real facilities, docks, trucks and shipments in the data package. **No DB writes** anywhere in B3.

## Shape
- `src/setuhaul/feasibility/facts.py` — frozen dataclasses (`ShipmentFacts`, `VehicleFacts`, `DockFacts`, `SlotFacts`, `FacilityFacts`, `RuleFacts`, `DockEventFacts`, `EtaUpdateFacts`) + **read-only** loaders from PostgreSQL (`load_facts(conn, shipment_id)`, `load_slots(conn, facility_id, start, end)`). Loaders never write.
- `src/setuhaul/feasibility/rules.py` — pure functions, one per rule, each returning reason codes. No I/O, no clock calls (time passed in).
- `src/setuhaul/feasibility/engine.py` — `check_slot(shipment, vehicle, facility, rules, dock, slot, dock_events, eta, now, settings) -> FeasibilityResult(feasible, needs_manual_approval, reasons: tuple[str,...], warnings: tuple[str,...])` and `evaluate_slots(...)` over many slots (deterministic order). This is what B4 (hold/request/confirm re-checks) and B6 (ranking) will call.
- `src/setuhaul/eta/service.py` — pure `estimate_eta(shipment, eta_updates, now, settings) -> EtaEstimate(point, earliest, latest, confidence, source)`.
- New settings go into `src/setuhaul/config.py` in a clearly marked "B3" section (re-read the file right before editing: another developer may be editing it in parallel).

## Rules (hard → `reasons`, soft → `needs_manual_approval` / `warnings`)

| Code | Kind | Rule (data source) |
|---|---|---|
| `WRONG_FACILITY` | hard | slot facility ≠ shipment destination |
| `DOCK_TYPE_MISMATCH` | hard | `required_dock_type` ≠ `ANY` and ≠ `docks.dock_type` |
| `REEFER_REQUIRED` | hard | `temperature_control_required` and not `supports_refrigerated` (covers RULE003 "reefer loads use D5" at Jaipur — D5 is its only reefer dock; check the rule is active) |
| `HEAVY_DOCK_REQUIRED` | hard | active rule `HEAVY_DOCK_REQUIRED_KG` at the facility and load > value, dock not HEAVY (RULE004, 25 000 kg) |
| `OVERWEIGHT_FOR_DOCK` | hard | `load_weight_kg > docks.max_vehicle_weight_kg` (Q4) |
| `TRUCK_UNFIT` | hard | vehicle inactive, capacity < load, or reefer load on a non-reefer truck |
| `DOCK_NOT_ACTIVE` | hard | `docks.dock_status ≠ ACTIVE` |
| `SLOT_NOT_OPEN` | hard | `slot_status ≠ OPEN` |
| `DOCK_EVENT_BLOCKS` | hard | a BREAKDOWN / MAINTENANCE / MANUAL_BLOCK / OUT-OF-SERVICE event overlaps the slot window (open-ended `event_end_ts` = still active); a later `REOPENED` event ends it |
| `CAPACITY_REDUCED` | warning | a CAPACITY_REDUCTION event overlaps |
| `OUTSIDE_OPERATING_HOURS` | hard | slot starts before `open_time` or at/after `close_time` (facility local time, `facilities.timezone`) |
| `UNLOAD_PAST_CLOSE` | hard | `slot_start + expected_unload_min > close_time` |
| `UNLOAD_EXCEEDS_SLOT` | warning (`START_WINDOW`) / hard (`WITHIN_SLOT`) | `expected_unload_min >` slot length — `settings.unload_fit_mode`, Q1 |
| `AFTER_LAST_NEW_START` | needs manual approval | active `LAST_NEW_START_TIME` rule and slot start **after** the value (21:00 start itself is allowed) — RULE005, escalation E6 later |
| `ETA_TOO_LATE` | hard | `eta.latest + settings.arrive_by_buffer_min > slot_start` |
| `SLOT_IN_PAST` | hard | `slot_start < now` |
| `ETA_LOW_CONFIDENCE` | warning | eta confidence LOW |

Rules are read from `facility_rules` by `rule_type`, honouring `active_flag` and `effective_from/to` against the slot date. Unknown rule types are ignored (logged), never crash.

## ETA service
- Latest `eta_updates` row (by `created_at`, tie `eta_update_id`, same as `v_latest_eta`) → point = `declared_eta_ts`, confidence and source from it.
- Else `actual_departure_ts` set → point = `original_eta_ts + (actual_departure_ts − planned_departure_ts)` (only shift later, never earlier than original? — shift both ways, document), confidence MEDIUM, source `DEPARTURE_ADJUSTED`.
- Else planned departure passed with no departure (`now > planned_departure_ts`) → point = `original_eta_ts + (now − planned_departure_ts)`, confidence LOW, source `NOT_DEPARTED`.
- Else `original_eta_ts`, HIGH, `ORIGINAL_PLAN`.
- Range: `earliest = point − w`, `latest = point + w`, `w = settings.eta_uncertainty_min_{high,medium,low}` (0 / 15 / 30, Q2). For an in-transit truck, `earliest ≥ now`.

## Tests
Table-driven per rule with real rows from the seeded test DB (or the SQLite snapshot) — e.g. SHP1010 reefer vs D5 (pass) / D1 (fail); SHP1011 / SHP1016 heavy vs D6 / D2; SHP1005 20 500 kg vs D1 (20 000, fail) / D2 (pass); DEVT001 D3 breakdown 09:15–13:00; DEVT002 D5 maintenance 18:00–22:00 (SHP1015 after its 18:30 ETA → no feasible reefer slot = data-guide "no feasible slot" case); DEVT003 capacity reduction warning; RULE005 21:00 vs a synthetic 21:30 start; Gurugram (no RULE004/005 rules) differs from Jaipur; closing time; unload past close; both `unload_fit_mode` values; ETA: SHP1006 two updates → 11:20 HIGH; SHP1013 LOW range; departure-adjusted; not-departed; plus an "all seeded current appointments" report test that lists which seeded bookings are infeasible today and asserts the expected data-guide cases (SHP1005's dock breakdown if its slot is on D3, SHP1015 reefer maintenance). Settings overrides via constructor, not env.

## Out of scope
Searching/holding/claims (B4), ranking (B6), any DB write, LLM.
