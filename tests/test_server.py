import json

import pytest

from czech_data_agent import server

from .conftest import DS


@pytest.fixture
def mcp(monkeypatch, service):
    monkeypatch.setattr(server, "service", lambda: service)
    return server.mcp


async def test_exposes_tools(mcp):
    tools = {t.name: t for t in await mcp.list_tools()}
    assert set(tools) >= {
        "search_datasets",
        "get_dataset",
        "search_members",
        "list_publishers",
        "catalog_info",
        "preview_data",
        "query_data",
    }
    assert "query" in tools["search_datasets"].input_schema["required"]


async def test_search_tool_returns_structured_results(mcp):
    result = await mcp.call_tool("search_datasets", {"query": "nehody chodců", "limit": 1})
    assert not result.is_error
    payload = result.structured_content["result"]
    assert payload[0]["id"] == DS + "accidents"
    assert payload[0]["catalog_url"].startswith("https://data.gov.cz/")


async def test_get_dataset_tool_includes_download_urls(mcp):
    result = await mcp.call_tool("get_dataset", {"id": DS + "accidents"})
    assert "https://example.test/accidents.csv" in json.dumps(result.structured_content)


async def test_search_members_tool(mcp, service):
    family_id = next(i for i, e in service.entries.items() if e.kind == "family")
    result = await mcp.call_tool("search_members", {"id": family_id, "query": "Humpolec"})
    assert "ZPS obec Humpolec" in json.dumps(result.structured_content, ensure_ascii=False)
