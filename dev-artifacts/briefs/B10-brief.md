# B10 — Channel + orchestrator + driver app: build brief

Source of truth: `CLAUDE.md` (only the `agent` node calls the LLM; ops confirms; trace + meter; config not constants); dev plan §4 (B10 row), §7 (Phase 4 gate), §8 screens 6 (takeover), 7, 8; architecture-detailed View 1 (driver channel, API gateway). Builds on B9 graph (`thread_controls` takeover flag, `respond` / `forward_to_ops` outbox events), B8 tools, B7 auth / sessions / CSRF / console, B14 root spans.

**Done when (automated):** duplicate message processed once; two messages on one thread run in order; takeover → no LLM call and the message reaches ops; rate limit returns 429; a driver can sign in and chat end to end (fake LLM) against a DB, seeing replies and the booking card.

## Files
- `src/setuhaul/channel/intake.py`: `submit(engine, clock, *, driver_id, client_message_id, text) -> IntakeResult` — validates size, dedupes, stores, runs the turn, returns the reply.
- `src/setuhaul/channel/orchestrator.py`: thread resolution (driver → open thread → bound shipment; new thread if none; several open loads → leave `shipment_id` NULL so B9 asks "which load?").
- `src/setuhaul/auth/handover.py`: handover codes — generate (6 digits, shown once, stored hashed in `shipment_access_codes`; regenerate revokes the old code), verify (code + truck registration must match an active shipment's assigned truck), attempt limits and lockout per code and per client. No phone OTP, no `DevCodeSender` for drivers (customer OTP in `auth/otp.py` is owned by B13).
- `src/setuhaul/api/driver.py` + `web/driver_routes.py`, templates `driver_login.html` (handover code + truck number), `driver_chat.html`, `_chat_messages.html`, `_booking_card.html`, `_quick_actions.html`.
- Ops console: "Generate handover code" action on the shipment page (`ops/commands.py` + shipment template), same audit and `b10:` idempotency pattern as takeover.
- Takeover: ops commands `take_over_thread` / `release_thread` / `ops_send_message` in `ops/commands.py`; panel on the escalation screen (`escalations.html`).
- Migration (next free number, single head): `message_intake` (`intake_id` PK, **`message_id` unique** — the idempotency guard only, so a redelivered message is not processed twice; also `thread_id`, `driver_id`, `client_message_id`, `chat_message_id`, `status` RECEIVED/PROCESSING/DONE/FAILED, `reply_message_id`, times), `shipment_access_codes` (`code_id` PK, `shipment_id`, `code_hash`, `issued_at`, `revoked_at`, `expires_at` = delivery + grace, attempt counters), `portal_sessions` (subject_type DRIVER/CUSTOMER, subject_id, shipment_id for DRIVER, revoked_at — same pattern as `ops_sessions`). Supplied tables are unchanged. Supplied `chat_messages` / `chat_threads` keep their names and get **no unique index** (seed has duplicate messages); de-duplication lives only in `message_intake`.

## Tasks
1. Driver sign-in: driver enters **handover code + truck number** (registration). Both must match an active shipment's assigned truck; the code is valid until delivery (gate-out + `handover_code_grace_min`). On success: server-side session (`portal_sessions`) bound to that shipment, cookie + CSRF reused from B7. Ops generates the code on the ops console shipment page ("Generate handover code", shown once; regenerate revokes the old code). After sign-in the chat shows a quick-action menu (report delay, ask to reschedule, cancel, facility status, talk to ops); options come from code based on the booking's state, showing them reserves nothing, and nothing is confirmed until ops confirms.
2. Intake: dedupe on `message_id` (`message_intake` unique key) → a repeat returns the stored reply, no second graph run. B8 idempotency uses the same `message_id` (server-generated, globally unique, per handoff note).
3. One message at a time per thread: session-level `pg_advisory_lock(hashtext('thread:<id>'))` on a dedicated connection around the graph run (wait bounded by `thread_lock_wait_s`); messages processed in `intake_id` order. **No DB transaction held across the LLM call.**
4. Rate limit per driver: count `message_intake` rows in the last minute (`driver_msg_rate_per_min`, default 10) → 429 with a plain message. DB-based, so it works with several app tasks.
5. Takeover: ops toggles `thread_controls` (audit_log row, idempotent `b10:` key); while on, B9 forwards to ops; ops replies are `chat_messages` sender `OPERATIONS` and show in the driver chat. Release returns the thread to the bot.
6. Driver chat screen: booking card from DB (window, dock, status in words: "held, not confirmed", "sent to ops", "confirmed"), quick replies (YES; option buttons from the last shown options), HTMX poll (`driver_poll_seconds`, 10). Phone-width layout.
7. Tracing / metering: root span per intake with `thread_id` + `shipment_id`; `usage_events` unit `API_CALL` component `channel` (no text).

## Rules that apply
No booking logic in intake / orchestrator (it only routes to the graph). The driver sees only their own threads and shipment (ownership test). A reply never says confirmed unless the DB does (B9 guard; the card reads DB). Config: `driver_msg_rate_per_min`, `thread_lock_wait_s`, `handover_code_max_attempts` (5), `handover_code_lockout_window_min` (15), `handover_code_grace_min` (proposed; confirm with client), `driver_poll_seconds`, `max_driver_message_chars`.

## Tests
Duplicate `message_id` (redelivery) → one graph run (fake LLM call count = 1), same reply. Two concurrent messages on one thread → processed sequentially in order (fake LLM records order). Takeover on → fake LLM never called, `TAKEOVER_MESSAGE` outbox row, message visible to ops; release → bot answers again. Rate limit → 429. Handover sign-in: wrong code → refused; wrong truck → refused; code expired after delivery (gate-out + grace + 1 s) → refused; lockout after `handover_code_max_attempts` within the window → 429, then allowed after the window; regenerate → old code refused, new code accepted; revoked session → refused; driver session only sees its own shipment (other shipment's thread/data → 403). Driver A cannot read B's thread (403). UI smoke: sign-in → send → reply + card rendered. Span has `shipment_id`.

## Do NOT touch
B9 graph internals (only call its entry point), capacity, B8 tools, `SetuHaul_Data_Package/`.

## Token budget
Targeted: `pytest tests/test_channel*.py tests/test_driver_ui.py`. One full suite at block end. Review only intake / lock / auth files.
