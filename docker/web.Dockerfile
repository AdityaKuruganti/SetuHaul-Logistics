# syntax=docker/dockerfile:1
# web = Caddy serving frontend/ and doing same-origin routing. No Python, no database driver, no secrets.
# Build from the repo root: docker build -f docker/web.Dockerfile -t setuhaul-web .
FROM caddy:2.8-alpine
COPY docker/Caddyfile docker/legacy-redirects.caddy /etc/caddy/
COPY frontend/ /srv/
ENV XDG_CONFIG_HOME=/tmp/caddy-config XDG_DATA_HOME=/tmp/caddy-data
USER 65534:65534
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=5s --retries=3 \
  CMD wget -q -O /dev/null http://127.0.0.1:8000/app/healthz || exit 1
