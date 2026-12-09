from pathlib import Path

import httpx
import pytest

from czech_data_agent import tables
from czech_data_agent.sources import is_bot_wall, meta_refresh, parse_listing
from czech_data_agent.tables import DataError, TableStore


class Server:
    """Answers per URL: bytes, an int status, or a list of those served in turn."""

    def __init__(self, routes: dict) -> None:
        self.routes = routes
        self.requests: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requests.append(url)
        answer = self.routes.get(url, 404)
        if isinstance(answer, list):
            answer = answer.pop(0) if len(answer) > 1 else answer[0]
        if isinstance(answer, int):
            return httpx.Response(answer)
        return httpx.Response(200, content=answer)


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(tables, "RETRY_WAIT_S", 0)
    monkeypatch.setattr(tables, "EXPORT_POLL_S", 0.01)


def store_for(tmp_path, routes) -> tuple[TableStore, Server]:
    server = Server(routes)
    client = httpx.Client(transport=httpx.MockTransport(server))
    return TableStore(tmp_path / "cache", client=client), server


def listing(*hrefs: str) -> bytes:
    links = "".join(f'<a href="{h}">{h}</a>\n' for h in hrefs)
    return f"<!DOCTYPE html><html><body><h1>Index of</h1>{links}</body></html>".encode()


BASE = "https://open.test/air/"


def test_folder_listing_loads_the_newest_file_of_each_kind(tmp_path):
    store, server = store_for(
        tmp_path,
        {
            BASE: listing("../", "meta-20241021.csv", "meta-20241022.csv", "readme.pdf",
                          "stations.csv", "https://elsewhere.test/x.csv", "/css/site.css"),
            BASE + "meta-20241022.csv": b"station,value\nA,1\n",
            BASE + "stations.csv": b"id,name\n1,Praha\n",
        },
    )  # fmt: skip
    preview = store.preview(BASE)
    assert sorted(t.source for t in preview.tables) == ["meta-20241022.csv", "stations.csv"]
    assert "folder listing with 3 data files" in preview.note
    assert BASE + "meta-20241021.csv" not in server.requests  # older file of the same kind
    assert not any("elsewhere" in r or "css" in r for r in server.requests)


def test_folder_of_folders_is_searched_two_levels_deep(tmp_path):
    store, _ = store_for(
        tmp_path,
        {
            BASE: listing("../", "now/", "historical/"),
            BASE + "now/": listing("../", "data/"),
            BASE + "now/data/": listing("../", "h-01.csv", "h-02.csv"),
            BASE + "now/data/h-02.csv": b"a,b\n1,2\n",
            BASE + "historical/": listing("../", "y-2020.zip"),
            BASE + "historical/y-2020.zip": 404,
        },
    )
    with pytest.raises(DataError, match="HTTP 404"):
        store.preview(BASE)  # a listed file that is gone is an error, not a silent skip


def test_nested_listing_tables_are_named_by_their_path(tmp_path):
    store, _ = store_for(
        tmp_path,
        {
            BASE: listing("now/"),
            BASE + "now/": listing("data/"),
            BASE + "now/data/": listing("h-01.csv", "h-02.csv"),
            BASE + "now/data/h-02.csv": b"a,b\n1,2\n",
        },
    )
    preview = store.preview(BASE)
    [table] = preview.tables
    assert table.source == "h-02.csv" and table.rows == 1
    assert preview.note.endswith("each kind: h-02.csv. Query the single table as `data`.")


def test_page_that_redirects_with_meta_refresh_is_followed(tmp_path):
    page = (
        b'<!DOCTYPE html><html><head><meta http-equiv="refresh" '
        b"content=\"0;url='https://ctu.test/export/csv?a=1&amp;b=2'\" /></head></html>"
    )
    store, _ = store_for(
        tmp_path,
        {
            "https://data.test/numbers.csv": page,
            "https://ctu.test/export/csv?a=1&b=2": b"cislo,operator\n1,X\n",
        },
    )
    preview = store.preview("https://data.test/numbers.csv")
    assert preview.tables[0].rows == 1
    assert "redirects to https://ctu.test/export/csv" in preview.note


def test_bot_check_is_reported_as_such(tmp_path):
    wall = b'<!DOCTYPE html><html><script src="/TSPD/08b97a"></script>captcha</html>'
    store, _ = store_for(tmp_path, {"https://gov.test/faktury.csv": wall})
    with pytest.raises(DataError, match="bot check"):
        store.preview("https://gov.test/faktury.csv")


def test_export_being_generated_is_waited_for(tmp_path):
    pending = b'{"message":"Up to date download file is being generated.","status":"Pending"}'
    url = "https://hub.test/api/download/v1/items/abc/csv?layers=0"
    store, server = store_for(tmp_path, {url: [pending, pending, b"a,b\n1,2\n"]})
    assert store.preview(url).tables[0].rows == 1
    assert server.requests.count(url) == 3


def test_export_that_never_finishes_says_to_come_back(tmp_path, monkeypatch):
    monkeypatch.setattr(tables, "EXPORT_WAIT_S", 0.03)
    pending = b'{"status":"Pending"}'
    store, _ = store_for(tmp_path, {"https://hub.test/x.csv": [pending]})
    with pytest.raises(DataError, match="still generating"):
        store.preview("https://hub.test/x.csv")


def test_server_errors_and_dropped_connections_are_retried(tmp_path):
    store, server = store_for(tmp_path, {"https://slow.test/a.csv": [503, 502, b"a\n1\n"]})
    assert store.preview("https://slow.test/a.csv").tables[0].rows == 1
    assert len(server.requests) == 3


def test_retries_give_up(tmp_path):
    store, server = store_for(tmp_path, {"https://down.test/a.csv": [503]})
    with pytest.raises(DataError, match="HTTP 503"):
        store.preview("https://down.test/a.csv")
    assert len(server.requests) == tables.RETRIES + 1


def test_not_found_is_not_retried(tmp_path):
    store, server = store_for(tmp_path, {})
    with pytest.raises(DataError, match="HTTP 404"):
        store.preview("https://gone.test/a.csv")
    assert len(server.requests) == 1


def test_parsers():
    assert parse_listing("<html><a href='/'>home</a></html>", BASE) is None
    assert meta_refresh('<meta http-equiv="refresh" content="0; url=javascript:x">', BASE) is None
    assert not is_bot_wall("<html>" + "<a href='x.csv'>x</a>" * 30 + "captcha</html>")


def test_files_too_large_are_left_out_of_a_listing(tmp_path):
    store, _ = store_for(
        tmp_path,
        {
            BASE: listing("big-2020.zip", "small.csv"),
            BASE + "big-2020.zip": b"x" * 2000,
            BASE + "small.csv": b"a,b\n1,2\n",
        },
    )
    store.limits = tables.Limits(max_download_bytes=1000)
    preview = store.preview(BASE)
    assert [t.source for t in preview.tables] == ["small.csv"]
    assert "Not loaded (too large or out of time): big-2020.zip" in preview.note


def test_single_digits_tell_kinds_apart():
    found = parse_listing(listing("meta1-20241021.json", "meta2-20241021.json",
                                  "meta1-20241022.json").decode(), BASE)  # fmt: skip
    assert found.files == [BASE + "meta1-20241022.json", BASE + "meta2-20241021.json"]


def test_csv_that_duckdb_cannot_sniff_is_rewritten(tmp_path):
    # 15 rows of a real ArcGIS Hub export (Liberecký kraj, contacts blanked): long quoted
    # texts with line breaks that DuckDB's sniffer gives up on.
    body = (Path(__file__).parent / "fixtures" / "irregular_quoting.csv").read_bytes()
    store, _ = store_for(tmp_path, {"https://kraj.test/cile.csv": body})
    [table] = store.preview("https://kraj.test/cile.csv").tables
    assert "rewritten by Python's csv reader" in table.read_as
    assert table.rows == 15 and table.columns[0].name == "OBJECTID"


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8000/admin.csv",
        "http://localhost/x.csv",
        "http://169.254.169.254/latest/meta-data",
        "http://10.0.0.5/x.csv",
        "http://[::1]/x.csv",
    ],
)
def test_private_addresses_are_refused(tmp_path, url):
    with pytest.raises(DataError, match="not a public internet address"):
        TableStore(tmp_path / "c").preview(url)


def test_redirects_to_private_addresses_are_refused(tmp_path):
    page = b'<html><head><meta http-equiv="refresh" content="0;url=http://169.254.169.254/"></head></html>'
    server = Server({"https://93.184.215.14/x.csv": page})
    client = httpx.Client(
        transport=httpx.MockTransport(server),
        event_hooks={"request": [tables.refuse_private_hosts]},
    )
    store = TableStore(tmp_path / "c", client=client)
    with pytest.raises(DataError, match="169.254.169.254"):
        store.preview("https://93.184.215.14/x.csv")
    assert server.requests == ["https://93.184.215.14/x.csv"]


def test_http_redirects_to_private_addresses_are_refused(tmp_path):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://127.0.0.1:9200/_cat/indices"})

    client = httpx.Client(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
        event_hooks={"request": [tables.refuse_private_hosts]},
    )
    with pytest.raises(DataError, match="127.0.0.1"):
        TableStore(tmp_path / "c", client=client).preview("https://93.184.215.14/x.csv")
    assert seen == ["https://93.184.215.14/x.csv"]


def test_a_listing_stops_downloading_when_out_of_time(tmp_path):
    store, _ = store_for(
        tmp_path,
        {
            BASE: listing("a.csv", "b.csv"),
            BASE + "a.csv": b"x,y\n1,2\n",
            BASE + "b.csv": b"x,y\n3,4\n",
        },
    )
    store.limits = tables.Limits(listing_timeout_s=0)  # the first file always loads
    preview = store.preview(BASE)
    assert [t.source for t in preview.tables] == ["a.csv"]
    assert "b.csv (out of time)" in preview.note
