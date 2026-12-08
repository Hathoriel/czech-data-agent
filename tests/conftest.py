from __future__ import annotations

import hashlib
import math
from pathlib import Path

import pytest

from czech_data_agent.catalog import extract_datasets, load_store, save_snapshot
from czech_data_agent.entries import build_entries, save_entries
from czech_data_agent.lexical import tokenize
from czech_data_agent.models import Dataset
from czech_data_agent.service import CatalogService, Paths

FIXTURE = Path(__file__).parent / "fixtures" / "mini.trig"
DS = "https://example.test/ds/"


class BagOfWordsEmbedder:
    """Deterministic stand-in for a real model: hashed stemmed-word counts, L2-normalised.

    Texts sharing words land close together, which is all the search tests need.
    """

    name = "test-bag-of-words"
    dims = 64

    def __init__(self) -> None:
        self.calls = 0

    def _vec(self, text: str) -> list[float]:
        v = [0.0] * self.dims
        for word in tokenize(text):
            v[int(hashlib.md5(word.encode()).hexdigest(), 16) % self.dims] += 1
        norm = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / norm for x in v]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.calls += len(texts)
        return [self._vec(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        self.calls += 1
        return self._vec(text)


@pytest.fixture(scope="session")
def datasets() -> dict[str, Dataset]:
    return {d.iri: d for d in extract_datasets(load_store(FIXTURE))}


@pytest.fixture
def embedder() -> BagOfWordsEmbedder:
    return BagOfWordsEmbedder()


@pytest.fixture
def paths(tmp_path: Path, datasets: dict[str, Dataset]) -> Paths:
    p = Paths(root=tmp_path)
    save_snapshot(datasets.values(), p.snapshot)
    save_entries(build_entries(datasets), p.entries)
    return p


@pytest.fixture
def service(paths: Paths, embedder: BagOfWordsEmbedder) -> CatalogService:
    svc = CatalogService(paths, embedder)
    svc.dense.build(svc.entries.values())
    return svc


@pytest.fixture(autouse=True)
def usage_folder(tmp_path, monkeypatch):
    """Keep every test's usage log in its own folder, never in data/usage."""
    from czech_data_agent import usage

    folder = tmp_path / "usage"
    monkeypatch.setenv("CZECH_DATA_AGENT_USAGE_DIR", str(folder))
    monkeypatch.setattr(usage, "_log", None)
    return folder


@pytest.fixture(autouse=True)
def fresh_limits(monkeypatch):
    """Each test starts with empty rate-limit buckets."""
    from czech_data_agent import limits

    monkeypatch.setattr(limits, "_limiter", None)


@pytest.fixture
def charges(monkeypatch):
    """Pretend to run on Apify and record the charge requests sent to its API."""
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append({"url": str(request.url), "body": request.read().decode()})
        return httpx.Response(201)

    import httpx

    from czech_data_agent import hosting

    real = httpx.AsyncClient
    monkeypatch.setattr(
        hosting.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )
    monkeypatch.setenv("ACTOR_RUN_ID", "run1")
    monkeypatch.setenv("APIFY_TOKEN", "secret")
    return sent
