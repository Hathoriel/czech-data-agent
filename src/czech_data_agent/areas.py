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
# Statistical data for spatial planning (ÚAP): a hundred figures for every municipality, ORP,
# region and Czechia, from unemployment to municipal budgets and land use.
UAP = CSU + "50c17b8a5cee4d6b9f376e00d3f3c46c"  # REGUAP
ELECTIONS = CSU + "b395b9ea48510326fefb237056201d07"  # VOLPS03, Chamber of Deputies
_ALL = {"Pohlaví": "Celkem"}
_UAP = {"territory": "UZ0245OR26X", "period": "CasR"}
_VOTE = {"territory": "Uz0234569C", "period": "CASVOLPS"}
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
    Indicator("unemployment_share", "Podíl nezaměstnaných osob k 31. 12.", "%", UAP,
              "96.1  Podíl nezaměstnaných osob k 31. 12. (%)", **_UAP),
    Indicator("dwellings_completed", "Dokončené byty", "bytů", UAP,
              "99.1 Dokončené byty celkem", **_UAP),
    Indicator("budget_revenue", "Příjmy rozpočtů obcí", "tis. Kč", UAP,
              "94.1  Příjmy rozpočtů obcí celkem (tis. Kč)", **_UAP),
    Indicator("budget_expenditure", "Výdaje rozpočtů obcí", "tis. Kč", UAP,
              "94.6  Výdaje rozpočtů obcí celkem (tis. Kč)", **_UAP),
    Indicator("accommodation_beds", "Lůžka v hromadných ubytovacích zařízeních", "lůžek", UAP,
              "103.2 Počet lůžek v HUZ celkem (k 31. 12.)", **_UAP),
    Indicator("forest_share", "Podíl lesních pozemků z výměry", "%", UAP,
              "108.8  Podíl lesních pozemků z celkové výměry (%)", **_UAP),
    Indicator("built_up_share", "Podíl zastavěných ploch z výměry", "%", UAP,
              "108.10  Podíl zastavěných ploch a nádvoří z celkové výměry (%)", **_UAP),
    Indicator("ecological_stability", "Koeficient ekologické stability", "", UAP,
              "113.20  Koeficient ekologické stability (k 31. 12.)", **_UAP),
    Indicator("turnout_chamber", "Volební účast ve volbách do Poslanecké sněmovny", "%",
              ELECTIONS, "Volební účast (%)", **_VOTE),
]  # fmt: skip

# Figures computed from two others for the same territory and year, so that places of any
# size compare: (key, label, unit, numerator, denominator, factor).
DERIVED = [
    ("budget_revenue_per_capita", "Příjmy rozpočtů obcí na obyvatele", "Kč",
     "budget_revenue", "population", 1000),
    ("budget_expenditure_per_capita", "Výdaje rozpočtů obcí na obyvatele", "Kč",
     "budget_expenditure", "population", 1000),
    ("dwellings_per_1000", "Dokončené byty na 1 000 obyvatel", "‰",
     "dwellings_completed", "population", 1000),
]  # fmt: skip


def _derive(data: dict) -> None:
    """Add DERIVED figures to every territory that has both parts for a year."""
    by_key = {i["key"]: i for i in data["indicators"]}
    for key, label, unit, num, den, factor in DERIVED:
        if num not in by_key or den not in by_key:
            continue
        for figures in data["values"].values():
            denominators = dict(map(tuple, figures.get(den, [])))
            points = [
                [p, round(v * factor / denominators[p], 2)]
                for p, v in figures.get(num, [])
                if denominators.get(p)
            ]
            if points:
                figures[key] = points
        source = f"{by_key[num]['source']}; {by_key[den]['source']}"
        data["indicators"].append({"key": key, "label": label, "unit": unit, "source": source})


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
    five_years_earlier: float | None = Field(
        None, description="The value in earlier_period, for the trend"
    )
    earlier_period: int | None = Field(
        None, description="Five years before period, or the previous election for elections"
    )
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
    note: str | None = Field(
        None, description="Read this first: e.g. the name belongs to several municipalities"
    )
    other_matches: list[str] = Field(
        [],
        description="Other places the name could mean, with their district, code and "
        "population; ask for one by code or as 'Name, okres District'",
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
    data = {"indicators": indicators, "values": dict(values)}
    _derive(data)
    return data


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


def _earlier(points: list, period: int | None) -> int | None:
    """The period to compare with: five years before, or for a series that is not yearly
    (elections every four years) the latest one at least four years before."""
    if period is None:
        return None
    if _at(points, period - 5) is not None or not points:
        return period - 5
    return max((p for p, _ in points if p <= period - 4), default=period - 5)


def _population(data: dict, place: Place) -> float | None:
    points = data["values"].get(datastat_code(place), {}).get("population") or []
    return points[-1][1] if points else None


def _describe(data: dict, place: Place) -> str:
    where = place.within.get("okres") or place.within.get("kraj")
    parts = [place.level] + ([f"okres {where}"] if where and place.level == "obec" else [])
    parts.append(f"kód {place.codes.get('csu')}")
    if (pop := _population(data, place)) is not None:
        parts.append(f"{pop:,.0f} obyvatel".replace(",", " "))
    return f"{place.name} ({', '.join(parts)})"


def report(data: dict, places: Places, name: str, level=None) -> AreaReport | None:
    found = places.resolve(name, level, limit=6)
    if not found:
        return None
    # "Humpolec" is a town and an ORP; people mean the town unless they say otherwise.
    same_name = [p for p in found if p.name == found[0].name]
    place = next((p for p in same_name if p.level == "obec"), found[0]) if not level else found[0]
    note = None
    namesakes = places.namesakes(place)
    qualified = "," in name or "(" in name or name.strip().isdigit()
    if namesakes and not qualified:
        # Several municipalities share the name: take the largest, and say so loudly.
        candidates = [place, *namesakes]
        place = max(candidates, key=lambda p: _population(data, p) or 0)
        note = (
            f"{len(candidates)} places are called {place.name}; this report is for "
            f"{_describe(data, place)}, the largest. If another was meant, ask again with its "
            f"code or as '{place.name}, okres …': see other_matches."
        )
        found = [p for p in candidates if p is not place] + [
            p for p in found if p not in candidates
        ]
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
        earlier = _earlier(points, period)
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
                earlier_period=earlier if _at(points, earlier) is not None else None,
                region=_at(reg_points, period),
                country=_at(country_points, period),
                region_five_years_earlier=_at(reg_points, earlier),
                country_five_years_earlier=_at(country_points, earlier),
                area=area,
                source=ind["source"],
            )
        )
    others = [_describe(data, p) for p in found if p is not place]
    return AreaReport(place=place, figures=figures, note=note, other_matches=others)
