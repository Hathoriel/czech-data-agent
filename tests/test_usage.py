import pytest
from starlette.testclient import TestClient

from czech_data_agent import hosting, server, usage

from .test_hosting import HEADERS, _call


@pytest.fixture
def client(monkeypatch, service):
    monkeypatch.setattr(server, "service", lambda: service)
    with TestClient(hosting.http_app()) as c:
        yield c


def test_tool_calls_are_logged_with_args_and_result_count(client, usage_folder):
    client.post("/mcp", headers=HEADERS, json=_call("search_datasets", {"query": "nehody"}))
    [event] = usage.read_events(usage_folder)
    assert event["kind"] == "tool_call" and event["tool"] == "search_datasets"
    assert event["args"] == {"query": "nehody"}
    assert event["ok"] and event["result_count"] >= 1
    assert event["duration_ms"] >= 0


def test_failed_calls_are_logged_with_the_error(client, usage_folder):
    client.post(
        "/mcp",
        headers=HEADERS,
        json=_call("preview_data", {"distribution": "https://example.com/nope.csv"}),
    )
    [event] = usage.read_events(usage_folder)
    assert not event["ok"] and event["error"]


def test_feedback_is_recorded_and_free(client, usage_folder):
    args = {
        "task": "nehody chodců v Praze",
        "outcome": "partial",
        "rating": 3,
        "problems": "data končí 2021",
    }
    response = client.post("/mcp", headers=HEADERS, json=_call("agent_feedback", args))
    assert not response.json()["result"]["isError"]
    [event] = usage.read_events(usage_folder)
    assert event["kind"] == "feedback" and event["args"]["problems"] == "data končí 2021"


def test_feedback_rejects_unknown_outcome(client, usage_folder):
    args = {"task": "x", "outcome": "great", "rating": 5}
    response = client.post("/mcp", headers=HEADERS, json=_call("agent_feedback", args))
    assert response.json()["result"]["isError"]


def test_logging_can_be_turned_off(client, usage_folder, monkeypatch):
    monkeypatch.setenv("CZECH_DATA_AGENT_USAGE", "off")
    client.post("/mcp", headers=HEADERS, json=_call("catalog_info", {}))
    assert usage.read_events(usage_folder) == []


def test_instructions_ask_for_feedback():
    assert "agent_feedback" in server.mcp.instructions


def test_summarize():
    def call(tool, ok=True, count=1, **args):
        return {
            "ts": "2026-12-08T10:00:00",
            "kind": "tool_call",
            "tool": tool,
            "args": args,
            "ok": ok,
            "error": None if ok else "boom",
            "duration_ms": 10,
            "result_count": count,
            "session": "s1",
            "client": "claude-code/2",
        }

    events = [
        call("search_datasets", query="nehody"),
        call("search_datasets", count=0, query="ufo"),
        call("query_data", ok=False, distribution="d1", sql="select"),
        {
            "ts": "2026-12-08T10:01:00",
            "kind": "feedback",
            "tool": "agent_feedback",
            "session": "s1",
            "args": {"task": "t", "outcome": "answered", "rating": 4},
        },
    ]
    s = usage.summarize(events)
    assert s["tool_calls"] == 3 and s["sessions"] == 1
    assert s["per_tool"]["query_data"]["errors"] == 1
    assert s["empty_searches"] == [("ufo", 1)]
    assert s["avg_rating"] == 4 and s["feedback_share"] == 1.0


def _event(tool, client="claude-code/2", caller="c1", ts="2026-12-08T10:00:00", **extra):
    return {"ts": ts, "kind": "tool_call", "tool": tool, "args": {"query": "x"}, "ok": True,
            "error": None, "duration_ms": 5, "result_count": 1, "client": client,
            "caller": caller, **extra}  # fmt: skip


def test_crawlers_and_checkers_are_counted_apart():
    events = [
        _event("search_datasets"),
        _event("catalog_info", client="toolrator-checker/1.0.0", caller="c2"),
        _event("__verifymcp_auth_probe_1__", client="python-httpx/0.28", caller="c3"),
        _event("query_data", args={}, ok=False, error="1 validation error\nsql\n  Field required"),
    ]
    s = usage.summarize(events)
    assert s["tool_calls"] == 1 and s["probe_calls"] == 3
    assert usage.summarize(events, include_probes=True)["tool_calls"] == 4


def test_own_callers_can_be_left_out():
    events = [_event("search_datasets", caller="me"), _event("search_datasets", caller="you")]
    s = usage.summarize(events, exclude_callers=["me"])
    assert s["tool_calls"] == 1 and s["top_callers"][0][0] == "you"


def test_sessions_without_a_session_header_are_split_by_pauses():
    events = [
        _event("search_datasets", ts="2026-12-08T10:00:00"),
        _event("query_data", ts="2026-12-08T10:10:00"),
        {**_event("agent_feedback", ts="2026-12-08T10:11:00"), "kind": "feedback"},
        _event("search_datasets", ts="2026-12-08T12:00:00"),
    ]
    s = usage.summarize(events)
    assert s["sessions"] == 2 and s["feedback_share"] == 0.5


def test_the_log_names_the_commit_the_server_runs(monkeypatch):
    monkeypatch.delenv("CZECH_DATA_AGENT_CODE_REF", raising=False)
    assert usage.code_version() is None
    monkeypatch.setenv("CZECH_DATA_AGENT_CODE_REF", "0123456789abcdef")
    assert usage.code_version() == "0123456789ab"
