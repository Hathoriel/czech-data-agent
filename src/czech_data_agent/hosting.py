"""Serve the MCP server over HTTP, e.g. as an Apify Server Actor (multi-tenant, pay-per-event).

Locally `czech-data-agent serve --http` runs the same app on 127.0.0.1:8000/mcp.

On Apify (see ADR 0006):
- the server listens on 0.0.0.0:$ACTOR_WEB_SERVER_PORT and answers the readiness probe on `/`;
- each successful tool call is charged to the caller as a pay-per-event event, using the
  `X-Actor-Request-ID` header the platform adds to every forwarded request;
- downloaded data lives in a cache folder kept under a size cap.
"""

from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse

log = logging.getLogger(__name__)

# Tool → pay-per-event event name. Events and prices are defined in the Apify Console.
# Tools not listed are free (catalog_info).
EVENTS = {
    "search_datasets": "catalog-lookup",
    "search_members": "catalog-lookup",
    "get_dataset": "catalog-lookup",
    "list_publishers": "catalog-lookup",
    "resolve_place": "catalog-lookup",
    "area_report": "catalog-lookup",
    "catalog_changes": "catalog-lookup",
    "preview_data": "data-query",
    "query_data": "data-query",
}
REQUEST_ID_HEADER = "x-actor-request-id"


def on_apify() -> bool:
    return bool(os.environ.get("ACTOR_RUN_ID") and os.environ.get("APIFY_TOKEN"))


async def charge(event: str, request_id: str) -> None:
    """Charge one event to the user who sent the request (multi-tenant Server Actor)."""
    run_id, token = os.environ["ACTOR_RUN_ID"], os.environ["APIFY_TOKEN"]
    api = os.environ.get("APIFY_API_BASE_URL", "https://api.apify.com").rstrip("/")
    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.post(
            f"{api}/v2/actor-runs/{run_id}/charge",
            headers={
                "Authorization": f"Bearer {token}",
                # Scoped to the whole run, so derive it from the request.
                "idempotency-key": f"{request_id}:{event}:{uuid.uuid4().hex[:8]}",
            },
            json={"eventName": event, "count": 1, "requestId": request_id},
        )
    if response.status_code >= 300:
        log.warning("charge %s failed: %s %s", event, response.status_code, response.text[:200])


def _is_error(result: Any) -> bool:
    if isinstance(result, dict):  # the wire form, which is what middleware sees
        return bool(result.get("isError"))
    return bool(getattr(result, "is_error", False))


async def billing_middleware(ctx: Any, call_next: Any) -> Any:
    """Charge successful tool calls. Does nothing outside Apify."""
    result = await call_next(ctx)
    if ctx.method != "tools/call" or not on_apify():
        return result
    event = EVENTS.get((ctx.params or {}).get("name", ""))
    headers = getattr(ctx.request, "headers", None) or {}
    request_id = headers.get(REQUEST_ID_HEADER)
    if event and request_id and not _is_error(result):
        try:
            await charge(event, request_id)  # before the response leaves: the ID expires after it
        except Exception as e:  # the caller got their answer; a failed charge is ours to fix
            log.warning("charge %s for %s failed: %s", event, request_id, e)
    return result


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


def run_http(host: str | None = None, port: int | None = None) -> None:
    import uvicorn

    from .server import service

    svc = service()
    svc.search("warm-up")  # load the embedding model before the readiness probe answers
    max_cache = int(float(os.environ.get("CZECH_DATA_AGENT_CACHE_GB", "5")) * 2**30)
    _keep_cache_small(svc.paths.cache, max_cache)
    in_container = on_apify() or "ACTOR_WEB_SERVER_PORT" in os.environ
    host = host or ("0.0.0.0" if in_container else "127.0.0.1")
    port = port or int(os.environ.get("ACTOR_WEB_SERVER_PORT", "8000"))
    uvicorn.run(http_app(), host=host, port=port, log_level="warning")
