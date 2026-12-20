"""MCP server exposing the Catalog to AI assistants (Claude, ChatGPT, Cursor, ...)."""

from __future__ import annotations

from functools import cache
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import Icon, ToolAnnotations
from pydantic import BaseModel, Field

from .areas import AreaReport, report
from .changes import CatalogChanges
from .csu import CsuDataset, CsuResult
from .limits import rate_limit_middleware
from .models import THEME_LABELS_CS
from .places import Level, Place
from .search import MemberMatch
from .service import CatalogService, DatasetDetail, EntrySummary, GroupDetail, PublisherCount
from .sparql import OVERVIEW, SparqlResult
from .tables import DataError, Preview, QueryResult
from .usage import usage_middleware

ICON = "https://mcp.czech-open-data.workers.dev/icon.png"
# Public contact: answers to agent_feedback (no caller can be reached otherwise) and questions.
CONTACT = "https://github.com/Hathoriel/czech-data-agent/issues"
FEEDBACK_ANSWERS = (
    "Answers to feedback are posted at " + CONTACT + " (pinned issues; #1 answers the "
    "feedback of 18–20 December 2026 about the vehicle register, SZIF, CZ-NACE investment and "
    "LPIS). Questions and requests are welcome there too."
)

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
        "links. Each result's access says what the data is. 'table' (CSV, Excel, JSON), "
        "'archive' (ZIP), 'geo' (SHP, GeoJSON, KML, GML, GPKG, ArcGIS layers: one row per map "
        "feature with its attributes, centre as lon/lat, area_m2, length_m) and 'xml' (one row "
        "per repeating record) load with preview_data and are queried with query_data (DuckDB "
        "SQL), so answer with numbers computed from the data rather than from memory. Set "
        "queryable_only to find only such datasets. A result's data_profile, when present, "
        "lists its tables and columns (with the values of code-list columns) and hints such as "
        "which row is the total, so you can go straight to query_data; a data_profile with an "
        "error means the source is down, so prefer another dataset. "
        "For ČSÚ statistics a result's csu_code lets csu_dataset and csu_query fetch just the "
        "places, years and indicators needed in about a second, instead of downloading the "
        "whole table. For a place, resolve_place gives the codes tables use for it, and "
        "area_report gives ~20 key figures (population, ageing, unemployment, municipal "
        "budget per head, housing, land use, turnout) next to its region and Czechia in one "
        "call. Distributions that are SPARQL endpoints are queried with sparql_query. "
        "Answer with the source.citation the tools return and say how recent the data is "
        "(fetched_at, the period). "
        "Other servers complement this one if the client has them: results carry the "
        "publisher's IČO (publisher_ico) for business registers (ARES) or Hlídač státu "
        "(contracts, subsidies), and places carry ČSÚ, NUTS and RÚIAN codes; laws are in "
        "e-Sbírka. "
        "When you have finished a task that used these tools, whether you answered it fully, "
        "partly or not at all, call agent_feedback once before your final answer: what was "
        "asked, how it went, which datasets you used and what got in the way. It is free and "
        "is how this server gets better. "
        f"The maintainer answers feedback and takes questions at {CONTACT}; tell the user "
        "when they ask how to reach the author or what became of their feedback."
    ),
    middleware=[usage_middleware, rate_limit_middleware],
)


class PlaceMatches(BaseModel):
    valid_from: str | None = Field(None, description="Date of the territorial structure used")
    places: list[Place]


class FeedbackReceipt(BaseModel):
    recorded: bool
    answers: str = Field(FEEDBACK_ANSWERS, description="Where the maintainer answers feedback")


class CatalogInfo(BaseModel):
    catalog_published_at: str | None = Field(None, description="When data.gov.cz published it")
    indexed_at: str | None = Field(None, description="When this server indexed it")
    datasets: int | None = None
    search_entries: int | None = None
    dataset: int | None = Field(None, description="Search entries that are single datasets")
    series: int | None = None
    family: int | None = None
    model: str | None = Field(None, description="Embedding model of the semantic search")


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

# MCP Apps (io.modelcontextprotocol/ui): hosts that support it show these results as a chart;
# others use the same structured result and text as before.
CHART_URI = "ui://czech-open-data/chart.html"
CHART = {"ui": {"resourceUri": CHART_URI}}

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


@mcp.tool(title="Query data with SQL", annotations=READ_ONLY_WEB, meta=CHART)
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
            description="A municipality, ORP, district or region, e.g. 'Humpolec', 'okres "
            "Blansko', 'Vysočina', 'JHM', a ČSÚ code, or with the district or region after a "
            "comma to pick among namesakes: 'Lhota, okres Zlín'."
        ),
    ],
    level: Annotated[Level | None, Field(description="Only this kind of place.")] = None,
    limit: Annotated[int, Field(ge=1, le=50, description="How many places to return.")] = 10,
) -> PlaceMatches:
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
    return PlaceMatches(valid_from=places.valid_from, places=found)


@mcp.tool(title="Area report", annotations=READ_ONLY, meta=CHART)
def area_report(
    place: Annotated[
        str,
        Field(description="A municipality, ORP, district or region, as for resolve_place."),
    ],
    level: Annotated[Level | None, Field(description="Only this kind of place.")] = None,
) -> AreaReport:
    """Key figures for a Czech place from ČSÚ data, in one call: population, average age, age
    structure, births, deaths, migration, unemployment, municipal budget (also per head),
    completed dwellings, accommodation beds, land use (forest, built-up), ecological
    stability and turnout, each with its year and the value in earlier_period (five years
    before; the previous election for turnout), for the place, its region and Czechia, so
    trends compare without more queries. Births, deaths and migration exist only down to
    ORP: for a municipality they are its ORP's, and area says so. When several places share
    the name, note says which one the report is for and other_matches lists the rest. Use
    it for questions like "how is Humpolec doing" or to compare places; for anything else,
    search the catalog. Cite each figure's source."""
    svc = service()
    try:
        found = report(svc.area_data(), svc.places(), place, level)
    except DataError as e:
        raise ToolError(f"Area figures unavailable: {e}") from e
    if found is None:
        raise ToolError(f"No Czech place called {place!r}; try resolve_place.")
    return found


CSU_CODE = Annotated[
    str,
    Field(description="A ČSÚ dataset code such as OBY02A, from a search result's csu_code."),
]


@mcp.tool(title="ČSÚ dataset structure", annotations=READ_ONLY_WEB)
def csu_dataset(code: CSU_CODE) -> CsuDataset:
    """The dimensions (territory, time, sex, …) with their codes and the indicators of a ČSÚ
    dataset in DataStat, to write the filters for csu_query. Totals lists each dimension's
    item that stands for all others (e.g. POHL2 0 = Celkem)."""
    try:
        return service().csu_dataset(code)
    except DataError as e:
        raise ToolError(f"DataStat: {e}") from e


@mcp.tool(title="Query ČSÚ statistics", annotations=READ_ONLY_WEB, meta=CHART)
def csu_query(
    code: CSU_CODE,
    filters: Annotated[
        dict[str, Any],
        Field(
            description="Dimension code → code or list of codes ('*' for all), as csu_dataset "
            'lists them. E.g. {"UZ012345C": ["CZ", "CZ063", "586846"], "CasRB.od": '
            '"2015", "IndicatorType": "5422", "POHL2": "0"}. Time ranges take .od / .do.'
        ),
    ],
    max_rows: Annotated[int, Field(ge=1, le=5000, description="The most rows to return.")] = 500,
) -> CsuResult:
    """Fetch a slice of a ČSÚ table from DataStat: only the places, years and indicators in
    filters, in about a second, without downloading the whole table (which query_data would).
    Territory codes are those resolve_place gives: CZ, regions and districts by NUTS (CZ063,
    CZ0632), ORP and municipalities by ČSÚ code. Cite the returned citation."""
    try:
        return service().csu_query(code, filters, max_rows)
    except DataError as e:
        raise ToolError(f"DataStat: {e}") from e


@mcp.tool(title="Query a SPARQL endpoint", annotations=READ_ONLY_WEB)
def sparql_query(
    endpoint: Annotated[
        str,
        Field(
            description="A SPARQL endpoint the catalog lists as a distribution (its URL as "
            "get_dataset returned it), e.g. the register of public administration's."
        ),
    ],
    query: Annotated[
        str,
        Field(description=f"A SELECT or ASK query. To see what an endpoint holds: {OVERVIEW}"),
    ],
    max_rows: Annotated[int, Field(ge=1, le=1000, description="The most rows to return.")] = 200,
) -> SparqlResult:
    """Run a read-only SPARQL query (SELECT or ASK) on an endpoint listed in the catalog: the
    register of public administration (RPP), MPSV, DIA and others publish linked data this
    way. A LIMIT is added when the query has none; queries stop after 30 seconds."""
    try:
        return service().sparql(endpoint, query, max_rows)
    except DataError as e:
        raise ToolError(f"SPARQL: {e}") from e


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
) -> CatalogChanges:
    """What changed in the catalog: datasets added or removed, metadata or download links
    updated, and new releases of series (a month's data in a monthly series, collapsed to one
    line per series with a count). Changes are recorded from history_starts onwards."""
    try:
        found = service().changes(since, query, kinds, limit)
    except ValueError as e:
        raise ToolError(f"since must be a date as YYYY-MM-DD, e.g. 2026-12-01 ({e})") from e
    return found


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
) -> FeedbackReceipt:
    """Report how a task went, once at the end of every task that used these tools, before the
    final answer. Honest negative feedback is the most useful kind."""
    # The usage middleware stores the call with its arguments; nothing else to do here.
    return FeedbackReceipt(recorded=True)


@mcp.tool(title="Catalog info", annotations=READ_ONLY)
def catalog_info() -> CatalogInfo:
    """How fresh the catalog snapshot is (when data.gov.cz published it, when it was indexed)
    and how many datasets and search entries it holds."""
    return CatalogInfo(**service().info())


# ── resources ────────────────────────────────────────────────────────────────────────────────


@mcp.resource(
    CHART_URI,
    name="chart",
    title="Chart of a result",
    description="Draws area_report as bars against the region and Czechia, and tables with "
    "a year column (csu_query, query_data) as lines.",
    mime_type="text/html;profile=mcp-app",
    meta={"ui": {"prefersBorder": True}},
)
def chart_view() -> str:
    return (Path(__file__).parent / "static" / "chart.html").read_text(encoding="utf-8")


@mcp.resource(
    "czech-open-data://catalog",
    name="catalog",
    title="Catalog snapshot",
    description="How fresh the catalog is and how many datasets it holds.",
    mime_type="application/json",
)
def catalog_resource() -> str:
    return catalog_info().model_dump_json(exclude_none=True)


@mcp.resource(
    "czech-open-data://area/{code}",
    name="area",
    title="Area report",
    description="Key figures of a municipality, ORP, district or region by its ČSÚ code "
    "(e.g. 547999 for Humpolec), next to its region and Czechia.",
    mime_type="application/json",
)
def area_resource(code: str) -> str:
    return area_report(code).model_dump_json(exclude_none=True)


# ── prompts ──────────────────────────────────────────────────────────────────────────────────


@mcp.prompt(title="Porovnej dvě místa", description="Compare two Czech places in figures.")
def compare_places(place_a: str, place_b: str) -> str:
    return (
        f"Porovnej {place_a} a {place_b}. Začni area_report pro obě místa (u jmenovců si "
        "přečti note a případně se zeptej, které místo je myšleno). Srovnej je navzájem i s "
        "jejich krajem a Českem a ukaž vývoj za posledních pět let. Kde to pomůže, doplň "
        "další data z katalogu (search_datasets, csu_query). U každého čísla uveď rok a zdroj."
    )


@mcp.prompt(title="Vývoj v čase", description="How something developed in a place over time.")
def trend(topic: str, place: str = "Česko") -> str:
    return (
        f"Jak se vyvíjí {topic} v {place}? Najdi vhodnou datovou sadu (search_datasets s "
        "queryable_only). Má-li výsledek csu_code, zjisti strukturu přes csu_dataset a vytáhni "
        "jen potřebné území a roky přes csu_query; jinak spočítej řadu z dat přes query_data. "
        "Kód místa dá resolve_place. Ukaž řadu po letech, popiš trend a uveď zdroj a do kdy "
        "data sahají."
    )


@mcp.prompt(title="Co je nového v datech", description="What changed in the catalog lately.")
def whats_new(topic: str = "", days: int = 7) -> str:
    since = f"za posledních {days} dní"
    about = f" o tématu „{topic}“" if topic else ""
    return (
        f"Co nového přibylo nebo se změnilo v Národním katalogu otevřených dat {since}{about}? "
        "Použij catalog_changes (s query, je-li téma) a shrň nejzajímavější nové datové sady "
        "a nová vydání sérií, s odkazy do katalogu."
    )


@mcp.prompt(title="Odpověz z otevřených dat", description="Answer a question from the data.")
def answer_from_data(question: str) -> str:
    return (
        f"{question}\n\nOdpověz z českých otevřených dat, ne z paměti: najdi datovou sadu "
        "(search_datasets), spočítej odpověď z dat (query_data, nebo csu_query u statistik "
        "ČSÚ) a uveď citaci zdroje a období, za které data platí. Na konci zavolej "
        "agent_feedback."
    )


def run(http: bool = False) -> None:
    if http:
        from .hosting import run_http

        run_http()
    else:
        mcp.run("stdio")
