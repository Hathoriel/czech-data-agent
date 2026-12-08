"""Catalog operations shared by the MCP server and the CLI."""

from __future__ import annotations

import os
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel

from .catalog import load_snapshot
from .embeddings import Embedder, SentenceTransformerEmbedder
from .models import Dataset, Distribution
from .search import SearchIndex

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
    def index(self) -> Path:
        return self.root / "chroma"


class DatasetSummary(BaseModel):
    """What a search returns per Search Entry: enough to choose, not everything."""

    iri: str
    title: str
    description: str
    publisher: str | None
    themes: list[str]
    formats: list[str]
    periodicity: str | None
    temporal: str | None
    is_series: bool
    series_member_count: int
    catalog_url: str
    score: float | None = None


class DatasetDetail(DatasetSummary):
    keywords: list[str]
    distributions: list[Distribution]
    series_iri: str | None
    recent_series_members: list[str] = []


class PublisherCount(BaseModel):
    name: str
    dataset_count: int


def _temporal(d: Dataset) -> str | None:
    if not (d.temporal_start or d.temporal_end):
        return None
    return f"{d.temporal_start or '?'} – {d.temporal_end or '?'}"


def summarize(
    d: Dataset, score: float | None = None, description_chars: int = 300
) -> DatasetSummary:
    desc = d.description
    if len(desc) > description_chars:
        desc = desc[:description_chars].rsplit(" ", 1)[0] + "…"
    return DatasetSummary(
        iri=d.iri,
        title=d.title,
        description=desc,
        publisher=d.publisher.name if d.publisher else None,
        themes=d.theme_labels,
        formats=d.formats,
        periodicity=d.periodicity,
        temporal=_temporal(d),
        is_series=d.is_series,
        series_member_count=d.member_count,
        catalog_url=d.catalog_url,
        score=score,
    )


class CatalogService:
    def __init__(self, paths: Paths = Paths(), embedder: Embedder | None = None) -> None:
        self.paths = paths
        self.datasets: dict[str, Dataset] = load_snapshot(paths.snapshot)
        self.index = SearchIndex(paths.index, embedder or SentenceTransformerEmbedder())
        self._members: dict[str, list[Dataset]] = {}
        for d in self.datasets.values():
            if d.series_iri:
                self._members.setdefault(d.series_iri, []).append(d)

    def search(
        self,
        query: str,
        limit: int = 10,
        publisher: str | None = None,
        theme: str | None = None,
        format: str | None = None,
    ) -> list[DatasetSummary]:
        hits = self.index.search(query, limit, publisher=publisher, theme=theme, format=format)
        return [summarize(self.datasets[h.iri], h.score) for h in hits if h.iri in self.datasets]

    def get(self, iri: str) -> DatasetDetail | None:
        d = self.datasets.get(iri)
        if d is None:
            return None
        members = sorted(
            self._members.get(iri, []), key=lambda m: m.temporal_end or m.title, reverse=True
        )
        return DatasetDetail(
            **summarize(d, description_chars=4000).model_dump(),
            keywords=d.keywords,
            distributions=d.distributions,
            series_iri=d.series_iri,
            recent_series_members=[m.iri for m in members[:10]],
        )

    def publishers(self, query: str | None = None) -> list[PublisherCount]:
        counts = Counter(
            d.publisher.name for d in self.datasets.values() if d.publisher and not d.series_iri
        )
        needle = (query or "").casefold()
        return [
            PublisherCount(name=name, dataset_count=n)
            for name, n in counts.most_common()
            if needle in name.casefold()
        ]
