"""Build Search Entries from the Catalog Snapshot (ADR 0001, ADR 0003)."""

from __future__ import annotations

import gzip
from collections.abc import Iterable
from pathlib import Path

from .access import best
from .families import detect_families
from .models import Dataset, SearchEntry

MIN_KEYWORD_LENGTH = 3


def _keywords(datasets: Iterable[Dataset]) -> list[str]:
    # Publishers' keywords include column codes like "d" or "OD"; they only add noise.
    words = {k for d in datasets for k in d.keywords if len(k) >= MIN_KEYWORD_LENGTH}
    return sorted(words, key=str.casefold)


def _from_dataset(d: Dataset, members: list[Dataset]) -> SearchEntry:
    group = [d, *members]
    return SearchEntry(
        id=d.iri,
        kind="series" if members else "dataset",
        title=d.title,
        description=d.description,
        keywords=_keywords([d]),
        publisher=d.publisher,
        themes=d.themes,
        formats=sorted({f for m in group for f in m.formats}),
        access=best(m.access for m in group),
        periodicity=d.periodicity,
        temporal_start=min((m.temporal_start for m in group if m.temporal_start), default=None),
        temporal_end=max((m.temporal_end for m in group if m.temporal_end), default=None),
        members=[m.iri for m in members],
        variants=[m.title for m in members],
        catalog_url=d.catalog_url,
    )


def build_entries(datasets: dict[str, Dataset]) -> list[SearchEntry]:
    series_members: dict[str, list[Dataset]] = {}
    standalone: list[Dataset] = []
    for d in datasets.values():
        if d.series_iri:
            series_members.setdefault(d.series_iri, []).append(d)
        elif not d.is_series:
            standalone.append(d)

    entries = [
        _from_dataset(d, series_members.get(d.iri, [])) for d in datasets.values() if d.is_series
    ]

    in_family: set[str] = set()
    for fam in detect_families(standalone):
        members = [datasets[i] for i in fam.members]
        newest = max(members, key=lambda m: (m.temporal_end or "", m.title))
        in_family.update(fam.members)
        entries.append(
            SearchEntry(
                id=fam.id,
                kind="family",
                title=fam.title,
                description=newest.description,
                keywords=_keywords(members),
                publisher=newest.publisher,
                themes=sorted({t for m in members for t in m.themes}),
                formats=sorted({f for m in members for f in m.formats}),
                access=best(m.access for m in members),
                periodicity=newest.periodicity,
                temporal_start=min(
                    (m.temporal_start for m in members if m.temporal_start), default=None
                ),
                temporal_end=max((m.temporal_end for m in members if m.temporal_end), default=None),
                members=fam.members,
                variants=fam.variants,
                catalog_url=newest.catalog_url,
            )
        )

    entries += [_from_dataset(d, []) for d in standalone if d.iri not in in_family]
    return entries


def save_entries(entries: Iterable[SearchEntry], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as f:
        for e in entries:
            f.write(e.model_dump_json(exclude_defaults=True) + "\n")


def load_entries(path: Path) -> dict[str, SearchEntry]:
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return {e.id: e for e in (SearchEntry.model_validate_json(line) for line in f)}
