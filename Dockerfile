# syntax=docker/dockerfile:1
# Multi-stage image for api, sweeper, relay, migrate and seed (pick one with the container command).
FROM python:3.14-slim AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build
COPY pyproject.toml constraints.txt ./
COPY src ./src
RUN python -m venv /opt/venv && /opt/venv/bin/pip install -c constraints.txt . \
    && /opt/venv/bin/pip uninstall -y setuhaul   # keep dependencies only; app code runs from /app/src (cli.py finds migrations relative to it)

FROM python:3.14-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app/src PATH=/opt/venv/bin:$PATH \
    APP_ENV=production PORT=8000 WEB_WORKERS=2
RUN useradd --system --uid 10001 --home /app setuhaul
WORKDIR /app
COPY --from=build /opt/venv /opt/venv
COPY src ./src
COPY migrations ./migrations
COPY alembic.ini ./
COPY config ./config
COPY SetuHaul_Data_Package/setuhaul_freight_operations.db ./SetuHaul_Data_Package/setuhaul_freight_operations.db
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
COPY docker/asgi.py ./asgi.py
RUN chmod 0755 /usr/local/bin/entrypoint.sh && chown -R setuhaul /app
USER setuhaul
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=20s --retries=3 \
  CMD python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:%s/healthz'%os.environ.get('PORT','8000'),timeout=2)" || exit 1
ENTRYPOINT ["entrypoint.sh"]
CMD ["api"]
