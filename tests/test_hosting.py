import json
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


def test_health_check_answers(client):
    response = client.get("/")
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


def test_a_browser_gets_a_page_not_a_stream_of_pings(client):
    for path in ("/mcp", "/"):
        response = client.get(path, headers={"Accept": "text/html,application/xhtml+xml"})
        assert response.status_code == 200
        assert "text/html" in response.headers["content-type"]
        assert "claude mcp add --transport http czech-data http://testserver/mcp" in response.text


def test_link_previews_get_the_page_with_the_card(client):
    # LinkedIn's crawler asks with Accept: */*; a 405 there means no preview.
    response = client.get("/mcp", headers={"Accept": "*/*", "User-Agent": "LinkedInBot/1.0"})
    assert response.status_code == 200
    assert 'property="og:image"' in response.text


def test_probes_and_clients_still_get_json(client):
    assert client.get("/").json()["mcp"] == "/mcp"
    response = client.post("/mcp", headers=HEADERS, json=_call("catalog_info", {}))
    assert not response.json()["result"]["isError"]


def test_the_page_shows_the_public_url_when_set(client, monkeypatch):
    monkeypatch.setenv("CZECH_DATA_AGENT_PUBLIC_URL", "https://data.example/mcp")
    assert "https://data.example/mcp" in client.get("/", headers={"Accept": "text/html"}).text


def test_the_bare_address_works_as_the_mcp_endpoint(client):
    response = client.post("/", headers=HEADERS, json=_call("catalog_info", {}))
    assert response.status_code == 200
    assert not response.json()["result"]["isError"]


def test_no_standing_event_stream_that_would_keep_the_server_awake(client):
    response = client.get("/mcp", headers={"Accept": "text/event-stream"})
    assert response.status_code == 405
    assert response.headers["allow"] == "POST"


def test_worker_snapshot_matches_the_server():
    # deploy/cloudflare answers the handshake and lists from static.json; a stale copy would
    # show clients tools that differ from what the server runs (`czech-data-agent publish-worker`).
    from czech_data_agent.cli import PUBLIC_MCP_URL, WORKER

    committed = json.loads((WORKER / "static.json").read_text(encoding="utf-8"))
    committed.pop("desky", None)  # úřední desky' answers come from that repo's checkout
    assert committed == hosting.static_responses(PUBLIC_MCP_URL)
