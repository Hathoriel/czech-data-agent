"""ČSÚ DataStat API: a slice of a ČSÚ table (some places, years, indicators) in one request.

ČSÚ's open-data CSVs hold whole tables (OBY02F: 2.2 million rows) that query_data downloads
before it can filter them. DataStat (https://data.csu.gov.cz, CC BY 4.0, no key) cuts the slice
on the server and answers in about a second, so a question about one place needs no download.

    describe(code)  dimensions, their codes and the indicators of a dataset such as OBY02A
    query(code, filters)  rows for the filters: {"UZ01234596C": ["CZ063", "586846"], "CasR": "2024"}

Territory codes are those resolve_place gives: Czechia CZ, regions and districts by NUTS (CZ063,
CZ0632), ORP and municipalities by ČSÚ code (6107, 586846). Only data.csu.gov.cz is called,
through the same client as downloads, with checked parameters and a size limit.
"""

from __future__ import annotations

import csv
import io
import json
import re
import threading
import time
from typing import Any
from urllib.parse import quote, urlencode

import httpx
from pydantic import BaseModel, Field

from .tables import DataError

CATALOG = "https://data.csu.gov.cz/api/katalog/v1"
DATA = "https://data.csu.gov.cz/api/dotaz/v1"
TIMEOUT_S = 40.0
MAX_ANSWER_BYTES = 30 * 2**20
METADATA_TTL_S = 3600.0

CODE = re.compile(r"^[A-Za-z0-9_]{2,40}$")
# A filter's key is a dimension, optionally with an operator; values are codes or * for all.
FILTER_KEY = re.compile(r"^(?P<dim>[A-Za-z0-9_]{1,40})(\.(?P<op>od|do|doUrovne|mimo|poslednich))?$")
FILTER_VALUE = re.compile(r"^[\w\-.*/ ]{1,80}$")
INDICATOR_DIMENSION = "IndicatorType"

# ČSÚ open-data CSV and DataStat catalog URLs carry the dataset code.
_URL_CODE = re.compile(r"data\.csu\.gov\.cz/(?:opendata/sady|api/katalog/v1/sady)/([A-Za-z0-9_]+)")


def code_in_url(url: str | None) -> str | None:
    m = _URL_CODE.search(url or "")
    return m.group(1) if m else None


class Indicator(BaseModel):
    code: str
    name: str
    unit: str | None = None


class Dimension(BaseModel):
    code: str = Field(description="The filter key, e.g. CasR, POHL2, UZ01234596C")
    name: str
    kind: str | None = Field(None, description="VUZEMI: territory, REF_CAS: time, …")
    levels: list[str] = Field([], description="Levels it holds, with item counts")
    totals: list[str] = Field(
        [], description="Items that stand for all others, as 'code = name' (e.g. 0 = Celkem)"
    )


class CsuDataset(BaseModel):
    code: str
    name: str
    description: str | None = None
    version: str | None = None
    indicators: list[Indicator]
    dimensions: list[Dimension]
    required: list[str] = Field(
        [], description="Kinds of dimension that are always in the result (time, territory)"
    )
    how_to_filter: str


class CsuResult(BaseModel):
    dataset: str
    columns: list[str]
    rows: list[list[Any]]
    row_count: int
    truncated: bool
    request: str = Field(description="The DataStat URL that returned these rows")
    citation: str


_cache: dict[str, tuple[float, CsuDataset]] = {}
_cache_lock = threading.Lock()


def _url(url: str, params: dict | None) -> str:
    """DataStat reads lists as literal commas, which httpx would encode as %2C."""
    if not params:
        return url
    return url + "?" + urlencode(params, safe=",*", quote_via=quote)


def _get(client: httpx.Client, url: str, params: dict | None = None) -> tuple[int, bytes]:
    started = time.monotonic()
    body = bytearray()
    try:
        with client.stream("GET", _url(url, params), timeout=httpx.Timeout(TIMEOUT_S)) as r:
            for chunk in r.iter_bytes(1 << 16):
                body += chunk
                if len(body) > MAX_ANSWER_BYTES:
                    raise DataError("the answer is too large: filter by territory, years or "
                                    "indicator")  # fmt: skip
                if time.monotonic() - started > TIMEOUT_S:
                    raise DataError(f"DataStat took longer than {TIMEOUT_S:.0f} s")
            return r.status_code, bytes(body)
    except httpx.HTTPError as e:
        raise DataError(f"DataStat could not be reached: {type(e).__name__}: {e}") from e


def _check_code(code: str) -> str:
    code = code.strip()
    if not CODE.match(code):
        raise DataError(f"{code!r} is not a ČSÚ dataset code such as OBY02A")
    return code


def describe(client: httpx.Client, code: str) -> CsuDataset:
    code = _check_code(code)
    with _cache_lock:
        hit = _cache.get(code)
    if hit and time.monotonic() - hit[0] < METADATA_TTL_S:
        return hit[1]
    status, body = _get(client, f"{CATALOG}/sady/{code}")
    if status == 404:
        raise DataError(f"DataStat has no dataset {code}")
    if status >= 400:
        raise DataError(f"DataStat answered HTTP {status}")
    raw = json.loads(body)
    dims = []
    for d in raw.get("variantyDimenze") or []:
        levels = [
            f"{lv.get('nazevUrovne') or lv.get('kodUrovne')} ({lv.get('pocetPolozek')})"
            for lv in d.get("urovneDimenze") or []
        ]
        totals = [
            f"{x.get('kod')} = {x.get('nazev')}"
            for x in d.get("specialniPolozky") or []
            if x.get("agregacniPolozka")
        ]
        dims.append(
            Dimension(
                code=d["kod"],
                name=d.get("nazev") or d["kod"],
                kind=d.get("typDimenzeKod"),
                levels=levels,
                totals=totals,
            )
        )
    indicators = [
        Indicator(
            code=u["kod"],
            name=u.get("nazev") or u["kod"],
            unit=(u.get("mericiJednotka") or {}).get("symbol"),
        )
        for u in raw.get("ukazatele") or []
    ]
    found = CsuDataset(
        code=code,
        name=raw.get("nazev") or code,
        description=((raw.get("popisy") or {}).get("popis") or "").strip() or None,
        version=raw.get("verze"),
        indicators=indicators,
        dimensions=dims,
        required=(raw.get("pravidlaVyberu") or {}).get("povinneDimenze") or [],
        how_to_filter=(
            "Pass filters to csu_query keyed by a dimension code: a code or a list of codes, "
            "'*' for all; time ranges as '<time dim>.od' / '.do' (e.g. CasR.od = 2015); "
            f"indicators under {INDICATOR_DIMENSION}. Several territory dimensions cover the "
            "same places at different levels: pick the one whose levels fit, or the one with "
            "all levels to mix CZ, a region and a municipality. Territory codes: Czechia CZ, "
            "regions and districts by NUTS (resolve_place codes.nuts / nuts_lau), ORP and "
            "municipalities by ČSÚ code (codes.csu). A required dimension left out is given "
            "as its total or the latest period."
        ),
    )
    with _cache_lock:
        _cache[code] = (time.monotonic(), found)
    return found


def _params(dataset: CsuDataset, filters: dict[str, Any]) -> dict[str, str]:
    known = {d.code for d in dataset.dimensions} | {INDICATOR_DIMENSION}
    params: dict[str, str] = {}
    for key, value in filters.items():
        m = FILTER_KEY.match(str(key))
        if not m or m.group("dim") not in known:
            raise DataError(
                f"{key!r} is not a dimension of {dataset.code}; csu_dataset lists them: "
                + ", ".join(sorted(known))
            )
        values = value if isinstance(value, list) else [value]
        values = [str(v).strip() for v in values]
        if not values or not all(FILTER_VALUE.match(v) for v in values):
            raise DataError(f"filter {key}: give codes as text, e.g. 'CZ063' or ['2023', '2024']")
        params[str(key)] = ",".join(values)
    return params


def _number(text: str) -> Any:
    try:
        f = float(text)
    except ValueError:
        return text
    return int(f) if f.is_integer() and "." not in text.rstrip("0").rstrip(".") else f


def query(
    client: httpx.Client, code: str, filters: dict[str, Any], max_rows: int = 500
) -> CsuResult:
    dataset = describe(client, code)
    params = {"format": "CSV", "kodZvlast": "true", "vynechaniPrazdnychHodnot": "true"}
    params |= _params(dataset, filters)
    url = f"{DATA}/data/sady/{dataset.code}/vlastni"
    status, body = _get(client, url, params)
    text = body.decode("utf-8-sig", errors="replace")
    if status == 400 and "too large" in text:
        rows = re.search(r'"pocetZaznamu"\s*:\s*(\d+)', text)
        n = f" ({rows.group(1)} rows)" if rows else ""
        raise DataError(
            f"the selection is too large for DataStat{n}: filter by territory, years or "
            "indicator, or load the whole table with query_data"
        )
    if status == 404:
        raise DataError(
            "DataStat does not know a filter or a code in it; check the dimension codes with "
            "csu_dataset and the territory codes with resolve_place"
        )
    if status >= 400:
        raise DataError(f"DataStat answered HTTP {status}: {text[:300]}")
    reader = csv.reader(io.StringIO(text))
    columns = next(reader, [])
    keep = [i for i, c in enumerate(columns) if c not in {"POZNAMKA", "POZNAMKA_TEXT", "MJ_TEXT"}]
    rows = []
    truncated = False
    for row in reader:
        if len(rows) == max_rows:
            truncated = True
            break
        rows.append([_number(row[i]) if columns[i] == "Hodnota" else row[i] for i in keep])
    request = _url(url, params)
    return CsuResult(
        dataset=dataset.code,
        columns=[columns[i] for i in keep],
        rows=rows,
        row_count=len(rows),
        truncated=truncated,
        request=request,
        citation=f"Zdroj: ČSÚ, DataStat, {dataset.name} ({dataset.code}), "
        f"https://data.csu.gov.cz/datastat/info/SADA/{dataset.code}",
    )
