import io
import zipfile
from pathlib import Path

import httpx
import pytest

from czech_data_agent.access import archive_contents, classify
from czech_data_agent.service import CatalogService
from czech_data_agent.tables import (
    LOADER_VERSION,
    DataError,
    Limits,
    TableStore,
    detect_encoding,
    table_name,
)

from .conftest import DS

CZECH_CSV = "název;počet balení;cena\nParalen;12;3,5\nIbalgin;7;10,25\n".encode("cp1250")


def zip_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


class FakeServer:
    """Serves fixed bytes per URL and counts requests; answers 304 to a matching ETag."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files
        self.requests: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requests.append(url)
        if url not in self.files:
            return httpx.Response(404)
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(200, content=self.files[url], headers={"etag": '"v1"'})


@pytest.fixture
def server() -> FakeServer:
    return FakeServer({})


@pytest.fixture
def store(tmp_path: Path, server: FakeServer) -> TableStore:
    return TableStore(
        tmp_path / "cache", client=httpx.Client(transport=httpx.MockTransport(server))
    )


def test_reads_czech_csv_with_cp1250_semicolons_and_decimal_commas(store, server):
    server.files["https://x.test/leky.csv"] = CZECH_CSV
    preview = store.preview("https://x.test/leky.csv")
    [table] = preview.tables
    assert table.rows == 2
    assert {c.name: c.type for c in table.columns} == {
        "název": "VARCHAR",
        "počet balení": "BIGINT",
        "cena": "DOUBLE",
    }
    assert "cp1250" in table.read_as and "decimal comma" in table.read_as
    result = store.query(
        "https://x.test/leky.csv", 'SELECT sum(cena), sum("počet balení") FROM data'
    )
    assert result.rows == [[13.75, 19]]


def test_zip_with_several_tables_skips_other_files(store, server):
    server.files["https://x.test/a.zip"] = zip_bytes(
        {
            "data/Léky 2026.csv": b"a,b\n1,2\n",
            "data/obce.csv": b"kod;nazev\n1;Brno\n2;Praha\n",
            "README.pdf": b"%PDF-1.4",
        }
    )
    preview = store.preview("https://x.test/a.zip")
    assert sorted(t.name for t in preview.tables) == ["leky_2026", "obce"]
    assert any("README.pdf" in s for s in preview.skipped_files)
    assert store.query("https://x.test/a.zip", "SELECT nazev FROM obce ORDER BY kod").rows == [
        ["Brno"],
        ["Praha"],
    ]


def test_nested_gzip_csv_inside_zip(store, server):
    import gzip

    inner = gzip.compress(b"x;y\n1;2\n")
    server.files["https://x.test/n.zip"] = zip_bytes({"inner.csv.gz": inner})
    [table] = store.preview("https://x.test/n.zip").tables
    assert table.rows == 1


def test_rejects_zip_entries_that_escape_the_folder(store, server):
    server.files["https://x.test/evil.zip"] = zip_bytes({"../../escape.csv": b"a\n1\n"})
    with pytest.raises(DataError, match="escapes"):
        store.preview("https://x.test/evil.zip")


def test_rejects_archives_over_the_unpacked_limit(tmp_path, server):
    server.files["https://x.test/big.zip"] = zip_bytes({"big.csv": b"a\n" + b"1\n" * 50_000})
    small = TableStore(
        tmp_path / "c",
        Limits(max_unpacked_bytes=10_000),
        client=httpx.Client(transport=httpx.MockTransport(server)),
    )
    with pytest.raises(DataError, match="size limit"):
        small.preview("https://x.test/big.zip")


def test_web_page_instead_of_a_file_is_explained(store, server):
    server.files["https://x.test/data.csv"] = b"<!DOCTYPE html><html><body>Not found</body></html>"
    with pytest.raises(DataError, match="web page"):
        store.preview("https://x.test/data.csv")


def test_queries_cannot_reach_files_or_change_the_data(store, server):
    server.files["https://x.test/leky.csv"] = CZECH_CSV
    url = "https://x.test/leky.csv"
    for sql in [
        "SELECT * FROM read_csv('/etc/passwd')",
        "COPY data TO '/tmp/out.csv'",
        "DROP TABLE leky",
        "SET enable_external_access = true",
        "INSTALL httpfs",
    ]:
        with pytest.raises(DataError):
            store.query(url, sql)
    assert store.query(url, "SELECT count(*) FROM data").rows == [[2]]


def test_caches_and_revalidates_with_etag(tmp_path, server):
    from datetime import timedelta

    server.files["https://x.test/leky.csv"] = CZECH_CSV
    store = TableStore(
        tmp_path / "c",
        Limits(revalidate_after=timedelta(0)),
        client=httpx.Client(transport=httpx.MockTransport(server)),
    )
    store.preview("https://x.test/leky.csv")
    store.query("https://x.test/leky.csv", "SELECT 1")
    assert len(server.requests) == 2  # second one was a 304, data reused
    assert store.query("https://x.test/leky.csv", "SELECT count(*) FROM data").rows == [[2]]


def test_row_limit_marks_truncation(store, server):
    server.files["https://x.test/n.csv"] = b"n\n" + b"".join(b"%d\n" % i for i in range(50))
    result = store.query("https://x.test/n.csv", "SELECT n FROM data", max_rows=10)
    assert result.row_count == 10 and result.truncated


def test_service_only_fetches_urls_listed_in_the_catalog(paths, embedder, server, tmp_path):
    server.files["https://example.test/accidents.csv"] = b"rok;nehody\n2025;10\n"
    tables = TableStore(tmp_path / "c", client=httpx.Client(transport=httpx.MockTransport(server)))
    svc = CatalogService(paths, embedder, tables=tables)
    detail = svc.get(DS + "accidents")
    assert detail.distributions[0].access == "table"
    result = svc.query("https://example.test/accidents.csv", "SELECT nehody FROM data")
    assert result.rows == [[10]]
    with pytest.raises(DataError, match="not a distribution"):
        svc.query("http://169.254.169.254/latest/meta-data", "SELECT 1")


@pytest.mark.parametrize(
    ("fmt", "download", "access", "expected"),
    [
        ("CSV", "https://x.test/a.csv", None, "table"),
        (None, "https://x.test/report.xlsx?x=1", None, "table"),
        ("ZIP", "https://x.test/VS_OBEC_ZPS_KR.jvf.zip", None, "geo"),
        ("ZIP", "https://x.test/rodicky.csv.gz", None, "table"),
        ("ZIP", "https://x.test/doc/opendatast96/pt/x.zip", None, "xml"),
        ("ZIP", "https://x.test/export.zip", None, "archive"),
        ("JSON", "https://x.test/arcgis/rest/services/x/FeatureServer", None, "api"),
        (None, None, "https://x.test/api/v1/report", "api"),
        ("http://www.iana.org/assignments/media-types/text/csv", "https://x.test/d", None, "table"),
        ("PDF", "https://x.test/a.pdf", None, "document"),
    ],
)
def test_classify(fmt, download, access, expected):
    assert classify(fmt, None, download, access) == expected


def test_archive_contents_without_hints():
    assert archive_contents(None) == "archive"


def test_table_names_are_ascii_and_unique():
    taken: set[str] = set()
    assert table_name("Data/Léky 2026.csv", taken) == "leky_2026"
    assert table_name("x/Léky 2026.csv", taken) == "leky_2026_2"
    assert table_name("2026.csv", taken) == "t_2026"


def test_detect_encoding():
    assert detect_encoding("žluťoučký".encode()) == "utf-8"
    assert detect_encoding("žluťoučký".encode("cp1250")) == "cp1250"
    assert detect_encoding("﻿a".encode()) == "utf-8-sig"


def test_decimals_after_many_whole_numbers_are_not_rounded(store, server):
    rows = "".join(f"pocet,{i}\n" for i in range(60_000)) + 'mira,"8.849839226"\n'
    server.files["https://x.test/late.csv"] = ("ukazatel,hodnota\n" + rows).encode()
    result = store.query(
        "https://x.test/late.csv", "SELECT hodnota FROM data WHERE ukazatel='mira'"
    )
    assert result.rows == [[8.849839226]]


def test_copies_loaded_by_older_code_are_loaded_again(store, server):
    server.files["https://x.test/a.csv"] = b"a\n1\n"
    store.preview("https://x.test/a.csv")
    meta = store._dir("https://x.test/a.csv") / "meta.json"
    current = f'"loader": {LOADER_VERSION}'
    meta.write_text(meta.read_text().replace(current, '"loader": 1'))
    store.preview("https://x.test/a.csv")
    assert len(server.requests) == 2 and current in meta.read_text()


def test_commas_inside_a_quoted_header_do_not_decide_the_delimiter(store, server):
    body = '"Ukazatel (tis. Kč, bez DPH, běžné, kapitálové)";Rok\n"Výdaje, celkem";2024\n'
    server.files["https://x.test/rozpocet.csv"] = body.encode()
    [table] = store.preview("https://x.test/rozpocet.csv").tables
    assert [c.name for c in table.columns] == [
        "Ukazatel (tis. Kč, bez DPH, běžné, kapitálové)",
        "Rok",
    ]
