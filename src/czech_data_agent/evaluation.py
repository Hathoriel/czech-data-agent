"""Search evaluation: does the right dataset come back, and how high?

Each case in eval/search_queries.json gives a query and what counts as relevant: a regex over
dataset titles and optionally publisher names. A Search Entry is relevant when it, or any of its
members, matches. Cases marked member_level also require the matching member to be among the
entry's matching_members (i.e. the caller is shown the exact dataset, not just its family).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from pydantic import BaseModel

from .models import Dataset
from .search import Mode
from .service import CatalogService, EntrySummary

DEFAULT_CASES = Path(__file__).resolve().parents[2] / "eval" / "search_queries.json"


class Case(BaseModel):
    query: str
    title: str
    publisher: str | None = None
    member_level: bool = False

    def matches(self, d: Dataset) -> bool:
        if not re.search(self.title, d.title, re.IGNORECASE):
            return False
        if self.publisher is None:
            return True
        return d.publisher is not None and bool(
            re.search(self.publisher, d.publisher.name, re.IGNORECASE)
        )


class CaseResult(BaseModel):
    query: str
    rank: int | None
    top: list[str]


class Report(BaseModel):
    mode: str
    hit_at_1: float
    hit_at_5: float
    mrr_at_10: float
    results: list[CaseResult]


def load_cases(path: Path = DEFAULT_CASES) -> list[Case]:
    return [Case.model_validate(c) for c in json.loads(path.read_text())]


def _relevant(svc: CatalogService, case: Case, hit: EntrySummary) -> bool:
    entry = svc.entries[hit.id]
    if not entry.members:
        return case.matches(svc.datasets[entry.id])
    if case.member_level:
        return any(case.matches(svc.datasets[m.iri]) for m in hit.matching_members)
    return any(case.matches(svc.datasets[m]) for m in entry.members)


def evaluate(svc: CatalogService, cases: list[Case], mode: Mode) -> Report:
    results = []
    for case in cases:
        hits = svc.search(case.query, limit=10, mode=mode)
        rank = next((i for i, h in enumerate(hits, 1) if _relevant(svc, case, h)), None)
        results.append(CaseResult(query=case.query, rank=rank, top=[h.title for h in hits[:3]]))
    n = len(results) or 1
    return Report(
        mode=mode,
        hit_at_1=sum(r.rank == 1 for r in results) / n,
        hit_at_5=sum(bool(r.rank and r.rank <= 5) for r in results) / n,
        mrr_at_10=sum(1 / r.rank for r in results if r.rank) / n,
        results=results,
    )
