"""One call that turns on DB tracing for a process that owns an engine (the server, the sweeper, CLI jobs)."""
from __future__ import annotations

from sqlalchemy import Engine

from setuhaul.config import Settings, get_settings
from setuhaul.tracing import init_tracing
from setuhaul.traces.sqlhook import install_sql_hook


def enable_tracing(engine: Engine, settings: Settings | None = None) -> None:
    """Configure the exporters from settings (`db` now has an engine to write to) and hook SQL timing."""
    settings = settings or get_settings()
    init_tracing(settings, engine)
    install_sql_hook(engine)
