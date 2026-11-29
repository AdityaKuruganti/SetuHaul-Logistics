"""B16 R17 + routing table: the web image holds no Python, no database driver, no secrets (text checks on the Dockerfile,
compose and Caddyfile; no Docker needed), and the Caddyfile routes as the brief says."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WEB_DOCKERFILE = (ROOT / "docker" / "web.Dockerfile").read_text(encoding="utf-8")
CADDYFILE = (ROOT / "docker" / "Caddyfile").read_text(encoding="utf-8")
COMPOSE = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
ENTRYPOINT = (ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")


def instructions(dockerfile: str) -> list[str]:
    return [ln.strip() for ln in dockerfile.splitlines() if ln.strip() and not ln.strip().startswith("#")]


def test_web_image_is_caddy_only_with_exactly_three_copies():
    lines = instructions(WEB_DOCKERFILE)
    froms = [ln for ln in lines if ln.upper().startswith("FROM ")]
    assert froms == ["FROM caddy:2.8-alpine"], froms
    copies = [ln for ln in lines if ln.upper().startswith("COPY ")]
    assert copies == ["COPY docker/Caddyfile docker/legacy-redirects.caddy /etc/caddy/", "COPY frontend/ /srv/"], copies


def test_web_image_has_no_python_database_or_secret_instructions():
    text = "\n".join(instructions(WEB_DOCKERFILE)).lower()
    for bad in ("python", "pip ", "psycopg", "database_url", "session_secret", "openrouter", "apk add", "src/", "migrations",
                "setuhaul_data_package", ".env", "secret", "password"):
        assert bad not in text, f"web.Dockerfile mentions {bad!r}"
    assert not re.search(r"^\s*(ARG|ENV)\s+\w*(SECRET|PASSWORD|KEY|TOKEN|DATABASE)", WEB_DOCKERFILE, re.I | re.M)


def _service_block(name: str) -> str:
    m = re.search(rf"^  {name}:.*?(?=^  \S|^\S)", COMPOSE, re.S | re.M)
    assert m, f"service {name} not found in docker-compose.yml"
    return m.group(0)


def test_compose_web_service_has_no_env_file_no_app_environment_no_db():
    block = _service_block("web")
    assert "docker/web.Dockerfile" in block
    assert "env_file" not in block and "<<: *app" not in block and "<<: *appenv" not in block
    assert "postgres" not in block.lower().replace("setuhaul-postgres", "")
    env = re.search(r"environment:\n((?:      .*\n)+)", block)
    assert env and [ln.split(":")[0].strip() for ln in env.group(1).splitlines()] == ["API_UPSTREAM"], block
    assert "172.28.0.10" in block and "${WEB_PORT:-8000}:8000" in block


def test_compose_api_trusts_only_the_fixed_proxy_address():
    block = _service_block("api")
    assert "APP_ROLE: api" in block
    assert "FORWARDED_ALLOW_IPS: ${FORWARDED_ALLOW_IPS:-172.28.0.10,172.28.0.11}" in block  # Caddy + driver-chat only
    assert re.search(r"subnet:\s*172\.28\.0\.0/16", COMPOSE)
    assert "*" not in re.findall(r"FORWARDED_ALLOW_IPS.*", COMPOSE)[0]
    assert "${API_PORT:-8001}:8000" in block


def test_only_api_and_workers_get_the_application_environment():
    for name in ("api", "migrate", "sweeper", "relay"):
        assert "<<: *app" in _service_block(name), name
    assert "DATABASE_URL" in COMPOSE.split("services:")[0]  # defined once, in the shared anchor only


def test_entrypoint_has_an_api_branch_and_no_python_web_role():
    assert re.search(r"api\|all\)", ENTRYPOINT) and "web" not in ENTRYPOINT.replace("Caddy", "")
    assert 'APP_ROLE="${APP_ROLE:-api}"' in ENTRYPOINT
    assert '--forwarded-allow-ips="${FORWARDED_ALLOW_IPS:-127.0.0.1}"' in ENTRYPOINT


# ------------------------------------------------------------------------------------------------ routing table
def test_caddyfile_routing_table():
    assert re.search(r"@api path /api/\* /healthz /readyz", CADDYFILE)
    assert re.search(r"handle_path /app/\*", CADDYFILE)
    assert re.search(r"handle /app/healthz", CADDYFILE)
    assert "{$API_UPSTREAM:api:8000}" in CADDYFILE
    assert "import /etc/caddy/legacy-redirects.caddy" in CADDYFILE
    # order: api, /app, legacy redirects, then the catch-all (legacy pages until M6)
    pos = [CADDYFILE.index(s) for s in ("handle @api", "handle_path /app/*", "handle /driver/*", "import /etc/caddy/legacy-redirects.caddy")]
    assert pos == sorted(pos)
    assert CADDYFILE.rstrip().splitlines()[-2].strip() == "}" and CADDYFILE.rstrip().endswith("}")
    last_handle = CADDYFILE.rindex("\thandle {")
    assert last_handle > pos[-1] and "reverse_proxy" in CADDYFILE[last_handle:]


def test_caddy_replaces_browser_sent_forwarding_headers():
    assert CADDYFILE.count("header_up X-Forwarded-For {remote_host}") == 3  # api, driver and legacy blocks overwrite, never append
    assert CADDYFILE.count("header_up -Forwarded") == 3


def test_csp_on_app_paths_is_strict():
    csp = re.search(r'Content-Security-Policy\s+"([^"]+)"', CADDYFILE).group(1)
    for must in ("default-src 'self'", "script-src 'self'", "style-src 'self'", "object-src 'none'", "base-uri 'none'",
                 "frame-ancestors 'none'"):
        assert must in csp
    assert "unsafe-inline" not in csp and "unsafe-eval" not in csp and "*" not in csp
    assert "X-Content-Type-Options nosniff" in CADDYFILE and "Referrer-Policy no-referrer" in CADDYFILE


def test_no_secret_or_database_setting_in_caddy_files():
    text = CADDYFILE + (ROOT / "docker" / "legacy-redirects.caddy").read_text(encoding="utf-8")
    for bad in ("DATABASE_URL", "SESSION_SECRET", "API_KEY", "PASSWORD"):
        assert bad not in text
    assert "admin off" in CADDYFILE and "auto_https off" in CADDYFILE


@pytest.mark.parametrize("old,new", [])  # filled at M5 when screens retire; each redirect must be a 301
def test_legacy_redirects_are_permanent(old, new):
    text = (ROOT / "docker" / "legacy-redirects.caddy").read_text(encoding="utf-8")
    assert f"redir {old} {new} 301" in text


def test_legacy_redirect_lines_are_well_formed():
    for ln in (ROOT / "docker" / "legacy-redirects.caddy").read_text(encoding="utf-8").splitlines():
        ln = ln.strip()
        if ln and not ln.startswith("#"):
            assert re.fullmatch(r"redir \S+ /app/\S* 301|respond \S+ 410", ln), ln


def test_driver_chat_service_has_no_database_and_no_secrets():
    block = _service_block("driver-chat")
    assert "docker/driver.Dockerfile" in block and "<<: *app" not in block and "env_file" not in block
    env = re.search(r"environment:\n((?:      .*\n)+)", block).group(1)
    assert sorted(ln.split(":")[0].strip() for ln in env.splitlines()) == ["API_BASE_URL", "PORT", "ROOT_PATH"]
    assert "172.28.0.11" in block
    assert "handle /driver/*" in CADDYFILE and "flush_interval -1" in CADDYFILE


def test_driver_image_installs_only_gradio_and_httpx():
    text = (ROOT / "docker" / "driver.Dockerfile").read_text(encoding="utf-8")
    lines = instructions(text)
    joined = " ".join(lines)
    assert "driver_deps.py" in joined and "pip install -r requirements.txt" in joined  # the pyproject [driver] extra
    assert "pip install gradio" not in joined
    for bad in ("psycopg", "sqlalchemy", "DATABASE_URL", "SESSION_SECRET", "src", "migrations"):
        assert bad not in "\n".join(lines)
    assert 'CMD ["python", "-m", "driver_app"]' in lines
