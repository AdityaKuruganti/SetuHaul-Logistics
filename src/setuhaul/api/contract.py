"""The published API contract (B16): `contracts/openapi-v1.json`, generated from the live FastAPI app so it cannot
drift. `python -m setuhaul.cli openapi > contracts/openapi-v1.json` writes it; tests/test_b16_openapi_snapshot.py fails
when the file and the app differ. Changing the file is a deliberate act (announce it to the lead)."""
from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import create_engine

CONTRACT_PATH = Path(__file__).resolve().parents[3] / "contracts" / "openapi-v1.json"


def build_openapi() -> dict:
    from setuhaul.api.app import create_app
    from setuhaul.config import Settings
    # no database is touched: the engine is lazy, and the schema does not depend on any setting
    app = create_app(engine=create_engine("postgresql+psycopg://contract:contract@localhost:1/contract"),
                     settings=Settings(_env_file=None, app_env="development", legacy_html_enabled=False,
                                       cors_allowed_origins=[], api_docs_enabled=True))
    return app.openapi()


def render_openapi() -> str:
    return json.dumps(build_openapi(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
