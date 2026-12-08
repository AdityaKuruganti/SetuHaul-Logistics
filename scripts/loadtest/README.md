# SetuHaul load test

Isolated stack (`docker-compose.load.yml`, compose project `loadstk`): web :8200, api :8201, DB `setuhaul_load_test` on the
orbit-pg container (port 5543). It never touches the live DB `setuhaul` or the orbit containers.

## One-line run

    .venv\Scripts\python -m scripts.loadtest.run --label A --llm loadfake --orders 100 --drivers 100 --customers 100 --ops 2

What it does: resets the load DB, (re)starts the load stack with the chosen LLM, seeds orders / drivers / trucks / codes
through the ops API, then runs 100 drivers + 100 customers + 2 ops users + a resource monitor in parallel, drains, checks
integrity in the DB and rebuilds `docs/loadtest/setuhaul-load-test-report.md`.

| Flag | Meaning |
|---|---|
| `--llm loadfake` | deterministic stand-in LLM, 1.5-4 s latency per call (Run A). Needs `SETUHAUL_LOADFAKE_ENABLED=1` (set by the runner); refused otherwise and in production |
| `--llm openrouter` | the real free model from `.env` (Run B) |
| `--workers N` | uvicorn workers of the load api (default 2, as shipped) |
| `--keep-db` / `--no-restart` | skip the DB reset / the stack restart |

Sub-test of the default portal limiter: start the api with `TRACKING_LOOKUP_RATE_PER_MIN=10`, then
`python -m scripts.loadtest.ratelimit_probe`.

Passwords live in `scripts/loadtest/.secrets.json` (gitignored). Results: `docs/loadtest/results/<run id>/`.
Unit tests: `pytest tests/loadtest tests/test_loadfake_gate.py`.

Limits raised on the load stack only (all simulated users share one IP; real users do not): `TRACKING_LOOKUP_RATE_PER_MIN`
10 -> 100000, `HANDOVER_CLIENT_MAX_ATTEMPTS` 20 -> 1000 (counts failed sign-ins only). The driver message rate
(`driver_msg_rate_per_min`=10) is per driver and left at the default.
