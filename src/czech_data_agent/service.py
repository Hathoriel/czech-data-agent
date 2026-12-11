"""Catalog operations shared by the MCP server and the CLI."""

from __future__ import annotations

import json
import os
import threading
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from .access import ACCESS_LABELS_CS, ACCESS_RANK, QUERYABLE, Access
from .catalog import load_snapshot
from .embeddings import CachedEmbedder, Embedder, SentenceTransformerEmbedder
from .entries import load_entries
from .models import Dataset, Distribution, SearchEntry
from .places import COLUMNS as PLACE_COLUMNS
from .places import STRUCTURE_DATASET, Places
from .profiles import (
    DataProfile,
    ProfileStore,
    from_error,
    from_preview,
    is_dead,
    is_outdated,
)
from .search import DenseIndex, Filters, HybridSearcher, MemberMatch, Mode
from .tables import DataError, Limits, Preview, QueryResult, Source, TableStore

# The MCP client may start the server from any working directory, so the default is
# anchored to the repository, not the cwd.
DATA_DIR = Path(
    os.environ.get("CZECH_DATA_AGENT_DATA", Path(__file__).resolve().parents[2] / "data")
)


@dataclass(frozen=True)
class Paths:
    root: Path = DATA_DIR

    @property
    def dump(self) -> Path:
        return self.root / "nkod.trig"

    @property
    def snapshot(self) -> Path:
        return self.root / "catalog.jsonl.gz"

    @property
    def entries(self) -> Path:
        return self.root / "entries.jsonl.gz"

    @property
    def index(self) -> Path:
        return self.root / "chroma"

    @property
    def embedding_cache(self) -> Path:
        return self.root / "embedding-cache.sqlite"

    @property
    def cache(self) -> Path:
        """Downloaded Distributions and their DuckDB tables."""
        return self.root / "cache"

    @property
    def warm(self) -> Path:
        """Loaded copies of the most used Distributions, shipped with the index (`warm`)."""
        return self.root / "warm"

    @property
    def profiles(self) -> Path:
        """Data Profiles: tables and columns of queryable datasets."""
        return self.root / "profiles.jsonl"

    @property
    def places(self) -> Path:
        """Municipalities, ORP, districts and regions with their codes."""
        return self.root / "places.json"

    @property
    def areas(self) -> Path:
        """Key figures of every place, for area_report."""
        return self.root / "areas.json.gz"

    @property
    def changes(self) -> Path:
        """Catalog Changes between daily snapshots."""
        return self.root / "changes.jsonl"

    @property
    def info(self) -> Path:
        """When the snapshot was published and indexed, and how big it is."""
        return self.root / "snapshot-info.json"


def default_embedder(paths: Paths, model: str | None = None) -> Embedder:
    inner = SentenceTransformerEmbedder(model) if model else SentenceTransformerEmbedder()
    return CachedEmbedder(inner, paths.embedding_cache)


_FORMAT_PREFERENCE = ["CSV", "TSV", "XLSX", "XLS", "ODS", "JSON", "TXT"]


def query_preference(dist: Distribution) -> tuple[int, int]:
    """Order a Dataset's Distributions so the easiest one to query comes first."""
    fmt = (dist.format or "").upper()
    pref = _FORMAT_PREFERENCE.index(fmt) if fmt in _FORMAT_PREFERENCE else len(_FORMAT_PREFERENCE)
    return ACCESS_RANK.index(dist.access), pref


def _shorten(text: str, chars: int) -> str:
    return text if len(text) <= chars else text[:chars].rsplit(" ", 1)[0] + "…"


def _temporal(start: str | None, end: str | None) -> str | None:
    return f"{start or '?'} – {end or '?'}" if (start or end) else None


class EntrySummary(BaseModel):
    """What a search returns per Search Entry: enough to choose, not everything."""

    id: str
    kind: Literal["dataset", "series", "family"]
    title: str
    description: str
    publisher: str | None
    publisher_ico: str | None = Field(
        None, description="The publisher's IČO, for business registers (ARES) or Hlídač státu"
    )
    themes: list[str]
    formats: list[str]
    access: Access
    access_note: str
    periodicity: str | None
    temporal: str | None
    member_count: int
    matching_members: list[MemberMatch] = []
    catalog_url: str
    csu_code: str | None = Field(
        None,
        description="ČSÚ dataset code (e.g. OBY02A): csu_query fetches just the places and "
        "years needed, without downloading the whole table",
    )
    data_profile: DataProfile | None = Field(
        None,
        description="Tables and columns of one of its datasets, if already loaded once; "
        "an error means the source could not be downloaded or read.",
    )
    score: float | None = None


class DatasetDetail(BaseModel):
    iri: str
    title: str
    description: str
    publisher: str | None
    publisher_ico: str | None = None
    themes: list[str]
    keywords: list[str]
    periodicity: str | None
    temporal: str | None
    distributions: list[Distribution]
    part_of: str | None = None
    catalog_url: str
    csu_code: str | None = Field(None, description="ČSÚ dataset code, for csu_query")
    data_profile: DataProfile | None = None


class GroupDetail(EntrySummary):
    """A series or family: its own metadata plus its members."""

    keywords: list[str]
    members: list[MemberMatch]


class PublisherCount(BaseModel):
    name: str
    dataset_count: int


def summarize(e: SearchEntry, description_chars: int = 300) -> EntrySummary:
    return EntrySummary(
        id=e.id,
        kind=e.kind,
        title=e.title,
        description=_shorten(e.description, description_chars),
        publisher=e.publisher.name if e.publisher else None,
        publisher_ico=e.publisher.ico if e.publisher else None,
        themes=e.theme_labels,
        formats=e.formats,
        access=e.access,
        access_note=ACCESS_LABELS_CS[e.access],
        periodicity=e.periodicity,
        temporal=_temporal(e.temporal_start, e.temporal_end),
        member_count=len(e.members),
        catalog_url=e.catalog_url,
    )


def _limits_from_env() -> Limits:
    # Hosts with a request deadline shorten the download timeout so that download + query
    # still fit in it.
    timeout = os.environ.get("CZECH_DATA_AGENT_DOWNLOAD_TIMEOUT_S")
    if not timeout:
        return Limits()
    seconds = float(timeout)
    return Limits(download_timeout_s=seconds, listing_timeout_s=seconds, total_timeout_s=seconds)


class CatalogService:
    def __init__(
        self,
        paths: Paths = Paths(),
        embedder: Embedder | None = None,
        tables: TableStore | None = None,
    ) -> None:
        self.paths = paths
        seed = os.environ.get("CZECH_DATA_AGENT_WARM") or paths.warm
        self.tables = tables or TableStore(
            paths.cache, _limits_from_env(), seed=Path(seed) if Path(seed).is_dir() else None
        )
        self._urls: dict[str, str] | None = None  # Distribution IRI or URL → URL to fetch
        self._owners: dict[str, str] = {}  # URL to fetch → Dataset IRI
        self.profiles = ProfileStore(paths.profiles)
        self._places: Places | None = None
        self._areas: dict | None = None
        self._build_lock = threading.Lock()  # one cold build of places/areas, not one per call
        self.datasets: dict[str, Dataset] = load_snapshot(paths.snapshot)
        self.entries: dict[str, SearchEntry] = load_entries(paths.entries)
        self.dense = DenseIndex(paths.index, embedder or default_embedder(paths))
        self.searcher = HybridSearcher(self.entries, self.datasets, self.dense)

    def search(
        self,
        query: str,
        limit: int = 10,
        publisher: str | None = None,
        theme: str | None = None,
        format: str | None = None,
        mode: Mode = "hybrid+members",
        queryable_only: bool = False,
    ) -> list[EntrySummary]:
        filters = Filters(
            publisher=publisher, theme=theme, format=format, queryable_only=queryable_only
        )
        results = []
        # queryable_only promises data that loads: drop sources known to be gone, so ask the
        # index for extra hits to still fill the limit.
        wanted = limit * 2 if queryable_only else limit
        for hit in self.searcher.search(query, wanted, filters, mode):
            profile = self.profile_of(hit.entry_id)
            if queryable_only and is_dead(profile):
                continue
            summary = summarize(self.entries[hit.entry_id])
            summary.score = hit.score
            summary.matching_members = hit.matching_members
            summary.data_profile = profile
            summary.csu_code = self.csu_code_of(hit.entry_id)
            results.append(summary)
        return results[:limit]

    def get(self, id: str, max_members: int = 50) -> GroupDetail | DatasetDetail | None:
        entry = self.entries.get(id)
        if entry is not None and entry.members:
            newest = sorted(
                (self.datasets[m] for m in entry.members),
                key=lambda d: (d.temporal_end or "", d.title),
                reverse=True,
            )[:max_members]
            return GroupDetail(
                **summarize(entry, description_chars=4000).model_dump(
                    exclude={"data_profile", "csu_code"}
                ),
                data_profile=self.profile_of(id),
                csu_code=self.csu_code_of(id),
                keywords=entry.keywords,
                members=[MemberMatch(iri=d.iri, title=d.title) for d in newest],
            )
        d = self.datasets.get(id)
        if d is None:
            return None
        parent = self.searcher.entry_of.get(d.iri)
        return DatasetDetail(
            iri=d.iri,
            title=d.title,
            description=d.description,
            publisher=d.publisher.name if d.publisher else None,
            publisher_ico=d.publisher.ico if d.publisher else None,
            themes=d.theme_labels,
            keywords=d.keywords,
            periodicity=d.periodicity,
            temporal=_temporal(d.temporal_start, d.temporal_end),
            distributions=sorted(d.distributions, key=query_preference),
            part_of=parent if parent != d.iri else None,
            catalog_url=d.catalog_url,
            csu_code=self.csu_code_of(d.iri),
            data_profile=self.profiles.get(d.iri),
        )

    def csu_code_of(self, id: str) -> str | None:
        """The ČSÚ DataStat code of a dataset, or of a series' or family's first member."""
        from .csu import code_in_url

        entry = self.entries.get(id)
        for iri in (entry.members if entry and entry.members else None) or [id]:
            d = self.datasets.get(iri)
            for dist in d.distributions if d else []:
                if code := code_in_url(dist.url):
                    return code
        return None

    def info(self) -> dict:
        return json.loads(self.paths.info.read_text()) if self.paths.info.exists() else {}

    def search_members(self, id: str, query: str, limit: int = 10) -> list[MemberMatch] | None:
        if id not in self.entries:
            return None
        return self.searcher.matching_members(id, query, limit)

    def publishers(self, query: str | None = None) -> list[PublisherCount]:
        counts = Counter(d.publisher.name for d in self.datasets.values() if d.publisher)
        needle = (query or "").casefold()
        return [
            PublisherCount(name=name, dataset_count=n)
            for name, n in counts.most_common()
            if needle in name.casefold()
        ]

    def _catalog_url(self, ref: str) -> str:
        """A Distribution IRI or URL → the URL to fetch, if the Catalog lists it.

        Only URLs the Catalog publishes are fetched, so the tools cannot be pointed at
        arbitrary hosts (internal services, local files)."""
        if self._urls is None:  # built whole, then published: callers may be threads
            urls: dict[str, str] = {}
            owners: dict[str, str] = {}
            for d in self.datasets.values():
                for dist in d.distributions:
                    if dist.url:
                        urls[dist.iri] = dist.url
                        owners.setdefault(dist.url, d.iri)
                        for u in (dist.download_url, dist.access_url):
                            if u:
                                urls.setdefault(u, dist.url)
            self._owners = owners
            self._urls = urls
        url = self._urls.get(ref)
        if url is None:
            raise DataError(
                "not a distribution of any dataset in the catalog; pass a distribution iri or "
                "download_url exactly as get_dataset returned it"
            )
        return url

    def places(self, rebuild: bool = False) -> Places:
        """The place register; built from ČSÚ's territorial structure on first use."""
        if self._places is not None and not rebuild:
            return self._places
        with self._build_lock:
            return self._load_places(rebuild)

    def _load_places(self, rebuild: bool) -> Places:
        if self._places is None or rebuild:
            if self.paths.places.exists() and not rebuild:
                self._places = Places.load(self.paths.places)
            else:
                d = self.datasets.get(STRUCTURE_DATASET)
                url = (
                    next((x.url for x in d.distributions if x.access == "table"), None)
                    if d
                    else None
                )
                if url is None:
                    raise DataError("the catalog no longer lists ČSÚ's territorial structure")
                cols = ", ".join(PLACE_COLUMNS)
                result = self.query(
                    url,
                    f"SELECT {cols} FROM data "
                    "WHERE platnost_datum = (SELECT max(platnost_datum) FROM data)",
                    max_rows=100_000,
                )
                rows = [dict(zip(result.columns, r, strict=True)) for r in result.rows]
                self._places = Places(rows, valid_from=rows[0]["platnost_datum"] if rows else None)
                self._places.save(self.paths.places)
        return self._places

    def area_data(self, rebuild: bool = False) -> dict:
        """Key figures of every place; extracted from ČSÚ tables on first use (minutes)."""
        if self._areas is not None and not rebuild:
            return self._areas
        with self._build_lock:
            return self._load_areas(rebuild)

    def _load_areas(self, rebuild: bool) -> dict:
        from . import areas

        if self._areas is None or rebuild:
            if self.paths.areas.exists() and not rebuild:
                self._areas = areas.load(self.paths.areas)
            else:
                self._areas = areas.build(self)
                areas.save(self._areas, self.paths.areas)
        return self._areas

    def changes(
        self,
        since: str | None = None,
        query: str | None = None,
        kinds: list[str] | None = None,
        limit: int = 50,
    ):
        from datetime import date, timedelta

        from .changes import ChangeLog, summarize
        from .lexical import tokenize

        log = ChangeLog(self.paths.changes)
        if since is None:
            since = (date.today() - timedelta(days=7)).isoformat()
        else:
            since = date.fromisoformat(since.strip()).isoformat()  # ValueError if not a date
        matches = None
        if query:
            wanted = set(tokenize(query))
            matches = lambda text: wanted <= set(tokenize(text))  # noqa: E731
        titles = {e.id: e.title for e in self.entries.values() if e.kind != "dataset"}
        return summarize(log.read(since), since, log.first_day(), titles, matches, kinds, limit)

    def profile_targets(
        self, retry_errors: bool = False, upgrade: bool = False
    ) -> list[tuple[str, str]]:
        """(Search Entry id, distribution URL) for every queryable entry without a profile;
        with upgrade, also those whose profile was made by older code.

        A series or family is profiled through its newest member: members share a layout."""
        targets = []
        for entry in self.entries.values():
            if entry.access not in QUERYABLE:
                continue
            current = self.profile_of(entry.id)
            if current and not (
                (retry_errors and current.error) or (upgrade and is_outdated(current))
            ):
                continue
            ids = entry.members or [entry.id]
            newest = max(
                (self.datasets[i] for i in ids if i in self.datasets),
                key=lambda d: (d.temporal_end or "", d.title),
                default=None,
            )
            dists = sorted(newest.distributions, key=query_preference) if newest else []
            best = next((x for x in dists if x.access in QUERYABLE and x.url), None)
            if best:
                targets.append((entry.id, best.url))
        return targets

    def profile_of(self, entry_id: str) -> DataProfile | None:
        entry = self.entries.get(entry_id)
        if entry is None or entry.access not in QUERYABLE:
            return None
        return self.profiles.first_of(entry.members or [entry.id])

    def source(self, url: str) -> Source | None:
        d = self.datasets.get(self._owners.get(url, ""))
        if d is None:
            return None
        publisher = d.publisher.name if d.publisher else None
        temporal = _temporal(d.temporal_start, d.temporal_end)
        cite = ", ".join(x for x in (d.title, publisher, d.catalog_url) if x)
        return Source(
            dataset=d.iri,
            title=d.title,
            publisher=publisher,
            publisher_ico=d.publisher.ico if d.publisher else None,
            catalog_url=d.catalog_url,
            temporal=temporal,
            citation=f"Zdroj: {cite}",
        )

    def _record_profile(self, url: str, preview: Preview | None, error: str | None = None):
        dataset = self._owners.get(url)
        if dataset is None:
            return
        if preview is not None:
            self.profiles.record(from_preview(dataset, preview))
            return
        current = self.profiles.get(dataset)
        if error and (current is None or current.error or current.distribution == url):
            # A dead secondary distribution (a PDF, an old link) must not hide a dataset whose
            # main table loads.
            self.profiles.record(from_error(dataset, url, error))

    def preview(self, ref: str, refresh: bool = False) -> Preview:
        url = self._catalog_url(ref)
        try:
            result = self.tables.preview(url, refresh=refresh)
        except DataError as e:
            self._record_profile(url, None, str(e))
            raise
        self._record_profile(url, result)
        result.source = self.source(url)
        return result

    def csu_dataset(self, code: str):
        from . import csu

        return csu.describe(self.tables._http(), code)

    def csu_query(self, code: str, filters: dict, max_rows: int = 500):
        from . import csu

        return csu.query(self.tables._http(), code, filters, max_rows)

    def sparql(self, ref: str, query: str, max_rows: int = 200):
        """Run a SELECT or ASK on a SPARQL endpoint that the Catalog lists."""
        from . import sparql

        url = self._catalog_url(ref)
        if "sparql" not in url.lower():
            raise DataError("not a SPARQL endpoint; pass one whose URL get_dataset listed")
        result = sparql.run(self.tables._http(), url, query, max_rows)
        result.source = self.source(url)
        return result

    def query(self, ref: str, sql: str, max_rows: int = 200) -> QueryResult:
        url = self._catalog_url(ref)
        result = self.tables.query(url, sql, max_rows)
        dataset = self._owners.get(url)
        current = self.profiles.get(dataset) if dataset else None
        stale = current is not None and (
            current.error
            or (current.distribution == url and current.profiled_at != result.fetched_at)
        )
        if dataset and (current is None or stale):
            self._record_profile(url, self.tables.preview(url))
        result.source = self.source(url)
        return result
