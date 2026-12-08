"""Hybrid search over Search Entries (ADR 0004).

Three indexes are fused with Reciprocal Rank Fusion (RRF):

* **dense**: Search Entry embeddings in ChromaDB, for meaning ("srazili chodce" → accidents)
* **lexical**: BM25 over Search Entries, for exact words, names and codes ("LPIS", "Plzeň")
* **members**: BM25 over every Dataset title, mapped to the entry that holds it, so a query
  naming one member ("ZPS obec Humpolec") lifts its family

Members of a hit series or family are then ranked against the query, so the caller sees which
member matches (e.g. the one for Humpolec) without a second request.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Literal

import chromadb
from pydantic import BaseModel

from .access import QUERYABLE
from .embeddings import Embedder
from .lexical import BM25
from .models import Dataset, SearchEntry

COLLECTION = "search_entries"
MAX_DESCRIPTION_CHARS = 1500
MAX_KEYWORDS = 30
EXAMPLE_MEMBERS = 5
CANDIDATES = 50  # per index, before fusion
RRF_K = 60
# How much each index counts in fusion; tuned on eval/search_queries.json (ADR 0004).
WEIGHTS = {"dense": 1.0, "lexical": 1.0, "members": 0.5}

Mode = Literal["dense", "lexical", "hybrid", "hybrid+members"]


def dense_text(e: SearchEntry) -> str:
    """The Search Text that gets embedded."""
    parts = [f"Název: {e.title}"]
    if e.description and e.description != e.title:
        parts.append(f"Popis: {e.description[:MAX_DESCRIPTION_CHARS]}")
    if e.keywords:
        parts.append("Klíčová slova: " + ", ".join(e.keywords[:MAX_KEYWORDS]))
    if e.publisher:
        parts.append(f"Poskytovatel: {e.publisher.name}")
    if e.themes:
        parts.append("Témata: " + ", ".join(e.theme_labels))
    if e.members:
        examples = ", ".join(e.variants[:EXAMPLE_MEMBERS])
        parts.append(f"Obsahuje {len(e.members)} datových sad, např.: {examples}")
    return "\n".join(parts)


def lexical_text(e: SearchEntry) -> str:
    # Title twice: a word in the title matters more than one deep in the description.
    publisher = e.publisher.name if e.publisher else ""
    return "\n".join([e.title, e.title, e.description, " ".join(e.keywords), publisher])


def member_text(d: Dataset) -> str:
    return f"{d.title}\n{d.publisher.name if d.publisher else ''}"


def _metadata(e: SearchEntry) -> dict[str, str | int | bool]:
    # Chroma metadata values are scalars, so list fields become one boolean flag per value.
    meta: dict[str, str | int | bool] = {
        "kind": e.kind,
        "access": e.access,
        "publisher": e.publisher.name if e.publisher else "",
    }
    meta.update({f"format_{f}": True for f in e.formats})
    meta.update({f"theme_{t}": True for t in e.themes})
    return meta


class Filters(BaseModel):
    publisher: str | None = None
    theme: str | None = None
    format: str | None = None
    queryable_only: bool = False

    def matches(self, e: SearchEntry) -> bool:
        if self.publisher and (not e.publisher or e.publisher.name != self.publisher):
            return False
        if self.theme and self.theme.upper() not in e.themes:
            return False
        if self.queryable_only and e.access not in QUERYABLE:
            return False
        return not (self.format and self.format.upper() not in e.formats)

    def chroma_where(self) -> dict | None:
        clauses: list[dict] = []
        if self.publisher:
            clauses.append({"publisher": self.publisher})
        if self.theme:
            clauses.append({f"theme_{self.theme.upper()}": True})
        if self.format:
            clauses.append({f"format_{self.format.upper()}": True})
        if self.queryable_only:
            clauses.append({"access": {"$in": sorted(QUERYABLE)}})
        if not clauses:
            return None
        return clauses[0] if len(clauses) == 1 else {"$and": clauses}


class DenseIndex:
    """Search Entry embeddings in a persistent ChromaDB collection."""

    def __init__(self, path: Path, embedder: Embedder) -> None:
        self._client = chromadb.PersistentClient(path=str(path))
        self._embedder = embedder
        self._collection = self._client.get_or_create_collection(
            COLLECTION, metadata={"hnsw:space": "cosine", "embedding_model": embedder.name}
        )

    @property
    def _current(self):
        # Looked up by name on every use: `refresh` may rebuild the collection while a
        # long-running MCP server still holds an old handle.
        return self._client.get_collection(COLLECTION)

    def count(self) -> int:
        return self._current.count()

    def build(
        self,
        entries: Iterable[SearchEntry],
        batch_size: int = 256,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> int:
        entries = list(entries)
        self._client.delete_collection(COLLECTION)
        self._collection = self._client.create_collection(
            COLLECTION, metadata={"hnsw:space": "cosine", "embedding_model": self._embedder.name}
        )
        for start in range(0, len(entries), batch_size):
            batch = entries[start : start + batch_size]
            texts = [dense_text(e) for e in batch]
            self._collection.add(
                ids=[e.id for e in batch],
                documents=texts,
                embeddings=self._embedder.embed_documents(texts),
                metadatas=[_metadata(e) for e in batch],
            )
            if on_progress:
                on_progress(start + len(batch), len(entries))
        return len(entries)

    def search(self, query: str, limit: int, filters: Filters) -> list[tuple[str, float]]:
        n = min(limit, self.count())
        if n == 0:
            return []
        result = self._current.query(
            query_embeddings=[self._embedder.embed_query(query)],
            n_results=n,
            where=filters.chroma_where(),
            include=["distances"],
        )
        return [(i, 1 - d) for i, d in zip(result["ids"][0], result["distances"][0], strict=True)]


class MemberMatch(BaseModel):
    iri: str
    title: str


class Hit(BaseModel):
    entry_id: str
    score: float
    matching_members: list[MemberMatch] = []


def reciprocal_rank_fusion(
    rankings: list[list[str]], weights: list[float] | None = None, k: int = RRF_K
) -> list[tuple[str, float]]:
    scores: dict[str, float] = defaultdict(float)
    for ranking, weight in zip(rankings, weights or [1.0] * len(rankings), strict=True):
        for rank, item in enumerate(ranking, start=1):
            scores[item] += weight / (k + rank)
    return sorted(scores.items(), key=lambda kv: -kv[1])


class HybridSearcher:
    def __init__(
        self,
        entries: dict[str, SearchEntry],
        datasets: dict[str, Dataset],
        dense: DenseIndex,
    ) -> None:
        self.entries = entries
        self.datasets = datasets
        self.dense = dense
        self.lexical = BM25((e.id, lexical_text(e)) for e in entries.values())
        self.members = BM25((d.iri, member_text(d)) for d in datasets.values())
        self.entry_of: dict[str, str] = {}
        for e in entries.values():
            self.entry_of[e.id] = e.id
            for m in e.members:
                self.entry_of[m] = e.id

    def rankings(
        self, query: str, filters: Filters | None = None, mode: Mode = "hybrid+members"
    ) -> dict[str, list[str]]:
        """Each index's own ranking of Search Entry ids, before fusion."""
        filters = filters or Filters()
        allowed = {i for i, e in self.entries.items() if filters.matches(e)}
        out: dict[str, list[str]] = {}
        if mode != "lexical":
            out["dense"] = [i for i, _ in self.dense.search(query, CANDIDATES, filters)]
        if mode != "dense":
            out["lexical"] = [i for i, _ in self.lexical.search(query, CANDIDATES, allowed)]
        if mode == "hybrid+members":
            parents: list[str] = []
            for iri, _ in self.members.search(query, CANDIDATES * 4):
                parent = self.entry_of.get(iri)
                if parent in allowed and parent not in parents:
                    parents.append(parent)
            out["members"] = parents[:CANDIDATES]
        return out

    def search(
        self,
        query: str,
        limit: int = 10,
        filters: Filters | None = None,
        mode: Mode = "hybrid+members",
    ) -> list[Hit]:
        rankings = self.rankings(query, filters, mode)
        fused = reciprocal_rank_fusion(
            list(rankings.values()), [WEIGHTS[name] for name in rankings]
        )[:limit]
        return [
            Hit(entry_id=i, score=round(s, 5), matching_members=self.matching_members(i, query))
            for i, s in fused
        ]

    def matching_members(self, entry_id: str, query: str, limit: int = 3) -> list[MemberMatch]:
        members = self.entries[entry_id].members
        if not members:
            return []
        ranked = self.members.search(query, limit, allowed=set(members))
        return [MemberMatch(iri=i, title=self.datasets[i].title) for i, _ in ranked]
