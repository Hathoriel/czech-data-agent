"""Places: Czech municipalities, ORP, districts and regions with every code datasets use for them.

Tables rarely name a place the way people do: ČSÚ tables filter on `uzemi_kod` with a code
from one of its code lists, others use NUTS/LAU codes ("CZ064") or RÚIAN codes. resolve_place
turns "Humpolec" or "okres Blansko" into those codes.

Built from ČSÚ's "Struktura území České republiky" (one row per municipality with its ORP,
district and region), which is itself in the Catalog, so it is fetched like any distribution and
cached as `places.json`.
"""

from __future__ import annotations

import difflib
import json
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from .lexical import strip_diacritics

STRUCTURE_DATASET = (
    "https://data.gov.cz/zdroj/datové-sady/00025593/271b0fb7c2abb7f44e12ad57617821b2"
)
Level = Literal["obec", "orp", "okres", "kraj"]
LEVELS: tuple[Level, ...] = ("obec", "orp", "okres", "kraj")

# Place level → {code name: column in the structure table}
CODES: dict[Level, dict[str, str]] = {
    "obec": {"csu": "obec_kod", "ruian": "obec_kod"},
    "orp": {"csu": "orp_csu_cis65_kod", "ruian": "orp_ruian_kod"},
    "okres": {
        "csu": "okres_csu_cis101_lau_kod",
        "nuts_lau": "okres_csu_cis109_nuts_kod",
        "ruian": "okres_ruian_kod",
    },
    "kraj": {
        "csu": "kraj_csu_cis100_kod",
        "nuts": "kraj_csu_cis108_nuts_kod",
        "ruian": "kraj_ruian_vusc_kod",
        "abbreviation": "kraj_zkratka",
    },
}
CSU_CODE_LIST = {"obec": 43, "orp": 65, "okres": 101, "kraj": 100}
COLUMNS = sorted({c for codes in CODES.values() for c in codes.values()}) + [
    "obec_text",
    "obec_typ",
    "orp_text",
    "okres_text",
    "kraj_text",
    "platnost_datum",
]


class Place(BaseModel):
    level: Level
    name: str
    codes: dict[str, str | int] = Field(
        description="csu: the code in ČSÚ tables (uzemi_kod), from code list csu_code_list; "
        "nuts / nuts_lau: EU codes such as CZ064; ruian: the RÚIAN code"
    )
    csu_code_list: int
    within: dict[str, str] = Field({}, description="The ORP, district and region it lies in")
    municipalities: int | None = Field(None, description="How many municipalities it has")
    kind: str | None = Field(None, description="For a municipality: obec, město, městys…")


def fold(text: str) -> str:
    return re.sub(r"\s+", " ", strip_diacritics(text).casefold()).strip()


_LEVEL_WORDS = {
    "obec": "obec",
    "mesto": "obec",
    "orp": "orp",
    "so orp": "orp",
    "okres": "okres",
    "kraj": "kraj",
}


_IRREGULAR = {"praze": "praha", "plzni": "plzen", "ostrave": "ostrava", "olomouci": "olomouc"}


_QUALIFIER = re.compile(r"^(?P<name>[^,(]+?)\s*(?:,\s*(?P<a>.+?)|\((?P<b>[^)]+)\))\s*$")


def _split_qualifier(query: str) -> tuple[str, str | None]:
    m = _QUALIFIER.match(query.strip())
    if not m:
        return query, None
    qualifier = fold(m.group("a") or m.group("b"))
    qualifier = re.sub(r"^(okres|kraj|so orp|orp|obec)\s+", "", qualifier).strip()
    return m.group("name"), qualifier or None


def _lies_in(place: Place, qualifier: str) -> bool:
    areas = [fold(v) for v in place.within.values()]
    return any(qualifier == a or qualifier in a for a in areas)


class Places:
    def __init__(self, rows: list[dict], valid_from: str | None = None) -> None:
        self.valid_from = valid_from
        self.places: list[Place] = []
        groups: dict[tuple[Level, str], list[dict]] = {}
        for row in rows:
            for level in LEVELS:
                groups.setdefault((level, str(row[CODES[level]["csu"]])), []).append(row)
        for (level, _), members in groups.items():
            row = members[0]
            within = {
                up: row[f"{up}_text"] for up in LEVELS[LEVELS.index(level) + 1 :] if up != "orp"
            }
            if level == "obec":
                within = {"orp": row["orp_text"], **within}
            self.places.append(
                Place(
                    level=level,
                    name=row[f"{level}_text"],
                    codes={k: row[col] for k, col in CODES[level].items() if row.get(col)},
                    csu_code_list=CSU_CODE_LIST[level],
                    within=within,
                    municipalities=len(members) if level != "obec" else None,
                    kind=row.get("obec_typ") if level == "obec" else None,
                )
            )
        self._names = [self._keys(p) for p in self.places]

    @staticmethod
    def _keys(p: Place) -> list[str]:
        keys = [fold(p.name)]
        if p.level == "kraj":
            short = fold(re.sub(r"(?i)\bkraj\b", "", p.name))
            keys += [short, fold(str(p.codes.get("abbreviation", "")))]
        return [k for k in keys if k]

    def resolve(self, query: str, level: Level | None = None, limit: int = 10) -> list[Place]:
        """Places matching a name, best first. A qualifier after a comma or in brackets
        narrows namesakes down by the district, ORP or region they lie in: "Všechovice, okres
        Brno-venkov", "Všechovice (Přerov)"."""
        name, qualifier = _split_qualifier(query)
        found = self._resolve(name, level, limit if not qualifier else 10_000)
        if qualifier:
            narrowed = [p for p in found if _lies_in(p, qualifier)]
            found = narrowed or found
        return found[:limit]

    def namesakes(self, place: Place) -> list[Place]:
        """Other places of the same level with the same name (there are 15 Lhotas)."""
        key = fold(place.name)
        return [
            p
            for p in self.places
            if p.level == place.level and fold(p.name) == key and p.codes != place.codes
        ]

    def _resolve(self, query: str, level: Level | None, limit: int) -> list[Place]:
        q = fold(query)
        for word, lvl in sorted(_LEVEL_WORDS.items(), key=lambda w: -len(w[0])):
            if q.startswith(word + " ") and level is None:
                q, level = q[len(word) + 1 :], lvl
                break
        if not q:
            return []
        if q.isdigit():
            return [p for p in self.places if str(p.codes.get("csu")) == q][:limit]
        scored = []
        for place, keys in zip(self.places, self._names, strict=True):
            if level and place.level != level:
                continue
            score = max(3 if k == q else 2 if k.startswith(q) else 1 if q in k else 0 for k in keys)
            if score:
                scored.append((score, place))
        if not any(score == 3 for score, _ in scored):
            # Inflected or misspelled ("v Brně", "Humpolci"): close spellings rank just
            # below exact names and above names that merely contain the query.
            q = _IRREGULAR.get(q, q)
            names = {
                k
                for p, keys in zip(self.places, self._names, strict=True)
                if not level or p.level == level
                for k in keys
            }
            close = set(difflib.get_close_matches(q, names, n=5, cutoff=0.75))
            seen = {id(p) for _, p in scored}
            scored += [
                (3 if q in keys else 2.5, p)
                for p, keys in zip(self.places, self._names, strict=True)
                if (not level or p.level == level) and close & set(keys) and id(p) not in seen
            ]
        scored.sort(key=lambda s: (-s[0], -(s[1].municipalities or 1), s[1].name))
        return [p for _, p in scored[:limit]]

    def save(self, path: Path) -> None:
        tmp = path.with_name(path.name + ".tmp")  # readers never see half a file
        tmp.write_text(
            json.dumps(
                {"valid_from": self.valid_from, "places": [p.model_dump() for p in self.places]},
                ensure_ascii=False,
            )
        )
        tmp.replace(path)

    @classmethod
    def load(cls, path: Path) -> Places:
        raw = json.loads(path.read_text())
        obj = cls([], raw.get("valid_from"))
        obj.places = [Place(**p) for p in raw["places"]]
        obj._names = [cls._keys(p) for p in obj.places]
        return obj
