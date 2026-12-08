"""MCP server exposing the Catalog to AI assistants (Claude, ChatGPT, Cursor, ...)."""

from __future__ import annotations

from functools import cache
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from .models import THEME_LABELS_CS
from .service import CatalogService, DatasetDetail, DatasetSummary, PublisherCount

mcp = MCPServer(
    name="czech-data-agent",
    instructions=(
        "Search the Czech National Data Catalog (data.gov.cz, ~30 000 public open datasets). "
        "Use search_datasets with a Czech or English description of the data you need, then "
        "get_dataset for the download links. Always cite the dataset's catalog_url."
    ),
)


@cache
def service() -> CatalogService:
    # Loaded on first call so the server starts instantly; the embedding model loads here.
    return CatalogService()


THEMES_HELP = ", ".join(f"{code} ({label})" for code, label in THEME_LABELS_CS.items())


@mcp.tool()
def search_datasets(
    query: Annotated[
        str, Field(description="What data you need, in your own words (Czech works best).")
    ],
    limit: Annotated[int, Field(ge=1, le=50)] = 10,
    publisher: Annotated[
        str | None, Field(description="Exact publisher name, as returned by list_publishers.")
    ] = None,
    theme: Annotated[str | None, Field(description=f"EU theme code: {THEMES_HELP}")] = None,
    format: Annotated[
        str | None,
        Field(
            description="Only datasets with a distribution in this format, e.g. CSV, JSON, XLSX."
        ),
    ] = None,
) -> list[DatasetSummary]:
    """Find Czech public datasets by meaning, not just exact words.

    Returns standalone datasets and whole dataset series (a series groups many periodic
    members, e.g. one per month; see series_member_count).
    """
    return service().search(query, limit, publisher=publisher, theme=theme, format=format)


@mcp.tool()
def get_dataset(
    iri: Annotated[str, Field(description="Dataset IRI from search_datasets.")],
) -> DatasetDetail | str:
    """Full detail of one dataset: description, keywords and every distribution with its download URL.

    For a dataset series, also lists its most recent members.
    """
    return service().get(iri) or f"No dataset with IRI {iri} in the catalog snapshot."


@mcp.tool()
def list_publishers(
    query: Annotated[
        str | None, Field(description="Case-insensitive substring, e.g. 'Brno' or 'kraj'.")
    ] = None,
) -> list[PublisherCount]:
    """Public authorities that publish datasets, with how many each publishes."""
    return service().publishers(query)


def run() -> None:
    mcp.run("stdio")
