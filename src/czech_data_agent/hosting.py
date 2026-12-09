"""Serve the MCP server over HTTP, e.g. as an Apify Server Actor (multi-tenant, free to use).

Locally `czech-data-agent serve --http` runs the same app on 127.0.0.1:8000/mcp.

On Apify (see ADR 0006):
- the server listens on 0.0.0.0:$ACTOR_WEB_SERVER_PORT and answers the readiness probe on `/`;
- downloaded data lives in a cache folder kept under a size cap.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path

from starlette.requests import Request
from starlette.responses import JSONResponse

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

    async def ready(request: Request) -> JSONResponse:
        # Apify's readiness probe (header x-apify-container-server-readiness-probe) and humans.
        return JSONResponse({"name": "czech-data-agent", "mcp": "/mcp"})

    app.add_route("/", ready, methods=["GET"])
    return app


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
