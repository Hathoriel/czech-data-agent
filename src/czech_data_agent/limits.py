"""Rate limits for the hosted (HTTP) server; stdio, one local user, is never limited.

Two limits, both answered with an MCP error that says when to retry:
- per caller: a token bucket per tool class, `CZECH_DATA_AGENT_RATE_LOOKUP` catalog calls and
  `CZECH_DATA_AGENT_RATE_DATA` data calls (downloads, SQL) per minute;
- per server: at most `CZECH_DATA_AGENT_MAX_DATA_JOBS` downloads or queries at once, so a few
  heavy callers cannot take all memory and CPU from the rest. A call waits up to
  `CZECH_DATA_AGENT_QUEUE_S` seconds for a free slot before it is turned away.

The caller is the Apify user when the platform says who it is, otherwise the client address.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import os
import time
from typing import Any

DATA_TOOLS = {"preview_data", "query_data"}
FREE_TOOLS = {"catalog_info", "agent_feedback"}
CALLER_HEADERS = ("x-apify-user-id", "x-apify-username")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


class TokenBucket:
    """`rate` calls per minute, up to `rate` at once after a quiet minute."""

    def __init__(self, rate: int, now: float) -> None:
        self.capacity = float(rate)
        self.tokens = float(rate)
        self.per_s = rate / 60
        self.updated = now

    def take(self, now: float) -> float:
        """Take one call; return 0 if allowed, else seconds until one is free."""
        self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.per_s)
        self.updated = now
        if self.tokens >= 1:
            self.tokens -= 1
            return 0.0
        return (1 - self.tokens) / self.per_s


class Limiter:
    def __init__(self, lookup_per_min: int, data_per_min: int, data_jobs: int, queue_s: float):
        self.rates = {"lookup": lookup_per_min, "data": data_per_min}
        self.queue_s = queue_s
        self.data_jobs = data_jobs
        self._jobs: asyncio.Semaphore | None = None
        self._buckets: dict[tuple[str, str], TokenBucket] = {}
        self._pruned = 0.0

    @classmethod
    def from_env(cls) -> Limiter:
        return cls(
            lookup_per_min=_env_int("CZECH_DATA_AGENT_RATE_LOOKUP", 60),
            data_per_min=_env_int("CZECH_DATA_AGENT_RATE_DATA", 20),
            data_jobs=_env_int("CZECH_DATA_AGENT_MAX_DATA_JOBS", 4),
            queue_s=float(os.environ.get("CZECH_DATA_AGENT_QUEUE_S", "20")),
        )

    @property
    def jobs(self) -> asyncio.Semaphore:
        if self._jobs is None:  # created inside the server's event loop
            self._jobs = asyncio.Semaphore(self.data_jobs)
        return self._jobs

    def check(self, caller: str, tool: str, now: float | None = None) -> float:
        """0 if the caller may call `tool` now, else seconds to wait."""
        if tool in FREE_TOOLS:
            return 0.0
        kind = "data" if tool in DATA_TOOLS else "lookup"
        now = time.monotonic() if now is None else now
        if len(self._buckets) > 10_000 and now - self._pruned > 60:  # forget idle callers
            self._pruned = now  # at most once a minute: the scan is O(callers)
            self._buckets = {k: b for k, b in self._buckets.items() if now - b.updated < 600}
        bucket = self._buckets.get((caller, kind))
        if bucket is None:
            bucket = self._buckets[(caller, kind)] = TokenBucket(self.rates[kind], now)
        return bucket.take(now)


_limiter: Limiter | None = None


def limiter() -> Limiter:
    global _limiter
    if _limiter is None:
        _limiter = Limiter.from_env()
    return _limiter


def caller_id(ctx: Any) -> str | None:
    """Who is calling, or None over stdio. Hashed so the log holds no raw user ids or IPs."""
    request = getattr(ctx, "request", None)
    headers = getattr(request, "headers", None)
    if not headers:
        return None
    raw = next((headers[h] for h in CALLER_HEADERS if headers.get(h)), None)
    secret = os.environ.get("CZECH_DATA_AGENT_PROXY_SECRET")
    if raw is None and secret and headers.get("x-proxy-secret") == secret:
        raw = headers.get("x-client-ip")  # our own proxy (deploy/cloudflare) says who called
    if raw is None:
        forwarded = headers.get("x-forwarded-for", "")
        client = getattr(request, "client", None)
        raw = forwarded.split(",")[0].strip() or getattr(client, "host", None) or "unknown"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _refusal(message: str) -> dict:
    return {"content": [{"type": "text", "text": message}], "isError": True}


async def rate_limit_middleware(ctx: Any, call_next: Any) -> Any:
    if ctx.method != "tools/call":
        return await call_next(ctx)
    caller = caller_id(ctx)
    if caller is None:
        return await call_next(ctx)
    tool = (ctx.params or {}).get("name", "")
    lim = limiter()
    wait = lim.check(caller, tool)
    if wait:
        return _refusal(
            f"Rate limit: too many {tool} calls. Retry in {math.ceil(wait)} s. "
            "This keeps the free service usable for everyone."
        )
    if tool not in DATA_TOOLS:
        return await call_next(ctx)
    try:
        await asyncio.wait_for(lim.jobs.acquire(), timeout=lim.queue_s)
    except TimeoutError:
        return _refusal(
            "The server is busy with other downloads and queries. Retry in about 30 s. "
            "Nothing was downloaded for this call."
        )
    try:
        return await call_next(ctx)
    finally:
        lim.jobs.release()
