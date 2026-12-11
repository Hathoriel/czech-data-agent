"""Data Profiles: what is inside a dataset's table, known before anyone downloads it.

A profile lists a dataset's tables with row counts and columns, or the error its download hit.
Search results carry it, so an agent can pick a dataset and write SQL without a preview_data
call first, and can skip datasets whose source is dead.

Profiles are made by `czech-data-agent profile` (all queryable entries, in bulk) and by every
preview_data or query_data call. They are kept in an append-only JSONL file; the last line
for a dataset wins.
"""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, Field

from .tables import Preview

MAX_TABLES = 5
MAX_COLUMNS = 40
MAX_VALUES_SHOWN = 10
# 2: columns list a code list's values and tables carry hints. Older profiles are made again
# by `profile --upgrade` (the nightly refresh does a few hundred at a time).
PROFILE_VERSION = 2  # search results carry profiles; keep each column to one short line


class TableProfile(BaseModel):
    name: str
    rows: int
    columns: list[str] = Field(
        description='"name TYPE", as DuckDB loaded them; for a code-list column also its '
        'values: "Pohlaví VARCHAR = Celkem | muž | žena"'
    )
    hints: list[str] = []


def _column(c) -> str:
    text = f"{c.name} {c.type}"
    if c.values:
        shown = c.values[:MAX_VALUES_SHOWN]
        more = len(c.values) - len(shown)
        text += " = " + " | ".join(shown) + (f" | … {more} more" if more else "")
    return text


class DataProfile(BaseModel):
    dataset: str = Field(description="IRI of the dataset that was profiled")
    distribution: str
    profiled_at: str
    tables: list[TableProfile] = []
    more_tables: int = 0
    error: str | None = Field(None, description="Why the data could not be loaded")
    version: int = Field(1, exclude=True)  # PROFILE_VERSION when made; stored, not shown


def is_outdated(profile: DataProfile) -> bool:
    return not profile.error and profile.version < PROFILE_VERSION


def from_preview(dataset: str, preview: Preview) -> DataProfile:
    return DataProfile(
        dataset=dataset,
        distribution=preview.url,
        profiled_at=preview.fetched_at,
        version=PROFILE_VERSION,
        tables=[
            TableProfile(
                name=t.name,
                rows=t.rows,
                columns=[_column(c) for c in t.columns[:MAX_COLUMNS]]
                + (
                    [f"… {len(t.columns) - MAX_COLUMNS} more"]
                    if len(t.columns) > MAX_COLUMNS
                    else []
                ),
                hints=t.hints,
            )
            for t in preview.tables[:MAX_TABLES]
        ],
        more_tables=max(0, len(preview.tables) - MAX_TABLES),
    )


def from_error(dataset: str, url: str, error: str) -> DataProfile:
    return DataProfile(
        dataset=dataset,
        distribution=url,
        profiled_at=datetime.now(UTC).isoformat(timespec="seconds"),
        error=error[:300],
    )


# Errors that will not go away on their own; timeouts and dropped connections might.
_PERMANENT = ("HTTP 404", "HTTP 410", "web page", "bot check", "over the download limit",
              "no table found", "not a public internet address", "cannot resolve")  # fmt: skip


def is_dead(profile: DataProfile | None) -> bool:
    """True when the last attempt to load the data failed for a lasting reason."""
    return bool(profile and profile.error and any(p in profile.error for p in _PERMANENT))


class ProfileStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._profiles: dict[str, DataProfile] | None = None

    def _all(self) -> dict[str, DataProfile]:
        if self._profiles is None:
            profiles = {}
            if self.path.exists():
                for line in self.path.read_text(encoding="utf-8").splitlines():
                    if line.strip():
                        p = DataProfile.model_validate_json(line)
                        profiles[p.dataset] = p
            self._profiles = profiles
        return self._profiles

    def get(self, dataset: str) -> DataProfile | None:
        return self._all().get(dataset)

    def first_of(self, datasets: list[str]) -> DataProfile | None:
        """The first of these datasets that has a profile, preferring a working one."""
        found = [p for d in datasets if (p := self.get(d))]
        return next((p for p in found if not p.error), found[0] if found else None)

    def record(self, profile: DataProfile) -> None:
        with self._lock:
            if self._all().get(profile.dataset) == profile:
                return  # the same preview again: keep the file from growing on a busy server
            self._all()[profile.dataset] = profile
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                record = profile.model_dump(exclude_defaults=True)
                if profile.version != 1:
                    record["version"] = profile.version  # excluded from what callers see
                f.write(json.dumps(record, ensure_ascii=False))
                f.write("\n")

    def __len__(self) -> int:
        return len(self._all())
