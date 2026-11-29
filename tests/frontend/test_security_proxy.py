"""B16 R9 (edge half): the real web image routes as designed and REPLACES a browser-sent X-Forwarded-For.

Builds docker/web.Dockerfile and runs it against a tiny echo upstream on a private Docker network. Skips when Docker is
not available. Needs no database and no browser.
"""
from __future__ import annotations

import json
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ECHO = (
    "import http.server,json\n"
    "class H(http.server.BaseHTTPRequestHandler):\n"
    "    def do_GET(s):\n"
    "        b=json.dumps({'path':s.path,'xff':s.headers.get('X-Forwarded-For'),'fwd':s.headers.get('Forwarded'),"
    "'real':s.headers.get('X-Real-IP')}).encode()\n"
    "        s.send_response(200);s.send_header('Content-Length',str(len(b)));s.end_headers();s.wfile.write(b)\n"
    "http.server.HTTPServer(('0.0.0.0',8000),H).serve_forever()\n"
)


def docker(*args, check=True, timeout=300):
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check, timeout=timeout)


def _docker_ready() -> bool:
    try:
        return docker("info", check=False, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


pytestmark = pytest.mark.skipif(not _docker_ready(), reason="Docker is not available")


def get(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, dict(r.headers), r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode()


@pytest.fixture(scope="module")
def edge():
    tag = f"b16-edge-{uuid.uuid4().hex[:8]}"
    net, echo, web, image = f"{tag}-net", f"{tag}-api", f"{tag}-web", f"{tag}:test"
    docker("build", "-q", "-f", "docker/web.Dockerfile", "-t", image, str(ROOT), timeout=600)
    docker("network", "create", net)
    try:
        docker("run", "-d", "--rm", "--name", echo, "--network", net, "--network-alias", "api", "python:3.14-slim",
               "python", "-c", ECHO)
        docker("run", "-d", "--rm", "--name", web, "--network", net, "-p", "127.0.0.1::8000", image)
        port = docker("port", web, "8000/tcp").stdout.strip().splitlines()[0].rsplit(":", 1)[1]
        base = f"http://127.0.0.1:{port}"
        for _ in range(40):
            try:
                if get(base + "/app/healthz")[0] == 200:
                    break
            except OSError:
                time.sleep(0.25)
        yield base, web, image
    finally:
        docker("rm", "-f", web, echo, check=False)
        docker("network", "rm", net, check=False)
        docker("rmi", "-f", image, check=False)


def test_proxy_replaces_browser_sent_forwarding_headers(edge):
    base = edge[0]
    spoof = {"X-Forwarded-For": "6.6.6.6, 7.7.7.7", "Forwarded": "for=6.6.6.6", "X-Real-IP": "6.6.6.6"}
    for path in ("/api/v1/config", "/healthz", "/readyz", "/login"):  # api paths and the legacy catch-all
        status, _, body = get(base + path, spoof)
        seen = json.loads(body)
        assert status == 200
        assert "6.6.6.6" not in (seen["xff"] or "") and "7.7.7.7" not in (seen["xff"] or ""), seen
        assert seen["fwd"] is None and seen["real"] is None, seen
        assert seen["xff"], "the proxy must supply the real peer address"


def test_routing_table(edge):
    base = edge[0]
    assert get(base + "/app/healthz")[0] == 200
    assert get(base + "/app/")[0] == 200
    assert get(base + "/app")[0] == 200  # redirected to /app/
    for path in ("/api/v1/config", "/api/docs", "/healthz", "/readyz", "/board", "/escalations"):
        status, _, body = get(base + path)
        assert status == 200 and json.loads(body)["path"] == path, (path, body)  # reached the upstream, unchanged


def test_app_pages_carry_csp_and_never_reach_the_api(edge):
    status, headers, body = get(edge[0] + "/app/")
    h = {k.lower(): v for k, v in headers.items()}
    assert status == 200 and "script-src 'self'" in h["content-security-policy"]
    assert h["x-content-type-options"] == "nosniff" and h["referrer-policy"] == "no-referrer"
    assert "server" not in h
    assert '"xff"' not in body  # static file, not the echo upstream
    assert get(edge[0] + "/app/does-not-exist")[0] == 404


def test_web_container_has_no_python_and_no_secrets(edge):
    _, web, image = edge
    out = docker("run", "--rm", "--entrypoint", "sh", image, "-c",
                 "command -v python python3 pip || true; env | grep -iE 'database|secret|password|api_key|token' || true").stdout
    assert out.strip() == "", out
    ls = docker("run", "--rm", "--entrypoint", "sh", image, "-c", "ls /srv /etc/caddy").stdout
    assert "index.html" in ls and "Caddyfile" in ls
    assert not any(n in ls for n in (".env", "src", "migrations", "alembic"))
