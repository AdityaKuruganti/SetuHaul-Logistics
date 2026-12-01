"""Run the submission demo scenario (fake LLM, throwaway scratch database) and print its transcript.

Usage:  .venv\\Scripts\\python scripts\\demo_scenario.py
Needs the test PostgreSQL (docker compose up -d) and TEST_DATABASE_URL (defaults to the local compose test DB).
It creates and drops its own scratch database (<test db>_e2e_test); it never touches the dev or live database.
"""
import os
import sys
from pathlib import Path

root = Path(__file__).resolve().parents[1]
os.chdir(root)
os.environ.setdefault("TEST_DATABASE_URL", "postgresql+psycopg://setuhaul:setuhaul@localhost:5433/setuhaul_test")

import pytest  # noqa: E402

sys.exit(pytest.main(["-q", "-s", "-p", "no:cacheprovider", "tests/e2e/test_demo_scenario.py"]))
