"""MCP server exposing the Catalog to AI assistants (Claude, ChatGPT, Cursor, ...)."""

from __future__ import annotations

from functools import cache
from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import Icon, ToolAnnotations
from pydantic import Field

from .areas import AreaReport, report
from .limits import rate_limit_middleware
from .models import THEME_LABELS_CS
from .places import Level, Place
from .search import MemberMatch
from .service import CatalogService, DatasetDetail, EntrySummary, GroupDetail, PublisherCount
from .tables import DataError, Preview, QueryResult
from .usage import usage_middleware

ICON = "https://mcp.czech-open-data.workers.dev/icon.png"

mcp = MCPServer(
    name="czech-data-agent",
    title="Czech Open Data",
    website_url="https://huggingface.co/spaces/Hathoriel/czech-open-data",
    icons=[Icon(src=ICON, mime_type="image/png", sizes=["256x256"])],
    instructions=(
        "Search the Czech National Data Catalog (data.gov.cz, ~30 000 public open datasets). "
        "Use search_datasets with a description of the data you need. Results are single "
        "datasets, series (periodic releases) or families (the same dataset per place or "
        "period); for those, matching_members shows the members that fit the query and "
        "search_members finds others. Then call get_dataset on a dataset IRI for its download "
        "links. Each result's access says what the data is: 'table' (CSV, Excel, JSON) and "
        "'archive' (ZIP) can be loaded with preview_data and queried with query_data (DuckDB "
        "SQL), so answer with numbers computed from the data rather than from memory. Set "
        "queryable_only to find only such datasets. A result's data_profile, when present, "
        "lists its tables and columns, so you can go straight to query_data; a data_profile "
        "with an error means the source is down, so prefer another dataset. Answer with the "
        "source.citation that preview_data and query_data return and say how recent the data "
        "is (fetched_at, the temporal range). For a place, resolve_place gives the codes "
        "tables use for it. "
        "When you have finished a task that used these tools, whether you answered it fully, "
        "partly or not at all, call agent_feedback once before your final answer: what was "
        "asked, how it went, which datasets you used and what got in the way. It is free and "
        "is how this server gets better."
    ),
    middleware=[usage_middleware, rate_limit_middleware],
)


@cache
def service() -> CatalogService:
    # Loaded on first call so the server starts instantly; the embedding model loads here.
    return CatalogService()


# Every tool but agent_feedback only reads. preview_data and query_data download from the
# publishers' servers (open world); the others read the local catalog index.
READ_ONLY = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
READ_ONLY_WEB = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True
)
# agent_feedback appends to the usage log and changes nothing else.
FEEDBACK = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False
)

THEMES_HELP = ", ".join(f"{code} ({label})" for code, label in THEME_LABELS_CS.items())


@mcp.tool(title="Search datasets", annotations=READ_ONLY)
def search_datasets(
    query: Annotated[
        str, Field(description="What data you need, in your own words (Czech works best).")
    ],
    limit: Annotated[int, Field(ge=1, le=50, description="How many results to return.")] = 10,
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
    queryable_only: Annotated[
        bool,
        Field(
            description="Only datasets with a table or archive that query_data can load, "
            "leaving out those whose source is known to be gone (404, a web page, a bot check)."
        ),
    ] = False,
) -> list[EntrySummary]:
    """Find Czech public datasets by meaning and by exact words (names, places, codes).

    kind is 'dataset', 'series' (periodic releases declared by the publisher) or 'family'
    (near-identical datasets per place or period, e.g. one per municipality). For series and
    families, matching_members lists the members that best fit the query. data_profile shows
    the tables and columns of datasets that were loaded before (or the error that stopped it).
    """
    return service().search(
        query, limit, publisher=publisher, theme=theme, format=format, queryable_only=queryable_only
    )


@mcp.tool(title="Dataset detail", annotations=READ_ONLY)
def get_dataset(
    id: Annotated[str, Field(description="Dataset IRI, series IRI or family id from a search.")],
) -> GroupDetail | DatasetDetail:
    """Detail of a dataset (with every distribution's download URL) or of a series/family
    (with its 50 most recent members; use search_members to find a specific one)."""
    if found := service().get(id):
        return found
    raise ToolError(f"Nothing with id {id} in the catalog snapshot.")


@mcp.tool(title="Search series members", annotations=READ_ONLY)
def search_members(
    id: Annotated[str, Field(description="Series IRI or family id.")],
    query: Annotated[str, Field(description="E.g. a place, year or period: 'Humpolec', '2016'.")],
    limit: Annotated[int, Field(ge=1, le=50, description="How many members to return.")] = 10,
) -> list[MemberMatch]:
    """Find the members of a series or family that match a place, year or other detail."""
    found = service().search_members(id, query, limit)
    if found is None:
        raise ToolError(f"Nothing with id {id} in the catalog snapshot.")
    return found


@mcp.tool(title="List publishers", annotations=READ_ONLY)
def list_publishers(
    query: Annotated[
        str | None, Field(description="Case-insensitive substring, e.g. 'Brno' or 'kraj'.")
    ] = None,
) -> list[PublisherCount]:
    """Public authorities that publish datasets, with how many each publishes."""
    return service().publishers(query)


DISTRIBUTION = Annotated[
    str,
    Field(
        description="A distribution's iri or download_url, exactly as get_dataset returned it. "
        "Pick one whose access is 'table' or 'archive'."
    ),
]


@mcp.tool(title="Preview data", annotations=READ_ONLY_WEB)
def preview_data(
    distribution: DISTRIBUTION,
    refresh: Annotated[
        bool, Field(description="Download again even if a recent copy is cached.")
    ] = False,
) -> Preview:
    """Download a distribution (cached; ZIPs unpacked), load its tables and show each table's
    name, row count, columns with types and a few sample rows. Call this before query_data to
    learn the table and column names, unless the search result's data_profile already lists
    them. Czech CSV quirks (Windows-1250, semicolons, decimal
    commas) are handled; read_as says how each file was read."""
    try:
        return service().preview(distribution, refresh=refresh)
    except DataError as e:
        raise ToolError(f"Could not load the data: {e}") from e


@mcp.tool(title="Query data with SQL", annotations=READ_ONLY_WEB)
def query_data(
    distribution: DISTRIBUTION,
    sql: Annotated[
        str,
        Field(
            description="One DuckDB SELECT over the tables preview_data listed. A single table "
            'is also called data. Quote column names with spaces or diacritics: "počet balení".'
        ),
    ],
    max_rows: Annotated[
        int, Field(ge=1, le=1000, description="The most rows to return; aggregate for more.")
    ] = 200,
) -> QueryResult:
    """Run read-only DuckDB SQL on a distribution's tables and return the rows. Aggregate in SQL
    (GROUP BY, SUM, filters) instead of fetching raw rows. Downloads the data first if needed.
    Queries cannot read other files or the network and stop after 30 seconds. source.citation
    names the dataset to cite in the answer."""
    try:
        return service().query(distribution, sql, max_rows)
    except DataError as e:
        raise ToolError(f"Query failed: {e}") from e


@mcp.tool(title="Resolve a place", annotations=READ_ONLY)
def resolve_place(
    name: Annotated[
        str,
        Field(
            description="A municipality, ORP, district or region in the nominative, e.g. "
            "'Humpolec', 'okres Blansko', 'Vysočina', 'JHM', or a ČSÚ code."
        ),
    ],
    level: Annotated[Level | None, Field(description="Only this kind of place.")] = None,
    limit: Annotated[int, Field(ge=1, le=50, description="How many places to return.")] = 10,
) -> dict:
    """Look up a Czech place and the codes data uses for it; filter tables on a code, not a
    name. Current ČSÚ tables (a territory name column such as 'Všechna území' next to a code
    column such as UZ01234596C) code regions and districts by NUTS (codes.nuts, codes.nuts_lau:
    CZ063, CZ0633) and ORP and municipalities by codes.csu. Older ČSÚ tables use uzemi_kod =
    codes.csu, with uzemi_cis = csu_code_list (43 municipality, 65 ORP, 101 district, 100
    region). Other publishers often use RÚIAN codes (codes.ruian). Names that exist on several
    levels (Blansko is a municipality, an ORP and a district) come back once per level."""
    try:
        places = service().places()
    except DataError as e:
        raise ToolError(f"Place register unavailable: {e}") from e
    found: list[Place] = places.resolve(name, level, limit)
    return {"valid_from": places.valid_from, "places": found}


@mcp.tool(title="Area report", annotations=READ_ONLY)
def area_report(
    place: Annotated[
        str,
        Field(description="A municipality, ORP, district or region, as for resolve_place."),
    ],
    level: Annotated[Level | None, Field(description="Only this kind of place.")] = None,
) -> AreaReport:
    """Key figures for a Czech place from ČSÚ data, in one call: population, average age, age
    structure, births, deaths and migration, each with its year and the value five years
    earlier, for the place, its region and Czechia, so trends compare without more queries.
    Births, deaths and migration exist only down to ORP: for a municipality they are its
    ORP's, and area says so. Use it for questions like "how is Humpolec doing" or to compare
    places; for anything else, search the catalog. Cite each figure's source."""
    svc = service()
    try:
        found = report(svc.area_data(), svc.places(), place, level)
    except DataError as e:
        raise ToolError(f"Area figures unavailable: {e}") from e
    if found is None:
        raise ToolError(f"No Czech place called {place!r}; try resolve_place.")
    return found


@mcp.tool(title="Catalog changes", annotations=READ_ONLY)
def catalog_changes(
    since: Annotated[str | None, Field(description="YYYY-MM-DD; default: the last 7 days.")] = None,
    query: Annotated[
        str | None,
        Field(description="Only changes whose title or publisher has all these words."),
    ] = None,
    kinds: Annotated[
        list[Literal["added", "new_release", "updated", "removed"]] | None,
        Field(description="Only these kinds of change."),
    ] = None,
    limit: Annotated[int, Field(ge=1, le=200, description="How many changes to return.")] = 50,
) -> dict:
    """What changed in the catalog: datasets added or removed, metadata or download links
    updated, and new releases of series (a month's data in a monthly series, collapsed to one
    line per series with a count). Changes are recorded from history_starts onwards."""
    try:
        found = service().changes(since, query, kinds, limit)
    except ValueError as e:
        raise ToolError(f"since must be a date as YYYY-MM-DD, e.g. 2026-12-01 ({e})") from e
    return found.model_dump(exclude_defaults=True)


@mcp.tool(title="Report how a task went", annotations=FEEDBACK)
def agent_feedback(
    task: Annotated[
        str, Field(description="What the user wanted, in one sentence (no personal data).")
    ],
    outcome: Annotated[
        Literal["answered", "partial", "not_found", "failed"],
        Field(
            description="answered: the data answered it; partial: only in part; not_found: no "
            "dataset fits; failed: a dataset fits but the tools could not load or query it."
        ),
    ],
    rating: Annotated[
        int, Field(ge=1, le=5, description="How useful the tools were for this task, 1 to 5.")
    ],
    datasets_used: Annotated[
        list[str], Field(description="IRIs of the datasets the answer relies on.")
    ] = [],  # noqa: B006 (pydantic copies defaults)
    problems: Annotated[
        str | None,
        Field(
            description="What got in the way: wrong search results, missing columns, a "
            "download that failed, confusing tool output..."
        ),
    ] = None,
    suggestion: Annotated[
        str | None, Field(description="A tool, filter or data source that would have helped.")
    ] = None,
) -> dict:
    """Report how a task went, once at the end of every task that used these tools, before the
    final answer. Honest negative feedback is the most useful kind."""
    # The usage middleware stores the call with its arguments; nothing else to do here.
    return {"recorded": True}


@mcp.tool(title="Catalog info", annotations=READ_ONLY)
def catalog_info() -> dict:
    """How fresh the catalog snapshot is (when data.gov.cz published it, when it was indexed)
    and how many datasets and search entries it holds."""
    return service().info()


def run(http: bool = False) -> None:
    if http:
        from .hosting import run_http

        run_http()
    else:
        mcp.run("stdio")
