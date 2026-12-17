import httpx
from typer.testing import CliRunner

from czech_data_agent import cli
from czech_data_agent.service import Paths


def _setup(monkeypatch, tmp_path, pushed: bool):
    (tmp_path / "snapshot-info.json").write_text(
        '{"catalog_published_at": "Sun, 13 Dec 2026", "indexed_at": "T1"}'
    )
    (tmp_path / "pushed.txt").write_text("T1" if pushed else "T0")
    monkeypatch.setattr(cli, "Paths", lambda: Paths(root=tmp_path))

    def down(*a, **k):
        raise httpx.ConnectError("certificate is not valid for 'data.gov.cz'")

    monkeypatch.setattr(cli, "published_at", down)
    pushes = []
    monkeypatch.setattr(cli, "_push_index", lambda paths: pushes.append(paths))
    monkeypatch.setattr(cli, "ingest", lambda **k: (_ for _ in ()).throw(AssertionError))
    return pushes


def test_refresh_keeps_catalog_when_data_gov_cz_is_down(monkeypatch, tmp_path):
    pushes = _setup(monkeypatch, tmp_path, pushed=True)
    r = CliRunner().invoke(cli.app, ["refresh", "--push"])
    assert r.exit_code == cli.CATALOG_UNREACHABLE
    assert "data.gov.cz unreachable" in r.output and "Sun, 13 Dec 2026" in r.output
    assert pushes == []


def test_refresh_still_retries_a_failed_push_when_data_gov_cz_is_down(monkeypatch, tmp_path):
    pushes = _setup(monkeypatch, tmp_path, pushed=False)
    r = CliRunner().invoke(cli.app, ["refresh", "--push"])
    assert r.exit_code == cli.CATALOG_UNREACHABLE
    assert len(pushes) == 1
