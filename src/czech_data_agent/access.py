"""Data Access: what a Distribution or Dataset can be used for (see GLOSSARY.md).

Classified from the declared format, the media type and the download URL's extension, because
publishers often leave the format empty. The order of `ACCESS_RANK` is also how useful each
kind is for answering a question: a Dataset takes the best kind among its Distributions.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Literal
from urllib.parse import urlsplit

Access = Literal["table", "archive", "geo", "xml", "linked_data", "api", "document", "unknown"]

ACCESS_RANK: tuple[Access, ...] = (
    "table",
    "archive",
    "geo",
    "xml",
    "linked_data",
    "api",
    "document",
    "unknown",
)

ACCESS_LABELS_CS: dict[Access, str] = {
    "table": "tabulka (CSV, Excel, JSON): jde dotazovat přes query_data",
    "archive": "archiv (ZIP, GZ) neznámého obsahu: preview_data ukáže, jestli je uvnitř tabulka",
    "geo": "mapová data: SHP, GeoJSON, KML, GML a GPKG načte query_data jako tabulku prvků "
    "s atributy, typem geometrie, středem (lon/lat), plochou a délkou; DXF a rastry ne",
    "xml": "XML: query_data převede opakující se záznamy na tabulku (sloupce = podprvky a "
    "atributy, i nadřazených prvků)",
    "linked_data": "propojená data (RDF, JSON-LD)",
    "api": "API nebo webová aplikace, soubor ke stažení není",
    "document": "dokument nebo web (HTML, PDF, obrázek)",
    "unknown": "formát neuveden",
}

# Kinds that query_data may be able to load: tables, archives, vector map data (as a table of
# features) and XML with repeating records. A source that turns out unreadable gets a failed
# Data Profile, which queryable_only then leaves out.
QUERYABLE: frozenset[Access] = frozenset({"table", "archive", "geo", "xml"})

_BY_FORMAT: dict[str, Access] = {
    **dict.fromkeys(["CSV", "TSV", "TXT", "XLSX", "XLS", "ODS", "JSON"], "table"),
    **dict.fromkeys(["ZIP", "GZIP", "GZ", "GTFS"], "archive"),
    **dict.fromkeys(
        [
            "GEOJSON",
            "SHP",
            "KML",
            "KMZ",
            "GPKG",
            "GDB",
            "GML",
            "DXF",
            "DWG",
            "DGN",
            "TIFF",
            "TIF",
            "JPEG2000",
            "GMZ",
            "TAB_RSTR",
        ],
        "geo",
    ),
    **dict.fromkeys(["XML", "ATOM", "RSS", "XSD"], "xml"),
    **dict.fromkeys(
        [
            "JSON_LD",
            "JSONLD",
            "RDF",
            "RDF_TRIG",
            "RDF_TURTLE",
            "RDF_XML",
            "RDF_N_TRIPLES",
            "RDF_N_QUADS",
            "RDFA",
            "HDT",
        ],
        "linked_data",
    ),
    **dict.fromkeys(["HTML", "PDF", "JPG", "JPEG", "PNG", "DOC", "DOCX"], "document"),
}

_BY_EXTENSION: dict[str, Access] = {
    "csv": "table",
    "tsv": "table",
    "xlsx": "table",
    "xls": "table",
    "ods": "table",
    "json": "table",
    "zip": "archive",
    "gz": "archive",
    "geojson": "geo",
    "shp": "geo",
    "kml": "geo",
    "gpkg": "geo",
    "gml": "geo",
    "dxf": "geo",
    "xml": "xml",
    "jsonld": "linked_data",
    "ttl": "linked_data",
    "trig": "linked_data",
    "rdf": "linked_data",
    "nt": "linked_data",
    "nq": "linked_data",
    "html": "document",
    "pdf": "document",
}


def normalize_format(fmt: str | None) -> str | None:
    """`CSV`, `csv`, or an IANA media-type IRI ending in `/csv` → `CSV`."""
    if not fmt:
        return None
    code = fmt.rsplit("/", 1)[-1].upper()
    return {"GEO+JSON": "GEOJSON", "GML+XML": "GML", "GEOPACKAGE+SQLITE3": "GPKG"}.get(code, code)


def extension(url: str | None) -> str | None:
    if not url:
        return None
    name = urlsplit(url).path.rsplit("/", 1)[-1].lower()
    return name.rsplit(".", 1)[-1] if "." in name else None


# Map and feature services answer with service descriptions, not with the data itself...
_SERVICE = re.compile(r"/(FeatureServer|MapServer|ImageServer)(/|$|\?)|[?&]service=(WMS|WFS)", re.I)
# ...except ArcGIS REST feature layers, which query_data pages through as GeoJSON (tables.py).
ARCGIS_REST = re.compile(r"/rest/services/.+/(FeatureServer|MapServer)(/\d+)?/?(\?.*)?$", re.I)
# Plzeň and others list a file to download as an access URL with no extension.
_DOWNLOAD_PAGE = re.compile(r"/download(-file)?/", re.I)


def classify(
    format: str | None, media_type: str | None, download_url: str | None, access_url: str | None
) -> Access:
    url = download_url or access_url or ""
    if ARCGIS_REST.search(url):
        return "geo"
    if _SERVICE.search(url) and not _BY_EXTENSION.get(extension(url) or ""):
        # A file exported from a service (…/FeatureServer/26/shp.zip) is a file, not the API.
        return "api"
    by_format = _BY_FORMAT.get(normalize_format(format) or "")
    if by_format is None:
        by_format = _BY_FORMAT.get(normalize_format(media_type) or "")
    if download_url is None:
        # Only an access URL: an API, a map service or a web page, unless it names a file.
        named = _BY_EXTENSION.get(extension(access_url) or "")
        if (
            named is None
            and by_format in {"table", "archive"}
            and _DOWNLOAD_PAGE.search(access_url or "")
        ):
            named = by_format  # a download link without an extension
        if named == "archive":
            return archive_contents(access_url)
        return named or ("api" if access_url else "unknown")
    kind = by_format or _BY_EXTENSION.get(extension(download_url) or "") or "unknown"
    return archive_contents(download_url) if kind == "archive" else kind


_GEO_HINTS = re.compile(
    r"(^|[^a-z])(shp|shapefile|gml|gdb|filegdb|dxf|kml|geojson|gpkg|jvf)([^a-z]|$)"
)


def archive_contents(url: str | None) -> Access:
    """What an archive most likely holds, from its URL; `archive` when the URL doesn't say.

    `data.csv.gz` → table; `obec_ZPS.jvf.zip` (Czech digital technical map) → geo;
    `…/opendatast96/…` (WIPO ST.96 patent XML) → xml. The rest is only known after download.
    """
    if not url:
        return "archive"
    path = urlsplit(url).path.lower()
    name = path.rsplit("/", 1)[-1]
    parts = name.split(".")
    if len(parts) >= 3 and parts[-1] in {"zip", "gz", "gzip"}:
        inner = _BY_EXTENSION.get(parts[-2])
        if inner in {"table", "geo", "xml"}:
            return inner
    if _GEO_HINTS.search(path) or "/shapefile" in path or "/filegdb" in path:
        return "geo"
    if "st96" in path:
        return "xml"
    return "archive"


def best(kinds: Iterable[Access]) -> Access:
    return min(kinds, key=ACCESS_RANK.index, default="unknown")
