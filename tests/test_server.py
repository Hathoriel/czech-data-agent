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


async def test_every_tool_declares_its_output(mcp):
    tools = await mcp.list_tools()
    assert all(t.output_schema for t in tools), [t.name for t in tools if not t.output_schema]


async def test_results_that_chart_point_to_the_chart_view(mcp):
    tools = {t.name: t for t in await mcp.list_tools()}
    for name in ("area_report", "csu_query", "query_data"):
        assert tools[name].meta == {"ui": {"resourceUri": server.CHART_URI}}
    [content] = await mcp.read_resource(server.CHART_URI)
    assert content.mime_type == "text/html;profile=mcp-app"
    assert "ui/initialize" in content.content and "ui/notifications/tool-result" in content.content


async def test_prompts(mcp):
    names = {p.name for p in await mcp.list_prompts()}
    assert names == {"compare_places", "trend", "whats_new", "answer_from_data"}
    got = await mcp.get_prompt("compare_places", {"place_a": "Humpolec", "place_b": "Telč"})
    assert "area_report" in got.messages[0].content.text


async def test_search_results_carry_the_publishers_ico(mcp, service):
    from czech_data_agent.models import Publisher

    ovm = "https://rpp-opendata.egon.gov.cz/odrpp/zdroj/orgán-veřejné-moci/00025593"
    assert Publisher(iri=ovm, name="ČSÚ").ico == "00025593"
    assert Publisher(iri="https://data.gov.cz/zdroj/poskytovatel/x", name="X").ico is None


async def test_instructions_point_to_complementary_servers():
    assert "publisher_ico" in server.mcp.instructions and "ARES" in server.mcp.instructions
