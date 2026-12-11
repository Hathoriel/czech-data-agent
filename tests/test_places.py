import pytest

from czech_data_agent import server
from czech_data_agent.places import Places


def _row(obec, kod, orp, orp_kod, okres, okres_kod, kraj, kraj_kod, typ="Obec"):
    return {
        "platnost_datum": "2026-01-01",
        "obec_text": obec,
        "obec_kod": kod,
        "obec_typ": typ,
        "orp_text": orp,
        "orp_csu_cis65_kod": orp_kod,
        "orp_ruian_kod": orp_kod + 1,
        "okres_text": okres,
        "okres_csu_cis101_lau_kod": okres_kod,
        "okres_csu_cis109_nuts_kod": f"CZ0{okres_kod % 1000}",
        "okres_ruian_kod": okres_kod + 1,
        "kraj_text": kraj,
        "kraj_csu_cis100_kod": kraj_kod,
        "kraj_csu_cis108_nuts_kod": "CZ063",
        "kraj_ruian_vusc_kod": 108,
        "kraj_zkratka": "VYS",
    }


ROWS = [
    _row("Humpolec", 547999, "Humpolec", 6103, "Pelhřimov", 40665, "Kraj Vysočina", 3107, "Město"),
    _row("Čejov", 547930, "Humpolec", 6103, "Pelhřimov", 40665, "Kraj Vysočina", 3107),
    _row("Brno", 582786, "Brno", 6202, "Brno-město", 40711, "Jihomoravský kraj", 3115, "Město"),
]


@pytest.fixture
def places() -> Places:
    return Places(ROWS, valid_from="2026-01-01")


def test_one_place_per_level_with_its_codes(places):
    found = places.resolve("Humpolec")
    assert [(p.level, p.codes["csu"]) for p in found] == [("orp", 6103), ("obec", 547999)]
    orp, obec = found
    assert orp.municipalities == 2 and orp.csu_code_list == 65
    assert obec.within == {"orp": "Humpolec", "okres": "Pelhřimov", "kraj": "Kraj Vysočina"}
    assert obec.kind == "Město"


def test_level_words_diacritics_and_region_short_names(places):
    [okres] = places.resolve("okres pelhrimov")
    assert okres.level == "okres" and okres.codes["nuts_lau"].startswith("CZ0")
    assert places.resolve("Vysočina")[0].level == "kraj"
    assert places.resolve("VYS")[0].name == "Kraj Vysočina"


def test_inflected_names(places):
    assert places.resolve("Brně", level="obec")[0].name == "Brno"
    assert places.resolve("Humpolci", level="obec")[0].name == "Humpolec"


def test_codes_and_unknown_names(places):
    assert places.resolve("547930")[0].name == "Čejov"
    assert places.resolve("Atlantida") == []


def test_saved_and_loaded(places, tmp_path):
    places.save(tmp_path / "places.json")
    again = Places.load(tmp_path / "places.json")
    assert again.resolve("Humpolec") == places.resolve("Humpolec")


def test_tool(monkeypatch, places, service):
    monkeypatch.setattr(server, "service", lambda: service)
    service._places = places
    result = server.resolve_place("Humpolec", level="obec")
    assert result.valid_from == "2026-01-01"
    assert result.places[0].codes["csu"] == 547999


def test_a_qualifier_picks_among_namesakes():
    rows = [
        _row("Lhota", 1, "Kladno", 2101, "Kladno", 40100, "Středočeský kraj", 3026),
        _row("Lhota", 2, "Zlín", 7213, "Zlín", 40800, "Zlínský kraj", 3131),
    ]
    places = Places(rows)
    [one] = places.resolve("Lhota, okres Zlín", level="obec")
    assert one.codes["csu"] == 2
    assert places.resolve("Lhota (Kladno)", level="obec")[0].codes["csu"] == 1
    assert len(places.namesakes(one)) == 1
    assert len(places.resolve("Lhota, nikde", level="obec")) == 2  # unknown qualifier: all
