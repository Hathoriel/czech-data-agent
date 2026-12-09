import httpx
import pytest

from czech_data_agent.service import CatalogService
from czech_data_agent.tables import DataError, TableStore

from .conftest import DS
from .test_tables import FakeServer

URL = "https://example.test/accidents.csv"


@pytest.fixture
def server() -> FakeServer:
    return FakeServer({URL: b"rok;nehody\n2024;12\n2025;10\n"})


@pytest.fixture
def svc(paths, embedder, server, tmp_path) -> CatalogService:
    tables = TableStore(tmp_path / "c", client=httpx.Client(transport=httpx.MockTransport(server)))
    s = CatalogService(paths, embedder, tables=tables)
    s.dense.build(s.entries.values())
    return s


def test_query_result_says_where_the_data_comes_from(svc):
    result = svc.query(URL, "SELECT sum(nehody) FROM data")
    assert result.fetched_at
    assert result.source.dataset == DS + "accidents"
    assert result.source.catalog_url in result.source.citation


def test_search_shows_columns_once_the_data_was_loaded(svc):
    [before] = [r for r in svc.search("nehody", 10) if r.id == DS + "accidents"]
    assert before.data_profile is None
    svc.preview(URL)
    [after] = [r for r in svc.search("nehody", 10) if r.id == DS + "accidents"]
    [table] = after.data_profile.tables
    assert table.rows == 2 and table.columns == ["rok BIGINT", "nehody BIGINT"]
    assert svc.get(DS + "accidents").data_profile == after.data_profile


def test_failed_download_is_remembered_as_an_error(svc, server):
    server.files.clear()
    with pytest.raises(DataError):
        svc.preview(URL)
    assert "404" in svc.profiles.get(DS + "accidents").error


def test_profiles_survive_a_restart(svc, paths, embedder):
    svc.preview(URL)
    again = CatalogService(paths, embedder)
    assert again.profiles.get(DS + "accidents").tables[0].rows == 2


def test_profile_targets_skip_profiled_entries(svc):
    targets = dict(svc.profile_targets())
    assert targets[DS + "accidents"] == URL
    svc.preview(URL)
    assert DS + "accidents" not in dict(svc.profile_targets())


def test_queryable_search_leaves_out_sources_that_are_gone(svc, server):
    server.files.clear()
    with pytest.raises(DataError):
        svc.preview(URL)  # 404: remembered
    ids = [r.id for r in svc.search("nehody", 10, queryable_only=True)]
    assert DS + "accidents" not in ids
    assert DS + "accidents" in [r.id for r in svc.search("nehody", 10)]  # still findable


def test_slow_sources_stay_in_queryable_search(svc):
    from czech_data_agent.profiles import from_error

    svc.profiles.record(from_error(DS + "accidents", URL, "download took too long"))
    assert DS + "accidents" in [r.id for r in svc.search("nehody", 10, queryable_only=True)]


def test_repeated_previews_do_not_grow_the_profile_file(svc, paths):
    for _ in range(3):
        svc.preview(URL)
    assert len(paths.profiles.read_text().splitlines()) == 1


def test_a_dead_secondary_distribution_does_not_hide_a_working_dataset(svc):
    svc.preview(URL)
    other = "https://example.test/stare-nehody.pdf"
    svc._owners[other] = DS + "accidents"
    svc._record_profile(other, None, "download failed: HTTP 404")
    assert svc.profiles.get(DS + "accidents").error is None
    assert DS + "accidents" in [r.id for r in svc.search("nehody", 10, queryable_only=True)]


def test_queries_do_not_rewrite_a_current_profile(svc, paths):
    for _ in range(3):
        svc.query(URL, "SELECT count(*) FROM data")
    assert len(paths.profiles.read_text().splitlines()) == 1


def test_a_query_on_another_distribution_keeps_the_profile(svc, paths, server):
    svc.preview(URL)
    other = "https://example.test/nehody-2.csv"
    server.files[other] = b"x\n1\n"
    svc._urls[other] = other
    svc._owners[other] = DS + "accidents"
    svc.query(other, "SELECT 1")
    assert svc.profiles.get(DS + "accidents").distribution == URL
    assert len(paths.profiles.read_text().splitlines()) == 1
