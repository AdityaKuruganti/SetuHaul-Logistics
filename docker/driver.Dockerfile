# syntax=docker/dockerfile:1
# driver-chat = the Gradio driver chat. No database driver, no DATABASE_URL, no secrets: it only calls the api over HTTP.
# Build from the repo root: docker build -f docker/driver.Dockerfile -t setuhaul-driver .
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PORT=7860 ROOT_PATH=/driver GRADIO_ANALYTICS_ENABLED=False
WORKDIR /app
# Install exactly the `[driver]` extra of pyproject.toml (gradio, httpx) without installing the setuhaul package,
# so no database driver or other core dependency ends up in this image.
COPY pyproject.toml docker/driver_deps.py /tmp/build/
RUN cd /tmp/build && python driver_deps.py > requirements.txt && pip install -r requirements.txt     && rm -rf /tmp/build && useradd --system --uid 10002 --home /app setuhaul
COPY driver_app ./driver_app
USER setuhaul
EXPOSE 7860
HEALTHCHECK --interval=15s --timeout=3s --start-period=20s --retries=3 \
  CMD python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:%s/driver/healthz'%os.environ.get('PORT','7860'),timeout=2)" || exit 1
CMD ["python", "-m", "driver_app"]
