# B16 — API service + new static front end: build brief

## User decisions (2026-11-27, binding)
1. There is a separate FastAPI **`api`** service. It is the only UI-facing service with database credentials.
2. The **browser calls the api directly over HTTP** from front-end JavaScript.
3. **A new front end, written from scratch**, lives in a top-level `frontend/` directory:
   - static HTML, CSS and plain ES modules;
   - no build step, no Node toolchain.
   The old Jinja/HTMX templates are reference only (layout, CSS, wording).
4. **`web` is only a static file server.** It is the same Caddy container that does the same-origin routing. It runs no Python, has no DB driver and holds no credentials.
5. **No scope cut for time.** All three UIs reach full parity today:
   - the ops console: board, approvals, shipment page, timeline, gate and docks, escalations + takeover, traces, costs, price book;
   - the driver chat;
   - the customer track + journey pages.
   Once each new screen passes its tests, its legacy page is retired **today**. The phases below are the **merge order** only, so the system works between merges.

## What does not change
- Source of truth: `CLAUDE.md` (every "Rule that must hold in code"), `dev-artifacts/handoff/carry-forward.md`, the B7, B10, B13, B14 and B15 briefs, and `docs/dev/deploy-runbook.md`.
- B16 changes **where the UI runs**. It does not change what is decided: capacity, booking, stage and priority rules stay in the services, untouched.
- **No migrations.** If a worker thinks it needs one, stop and ask the lead.

**Size estimate:** about 7k lines including tests. With 4 workers in parallel, that is about 6–8 hours.

---

## 1. Topology

```mermaid
flowchart LR
  B["Browser: frontend/ ES modules<br/>fetch('/api/v1/...')"]
  subgraph Edge["One public origin"]
    R{"AWS: ALB path rules<br/>Local: Caddy :8000"}
  end
  subgraph web["web = Caddy (static only)<br/>no Python, no DB, no secrets"]
    S["/app/* -> frontend/ files"]
  end
  subgraph api["api (APP_ROLE=api, Python image)"]
    A1["/api/v1 JSON + /api/docs"]
    A2["sessions, CSRF, roles, CORS, Origin check"]
    A3["capacity / feasibility / facility / scheduling"]
    A4["LangGraph agent + LLM adapter"]
    L["legacy Jinja pages<br/>(removed at merge step M6)"]
  end
  PG[(PostgreSQL)]
  SW[sweeper] --> PG
  RL["relay (profile)"] --> PG
  B -- "pages, JS, CSS" --> R --> S
  B -- "/api/v1 JSON: cookie + X-CSRF-Token + traceparent" --> R --> A1
  R -- "other paths (until M6)" --> L
  A1 --> A2 --> A3 --> PG
  A1 --> A4 --> A3
```

**Caption:** the browser loads static files from `web` and calls `api` from the same origin. Only `api`, `sweeper`, `relay` and `migrate` hold `DATABASE_URL`.

### Routing decisions
- The new UI lives at **`/app/*` permanently**, so there is no URL churn after the retirement. After M6, `/` redirects to `/app/`. Each old path redirects permanently (301) to its new page (table in §6), so bookmarks keep working.
- `/api/*`, `/healthz` and `/readyz` go to `api`.
- While legacy pages exist, every other path goes to `api`'s legacy HTML (`legacy_html_enabled=true`).

### Modes

| Mode | Used where | Cookies |
|---|---|---|
| **Same-origin (primary)** | AWS ALB; local compose (Caddy on :8000); Playwright in-process harness (§8) | `HttpOnly`, `SameSite=Lax`, `Secure` in production |
| **Cross-origin (supported)** | local dev with the api on :8001 and the static files served elsewhere; one CORS test | `SameSite=None; Secure`; strict CORS allow-list. The page gets the api base from `<meta name="api-base">`. |

### `docker/Caddyfile` (the image and the file are the same locally and on AWS)

```
{
	admin off
	auto_https off
}
:8000 {
	encode gzip
	respond /app/healthz 200

	@api path /api/* /healthz /readyz
	handle @api {
		reverse_proxy {$API_UPSTREAM:api:8000}   # on AWS the ALB sends /api/* to api, so this is not hit
	}

	handle_path /app/* {
		root * /srv
		header {
			Content-Security-Policy "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self' {$CSP_CONNECT_EXTRA}; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
			X-Content-Type-Options nosniff
			Referrer-Policy no-referrer
			-Server
		}
		@html path *.html /
		header @html Cache-Control no-cache
		try_files {path} {path}.html {path}/index.html
		file_server
	}

	import /etc/caddy/legacy-redirects.caddy     # grows as screens retire (M5); after M6 also: redir / /app/ 302

	handle {
		reverse_proxy {$API_UPSTREAM:api:8000}   # legacy pages until M6; after M6: redir * /app/ 302
	}
}
```

- The CSP applies to `/app` only. Swagger at `/api/docs` loads its own CDN assets and is not affected.
- `docker/web.Dockerfile`:
  - `FROM caddy:2.8-alpine`;
  - `COPY docker/Caddyfile docker/legacy-redirects.caddy /etc/caddy/`;
  - `COPY frontend/ /srv/`.
- Nothing else goes into the web image.

### Swapping to React/Vite later
1. The front end talks only to `/api/v1`, described by `contracts/openapi-v1.json`.
2. Data access lives in `frontend/shared/js/api/*.js`: plain async functions per resource, separate from views. A React app imports these modules unchanged and replaces only the views.
3. URLs are fixed under `/app/...`. A Vite build would write `frontend/dist/`, and the Caddy `root` changes in one line.
4. The Playwright tests select by role, label and `data-testid`, never by DOM structure, so they survive a rewrite.

## 2. Security model (enforced by the api; the front end only cooperates)

| Concern | Rule |
|---|---|
| **Sessions** | The api owns all of them:<br/>• ops: `POST /api/v1/auth/login`;<br/>• driver: `POST /api/v1/driver/signin` (handover code + truck);<br/>• customer: `POST /api/v1/portal/track`, with the tracking id in the JSON body only and no session.<br/>The cookie is the existing signed `setuhaul_session` (`HttpOnly`), which holds `sid`/`csrf` and `driver_sid`/`driver_csrf`. So legacy and new pages share one sign-in during the migration. `auth/` is unchanged. |
| **CSRF (double submit, bound to the session)** | Login, signin, `GET /auth/me` and `GET /driver/me` also set a non-HttpOnly cookie, `setuhaul_csrf` or `setuhaul_driver_csrf`. Its value is the session's token, with the same Secure/SameSite flags. The body also returns `csrf_token`.<br/>The front end sends `X-CSRF-Token` on every unsafe method. It reads the cookie in same-origin mode, or uses the body value kept in memory in cross-origin mode.<br/>The api compares the header with the token **inside the signed session**, in constant time (today's `csrf_protect` / `check_driver_csrf`). A forged CSRF cookie cannot pass. |
| **Origin check** | An unsafe method whose `Origin` is present and is neither the api's own origin nor in `cors_allowed_origins` gets 403 `ORIGIN_REFUSED`. |
| **CORS** | `CORSMiddleware` runs only if `cors_allowed_origins` is non-empty. Settings: exact origins, `allow_credentials=True`, methods `GET, POST`, headers `Content-Type, X-CSRF-Token, Idempotency-Key, X-Request-ID, traceparent`, expose `X-Request-ID`, `max_age` 600. Startup refuses `"*"` and any malformed origin. |
| **Roles** | Unchanged api dependencies (`ops_only`, `any_staff`, `trace_cost_user`, `current_driver`). The navigation hides links by role for convenience only. |
| **Real client IP** | The api runs uvicorn with `--proxy-headers --forwarded-allow-ips=$FORWARDED_ALLOW_IPS`: the fixed Caddy IP `172.28.0.10` locally, the VPC CIDR on AWS. A browser-sent `X-Forwarded-For` is never believed. `auth_routes.login` switches to the shared `client_ip()`, so ops, driver and portal lockouts are keyed the same way. |
| **Idempotency** | `crypto.randomUUID()` once per form render, sent as `Idempotency-Key` and reused on a resubmit. POSTs never auto-retry. GETs retry twice on network errors or 502–504. |
| **Tracing** | The fetch wrapper sends a new W3C `traceparent` and an `X-Request-ID` per user action. The api root span **continues** a well-formed `traceparent`: new optional `parent_traceparent` on `start_root_span`, via `TraceContextTextMapPropagator`. A malformed one starts a new trace. `shipment_id` stays the trace-id attribute, set by the api handlers. `usage_events` stay api-side (the `portal_view` row moves with the endpoint). Static serving emits no spans and no usage events. |
| **Config and messages to the page** | Public `GET /api/v1/config` returns:<br/>• the poll and refresh seconds;<br/>• `max_driver_message_chars`;<br/>• the driver busy/failed texts;<br/>• `api_docs_enabled`;<br/>• `messages` = the single Python `MESSAGES` map (moved to the pure module `web/present.py`, later `api/present.py`).<br/>No secrets and no personal data. |
| **Safe rendering** | DOM only through `createElement`, `textContent`, `append` and `replaceChildren`, plus `setAttribute` limited to an allow-list (`class`, `id`, `name`, `type`, `value`, `for`, `disabled`, `aria-*`, `data-*`, and `href` built only from validated ids to `/app/...` paths).<br/>**Banned** in `frontend/**/*.js`: `innerHTML`, `outerHTML`, `insertAdjacentHTML`, `document.write`, `eval`, `new Function`, and string-argument `setTimeout`/`setInterval`.<br/>Also no inline scripts, no inline handlers, and no external URLs. |
| **"Confirmed" wording** | Only `shared/js/status.js` `bookingLabel(claim_status)` may produce a "confirmed" word, and only for `CONFIRMED` / `IN_PROGRESS`. HELD and REQUESTED read "Held — waiting for ops to confirm". The driver card and the customer journey use only this function. |
| **Customer tracking id** | Kept in a JS variable for refresh only. Never in the URL, history, `localStorage` or `sessionStorage`. |
| **User-entered local times** | Endpoints that take a user-entered time also accept `<field>_local` (`YYYY-MM-DDTHH:MM`). The api resolves the facility timezone, or `DEFAULT_TZ` for traces and costs. The JS never does timezone arithmetic. It only formats ISO values with `Intl.DateTimeFormat({timeZone})`. |

## 3. Endpoint contract (`/api/v1`; every route is also aliased under `/api`, hidden, until M6)

Legend for the Status column:
- **E** = exists as JSON today;
- **N** = new;
- **M** = exists but changes.

Routers get relative prefixes (`/auth`, `/ops`, `/driver`, `/portal`). `app.py` mounts each one under `/api/v1` (in the schema) and under `/api` (hidden, so the old tests and legacy pages keep working).

| Screen | Endpoints | Status |
|---|---|---|
| all | `GET /config` | N |
| ops sign-in | `POST /auth/login` (CSRF cookie; lockout via `client_ip()`), `POST /auth/logout`, `GET /auth/me` | M |
| facility pickers | `GET /ops/facilities` (STAFF: only their own) | N |
| board | `GET /ops/board`, `POST /ops/pickups` (+ `departure_local`) | E / M |
| approvals | `GET /ops/approval-queue`, `POST /ops/bookings/book-initial`, `/{claim_id}/confirm`, `/reject`, `/assign-dock`, `/reroute` | E |
| shipment page | `GET /ops/views/shipment/{id}` (from `web/routes._shipment_ctx`); `POST /ops/shipments/{id}/handover-code` (E, `no-store`); `POST /ops/shipments/{id}/tracking-id` (N: from `web/routes.py`, `Idempotency-Key`, a replay returns no id, audit row written) | N / E / N |
| dock timeline | `GET /ops/timeline?facility_id&day` (the JS passes the facility-local day from `/ops/facilities` + `Intl`); `GET /ops/priority/{id}/proposals`; `POST /ops/priority/reschedule` | E |
| gate and docks | `GET /ops/facility/{id}/gate`, `GET /ops/facility/find`, `GET /ops/views/gate-card/{shipment_id}?facility_id` (N: `{card, docks}` with the uncarded fallback), `POST /ops/facility/steps` (+ `event_local`), `/steps/undo`, `/unexpected-truck` | E / N / M |
| escalations + takeover | `GET /ops/views/escalations?facility_id&trigger` (N: `{queue, threads}` from `_threads_for`), `POST /ops/escalations/{id}/take`, `/resolve`, `POST /ops/threads/{id}/takeover`, `/release`, `/messages` | N / E |
| traces | `GET /ops/traces/requests` (+ `start_local`/`end_local`), `/requests/{id}`, `/chat/{id}`, `/orders/{id}`, `/panel`, `/cases?with_stats=true` (M if the stats are missing) | E / M |
| costs + price book | `GET /ops/costs/summary` (+ `start_local`/`end_local`), `/costs/orders/{id}`, `GET /ops/costs/prices` (M: adds `current`), `POST /ops/costs/prices`, `GET /ops/customers` (N, lead roles) | E / M / N |
| driver | `POST /driver/signin` (CSRF cookie, `csrf_token`), `POST /driver/signout`, `GET /driver/me` (N), `GET /driver/chat` (verify every field the B10 screen shows: card, actions, takeover, thread_id, sender, ts), `POST /driver/messages`, `GET /driver/threads/{id}/messages` | M / E / N |
| customer | `POST /portal/track`. Moves from `web/portal_routes.py` into the new `api/portal.py`; `_lookup` moves to `portal/lookup.py`. Same 404 for every bad id; `no-store`, `no-referrer`, `noindex`. | M |
| health | `/healthz`, `/readyz` (api); `/app/healthz` (Caddy) | E / N |

**Docs:**
- `/api/docs` (Swagger) and `/api/openapi.json`; `redoc` off. Title "SetuHaul API", version "1".
- `api_docs_enabled: bool | None`: `None` means on, unless `APP_ENV=production`. When off, both URLs return 404.
- The schema declares the cookie scheme and an `X-CSRF-Token` header scheme, so "try it out" works after login.
- Every v1 route declares a pydantic **response model**, so the contract is typed.

## 4. Interface contracts between packages (so the 4 workers run in parallel)

**C1 — OpenAPI first (owner WP1).**
- Within the first ~90 minutes, WP1 merges `contracts/openapi-v1.json`:
  - every §3 route with its request and response models;
  - new endpoints may return 501 until they are implemented.
- It is generated by the new CLI command `python -m setuhaul.cli openapi > contracts/openapi-v1.json`.
- `tests/test_b16_openapi_snapshot.py` fails when the live schema and the file differ. Changing the file is a deliberate act, announced to the lead.
- Front-end packages build against this file. Field names in it are binding. A front-end worker who needs a field opens a request to WP1 through the lead and does not invent it.

**C2 — shared JS core (owner WP3, merged first among the front-end packages).**
Only these exports may be imported by other packages, with exactly these signatures:
- `shared/js/api.js`:
  - `apiGet(path, query?)`;
  - `apiPost(path, body, {idempotencyKey?, timeoutMs?})`;
  - `class ApiError {status, outcome, reasons, requestId}`;
  - `newIdempotencyKey()`.
  The wrapper adds `X-CSRF-Token`, `traceparent`, `X-Request-ID` and `credentials`. On 401 it redirects to the app's login with `next`. Timeouts: 10 s, or 60 s for the driver send.
- `shared/js/dom.js`:
  - `el(tag, {class, text, attrs, on}, ...children)` (`on` = an `addEventListener` map, never strings);
  - `clear(node)`;
  - `showMessage(container, {ok, text, requestId})`.
- `shared/js/fmt.js`: `time(iso, tz)`, `dateTime(iso, tz)`, `minutes(n)`, `money(str, cur)` (string in, string out, no float maths), `pct`, `ms`, `secs`, `num`.
- `shared/js/session.js`:
  - `requireOps(roles)` → `me` or a redirect to `/app/login`;
  - `requireDriver()` → `me` or a redirect to `/app/driver/login`;
  - `logout()`.
- `shared/js/config.js`: `getConfig()` (cached), `messageFor(outcome)`.
- `shared/js/status.js`: `bookingLabel(claim_status)`; the only "confirmed" wording (§2).
- `shared/js/poll.js`: `poll(fn, seconds)`. It pauses while `document.hidden` and returns a stop function.
- `shared/js/nav.js`: `renderNav(me, activeKey)`. The links by role are in the §6 table.
- `shared/css/base.css`: tokens, layout, buttons, tables and flash messages (copied in spirit from `console.css`, `driver.css` and `portal.css`, which are not edited).
- `shared/js/api/*.js`: one module per resource (`auth`, `ops`, `facility`, `escalations`, `driver`, `portal`, `traces`, `costs`) exposing plain functions that wrap `apiGet`/`apiPost`.
  - WP3 writes `auth`, `driver`, `portal`, `traces` and `costs`.
  - **WP2 writes `ops`, `facility` and `escalations`.**
  - These are separate files, so there is no overlap.

**C3 — test harness (owner WP4, merged before any screen tests).** `tests/frontend/conftest.py` provides:
- `live_url`:
  - by default, an in-process same-origin server: uvicorn in a thread on a free port, serving a test-only Starlette dispatcher (`/api/*`, `/healthz`, `/readyz` → the api app on the ops test DB with a fake chat runner; `/app/*` → `StaticFiles(directory="frontend", html=True)` plus the CSP header);
  - when `B16_BASE_URL` is set, the compose stack at that URL.
- `db` (an engine on the same DB) and `clock`.
- `ops_user(role, facility_id=None)` → `(username, password)`.
- `signed_in_page(page, role)`.
- `issue_handover(shipment_id)` → `(code, truck)`.
- `issue_tracking(shipment_id)` → `id`.
- `fake_reply(text)`: sets the fake LLM's next reply.
- `zero_double_bookings()`.
- `revoke_sessions()`.
- `plant_canaries(shipment_id)` (moved from `test_portal_b13.py` into a shared helper).
- `api_calls(page)`: records every request (method, path, headers) for the CSRF and traceparent assertions.
- Every test is marked `@pytest.mark.browser` and skips with the reason when Playwright or Chromium is missing.

**C4 — selectors.**
- Each screen owner adds `data-testid` attributes and uses them only in their own tests.
- These cross-package ids are fixed:
  - `nav-<key>`, `flash`, `flash-request-id`;
  - `login-username`, `login-password`, `login-submit`;
  - `driver-code`, `driver-truck`, `driver-submit`;
  - `track-id`, `track-submit`.

## 5. Work packages (up to 4 Sonnet dev-workers, non-overlapping paths)

| WP | Owns (exclusive) | `TEST_DATABASE_URL` database |
|---|---|---|
| **WP1 api** | `src/setuhaul/**` (api, config, db guard, tracing, portal lookup, present, CLI `openapi`, legacy removal at M6), `contracts/`, `tests/test_b16_api_*.py`, `tests/test_b16_cookies_cors.py`, `tests/test_b16_openapi_snapshot.py`, and the deletion or repointing of old tests at M6 (§7) | `setuhaul_b16a_test` |
| **WP2 ops console** | `frontend/ops/**` (pages + JS + `ops.css`), `frontend/shared/js/api/{ops,facility,escalations}.js`, `tests/frontend/test_ops_*.py` | `setuhaul_b16b_test` |
| **WP3 shared + driver + customer + lead** | `frontend/shared/**` (except WP2's three api modules), `frontend/driver/**`, `frontend/track/**`, `frontend/lead/**` (traces, costs, price book), `frontend/index.html`, `tests/frontend/test_driver_*.py`, `test_portal_*.py`, `test_lead_*.py` | `setuhaul_b16c_test` |
| **WP4 edge + deploy + harness** | `docker/Caddyfile`, `docker/legacy-redirects.caddy`, `docker/web.Dockerfile`, `docker/entrypoint.sh`, `docker/asgi.py`, `docker-compose.yml`, `scripts/local-up.*`, `.env.example`, `infra/terraform/**`, `pyproject.toml` (the `browser` extra + marker), `tests/frontend/conftest.py`, `tests/frontend/test_security_*.py`, `tests/test_b16_packaging.py`, `tests/test_b16_terraform.py` | `setuhaul_b16d_test` |

Rules for every worker:
- **No migrations.**
- Do not edit outside your paths. If you need to, ask the lead.
- Each package runs only its targeted tests. The lead runs the full suite at each merge step.
- At most 4 workers at once (the user's budget prefers fewer; WP4's Terraform can run while WP1 is busy).

### WP1 details
- **Config:** `app_role (all|api)`, `legacy_html_enabled=True`, `api_docs_enabled`, `cors_allowed_origins`, `cookie_cross_site`.
- `db.make_engine` refuses when `APP_ROLE=web`. This is a defence in depth, because web is not Python at all.
- **`app.py`:**
  - `/api/v1` + `/api` mounts;
  - CORS;
  - the Origin middleware;
  - cookie flags;
  - the docs toggle;
  - `install_api_errors()` moved to `api/errors.py`;
  - `install_web` only if `legacy_html_enabled`.
- **Endpoints:** every N/M row of §3, each with a response model.
- `client_ip()` moves to `deps.py`, and login uses it.
- `traceparent` continuation in `middleware.py` / `tracing.py`.
- `POST /portal/track` moves to `api/portal.py` + `portal/lookup.py`.
- `MESSAGES` moves to a pure module, exposed via `/config`.

### WP4 details
- **compose:**
  - `web` = build `docker/web.Dockerfile`, ports `${WEB_PORT:-8000}:8000`, fixed IP `172.28.0.10`, env `API_UPSTREAM=api:8000`, **no `env_file`, no app environment**;
  - `api` = the Python image, `APP_ROLE=api`, `FORWARDED_ALLOW_IPS=172.28.0.10`, `8001:8000` for direct use;
  - sweeper, relay and migrate unchanged;
  - fixed subnet `172.28.0.0/16`.
- **Entrypoint:** an `api` branch. `web` stays as an alias for `all`, for the legacy fallback until M6.
- **Terraform:**
  - ECR repo `web`;
  - task `web` = the Caddy image, **no secrets, no task-role permissions**;
  - task `api` = the Python image with the DB, session and LLM secrets plus Bedrock;
  - ALB target groups `api` (`/healthz`) and `web` (`/app/healthz`);
  - rules: `/api/*`, `/healthz`, `/readyz` → api; `/app/*` → web; default → `var.default_route` (`api` until M6, then `web`);
  - security groups allow 8000 only from the ALB;
  - variables `api_docs_enabled` (default false), `default_route`, `cors_allowed_origins`.
- **Smoke script checks:**
  - `/app/healthz` 200;
  - `/readyz` 200;
  - `/app/login` 200 with a CSP header;
  - `/api/v1/config` 200;
  - `docker compose exec web sh -c 'command -v python || true'` is empty.

## 6. Screens and retirement map

| New page (`frontend/…` → URL) | Owner | Replaces legacy | Nav roles |
|---|---|---|---|
| `ops/login.html` → `/app/login` | WP2 | `/login` | — |
| `ops/board.html` → `/app/ops/board` | WP2 | `/board`, `/board/rows`, `/board/pickup` | OPS, OPS_LEAD, STAFF |
| `ops/approvals.html` | WP2 | `/approvals*` | OPS, OPS_LEAD |
| `ops/shipment.html?id=` | WP2 | `/shipments/{id}*` | OPS, OPS_LEAD |
| `ops/timeline.html` | WP2 | `/timeline*` | OPS, OPS_LEAD |
| `ops/gate.html` | WP2 | `/gate*` | all three |
| `ops/escalations.html` | WP2 | `/escalations*`, `/threads/*` | OPS, OPS_LEAD |
| `lead/traces.html`, `lead/request.html?id=`, `lead/chat.html?id=`, `lead/order.html?id=` | WP3 | `/traces*` | `trace_cost_roles` |
| `lead/costs.html`, `lead/order-cost.html?id=`, `lead/prices.html` | WP3 | `/costs*` | `trace_cost_roles` |
| `driver/login.html`, `driver/index.html` → `/app/driver/` | WP3 | `/driver/login`, `/driver*` | driver |
| `track/index.html` → `/app/track/` (the journey renders in place) | WP3 | `/track` | public |

**Retirement, per screen (M5):** when a page's Playwright tests and its ported rule tests pass in the full suite, WP4 adds its legacy paths to `docker/legacy-redirects.caddy` as `redir <old> /app/<new> 301`. The HTML POST paths get 410 instead. The legacy route still exists in code, but browsers no longer reach it.

**Final retirement (M6, today, after every row has been redirected and the full suite is green):**
1. WP1 sets `legacy_html_enabled=False` as the default and removes the `/api` hidden alias mount.
2. WP1 moves `src/setuhaul/web/` (routes, support, install, templates, static) out of the package to `archive/legacy-web/`. There is no git, so archiving instead of deleting keeps it recoverable (Q3).
3. WP1 repoints or deletes the old tests per §7.
4. WP4 flips `default_route` to `web` and replaces the Caddy catch-all with `redir * /app/ 302`.
5. The lead runs the full suite, `pytest tests/e2e` and `INTEGRITY_TEST_REPETITIONS=100 pytest -m integrity_gate`.

## 7. Every UI rule as a test, and the fate of the old UI tests

### New rule tests

| # | Rule | Test (file, owner) |
|---|---|---|
| R1 | Customer never sees driver, truck, phone, priority, chat, escalations, notes, audit, staff or other orders | `test_portal_canaries.py` (WP3): `plant_canaries`; check the page text, the DOM attributes and every recorded `/api/v1` response body for each canary. Also re-run as an api-level test on `/api/v1/portal/track` (WP1). |
| R2 | Portal shows only confirmed windows | WP3 Playwright with HELD vs CONFIRMED fixtures, plus the existing B13 service tests |
| R3 | Tracking id never in the URL, history or storage; responses `no-store`; every bad id gets the same text; 429 text | WP3 |
| R4 | Driver sees only their own shipment and thread; another thread → 403 → message, no data | WP3 Playwright + WP1 api test |
| R5 | Nothing says "confirmed" unless the api returns a CONFIRMED claim (driver card, customer journey) | WP3: the DB claim HELD → no `/confirm/i` in the driver card or journey; confirm in the DB → the next poll shows it. WP4 grep: no "confirmed" string literal outside `status.js` in `frontend/driver`, `frontend/track` or `frontend/shared`. |
| R6 | textContent-only rendering | WP4 `test_security_static.py` (banned-API grep, no inline script or handler, no external URL) + Playwright XSS payload `<img src=x onerror=window.__xss=1>` in a chat message (driver + escalations), customer name (board), escalation note, and unexpected-truck details (gate). `window.__xss` stays undefined, and no `img` appears (WP2, WP3). |
| R7 | CSRF header on every unsafe call; the api refuses without it | WP4 `test_security_csrf.py`: `api_calls(page)` across one flow per app, so every POST carries `X-CSRF-Token`. WP1 `test_b16_cookies_cors.py`: missing, wrong or forged → 403. |
| R8 | 401 → login | WP4: `revoke_sessions()` mid-page in ops, driver and lead pages → the next poll or action lands on the right login page with `next` |
| R9 | Cookie flags, CORS, Origin, client IP, traceparent | WP1 `test_b16_cookies_cors.py` |
| R10 | STAFF: only their own facility; no ops-only screen | WP2 (nav + api 403 shown as "Not allowed") |
| R11 | Ops confirms every booking; no double booking | WP2: confirm → DB CONFIRMED and `zero_double_bookings`; two pages confirming competing requests for the same slot → one success, one "Someone else took that slot." |
| R12 | Handover code and tracking id shown once | WP2: visible after generate, gone after reload; responses `no-store` |
| R13 | Priority move: reason needed at the gate / under 60 min; moved driver gets a confirmed alternative | WP2 (message shown; the DB check reuses `test_scheduling_reschedule` helpers) |
| R14 | Gate: out-of-order step refused; late entry needs a reason; driver report shown beside the official time and never moves the stage | WP2 |
| R15 | Takeover: an ops message appears in the driver chat; release hands back | WP2 + WP3 (one cross-app test lives in WP2's file and uses the WP3 testids from C4) |
| R16 | Traces and costs only for `trace_cost_roles`; money shown exactly as the api strings | WP3 |
| R17 | Web image has no Python, no DB env, no secrets | WP4 `test_b16_packaging.py` (Dockerfile, compose, Terraform text checks) |

### Fate of the old UI tests at M6

| Old file | Kept as is | Repointed to `/api/v1` | Deleted (replaced by) |
|---|---|---|---|
| `test_ops_api.py`, `test_ops_flows.py`, `test_b14a_*`, all service, e2e and integrity tests | ✔ (they call `/api/...`; WP1 rewrites paths to `/api/v1` with a mechanical prefix change when the alias goes) | ✔ | — |
| `test_ops_ui.py` (29, HTML) | — | — | all of them, after `test_ops_*.py` (WP2) covers R10–R14 and each screen's flows. Each new test's docstring names the old test it replaces. |
| `test_driver_ui.py` (10) | the service and rate-limit parts | `test_json_api_sign_in_and_message` and the rate-limit JSON test | the HTML tests → `test_driver_*.py` (R4, R5, R8, R15) |
| `test_portal_b13.py` (28) | the service, golden-journey, scope and rate-limit tests | the JSON twin tests → `/api/v1/portal/track` | the ~6 HTML-route tests → `test_portal_*.py` (R1–R3) |
| `test_b14b_screens.py` (8, HTML) | — | — | all → `test_lead_*.py` (R16) |
| `test_ops_review.py` (20) | the API cases | — | the HTML cases (about 9 requests) → WP2 tests |

**Deletion rule:** an old test is deleted only when the new test named in its replacement docstring passes in the same full run. WP1 does the deletions at M6 and lists them in its report.

## 8. Playwright setup
- **Install** (Windows, one time):
  ```
  pip install -e .[browser]
  python -m playwright install chromium
  ```
  - `browser = ["pytest-playwright>=0.5", "playwright>=1.45"]`;
  - the download is about 150 MB.
- **Run:**
  - in-process: `pytest tests/frontend -m browser`;
  - against compose: `B16_BASE_URL=http://localhost:8000 pytest tests/frontend -m browser`.
- Headless Chromium. Default timeout 10 s, 60 s for the driver send with the fake LLM.
- **Fallback, only if Playwright cannot be installed on this Windows machine:**
  - the browser tests skip with the reason;
  - the gate is then the api tests + `test_security_static.py` + the shell checks (each page returns 200 with the CSP header, holds no data and no inline script);
  - the report must say the browser tests did not run.

## 9. Merge order (all today; the system works after every step)

| Step | Merges | Gate before the next step |
|---|---|---|
| **M1** | WP1-a: v1 mounts + alias, cookies/CSRF cookie, CORS, Origin, `/config`, docs toggle, **`contracts/openapi-v1.json` with every route (501 stubs allowed)**. WP4-a: Caddy + `web.Dockerfile` + compose + `tests/frontend/conftest.py`. | Full old suite green (legacy untouched); snapshot test green; `scripts/local-up` shows the legacy UI through Caddy + Swagger. |
| **M2** | WP3-a: `frontend/shared/**` core (C2) + `index.html` + `test_security_static.py` passing on it | static test green |
| **M3** | In parallel: WP2 screens (login, board, approvals, shipment, timeline, gate, escalations); WP3 driver, track, lead screens; WP1-b: the remaining N/M endpoints, implemented in the order WP2 and WP3 need them (shipment view, tracking-id, `*_local`, gate card, escalations view, customers, prices `current`, cases stats); WP4-b: Terraform. | Each screen's tests green against the in-process harness |
| **M4** | WP4: `test_security_csrf.py`, the 401 tests, compose-mode run of the whole `tests/frontend` | all green, in-process and against compose |
| **M5** | WP4: redirect each passed screen in `legacy-redirects.caddy` (one PR per batch) | full suite green after each batch |
| **M6** | WP1: legacy off, alias removed, `src/setuhaul/web/` → `archive/legacy-web/`, old tests deleted or repointed per §7. WP4: `default_route=web`, Caddy catch-all redirect. | full suite + `tests/e2e` + `INTEGRITY_TEST_REPETITIONS=100 pytest -m integrity_gate` + `terraform validate` (if installed) + local smoke |

## 10. What NOT to touch
- `SetuHaul_Data_Package/`, `.env`, `migrations/`, `CLAUDE.md`, and the architecture docs (a Haiku pass comes later, §12).
- Capacity / feasibility / facility / scheduling / waitlist / agent / tools / guards / prompts: no rule moves and no signature changes. The front end holds no booking, stage or priority logic. It shows api fields, and its buttons call endpoints.
- Sweeper and relay.
- Do not weaken any existing test. They are deleted only per §7.

## 11. Risks
- **Missed behaviour while rewriting from scratch** (a field, a message, a refusal). Mitigation: the §6 map, the R-tests, and each new test naming the old test it replaces. Legacy stays reachable until its screen passes.
- **Contract churn** between WP1 and the front end. Mitigation: OpenAPI first (C1), the snapshot test, and changes only through the lead.
- **XSS now depends on JS discipline.** Mitigation: CSP with no inline script, the banned-API grep, and the XSS payload tests.
- **Proxy trust misconfiguration** breaks lockouts or allows spoofing. Mitigation: fixed Caddy IP, the VPC CIDR on AWS, security groups from the ALB only, and the R9 test.
- **Cross-origin mode** needs HTTPS for `SameSite=None; Secure`. It is for local dev only; the demo and AWS are same-origin.
- **Playwright on Windows:** if the install fails, see the §8 fallback.
- **No git:** M6 archives the legacy code rather than deleting it.
- **`SESSION_SECRET`** also keys tracking-id hashing and, unless `SECRET_BOX_KEY` is set, the encrypted copies of handover codes and tracking ids ops can view (Q14). Do not change its value.

## 12. Doc updates for the later Haiku pass (do not edit now)
- `setuhaul-architecture.md` **and** the copies embedded in `setuhaul-architecture.html`:
  - the deployment diagram (§1);
  - a sequence diagram "driver message: phone JS → api → graph → api → phone";
  - a same-origin vs cross-origin caption.
- `setuhaul-architecture-detailed.md`:
  - web (static) vs api responsibilities and secrets;
  - the §2 table;
  - the new settings in "Proposed defaults";
  - the ALB rules and `default_route`.
- Dev plan `.md` + `.html`:
  - block B16 (merge steps M1–M6, the R-tests);
  - screens now at `/app/...` in `frontend/`;
  - Playwright.
- `deploy-runbook.md`: two images (`api`, `web` Caddy), the web task has no secrets, the Swagger toggle, `FORWARDED_ALLOW_IPS`, `default_route`.
- `runbook.md`: local ports, the Playwright install, compose-mode tests.
- `handoff.md`, `progress.md`, and `open-questions.md` (Q14–Q16 = §13 with the answers).
- Suggest, with user approval, a `CLAUDE.md` "Fixed stack" line: "UI = static `frontend/` (plain ES modules) served by Caddy; browser calls the FastAPI `api` at `/api/v1`; only `api` and the workers have DB access."

## 13. Questions for the user (defaults used until answered)
1. **Swagger on AWS:** enable `/api/docs` in the deployed demo? Default: **off in production**, on locally.
2. **Playwright:** OK to install `pytest-playwright` + Chromium (about 150 MB) on this machine? Default: **yes**. If the install fails, the browser tests skip and the api + static checks gate.
3. **Retiring legacy code:** there is no git, so move `src/setuhaul/web/` to `archive/legacy-web/` (default) rather than deleting it?
