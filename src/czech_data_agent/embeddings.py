"""Embedding models behind one small interface, so they can be swapped and compared."""

from __future__ import annotations

from functools import cached_property
from typing import Protocol

DEFAULT_MODEL = "Qwen/Qwen3-Embedding-0.6B"


class Embedder(Protocol):
    name: str

    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


class SentenceTransformerEmbedder:
    """Local Hugging Face model via sentence-transformers (MPS on Apple Silicon)."""

    def __init__(self, name: str = DEFAULT_MODEL, batch_size: int = 32) -> None:
        self.name = name
        self.batch_size = batch_size

    @cached_property
    def _model(self):
        from sentence_transformers import SentenceTransformer

        return SentenceTransformer(self.name)

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        vectors = self._model.encode(
            texts, batch_size=self.batch_size, normalize_embeddings=True, show_progress_bar=False
        )
        return vectors.tolist()

    def embed_query(self, text: str) -> list[float]:
        # Qwen3-Embedding is instruction-tuned: queries get the model's "query" prompt,
        # documents are embedded as-is.
        prompt_name = "query" if "query" in (self._model.prompts or {}) else None
        vector = self._model.encode(text, prompt_name=prompt_name, normalize_embeddings=True)
        return vector.tolist()
