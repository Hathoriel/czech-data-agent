"""Catalog Changes: what was added, removed or changed between two daily snapshots.

The catalog dump carries no modification dates, so each `ingest` compares the new snapshot
with the previous one and appends the differences to `changes.jsonl`. History therefore starts
with the first ingest that had a previous snapshot to compare with.

A new member of a series (this month's release of a monthly dataset) is reported as a
`new_release` of that series, which is what someone following the series wants to know.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from .models import Dataset

Kind = Literal["added", "new_release", "updated", "removed"]
# What counts as a change; keywords and themes churn without anyone caring.
WATCHED = ("title", "description", "temporal_start", "temporal_end", "periodicity")


class Change(BaseModel):
    day: str = Field(description="Snapshot date the change was seen, YYYY-MM-DD")
    kind: Kind
    iri: str
    title: str
    publisher: str | None = None
    series: str | None = Field(
        None, description="Series IRI or family id, for a new_release; search_members finds others"
    )
    series_title: str | None = None
    releases: int = Field(1, description="New members of the series seen in the period")
    fields: list[str] = Field([], description="What changed, for an update")
    catalog_url: str


def _urls(d: Dataset) -> set[str]:
    return {x.url for x in d.distributions if x.url}


def diff(
    old: dict[str, Dataset],
    new: dict[str, Dataset],
    day: str,
    group_of: dict[str, str] | None = None,
) -> list[Change]:
    """`group_of` maps a dataset to its series or family entry, so a new member of either is
    reported as a release of the group rather than as a new dataset."""
    group_of = group_of or {}
    known_groups = {group_of[i] for i in old if i in group_of}
    changes = []

    def change(kind: Kind, d: Dataset, **extra) -> Change:
        return Change(
            day=day,
            kind=kind,
            iri=d.iri,
            title=d.title,
            publisher=d.publisher.name if d.publisher else None,
            catalog_url=d.catalog_url,
            **extra,
        )

    for iri, d in new.items():
        before = old.get(iri)
        if before is None:
            group = d.series_iri if d.series_iri in old else group_of.get(iri)
            if group and (group in old or group in known_groups):
                changes.append(change("new_release", d, series=group))
            else:
                changes.append(change("added", d))
            continue
        fields = [f for f in WATCHED if getattr(before, f) != getattr(d, f)]
        if _urls(before) != _urls(d):
            fields.append("distributions")
        if fields:
            changes.append(change("updated", d, fields=fields))
    changes += [change("removed", d) for iri, d in old.items() if iri not in new]
    return changes


class ChangeLog:
    def __init__(self, path: Path) -> None:
        self.path = path

    def append(self, changes: Iterable[Change]) -> int:
        n = 0
        with self.path.open("a", encoding="utf-8") as f:
            for c in changes:
                f.write(c.model_dump_json(exclude_defaults=True) + "\n")
                n += 1
        return n

    def read(self, since: str | None = None) -> list[Change]:
        if not self.path.exists():
            return []
        out = []
        with self.path.open(encoding="utf-8") as f:
            for line in f:
                c = Change.model_validate_json(line)
                if since is None or c.day >= since:
                    out.append(c)
        return out

    def first_day(self) -> str | None:
        if not self.path.exists():
            return None
        with self.path.open(encoding="utf-8") as f:
            line = f.readline()
        return json.loads(line)["day"] if line else None


def today() -> str:
    return date.today().isoformat()


class CatalogChanges(BaseModel):
    since: str
    history_starts: str | None = Field(
        None, description="First day changes were recorded; nothing earlier is known"
    )
    counts: dict[str, int] = Field(description="Changes per kind in the period, before limit")
    changes: list[Change]


def summarize(
    changes: list[Change],
    since: str,
    history_starts: str | None,
    titles: dict[str, str],
    matches=None,
    kinds: list[str] | None = None,
    limit: int = 50,
) -> CatalogChanges:
    """Newest first; new releases collapsed to one line per series with a count."""
    picked = [
        c
        for c in changes
        if (not kinds or c.kind in kinds)
        and (matches is None or matches(" ".join([c.title, c.publisher or "",
                                                   titles.get(c.series or "", "")])))
    ]  # fmt: skip
    counts: dict[str, int] = {}
    for c in picked:
        counts[c.kind] = counts.get(c.kind, 0) + 1
    collapsed: dict[str, Change] = {}
    rest = []
    for c in sorted(picked, key=lambda c: c.day, reverse=True):
        if c.kind != "new_release":
            rest.append(c)
        elif c.series in collapsed:
            collapsed[c.series].releases += 1
        else:
            collapsed[c.series] = c.model_copy(update={"series_title": titles.get(c.series)})
    merged = sorted([*rest, *collapsed.values()], key=lambda c: c.day, reverse=True)
    return CatalogChanges(
        since=since, history_starts=history_starts, counts=counts, changes=merged[:limit]
    )
