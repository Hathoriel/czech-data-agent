"""Serve the MCP server over HTTP, e.g. as an Apify Server Actor (multi-tenant, free to use).

Locally `czech-data-agent serve --http` runs the same app on 127.0.0.1:8000/mcp.

On Apify (see ADR 0006):
- the server listens on 0.0.0.0:$ACTOR_WEB_SERVER_PORT and answers the readiness probe on `/`;
- downloaded data lives in a cache folder kept under a size cap.
"""

from __future__ import annotations

import html
import logging
import os
import threading
import time
from pathlib import Path

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response

log = logging.getLogger(__name__)


def on_apify() -> bool:
    return bool(os.environ.get("ACTOR_RUN_ID") and os.environ.get("APIFY_TOKEN"))


def prune_cache(folder: Path, max_bytes: int, min_age_s: float = 900) -> int:
    """Delete least recently used files until the folder fits; skip files used in the last
    `min_age_s` seconds (they may be in use by a running query). Returns bytes freed."""
    if not folder.exists():
        return 0
    files = [(p, p.stat()) for p in folder.rglob("*") if p.is_file()]
    total = sum(s.st_size for _, s in files)
    freed = 0
    now = time.time()
    for path, stat in sorted(files, key=lambda f: max(f[1].st_atime, f[1].st_mtime)):
        if total - freed <= max_bytes:
            break
        if now - max(stat.st_atime, stat.st_mtime) < min_age_s:
            continue
        path.unlink(missing_ok=True)
        freed += stat.st_size
    return freed


def _keep_cache_small(folder: Path, max_bytes: int, every_s: float = 300) -> None:
    def loop() -> None:
        while True:
            try:
                if freed := prune_cache(folder, max_bytes):
                    log.info("cache pruned: %d MB freed", freed // 2**20)
            except OSError as error:
                log.warning("cache prune failed: %s", error)
            time.sleep(every_s)

    threading.Thread(target=loop, name="cache-pruner", daemon=True).start()


def http_app():
    from .server import mcp

    app = mcp.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0")

    async def ready(request: Request) -> Response:
        # Apify's readiness probe (header x-apify-container-server-readiness-probe) gets JSON,
        # people get a page that says how to connect.
        if _wants_html(request):
            return _landing(request)
        return JSONResponse({"name": "czech-data-agent", "mcp": "/mcp"})

    app.add_route("/", ready, methods=["GET"])
    return _BrowserPage(app)


def _wants_html(request: Request) -> bool:
    return "text/html" in request.headers.get("accept", "")


def _landing(request: Request) -> HTMLResponse:
    page = (Path(__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
    url = os.environ.get("CZECH_DATA_AGENT_PUBLIC_URL") or f"{proto}://{host}/mcp"
    return HTMLResponse(page.replace("MCP_URL", html.escape(url)))


class _BrowserPage:
    """A browser opening /mcp gets the landing page instead of an endless stream of pings,
    which would also keep the server awake (and billed) for as long as the tab stays open."""

    def __init__(self, app):
        self.app = app

    def __getattr__(self, name):
        return getattr(self.app, name)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["method"] == "GET":
            request = Request(scope)
            if request.url.path.rstrip("/") == "/mcp":
                if _wants_html(request):
                    return await _landing(request)(scope, receive, send)
                # Tools answer within their POST, so a standing event stream would carry
                # nothing but pings and keep the server awake; the spec allows declining it.
                refuse = Response(status_code=405, headers={"Allow": "POST"})
                return await refuse(scope, receive, send)
        if scope["type"] == "http" and scope["path"] == "/" and scope["method"] != "GET":
            # A client added with the bare address (no /mcp) gets the MCP endpoint anyway.
            scope = {**scope, "path": "/mcp", "raw_path": b"/mcp"}
        await self.app(scope, receive, send)


def start_cache_cleanup() -> None:
    """Keep downloaded data under CZECH_DATA_AGENT_CACHE_GB in a background thread."""
    from .server import service

    max_cache = int(float(os.environ.get("CZECH_DATA_AGENT_CACHE_GB", "5")) * 2**30)
    _keep_cache_small(service().paths.cache, max_cache)


def run_http(host: str | None = None, port: int | None = None) -> None:
    import uvicorn

    from .server import service

    service().search("warm-up")  # load the embedding model before the readiness probe answers
    start_cache_cleanup()
    in_container = on_apify() or "ACTOR_WEB_SERVER_PORT" in os.environ
    host = host or ("0.0.0.0" if in_container else "127.0.0.1")
    port = port or int(os.environ.get("ACTOR_WEB_SERVER_PORT") or os.environ.get("PORT") or "8000")
    uvicorn.run(http_app(), host=host, port=port, log_level="warning")
