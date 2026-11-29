# B11 — Notifications (MINIMAL): build brief

Source of truth: `CLAUDE.md` (ops confirms — nothing "confirmed" before ops; trace + meter, no text in usage); dev plan §4 (B11 row), §7 (Phase 4 gate: every notification delivered once); architecture-detailed View 1 (notification service, "FAILED ≠ confirmed"), View 8 (notification metering); `carry-forward.md` B6 (`BOOKING_RELEASED_FOR_MOVE` internal; fan out only `BOOKING_MOVED` / `BOOKING_CONFIRMED`). Builds on the `outbox` table (B1) and every `write_outbox` caller, B10 driver chat, sweeper runner (B5).

**Done when (automated):** every outbox row reaches a terminal state exactly once (two relays in parallel); forced failure → retries with backoff → DEAD → escalation E7; driver events appear in the driver's chat.

## Minimal scope
| Stays | Cut (documented in runbook "known limits") |
|---|---|
| Outbox relay as a sweeper job, `FOR UPDATE SKIP LOCKED` batches | Real SMS / email / push providers (SES, SNS, FCM) |
| Channel interface + 2 channels: `driver_chat` (real: writes into the thread) and `consignee_email` (**fake** sender that records the message) | Per-user channel preferences, quiet hours, templates in a CMS |
| Routing table event_type → recipients; customer wording for consignee | Delivery receipts / read status from providers |
| Retries, DEAD → escalation, metering | Driver push notifications |

## Files
- `src/setuhaul/notify/relay.py` (`relay_once(engine, clock, settings) -> RelayReport`), `notify/routing.py` (event → recipients + message builder), `notify/channels.py` (`Channel` protocol, `DriverChatChannel`, `FakeEmailChannel`; a failure-injecting channel for tests).
- Register `outbox_relay` in `sweeper/runner.registry()`.
- Migration (next free number): `notifications` (`id`, `outbox_id` FK, `channel`, `recipient_ref`, `status` SENT/FAILED, `attempt`, `sent_at`, `error_code`; **unique (`outbox_id`, `channel`, `recipient_ref`)**).

## Tasks
1. Relay: lock a batch of PENDING rows with `available_at <= now`; per row send to each recipient not already SENT in `notifications`; all sent → `DELIVERED`; any failure → `attempts+1`, `available_at = now + backoff[attempts]` (`notify_backoff_s` [30, 120, 600]); `attempts >= notify_max_attempts` (4) → `DEAD` + `raise_escalation` E7 with the hand-off record (event type, shipment, channel; no message text).
2. Routing (driver): `BOOKING_CONFIRMED`, `BOOKING_MOVED` (new window only), `BOOKING_REQUESTED` ("sent to ops, not confirmed"), `WAITLIST_OFFER`, `WAITLIST_OFFER_LOST`, `CANCEL_PROMPT_EXPIRED`, `NO_SHOW`, `DRIVER_SEND_TO_DOCK`, `DRIVER_UNLOAD_DONE`, B9 `DRIVER_REPLY`, B10 ops messages. Consignee: `BOOKING_CONFIRMED`, `BOOKING_MOVED` ("rescheduled by facility"), `ORDER_CANCELLED`, unload end (delivered) — recipients are the active `customer_users` of the shipment's customer (none → nothing to send). Consignee messages carry the order's **tracking id** (`TRK-XXXX-XXXX`, issued by B13; hook `link_for(shipment_id)` returns the id text, or None until B13 has issued one). The consignee sees the id only in messages, never in the payload's other fields.
3. Internal event types (`BOOKING_RELEASED_FOR_MOVE`, `HOLD_CREATED`, `OPS_ALERT_*`, …; any type not in the routing table) are **not enqueued**: `write_outbox` skips them, so no outbox row exists for them. Only messages actually sent are queued. No new status value, no schema change.
4. Metering: one `usage_events` row per send attempt (failed included), unit `NOTIFICATION_MESSAGE`, `channel`, `shipment_id`; span per delivery under the relay root span.

## Rules that apply
Consignee messages never contain driver, truck, priority, escalation or another customer's data; held / requested windows are never sent to the consignee. Config: backoff list, max attempts, batch size.

## Tests
Exactly once: two `relay_once` in parallel threads over 50 rows → each (outbox, recipient) SENT once. Retry → DEAD → one E7 escalation (dedupe). Crash between send and status update → re-run does not resend (the `notifications` unique row). Routing table test per event type. Internal event types (`BOOKING_RELEASED_FOR_MOVE`, `HOLD_CREATED`, …) create no outbox row. Consignee payload never-shown fields test. Metering row per attempt with `shipment_id`, no text.

## Do NOT touch
`write_outbox` callers' payloads (read them as they are), capacity, B9.

## Token budget
Targeted `pytest tests/test_notify*.py`. One full suite at block end. No separate review unless the relay locking changes.
