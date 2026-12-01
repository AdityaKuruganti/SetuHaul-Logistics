# SetuHaul

SetuHaul is a delay-exception chatbot for truck drivers, plus a dock-capacity system that can never double-book. Drivers report delays and ask for slot options in a chat; the code decides feasibility, holds and bookings, and the LLM only handles the conversation. Ops confirms every booking. An ops console runs the gate and docks, and a read-only customer tracking portal shows each customer its own confirmed windows. This is an FDE challenge project.

## Prerequisites

- Windows with Docker Desktop (or any Docker with Compose v2)
- Python 3.14 (`py -3.14`); `pyproject.toml` allows 3.12 and newer

## Setup

```powershell
# 1. Start PostgreSQL 16 (host port 5433)
docker compose up -d

# 2. Create the virtual environment and install the package with dev extras
py -3.14 -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"

# 3. Optional: copy the local defaults (the code works without it)
copy .env.example .env
```

## One command: fresh migrated and seeded dev DB

```powershell
.venv\Scripts\python -m setuhaul.cli reset-db --yes
```

This drops and recreates the database named in `DATABASE_URL` (`setuhaul`), runs `alembic upgrade head`, loads the supplied SQLite snapshot, and runs the order checks. `--yes` is required because the dev DB name does not end in `_test`. Any data in the dev DB is lost. The CLI also has `migrate`, `seed` and `run-checks` subcommands.

To re-run the order checks for every shipment without resetting the DB:

```powershell
.venv\Scripts\python -m setuhaul.cli run-checks
```

To set or reset the password of an existing console user (revokes their open sessions; prompts twice, or reads `SETUHAUL_USER_PASSWORD`):

```powershell
.venv\Scripts\python -m setuhaul.cli set-password --username ops1
```

## Running tests

```powershell
.venv\Scripts\python -m pytest
```

Tests run against real PostgreSQL (`TEST_DATABASE_URL`, database `setuhaul_test`). The container must be running. The test database is created by `docker/init-test-db.sql`, which Postgres runs only when the volume is first created. If `setuhaul_test` is missing, recreate the volume with `docker compose down -v` and then `docker compose up -d`. That command also deletes the dev data.

## Configuration

- `src/setuhaul/config.py` (`Settings`) is the source of truth for every setting. Values come from environment variables or `.env`.
- `.env.example` lists the local defaults: database URLs, connection pool, tracing exporter, and the hold TTL and other timers. It does not list every threshold: slot size and run length, the driver daily slot cap and the ranking weights are set in `config.py` (or by env variables of the same names).
- Timers and thresholds (hold TTL, alerts, gaps, expiries) are proposals to confirm with the client. Their proposed values are in the "Proposed defaults" table in `docs/architecture/setuhaul-architecture-detailed.md`.
- Never commit a `.env` with secrets.

## Project layout

```
SetuHaul-Logistics/
  CLAUDE.md                  project guide (read first)
  docker-compose.yml         PostgreSQL 16, host port 5433
  docker/init-test-db.sql    creates the setuhaul_test database
  .env.example               local defaults and thresholds
  pyproject.toml             dependencies and pytest config
  alembic.ini, migrations/   0001 supplied schema, 0002 new tables, 0003 orders and pickups
  src/setuhaul/              config, db, clock, tracing, metering, pricing,
                             repositories/, seed/loader.py, cli.py
                             orders/ (feed import, order checks), pickups/,
                             escalations.py, feasibility/ (pure rules, engine,
                             read-only facts), eta/ (ETA estimate)
  tests/                     pytest, real PostgreSQL
  docs/architecture/         architecture, detailed design, development plan
  docs/dev/                  runbooks (ops, deploy)
  dev-artifacts/             build briefs, handoff notes, samples (not needed to build or run)
  SetuHaul_Data_Package/     supplied SQLite snapshot, schema and seed SQL (do not modify)
```

## Library versions

Installed in `.venv` when the submission was prepared (`pip list`); `pyproject.toml` holds the minimums.

| Component | Version used | Minimum in `pyproject.toml` |
|---|---|---|
| Python | 3.14.6 | 3.12 |
| FastAPI | 0.165.0 | 0.115 |
| Uvicorn | 0.54.0 | 0.30 |
| SQLAlchemy (Core) | 2.1.9 | 2.0.30 |
| Alembic | 1.20.1 | 1.13 |
| psycopg (+ binary, pool) | 3.3.9 (pool 3.3.3) | 3.2 |
| LangGraph | 1.2.24 | 1.0 |
| langgraph-checkpoint-postgres | 3.2.1 | 3.0 |
| langchain-core | 1.8.5 | 1.0 |
| Pydantic / pydantic-settings | 2.14.4 / 2.16.3 | pydantic-settings 2.4 |
| boto3 (Bedrock) | 1.44.12 | 1.34 |
| httpx | 0.28.1 | 0.27 |
| cryptography | 50.0.2 | 42 |
| Jinja2 / itsdangerous / python-multipart | 3.1.6 / 2.2.0 / 0.0.34 | 3.1 / 2.2 / 0.0.9 |
| OpenTelemetry SDK | 1.45.2 | 1.27 |
| Gradio (driver chat, extra `driver`) | 6.32.0 | 5.0 |
| pytest / Playwright (dev, extra `browser`) | 9.2.0 / 1.65.2 | 8.0 / 1.45 |
| PyYAML (e2e scenarios) | 6.0.4 | not pinned |
| PostgreSQL image | `postgres:16` | |
| OTel collector image | `otel/opentelemetry-collector:0.110.0` | |
| Caddy image (web) | `caddy:2.8-alpine` | |
| App images | `python:3.14-slim` (api), `python:3.12-slim` (driver chat) | |
| Terraform / AWS provider | >= 1.6 / `~> 5.60` (random provider `~> 3.6`); RDS PostgreSQL 16 | |

## Submission pack

Reviewers start at [docs/submission/submission-pack.md](docs/submission/submission-pack.md).

## Deploy to AWS

Terraform (`infra/terraform`) builds the whole stack on AWS: VPC, ALB, ECS Fargate (api, web, driver chat, sweeper), RDS Postgres 16, ECR, Secrets Manager, and Amazon Bedrock as the LLM through the task role. The helper scripts are `scripts/bedrock-models.*`, `scripts/aws-build-push.*` and `scripts/aws-task.*` (PowerShell and bash). Follow [docs/dev/deploy-runbook.md](docs/dev/deploy-runbook.md) step by step; you run `terraform apply` yourself.

## Documentation

- Architecture (diagrams first): [docs/architecture/setuhaul-architecture.md](docs/architecture/setuhaul-architecture.md) and the [HTML version](docs/architecture/setuhaul-architecture.html)
- Architecture (rationale, tables, proposed defaults): [docs/architecture/setuhaul-architecture-detailed.md](docs/architecture/setuhaul-architecture-detailed.md)
- Development plan (blocks B1 to B15, the B16 and B17 work items, phases, exit gates): [docs/architecture/setuhaul-dev-plan.md](docs/architecture/setuhaul-dev-plan.md)
- Runbooks: [docs/dev/runbook.md](docs/dev/runbook.md), [docs/dev/deploy-runbook.md](docs/dev/deploy-runbook.md)
- Build briefs and status (working material): [dev-artifacts/](dev-artifacts/), starting with [dev-artifacts/handoff/progress.md](dev-artifacts/handoff/progress.md)
