"""Usage log: what agents do with the tools, and what they say about them.

Every `tools/call` becomes one Usage Event: tool, arguments, ok/error, duration, how many
results came back, which client called. `agent_feedback` calls are Usage Events too, so one
stream answers "what do agents do" and "what do they think of it".

- Events are appended to `data/usage/usage-YYYY-MM.jsonl` (CZECH_DATA_AGENT_USAGE_DIR; the
  public server keeps it on a Modal volume).
- `CZECH_DATA_AGENT_USAGE=off` turns logging off. No headers, tokens or IPs are stored.

`czech-data-agent stats` summarizes the log.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .limits import caller_id

log = logging.getLogger(__name__)

FEEDBACK_TOOL = "agent_feedback"
MAX_ARG_CHARS = 2000  # long SQL is kept, a pasted CSV is not


def enabled() -> bool:
    return os.environ.get("CZECH_DATA_AGENT_USAGE", "on").lower() not in {"off", "0", "false"}


def code_version() -> str | None:
    """The commit the server runs (deploy/modal_app.py sets it), so that feedback can be told
    apart from what a later version already fixed."""
    return (os.environ.get("CZECH_DATA_AGENT_CODE_REF") or "")[:12] or None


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
    """Appends events to a monthly JSONL file."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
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


_log: UsageLog | None = None


def usage_log() -> UsageLog:
    global _log
    if _log is None:
        _log = UsageLog(usage_dir())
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
                    "code": code_version(),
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


# Directory crawlers, uptime checkers and "is this server alive" harnesses: they call tools to
# see that they answer, often with no arguments or a made-up tool name, and are not users.
_PROBE_CLIENT = re.compile(
    r"probe|checker|harness|collector|indexer|crawler|spider|bot\b|scout|verif|mcpyp|mcp-index"
    r"|concierge|inspector|scanner|monitor|uptime",
    re.IGNORECASE,
)
SESSION_GAP_S = 30 * 60  # calls further apart than this start a new conversation


def is_probe(event: dict) -> bool:
    """A call made by a crawler or checker rather than by an assistant helping someone."""
    if (event.get("tool") or "").startswith("__"):
        return True  # a made-up tool name, to see how the server answers an unknown tool
    if _PROBE_CLIENT.search(event.get("client") or ""):
        return True
    # Calling a tool without its required arguments only tests that it rejects them.
    return not event.get("args") and "Field required" in (event.get("error") or "")


def _sessions(events: list[dict]) -> dict[int, str]:
    """Conversation id per event (by index): the MCP session id where the transport has one,
    else the caller's calls with no gap over SESSION_GAP_S (stateless HTTP has no session)."""
    out: dict[int, str] = {}
    last: dict[str, tuple[datetime, str]] = {}
    for i, e in sorted(enumerate(events), key=lambda ie: ie[1]["ts"]):
        if e.get("session"):
            out[i] = e["session"]
            continue
        caller = e.get("caller") or e.get("client") or "?"
        ts = datetime.fromisoformat(e["ts"])
        prev = last.get(caller)
        if prev and (ts - prev[0]).total_seconds() <= SESSION_GAP_S:
            session = prev[1]
        else:
            session = f"{caller}@{e['ts'][:16]}"
        last[caller] = (ts, session)
        out[i] = session
    return out


def _pct(values: list[int], p: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(p * len(ordered)))]


def summarize(
    events: Iterable[dict], include_probes: bool = False, exclude_callers: Iterable[str] = ()
) -> dict:
    """The numbers `stats` prints: per tool, searches that found nothing, feedback.

    Calls by crawlers and checkers (is_probe) are counted apart unless include_probes, and the
    callers in exclude_callers (e.g. the maintainer's own smoke tests) are left out."""
    events = list(events)
    excluded = set(exclude_callers)
    events = [e for e in events if e.get("caller") not in excluded]
    probes = [e for e in events if is_probe(e)]
    if not include_probes:
        events = [e for e in events if not is_probe(e)]
    session_of = _sessions(events)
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
    sessions = set(session_of.values())
    feedback_sessions = {session_of[i] for i, e in enumerate(events) if e["kind"] == "feedback"}
    by_caller: dict[str, Counter] = defaultdict(Counter)
    for e in calls:
        by_caller[e.get("caller") or "?"][e.get("client") or "?"] += 1

    return {
        "period": (events[0]["ts"], events[-1]["ts"]) if events else None,
        "tool_calls": len(calls),
        "sessions": len(sessions),
        "callers": len({e["caller"] for e in calls if e.get("caller")}),
        "probe_calls": len(probes),
        "probe_clients": Counter(e.get("client") or "?" for e in probes).most_common(10),
        "top_callers": sorted(
            ((caller, sum(c.values()), c.most_common(1)[0][0]) for caller, c in by_caller.items()),
            key=lambda row: -row[1],
        )[:10],
        "clients": Counter(e.get("client") or "?" for e in calls).most_common(10),
        "per_tool": dict(sorted(per_tool.items(), key=lambda kv: -kv[1]["calls"])),
        "top_searches": Counter(e["args"].get("query", "") for e in searches).most_common(15),
        "empty_searches": Counter(
            e["args"].get("query", "") for e in searches if e.get("result_count") == 0
        ).most_common(15),
        "top_queried": queried.most_common(10),
        "top_errors": errors.most_common(10),
        "feedback_count": len(feedback),
        "feedback_share": (round(len(feedback_sessions) / len(sessions), 2) if sessions else None),
        "outcomes": Counter(a.get("outcome", "?") for a in fb_args).most_common(),
        "avg_rating": round(sum(ratings) / len(ratings), 2) if ratings else None,
        "recent_feedback": [
            {"ts": e["ts"], "client": e.get("client"), **(e.get("args") or {})}
            for e in feedback[-10:]
        ],
    }
