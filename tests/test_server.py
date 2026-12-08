import json

import pytest

from czech_data_agent import server
from czech_data_agent.service import CatalogService

DS = "https://example.test/ds/"


@pytest.fixture
def mcp(monkeypatch, paths, embedder, datasets):
    svc = CatalogService(paths, embedder)
    svc.index.build(datasets.values())
    monkeypatch.setattr(server, "service", lambda: svc)
    return server.mcp


async def test_exposes_three_tools(mcp):
    tools = {t.name: t for t in await mcp.list_tools()}
    assert set(tools) == {"search_datasets", "get_dataset", "list_publishers"}
    assert "query" in tools["search_datasets"].input_schema["required"]


async def test_search_tool_returns_structured_results(mcp):
    result = await mcp.call_tool("search_datasets", {"query": "nehody chodců", "limit": 1})
    assert not result.is_error
    payload = result.structured_content["result"]
    assert payload[0]["iri"] == DS + "accidents"
    assert payload[0]["catalog_url"].startswith("https://data.gov.cz/")


async def test_get_dataset_tool_includes_download_urls(mcp):
    result = await mcp.call_tool("get_dataset", {"iri": DS + "accidents"})
    text = json.dumps(result.structured_content, ensure_ascii=False)
    assert "https://example.test/accidents.csv" in text
