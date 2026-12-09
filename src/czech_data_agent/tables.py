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

USER_AGENT = "czech-data-agent/0.2"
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


class TableInfo(BaseModel):
    name: str
    source: str
    rows: int
    columns: list[Column]
    read_as: str
    sample: list[dict[str, Any]] = []


class Source(BaseModel):
    """Where the data comes from, ready to cite."""

    dataset: str
    title: str
    publisher: str | None = None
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
        head = f.read(512)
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
    try:
        for path in sorted(files, key=lambda p: -p.stat().st_size):
            source = str(path.relative_to(raw))
            kind = _sniff_kind(path)
            if kind not in TABLE_EXTENSIONS or path.stat().st_size == 0:
                skipped.append(source + (" (web page)" if kind == "html" else ""))
                continue
            if len(tables) >= limits.max_tables:
                skipped.append(source + " (too many tables)")
                continue
            try:
                if kind in {"xlsx", "xls", "xlsm", "ods"}:
                    for name, src, how in _load_spreadsheet(con, path, taken, source):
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

    def __init__(self, root: Path, limits: Limits = Limits(), client: httpx.Client | None = None):
        self.root = root
        self.limits = limits
        self._client = client
        self._locks: dict[str, threading.Lock] = {}
        self._local = threading.local()  # the current load's deadline, per thread
        self._guard = threading.Lock()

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
                    for chunk in r.iter_bytes(1 << 20):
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

    def _ensure_locked(self, url: str, folder: Path, refresh: bool) -> Path:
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
        try:
            try:
                headers = self._download(url, tmp / "raw" / name, meta)
            except DataError:
                if meta is None:
                    raise
                return folder  # the source is down: keep answering from our copy
            if headers is None and meta is not None:
                meta.checked_at = now.isoformat(timespec="seconds")
                (folder / "meta.json").write_text(json.dumps(meta.__dict__, ensure_ascii=False))
                return folder
            raw = tmp / "raw"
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
                tables.append(
                    TableInfo(
                        name=t["name"],
                        source=t["source"],
                        rows=rows,
                        columns=[Column(name=c[0], type=c[1]) for c in cols],
                        read_as=t["read_as"],
                        sample=sample,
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
