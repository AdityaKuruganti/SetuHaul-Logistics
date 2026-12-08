"""`python -m driver_app`: the Gradio driver chat on PORT (default 7860) under ROOT_PATH (default /driver).
Env read: API_BASE_URL, PORT, ROOT_PATH, LOG_LEVEL. Nothing else (no database, no secrets)."""
from __future__ import annotations

import logging
import os

import gradio as gr
import uvicorn
from fastapi import FastAPI

from fastapi.responses import PlainTextResponse

from driver_app.app import BUILD_ID, CSS_PATH, HEAD, THEME, build_app
from driver_app.client import ApiClient


def make_app(api_base_url: str | None = None, root_path: str | None = None, client: ApiClient | None = None) -> FastAPI:
    base = api_base_url or os.environ.get("API_BASE_URL", "http://api:8000")
    root = (os.environ.get("ROOT_PATH", "/driver") if root_path is None else root_path).rstrip("/")
    demo, _ = build_app(client or ApiClient(base))
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def healthz() -> dict:
        return {"status": "ok"}
    # The app owns its prefix: Caddy and the ALB both pass /driver/... through unchanged (no path stripping), so
    # Gradio is mounted AT the prefix and its assets, API and websocket/SSE all live under it.
    # /healthz stays for container probes that do not know the prefix.
    for path in sorted({"/healthz", f"{root}/healthz"}):
        app.add_api_route(path, healthz, methods=["GET"])
    def build() -> PlainTextResponse:
        return PlainTextResponse(BUILD_ID, headers={"Cache-Control": "no-store"})
    for path in sorted({"/build", f"{root}/build"}):
        app.add_api_route(path, build, methods=["GET"])
    return gr.mount_gradio_app(app, demo, path=root or "/", theme=THEME, css_paths=[CSS_PATH], head=HEAD)


def main() -> None:
    level = os.environ.get("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    uvicorn.run(make_app(), host="0.0.0.0", port=int(os.environ.get("PORT", "7860")), log_level=level.lower())


if __name__ == "__main__":
    main()
