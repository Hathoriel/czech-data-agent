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


def test_refused_calls_are_logged(client, usage_folder):
    for _ in range(3):
        _search(client)
    events = usage.read_events(usage_folder)
    assert [e["ok"] for e in events] == [True, True, False]
    assert events[0]["caller"] and events[0]["caller"] != "u1"  # hashed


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


def test_the_refusal_never_says_retry_in_0_s(monkeypatch):
    import asyncio

    from czech_data_agent import limits

    class Ctx:
        method = "tools/call"
        params = {"name": "list_publishers"}

    monkeypatch.setattr(limits, "caller_id", lambda ctx: "c1")
    monkeypatch.setattr(limits.Limiter, "check", lambda self, caller, tool: 0.2)
    result = asyncio.run(limits.rate_limit_middleware(Ctx(), None))
    assert "Retry in 1 s" in result["content"][0]["text"]


def _ctx(headers: dict):
    from types import SimpleNamespace

    return SimpleNamespace(request=SimpleNamespace(headers=headers, client=None))


def test_our_proxy_names_the_caller_with_the_secret(monkeypatch):
    from czech_data_agent.limits import caller_id

    monkeypatch.setenv("CZECH_DATA_AGENT_PROXY_SECRET", "s3cret")
    via_proxy = {"x-proxy-secret": "s3cret", "x-client-ip": "1.2.3.4", "x-forwarded-for": "9.9.9.9"}
    direct = {"x-forwarded-for": "1.2.3.4"}
    assert caller_id(_ctx(via_proxy)) == caller_id(_ctx(direct))


def test_a_client_ip_without_the_secret_is_ignored(monkeypatch):
    from czech_data_agent.limits import caller_id

    monkeypatch.setenv("CZECH_DATA_AGENT_PROXY_SECRET", "s3cret")
    forged = {"x-proxy-secret": "guess", "x-client-ip": "1.2.3.4", "x-forwarded-for": "9.9.9.9"}
    assert caller_id(_ctx(forged)) == caller_id(_ctx({"x-forwarded-for": "9.9.9.9"}))
