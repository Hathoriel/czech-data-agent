"""What to do when a download is not the data file itself.

Publishers often list a URL that leads to the data only indirectly:
- a folder listing (ČHMÚ publishes folders of daily files, sometimes in subfolders);
- an HTML page that redirects with <meta http-equiv="refresh"> (ČTÚ);
- an ArcGIS Hub export that answers "being generated, check back later" (regional portals);
- bot protection (a captcha page), which we report rather than work around.

These functions only read what was downloaded and decide; TableStore does the fetching.
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urljoin, urlsplit

DATA_EXTENSIONS = {"csv", "tsv", "txt", "json", "xlsx", "xls", "ods", "zip", "gz"}
MAX_FILE_GROUPS = 10
_HREF = re.compile(r"""<a\s[^>]*href\s*=\s*["']([^"'#?]+)["']""", re.I)
_META_REFRESH = re.compile(
    r"""<meta[^>]+http-equiv\s*=\s*["']?refresh["']?[^>]*content\s*=\s*["'][^"']*url\s*=\s*'?([^"'>]+)""",
    re.I,
)
_BOT_WALL = re.compile(
    r"TSPD|captcha|cf-chl|challenge-platform|Just a moment\.\.\.|Access denied|Request unsuccessful",
    re.I,
)


@dataclass
class Listing:
    files: list[str]  # absolute URLs of data files, the newest of each kind
    folders: list[str]  # absolute URLs of subfolders
    total_files: int


def read_text(path: Path, limit: int = 2 << 20) -> str:
    with path.open("rb") as f:
        return f.read(limit).decode("utf-8", errors="replace")


def is_bot_wall(page: str) -> bool:
    return bool(_BOT_WALL.search(page)) and len(_HREF.findall(page)) < 20


def meta_refresh(page: str, base: str) -> str | None:
    m = _META_REFRESH.search(page[:20_000])
    if not m:
        return None
    target = urljoin(base, html.unescape(m.group(1).strip()))
    return target if urlsplit(target).scheme in {"http", "https"} else None


_CZECH_DATE = re.compile(r"(?<!\d)(\d{1,2})\.(\d{1,2})\.(\d{4})(?!\d)")


def _sortable(name: str) -> str:
    """Czech dates (31.12.2023, 1.1.2024) as YYYYMMDD, so names sort by date."""
    return _CZECH_DATE.sub(
        lambda m: f"{m.group(3)}{int(m.group(2)):02d}{int(m.group(1)):02d}", name.lower()
    )


def kind(name: str) -> str:
    """Files that differ only in numbers of two or more digits (dates, hours) are one kind:
    keep the newest. Single digits usually tell kinds apart ("meta1", "meta2")."""
    return re.sub(r"\d{2,}", "#", _sortable(name))


def newest_first(urls: list[str]) -> list[str]:
    """Order URLs newest first, by the dates and numbers in their names (years, months)."""
    return sorted(urls, key=lambda u: _sortable(unquote(u.rstrip("/"))), reverse=True)


def parse_listing(page: str, base: str) -> Listing | None:
    """Data files and subfolders of a folder listing, or None if the page is not one.

    Only links below `base` count, so navigation, stylesheets and other sites are ignored."""
    parts = urlsplit(base)
    folder = parts.path if parts.path.endswith("/") else parts.path.rsplit("/", 1)[0] + "/"
    base = f"{parts.scheme}://{parts.netloc}{folder or '/'}"
    files, folders = [], []
    for href in dict.fromkeys(_HREF.findall(page)):
        target = urljoin(base, html.unescape(href))
        if not target.startswith(base) or target == base:
            continue
        rest = target[len(base) :]
        if rest.endswith("/") and rest.count("/") == 1:
            folders.append(target)
        elif "/" not in rest:
            ext = PurePosixPath(unquote(rest)).suffix.lower().lstrip(".")
            if ext in DATA_EXTENSIONS:
                files.append(target)
    if not files and not folders:
        return None
    newest: dict[str, str] = {}
    for f in newest_first(files):
        newest.setdefault(kind(PurePosixPath(unquote(f)).name), f)
    order = sorted(newest.values(), key=lambda u: _rank(u))
    return Listing(
        files=order[:MAX_FILE_GROUPS], folders=newest_first(folders), total_files=len(files)
    )


def _rank(url: str) -> tuple[int, str]:
    ext = PurePosixPath(urlsplit(url).path).suffix.lower().lstrip(".")
    prefer = ["csv", "xlsx", "xls", "json", "tsv", "txt", "ods", "gz", "zip"]
    return (prefer.index(ext) if ext in prefer else len(prefer), url)


def export_pending(path: Path) -> bool:
    """ArcGIS Hub's 'Up to date download file is being generated' answer."""
    if path.stat().st_size > 4096:
        return False
    try:
        body = json.loads(read_text(path))
    except ValueError:
        return False
    return isinstance(body, dict) and str(body.get("status", "")).lower() == "pending"
