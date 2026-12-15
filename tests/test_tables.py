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
        ("JSON", "https://x.test/arcgis/rest/services/x/FeatureServer", None, "geo"),
        (None, "https://x.test/arcgis/rest/services/x/MapServer/3", None, "geo"),
        (None, None, "https://x.test/arcgis/services/x/MapServer/WFSServer?service=WFS", "api"),
        ("SHP", "https://x.test/as/Hosted/RSO/FeatureServer/26/shp.zip", None, "geo"),
        ("ZIP", None, "https://opendata.plzen.eu/public/opendata/download-file/68", "archive"),
        ("JSON", None, "https://x.test/public/opendata/sensor-data/1", "api"),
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


def test_code_list_columns_list_their_values_and_where_the_total_is(store, server):
    rows = ["Ukazatel,Pohlaví,Území,Hodnota"]
    for i in range(40):
        for sex in ("Celkem", "muž", "žena"):
            rows.append(f"Počet obyvatel,{sex},Obec {i},{i}")
    server.files["https://x.test/oby.csv"] = ("\n".join(rows) + "\n").encode()
    [table] = store.preview("https://x.test/oby.csv").tables
    values = {c.name: c.values for c in table.columns}
    assert values["Pohlaví"] == ["Celkem", "muž", "žena"]
    assert values["Ukazatel"] == ["Počet obyvatel"]
    assert values["Území"] is None  # 40 places: not a code list
    assert values["Hodnota"] is None
    [hint] = table.hints
    assert hint.startswith("\"Pohlaví\" = 'Celkem' is the total")


def test_profiles_carry_code_values(service):
    from czech_data_agent.profiles import _column
    from czech_data_agent.tables import Column

    assert _column(Column(name="Pohlaví", type="VARCHAR", values=["Celkem", "muž"])) == (
        "Pohlaví VARCHAR = Celkem | muž"
    )


def test_a_cold_store_copies_a_warm_copy_instead_of_downloading(tmp_path, server):
    server.files["https://x.test/a.csv"] = b"a,b\n1,2\n"
    client = httpx.Client(transport=httpx.MockTransport(server))
    builder = TableStore(tmp_path / "build", client=client)
    assert builder.export_seed("https://x.test/a.csv", tmp_path / "warm") > 0
    served = len(server.requests)
    cold = TableStore(tmp_path / "cache", client=client, seed=tmp_path / "warm")
    assert cold.query("https://x.test/a.csv", "SELECT b FROM data").rows == [[2]]
    assert len(server.requests) == served  # nothing downloaded


ELECTION_XML = """<?xml version="1.0" encoding="UTF-8"?>
<VYSLEDKY xmlns="http://www.volby.cz/ps/">
 <KRAJ CIS_KRAJ="1" NAZ_KRAJ="Praha">
  <STRANA KSTRANA="1" NAZ_STR="Strana A"><HODNOTY_STRANA HLASY="1200" PROC_HLASU="12,5"/></STRANA>
  <STRANA KSTRANA="2" NAZ_STR="Strana B"><HODNOTY_STRANA HLASY="800" PROC_HLASU="8,1"/></STRANA>
 </KRAJ>
 <KRAJ CIS_KRAJ="2" NAZ_KRAJ="Středočeský">
  <STRANA KSTRANA="1" NAZ_STR="Strana A"><HODNOTY_STRANA HLASY="900" PROC_HLASU="10,0"/></STRANA>
 </KRAJ>
</VYSLEDKY>"""


def test_xml_records_become_rows_with_the_attributes_around_them(store, server):
    server.files["https://x.test/volby.xml"] = ELECTION_XML.encode()
    [table] = store.preview("https://x.test/volby.xml").tables
    assert table.rows == 3 and table.read_as == "XML, one row per <VYSLEDKY/KRAJ/STRANA>"
    out = store.query(
        "https://x.test/volby.xml",
        "SELECT KRAJ_NAZ_KRAJ, sum(HODNOTY_STRANA_HLASY) FROM data GROUP BY 1 ORDER BY 1",
    )
    assert out.rows == [["Praha", 2000], ["Středočeský", 900]]
    pct = store.query("https://x.test/volby.xml", "SELECT max(HODNOTY_STRANA_PROC_HLASU) FROM data")
    assert pct.rows == [[12.5]]


def test_xml_beside_a_table_is_left_out_as_metadata(store, server):
    server.files["https://x.test/z.zip"] = zip_bytes(
        {"data.csv": b"a,b\n1,2\n", "meta.xml": ELECTION_XML.encode()}
    )
    preview = store.preview("https://x.test/z.zip")
    assert [t.name for t in preview.tables] == ["data_table"]
    assert any("metadata" in s for s in preview.skipped_files)


GEOJSON = """{"type": "FeatureCollection",
 "crs": {"type": "name", "properties": {"name": "urn:ogc:def:crs:EPSG::5514"}},
 "features": [
  {"type": "Feature", "properties": {"nazev": "Park", "druh": "park"}, "geometry": {"type":
   "Polygon", "coordinates": [[[-598000, -1160000], [-597900, -1160000], [-597900, -1159900],
   [-598000, -1159900], [-598000, -1160000]]]}},
  {"type": "Feature", "properties": {"nazev": "Lavička", "druh": "mobiliář"},
   "geometry": {"type": "Point", "coordinates": [-597950, -1159950]}}]}"""


def test_map_features_get_their_centre_area_and_attributes(store, server):
    server.files["https://x.test/parky.geojson"] = GEOJSON.encode()
    [table] = store.preview("https://x.test/parky.geojson").tables
    assert "EPSG:5514" in table.read_as
    out = store.query(
        "https://x.test/parky.geojson",
        "SELECT nazev, geometry_type, area_m2, round(lon, 2), round(lat, 2) FROM data ORDER BY 1",
    )
    assert out.rows == [
        ["Lavička", "POINT", None, 16.61, 49.2],
        ["Park", "POLYGON", 10000.0, 16.61, 49.2],
    ]


class _Trickle(httpx.SyncByteStream):
    """A server that sends a few bytes at a time, slowly, for far longer than any limit."""

    def __iter__(self):
        import time

        for _ in range(10_000):
            time.sleep(0.01)
            yield b"a;"


def test_a_slowly_trickling_download_stops_at_the_time_limit(tmp_path):
    # Each read is quick, so the read timeout never fires; the overall limit has to.
    def slow(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/csv"}, stream=_Trickle())

    store = TableStore(
        tmp_path / "c",
        Limits(download_timeout_s=0.3),
        client=httpx.Client(transport=httpx.MockTransport(slow)),
    )
    import time

    started = time.monotonic()
    with pytest.raises(DataError, match="took too long"):
        store.preview("https://x.test/slow.csv")
    assert time.monotonic() - started < 5


def test_map_features_in_an_unknown_coordinate_system_still_load(store, server):
    # A declared system that is not EPSG, and coordinates neither lon/lat nor Křovák.
    unknown = """{"type": "FeatureCollection",
     "crs": {"type": "name", "properties": {"name": "urn:ogc:def:crs:ESRI::102067"}},
     "features": [
      {"type": "Feature", "properties": {"nazev": "Bod"},
       "geometry": {"type": "Point", "coordinates": [5000000, 7000000]}}]}"""
    server.files["https://x.test/neznamy.geojson"] = unknown.encode()
    [table] = store.preview("https://x.test/neznamy.geojson").tables
    assert "coordinate system unknown" in table.read_as
    out = store.query("https://x.test/neznamy.geojson", "SELECT nazev, geometry_type FROM data")
    assert out.rows == [["Bod", "POINT"]]
