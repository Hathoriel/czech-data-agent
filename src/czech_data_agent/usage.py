"""Usage log: what agents do with the tools, and what they say about them.

Every `tools/call` becomes one Usage Event: tool, arguments, ok/error, duration, how many
results came back, which client called. `agent_feedback` calls are Usage Events too, so one
stream answers "what do agents do" and "what do they think of it".

- Locally the events are appended to `data/usage/usage-YYYY-MM.jsonl`.
- On Apify the container's disk does not survive a restart, so events are also pushed, in
  batches, to the named dataset `czech-data-agent-usage` of the Actor's owner.
- `CZECH_DATA_AGENT_USAGE=off` turns logging off. No headers, tokens or IPs are stored.

`czech-data-agent stats` summarizes the log.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from .limits import caller_id

log = logging.getLogger(__name__)

FEEDBACK_TOOL = "agent_feedback"
APIFY_DATASET = "czech-data-agent-usage"
MAX_ARG_CHARS = 2000  # long SQL is kept, a pasted CSV is not


def enabled() -> bool:
    return os.environ.get("CZECH_DATA_AGENT_USAGE", "on").lower() not in {"off", "0", "false"}


def usage_dir() -> Path:
    from .service import DATA_DIR

    return Path(os.environ.get("CZECH_DATA_AGENT_USAGE_DIR", DATA_DIR / "usage"))


def _clip(value: Any) -> Any:
    if isinstance(value, str) and len(value) > MAX_ARG_CHARS:
        return value[:MAX_ARG_CHARS] + "…"
    if isinstance(value, dict):
        return {k: _clip(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clip(v) for v in value[:50]]
    return value


class UsageLog:
    """Appends events to a monthly JSONL file and, on Apify, forwards them to a dataset."""

    def __init__(self, folder: Path, apify: ApifySink | None = None) -> None:
        self.folder = folder
        self.apify = apify
        self._lock = threading.Lock()

    def record(self, event: dict) -> None:
        event = {"ts": datetime.now(UTC).isoformat(timespec="milliseconds"), **event}
        line = json.dumps(event, ensure_ascii=False, default=str)
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            path = self.folder / f"usage-{event['ts'][:7]}.jsonl"
            with self._lock, path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError as error:
            log.warning("usage log write failed: %s", error)
        if self.apify:
            self.apify.put(event)


class ApifySink:
    """Batches events into a named Apify dataset from a background thread."""

    def __init__(self, token: str, api: str, every_s: float = 30, batch: int = 100) -> None:
        self.token, self.api = token, api.rstrip("/")
        self.every_s, self.batch = every_s, batch
        self._queue: queue.Queue[dict] = queue.Queue(maxsize=10_000)
        self._dataset_id: str | None = None
        threading.Thread(target=self._loop, name="usage-to-apify", daemon=True).start()

    def put(self, event: dict) -> None:
        try:
            self._queue.put_nowait(event)
        except queue.Full:
            log.warning("usage queue full, event dropped")

    def _loop(self) -> None:
        while True:
            items = [self._queue.get()]  # block until there is something to send
            deadline = time.monotonic() + self.every_s
            while len(items) < self.batch and (left := deadline - time.monotonic()) > 0:
                try:
                    items.append(self._queue.get(timeout=left))
                except queue.Empty:
                    break
            try:
                self._send(items)
            except Exception as error:  # never let analytics take the server down
                log.warning("usage push to Apify failed (%d events lost): %s", len(items), error)

    def _send(self, items: list[dict]) -> None:
        headers = {"Authorization": f"Bearer {self.token}"}
        with httpx.Client(timeout=15, headers=headers) as client:
            if not self._dataset_id:
                # Get-or-create: a named dataset belongs to the Actor's owner and outlives runs.
                r = client.post(f"{self.api}/v2/datasets", params={"name": APIFY_DATASET})
                r.raise_for_status()
                self._dataset_id = r.json()["data"]["id"]
            r = client.post(f"{self.api}/v2/datasets/{self._dataset_id}/items", json=items)
            r.raise_for_status()


_log: UsageLog | None = None


def usage_log() -> UsageLog:
    global _log
    if _log is None:
        from .hosting import on_apify

        sink = None
        if on_apify():
            sink = ApifySink(
                os.environ["APIFY_TOKEN"],
                os.environ.get("APIFY_API_BASE_URL", "https://api.apify.com"),
            )
        _log = UsageLog(usage_dir(), sink)
    return _log


def _client_name(ctx: Any) -> str | None:
    try:
        info = ctx.session.client_params.client_info
        return f"{info.name}/{info.version}" if info else None
    except AttributeError:
        pass
    headers = getattr(ctx.request, "headers", None) or {}
    return headers.get("user-agent")


_PROCESS_SESSION = f"stdio-{uuid.uuid4().hex[:12]}"


def _session(ctx: Any) -> str | None:
    """Groups the calls of one conversation where the transport allows it: a stdio server
    process serves one client; HTTP has the MCP session header unless it is stateless."""
    headers = getattr(ctx.request, "headers", None)
    if headers is None:
        return _PROCESS_SESSION
    return headers.get("mcp-session-id")


def _result_count(result: Any) -> int | None:
    """How many items a tool returned: search hits, rows, tables. None if it is not a list."""
    if not isinstance(result, dict):
        result = getattr(result, "model_dump", lambda **_: {})(by_alias=True)
    content = result.get("structuredContent") or {}
    payload = content.get("result", content)
    if isinstance(payload, list):
        return len(payload)
    if isinstance(payload, dict):
        for key in ("rows", "tables"):
            if isinstance(payload.get(key), list):
                return len(payload[key])
    return None


def _error_text(result: Any) -> str | None:
    if not isinstance(result, dict):
        result = getattr(result, "model_dump", lambda **_: {})(by_alias=True)
    if not result.get("isError"):
        return None
    texts = [c.get("text", "") for c in result.get("content") or [] if isinstance(c, dict)]
    return " ".join(texts)[:500] or "error"


async def usage_middleware(ctx: Any, call_next: Any) -> Any:
    """Record each tool call as a Usage Event. Logging failures never fail the call."""
    if ctx.method != "tools/call" or not enabled():
        return await call_next(ctx)
    params = ctx.params or {}
    tool = params.get("name", "")
    args = params.get("arguments") or {}
    started = time.perf_counter()
    error: str | None = None
    result: Any = None
    try:
        result = await call_next(ctx)
        return result
    except Exception as e:
        error = f"{type(e).__name__}: {e}"[:500]
        raise
    finally:
        try:
            error = error or _error_text(result)
            usage_log().record(
                {
                    "kind": "feedback" if tool == FEEDBACK_TOOL else "tool_call",
                    "tool": tool,
                    "args": _clip(args),
                    "ok": error is None,
                    "error": error,
                    "duration_ms": round((time.perf_counter() - started) * 1000),
                    "result_count": None if error else _result_count(result),
                    "client": _client_name(ctx),
                    "session": _session(ctx),
                    "caller": caller_id(ctx),
                }
            )
        except Exception as e:
            log.warning("usage event dropped: %s", e)


# --- reading the log back ---------------------------------------------------------------


def read_events(folder: Path, since: str | None = None) -> list[dict]:
    events = []
    for path in sorted(folder.glob("usage-*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                event = json.loads(line)
                if not since or event["ts"] >= since:
                    events.append(event)
    return events


def fetch_apify_events(token: str, api: str = "https://api.apify.com") -> list[dict]:
    """Download every event from the Actor owner's usage dataset."""
    api = api.rstrip("/")
    headers = {"Authorization": f"Bearer {token}"}
    with httpx.Client(timeout=60, headers=headers) as client:
        me = client.get(f"{api}/v2/users/me")
        me.raise_for_status()
        dataset = f"{me.json()['data']['username']}~{APIFY_DATASET}"
        r = client.get(f"{api}/v2/datasets/{dataset}/items", params={"clean": "true"})
        r.raise_for_status()
        return r.json()


def _pct(values: list[int], p: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(p * len(ordered)))]


def summarize(events: Iterable[dict]) -> dict:
    """The numbers `stats` prints: per tool, searches that found nothing, feedback."""
    events = list(events)
    calls = [e for e in events if e["kind"] == "tool_call"]
    feedback = [e for e in events if e["kind"] == "feedback"]

    per_tool: dict[str, dict] = {}
    durations: dict[str, list[int]] = defaultdict(list)
    for e in calls:
        t = per_tool.setdefault(e["tool"], {"calls": 0, "errors": 0})
        t["calls"] += 1
        t["errors"] += not e["ok"]
        durations[e["tool"]].append(e.get("duration_ms") or 0)
    for tool, t in per_tool.items():
        t["p50_ms"] = _pct(durations[tool], 0.5)
        t["p95_ms"] = _pct(durations[tool], 0.95)

    searches = [e for e in calls if e["tool"] == "search_datasets" and e["ok"]]
    queried = Counter(
        e["args"].get("distribution", "?") for e in calls if e["tool"] == "query_data"
    )
    errors = Counter((e["tool"], (e.get("error") or "")[:120]) for e in calls if not e["ok"])
    fb_args = [e.get("args") or {} for e in feedback]
    ratings = [a["rating"] for a in fb_args if isinstance(a.get("rating"), int)]
    sessions = {e.get("session") for e in events if e.get("session")}

    return {
        "period": (events[0]["ts"], events[-1]["ts"]) if events else None,
        "tool_calls": len(calls),
        "sessions": len(sessions),
        "callers": len({e["caller"] for e in calls if e.get("caller")}),
        "clients": Counter(e.get("client") or "?" for e in calls).most_common(10),
        "per_tool": dict(sorted(per_tool.items(), key=lambda kv: -kv[1]["calls"])),
        "top_searches": Counter(e["args"].get("query", "") for e in searches).most_common(15),
        "empty_searches": Counter(
            e["args"].get("query", "") for e in searches if e.get("result_count") == 0
        ).most_common(15),
        "top_queried": queried.most_common(10),
        "top_errors": errors.most_common(10),
        "feedback_count": len(feedback),
        "feedback_share": round(len(feedback) / len(sessions), 2) if sessions else None,
        "outcomes": Counter(a.get("outcome", "?") for a in fb_args).most_common(),
        "avg_rating": round(sum(ratings) / len(ratings), 2) if ratings else None,
        "recent_feedback": [
            {"ts": e["ts"], "client": e.get("client"), **(e.get("args") or {})}
            for e in feedback[-10:]
        ],
    }
