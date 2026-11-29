"""ASGI entry for multi-worker uvicorn: same wiring as `python -m setuhaul.cli serve` (app + span exporters)."""
from setuhaul.api import create_app
from setuhaul.config import get_settings
from setuhaul.tracing import init_tracing
from setuhaul.traces.setup import enable_tracing

init_tracing()
app = create_app()
enable_tracing(app.state.engine, get_settings())
