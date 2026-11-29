#!/usr/bin/env bash
# Build, start the stack, wait for /readyz, smoke-test the edge. Usage: scripts/local-up.sh [--down]
# Another stack at the same time: COMPOSE_PROJECT_NAME=x POSTGRES_CONTAINER_NAME=x-pg POSTGRES_PORT=5543 WEB_PORT=8100 API_PORT=8101 scripts/local-up.sh
set -euo pipefail
cd "$(dirname "$0")/.."
PORT="${WEB_PORT:-8000}"; BASE="http://localhost:${PORT}"
docker compose up -d --build
echo "waiting for $BASE/readyz ..."
for i in $(seq 1 60); do
  curl -fsS "$BASE/readyz" >/dev/null 2>&1 && break
  [ "$i" = 60 ] && { docker compose logs --tail=50 api web migrate; echo "FAIL: not ready"; exit 1; }
  sleep 3
done
check() { # path, accepted status pattern
  code=$(curl -s -o /dev/null -w '%{http_code}' "$BASE$1"); echo "GET $1 -> $code"
  case "$code" in $2) ;; *) echo "FAIL $1"; exit 1;; esac
}
check /app/healthz 200
check /readyz 200
check /api/v1/config 200
check /login '2*|3*'
check /app/ 200
csp=$(curl -sI "$BASE/app/" | tr -d '\r' | grep -i '^content-security-policy:' || true)
[ -n "$csp" ] || { echo "FAIL: no CSP header on /app/"; exit 1; }
echo "CSP present"
py=$(docker compose exec -T web sh -c 'command -v python || true' | tr -d '\r')
[ -z "$py" ] || { echo "FAIL: web image has python at $py"; exit 1; }
echo "web has no python"
echo "OK: stack is up at $BASE (api direct: http://localhost:${API_PORT:-8001})"
[ "${1:-}" = "--down" ] && docker compose down
exit 0
