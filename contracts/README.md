# SetuHaul API v1 contract

`openapi-v1.json` is generated from the live app (`python -m setuhaul.cli openapi > contracts/openapi-v1.json`);
`tests/test_b16_openapi_snapshot.py` fails if it is stale. Field names in it are binding. Need a field? Ask the lead.
Live docs: `/api/docs`, `/api/openapi.json` (on in every environment, `api_docs_enabled=false` switches them off).
All paths below are under `/api/v1`. Every route has a response model (the model name is in the JSON file).

## Endpoints (55 paths)
- Public: `GET /config` (poll seconds, driver texts, `messages` = result code -> sentence, `enums`, `trace_cost_roles`),
  `POST /auth/login`, `POST /driver/signin`, `POST /portal/track`; root `GET /healthz`, `GET /readyz`.
- Auth: `POST /auth/logout`, `GET /auth/me`.
- Ops (roles OPS, OPS_LEAD; STAFF only where noted):
  `GET /ops/facilities` (STAFF: own only), `GET /ops/board` (STAFF ok), `POST /ops/pickups`,
  `GET /ops/approval-queue`, `POST /ops/bookings/book-initial`, `/{claim_id}/confirm|reject|assign-dock|reroute`,
  `GET /ops/views/shipment/{id}`, `POST /ops/shipments/{id}/handover-code`, `POST /ops/shipments/{id}/tracking-id`,
  `GET /ops/timeline?facility_id&day`, `GET /ops/priority/{id}/proposals`, `POST /ops/priority/reschedule`,
  `GET /ops/facility/{id}/gate`, `GET /ops/facility/find`, `GET /ops/views/gate-card/{shipment_id}?facility_id`
  (all three STAFF ok), `POST /ops/facility/steps|steps/undo|unexpected-truck` (STAFF ok),
  `GET /ops/views/escalations?facility_id&trigger`, `GET /ops/escalations`, `POST /ops/escalations/{id}/take|resolve`,
  `POST /ops/threads/{id}/takeover|release|messages`, imports and `POST /ops/slots/generate`.
- Lead roles (`config.trace_cost_roles`, default OPS_LEAD): `GET /ops/traces/requests|requests/{id}|chat/{id}|orders/{id}|panel|cases`,
  `GET /ops/costs/summary|metrics|orders/{id}|prices`, `POST /ops/costs/prices`, `GET /ops/customers`.
- Driver: `POST /driver/signout`, `GET /driver/me`, `GET /driver/chat`, `POST /driver/messages`,
  `GET /driver/threads/{id}/messages`.
- Stubs: none. Everything is implemented.

## Auth, CSRF, cookies
- Browser: sign in; the api sets the HttpOnly `setuhaul_session` cookie plus a readable CSRF cookie
  (`setuhaul_csrf` for ops, `setuhaul_driver_csrf` for drivers); the body also has `csrf_token`. `GET /auth/me` and
  `GET /driver/me` re-set the CSRF cookie (use them on page load). Send `X-CSRF-Token: <token>` on every POST; the api
  compares it with the token inside the signed session (the cookie is only a courier). Missing/wrong -> 403 `CSRF_FAILED`.
- Ops and driver sessions are separate keys of the same cookie. 401 `UNAUTHENTICATED` -> go to the login page.
- Customer: no session. `POST /portal/track {"tracking_id": "..."}`; the id is never in a URL. Same 404 `NOT_FOUND` for every
  bad id, 429 `TOO_MANY_LOOKUPS`. Success is the allow-listed journey only.
- Non-browser callers (e.g. a Gradio server): send `Authorization: Bearer <value of the setuhaul_session cookie from sign-in>`.
  CSRF is not required for bearer requests. The real client IP is taken only from `X-Forwarded-For` of a peer listed in
  `FORWARDED_ALLOW_IPS` (uvicorn `--proxy-headers`); a trusted caller forwards its user's IP that way, anyone else is ignored.
- Same-origin is primary. Cross-origin: `CORS_ALLOWED_ORIGINS` (exact origins, JSON list), `COOKIE_CROSS_SITE=true`
  (SameSite=None; Secure). Unsafe request with an `Origin` that is neither the api's own host nor allowed -> 403 `ORIGIN_REFUSED`.

## Headers
- `Idempotency-Key` (<=128 chars) is required on ops commands; one per form render, reuse on resubmit. Missing -> 400
  `IDEMPOTENCY_KEY_REQUIRED`. Same key + different request -> 409 `IDEMPOTENCY_KEY_REUSED`.
- `traceparent` (W3C) is continued when well formed; `X-Request-ID` echoed (or generated) on every response.
- `no-store` on handover-code, tracking-id, shipment view, driver chat/me/signin, portal track.

## Errors
- Transport errors (401/403/404/422/429/500 raised by the api): `application/problem+json`
  `{type, title, status, outcome, reasons[], request_id}`. 422 reasons are `field: message`, values are never echoed.
- Service refusals (e.g. 409 `WINDOW_TAKEN`, 422 `NOT_FEASIBLE`, 403 `NOT_YOUR_FACILITY`) keep the command body
  `{outcome, reasons[], detail, ...}` (`CommandResult`). Driver signin 401/429 bodies are `{outcome}`.
  Read `outcome` (and `reasons`) from either shape; map it to text with `/config` `messages`.
- Handover code: in `detail.code` of the first answer only. Tracking id: `tracking_id` of the first answer only (null on replay).

## Local times
`POST /ops/pickups` takes `departure_ts` or `departure_local`; `POST /ops/facility/steps` takes `event_ts` or `event_local`
(`YYYY-MM-DDTHH:MM`, read in the facility zone; send `facility_id`); traces/costs take `start_local`/`end_local`
(read in `default_timezone`). Money is always a string.

## Driver chat card
`GET /driver/chat` returns `card.state` (NONE, HELD, REQUESTED, CONFIRMED, IN_PROGRESS, ...). Only CONFIRMED / IN_PROGRESS may be
worded "confirmed". Messages carry `sender`, `who`, `mine`, `ts`; `option_buttons` shows when the last bot message offers options.
