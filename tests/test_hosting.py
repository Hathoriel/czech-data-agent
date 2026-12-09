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


def test_prune_cache_drops_oldest_files_but_keeps_recent_ones(tmp_path):
    old, recent = tmp_path / "old.bin", tmp_path / "recent.bin"
    old.write_bytes(b"x" * 1000)
    recent.write_bytes(b"x" * 1000)
    hour_ago = time.time() - 3600
    os.utime(old, (hour_ago, hour_ago))
    freed = hosting.prune_cache(tmp_path, max_bytes=500)
    assert freed == 1000 and not old.exists() and recent.exists()
