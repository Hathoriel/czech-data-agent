"""Catalog Snapshot: download the daily dump, extract Datasets, store and load them."""

from __future__ import annotations

import gzip
import html
import logging
from collections import Counter, defaultdict
from collections.abc import Iterable
from pathlib import Path

import httpx
import pyoxigraph as ox

from .models import (
    EU_DATA_THEME,
    EU_FILE_TYPE,
    EU_FREQUENCY,
    Dataset,
    Distribution,
    Publisher,
    short_code,
)

log = logging.getLogger(__name__)

DUMP_URL = "https://data.gov.cz/soubor/nkod.trig"

PREFIXES = """
PREFIX dcat: <http://www.w3.org/ns/dcat#>
PREFIX dct:  <http://purl.org/dc/terms/>
PREFIX foaf: <http://xmlns.com/foaf/0.1/>
"""


def published_at(url: str = DUMP_URL) -> str | None:
    """When the Catalog last published its dump (HTTP Last-Modified), without downloading it."""
    r = httpx.head(url, follow_redirects=True, timeout=30)
    r.raise_for_status()
    return r.headers.get("last-modified")


def download_dump(dest: Path, url: str = DUMP_URL) -> str | None:
    """Stream the Catalog dump to `dest` (written atomically); returns its Last-Modified."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    with httpx.stream("GET", url, follow_redirects=True, timeout=120) as r:
        r.raise_for_status()
        with tmp.open("wb") as f:
            for chunk in r.iter_bytes(1 << 20):
                f.write(chunk)
        last_modified = r.headers.get("last-modified")
    tmp.replace(dest)
    return last_modified


def load_store(dump: Path) -> ox.Store:
    store = ox.Store()
    store.bulk_load(path=str(dump), format=ox.RdfFormat.TRIG)
    return store


def _rows(store: ox.Store, where: str, vars_: str = "?s ?o") -> Iterable[tuple]:
    query = f"{PREFIXES} SELECT {vars_} WHERE {{ {where} }}"
    for sol in store.query(query, use_default_graph_as_union=True):
        yield tuple(sol)


def _pick_text(literals: list[ox.Literal]) -> str | None:
    """Prefer Czech, then untagged, then anything."""
    if not literals:
        return None
    for want in ("cs", None):
        for lit in literals:
            if lit.language == want:
                return html.unescape(lit.value).strip()
    return html.unescape(literals[0].value).strip()


def _by_subject(store: ox.Store, where: str) -> dict[str, list]:
    out: dict[str, list] = defaultdict(list)
    for s, o in _rows(store, where):
        out[s.value].append(o)
    return out


def extract_datasets(store: ox.Store) -> list[Dataset]:
    """Turn the RDF Catalog into Dataset models (series and members included)."""
    is_dataset = "?s a dcat:Dataset ."
    titles = _by_subject(store, f"{is_dataset} ?s dct:title ?o")
    descriptions = _by_subject(store, f"{is_dataset} ?s dct:description ?o")
    keywords = _by_subject(store, f"{is_dataset} ?s dcat:keyword ?o")
    publishers = _by_subject(store, f"{is_dataset} ?s dct:publisher ?o")
    themes = _by_subject(store, f"{is_dataset} ?s dcat:theme ?o")
    periodicity = _by_subject(store, f"{is_dataset} ?s dct:accrualPeriodicity ?o")
    in_series = _by_subject(store, f"{is_dataset} ?s dcat:inSeries ?o")
    dist_links = _by_subject(store, f"{is_dataset} ?s dcat:distribution ?o")
    t_start = _by_subject(store, f"{is_dataset} ?s dct:temporal ?t . ?t dcat:startDate ?o")
    t_end = _by_subject(store, f"{is_dataset} ?s dct:temporal ?t . ?t dcat:endDate ?o")

    publisher_names = {
        iri: _pick_text(names) or iri
        for iri, names in _by_subject(store, "?s foaf:name ?o").items()
    }
    distributions = _extract_distributions(store)
    member_count = Counter(series[0].value for series in in_series.values())

    datasets: list[Dataset] = []
    for iri, title_lits in titles.items():
        pub = publishers.get(iri)
        pub_iri = pub[0].value if pub else None
        cs_keywords = [k.value.strip() for k in keywords.get(iri, []) if k.language in ("cs", None)]
        datasets.append(
            Dataset(
                iri=iri,
                title=_pick_text(title_lits) or iri,
                description=_pick_text(descriptions.get(iri, [])) or "",
                keywords=sorted(set(cs_keywords)),
                publisher=Publisher(iri=pub_iri, name=publisher_names.get(pub_iri, pub_iri))
                if pub_iri
                else None,
                themes=sorted(
                    {
                        short_code(t.value, EU_DATA_THEME)
                        for t in themes.get(iri, [])
                        if t.value.startswith(EU_DATA_THEME)
                    }
                ),
                periodicity=short_code(periodicity[iri][0].value, EU_FREQUENCY)
                if iri in periodicity
                else None,
                temporal_start=min((d.value for d in t_start.get(iri, [])), default=None),
                temporal_end=max((d.value for d in t_end.get(iri, [])), default=None),
                distributions=[
                    distributions[d.value]
                    for d in dist_links.get(iri, [])
                    if d.value in distributions
                ],
                series_iri=in_series[iri][0].value if iri in in_series else None,
                member_count=member_count.get(iri, 0),
            )
        )
    return datasets


def _extract_distributions(store: ox.Store) -> dict[str, Distribution]:
    is_dist = "?s a dcat:Distribution ."
    titles = _by_subject(store, f"{is_dist} ?s dct:title ?o")
    formats = _by_subject(store, f"{is_dist} ?s dct:format ?o")
    media = _by_subject(store, f"{is_dist} ?s dcat:mediaType ?o")
    download = _by_subject(store, f"{is_dist} ?s dcat:downloadURL ?o")
    access = _by_subject(store, f"{is_dist} ?s dcat:accessURL ?o")
    iris = {s.value for (s,) in _rows(store, is_dist, "?s")}

    def first(d: dict[str, list], iri: str) -> str | None:
        return d[iri][0].value if iri in d else None

    return {
        iri: Distribution(
            iri=iri,
            title=_pick_text(titles.get(iri, [])),
            format=short_code(f, EU_FILE_TYPE) if (f := first(formats, iri)) else None,
            media_type=first(media, iri),
            download_url=first(download, iri),
            access_url=first(access, iri),
        )
        for iri in iris
    }


def save_snapshot(datasets: Iterable[Dataset], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as f:
        for d in datasets:
            f.write(d.model_dump_json(exclude_defaults=True) + "\n")


def load_snapshot(path: Path) -> dict[str, Dataset]:
    with gzip.open(path, "rt", encoding="utf-8") as f:
        datasets = (Dataset.model_validate_json(line) for line in f)
        return {d.iri: d for d in datasets}
