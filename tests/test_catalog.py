from czech_data_agent.catalog import load_snapshot, save_snapshot

from .conftest import DS


def test_extracts_every_dataset_including_series_and_members(datasets):
    assert {"accidents", "stk", "stk-2026-01", "stk-2026-02", "budget", "zps-0"} <= {
        iri.removeprefix(DS) for iri in datasets
    }


def test_prefers_czech_text_and_resolves_publisher_name(datasets):
    d = datasets[DS + "accidents"]
    assert d.title == "Nehody s účastí chodců"
    assert d.keywords == ["chodci", "nehody"]  # English keywords dropped
    assert d.publisher.name == "Statutární město Brno"


def test_unescapes_html_entities(datasets):
    assert datasets[DS + "entity"].title == "Rozpočet 2020 – příjmy"


def test_keeps_only_eu_theme_codes(datasets):
    assert datasets[DS + "accidents"].themes == ["TRAN"]


def test_reads_periodicity_temporal_and_distributions(datasets):
    d = datasets[DS + "accidents"]
    assert d.periodicity == "ANNUAL"
    assert (d.temporal_start, d.temporal_end) == ("2010-01-01", "2021-12-31")
    assert d.formats == ["CSV"]
    assert d.distributions[0].download_url == "https://example.test/accidents.csv"


def test_links_series_and_members(datasets):
    series = datasets[DS + "stk"]
    member = datasets[DS + "stk-2026-01"]
    assert series.is_series and series.member_count == 2
    assert member.is_series_member and member.series_iri == series.iri


def test_catalog_url_points_to_data_gov_cz(datasets):
    assert datasets[DS + "budget"].catalog_url.startswith(
        "https://data.gov.cz/datová-sada?iri=https%3A%2F%2F"
    )


def test_snapshot_round_trips(datasets, tmp_path):
    path = tmp_path / "snap.jsonl.gz"
    save_snapshot(datasets.values(), path)
    assert load_snapshot(path) == datasets
