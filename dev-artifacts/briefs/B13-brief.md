# B13 — Customer tracking portal (MINIMAL, tracking id): build brief

Source of truth: `CLAUDE.md` (customer portal read-only, scoped to the user's own customer, confirmed windows only, never driver / truck / priority / chat / escalations / other customers); dev plan §4 (B13 row), §8 screens 9–11; architecture-detailed View 7 (milestones, internal reason → customer wording, never-shown list); `carry-forward.md` (**portal code never reads `audit_log`**; official gate-in readers add `AND NOT is_unbooked`). Builds on B10 (driver sign-in and `portal_sessions` are untouched), B11 `link_for` hook, B14 root spans.

**Decision 2026-11-26:** customer access this phase is by **tracking id**, not email + one-time code. Email + OTP sign-in moves to the next development phase (see open-questions Q13).

**Done when (automated):** golden journey tests for every View 7 scenario; scope test (a valid id shows only its own order; wrong or sequential-looking ids 404 without revealing existence); never-shown test; rate-limit test; tracking-id expiry test; regenerate-revokes-old test.

## Minimal scope
| Stays | Cut / deferred (runbook "known limits" and next phase) |
|---|---|
| Journey builder + all golden scenarios (the core of the "Done when") | **Deferred:** customer email + one-time code sign-in, `auth/otp.py`, `DevCodeSender` for customers |
| 2 screens: "Track your order" (enter tracking id), "Order journey" (read-only) | **Deferred:** "My orders" list and its search box |
| Random tracking id per order (`TRK-XXXX-XXXX`), stored hashed, shown to the consignee in B11 messages | **Deferred:** CLI `add-customer-user`, `customer_accounts` sync, customer user admin screen |
| Scope + never-shown enforced in the read model; lookup rate limit; 60 s HTMX refresh | Real email / SMS delivery of tracking ids (dev sender only, B11 fake channel) |
| Ops view and regenerate of the tracking id on the shipment page | Portal usage analytics beyond the `portal_view` usage row |

## Tracking id
- Format `TRK-XXXX-XXXX`: 8 characters from a 32-symbol unambiguous alphabet, about 40 bits of randomness from a CSPRNG (`secrets`). Never derived from `shipment_id` or `order_reference` (both sequential / guessable).
- Stored only as a keyed hash (HMAC with a settings secret) in `order_tracking_ids`; lookup by hash. Plain id shown once to ops and in the consignee message.
- One **active** id per shipment (partial unique index on `shipment_id` where `revoked_at IS NULL`). Regenerate sets the old row's `revoked_at` and inserts a new one in the same transaction.
- Expiry: `tracking_link_expiry_days` after the shipment's delivery time (gate-out / unload end). Before delivery the id stays valid.

## Files
- Migration (next free number, `down_revision` = current head): `order_tracking_ids` (`id`, `shipment_id` FK, `id_hash`, `created_at`, `revoked_at`, `created_by` = ops user id). Supplied tables unchanged.
- `src/setuhaul/portal/tracking.py`: `generate_tracking_id()`, `hash_tracking_id(code)`, `issue(conn, shipment_id, actor, clock)`, `resolve(conn, code, clock) -> shipment_id | None` (expiry and revoked checked here).
- `src/setuhaul/portal/journey.py`: `build_journey(conn, shipment_id, now) -> Journey` (pure mapping over a read model: `shipments`, current `order_checks`, `appointments` CONFIRMED + `replaced_appointment_id` chain, agreed `pickup_events`, latest ETA from `eta/service.py`, `facility_events` with `AND NOT is_unbooked`). Wording table as a dict constant in one place (View 7).
- `src/setuhaul/portal/read.py`: `order_for_tracking(conn, shipment_id, now)` — returns the journey DTO with an explicit allow-list of fields. Scoped by the resolved shipment only.
- `src/setuhaul/portal/ratelimit.py`: per-client counter for lookups (config `tracking_lookup_rate_per_min`); reuses the login-attempts pattern from B7a.
- `web/portal_routes.py`, templates `portal_track.html` (enter id), `portal_journey.html` (one order).
- Ops: tracking-id panel on the shipment page (`web/ops/shipment.py` + template): show masked id, "Regenerate tracking id" (shown once; revokes old).

## Tasks
1. Tracking-id module + migration; ops panel to view (masked), regenerate (revokes old) through the ops-auth and CSRF path.
2. Journey builder with milestones 1–8, window-change rows with customer reason, cancelled, on hold; times in facility local time; "updated hh:mm".
3. Read API + 2 screens. Lookup: `POST /track` with the id → on a valid id, render the one journey read-only in the response (no shipment id in the URL, no redirect). Invalid, expired or revoked ids return the same 404 page. Each lookup counts against the rate limit before the hash lookup.
4. B11 hook: consignee messages include the tracking id (`link_for` returns the id text; signed link not used this phase).
5. Span per portal request with `shipment_id`; `usage_events` unit `portal_view` (no PII, no tracking id in usage).

## Rules that apply
Read-only (no POST except the tracking lookup); only CONFIRMED windows (a HELD / REQUESTED rebook leaves the old confirmed window shown); priority reschedule shown as "rescheduled by facility" only; never reads `audit_log`, `chat_*`, `escalations`, `driver_facility_reports`. Config: `tracking_link_expiry_days` (exists), `tracking_lookup_rate_per_min` (proposed 10, confirm with client), `portal_refresh_s` (60), `tracking_id_secret` (env). Tracking ids are never logged in plain text.

## Tests
Golden journeys (fixtures, FakeClock): normal, delayed, rebooked (held rebook not shown, then shown after ops confirm), moved for a priority load, rerouted, cancelled, on hold, no-show.
Scope: a valid id shows only its own order; wrong ids and sequential-looking ids (e.g. the neighbouring shipment's id pattern) return 404 with the same body as an unknown id (no existence leak); no route accepts a shipment id.
Never-shown: serialised responses / rendered HTML contain no driver name / phone, vehicle, priority, escalation, chat or staff fields (recursive key + value scan).
Rate limit: the (N+1)th lookup within the window from one client → 429.
Expiry: valid before delivery; valid up to delivery + `tracking_link_expiry_days` − 1 s; rejected after.
Regenerate: after regenerate the old id → 404, the new id works; only one active row per shipment.
Only CONFIRMED windows: HELD and REQUESTED appointments never appear.
UI smoke for the 2 screens.

## Do NOT touch
Capacity, B9 / B10 chat and driver sign-in code, `audit_log` readers, `SetuHaul_Data_Package/`.

## Token budget
Targeted `pytest tests/test_portal*.py`. One full suite at block end. Review only `portal/tracking.py`, `portal/read.py` and `portal/ratelimit.py` (scope / security).
