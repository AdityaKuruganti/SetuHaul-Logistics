#!/bin/sh
# Usage: entrypoint.sh api | all | sweeper | relay | migrate | seed | slots | <any other command>
set -eu
cmd="${1:-api}"; [ $# -gt 0 ] && shift
case "$cmd" in
  api|all) [ "$cmd" = api ] && export APP_ROLE="${APP_ROLE:-api}"
             exec python -m uvicorn asgi:app --host 0.0.0.0 --port "${PORT:-8000}" --workers "${WEB_WORKERS:-2}" --proxy-headers --forwarded-allow-ips="${FORWARDED_ALLOW_IPS:-127.0.0.1}" "$@" ;;
  sweeper) exec python -m setuhaul.cli sweeper "$@" ;;
  relay)   exec python -m setuhaul.cli relay "$@" ;;   # outbox relay (B11)
  migrate) exec python -m setuhaul.cli migrate "$@" ;;
  seed)    exec python -m setuhaul.cli seed "$@" ;;
  slots)   exec python -m setuhaul.cli generate-slots --facility "${SLOT_FACILITY:-all}" --from "${SLOT_FROM:-today}" --days "${SLOT_DAYS:-7}" "$@" ;;  # idempotent
  *)       exec "$cmd" "$@" ;;
esac
