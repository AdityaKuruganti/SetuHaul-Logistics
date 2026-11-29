# Handoff: read this first in a new session

Rewritten 2026-11-27 (evening). Deadline: all development + AWS deployment by **EOD 2026-11-27**.
Instruction for the new session: "Read docs/dev/handoff.md and continue." Also read `CLAUDE.md`, `docs/dev/carry-forward.md`, `docs/dev/open-questions.md` (Q1–Q14).

## How to work (the user's rules)
- **Roles.** Opus plans only (spawn an Opus agent at medium effort when planning is needed). Sonnet `dev-worker` builds, `dev-fixer` does small fixes, a Sonnet general-purpose agent reviews read-only, Haiku `doc-writer` writes docs. Set `model` explicitly on every agent. Agents do not carry over between sessions.
- **Token budget.** Finish running agents before spawning new ones. Up to 4 in parallel only for independent work on separate files, each with its own test DB and a single migration head. Targeted tests while working; one full suite per block. Review only risky code. Keep reports under about 300 words. One Haiku docs pass at the end.
- **No git.** Never modify `SetuHaul_Data_Package/`. Deleting files is irreversible: ask first.
- **Test DBs.** Every agent uses its own `TEST_DATABASE_URL` DB name ending `_test`, never one already in use by a running pytest. Names used so far (pick new ones): b16a/b/c/d/int/sec, b4m, b17code, b9eval, b18trk, b19one, b20sug, b21ui, b22mod. The full suite must run alone (`test_one_command.py` resets the dev DB).
- **Migrations.** Next free number, `down_revision` = current `alembic heads`, verify a single head. **Head now: 0016** (0015 viewable_secrets, 0016 one_tracking_id).
- **Secrets.** `.env` is gitignored; never print the OpenRouter key; agents must not edit `.env` (it keeps `LLM_PROVIDER=fake`; the live stack overrides it, see below).
- **The permission system sometimes denies actions** (Playwright install earlier, a stack restart, a 4th eval run). Do not route around a denial: ask the user.

## Live local Docker stack (the user is testing it by hand)
- Compose project `setuhaulstack`, own DB container `setuhaulstack-db` on host port **5434** (the dev container `setuhaul-postgres` on 5433 is for tests; it crashed a few times under parallel load, restart it if down).
- Always use these env vars and both files, or the DeepSeek override is lost:
  `COMPOSE_PROJECT_NAME=setuhaulstack POSTGRES_CONTAINER_NAME=setuhaulstack-db POSTGRES_PORT=5434 LLM_PROVIDER=openrouter`, then `docker compose -f docker-compose.yml -f docker-compose.llm.yml up -d --build api web sweeper`.
- `docker-compose.llm.yml` sets `LLM_MODEL_ID=deepseek/deepseek-v4.1-flash-1017` and `BUDGET_DAILY_LLM=1` (an alert only, not a hard cap).
- The `web` image bakes `frontend/`: **rebuild web after any frontend edit**. Caddy now sends `Cache-Control: no-cache` for everything under `/app/` (users who still see old UI need one hard refresh).
- The `migrate` service runs migrate, seed and `generate-slots` (7 days from today, repeatable). `seed/loader.py load_capacity_claims` now skips appointments that already own claims (regression test in `tests/test_seed.py`).
- URLs (port 8000): ops `/app/login`, driver chat `/driver/`, customer `/app/track/`, traces/costs `/app/traces/`, Swagger `/api/docs`, direct api `:8001`. Dev logins: `ops1` / `OpsDev#2026pw` (OPS), `lead1` / `LeadDev#2026pw` (OPS_LEAD).
- Test data the user created in the live DB: planning order **SHP2001** (ORD-261128-001), carrier import gave it driver DRV016, truck `RJ14TS5016` (VEH016); it is **booked** (D1, 28 Nov 11:15–12:15, 4 slots). SHP2002 was NOT imported. Seed shipments SHP1002–SHP1004 etc. exist (trucks RJ14GT4104 for SHP1004).
- Ops API auth for manual calls: login sets the `setuhaul_session` cookie; send `X-CSRF-Token` (value from the login response) on POSTs; ops commands may need an `Idempotency-Key` header; or use `Authorization: Bearer <session cookie value>` (no CSRF). Details: `contracts/README.md`.

## LLM / spend
- OpenRouter key has funds (limit 10 USD). User cap for the whole testing phase: about **1 USD**. Usage was **5.00111** before DeepSeek work, **5.0869** after the eval runs (about 0.086 spent). Hard ceiling to respect: **6.0011**. Check with `curl -H "Authorization: Bearer $KEY" https://openrouter.ai/api/v1/key` (field `usage`; never print the key). Optional: the user can set the key limit to 6.00 in the OpenRouter dashboard for a hard stop.
- Real-model evals (`tests/evals/test_scenarios.py`, env overrides on the command line): DeepSeek V4.1 Flash 1017 reached 8/9 after fixes (escalate_to_ops tool description + 3 wrong eval checks fixed); no clean 9/9 in one run yet; one more full run (about 3 cents) was offered and not approved/run. 429/outage count as skips.
- Driver chat uses OpenRouter live on the stack, so chat text leaves the machine (user accepted).

## Block status
| Block | Status |
|---|---|
| B1–B15 (data, orders, feasibility, capacity, runs, timers/waitlist, priority reschedule, ops backend + console, agent tools, LangGraph, driver intake, outbox relay, e2e/spike, portal, tracing/cost, deploy files) | Done, reviewed, see `progress.md` |
| B16 API split: `api` service + static `frontend/` (ops, track, traces) under `/app/*`, Caddy `web`, Gradio `driver_app/` under `/driver/*` | Built and running in Docker. Security review done, all 7 fixes confirmed in code. Contract `contracts/openapi-v1.json` fully typed. Browser tests: 80 passed (ops screens, traces/costs, static security) |
| Slots | `slot_minutes_default=15`; `max_run_slots=8` (reason `RUN_EXCEEDS_MAX_SLOTS`, enforced in `check_run`); ops console shows `HH:MM–HH:MM · N slots (N×15 min)` on board, approvals, shipment, timeline |
| Handover code + tracking id (0015, 0016) | Encrypted (Fernet, `secret_box_key` or derived from session secret) so ops can view them again. **Tracking id: exactly one per shipment, no regenerate** (409 `ALREADY_ISSUED`, unique index). **Handover code:** Generate only while none exists; Regenerate needs a reason, revokes old code + driver sessions. Generate buttons are removed once a value exists. Tracking id visible on the Board row and shipment page; customer result page echoes "Tracking ID · Order" |
| Suggest best slot + manual slots | `GET /ops/shipments/{id}/slot-suggestions`, `.../slot-picker`; `book_initial` takes `slot_count`; button on shipment page and approvals book-first cards (only when no booking); reserves nothing; Book click = ops confirmation |
| Modify / Cancel booking (ops) | Modify via reassign (`assign-dock` + `slot_count`), atomic swap; Cancel `POST /bookings/{id}/cancel` with required reason, refused once unloading/completed; no outbox row, driver is not messaged on ops cancel |
| Sweeper | Healthy (healthcheck now uses a heartbeat file) |

## Pending, in order
1. **User test round** on the live stack. Fix what they report. Open point: they saw the "Suggest best slot" button as plain dark; the fix is `button.primary` in `frontend/shared/base.css` (verified served). Likely a stale browser cache; they must open a shipment WITHOUT a booking to see the button (SHP2001 is booked, so it shows Modify/Cancel). If still dark after a hard refresh, ask for a screenshot with the address bar.
2. **Full suite once, alone** (no other worker): `TEST_DATABASE_URL=postgresql+psycopg://setuhaul:setuhaul@localhost:5433/setuhaul_full_test .venv/Scripts/python -m pytest -q -p no:cacheprovider -m "not integrity_gate"` (about 10 min; last full run 1186 passed, 9 skipped, long before B16 hardening and this session's changes). Anything failing: investigate, do not assume flaky. Then `INTEGRITY_TEST_REPETITIONS=100 pytest -m integrity_gate` (last 100×: 304 passed; only 20× runs since). Also run `tests/frontend/test_security_proxy.py` against the full compose stack (never run) and re-run `test_portal_track` (not re-run after edits).
3. **M6: delete the legacy server-rendered UI** (`src/setuhaul/web/`, templates, HTML tests, legacy-redirects, `LEGACY_HTML_ENABLED`). The user chose DELETE, but only after every new screen passes browser tests AND the full suite + 100× gate pass on the new UI. No git, irreversible: confirm with the user right before deleting. Note the stale legacy pages still show old wording ("cannot be shown again") until then.
4. **Haiku docs pass** for B16 + this session: architecture md/html/detailed + dev plan (multi-slot cap 8, 15-min grid, viewable encrypted code/tracking id, one tracking id, Suggest/manual/Modify/Cancel, sweeper heartbeat, Caddy no-cache), `progress.md`, `runbook.md` known limits, `open-questions.md` (Q14 covers viewable secrets + one tracking id; add the ops-cancel/no driver message note). Keep the html Mermaid copies in sync.
5. **AWS (user said: pick up after the Docker round).** An AWS readiness worker was started and **stopped midway by the user**: check what it changed in `infra/`, `docker/*Dockerfile`, `docs/dev/deploy-runbook.md` before continuing. Scope: `terraform fmt/validate`, compare infra to the stack (api, web Caddy, driver-chat, sweeper with the new heartbeat healthcheck, relay off; ALB rules `/api/*`→api, `/driver/*`→driver-chat, rest→web; driver-chat→api over internal service discovery; only api has DB creds; secrets in Secrets Manager/SSM; `CORS_ALLOWED_ORIGINS`, `COOKIE_CROSS_SITE`, `API_DOCS_ENABLED` true, `FORWARDED_ALLOW_IPS` CIDR; LLM provider/model vars incl. Bedrock ids; `secret_box_key` setting; migrate one-off before api; `generate-slots` for new days; price-book load; first OPS_LEAD bootstrap), image builds, runbook with exact user commands. The user runs `terraform apply` themselves (region, Bedrock model ids, state bucket private, optional domain/cert; about 100 USD/month). `terraform plan/apply` and tflint were never run.
6. **Decisions/ideas waiting on the user:** (a) orders can only be added through the API (`POST /api/v1/ops/imports/planning`, `/imports/carrier`; no ops UI): user is testing the API and will say whether to add an import screen / new-order form; (b) planning import has no truck field (truck comes via the carrier import `vehicle_id`): user may want an optional truck on the planning order; (c) should the driver be messaged when ops cancels a booking; (d) tracking ids generated before 0015 are hash-only: shown as "issued (not viewable)" and can no longer be re-issued (SHP1004 is one); (e) another eval run for a clean 9/9.

## Known gaps and notes
- Board's bulk tracking-id read writes no `TRACKING_ID_VIEWED` audit rows (the single read does).
- Migration 0016 deletes duplicate tracking-id rows (keeps the active, else newest); that path was never tested with real duplicates and is not reversible.
- Storing the code/id recoverably is weaker than hash-only (Q14); lockout, per-shipment scope and expiry remain.
- Priority-move proposal cards and the Gate page still show start–end only (no slot count).
- Real Bedrock guardrail trace parsing is best effort and untested against AWS. Real SMS/email/push are cut (B11 minimal).
- `tests/driver_app` once showed 3 unexplained teardown errors (clean on rerun): watch in the full suite.
- If `tests/test_notify.py::test_static_driver_events_and_driver_reply` fails again, treat it as a possible real double-booking invariant problem and investigate.
- `entrypoint.sh` must keep LF line endings (CRLF broke the container once).
- A stale pytest may hold a test DB; the user can end stray python processes.
- Ops-closed thread during takeover hands takeover to the next thread (verify in the walkthrough).

## Key docs
`CLAUDE.md`, `docs/dev/carry-forward.md`, `docs/dev/open-questions.md`, the `B*-brief.md` files (B16: `B16-api-split-brief.md`), `docs/dev/runbook.md`, `docs/dev/deploy-runbook.md`, `contracts/README.md`, `docs/architecture/setuhaul-dev-plan.md`.
