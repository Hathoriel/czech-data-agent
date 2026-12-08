from __future__ import annotations

import hashlib
import math
from pathlib import Path

import pytest

from czech_data_agent.catalog import extract_datasets, load_store, save_snapshot
from czech_data_agent.models import Dataset
from czech_data_agent.service import Paths

FIXTURE = Path(__file__).parent / "fixtures" / "mini.trig"


class BagOfWordsEmbedder:
    """Deterministic stand-in for a real model: hashed word counts, L2-normalised.

    Texts sharing words land close together, which is all the search tests need.
    """

    name = "test-bag-of-words"
    dims = 64

    def _vec(self, text: str) -> list[float]:
        v = [0.0] * self.dims
        for word in text.lower().split():
            v[int(hashlib.md5(word.strip(".,:").encode()).hexdigest(), 16) % self.dims] += 1
        norm = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / norm for x in v]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._vec(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._vec(text)


@pytest.fixture(scope="session")
def datasets() -> dict[str, Dataset]:
    return {d.iri: d for d in extract_datasets(load_store(FIXTURE))}


@pytest.fixture
def paths(tmp_path: Path, datasets: dict[str, Dataset]) -> Paths:
    p = Paths(root=tmp_path)
    save_snapshot(datasets.values(), p.snapshot)
    return p


@pytest.fixture
def embedder() -> BagOfWordsEmbedder:
    return BagOfWordsEmbedder()
