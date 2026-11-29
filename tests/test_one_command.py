import subprocess
import sys
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text

from setuhaul.cli import reset_db
from setuhaul.config import get_settings
from setuhaul.seed.loader import SUPPLIED_TABLES, open_snapshot

ROOT = Path(__file__).resolve().parents[1]
_cfg = Config(str(ROOT / "alembic.ini"))
_cfg.set_main_option("script_location", str(ROOT / "migrations"))
HEAD = ScriptDirectory.from_config(_cfg).get_current_head()  # never edit per migration


def test_reset_db_one_command_gives_migrated_seeded_db(scratch_db):
    url = scratch_db("setuhaul_oneshot_test")
    result = subprocess.run(
        [sys.executable, "-m", "setuhaul.cli", "reset-db", "--url", url],
        cwd=ROOT, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    engine = create_engine(url)
    sq = open_snapshot()
    try:
        with engine.connect() as c:
            assert c.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == HEAD
            for table in SUPPLIED_TABLES:
                expected = sq.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                assert c.execute(text(f"SELECT count(*) FROM {table}")).scalar_one() == expected, table
    finally:
        sq.close()
        engine.dispose()


def test_reset_db_refuses_non_test_database_without_yes():
    dev_url = get_settings().database_url  # database name 'setuhaul': must be refused before any drop
    with pytest.raises(RuntimeError, match="refusing to drop"):
        reset_db(dev_url)
    result = subprocess.run(
        [sys.executable, "-m", "setuhaul.cli", "reset-db", "--url", dev_url],
        cwd=ROOT, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 2 and "refusing to drop" in result.stdout
