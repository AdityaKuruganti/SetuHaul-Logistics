"""CLI: python -m setuhaul.cli reset-db [--yes] | migrate | seed  [--url URL].

Dev one-liner: python -m setuhaul.cli reset-db --yes   (the dev DB name does not end in _test)."""
from __future__ import annotations

import argparse
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from setuhaul.clock import Clock, SystemClock
from setuhaul.config import get_settings
from setuhaul.orders.checks import run_all_checks
from setuhaul.seed.loader import seed
from setuhaul.tracing import init_tracing

ROOT = Path(__file__).resolve().parents[2]


def alembic_config(url: str) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.attributes["url"] = url
    return cfg


def migrate(url: str, revision: str = "head") -> None:
    command.upgrade(alembic_config(url), revision)


def downgrade(url: str, revision: str = "base") -> None:
    command.downgrade(alembic_config(url), revision)


def database_name(url: str) -> str:
    return make_url(url).database


def _admin_engine(url: str):
    return create_engine(make_url(url).set(database="postgres"), isolation_level="AUTOCOMMIT")


def drop_database(url: str) -> None:
    name = database_name(url)
    quoted = '"' + name.replace('"', '""') + '"'
    admin = _admin_engine(url)
    with admin.connect() as conn:
        conn.execute(
            text("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                 "WHERE datname = :n AND pid <> pg_backend_pid()"),
            {"n": name},
        )
        conn.execute(text(f"DROP DATABASE IF EXISTS {quoted}"))
    admin.dispose()


def recreate_database(url: str) -> None:
    """Drop and create the target database (connects to the maintenance DB 'postgres')."""
    name = database_name(url)
    admin = _admin_engine(url)
    quoted = '"' + name.replace('"', '""') + '"'
    with admin.connect() as conn:
        conn.execute(
            text("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                 "WHERE datname = :n AND pid <> pg_backend_pid()"),
            {"n": name},
        )
        conn.execute(text(f"DROP DATABASE IF EXISTS {quoted}"))
        conn.execute(text(f"CREATE DATABASE {quoted}"))
    admin.dispose()


def reset_db(url: str, clock: Clock | None = None, yes: bool = False) -> dict[str, int]:
    """Drop + create the database, migrate to head, seed. Returns rows inserted per table.
    Refuses to drop a database whose name does not end in _test unless yes=True."""
    if not yes and not (database_name(url) or "").endswith("_test"):
        raise RuntimeError(
            f"refusing to drop database {database_name(url)!r}: name does not end in _test (pass --yes)"
        )
    recreate_database(url)
    migrate(url)
    engine = create_engine(url)
    try:
        clock = clock or SystemClock()
        counts = seed(engine, clock=clock)
        counts.update({f"order_checks_{k}": v for k, v in run_all_checks(engine, clock).items()})  # B2
        return counts
    finally:
        engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="setuhaul.cli")
    parser.add_argument("command", choices=["reset-db", "migrate", "seed", "run-checks", "generate-slots", "check-bookings", "sweeper", "relay", "create-user", "set-password", "serve", "price-book", "prune-traces", "check-invariants", "openapi"])
    parser.add_argument("rest", nargs="*", help="price-book: `load <csv>`, `reset <csv> --yes` or `list`")
    parser.add_argument("--facility", default="all", help="generate-slots: facility id or 'all'")
    parser.add_argument("--from", dest="from_date", default=None, help="generate-slots: first local date (YYYY-MM-DD) or 'today' (each facility's local date)")
    parser.add_argument("--days", type=int, default=1, help="generate-slots: number of days")
    parser.add_argument("--interval", type=float, default=None,
                        help="sweeper / relay: seconds between passes (default: SWEEPER_INTERVAL_S / RELAY_INTERVAL_S setting)")
    parser.add_argument("--once", action="store_true", help="sweeper / relay: run one pass and exit")
    parser.add_argument("--username", default=None, help="create-user / set-password: login name")
    parser.add_argument("--role", default=None, choices=["OPS", "OPS_LEAD", "STAFF"], help="create-user: role")
    parser.add_argument("--display-name", default=None, help="create-user: name shown in the console")
    parser.add_argument("--password", default=None,
                        help="create-user / set-password: password (default: SETUHAUL_USER_PASSWORD env var, else prompted; "
                             "set-password asks twice)")
    parser.add_argument("--host", default="127.0.0.1", help="serve: bind address")
    parser.add_argument("--port", type=int, default=8000, help="serve: port")
    parser.add_argument("--url", default=None, help="database URL (default: DATABASE_URL setting)")
    parser.add_argument("--yes", action="store_true",
                        help="allow reset-db to drop a database whose name does not end in _test")
    args = parser.parse_args(argv)
    if args.command == "openapi":  # B16: the /api/v1 contract on stdout (no database, nothing else printed)
        import sys

        from setuhaul.api.contract import render_openapi
        sys.stdout.buffer.write(render_openapi().encode("utf-8"))
        return 0
    init_tracing()
    url = args.url or get_settings().database_url
    if args.command == "reset-db":
        try:
            counts = reset_db(url, yes=args.yes)
        except RuntimeError as exc:
            print(f"error: {exc}")
            return 2
        print("reset-db complete:", counts)
    elif args.command == "migrate":
        migrate(url)
        print("migrated to head")
    elif args.command == "generate-slots":  # B4.1
        from datetime import date as _date
        from setuhaul.slots.generator import generate_slots
        if not args.from_date:
            print("error: generate-slots needs --from YYYY-MM-DD")
            return 2
        engine = create_engine(url)
        with engine.begin() as conn:
            ids = (conn.execute(text("SELECT facility_id FROM facilities WHERE active_flag ORDER BY 1")).scalars().all()
                   if args.facility == "all" else [args.facility])
            for fid in ids:
                if args.from_date == "today":  # the facility's own local date (idempotent: filled dock-days are skipped)
                    from zoneinfo import ZoneInfo

                    from setuhaul.feasibility.facts import load_facility
                    fac = load_facility(conn, fid)
                    start = SystemClock().now().astimezone(ZoneInfo(fac.timezone)).date() if fac else _date.today()
                else:
                    start = _date.fromisoformat(args.from_date)
                print(fid, generate_slots(conn, SystemClock(), fid, start, args.days))
        engine.dispose()
    elif args.command == "check-invariants":  # B12: exit 1 on any violation (reused by the B15 smoke test)
        from setuhaul.hardening import format_violations, system_invariants
        engine = create_engine(url)
        with engine.connect() as conn:
            found = system_invariants(conn)
        engine.dispose()
        print(format_violations(found))
        return 1 if found else 0
    elif args.command == "check-bookings":  # B4.1: bookings that no longer fit the current rules
        from setuhaul.capacity.report import booking_fit_report, format_report
        engine = create_engine(url)
        with engine.connect() as conn:
            print(format_report(booking_fit_report(conn, SystemClock().now())))
        engine.dispose()
    elif args.command == "sweeper":  # B5: timers, alerts, waiting-list offers
        from setuhaul.db import make_engine
        from setuhaul.sweeper import run_forever
        engine = make_engine(url)
        from setuhaul.traces.setup import enable_tracing
        enable_tracing(engine, get_settings())  # B14a: spans -> trace_spans, SQL timing per request
        try:
            run_forever(engine, get_settings(), interval_s=args.interval, max_sweeps=1 if args.once else None)
        except KeyboardInterrupt:
            pass
        finally:
            engine.dispose()
    elif args.command == "relay":  # B11: outbox relay (driver chat + fake consignee email)
        from setuhaul.db import make_engine
        from setuhaul.notify.relay import run_relay_forever
        from setuhaul.portal.tracking import register as register_tracking_ids
        register_tracking_ids()  # B13: consignee messages carry a real tracking id (first message creates it)
        engine = make_engine(url)
        from setuhaul.traces.setup import enable_tracing
        enable_tracing(engine, get_settings())
        try:
            run_relay_forever(engine, get_settings(), interval_s=args.interval, max_passes=1 if args.once else None)
        except KeyboardInterrupt:
            pass
        finally:
            engine.dispose()
    elif args.command == "create-user":  # B7: console account (--facility is the staff member's facility)
        import getpass
        import os
        from setuhaul.auth import create_user
        if not args.username or not args.role:
            print("error: create-user needs --username and --role (and --facility for STAFF)")
            return 2
        password = args.password or os.environ.get("SETUHAUL_USER_PASSWORD") or getpass.getpass("Password: ")
        facility = None if args.facility == "all" else args.facility
        engine = create_engine(url)
        try:
            with engine.begin() as conn:
                user = create_user(conn, SystemClock(), username=args.username, password=password, role=args.role,
                                   display_name=args.display_name, facility_id=facility)
        except (ValueError, Exception) as exc:  # noqa: BLE001 - report a clean message (duplicate user, bad role, ...)
            print(f"error: {str(exc).splitlines()[0]}")
            return 2
        finally:
            engine.dispose()
        print(f"created user {user.username} ({user.role}) id={user.user_id}")
    elif args.command == "set-password":  # set / reset the password of an existing console user
        import getpass
        import os
        from setuhaul.auth import set_password
        if not args.username:
            print("error: set-password needs --username")
            return 2
        password = args.password or os.environ.get("SETUHAUL_USER_PASSWORD")
        if not password:
            password = getpass.getpass("New password: ")
            if getpass.getpass("Repeat new password: ") != password:
                print("error: passwords do not match")
                return 2
        engine = create_engine(url)
        try:
            with engine.begin() as conn:
                user = set_password(conn, SystemClock(), username=args.username, password=password)
        except (ValueError, Exception) as exc:  # noqa: BLE001 - clean message (unknown user, empty/short password)
            print(f"error: {str(exc).splitlines()[0]}")
            return 2
        finally:
            engine.dispose()
        print(f"password updated for {user.username} ({user.role})")
    elif args.command == "serve":  # B7: the ops console + API
        import uvicorn
        from setuhaul.api import create_app
        from setuhaul.traces.setup import enable_tracing
        app = create_app()
        enable_tracing(app.state.engine, get_settings())  # B14a: spans -> trace_spans, SQL timing per request
        app.state.tracing_enabled = True  # the driver chat entry point must not enable it a second time
        uvicorn.run(app, host=args.host, port=args.port)
    elif args.command == "price-book":  # B14a: versioned prices from a data file
        from setuhaul.costs import price_book as pb
        engine = create_engine(url)
        try:
            if args.rest[:1] == ["load"] and len(args.rest) == 2:
                with engine.begin() as conn:
                    print("loaded price rows:", pb.load_csv(conn, args.rest[1]))
            elif args.rest[:1] == ["reset"] and len(args.rest) == 2:
                if not args.yes:
                    print("refusing: price-book reset deletes ALL price rows; add --yes")
                    return 2
                from setuhaul.ledger import write_audit
                with engine.begin() as conn:
                    deleted, loaded = pb.reset_from_csv(conn, args.rest[1])
                    write_audit(conn, SystemClock(), action="PRICE_BOOK_RESET", entity_type="price_book",
                                entity_id="all", shipment_id=None, actor_type="SYSTEM", actor_ref="cli",
                                after={"deleted": deleted, "loaded": loaded})
                print(f"price book reset: deleted {deleted}, loaded {loaded}")
            elif args.rest[:1] == ["list"]:
                with engine.connect() as conn:
                    for r in pb.list_prices(conn):
                        print(r["unit"], r["provider"] or "-", r["model"] or "-", r["channel"] or "-", r["unit_price"],
                              "per", r["per_quantity"], r["currency"], r["effective_from"].isoformat(),
                              r["effective_to"].isoformat() if r["effective_to"] else "open")
            else:
                print("usage: price-book load <csv> | price-book reset <csv> --yes | price-book list")
                return 2
        except Exception as exc:  # noqa: BLE001 - clean message for a bad file / an overlapping version
            print(f"error: {str(exc).splitlines()[0]}")
            return 2
        finally:
            engine.dispose()
    elif args.command == "prune-traces":  # B14a: retention (spans 30 days, usage 13 months by default)
        from setuhaul.traces.queries import prune_spans, prune_usage
        engine = create_engine(url)
        with engine.begin() as conn:
            now = SystemClock().now()
            print("pruned spans:", prune_spans(conn, now), "usage events:", prune_usage(conn, now))
        engine.dispose()
    elif args.command == "run-checks":  # B2: order checks for every shipment
        engine = create_engine(url)
        print("order checks:", run_all_checks(engine, SystemClock()))
        engine.dispose()
    else:
        engine = create_engine(url)
        clock = SystemClock()
        print("seeded:", seed(engine, clock=clock))
        # Seeded orders are not bookable until they have a current order check (ORDER_CHECK_MISSING otherwise).
        # Idempotent: a new check row is written only when the outcome changed.
        print("order checks:", run_all_checks(engine, clock))
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
