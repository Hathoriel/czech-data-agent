"""End-to-end flows over the real catalog, index and sources, through an MCP client.

Skipped unless CZECH_DATA_AGENT_LIVE=1: they need the built data/ folder and the network.
Run before publishing a build:  CZECH_DATA_AGENT_LIVE=1 uv run pytest tests/live -q
"""

import json
import os
from contextlib import asynccontextmanager

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("CZECH_DATA_AGENT_LIVE") != "1", reason="live: set CZECH_DATA_AGENT_LIVE=1"
)

STRUCTURE = "https://data.gov.cz/zdroj/datové-sady/00025593/271b0fb7c2abb7f44e12ad57617821b2"


@pytest.fixture(autouse=True)
def real_data(monkeypatch, tmp_path):
    """Undo the test suite's isolation: these tests use data/ as it is."""
    monkeypatch.setenv("CZECH_DATA_AGENT_USAGE", "off")


@asynccontextmanager
async def mcp():
    """An MCP client on the real server; yields call(tool, **args) -> result or {"error"}."""
    from mcp import Client

    from czech_data_agent import server

    async with Client(server.mcp) as client:

        async def call(tool: str, **args):
            result = await client.call_tool(tool, args)
            text = "".join(getattr(c, "text", "") for c in result.content)
            if result.is_error:
                return {"error": text}
            out = result.structured_content
            if out is None:
                return json.loads(text)
            return out["result"] if set(out) == {"result"} else out

        yield call


async def test_search_profile_query_and_cite():
    async with mcp() as call:
        results = await call("search_datasets", query="struktura území České republiky")
        [hit] = [r for r in results if r["id"] == STRUCTURE]
        profile = hit["data_profile"]
        assert profile["tables"][0]["rows"] > 6000
        assert any(c.startswith("obec_kod ") for c in profile["tables"][0]["columns"])
        detail = await call("get_dataset", id=STRUCTURE)
        url = next(d["download_url"] for d in detail["distributions"] if d["access"] == "table")
        out = await call("query_data", distribution=url, sql="SELECT count(*) AS n FROM data")
        assert out["rows"][0][0] > 6000
        assert out["source"]["citation"].startswith("Zdroj: Struktura území České republiky")


async def test_place_and_area_report():
    async with mcp() as call:
        places = (await call("resolve_place", name="v Jihlavě", level="obec"))["places"]
        assert places[0]["codes"]["csu"] == 586846
        report = await call("area_report", place="Jihlava")
        figures = {f["indicator"]: f for f in report["figures"]}
        assert 40_000 < figures["population"]["value"] < 60_000
        assert figures["births_per_1000"]["area"] == "SO ORP Jihlava"
        assert figures["population"]["country"] > 10_000_000
        assert all(f["source"].startswith("Zdroj:") for f in report["figures"])


async def test_folder_listing_source_loads():
    # ČHMÚ publishes a folder of daily files; the newest of each kind is loaded.
    async with mcp() as call:
        out = await call(
            "preview_data", distribution="https://opendata.chmi.cz/hydrology/recent/metadata/"
        )
        assert "folder listing" in out["note"] and out["tables"]
        assert out["source"]["publisher"] == "Český hydrometeorologický ústav"


async def test_catalog_changes():
    async with mcp() as call:
        out = await call("catalog_changes", since="2026-01-01", limit=5)
        assert out["history_starts"] and sum(out["counts"].values()) > 0
        assert len(out["changes"]) <= 5


async def test_unknown_things_are_errors_the_model_can_read():
    async with mcp() as call:
        assert "No Czech place" in (await call("area_report", place="Atlantida"))["error"]
        bad = await call("query_data", distribution="http://169.254.169.254/", sql="SELECT 1")
        assert "not a distribution" in bad["error"]
