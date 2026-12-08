import pytest

from czech_data_agent.search import dense_text

from .conftest import DS


def test_dense_text_is_czech_and_complete(service):
    text = dense_text(service.entries[DS + "accidents"])
    assert "Název: Nehody s účastí chodců" in text
    assert "Poskytovatel: Statutární město Brno" in text
    assert "Témata: Doprava" in text


def test_family_dense_text_names_examples(service):
    family = next(e for e in service.entries.values() if e.kind == "family")
    assert "Obsahuje 6 datových sad, např.: " in dense_text(family)


def test_index_holds_one_vector_per_search_entry(service):
    assert service.dense.count() == len(service.entries) == 5


@pytest.mark.parametrize("mode", ["dense", "lexical", "hybrid", "hybrid+members"])
def test_every_mode_finds_obvious_match(service, mode):
    assert service.search("nehody chodců Brno", limit=1, mode=mode)[0].id == DS + "accidents"


def test_family_hit_shows_the_matching_member(service):
    top = service.search("ZPS obec Humpolec", limit=1)[0]
    assert top.kind == "family" and top.member_count == 6
    assert top.matching_members[0].title == "ZPS obec Humpolec"


def test_series_hit_reports_members(service):
    top = service.search("prohlídky vozidel STK", limit=1)[0]
    assert top.kind == "series" and top.member_count == 2


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ({"format": "xlsx"}, {DS + "budget"}),
        ({"theme": "econ"}, {DS + "budget"}),
        ({"publisher": "Ministerstvo dopravy"}, {DS + "stk"}),
        ({"publisher": "Statutární město Brno", "format": "CSV"}, {DS + "accidents"}),
    ],
)
def test_filters_apply_to_every_index(service, filters, expected):
    assert {
        r.id for r in service.search("data rozpočet nehody STK", limit=10, **filters)
    } == expected


def test_get_family_lists_members(service):
    family_id = next(i for i, e in service.entries.items() if e.kind == "family")
    detail = service.get(family_id)
    assert len(detail.members) == 6


def test_get_member_points_to_its_group(service):
    detail = service.get(DS + "stk-2026-01")
    assert detail.part_of == DS + "stk"


def test_get_unknown_id_returns_none(service):
    assert service.get("https://nope") is None


def test_search_members_finds_member_by_place(service):
    family_id = next(i for i, e in service.entries.items() if e.kind == "family")
    assert service.search_members(family_id, "Telč", limit=1)[0].iri == DS + "zps-2"


def test_publishers_count_all_datasets(service):
    counts = {p.name: p.dataset_count for p in service.publishers()}
    assert counts["Kraj Vysočina"] == 6
    assert [p.name for p in service.publishers("dopravy")] == ["Ministerstvo dopravy"]
