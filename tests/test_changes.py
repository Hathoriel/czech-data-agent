from datetime import date, timedelta

from czech_data_agent import server
from czech_data_agent.changes import ChangeLog, diff
from czech_data_agent.models import Dataset, Distribution

DAY = "2026-12-08"


def ds(iri, title="Nehody", series=None, url="https://x.test/a.csv", **kw) -> Dataset:
    return Dataset(
        iri=iri,
        title=title,
        series_iri=series,
        distributions=[Distribution(iri=iri + "/d", download_url=url)],
        **kw,
    )


OLD = {
    "s": ds("s", "Měsíční nehody", member_count=1),
    "s/2026-10": ds("s/2026-10", "Nehody 10/2026", series="s"),
    "keep": ds("keep", "Rejstřík škol"),
    "gone": ds("gone", "Zrušená data"),
    "zps-1": ds("zps-1", "ZPS obec Humpolec"),
}


def test_added_removed_updated_and_new_release():
    new = dict(OLD)
    del new["gone"]
    new["s/2026-11"] = ds("s/2026-11", "Nehody 11/2026", series="s")
    new["keep"] = ds("keep", "Rejstřík škol", url="https://x.test/b.csv", temporal_end="2026")
    new["fresh"] = ds("fresh", "Dotace obcím")
    found = {c.iri: c for c in diff(OLD, new, DAY)}
    assert found["fresh"].kind == "added"
    assert found["gone"].kind == "removed"
    assert found["keep"].kind == "updated"
    assert found["keep"].fields == ["temporal_end", "distributions"]
    assert (found["s/2026-11"].kind, found["s/2026-11"].series) == ("new_release", "s")
    assert len(found) == 4  # nothing else changed


def test_new_member_of_a_detected_family_is_a_release():
    new = dict(OLD, **{"zps-2": ds("zps-2", "ZPS obec Jihlava")})
    group_of = {"zps-1": "family:zps", "zps-2": "family:zps"}
    [change] = diff(OLD, new, DAY, group_of)
    assert (change.kind, change.series) == ("new_release", "family:zps")


def test_keyword_churn_is_not_a_change():
    new = dict(OLD, keep=ds("keep", "Rejstřík škol", keywords=["školy"]))
    assert diff(OLD, new, DAY) == []


def _log(service, changes):
    ChangeLog(service.paths.changes).append(changes)


def test_tool_collapses_releases_and_filters(service, monkeypatch):
    monkeypatch.setattr(server, "service", lambda: service)
    today = date.today().isoformat()
    new = dict(OLD, **{f"s/{m}": ds(f"s/{m}", f"Nehody {m}", series="s") for m in ("a", "b")})
    new["fresh"] = ds("fresh", "Dotace obcím")
    _log(service, diff(OLD, new, today))
    out = server.catalog_changes().model_dump()
    assert out["counts"] == {"new_release": 2, "added": 1}
    releases = [c for c in out["changes"] if c["kind"] == "new_release"]
    assert len(releases) == 1 and releases[0]["releases"] == 2
    assert out["history_starts"] == today
    only = server.catalog_changes(query="dotace").model_dump()
    assert [c["iri"] for c in only["changes"]] == ["fresh"]
    assert server.catalog_changes(kinds=["removed"]).changes == []


def test_since_excludes_older_changes(service):
    old_day = (date.today() - timedelta(days=30)).isoformat()
    _log(service, diff(OLD, dict(OLD, fresh=ds("fresh", "Dotace")), old_day))
    assert service.changes().changes == []
    assert len(service.changes(since=old_day).changes) == 1


def test_no_history_yet(service):
    out = service.changes()
    assert out.history_starts is None and out.changes == []


def test_since_must_be_a_date(service, monkeypatch):
    import pytest
    from mcp.server.mcpserver.exceptions import ToolError

    monkeypatch.setattr(server, "service", lambda: service)
    for bad in ("yesterday", "2026-1-5", "12/1/2026"):
        with pytest.raises(ToolError, match="YYYY-MM-DD"):
            server.catalog_changes(since=bad)
    assert server.catalog_changes(since=" 2026-12-01 ").since == "2026-12-01"
