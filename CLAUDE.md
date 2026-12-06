# SetuHaul — project guide

Delay-exception chatbot for truck drivers plus a dock-capacity system that can never double-book, with an ops console and a customer tracking portal. FDE challenge project.

## Source of truth (read before changing anything)

| What | Where |
|---|---|
| Architecture (diagrams) | `docs/architecture/setuhaul-architecture.md` + `.html` |
| Architecture (rationale, tables, defaults) | `docs/architecture/setuhaul-architecture-detailed.md` |
| Development plan (blocks B1–B14, phases 0–5, screens, exit gates) | `docs/architecture/setuhaul-dev-plan.md` + `.html` |
| Brief | `dev-artifacts/reference/21182870-SetuHaul_Logistics_FDE_Challenge_Project_Brief (1).pdf` |
| Data | `SetuHaul_Data_Package/` (SQLite snapshot, schema + seed SQL, data dictionary, ER diagram) |

Design comes only from the brief and the data package. Decisions in these docs were made by the user; don't re-open them — ask if something seems wrong.

## How to build

- Follow the dev plan **in order**: Phase 0 (B1) → 1 (B2–B4) → 2 (B5–B7) → 3 (B8–B9) → 4 (B10, B11, B13) → 5 (B12, B14).
- One block at a time. A block is done only when its **"Done when"** in the dev plan passes as automated tests.
- Fixed stack: **PostgreSQL** (system of record), **LangGraph** (chatbot), provider-agnostic LLM adapter. Everything else (web framework, front-end, test runner): confirm with the user before B1 if not already stated.
- Seed PostgreSQL from `SetuHaul_Data_Package/setuhaul_freight_operations.db`; keep supplied table and column names.
- Custom agents in `.claude/agents/`: `dev-worker` (one scoped task with tests), `dev-fixer` (small fixes), `doc-writer`, `scout`.

## Rules that must hold in code

- **Code decides capacity, never the LLM.** Feasibility, holds, bookings, priority moves live in plain code (B2–B6). LangGraph nodes and prompts contain no booking rules; only the `agent` node calls the LLM.
- **No double booking:** one DB transaction per claim, row lock + partial unique index (one active claim per slot), idempotency keys, ops changes use the same locked path. The concurrency integrity test (N parallel holds → exactly 1 HELD) must stay green.
- **Ops confirms every booking.** Showing options reserves nothing; a pick is a 10-min hold. Nothing is "confirmed" to a driver or customer until ops confirms.
- **Cancel:** swap by default; cancel-only needs an explicit YES checked in code (token, 5 min).
- **Priority** comes from planning at order creation; ops never sets it. Missing → default NORMAL, flag `PRIORITY_DEFAULTED`; such a booking is never moved for another load.
- **Priority reschedule:** ops only; moved driver always gets a confirmed alternative in the same transaction; at gate / under 60 min only with a written reason; max one move per booking per day.
- **Facility stages:** gate / dock staff (or ops) own the official record via the Gate and docks screen. Driver reports (`report_facility_status`) are stored beside it and **never move a stage**.
- **Customer portal** is read-only, scoped to the user's own customer, shows only confirmed windows, and never exposes driver, truck, priority, chat, escalations or other customers' orders.
- **Trace and meter from day one:** pass `shipment_id` as the trace id through every component, graph run, tool call and notification; emit spans and `usage_events`. Prices live in the versioned `price_book`, never in code. No message text or personal data in usage events.
- **Timers and thresholds** (hold TTL, alerts, gaps, expiries) are proposals to confirm with the client: make them configuration, not constants. Values are in the detailed doc's "Proposed defaults".
- **Hard delete of a shipment:** OPS and OPS_LEAD only; the typed shipment id and a written reason are required; one transaction frees its slots and removes its rows; a tombstone stops the seed loader from re-creating it; the audit row is kept.
- **Driver daily slot cap** (`driver_daily_slot_cap`, default 8 slots per driver per facility-local day; 0 or none = off) is enforced in code inside the locked claim path, never by the LLM.

## Keeping docs in sync

If the design changes, update together: `setuhaul-architecture.md`, `setuhaul-architecture.html` (it embeds its **own copy** of every Mermaid diagram), `setuhaul-architecture-detailed.md`, and the dev plan `.md` + `.html` where blocks, screens or tests are affected. The user prefers diagrams first, short captions, prose in the detailed doc.
