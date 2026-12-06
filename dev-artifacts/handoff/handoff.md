# Handoff: read this first in a new session

Rewritten 2026-11-29. The earlier deadline (EOD 2026-11-27) has passed: confirm the current deadline with the user before planning new work.
Instruction for the new session: "Read dev-artifacts/handoff/handoff.md and continue." Also read `CLAUDE.md`, `dev-artifacts/handoff/progress.md`, `dev-artifacts/handoff/carry-forward.md` and `dev-artifacts/handoff/open-questions.md` (Q1–Q18).

**Paths moved on 2026-11-29.** Build briefs, handoff notes, sample orders, reference material and scratch files are under `dev-artifacts/` (`briefs/`, `handoff/`, `sample-orders/`, `reference/`, `scratch/`). `docs/` keeps the architecture, the runbooks (`docs/dev/runbook.md`, `docs/dev/deploy-runbook.md`) and the submission pack (`docs/submission/`). Older references to `docs/dev/handoff.md`, `docs/dev/carry-forward.md`, `docs/dev/open-questions.md` and `docs/dev/B*-brief.md` now mean the `dev-artifacts/` files above.

## How to work (the user's rules)
- **Roles.** Opus plans only (spawn an Opus agent at medium effort when planning is needed). Sonnet `dev-worker` builds, `dev-fixer` does small fixes, a Sonnet general-purpose agent reviews read-only, Haiku `doc-writer` writes docs. Set `model` explicitly on every agent. Agents do not carry over between sessions.
- **Token budget.** Finish running agents before spawning new ones. Up to 4 in parallel (confirmed by the user 2026-11-29) only for independent work on separate files, each with its own test DB and a single migration head. Targeted tests while working; one full suite per block. Review only risky code. Keep reports under about 300 words. One Haiku docs pass at the end.
- **No git.** Never modify `SetuHaul_Data_Package/`. Deleting files is irreversible: ask first.
- **Test DBs.** Every agent uses its own `TEST_DATABASE_URL` DB name ending `_test`, never one already in use by a running pytest. Names used so far (pick new ones, next free `b23`+): b16a/b/c/d/int/sec, b4m, b17code, b9eval, b18trk, b19one, b20sug, b21ui, b22mod. The full suite must run alone (`test_one_command.py` resets the dev DB).
- **Migrations.** Next free number, `down_revision` = current `alembic heads`, verify a single head. **Head now: 0017** (checked 2026-11-29: 0015 viewable_secrets, 0016 one_tracking_id, 0017 deleted_shipments).
- **Secrets.** `.env` is gitignored; never print the OpenRouter key; agents must not edit `.env` (it keeps `LLM_PROVIDER=fake`; the live stack overrides it, see below).
- **The permission system sometimes denies actions** (Playwright install earlier, a stack restart, a 4th eval run). Do not route around a denial: ask the user.

## Live local Docker stack (the user is testing it by hand)
- Compose project `setuhaulstack`, own DB container `setuhaulstack-db` on host port **5434** (the dev container `setuhaul-postgres` on 5433 is for tests; it crashed a few times under parallel load, restart it if down).
- Always use these env vars and both files, or the DeepSeek override is lost:
  `COMPOSE_PROJECT_NAME=setuhaulstack POSTGRES_CONTAINER_NAME=setuhaulstack-db POSTGRES_PORT=5434 LLM_PROVIDER=openrouter`, then `docker compose -f docker-compose.yml -f docker-compose.llm.yml up -d --build api web sweeper`.
- `docker-compose.llm.yml` sets `LLM_MODEL_ID=deepseek/deepseek-v4.1-flash-1017` and `BUDGET_DAILY_LLM=1` (an alert only, not a hard cap).
- The `web` image bakes `frontend/`: **rebuild web after any frontend edit**. Caddy sends `Cache-Control: no-cache` for everything under `/app/` (users who still see old UI need one hard refresh).
- The `migrate` service runs migrate, seed and `generate-slots` (7 days from today, repeatable). It applies 0015 to 0017 on the next `up`. If unsure, check the revision with `alembic current`. `seed/loader.py` skips appointments that already own claims and skips shipments tombstoned in `deleted_shipments`.
- URLs (port 8000): ops `/app/login`, driver chat `/driver/`, customer `/app/track/`, traces/costs `/app/traces/`, Swagger `/api/docs`, direct api `:8001`. Dev logins: `ops1` / `OpsDev#2026pw` (OPS), `lead1` / `LeadDev#2026pw` (OPS_LEAD).
- Test data the user created in the live DB: planning order **SHP2001** (ORD-261128-001), carrier import gave it driver DRV016, truck `RJ14TS5016` (VEH016); it is **booked** (D1, 28 Nov 11:15–12:15, 4 slots). SHP2002 was NOT imported. Seed shipments SHP1002–SHP1004 etc. exist (trucks RJ14GT4104 for SHP1004).
- Ops API auth for manual calls: login sets the `setuhaul_session` cookie; send `X-CSRF-Token` (value from the login response) on POSTs; ops commands may need an `Idempotency-Key` header; or use `Authorization: Bearer <session cookie value>` (no CSRF). Details: `contracts/README.md`.

## LLM / spend (as recorded 2026-11-27; not re-checked)
- OpenRouter key has funds (limit 10 USD). User cap for the whole testing phase: about **1 USD**. Usage was **5.00111** before DeepSeek work, **5.0869** after the eval runs (about 0.086 spent). Hard ceiling to respect: **6.0011**. Check with `curl -H "Authorization: Bearer $KEY" https://openrouter.ai/api/v1/key` (field `usage`; never print the key). Optional: the user can set the key limit to 6.00 in the OpenRouter dashboard for a hard stop.
- Real-model evals (`tests/evals/test_scenarios.py`, env overrides on the command line): DeepSeek V4.1 Flash 1017 reached 8/9 after fixes; no clean 9/9 in one run yet. 429/outage count as skips.
- Driver chat uses OpenRouter live on the stack, so chat text leaves the machine (user accepted).

## Block status (details: `progress.md`)
| Block | Status |
|---|---|
| B1–B15 (data, orders, feasibility, capacity, runs, timers/waitlist, priority reschedule, ops backend + console, agent tools, LangGraph, driver intake, relay, e2e/spike, portal, tracing/cost, deploy files) | Done, except B15 which is built but not deployed (compose smoke and `terraform plan` not run) |
| B16 API split: `api` service + static `frontend/` under `/app/*`, Caddy `web`, Gradio driver chat under `/driver/*` | Built, running in Docker. Browser and security tests green on the handoff record. Full suite and 100× gate not yet run since |
| B17a Viewable handover code and tracking id (0015) and one tracking id per shipment (0016) | Built. Codes and ids encrypted (`secret_box_key`); OPS and OPS_LEAD can view them (audited, `no-store`). Tracking id: no regenerate (409 `ALREADY_ISSUED`). Handover code: Generate only while none exists; Regenerate needs a reason |
| B17b Suggest best slot, manual slots, Modify, Cancel | Built. `slot-suggestions`, `slot-picker`, `orders/{ref}/slot-suggestions`; `book_initial` and assign-dock take `slot_count` (confirm does not). Cancel needs a reason, refused once unloading |
| B17c Scheduler merge + driver daily cap | Built. Every free dock compared; weighted score (weights in Settings); `driver_daily_slot_cap` = 8 in the claim path (`DRIVER_DAILY_SLOTS_EXCEEDED`) |
| B17d LLM tool upgrade | Built. `search_window_options` calls the ops engine; option ids pin the dock; real reason codes when empty |
| B17e Hard delete (0017) | Built. OPS and OPS_LEAD; one transaction; tombstone; `SHIPMENT_DELETED` audit. Delete on the shipment page and as a Board column |
| B17f Delivery and truck exit | Built. Shipment-page panel; ops-only catch-up as late entries in one transaction (`FACILITY_CATCH_UP`) |
| B17g AWS deploy files | Built. Terraform (`infra/terraform`: ECS Fargate api, web, driver, sweeper; ALB; RDS 16; ECR; Secrets Manager; least-privilege Bedrock IAM); `scripts/bedrock-models`, `aws-build-push`, `aws-task`. Not planned or applied |
| Console UI (2026-11-29) | "Booking needed" label; fixed flash banner (click to dismiss); theme-aware pickers; responsive delete form and Board actions; Keep button light green; sweeper health uses a heartbeat file |

The tests for B17 exist (see the dev plan §4b) but this docs pass did not run them.

## Pending, in order
1. **User test round** on the live stack. Fix what they report. Open point from before: the "Suggest best slot" button looked dark; the fix is `button.primary` in `frontend/shared/base.css` (verified served). Open a shipment WITHOUT a booking to see it (SHP2001 is booked, so it shows Modify/Cancel). If still dark after a hard refresh, ask for a screenshot.
2. **Targeted tests for the B17 round**, before the full suite: `tests/test_viewable_secrets.py`, `test_scheduling_merge.py`, `test_agent_option_dock.py`, `test_delete_shipment.py`, `test_facility_catch_up.py`, `test_slot_suggestions.py`, `tests/frontend/test_delete_shipment_ui.py`, `test_board_delete_ui.py`, `test_facility_panel_ui.py`, `test_suggest_slot.py`, `tests/test_b16_terraform.py`. Use a new test DB name.
3. **Full suite once, alone** (no other worker): `TEST_DATABASE_URL=postgresql+psycopg://setuhaul:setuhaul@localhost:5433/setuhaul_full_test .venv/Scripts/python -m pytest -q -p no:cacheprovider -m "not integrity_gate"` (about 10 min; last full run 1186 passed, 9 skipped, before B16 and this round). Anything failing: investigate, do not assume flaky. Then `INTEGRITY_TEST_REPETITIONS=100 pytest -m integrity_gate` (last 100×: 304 passed, before this round). Also run `tests/frontend/test_security_proxy.py` against the full compose stack (never run) and re-run `test_portal_track` (not re-run after edits).
4. **M6: delete the legacy server-rendered UI** (`src/setuhaul/web/`, templates, HTML tests, legacy redirects, `LEGACY_HTML_ENABLED`). The user chose DELETE, but only after every new screen passes browser tests AND the full suite and 100× gate pass on the new UI. No git, irreversible: confirm with the user right before deleting.
5. **AWS (the user runs it).** `terraform fmt` and `validate`, then `terraform plan` with the example variables, then `apply` by the user with their own credentials (region `ap-southeast-2` in the examples; Bedrock model access must be enabled in that region). Model ids come from `scripts/bedrock-models` (ids differ per account and region; do not guess). The state bucket stays private; domain and certificate are optional. tflint is not installed. Then image build and push (`scripts/aws-build-push`), the migrate one-off task (migrate, seed, slots, defined in `infra/terraform/ecs.tf`), and the first OPS_LEAD bootstrap. `docs/dev/deploy-runbook.md` may still say the relay waits for B11 (see `progress.md`, B15 note); the `relay` command exists.
6. **Real-model eval** for a clean 9/9: not run; about 3 cents; ask the user before running.
7. **Decisions waiting on the user** (see `open-questions.md`): Q15 (ops cancel sends no driver message), Q16 (hard delete for OPS and OPS_LEAD, or leads only), Q17 (priority move bypasses the daily cap), Q18 (catch-up sends the driver the unloading-finished message). Also: (a) orders can only be added through the API (`POST /api/v1/ops/imports/planning` and `/imports/carrier`; no ops UI); (b) the planning import has no truck field (truck comes from the carrier import); (c) tracking ids issued before 0015 are hash-only and cannot be viewed or re-issued (SHP1004 is one).

## Known gaps and notes
- **Limits from the 2026-11-29 round** (also in `docs/dev/runbook.md`): the priority move skips the daily cap (Q17); the waiting-list join ignores the dock; alternatives after a failed hold carry no dock (the next hold takes the first free dock); the booking line on the shipment page is blank after completion; STAFF cannot open the shipment page (the Board gives no link); a catch-up sends the normal unloading-finished message (Q18).
- **Seed data.** Old seed shipments SHP1001–SHP1021 are still in the live DB; the seed job re-adds any not deleted (Delete leaves a tombstone). Test shipments SHP3001–SHP3005 and SHP4001–SHP4007 are in `dev-artifacts/sample-orders`.
- The Gate and docks page shows start and end, not the slot count. The priority-move proposal cards show the start time only.
- The sweeper test teardown logs a trace export error (tests only).
- Board's bulk tracking-id read writes no `TRACKING_ID_VIEWED` audit rows (the single read does).
- Migration 0016 deletes duplicate tracking-id rows (keeps the active, else newest); that path was never tested with real duplicates and is not reversible.
- Storing the code and id recoverably is weaker than hash-only (Q14); the encryption key must stay out of the database and backups. Lockout, per-shipment scope and expiry remain.
- Real Bedrock guardrail trace parsing is best effort and untested against AWS. Real SMS, email and push are cut (B11 minimal).
- `tests/driver_app` once showed 3 unexplained teardown errors (clean on rerun): watch in the full suite.
- If `tests/test_notify.py::test_static_driver_events_and_driver_reply` fails again, treat it as a possible real double-booking invariant problem and investigate.
- `entrypoint.sh` must keep LF line endings (CRLF broke the container once).
- A stale pytest may hold a test DB; the user can end stray python processes.
- Ops-closed thread during takeover hands takeover to the next thread (verify in the walkthrough).

## Key docs
- `CLAUDE.md`; `dev-artifacts/handoff/progress.md` (block status and sections); `dev-artifacts/handoff/carry-forward.md`; `dev-artifacts/handoff/open-questions.md` (Q1–Q18).
- Briefs: `dev-artifacts/briefs/B*-brief.md` (B16: `B16-api-split-brief.md`; deploy: `B15-deploy-brief.md`).
- `docs/architecture/setuhaul-dev-plan.md` (§4b for B16 and B17), `docs/architecture/setuhaul-architecture-detailed.md` (section "Design changes made during the build (2026-11-29)"), `docs/architecture/setuhaul-architecture.md` and `.html` (diagrams).
- `docs/dev/runbook.md` (known limits), `docs/dev/deploy-runbook.md`, `contracts/README.md`.
