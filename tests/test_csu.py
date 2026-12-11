import json

import httpx
import pytest

from czech_data_agent import csu
from czech_data_agent.tables import DataError

META = {
    "kod": "OBY02A",
    "verze": "5",
    "nazev": "Počet obyvatel podle pohlaví",
    "pravidlaVyberu": {"povinneDimenze": ["VUZEMI", "REF_CAS"]},
    "ukazatele": [{"kod": "2406K2", "nazev": "Počet obyvatel k 31. 12.",
                   "mericiJednotka": {"symbol": "os."}}],
    "variantyDimenze": [
        {"kod": "CasR", "nazev": "Roky", "typDimenzeKod": "REF_CAS"},
        {"kod": "POHL2", "nazev": "Pohlaví", "typDimenzeKod": "POHLAVI",
         "specialniPolozky": [{"kod": "0", "nazev": "Celkem", "agregacniPolozka": True}]},
        {"kod": "UZ01234596C", "nazev": "Všechna území", "typDimenzeKod": "VUZEMI"},
    ],
}  # fmt: skip
CSV = (
    '"Ukazatel","IndicatorType","Roky","CasR","Všechna území","UZ01234596C","Hodnota",'
    '"MJ_TEXT","MJ_SYMBOL","POZNAMKA","POZNAMKA_TEXT"\n'
    '"Počet obyvatel","2406K2","2024","2024","Česko","CZ","10909500","osoba","os.","",""\n'
    '"Počet obyvatel","2406K2","2024","2024","Kraj Vysočina","CZ063","517647.0","osoba","os.","",""\n'
)


@pytest.fixture
def client():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if "/katalog/v1/sady/OBY02A" in str(request.url):
            return httpx.Response(200, content=json.dumps(META).encode())
        if "/dotaz/v1/data/sady/OBY02A/vlastni" in str(request.url):
            if "TOOBIG" in str(request.url):
                body = b'{"error":"Requested dataset is too large ...","pocetZaznamu":282000}'
                return httpx.Response(400, content=body)
            return httpx.Response(200, content=CSV.encode())
        return httpx.Response(404, content=b'{"error":"Nenalezeno"}')

    csu._cache.clear()
    c = httpx.Client(transport=httpx.MockTransport(handler))
    c.seen = seen
    return c


def test_describe_lists_dimensions_totals_and_indicators(client):
    d = csu.describe(client, "OBY02A")
    assert [x.code for x in d.dimensions] == ["CasR", "POHL2", "UZ01234596C"]
    assert d.dimensions[1].totals == ["0 = Celkem"]
    assert d.indicators[0].unit == "os."


def test_query_sends_literal_commas_and_types_values(client):
    out = csu.query(client, "OBY02A", {"UZ01234596C": ["CZ", "CZ063"], "CasR.od": 2024})
    assert "UZ01234596C=CZ,CZ063&CasR.od=2024" in client.seen[-1]
    assert out.columns[-2:] == ["Hodnota", "MJ_SYMBOL"]
    assert [r[-2] for r in out.rows] == [10909500, 517647]
    assert "OBY02A" in out.citation


def test_filters_are_checked_before_calling(client):
    with pytest.raises(DataError, match="not a dimension"):
        csu.query(client, "OBY02A", {"evil": "1"})
    with pytest.raises(DataError, match="codes as text"):
        csu.query(client, "OBY02A", {"CasR": "2024&format=XLSX"})
    with pytest.raises(DataError, match="not a ČSÚ dataset code"):
        csu.describe(client, "../../x")


def test_too_large_says_how_to_narrow(client):
    with pytest.raises(DataError, match=r"too large for DataStat \(282000 rows\)"):
        csu.query(client, "OBY02A", {"UZ01234596C": "TOOBIG"})


def test_codes_in_csu_urls():
    assert csu.code_in_url("https://data.csu.gov.cz/opendata/sady/OBY02F/distribuce/csv") == (
        "OBY02F"
    )
    assert csu.code_in_url("https://example.test/a.csv") is None
