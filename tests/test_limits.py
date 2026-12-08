import pytest
from starlette.testclient import TestClient

from czech_data_agent import hosting, limits, server, usage

from .test_hosting import HEADERS, _call


@pytest.fixture
def tight(monkeypatch):
    monkeypatch.setattr(limits, "_limiter", limits.Limiter(2, 1, data_jobs=1, queue_s=0.1))


@pytest.fixture
def client(monkeypatch, service, tight):
    monkeypatch.delenv("ACTOR_RUN_ID", raising=False)
    monkeypatch.setattr(server, "service", lambda: service)
    with TestClient(hosting.http_app()) as c:
        yield c


def _search(client, user="u1"):
    headers = {**HEADERS, "x-apify-user-id": user}
    response = client.post("/mcp", headers=headers, json=_call("search_datasets", {"query": "x"}))
    return response.json()["result"]


def test_bucket_refills_over_time():
    bucket = limits.TokenBucket(rate=60, now=0)  # one per second
    assert all(bucket.take(0) == 0 for _ in range(60))
    assert bucket.take(0) == pytest.approx(1.0)
    assert bucket.take(1.5) == 0


def test_caller_over_the_limit_is_refused_with_retry_time(client):
    assert not _search(client)["isError"]
    assert not _search(client)["isError"]
    refused = _search(client)
    assert refused["isError"] and "Retry in" in refused["content"][0]["text"]


def test_callers_have_separate_limits(client):
    for _ in range(2):
        _search(client, "u1")
    assert not _search(client, "u2")["isError"]


def test_free_tools_are_never_limited(client):
    for _ in range(5):
        r = client.post("/mcp", headers=HEADERS, json=_call("catalog_info", {}))
        assert not r.json()["result"]["isError"]


def test_refused_calls_are_logged_and_not_charged(client, charges, usage_folder):
    for _ in range(3):
        _search(client)
    assert len(charges) == 0  # no X-Actor-Request-ID here; check the logged outcome instead
    events = usage.read_events(usage_folder)
    assert [e["ok"] for e in events] == [True, True, False]
    assert events[0]["caller"] and events[0]["caller"] != "u1"  # hashed


def test_refused_call_is_not_charged_on_apify(client, charges):
    headers = {**HEADERS, "x-apify-user-id": "u9", "X-Actor-Request-ID": "r"}
    for _ in range(3):
        client.post("/mcp", headers=headers, json=_call("search_datasets", {"query": "x"}))
    assert len(charges) == 2


def test_stdio_has_no_caller_and_no_limit():
    class Ctx:
        request = None

    assert limits.caller_id(Ctx()) is None


async def test_busy_server_turns_data_calls_away(tight):
    lim = limits.limiter()
    await lim.jobs.acquire()  # the only slot is taken

    class Ctx:
        method = "tools/call"
        params = {"name": "query_data", "arguments": {}}

        class request:
            headers = {"x-apify-user-id": "u1"}

    async def never(ctx):
        raise AssertionError("should not run")

    result = await limits.rate_limit_middleware(Ctx(), never)
    assert result["isError"] and "busy" in result["content"][0]["text"]
