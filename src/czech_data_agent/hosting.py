"""Serve the MCP server over streamable HTTP (multi-tenant, free to use).

Locally `czech-data-agent serve --http` runs the app on 127.0.0.1:8000/mcp; the public server
runs the same app on Modal (deploy/modal_app.py). Downloaded data lives in a cache folder kept
under a size cap.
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
        # Health checks get JSON, people get a page that says how to connect.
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
                # MCP clients open their event stream with text/event-stream; anything else is
                # a browser or a link-preview crawler (LinkedIn sends */*), which gets the page.
                if "text/event-stream" not in request.headers.get("accept", ""):
                    return await _landing(request)(scope, receive, send)
                # Tools answer within their POST, so a standing event stream would carry
                # nothing but pings and keep the server awake; the spec allows declining it.
                refuse = Response(status_code=405, headers={"Allow": "POST"})
                return await refuse(scope, receive, send)
        if scope["type"] == "http" and scope["path"] == "/" and scope["method"] != "GET":
            # A client added with the bare address (no /mcp) gets the MCP endpoint anyway.
            scope = {**scope, "path": "/mcp", "raw_path": b"/mcp"}
        await self.app(scope, receive, send)


PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
STATIC_METHODS = ("tools/list", "prompts/list", "resources/list", "resources/templates/list")


def mcp_snapshot(server) -> dict:
    """What an MCP server answers to requests that do not depend on the data: the handshake
    (for each protocol version it accepts) and the lists. deploy/cloudflare serves these."""
    from starlette.testclient import TestClient

    accept = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    out: dict = {"protocol_versions": [], "results": {}}
    app = server.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0")
    with TestClient(app) as client:

        def result(method: str, version: str | None, params: dict | None = None) -> dict:
            headers = {**accept, **({"mcp-protocol-version": version} if version else {})}
            body = {"jsonrpc": "2.0", "id": 1, "method": method}
            response = client.post("/mcp", headers=headers, json={**body, "params": params or {}})
            response.raise_for_status()
            return response.json()["result"]

        def initialize(version: str) -> dict:
            info = {"name": "snapshot", "version": "0"}
            params = {"protocolVersion": version, "capabilities": {}, "clientInfo": info}
            return result("initialize", None, params)

        # A version the server does not know gets its newest one back.
        latest = initialize("1900-01-01")
        out["initialize"] = latest
        out["latest_protocol_version"] = latest["protocolVersion"]
        for version in PROTOCOL_VERSIONS:
            answer = initialize(version)
            if answer["protocolVersion"] != version:
                continue
            if {**answer, "protocolVersion": None} != {**latest, "protocolVersion": None}:
                raise ValueError(f"initialize differs for {version}: store it per version")
            out["protocol_versions"].append(version)
        # Without the header the spec has the server assume 2025-03-26.
        for method in STATIC_METHODS:
            answers = [result(method, v) for v in [None, *out["protocol_versions"]]]
            if any(a != answers[0] for a in answers):
                raise ValueError(f"{method} differs by protocol version: store it per version")
            out["results"][method] = answers[0]
    return out


def static_responses(public_url: str) -> dict:
    """What this server answers to requests that do not depend on the data: the MCP handshake,
    the lists, the landing page. deploy/cloudflare serves these itself, so directory crawlers
    and health probes do not wake the Modal container; only tool calls reach it."""
    from .server import mcp

    out = mcp_snapshot(mcp)
    page = (Path(__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
    out["landing_html"] = page.replace("MCP_URL", html.escape(public_url))
    out["health"] = {"name": "czech-data-agent", "mcp": "/mcp"}
    return out


def start_cache_cleanup() -> None:
    """Keep downloaded data under CZECH_DATA_AGENT_CACHE_GB in a background thread."""
    from .server import service

    max_cache = int(float(os.environ.get("CZECH_DATA_AGENT_CACHE_GB", "5")) * 2**30)
    _keep_cache_small(service().paths.cache, max_cache)


def run_http(host: str | None = None, port: int | None = None) -> None:
    import uvicorn

    from .server import service

    service().search("warm-up")  # load the embedding model before the first caller waits on it
    start_cache_cleanup()
    host = host or ("0.0.0.0" if "PORT" in os.environ else "127.0.0.1")  # PORT: in a container
    port = port or int(os.environ.get("PORT") or "8000")
    uvicorn.run(http_app(), host=host, port=port, log_level="warning")
