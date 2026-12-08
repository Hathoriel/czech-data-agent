import pytest

from czech_data_agent.search import SearchIndex, search_text
from czech_data_agent.service import CatalogService

DS = "https://example.test/ds/"


@pytest.fixture
def service(paths, embedder, datasets):
    svc = CatalogService(paths, embedder)
    svc.index.build(datasets.values())
    return svc


def test_search_text_is_czech_and_complete(datasets):
    text = search_text(datasets[DS + "accidents"])
    assert "Název: Nehody s účastí chodců" in text
    assert "Poskytovatel: Statutární město Brno" in text
    assert "Témata: Doprava" in text


def test_series_members_are_not_indexed(service):
    assert service.index.count() == 3  # accidents, budget, stk series


def test_finds_dataset_by_shared_words(service):
    assert service.search("nehody chodců Brno", limit=1)[0].iri == DS + "accidents"


def test_series_is_returned_with_member_count(service):
    top = service.search("prohlídky vozidel STK", limit=1)[0]
    assert top.is_series and top.series_member_count == 2


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ({"format": "xlsx"}, {DS + "budget"}),
        ({"theme": "econ"}, {DS + "budget"}),
        ({"publisher": "Ministerstvo dopravy"}, {DS + "stk"}),
        ({"publisher": "Statutární město Brno", "format": "CSV"}, {DS + "accidents"}),
    ],
)
def test_filters(service, filters, expected):
    assert {r.iri for r in service.search("data", limit=10, **filters)} == expected


def test_get_series_lists_members(service):
    detail = service.get(DS + "stk")
    assert set(detail.recent_series_members) == {DS + "stk-2026-01", DS + "stk-2026-02"}


def test_get_unknown_iri_returns_none(service):
    assert service.get("https://nope") is None


def test_publishers_count_search_entries_only(service):
    counts = {p.name: p.dataset_count for p in service.publishers()}
    assert counts == {"Statutární město Brno": 2, "Ministerstvo dopravy": 1}
    assert [p.name for p in service.publishers("dopravy")] == ["Ministerstvo dopravy"]


def test_rebuild_replaces_index(paths, embedder, datasets):
    idx = SearchIndex(paths.index, embedder)
    idx.build(datasets.values())
    idx.build(datasets.values())
    assert idx.count() == 3
