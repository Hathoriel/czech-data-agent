"""Area Reports: a place's key figures in one call, next to its region and the country.

The figures come from ČSÚ tables in the Catalog that cover every territorial level down to
municipalities. `czech-data-agent areas` extracts them once for every place into `areas.json.gz`,
so a report needs no download. Each figure carries the citation of the table it came from.

Current ČSÚ tables code regions and districts by NUTS and ORP and municipalities by ČSÚ codes;
`datastat_code` picks the right one for a Place.
"""

from __future__ import annotations

import gzip
import json
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from .places import Place, Places

if TYPE_CHECKING:
    from .service import CatalogService

log = logging.getLogger(__name__)

CSU = "https://data.gov.cz/zdroj/datové-sady/00025593/"
YEARS_KEPT = 11
COUNTRY = "CZ"


@dataclass(frozen=True)
class Indicator:
    key: str
    label: str
    unit: str
    dataset: str
    ukazatel: str
    filters: dict[str, str] = field(default_factory=dict)
    territory: str = "UZ01234596C"
    period: str = "Roky"


POPULATION = CSU + "e02fb96cf1679743edaec5a4032483f9"  # Počet obyvatel podle pohlaví
AGE = CSU + "f9640d4db4752ab6ba2a2b5162463701"  # Ukazatele věkového složení
# Births, deaths and migration: published down to ORP, not for municipalities.
MOVEMENT = CSU + "4ebde38bb3a7b3412b5c920fb64434f8"  # Základní údaje o stavu a pohybu obyvatel
_ALL = {"Pohlaví": "Celkem"}
_AGE = {"territory": "UZ012345C", "period": "Rok"}
_MOVE = {"territory": "UZ01234B"}

INDICATORS = [
    Indicator("population", "Počet obyvatel k 31. 12.", "osob", POPULATION,
              "Počet obyvatel k 31. 12. (koncový stav)", _ALL),
    Indicator("average_age", "Průměrný věk", "let", AGE, "Průměrný věk", _ALL, **_AGE),
    Indicator("ageing_index", "Index stáří (65+ na 100 dětí 0–14)", "", AGE, "Index stáří",
              _ALL, **_AGE),
    Indicator("share_0_14", "Podíl dětí 0–14 let", "%", AGE,
              "Podíl obyvatel ve věku 0 - 14 let (%)", _ALL, **_AGE),
    Indicator("share_65_plus", "Podíl obyvatel 65+ let", "%", AGE,
              "Podíl obyvatel ve věku 65 a více let (%)", _ALL, **_AGE),
    Indicator("births_per_1000", "Živě narození na 1 000 obyvatel", "‰", MOVEMENT,
              "Živě narození na 1 000 obyvatel", _ALL, **_MOVE),
    Indicator("deaths_per_1000", "Zemřelí na 1 000 obyvatel", "‰", MOVEMENT,
              "Zemřelí na 1 000 obyvatel", _ALL, **_MOVE),
    Indicator("natural_change_per_1000", "Přirozený přírůstek na 1 000 obyvatel", "‰",
              MOVEMENT, "Přirozený přírůstek/úbytek na 1 000 obyvatel", _ALL, **_MOVE),
    Indicator("migration_per_1000", "Saldo stěhování na 1 000 obyvatel", "‰", MOVEMENT,
              "Přírůstek/úbytek stěhováním na 1 000 obyvatel", _ALL, **_MOVE),
]  # fmt: skip


def datastat_code(place: Place) -> str:
    """The code current ČSÚ tables use for this place."""
    if place.level == "kraj":
        return str(place.codes["nuts"])
    if place.level == "okres":
        return str(place.codes["nuts_lau"])
    return str(place.codes["csu"])


class Figure(BaseModel):
    indicator: str
    label: str
    unit: str
    value: float | None
    period: int | None
    five_years_earlier: float | None = Field(None, description="Value 5 periods before")
    region: float | None = Field(None, description="Same figure for the region (kraj)")
    country: float | None = Field(None, description="Same figure for Czechia")
    region_five_years_earlier: float | None = Field(
        None, description="The region's figure 5 periods before"
    )
    country_five_years_earlier: float | None = Field(
        None, description="Czechia's figure 5 periods before"
    )
    area: str | None = Field(
        None, description="Set when the figure is for a larger area than the place (its ORP)"
    )
    source: str


class AreaReport(BaseModel):
    place: Place
    figures: list[Figure]
    other_matches: list[str] = Field(
        [], description="Other places the name could mean; ask for one by level or code"
    )


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def build(svc: CatalogService) -> dict:
    """Extract every indicator for every territory from the Catalog's ČSÚ tables."""
    values: dict[str, dict[str, list]] = defaultdict(dict)
    indicators = []
    by_dataset: dict[str, list[Indicator]] = defaultdict(list)
    for ind in INDICATORS:
        by_dataset[ind.dataset].append(ind)
    for dataset, inds in by_dataset.items():
        detail = svc.get(dataset)
        dists = getattr(detail, "distributions", None) or []  # gone, or now a series
        url = next((d.url for d in dists if d.access == "table"), None)
        if url is None:
            log.warning("area figures: %s has no table in the catalog any more", dataset)
            continue
        first = inds[0]
        period, territory = _ident(first.period), _ident(first.territory)
        cases = []
        for ind in inds:
            conds = [f"Ukazatel = {_sql_literal(ind.ukazatel)}"] + [
                f"{_ident(c)} = {_sql_literal(v)}" for c, v in ind.filters.items()
            ]
            cases.append(f"WHEN {' AND '.join(conds)} THEN {_sql_literal(ind.key)}")
        key = f"CASE {' '.join(cases)} END"
        sql = (
            f"SELECT * FROM (SELECT {key} AS k, CAST({territory} AS VARCHAR) AS t, "
            f"CAST({period} AS INTEGER) AS p, Hodnota AS v FROM data) "
            f"WHERE k IS NOT NULL AND v IS NOT NULL "
            f"AND p > (SELECT max(CAST({period} AS INTEGER)) FROM data) - {YEARS_KEPT}"
        )
        result = svc.query(url, sql, max_rows=10_000_000)
        series: dict[tuple[str, str], list] = defaultdict(list)
        for k, t, p, v in result.rows:
            try:
                series[(t, k)].append([p, round(float(v), 2)])
            except (TypeError, ValueError):
                continue  # a footnote or "x" where a number should be
        for (t, k), points in series.items():
            values[t][k] = sorted(points)
        citation = result.source.citation if result.source else dataset
        for ind in inds:
            indicators.append(
                {"key": ind.key, "label": ind.label, "unit": ind.unit, "source": citation}
            )
    return {"indicators": indicators, "values": dict(values)}


def save(data: dict, path: Path) -> None:
    tmp = path.with_name(path.name + ".tmp")  # readers never see half a file
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    tmp.replace(path)


def load(path: Path) -> dict:
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def _at(points: list, period: int | None) -> float | None:
    return next((v for p, v in points if p == period), None)


def report(data: dict, places: Places, name: str, level=None) -> AreaReport | None:
    found = places.resolve(name, level, limit=6)
    if not found:
        return None
    # "Humpolec" is a town and an ORP; people mean the town unless they say otherwise.
    same_name = [p for p in found if p.name == found[0].name]
    place = next((p for p in same_name if p.level == "obec"), found[0]) if not level else found[0]
    region = next(
        (p for p in places.places if p.level == "kraj" and p.name == place.within.get("kraj")),
        None,
    )
    orp = next(
        (p for p in places.places if p.level == "orp" and p.name == place.within.get("orp")),
        None,
    )
    values = data["values"]
    own = values.get(datastat_code(place), {})
    orp_values = values.get(datastat_code(orp), {}) if orp else {}
    reg = values.get(datastat_code(region), {}) if region and place.level != "kraj" else {}
    country = values.get(COUNTRY, {})
    figures = []
    for ind in data["indicators"]:
        points, area = own.get(ind["key"], []), None
        if not points and orp_values.get(ind["key"]):
            points, area = orp_values[ind["key"]], f"SO ORP {orp.name}"
        period, value = points[-1] if points else (None, None)
        earlier = period - 5 if period else None
        reg_points = reg.get(ind["key"], [])
        country_points = country.get(ind["key"], [])
        figures.append(
            Figure(
                indicator=ind["key"],
                label=ind["label"],
                unit=ind["unit"],
                value=value,
                period=period,
                five_years_earlier=_at(points, earlier),
                region=_at(reg_points, period),
                country=_at(country_points, period),
                region_five_years_earlier=_at(reg_points, earlier),
                country_five_years_earlier=_at(country_points, earlier),
                area=area,
                source=ind["source"],
            )
        )
    others = [f"{p.name} ({p.level}, {p.codes.get('csu')})" for p in found if p is not place]
    return AreaReport(place=place, figures=figures, other_matches=others)
