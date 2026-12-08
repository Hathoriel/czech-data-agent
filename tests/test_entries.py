from czech_data_agent.entries import build_entries
from czech_data_agent.families import MIN_FAMILY_SIZE, detect_families
from czech_data_agent.models import Dataset, Publisher

from .conftest import DS

KRAJ = Publisher(iri="org:kraj", name="Kraj")


def _ds(i: int, title: str, description: str, publisher: Publisher = KRAJ) -> Dataset:
    return Dataset(iri=f"ds:{i}", title=title, description=description, publisher=publisher)


def test_family_groups_datasets_differing_by_place():
    towns = ["Humpolec", "Rožná", "Telč", "Nové Město na Moravě", "Žďár nad Sázavou"]
    family = detect_families(
        _ds(i, f"ZPS obec {t}", f"Data ZPS pro obec: {t} - {i}47999") for i, t in enumerate(towns)
    )
    assert len(family) == 1
    assert family[0].title == "ZPS obec …"
    assert set(family[0].variants) == set(towns)


def test_family_groups_datasets_differing_by_year():
    family = detect_families(
        _ds(y, f"Přijaté faktury MHMP {y}", f"Faktury za rok {y}") for y in range(2016, 2022)
    )
    assert [f.title for f in family] == ["Přijaté faktury MHMP …"]


def test_different_descriptions_are_not_a_family():
    tables = ["vzdělání", "věku", "pohlaví", "národnosti", "náboženství"]
    datasets = [
        _ds(i, f"Sčítání 2021 - Obyvatelstvo podle {t}", f"Tabulka obyvatel podle {t} a kraje {i}")
        for i, t in enumerate(tables)
    ]
    datasets[0].description = "Něco úplně jiného."
    assert detect_families(datasets) == []


def test_families_need_a_minimum_size():
    few = [_ds(y, f"Faktury {y}", f"Za rok {y}") for y in range(2020, 2020 + MIN_FAMILY_SIZE - 1)]
    assert detect_families(few) == []


def test_families_never_span_publishers():
    other = Publisher(iri="org:other", name="Jiný")
    datasets = [_ds(y, f"Faktury {y}", f"Za rok {y}", KRAJ if y % 2 else other) for y in range(8)]
    assert detect_families(datasets) == []


def test_entries_collapse_series_and_families(datasets):
    entries = {e.id: e for e in build_entries(datasets)}
    kinds = sorted(e.kind for e in entries.values())
    assert kinds == ["dataset", "dataset", "dataset", "family", "series"]
    family = next(e for e in entries.values() if e.kind == "family")
    assert family.title == "ZPS obec …" and len(family.members) == 6
    assert entries[DS + "stk"].members == [DS + "stk-2026-01", DS + "stk-2026-02"] or set(
        entries[DS + "stk"].members
    ) == {DS + "stk-2026-01", DS + "stk-2026-02"}


def test_family_variant_can_sit_mid_title():
    okresy = ["Benešov", "Žďár nad Sázavou", "Jablonec nad Nisou", "Most", "Ústí nad Orlicí"]
    family = detect_families(
        _ds(i, f"Volby 2016 - výsledky za okres {o} a jeho obce", f"Výsledky voleb, okres {o}.")
        for i, o in enumerate(okresy)
    )
    assert [f.title for f in family] == ["Volby … - výsledky za okres … a jeho obce"]
    assert len(family[0].members) == 5


def test_description_that_repeats_title_only_allows_numbers_to_vary():
    tables = ["vzdělání", "věku", "pohlaví", "národnosti", "náboženství"]
    datasets = [
        _ds(i, f"Obyvatelstvo podle {t}", f"Obyvatelstvo podle {t}") for i, t in enumerate(tables)
    ]
    assert detect_families(datasets) == []
