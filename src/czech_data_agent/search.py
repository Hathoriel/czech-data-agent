"""Semantic search over Search Entries (standalone Datasets and whole Dataset Series)."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path

import chromadb
from pydantic import BaseModel

from .embeddings import Embedder
from .models import Dataset

COLLECTION = "search_entries"
MAX_DESCRIPTION_CHARS = 1500


def is_search_entry(d: Dataset) -> bool:
    """Series Members are reached through their series, not indexed themselves (ADR 0001)."""
    return not d.is_series_member


def search_text(d: Dataset) -> str:
    parts = [f"Název: {d.title}"]
    if d.description and d.description != d.title:
        parts.append(f"Popis: {d.description[:MAX_DESCRIPTION_CHARS]}")
    if d.keywords:
        parts.append("Klíčová slova: " + ", ".join(d.keywords))
    if d.publisher:
        parts.append(f"Poskytovatel: {d.publisher.name}")
    if d.themes:
        parts.append("Témata: " + ", ".join(d.theme_labels))
    return "\n".join(parts)


def _metadata(d: Dataset) -> dict[str, str | int | bool]:
    # Chroma metadata values are scalars, so list fields become one boolean flag per value.
    meta: dict[str, str | int | bool] = {
        "title": d.title,
        "publisher": d.publisher.name if d.publisher else "",
        "member_count": d.member_count,
    }
    meta.update({f"format_{f}": True for f in d.formats})
    meta.update({f"theme_{t}": True for t in d.themes})
    return meta


class SearchHit(BaseModel):
    iri: str
    title: str
    publisher: str
    score: float
    member_count: int = 0


class SearchIndex:
    def __init__(self, path: Path, embedder: Embedder) -> None:
        self._client = chromadb.PersistentClient(path=str(path))
        self._embedder = embedder
        self._collection = self._client.get_or_create_collection(
            COLLECTION, metadata={"hnsw:space": "cosine", "embedding_model": embedder.name}
        )

    def count(self) -> int:
        return self._collection.count()

    def build(
        self,
        datasets: Iterable[Dataset],
        batch_size: int = 256,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> int:
        """(Re)index every Search Entry; returns how many were indexed."""
        entries = [d for d in datasets if is_search_entry(d)]
        self._client.delete_collection(COLLECTION)
        self._collection = self._client.create_collection(
            COLLECTION, metadata={"hnsw:space": "cosine", "embedding_model": self._embedder.name}
        )
        for start in range(0, len(entries), batch_size):
            batch = entries[start : start + batch_size]
            texts = [search_text(d) for d in batch]
            self._collection.add(
                ids=[d.iri for d in batch],
                documents=texts,
                embeddings=self._embedder.embed_documents(texts),
                metadatas=[_metadata(d) for d in batch],
            )
            if on_progress:
                on_progress(start + len(batch), len(entries))
        return len(entries)

    def search(
        self,
        query: str,
        limit: int = 10,
        publisher: str | None = None,
        theme: str | None = None,
        format: str | None = None,
    ) -> list[SearchHit]:
        filters: list[dict] = []
        if publisher:
            filters.append({"publisher": publisher})
        if theme:
            filters.append({f"theme_{theme.upper()}": True})
        if format:
            filters.append({f"format_{format.upper()}": True})
        where = filters[0] if len(filters) == 1 else ({"$and": filters} if filters else None)

        result = self._collection.query(
            query_embeddings=[self._embedder.embed_query(query)],
            n_results=limit,
            where=where,
            include=["metadatas", "distances"],
        )
        return [
            SearchHit(
                iri=iri,
                title=str(meta["title"]),
                publisher=str(meta["publisher"]),
                score=round(1 - dist, 4),
                member_count=int(meta.get("member_count", 0)),
            )
            for iri, meta, dist in zip(
                result["ids"][0], result["metadatas"][0], result["distances"][0], strict=True
            )
        ]
