import pytest

from czech_data_agent import server
from czech_data_agent.areas import datastat_code, report
from czech_data_agent.places import Places

from .test_places import ROWS

DATA = {
    "indicators": [
        {"key": "population", "label": "Počet obyvatel", "unit": "osob", "source": "Zdroj: A"},
        {"key": "births", "label": "Živě narození na 1 000", "unit": "‰", "source": "Zdroj: B"},
    ],
    "values": {
        "547999": {"population": [[2020, 10975.0], [2025, 11487.0]]},
        "6103": {"population": [[2025, 18793.0]], "births": [[2020, 11.45], [2025, 7.89]]},
        "CZ063": {"population": [[2020, 509813.0], [2025, 515953.0]], "births": [[2025, 7.55]]},
        "CZ": {"population": [[2020, 10701777.0], [2025, 10915839.0]], "births": [[2025, 7.13]]},
    },
}


@pytest.fixture
def places() -> Places:
    rows = [dict(r, kraj_csu_cis108_nuts_kod="CZ063") for r in ROWS]
    return Places(rows, valid_from="2026-01-01")


def test_town_is_preferred_over_its_orp_and_compared_with_region_and_country(places):
    r = report(DATA, places, "Humpolec")
    assert r.place.level == "obec" and r.other_matches == [
        "Humpolec (orp, kód 6103, 18 793 obyvatel)"
    ]
    assert r.note is None
    pop = r.figures[0]
    assert (pop.value, pop.period, pop.five_years_earlier) == (11487.0, 2025, 10975.0)
    assert (pop.region, pop.country, pop.area) == (515953.0, 10915839.0, None)
    assert pop.source == "Zdroj: A"


def test_region_and_country_five_years_earlier_so_trends_compare_in_one_call(places):
    pop, births = report(DATA, places, "Humpolec").figures
    assert (pop.region_five_years_earlier, pop.country_five_years_earlier) == (
        509813.0,
        10701777.0,
    )
    assert (births.region_five_years_earlier, births.country_five_years_earlier) == (None, None)


def test_figures_published_only_for_orp_say_so(places):
    births = report(DATA, places, "Humpolec").figures[1]
    assert (births.value, births.area, births.five_years_earlier) == (
        7.89,
        "SO ORP Humpolec",
        11.45,
    )


def test_explicit_level_and_unknown_place(places):
    assert report(DATA, places, "Humpolec", level="orp").figures[0].value == 18793.0
    assert report(DATA, places, "Atlantida") is None


def test_codes_used_by_current_csu_tables(places):
    by_level = {
        p.level: datastat_code(p) for p in places.resolve("Humpolec") + places.resolve("Vysočina")
    }
    assert by_level["obec"] == "547999" and by_level["orp"] == "6103"
    assert by_level["kraj"] == "CZ063"


def test_tool(monkeypatch, places, service):
    monkeypatch.setattr(server, "service", lambda: service)
    service._places, service._areas = places, DATA
    assert server.area_report("Humpolec").figures[0].value == 11487.0


def test_build_skips_a_source_table_that_is_gone(service, caplog):
    from czech_data_agent import areas

    data = areas.build(service)  # the test catalog has none of ČSÚ's tables
    assert data == {"indicators": [], "values": {}}
    assert "no table in the catalog any more" in caplog.text


def test_namesakes_report_the_largest_and_say_so():
    from .test_places import _row

    rows = [
        _row("Všechovice", 517836, "Hranice", 7102, "Přerov", 40819, "Olomoucký kraj", 3123),
        _row("Všechovice", 583944, "Kuřim", 6210, "Brno-venkov", 40703, "Jihomoravský kraj",
             3115),
    ]  # fmt: skip
    places = Places(rows)
    data = {
        "indicators": DATA["indicators"][:1],
        "values": {"517836": {"population": [[2025, 400.0]]},
                   "583944": {"population": [[2025, 600.0]]}},
    }  # fmt: skip
    r = report(data, places, "Všechovice")
    assert r.place.codes["csu"] == 583944
    assert r.note.startswith("2 places are called Všechovice")
    assert r.other_matches == ["Všechovice (obec, okres Přerov, kód 517836, 400 obyvatel)"]
    asked = report(data, places, "Všechovice, okres Přerov")
    assert asked.place.codes["csu"] == 517836 and asked.note is None
    assert report(data, places, "Všechovice (Přerov)").place.codes["csu"] == 517836


def test_per_head_figures_and_elections_compare_with_the_previous_one(places):
    from czech_data_agent.areas import _derive

    data = {
        "indicators": [
            {"key": "population", "label": "P", "unit": "osob", "source": "A"},
            {"key": "budget_revenue", "label": "R", "unit": "tis. Kč", "source": "U"},
            {"key": "turnout_chamber", "label": "T", "unit": "%", "source": "V"},
        ],
        "values": {
            "547999": {
                "population": [[2025, 10000.0]],
                "budget_revenue": [[2025, 400000.0]],
                "turnout_chamber": [[2017, 60.0], [2021, 66.8], [2025, 71.2]],
            }
        },
    }
    _derive(data)
    figures = {f.indicator: f for f in report(data, places, "Humpolec", level="obec").figures}
    assert figures["budget_revenue_per_capita"].value == 40000.0
    turnout = figures["turnout_chamber"]
    assert (turnout.earlier_period, turnout.five_years_earlier) == (2021, 66.8)
