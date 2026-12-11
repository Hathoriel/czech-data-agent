"""Domain types. See GLOSSARY.md for the vocabulary."""

from __future__ import annotations

from typing import Literal
from urllib.parse import quote

from pydantic import BaseModel, Field, computed_field

from .access import Access, best, classify

EU_FILE_TYPE = "http://publications.europa.eu/resource/authority/file-type/"
EU_DATA_THEME = "http://publications.europa.eu/resource/authority/data-theme/"
EU_FREQUENCY = "http://publications.europa.eu/resource/authority/frequency/"

THEME_LABELS_CS: dict[str, str] = {
    "AGRI": "Zemědělství, rybářství, lesnictví a potraviny",
    "ECON": "Hospodářství a finance",
    "EDUC": "Vzdělávání, kultura a sport",
    "ENER": "Energie",
    "ENVI": "Životní prostředí",
    "GOVE": "Vláda a veřejný sektor",
    "HEAL": "Zdraví",
    "INTR": "Mezinárodní otázky",
    "JUST": "Spravedlnost, právní systém a veřejná bezpečnost",
    "OP_DATPRO": "Předběžné údaje",
    "REGI": "Regiony a města",
    "SOCI": "Obyvatelstvo a společnost",
    "TECH": "Věda a technika",
    "TRAN": "Doprava",
}


def short_code(iri: str, prefix: str) -> str:
    """`http://.../file-type/CSV` -> `CSV`; IRIs from other vocabularies are returned whole."""
    return iri.removeprefix(prefix) if iri.startswith(prefix) else iri


class Publisher(BaseModel):
    iri: str
    name: str

    @property
    def ico(self) -> str | None:
        """The authority's IČO: its id in the register of public authorities (OVM) is the IČO,
        which business registers (ARES) and Hlídač státu also use."""
        last = self.iri.rstrip("/").rsplit("/", 1)[-1]
        return (
            last
            if "orgán-veřejné-moci/" in self.iri and len(last) == 8 and last.isdigit()
            else None
        )


class Distribution(BaseModel):
    iri: str
    title: str | None = None
    format: str | None = Field(None, description="EU file-type code, e.g. CSV, JSON, ZIP")
    media_type: str | None = None
    download_url: str | None = None
    access_url: str | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def access(self) -> Access:
        """What this Distribution can be used for; see access.py."""
        return classify(self.format, self.media_type, self.download_url, self.access_url)

    @property
    def url(self) -> str | None:
        """Where to fetch the data: the download URL, else the access URL."""
        return self.download_url or self.access_url


class Dataset(BaseModel):
    """A Dataset from the Catalog. A Dataset Series is a Dataset with `member_count > 0`."""

    iri: str
    title: str
    description: str = ""
    keywords: list[str] = []
    publisher: Publisher | None = None
    themes: list[str] = Field([], description="EU data-theme codes, e.g. TRAN")
    periodicity: str | None = Field(None, description="EU frequency code, e.g. ANNUAL")
    temporal_start: str | None = None
    temporal_end: str | None = None
    distributions: list[Distribution] = []
    series_iri: str | None = Field(None, description="Set when this Dataset is a Series Member")
    member_count: int = 0

    @property
    def is_series(self) -> bool:
        return self.member_count > 0

    @property
    def is_series_member(self) -> bool:
        return self.series_iri is not None

    @property
    def formats(self) -> list[str]:
        return sorted({d.format for d in self.distributions if d.format})

    @property
    def access(self) -> Access:
        """The most useful Data Access among this Dataset's Distributions."""
        return best(d.access for d in self.distributions)

    @property
    def catalog_url(self) -> str:
        """Human-facing page of this Dataset on data.gov.cz."""
        return "https://data.gov.cz/datová-sada?iri=" + quote(self.iri, safe="")

    @property
    def theme_labels(self) -> list[str]:
        return [THEME_LABELS_CS.get(t, t) for t in self.themes]


class SearchEntry(BaseModel):
    """What search returns: one standalone Dataset, one Dataset Series or one Dataset Family."""

    id: str = Field(description="Dataset IRI, series IRI, or 'family:…' for a Dataset Family")
    kind: Literal["dataset", "series", "family"]
    title: str
    description: str = ""
    keywords: list[str] = []
    publisher: Publisher | None = None
    themes: list[str] = []
    formats: list[str] = []
    access: Access = Field("unknown", description="Best Data Access among its Datasets")
    periodicity: str | None = None
    temporal_start: str | None = None
    temporal_end: str | None = None
    members: list[str] = Field([], description="Member Dataset IRIs of a series or family")
    variants: list[str] = Field([], description="What tells family members apart, e.g. places")
    catalog_url: str

    @property
    def theme_labels(self) -> list[str]:
        return [THEME_LABELS_CS.get(t, t) for t in self.themes]
