import os
import time

import pytest
from starlette.testclient import TestClient

from czech_data_agent import hosting, server

HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
    "mcp-protocol-version": "2025-06-18",
}


def _call(name: str, arguments: dict) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


@pytest.fixture
def client(monkeypatch, service):
    monkeypatch.setattr(server, "service", lambda: service)
    with TestClient(hosting.http_app()) as c:
        yield c


def test_readiness_probe_answers(client):
    response = client.get("/", headers={"x-apify-container-server-readiness-probe": "1"})
    assert response.status_code == 200


def test_tool_call_over_http(client):
    response = client.post(
        "/mcp", headers=HEADERS, json=_call("search_datasets", {"query": "nehody"})
    )
    result = response.json()["result"]
    assert not result["isError"]


def test_successful_tool_call_is_charged_to_the_request(client, charges):
    headers = {**HEADERS, "X-Actor-Request-ID": "req-42"}
    client.post("/mcp", headers=headers, json=_call("search_datasets", {"query": "nehody"}))
    assert len(charges) == 1
    assert "/v2/actor-runs/run1/charge" in charges[0]["url"]
    assert '"requestId":"req-42"' in charges[0]["body"].replace(" ", "")
    assert '"eventName":"catalog-lookup"' in charges[0]["body"].replace(" ", "")


def test_failed_and_free_calls_are_not_charged(client, charges):
    headers = {**HEADERS, "X-Actor-Request-ID": "req-43"}
    client.post(
        "/mcp",
        headers=headers,
        json=_call("preview_data", {"distribution": "https://example.com/nope.csv"}),
    )
    client.post("/mcp", headers=headers, json=_call("catalog_info", {}))
    assert charges == []


def test_nothing_is_charged_outside_apify(client, monkeypatch):
    monkeypatch.delenv("ACTOR_RUN_ID", raising=False)
    headers = {**HEADERS, "X-Actor-Request-ID": "req-44"}
    response = client.post("/mcp", headers=headers, json=_call("search_datasets", {"query": "x"}))
    assert response.status_code == 200


def test_prune_cache_drops_oldest_files_but_keeps_recent_ones(tmp_path):
    old, recent = tmp_path / "old.bin", tmp_path / "recent.bin"
    old.write_bytes(b"x" * 1000)
    recent.write_bytes(b"x" * 1000)
    hour_ago = time.time() - 3600
    os.utime(old, (hour_ago, hour_ago))
    freed = hosting.prune_cache(tmp_path, max_bytes=500)
    assert freed == 1000 and not old.exists() and recent.exists()


def test_new_lookup_tools_are_billed():
    for tool in ("resolve_place", "area_report", "catalog_changes"):
        assert hosting.EVENTS[tool] == "catalog-lookup"
    assert "catalog_info" not in hosting.EVENTS and "agent_feedback" not in hosting.EVENTS


def test_a_failed_charge_does_not_fail_the_call(client, monkeypatch):
    monkeypatch.setenv("ACTOR_RUN_ID", "run1")
    monkeypatch.setenv("APIFY_TOKEN", "secret")

    async def broken(event, request_id):
        raise ConnectionError("Apify API unreachable")

    monkeypatch.setattr(hosting, "charge", broken)
    headers = {**HEADERS, "X-Actor-Request-ID": "req-9"}
    response = client.post("/mcp", headers=headers, json=_call("search_datasets", {"query": "x"}))
    assert not response.json()["result"]["isError"]
