"""Download a Distribution, load its tables into DuckDB, and query them (ADR 0005).

Each URL gets its own cache folder under `data/cache/<sha1 of url>/`:

    raw/            the downloaded file, and what a ZIP or GZ held
    tables.duckdb   every table found, loaded once (one DuckDB table per file or sheet)
    meta.json       URL, ETag/Last-Modified, when it was fetched, how each table was read

Downloaded files are untrusted: archives are unpacked with limits on size, count and paths, and
queries run on a read-only connection that cannot reach files, the network or its own settings.
"""

from __future__ import annotations

import contextlib
import csv
import gzip
import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import threading
import time
import unicodedata
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from decimal import Decimal
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote

import duckdb
import httpx
from pydantic import BaseModel, Field

from . import sources
from .access import ARCGIS_REST

USER_AGENT = "czech-data-agent/0.3"
TABLE_EXTENSIONS = {"csv", "tsv", "txt", "xlsx", "xls", "xlsm", "ods", "json"}
SKIP_IN_ARCHIVE = re.compile(r"(^|/)(__MACOSX/|\.[^./])")  # macOS junk and hidden files
_KEYWORDS = frozenset(
    k for (k,) in duckdb.connect().execute("SELECT keyword_name FROM duckdb_keywords()").fetchall()
)


class DataError(Exception):
    """Why a Distribution could not be loaded or queried; the message is shown to the caller."""


@dataclass(frozen=True)
class Limits:
    max_download_bytes: int = 500 * 2**20
    max_unpacked_bytes: int = 2 * 2**30
    max_archive_files: int = 2000
    max_tables: int = 200
    query_timeout_s: float = 30.0
    download_timeout_s: float = 300.0
    listing_timeout_s: float = 300.0  # all the files of one folder listing together
    total_timeout_s: float = 600.0  # everything one load does: retries, folders, redirects
    revalidate_after: timedelta = timedelta(hours=12)


class Column(BaseModel):
    name: str
    type: str
    values: list[str] | None = Field(
        None, description="Every value of a text column with few distinct values (a code list)"
    )


class TableInfo(BaseModel):
    name: str
    source: str
    rows: int
    columns: list[Column]
    read_as: str
    sample: list[dict[str, Any]] = []
    hints: list[str] = Field(
        [], description="Things to know before writing SQL, e.g. which row holds the total"
    )


class Source(BaseModel):
    """Where the data comes from, ready to cite."""

    dataset: str
    title: str
    publisher: str | None = None
    publisher_ico: str | None = None
    catalog_url: str
    temporal: str | None = Field(None, description="Period the dataset says it covers")
    citation: str


class Preview(BaseModel):
    url: str
    fetched_at: str
    size_bytes: int
    tables: list[TableInfo]
    skipped_files: list[str] = []
    note: str | None = None
    source: Source | None = None


class QueryResult(BaseModel):
    columns: list[str]
    rows: list[list[Any]]
    row_count: int
    truncated: bool
    fetched_at: str | None = None
    source: Source | None = None


# Per connection; a hosted server runs CZECH_DATA_AGENT_MAX_DATA_JOBS of them at once.
DUCKDB_MEMORY = os.environ.get("CZECH_DATA_AGENT_DUCKDB_MEMORY", "1GB")
RETRIES = 2
REFRESH_AFTER = timedelta(minutes=10)
RETRY_WAIT_S = 3.0
EXPORT_POLL_S = 5.0
EXPORT_WAIT_S = 60.0
MAX_FOLDERS = 12
MAX_FOLDER_DEPTH = 2
ARCGIS_MAX_LAYERS = 10
ARCGIS_MAX_FEATURES = 200_000


_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _is_public(ip: str) -> bool:
    addr = ipaddress.ip_address(ip.split("%", 1)[0])
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped:
            addr = addr.ipv4_mapped
        elif addr in _NAT64:
            addr = ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
    return addr.is_global and not addr.is_multicast


def refuse_private_hosts(request: httpx.Request) -> None:
    """Every request, redirects included, must go to a public address. The catalog's URLs are
    checked, but a redirect, a <meta refresh> or a folder listing could still point at
    localhost or a cloud metadata service (169.254.169.254) from a hosted server.

    The name checked is raw_host, the ASCII (punycode) form the connection uses: the decoded
    form can resolve elsewhere ("ß" becomes "ss" under Python's IDNA codec). A name that
    cannot be resolved here is refused. Not covered: DNS rebinding between this lookup and the
    connection's own, which would need the connection pinned to the checked address."""
    host = request.url.raw_host.decode("ascii", errors="replace").strip("[]")
    try:
        infos = socket.getaddrinfo(host, request.url.port or 443, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError, OSError) as e:
        raise DataError(f"download failed: cannot resolve {host}: {e}") from e
    if not infos or not all(_is_public(info[4][0]) for info in infos):
        raise DataError(f"refusing to fetch {host}: it is not a public internet address")


def _common_folder(urls: list[str]) -> str:
    """The deepest folder URL that contains all `urls` (os.path would mangle "https://")."""
    common: list[str] = []
    for segments in zip(*(u.rsplit("/", 1)[0].split("/") for u in urls), strict=False):
        if any(seg != segments[0] for seg in segments):
            break
        common.append(segments[0])
    return "/".join(common)


class _Transient(Exception):
    """A download error worth retrying: a dropped connection, a stall, a 5xx."""


# Bump when loading changes what a table holds, so cached copies are loaded again.
LOADER_VERSION = 3


@dataclass
class _Meta:
    url: str
    fetched_at: str
    checked_at: str
    size_bytes: int
    etag: str | None = None
    last_modified: str | None = None
    tables: list[dict] = field(default_factory=list)
    skipped_files: list[str] = field(default_factory=list)
    loader: int = 1
    note: str | None = None  # how the data was reached, if not directly


# ── values ──────────────────────────────────────────────────────────────────────────────────


def jsonable(v: Any) -> Any:
    """DuckDB values → JSON: dates as ISO strings, decimals as floats."""
    if isinstance(v, datetime | date | dtime):
        return v.isoformat()
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, bytes):
        return v.hex()
    if isinstance(v, timedelta):
        return str(v)
    if isinstance(v, list):
        return [jsonable(x) for x in v]
    if isinstance(v, dict):
        return {str(k): jsonable(x) for k, x in v.items()}
    return v


def table_name(path: str, taken: set[str]) -> str:
    """`Data/Léky 2026.csv` → `leky_2026`, unique among `taken`."""
    stem = PurePosixPath(path).name.rsplit(".", 1)[0]
    ascii_ = unicodedata.normalize("NFKD", stem).encode("ascii", "ignore").decode()
    base = re.sub(r"[^a-z0-9]+", "_", ascii_.lower()).strip("_") or "table"
    if base[0].isdigit():
        base = "t_" + base
    if base in _KEYWORDS or base == "data":
        base += "_table"  # `inner`, `order`, … would need quoting in every query
    name, n = base, 2
    while name in taken:
        name, n = f"{base}_{n}", n + 1
    taken.add(name)
    return name


# ── text files ──────────────────────────────────────────────────────────────────────────────


def detect_encoding(sample: bytes) -> str:
    """UTF-8 if the bytes decode as UTF-8, else Windows-1250 (what Czech offices export)."""
    if sample.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    if sample.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    try:
        sample.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError as e:
        # A multi-byte character cut off at the end of the sample is still UTF-8.
        if e.start >= len(sample) - 3:
            return "utf-8"
        return "cp1250"


def to_utf8(path: Path) -> str:
    """Re-encode `path` to UTF-8 in place if needed; returns the encoding it had."""
    with path.open("rb") as f:
        encoding = detect_encoding(f.read(1 << 20))
    if encoding != "utf-8":
        tmp = path.with_suffix(path.suffix + ".utf8")
        with (
            path.open("r", encoding=encoding, errors="replace", newline="") as src,
            tmp.open("w", encoding="utf-8", newline="") as dst,
        ):
            shutil.copyfileobj(src, dst, 1 << 20)
        tmp.replace(path)
    return encoding


_DECIMAL_COMMA = re.compile(r"(?<![\d.,])-?\d+,\d+(?![\d.,])")
_DECIMAL_POINT = re.compile(r"(?<![\d.,])-?\d+\.\d+(?![\d.,])")


def uses_decimal_comma(path: Path, delimiter: str) -> bool:
    """Czech numbers like `3,5` only make sense to look for when commas don't split fields."""
    if delimiter == ",":
        return False
    with path.open(encoding="utf-8", errors="replace") as f:
        sample = f.read(1 << 18)
    return len(_DECIMAL_COMMA.findall(sample)) > len(_DECIMAL_POINT.findall(sample))


# ── code lists ──────────────────────────────────────────────────────────────────────────────

MAX_CODE_VALUES = 25  # a text column with at most this many distinct values is a code list
MAX_CODE_VALUE_CHARS = 80
# Values that stand for "all of them": a row of its own, which summing the others would double.
TOTAL_VALUES = frozenset(
    {"celkem", "úhrnem", "úhrn", "česko", "česká republika", "čr", "všechna území", "vše",
     "total", "all", "celá čr", "cr"}
)  # fmt: skip


def code_values(con: duckdb.DuckDBPyConnection, table: str) -> dict[str, list[str]]:
    """The values of each text column that holds a short list of codes or categories (sex,
    indicator, year as text, region), so SQL can filter on them without a look first."""
    cols = [
        c
        for c, t in con.execute(
            "SELECT column_name, data_type FROM duckdb_columns() WHERE table_name = ?", [table]
        ).fetchall()
        if t == "VARCHAR"
    ]
    if not cols:
        return {}
    ident = lambda c: '"' + c.replace('"', '""') + '"'  # noqa: E731
    counts = con.execute(
        "SELECT "
        + ", ".join(f"approx_count_distinct({ident(c)})" for c in cols)
        + f" FROM {ident(table)}"
    ).fetchone()
    out = {}
    for col, n in zip(cols, counts, strict=True):
        if not n or n > MAX_CODE_VALUES * 1.2:  # the estimate is within a few per cent
            continue
        values = [
            v
            for (v,) in con.execute(
                f"SELECT DISTINCT {ident(col)} FROM {ident(table)} WHERE {ident(col)} IS NOT NULL "
                f"ORDER BY 1 LIMIT {MAX_CODE_VALUES + 1}"
            ).fetchall()
        ]
        if len(values) <= MAX_CODE_VALUES and all(len(v) <= MAX_CODE_VALUE_CHARS for v in values):
            out[col] = values
    return out


def code_hints(values: dict[str, list[str]]) -> list[str]:
    hints = []
    for col, vals in values.items():
        totals = [v for v in vals if v.strip().casefold() in TOTAL_VALUES]
        if totals and len(vals) > 1:
            hints.append(
                f'"{col}" = {_q(totals[0])} is the total over its other values, a row of its '
                f"own (not NULL): filter on it for totals, leave it out when summing the others"
            )
    return hints


# ── loading ─────────────────────────────────────────────────────────────────────────────────


def _q(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


# Ever more forgiving ways to read a CSV, tried in order until one works.
_CSV_ATTEMPTS: tuple[tuple[str, str], ...] = (
    ("", ""),
    (", all_varchar=true", ", all columns as text (types were inconsistent)"),
    (
        ", all_varchar=true, null_padding=false, parallel=false",
        ", all columns as text, read row by row (quoted line breaks)",
    ),
    (
        ", all_varchar=true, strict_mode=false, ignore_errors=true",
        ", all columns as text, malformed rows skipped",
    ),
)


def _load_csv(con: duckdb.DuckDBPyConnection, name: str, path: Path) -> str:
    encoding = to_utf8(path)
    try:
        delimiter = con.execute(f"SELECT Delimiter FROM sniff_csv({_q(str(path))})").fetchone()[0]
    except duckdb.Error:
        delimiter = None
    if not delimiter or delimiter == "(empty)":
        delimiter = _guess_delimiter(path)
    if (header := _header_delimiter(path)) and header != delimiter:
        delimiter = header
    # Sniff types from every row: from a sample, a column of whole numbers whose decimals start
    # later is typed BIGINT, and DuckDB then rounds "8.85" to 9 without an error.
    options = [f"delim={_q(delimiter)}", "sample_size=-1"]
    if uses_decimal_comma(path, delimiter):
        options.append("decimal_separator=','")
    base = f"read_csv({_q(str(path))}, {', '.join(options)}"
    how = f"CSV, {encoding}, delimiter {delimiter!r}" + (
        ", decimal comma" if "decimal_separator" in base else ""
    )
    error = ""
    for extra, note in _CSV_ATTEMPTS:
        padding = "" if "null_padding" in extra else ", null_padding=true"
        try:
            con.execute(f"CREATE OR REPLACE TABLE {name} AS SELECT * FROM {base}{padding}{extra})")
            return how + note
        except duckdb.Error as e:
            error = str(e).splitlines()[0]
    # Last resort: DuckDB's sniffer gives up on some exports (long quoted texts with line
    # breaks, mixed CRLF/LF) that Python's csv module reads fine. Rewrite them regularly.
    clean = path.with_name(path.name + ".clean.csv")
    try:
        if _rewrite_csv(path, clean, delimiter):
            read = f"read_csv({_q(str(clean))}, delim=',', quote='\"', escape='\"', header=true"
            for extra, note in ((", sample_size=-1", ""), (", all_varchar=true", ", as text")):
                try:
                    con.execute(f"CREATE OR REPLACE TABLE {name} AS SELECT * FROM {read}{extra})")
                    return how + ", rewritten by Python's csv reader (irregular quoting)" + note
                except duckdb.Error as e:
                    error = str(e).splitlines()[0]
    finally:
        clean.unlink(missing_ok=True)
    con.execute(f"DROP TABLE IF EXISTS {name}")
    raise DataError(f"not a readable CSV: {error}")


def _rewrite_csv(path: Path, dest: Path, delimiter: str) -> bool:
    """Copy a CSV through Python's csv module: every field quoted, rows padded to the header.
    False if it has no header or fewer than two columns."""
    csv.field_size_limit(1 << 27)
    try:
        return _rewrite_rows(path, dest, delimiter)
    except csv.Error as e:
        raise DataError(f"not a readable CSV: {e}") from e


def _rewrite_rows(path: Path, dest: Path, delimiter: str) -> bool:
    with path.open(encoding="utf-8-sig", errors="replace", newline="") as src:
        reader = csv.reader(src, delimiter=delimiter)
        header = next(reader, None)
        if not header or len(header) < 2:
            return False
        width = len(header)
        with dest.open("w", encoding="utf-8", newline="") as out:
            writer = csv.writer(out, quoting=csv.QUOTE_ALL, lineterminator="\n")
            writer.writerow(header)
            for row in reader:
                if row:
                    writer.writerow((row + [""] * width)[:width])
    return True


def _header_delimiter(path: Path) -> str | None:
    """The delimiter the header line clearly uses, if it does. Sniffers read the data rows,
    and long quoted prose there fools them (DuckDB picked "|" for a comma-separated export)."""
    with path.open(encoding="utf-8", errors="replace") as f:
        header = f.readline(1 << 16).lstrip("\ufeff")
    counts = {}
    for d in ";,\t|":
        # Fields as a CSV reader splits them: delimiters inside quoted names do not count.
        try:
            counts[d] = len(next(csv.reader([header.rstrip("\r\n")], delimiter=d))) - 1
        except (csv.Error, StopIteration):
            counts[d] = 0
    best = max(counts, key=lambda d: counts[d])
    if counts[best] >= 2 and sorted(counts.values())[-2] < counts[best] / 2:
        return best
    return None


def _guess_delimiter(path: Path) -> str:
    with path.open(encoding="utf-8", errors="replace") as f:
        head = f.read(1 << 16)
    try:
        return csv.Sniffer().sniff(head, delimiters=";,\t|").delimiter
    except csv.Error:
        return ";" if head.count(";") > head.count(",") else ","


def _load_json(con: duckdb.DuckDBPyConnection, name: str, path: Path) -> str:
    to_utf8(path)
    try:
        con.execute(
            f"CREATE TABLE {name} AS SELECT * FROM read_json_auto({_q(str(path))}, "
            "maximum_object_size=268435456)"
        )
    except duckdb.Error as e:
        raise DataError(f"not tabular JSON: {str(e).splitlines()[0]}") from e
    cols = con.execute(f"SELECT column_name FROM duckdb_columns() WHERE table_name = {_q(name)}")
    if len(cols.fetchall()) == 1:
        return "JSON (one column: the data is nested, unnest it in SQL)"
    return "JSON"


# ── map data ────────────────────────────────────────────────────────────────────────────────

GEO_EXTENSIONS = {"shp", "geojson", "kml", "gpkg", "gml"}
SHP_SIDECARS = {"dbf", "shx", "prj", "cpg", "qix", "sbn", "sbx", "fix", "xml"}
# GDAL drivers allowed to open downloaded files. Not LIBKML (it follows network links) and
# nothing that reads remote services; the connection reaches no file outside the download.
GEO_DRIVERS = ["ESRI Shapefile", "GeoJSON", "GPKG", "KML", "GML"]
MAX_GEO_LAYERS = 20
TOO_BIG_MEMORY_S = 24 * 3600  # how long a file found over the download limit is not retried
SJTSK = "EPSG:5514"  # the Czech national grid, in metres: areas and lengths are measured in it


def _spatial(raw: Path) -> duckdb.DuckDBPyConnection:
    """An in-memory connection with the spatial extension that can read only `raw`."""
    config = {"memory_limit": DUCKDB_MEMORY, "threads": 2}
    # Where the extension lives. Without it DuckDB looks in ~/.duckdb and fails outright when
    # HOME is unset, as it is in the hosted container.
    if extensions := os.environ.get("CZECH_DATA_AGENT_DUCKDB_EXTENSIONS"):
        config["extension_directory"] = extensions
    con = duckdb.connect(config=config)
    try:
        con.execute("LOAD spatial")
    except duckdb.Error:
        try:
            con.execute("INSTALL spatial; LOAD spatial")
        except duckdb.Error as e:
            con.close()
            raise DataError(f"map data needs DuckDB's spatial extension: {e}") from e
    con.execute(f"SET allowed_directories = [{_q(str(raw.resolve()) + '/')}]")
    con.execute("SET enable_external_access = false")
    con.execute("SET lock_configuration = true")
    return con


def _crs(field: dict, con: duckdb.DuckDBPyConnection, read: str, geom: str) -> str | None:
    """The layer's coordinate system as EPSG:n; guessed from a coordinate when undeclared."""
    crs = field.get("crs") or {}
    if crs.get("auth_name") == "EPSG" and crs.get("auth_code"):
        return f"EPSG:{crs['auth_code']}"
    x = con.execute(
        f"SELECT ST_X(ST_Centroid({geom})) FROM {read} WHERE {geom} IS NOT NULL LIMIT 1"
    ).fetchone()
    if not x or x[0] is None:
        return None
    if -180 <= x[0] <= 180:
        return "EPSG:4326"
    if -950_000 <= x[0] <= -400_000:
        return SJTSK  # Krovák East North coordinates of Czechia
    return None


def _load_geo(
    con: duckdb.DuckDBPyConnection, path: Path, raw: Path, taken: set[str], source: str
) -> list[tuple[str, str, str]]:
    """Each layer becomes a table of its features: their attributes plus geometry_type, the
    centre as lon/lat (WGS 84) and the area (m²) or length (m), so SQL can count, filter and
    sum map features without spatial functions."""
    geo = _spatial(raw)
    loaded = []
    try:
        drivers = "[" + ", ".join(_q(d) for d in GEO_DRIVERS) + "]"
        try:
            meta = geo.execute(f"SELECT layers FROM ST_Read_Meta({_q(str(path))})").fetchone()
        except duckdb.Error as e:
            raise DataError(f"not readable map data: {str(e).splitlines()[0]}") from e
        layers = (meta[0] if meta else None) or []
        for layer in layers[:MAX_GEO_LAYERS]:
            fields = layer.get("geometry_fields") or []
            read = (
                f"ST_Read({_q(str(path))}, layer := {_q(layer['name'])}, "
                f"allowed_drivers := {drivers})"
            )
            if not fields:
                select, note = "SELECT * FROM " + read, "no geometry"
            else:
                g = '"' + fields[0]["name"].replace('"', '""') + '"'
                crs = _crs(fields[0], geo, read, g)
                if crs is None:
                    added = f"ST_GeometryType({g}) AS geometry_type"
                    note = "coordinate system unknown: no lon/lat, area or length"
                else:
                    metric = f"ST_Transform({g}, {_q(crs)}, {_q(SJTSK)}, always_xy := true)"
                    centre = (
                        f"ST_Transform(ST_Centroid({g}), {_q(crs)}, 'EPSG:4326', always_xy := true)"
                    )
                    added = (
                        f"ST_GeometryType({g}) AS geometry_type, "
                        f"TRY(round(ST_X({centre}), 6)) AS lon, "
                        f"TRY(round(ST_Y({centre}), 6)) AS lat, "
                        f"CASE WHEN ST_Dimension({g}) = 2 THEN TRY(round(ST_Area({metric}), 1)) "
                        f"END AS area_m2, "
                        f"CASE WHEN ST_Dimension({g}) = 1 THEN TRY(round(ST_Length({metric}), 1)) "
                        f"END AS length_m"
                    )
                    note = f"{crs}, centre as lon/lat, area_m2/length_m"
                select = f"SELECT * EXCLUDE ({g}), {added} FROM {read}"
            out = path.with_name(f".{path.name}.{len(loaded)}.parquet")
            try:
                try:
                    geo.execute(f"COPY ({select}) TO {_q(str(out.resolve()))} (FORMAT parquet)")
                except duckdb.Error as e:
                    raise DataError(f"not readable map data: {str(e).splitlines()[0]}") from e
                label = source if len(layers) == 1 else f"{source} › {layer['name']}"
                name = table_name(label.replace("›", " "), taken)
                con.execute(f"CREATE TABLE {name} AS SELECT * FROM read_parquet({_q(str(out))})")
                if not con.execute(f"SELECT count(*) FROM {name}").fetchone()[0]:
                    con.execute(f"DROP TABLE {name}")
                    taken.discard(name)
                    continue
            finally:
                out.unlink(missing_ok=True)
            loaded.append((name, label, f"map layer ({note})"))
    finally:
        geo.close()
    return loaded


# ── XML ─────────────────────────────────────────────────────────────────────────────────────

MAX_XML_TABLES = 3
MAX_XML_COLUMNS = 200
_NUMBER = re.compile(r"-?(0|[1-9]\d*)([.,]\d+)?")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _record_paths(path: Path) -> list[str]:
    """The paths of the elements that repeat as records: the most frequent element with child
    elements or attributes, and up to two other frequent ones outside it."""
    import xml.etree.ElementTree as ET

    counts: dict[str, int] = {}
    structured: set[str] = set()
    stack: list[str] = []
    try:
        for event, elem in ET.iterparse(path, events=("start", "end")):
            if event == "start":
                if stack:
                    structured.add(stack[-1])
                stack.append(f"{stack[-1]}/{_local(elem.tag)}" if stack else _local(elem.tag))
                if elem.attrib:
                    structured.add(stack[-1])
            else:
                counts[stack[-1]] = counts.get(stack[-1], 0) + 1
                stack.pop()
                elem.clear()
    except ET.ParseError as e:
        raise DataError(f"not well-formed XML: {e}") from e
    candidates = sorted(
        (p for p in structured if counts.get(p, 0) >= 2),
        key=lambda p: (-counts[p], p.count("/")),
    )
    if not candidates:
        return []
    chosen = [candidates[0]]
    floor = max(20, counts[candidates[0]] // 10)
    for p in candidates[1:]:
        if len(chosen) == MAX_XML_TABLES or counts[p] < floor:
            break
        if not any(p.startswith(c + "/") or c.startswith(p + "/") for c in chosen):
            chosen.append(p)
    return chosen


def _value(text: str):
    text = text.strip()
    if _NUMBER.fullmatch(text):
        return float(text.replace(",", ".")) if ("." in text or "," in text) else int(text)
    return text


def _xml_rows(path: Path, record: str, dest: Path) -> int:
    """Write each `record` element as one JSON line: its attributes, the text of the elements
    inside it (keyed by their path below it) and the attributes of the elements around it
    (e.g. the region code of an election result), as `Element_attribute`."""
    import xml.etree.ElementTree as ET

    stack: list[str] = []
    around: list[dict] = []  # attributes of each open element
    keys: set[str] = set()
    n = 0
    with dest.open("w", encoding="utf-8") as out:
        for event, elem in ET.iterparse(path, events=("start", "end")):
            if event == "start":
                stack.append(f"{stack[-1]}/{_local(elem.tag)}" if stack else _local(elem.tag))
                around.append({_local(k): v for k, v in elem.attrib.items()})
                continue
            here = stack.pop()
            around.pop()
            if here != record:
                if not record.startswith(here + "/"):
                    continue  # inside a record: read when the record ends
                elem.clear()
                continue
            row: dict = {}
            for i, attrs in enumerate(around):
                tag = stack[i].rsplit("/", 1)[-1]
                for k, v in attrs.items():
                    row[f"{tag}_{k}"] = _value(v)
            for k, v in elem.attrib.items():
                row[_local(k)] = _value(v)
            for child in elem.iter():
                if child is elem:
                    continue
                if child.text and child.text.strip() and not len(child):
                    key = _local(child.tag)
                    if key in row:
                        row[key] = f"{row[key]} | {child.text.strip()}"
                    else:
                        row[key] = _value(child.text)
                for k, v in child.attrib.items():
                    row.setdefault(f"{_local(child.tag)}_{_local(k)}", _value(v))
            fresh = [k for k in row if k not in keys]
            if len(keys) + len(fresh) > MAX_XML_COLUMNS:
                row = {k: v for k, v in row.items() if k in keys}
            keys.update(row)
            out.write(json.dumps(row, ensure_ascii=False) + "\n")
            n += 1
            elem.clear()
    return n


def _load_xml(
    con: duckdb.DuckDBPyConnection, path: Path, taken: set[str], source: str
) -> list[tuple[str, str, str]]:
    """Repeating records of an XML file as tables (see _record_paths)."""
    loaded = []
    for record in _record_paths(path):
        tmp = path.with_name(f".{path.name}.{len(loaded)}.jsonl")
        try:
            if not _xml_rows(path, record, tmp):
                continue
            label = f"{source} › {record.rsplit('/', 1)[-1]}"
            name = table_name(label.replace("›", " "), taken)
            try:
                con.execute(
                    f"CREATE TABLE {name} AS SELECT * FROM read_json({_q(str(tmp))}, "
                    "format='newline_delimited', sample_size=-1, union_by_name=true, "
                    "maximum_object_size=67108864)"
                )
            except duckdb.Error as e:
                raise DataError(f"XML records not readable: {str(e).splitlines()[0]}") from e
            loaded.append((name, label, f"XML, one row per <{record}>"))
        finally:
            tmp.unlink(missing_ok=True)
    if not loaded:
        raise DataError("no repeating records in the XML")
    return loaded


def _load_spreadsheet(
    con: duckdb.DuckDBPyConnection, path: Path, taken: set[str], source: str
) -> list[tuple[str, str, str]]:
    """Every non-empty sheet becomes a table, via a UTF-8 CSV so DuckDB guesses the types."""
    from python_calamine import CalamineWorkbook

    try:
        wb = CalamineWorkbook.from_path(str(path))
    except Exception as e:  # calamine raises its own error types
        raise DataError(f"not a readable spreadsheet: {e}") from e
    loaded = []
    for sheet in wb.sheet_names:
        rows = wb.get_sheet_by_name(sheet).to_python(skip_empty_area=True)
        if not rows or len(rows) < 2:
            continue
        tmp = path.parent / f".{path.name}.{len(loaded)}.csv"
        with tmp.open("w", encoding="utf-8", newline="") as f:
            csv.writer(f).writerows(rows)
        name = table_name(f"{PurePosixPath(source).stem} {sheet}", taken)
        try:
            how = _load_csv(con, name, tmp)
        finally:
            tmp.unlink(missing_ok=True)
        loaded.append((name, f"{source} › {sheet}", "spreadsheet → " + how))
    return loaded


def _sniff_kind(path: Path) -> str | None:
    """What a file is, from its first bytes when the name doesn't say."""
    ext = path.suffix.lower().lstrip(".")
    with path.open("rb") as f:
        head = f.read(4096)
    if head.startswith(b"PK\x03\x04"):
        return "xlsx" if ext in {"xlsx", "xlsm", "ods"} else "zip"
    if head.startswith(b"\x1f\x8b"):
        return "gz"
    if head.startswith(b"\xd0\xcf\x11\xe0"):
        return "xls"
    text = head.lstrip(b"\xef\xbb\xbf \r\n\t")
    lower = text[:200].lower()
    if text.startswith(b"<") and (b"<html" in lower or b"<!doctype html" in lower):
        # A web page saved under a data file's name: an error page or a broken link.
        return "html"
    if ext in GEO_EXTENSIONS or ext == "dbf":
        return ext
    folded = text.lower().replace(b" ", b"")
    if text.startswith(b"{") and b'"featurecollection"' in folded:
        return "geojson"
    if text.startswith(b"<") and b"opengis.net/gml" in folded and b"featuremember" in folded:
        return "gml"
    if ext in TABLE_EXTENSIONS:
        return ext
    if text.startswith((b"{", b"[")):
        return "json"
    if text.startswith(b"<"):
        return "xml"
    return "csv" if ext in {"", "php", "aspx", "action"} else None


class _Budget:
    """Bytes one download may unpack to, across every archive in it (listing files, nested
    ZIPs and GZs share it), so many small archives cannot add up to a full disk."""

    def __init__(self, limit: int) -> None:
        self.left = limit

    def take(self, n: int) -> None:
        self.left -= n
        if self.left < 0:
            raise DataError("the download unpacks to more than the size limit")


def _copy(src, dst, budget: _Budget) -> None:
    while chunk := src.read(1 << 20):
        budget.take(len(chunk))
        dst.write(chunk)


def _unpack(
    path: Path, dest: Path, limits: Limits, depth: int = 0, budget: _Budget | None = None
) -> list[Path]:
    """Files inside a ZIP or GZ (one level of nesting), safely; non-archives as they are."""
    budget = budget or _Budget(limits.max_unpacked_bytes)
    kind = _sniff_kind(path)
    if kind == "gz":
        out = dest / safe_name(path.name.removesuffix(".gz").removesuffix(".gzip"))
        if out == path:
            out = path.with_name(path.name + ".out")
        try:
            with gzip.open(path, "rb") as src, out.open("wb") as dst:
                _copy(src, dst, budget)
        except (OSError, EOFError) as e:
            raise DataError(f"broken GZ file: {e}") from e
        return _unpack(out, dest, limits, depth + 1, budget) if depth < 1 else [out]
    if kind != "zip":
        return [path]
    try:
        zf = zipfile.ZipFile(path)
    except zipfile.BadZipFile as e:
        raise DataError("broken ZIP file") from e
    with zf:
        infos = [
            i for i in zf.infolist() if not i.is_dir() and not SKIP_IN_ARCHIVE.search(i.filename)
        ]
        if len(infos) > limits.max_archive_files:
            raise DataError(f"archive holds {len(infos)} files, more than the limit")
        if sum(i.file_size for i in infos) > budget.left:
            raise DataError("the download unpacks to more than the size limit")
        root = (dest / safe_name(f"{path.stem}_unzipped")).resolve()
        files = []
        for info in infos:
            name = info.filename
            if info.flag_bits & 0x800 == 0:
                # Without the UTF-8 flag, Czech Windows tools wrote names in CP852.
                with contextlib.suppress(UnicodeError):
                    name = name.encode("cp437").decode("cp852")
            raw_parts = [p for p in name.replace("\\", "/").split("/") if p not in {"", "."}]
            if ".." in raw_parts or name.startswith("/"):
                raise DataError(f"archive entry escapes its folder: {info.filename}")
            parts = [safe_name(p) for p in raw_parts]
            target = root.joinpath(*parts).resolve() if parts else root / "file"
            if not target.is_relative_to(root):
                raise DataError(f"archive entry escapes its folder: {info.filename}")
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                with zf.open(info) as src, target.open("wb") as dst:
                    _copy(src, dst, budget)
            except (zipfile.BadZipFile, OSError, EOFError) as e:
                raise DataError(f"broken ZIP entry {info.filename}: {e}") from e
            files.append(target)
    if depth >= 1:
        return files
    out: list[Path] = []
    for f in files:
        nested = _sniff_kind(f) in {"zip", "gz"}
        out += _unpack(f, f.parent, limits, depth + 1, budget) if nested else [f]
    return out


def safe_name(name: str, max_bytes: int = 150) -> str:
    """A file name we can write: no separators, NULs or dot-only names, and short enough for
    the file system, keeping the extension (the loader goes by it)."""
    name = re.sub(r"[\x00-\x1f/\\]", "_", name).strip()
    if name in {"", ".", ".."}:
        return "download"
    if len(name.encode()) > max_bytes:
        stem, dot, ext = name.rpartition(".")
        ext = ext if dot and len(ext) <= 10 else ""
        keep = stem if dot and ext else name
        cut = keep.encode()[: max_bytes - len(ext) - 10].decode(errors="ignore")
        name = f"{cut}~{hashlib.sha1(name.encode()).hexdigest()[:8]}" + (f".{ext}" if ext else "")
    return name


def load_tables(
    files: list[Path], db: Path, raw: Path, limits: Limits
) -> tuple[list[dict], list[str]]:
    """Load every tabular file into `db`; returns table records and the files left out."""
    tables: list[dict] = []
    skipped: list[str] = []
    taken: set[str] = set()
    con = duckdb.connect(
        str(db),
        config={
            "memory_limit": DUCKDB_MEMORY,
            "threads": 4,
            "temp_directory": str(db.parent / "spill"),  # big CSVs spill instead of failing
        },
    )
    shapefiles = {p.with_suffix("") for p in files if p.suffix.lower() == ".shp"}
    try:
        # XML last, and only when nothing else held a table: beside CSVs it is metadata.
        order = sorted(files, key=lambda p: (_sniff_kind(p) == "xml", -p.stat().st_size))
        for path in order:
            source = str(path.relative_to(raw))
            if path.with_suffix("") in shapefiles and path.suffix.lower().lstrip(".") in (
                SHP_SIDECARS
            ):
                continue  # read together with its .shp
            if path.name.lower().endswith(".shp.xml"):
                continue  # a shapefile's metadata
            kind = _sniff_kind(path)
            readable = TABLE_EXTENSIONS | GEO_EXTENSIONS | {"dbf", "xml"}
            if kind not in readable or path.stat().st_size == 0:
                skipped.append(source + (" (web page)" if kind == "html" else ""))
                continue
            if len(tables) >= limits.max_tables:
                skipped.append(source + " (too many tables)")
                continue
            try:
                several = None
                if kind in {"xlsx", "xls", "xlsm", "ods"}:
                    several = _load_spreadsheet(con, path, taken, source)
                elif kind in GEO_EXTENSIONS or kind == "dbf":
                    several = _load_geo(con, path, raw, taken, source)
                elif kind == "xml":
                    if tables:
                        skipped.append(f"{source} (XML beside tables: metadata)")
                        continue
                    several = _load_xml(con, path, taken, source)
                if several is not None:
                    for name, src, how in several:
                        tables.append({"name": name, "source": src, "read_as": how})
                    continue
                name = table_name(source, taken)
                how = _load_json(con, name, path) if kind == "json" else _load_csv(con, name, path)
                shape = con.execute(
                    f"SELECT (SELECT count(*) FROM {name}), "
                    f"(SELECT count(*) FROM duckdb_columns() WHERE table_name = {_q(name)})"
                ).fetchone()
                if shape == (0, 1):
                    # An empty one-column file (e.g. `count.txt` beside XML) is not a table.
                    con.execute(f"DROP TABLE {name}")
                    skipped.append(f"{source} (empty)")
                    continue
                tables.append({"name": name, "source": source, "read_as": how})
            except (DataError, duckdb.Error, csv.Error, OSError, UnicodeError) as e:
                # One unreadable file should not lose the others in the same download.
                skipped.append(f"{source} ({str(e).splitlines()[0][:200]})")
        for t in tables:
            try:
                t["values"] = code_values(con, t["name"])
            except duckdb.Error:
                t["values"] = {}
        if len(tables) == 1 and tables[0]["name"] != "data":
            # One table is always reachable as `data`, so a first query needs no lookup.
            con.execute(f"CREATE VIEW data AS SELECT * FROM {tables[0]['name']}")
        con.execute("CHECKPOINT")
    finally:
        con.close()
    return tables, skipped


# ── the store ───────────────────────────────────────────────────────────────────────────────


class TableStore:
    """Cache of downloaded Distributions and their DuckDB tables."""

    def __init__(
        self,
        root: Path,
        limits: Limits = Limits(),
        client: httpx.Client | None = None,
        seed: Path | None = None,
    ):
        self.root = root
        # Loaded copies made ahead of time (`czech-data-agent warm`), read-only: a cold server
        # copies one from here instead of downloading and parsing it while a caller waits.
        self.seed = seed
        self.limits = limits
        self._client = client
        self._locks: dict[str, threading.Lock] = {}
        self._local = threading.local()  # the current load's deadline, per thread
        self._guard = threading.Lock()
        # URL -> when it was found over the download limit. A server that does not send the
        # size makes us stream minutes of data to find out, so a retry fails at once instead.
        self._too_big: dict[str, float] = {}

    def _left(self) -> float:
        """Seconds left for the load running in this thread."""
        deadline = getattr(self._local, "deadline", None)
        return float("inf") if deadline is None else deadline - time.monotonic()

    def _dir(self, url: str) -> Path:
        return self.root / hashlib.sha1(url.encode()).hexdigest()[:20]

    def _lock(self, url: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(url, threading.Lock())

    def _http(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(
                follow_redirects=True,
                timeout=httpx.Timeout(30, read=60),
                headers={"User-Agent": USER_AGENT},
                event_hooks={"request": [refuse_private_hosts]},
            )
        return self._client

    @staticmethod
    def _read_meta(folder: Path) -> _Meta | None:
        p = folder / "meta.json"
        return _Meta(**json.loads(p.read_text())) if p.exists() else None

    def _download(self, url: str, dest: Path, meta: _Meta | None) -> httpx.Headers | None:
        """Stream `url` to `dest`; None when the server says our copy is still current."""
        found = self._too_big.get(url)
        if found is not None and time.monotonic() - found < TOO_BIG_MEMORY_S:
            raise DataError(
                "file is over the download limit (found on an earlier attempt; it is too big "
                "to load here, so retrying will not help)"
            )
        try:
            return self._download_retrying(url, dest, meta)
        except DataError as e:
            if "over the download limit" in str(e):
                self._too_big[url] = time.monotonic()
            raise

    def _download_retrying(
        self, url: str, dest: Path, meta: _Meta | None
    ) -> httpx.Headers | None:
        headers = {}
        if meta and meta.etag:
            headers["If-None-Match"] = meta.etag
        if meta and meta.last_modified:
            headers["If-Modified-Since"] = meta.last_modified
        for attempt in range(RETRIES + 1):
            try:
                return self._download_once(url, dest, headers)
            except _Transient as e:
                wait = RETRY_WAIT_S * (attempt + 1)
                if attempt == RETRIES or self._left() < wait + 30:
                    raise DataError(str(e)) from e
                time.sleep(wait)
        raise AssertionError("unreachable")

    def _download_once(self, url: str, dest: Path, headers: dict) -> httpx.Headers | None:
        started = time.monotonic()
        try:
            with self._http().stream("GET", url, headers=headers) as r:
                if r.status_code == 304:
                    return None
                if r.status_code in {429, 500, 502, 503, 504}:
                    raise _Transient(f"download failed: HTTP {r.status_code}")
                if r.status_code >= 400:
                    raise DataError(f"download failed: HTTP {r.status_code}")
                declared = int(r.headers.get("content-length") or 0)
                if declared > self.limits.max_download_bytes:
                    raise DataError(f"file is {declared / 2**20:.0f} MB, over the download limit")
                size = 0
                with dest.open("wb") as f:
                    # Unbuffered: a 1 MB chunk would hide a server trickling bytes for hours
                    # from the time limit below (each read beats the read timeout).
                    for chunk in r.iter_bytes():
                        size += len(chunk)
                        if size > self.limits.max_download_bytes:
                            raise DataError("file is over the download limit")
                        if (
                            time.monotonic() - started > self.limits.download_timeout_s
                            or self._left() < 0
                        ):
                            raise DataError("download took too long")
                        f.write(chunk)
                return r.headers
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as e:
            # Dropped connections and stalls are common on public servers; try again.
            raise _Transient(f"download failed: {type(e).__name__}: {e}") from e
        except httpx.HTTPError as e:
            raise DataError(f"download failed: {type(e).__name__}: {e}") from e

    def _resolve(self, url: str, path: Path, raw: Path) -> tuple[list[Path], str | None]:
        """Turn what was downloaded into data files: follow a page's redirect, wait for an
        export being generated, or fetch the files of a folder listing (see sources.py)."""
        note = None
        for _ in range(3):
            waited = 0.0
            while (
                sources.export_pending(path)
                and waited < EXPORT_WAIT_S
                and self._left() > EXPORT_POLL_S
            ):
                time.sleep(EXPORT_POLL_S)
                waited += EXPORT_POLL_S
                self._download(url, path, None)
            if sources.export_pending(path):
                raise DataError(
                    "the publisher's portal is still generating this export; try again in a few "
                    "minutes"
                )
            if _sniff_kind(path) != "html" or path.stat().st_size > 2 << 20:
                return [path], note
            page = sources.read_text(path)
            if target := sources.meta_refresh(page, url):
                url = target
                path.unlink()
                self._download(url, path, None)
                note = f"The listed URL redirects to {url}."
                continue
            if listing := sources.parse_listing(page, url):
                return self._fetch_listing(listing, raw, path)
            if sources.is_bot_wall(page):
                raise DataError(
                    "the publisher's server blocks automated downloads (a bot check); the data "
                    "can only be fetched in a browser, from the dataset's catalog_url"
                )
            return [path], note
        return [path], note

    def _fetch_listing(
        self, listing: sources.Listing, raw: Path, page: Path
    ) -> tuple[list[Path], str | None]:
        """Download the newest file of each kind, looking into subfolders (two levels deep)
        when the folder itself has too few."""
        page.unlink()
        files, total = list(listing.files), listing.total_files
        queue = [(folder, 1) for folder in listing.folders]
        visited = 0
        while (
            queue
            and len(files) < sources.MAX_FILE_GROUPS
            and visited < MAX_FOLDERS
            and self._left() > 0
        ):
            folder, depth = queue.pop(0)
            visited += 1
            tmp = raw / f".listing{visited}.html"
            try:
                self._download(folder, tmp, None)
                sub = sources.parse_listing(sources.read_text(tmp), folder)
            except DataError:
                sub = None
            finally:
                tmp.unlink(missing_ok=True)
            if sub is None:
                continue
            # Subfolders come newest first (2024/ before 1961/); keep one file per kind
            # across them, so older years do not take the slots.
            seen = {sources.kind(f.rsplit("/", 1)[1]) for f in files}
            fresh = [f for f in sub.files if sources.kind(f.rsplit("/", 1)[1]) not in seen]
            files += fresh[: sources.MAX_FILE_GROUPS - len(files)]
            total += sub.total_files
            if depth < MAX_FOLDER_DEPTH:
                queue += [(f, depth + 1) for f in sub.folders]
        if not files:
            raise DataError("the URL is a folder listing with no data files in it")
        root = _common_folder(files)
        paths: list[Path] = []
        loaded: list[str] = []
        left_out: list[str] = []
        used = 0
        started = time.monotonic()
        for f in files:
            if paths and (
                time.monotonic() - started > self.limits.listing_timeout_s or self._left() < 0
            ):
                left_out.append(unquote(f[len(root) :].lstrip("/")) + " (out of time)")
                continue
            rel = unquote(f[len(root) :].lstrip("/"))
            dest = raw / safe_name(rel.replace("/", "__") or "file")
            try:
                self._download(f, dest, None)
            except DataError as e:
                dest.unlink(missing_ok=True)
                if "limit" not in str(e):
                    raise
                left_out.append(rel)  # one huge archive should not hide the rest
                continue
            used += dest.stat().st_size
            if used > self.limits.max_download_bytes:
                raise DataError("the folder's files are over the download limit together")
            paths.append(dest)
            loaded.append(rel)
        if not paths:
            raise DataError(
                f"the URL is a folder listing whose files are all over the download limit "
                f"({', '.join(left_out[:5])})"
            )
        note = (
            f"The URL is a folder listing with {total} data files; loaded the newest file of "
            f"each kind: {', '.join(loaded)}."
        )
        if left_out:
            note += f" Not loaded (too large or out of time): {', '.join(left_out)}."
        return paths, note

    def _json(self, url: str, params: dict, dest: Path) -> dict:
        target = str(httpx.URL(url).copy_merge_params(params))
        self._download(target, dest, None)
        try:
            return json.loads(dest.read_text(encoding="utf-8", errors="replace"))
        except json.JSONDecodeError as e:
            raise DataError(f"the map service did not answer with JSON: {e}") from e
        finally:
            dest.unlink(missing_ok=True)

    def _fetch_arcgis(self, url: str, raw: Path) -> tuple[list[Path], str | None]:
        """An ArcGIS REST service or layer → one GeoJSON file per layer (tables without
        geometry as JSON rows), paging through the features the server allows at once."""
        base = url.split("?", 1)[0].rstrip("/")
        probe = raw / ".service.json"
        if re.search(r"/\d+$", base):
            layers = [base]
        else:
            info = self._json(base, {"f": "json"}, probe)
            if "error" in info:
                raise DataError(f"the map service refused: {info['error'].get('message')}")
            ids = [x["id"] for x in (info.get("layers") or []) + (info.get("tables") or [])]
            layers = [f"{base}/{i}" for i in ids[:ARCGIS_MAX_LAYERS]]
        if not layers:
            raise DataError("the map service has no layers")
        files, notes, total = [], [], 0
        for layer in layers:
            meta = self._json(layer, {"f": "json"}, probe)
            if "error" in meta or meta.get("type") in {"Group Layer", "Raster Layer"}:
                continue
            spatial = bool(meta.get("geometryType"))
            page = int(meta.get("maxRecordCount") or 1000)
            page = max(1, min(page, 2000))
            features: list = []
            offset = 0
            while total + len(features) < ARCGIS_MAX_FEATURES and self._left() > 0:
                params = {
                    "where": "1=1",
                    "outFields": "*",
                    "resultOffset": offset,
                    "resultRecordCount": page,
                    "f": "geojson" if spatial else "json",
                }
                if spatial:
                    params["outSR"] = 4326
                answer = self._json(f"{layer}/query", params, probe)
                if "error" in answer:
                    if offset == 0:
                        raise DataError(
                            f"the map service refused a query: {answer['error'].get('message')}"
                        )
                    break
                got = answer.get("features") or []
                features += got if spatial else [f.get("attributes") or {} for f in got]
                more = answer.get("exceededTransferLimit") or (answer.get("properties") or {}).get(
                    "exceededTransferLimit"
                )
                if not got or not more:
                    break
                offset += len(got)
            if not features:
                continue
            total += len(features)
            stem = safe_name(f"{meta.get('name') or 'layer'}_{layer.rsplit('/', 1)[-1]}")
            if spatial:
                path = raw / f"{stem}.geojson"
                collection = {"type": "FeatureCollection", "features": features}
                path.write_text(json.dumps(collection, ensure_ascii=False), encoding="utf-8")
            else:
                path = raw / f"{stem}.json"
                path.write_text(json.dumps(features, ensure_ascii=False), encoding="utf-8")
            files.append(path)
            notes.append(f"{meta.get('name')} ({len(features)})")
        if not files:
            raise DataError("the map service returned no features")
        note = "Read from the ArcGIS map service, layer by layer: " + ", ".join(notes) + "."
        if total >= ARCGIS_MAX_FEATURES:
            note += f" Stopped at {ARCGIS_MAX_FEATURES} features."
        return files, note

    def ensure(self, url: str, refresh: bool = False) -> Path:
        """Folder with `tables.duckdb` for `url`, downloading and loading it if needed."""
        if urlsplit_scheme(url) not in {"http", "https"}:
            raise DataError("only http and https URLs can be downloaded")
        folder = self._dir(url)
        with self._lock(url):
            self._local.deadline = time.monotonic() + self.limits.total_timeout_s
            try:
                return self._ensure_locked(url, folder, refresh)
            finally:
                self._local.deadline = None

    def _from_seed(self, folder: Path) -> None:
        if self.seed is None or folder.exists():
            return
        src = self.seed / folder.name
        if not (src / "meta.json").exists() or not (src / "tables.duckdb").exists():
            return
        tmp = folder.with_name(folder.name + ".seed")
        shutil.rmtree(tmp, ignore_errors=True)
        try:
            tmp.mkdir(parents=True)
            for name in ("tables.duckdb", "meta.json"):  # the database first, meta marks done
                shutil.copy2(src / name, tmp / name)
            tmp.rename(folder)
        except OSError:
            shutil.rmtree(tmp, ignore_errors=True)  # no seed then: download as usual

    def export_seed(self, url: str, dest: Path) -> int:
        """Copy the loaded copy of `url` into the seed folder `dest`; returns its size."""
        folder = self.ensure(url)
        target = dest / folder.name
        shutil.rmtree(target, ignore_errors=True)
        target.mkdir(parents=True)
        for name in ("tables.duckdb", "meta.json"):
            shutil.copy2(folder / name, target / name)
        return sum(f.stat().st_size for f in target.iterdir())

    def _ensure_locked(self, url: str, folder: Path, refresh: bool) -> Path:
        self._from_seed(folder)
        meta = self._read_meta(folder)
        if meta and meta.loader != LOADER_VERSION:
            meta = None  # loaded by older code: download and load again
        if meta and not (folder / "tables.duckdb").exists():
            meta = None  # the database went missing (a cache cleanup): load again
        now = datetime.now(UTC)
        if meta and refresh and now - datetime.fromisoformat(meta.checked_at) < REFRESH_AFTER:
            refresh = False  # checked minutes ago: a refresh would only re-download the same
        if meta and not refresh:
            checked = datetime.fromisoformat(meta.checked_at)
            if now - checked < self.limits.revalidate_after:
                return folder
        tmp = folder.with_name(folder.name + ".tmp")
        shutil.rmtree(tmp, ignore_errors=True)
        (tmp / "raw").mkdir(parents=True)
        name = safe_name(PurePosixPath(httpx.URL(url).path).name)
        raw = tmp / "raw"
        try:
            if ARCGIS_REST.search(url):
                try:
                    found, source_note = self._fetch_arcgis(url, raw)
                except DataError:
                    if meta is None:
                        raise
                    return folder
                headers = None
            else:
                try:
                    headers = self._download(url, raw / name, meta)
                except DataError:
                    if meta is None:
                        raise
                    return folder  # the source is down: keep answering from our copy
                if headers is None and meta is not None:
                    meta.checked_at = now.isoformat(timespec="seconds")
                    (folder / "meta.json").write_text(json.dumps(meta.__dict__, ensure_ascii=False))
                    return folder
                downloaded = raw / name
                cd = headers.get("content-disposition", "") if headers else ""
                if m := re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)', cd):
                    better = raw / safe_name(PurePosixPath(m.group(1)).name)
                    downloaded = downloaded.rename(better)
                found, source_note = self._resolve(url, downloaded, raw)
            size = sum(f.stat().st_size for f in found)
            budget = _Budget(self.limits.max_unpacked_bytes)  # shared by every file
            files = [f for path in found for f in _unpack(path, raw, self.limits, 0, budget)]
            tables, skipped = load_tables(files, tmp / "tables.duckdb", raw, self.limits)
            if not tables:
                if len(skipped) == 1 and skipped[0].endswith("(web page)"):
                    raise DataError(
                        "the URL returns a web page, not a data file (an API landing page "
                        "or a folder listing); try another distribution of the dataset"
                    )
                shown = ", ".join(skipped[:8]) or "nothing"
                raise DataError(f"no table found in the download (files: {shown})")
            new = _Meta(
                url=url,
                fetched_at=now.isoformat(timespec="seconds"),
                checked_at=now.isoformat(timespec="seconds"),
                size_bytes=size,
                etag=headers.get("etag") if headers else None,
                last_modified=headers.get("last-modified") if headers else None,
                tables=tables,
                skipped_files=skipped,
                loader=LOADER_VERSION,
                note=source_note,
            )
            (tmp / "meta.json").write_text(json.dumps(new.__dict__, ensure_ascii=False))
            shutil.rmtree(folder, ignore_errors=True)
            tmp.rename(folder)
            return folder
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _connect(self, folder: Path) -> duckdb.DuckDBPyConnection:
        try:
            return self._open(folder)
        except duckdb.Error as e:
            # Another caller's refresh is swapping the copy, or a cleanup removed it.
            raise DataError(f"the cached copy is not available right now ({e}); try again") from e

    def _open(self, folder: Path) -> duckdb.DuckDBPyConnection:
        return duckdb.connect(
            str(folder / "tables.duckdb"),
            read_only=True,
            config={
                "enable_external_access": False,
                "autoload_known_extensions": False,
                "autoinstall_known_extensions": False,
                "lock_configuration": True,
                "memory_limit": DUCKDB_MEMORY,
                "threads": 4,
            },
        )

    def preview(self, url: str, sample_rows: int = 5, refresh: bool = False) -> Preview:
        folder = self.ensure(url, refresh)
        meta = self._read_meta(folder)
        assert meta is not None
        con = self._connect(folder)
        try:
            tables = []
            for t in meta.tables:
                ident = f'"{t["name"]}"'
                cols = con.execute(f"DESCRIBE {ident}").fetchall()
                rows = con.execute(f"SELECT count(*) FROM {ident}").fetchone()[0]
                cur = con.execute(f"SELECT * FROM {ident} LIMIT {int(sample_rows)}")
                names = [d[0] for d in cur.description]
                sample = [
                    {n: jsonable(v) for n, v in zip(names, row, strict=True)}
                    for row in cur.fetchall()
                ]
                values = t.get("values")
                if values is None:  # loaded before code lists were recorded
                    values = code_values(con, t["name"])
                tables.append(
                    TableInfo(
                        name=t["name"],
                        source=t["source"],
                        rows=rows,
                        columns=[
                            Column(name=c[0], type=c[1], values=values.get(c[0])) for c in cols
                        ],
                        read_as=t["read_as"],
                        sample=sample,
                        hints=code_hints(values) + t.get("hints", []),
                    )
                )
        except duckdb.Error as e:
            raise DataError(f"could not read the loaded tables: {e}") from e
        finally:
            con.close()
        notes = [meta.note, "Query the single table as `data`." if len(tables) == 1 else None]
        note = " ".join(n for n in notes if n) or None
        return Preview(
            url=url,
            fetched_at=meta.fetched_at,
            size_bytes=meta.size_bytes,
            tables=tables,
            skipped_files=meta.skipped_files[:50],
            note=note,
        )

    def query(self, url: str, sql: str, max_rows: int = 200) -> QueryResult:
        folder = self.ensure(url)
        con = self._connect(folder)
        timer = threading.Timer(self.limits.query_timeout_s, con.interrupt)
        timer.start()
        try:
            cur = con.execute(sql)
            if cur.description is None:
                raise DataError("the SQL returned no rows; write a SELECT")
            columns = [d[0] for d in cur.description]
            rows = cur.fetchmany(max_rows + 1)
        except duckdb.InterruptException as e:
            raise DataError(f"query took longer than {self.limits.query_timeout_s:.0f} s") from e
        except duckdb.Error as e:
            raise DataError(f"SQL error: {e}") from e
        finally:
            timer.cancel()
            con.close()
        truncated = len(rows) > max_rows
        rows = [[jsonable(v) for v in r] for r in rows[:max_rows]]
        meta = self._read_meta(folder)
        return QueryResult(
            columns=columns,
            rows=rows,
            row_count=len(rows),
            truncated=truncated,
            fetched_at=meta.fetched_at if meta else None,
        )


def urlsplit_scheme(url: str) -> str:
    return url.split(":", 1)[0].lower() if ":" in url else ""
