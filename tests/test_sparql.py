import json

import httpx
import pytest

from czech_data_agent import sparql
from czech_data_agent.tables import DataError


def test_only_select_and_ask_get_a_limit():
    assert sparql.prepare("SELECT ?s WHERE { ?s ?p ?o }", 10).endswith("LIMIT 11")
    q = "PREFIX ex: <http://ex.test/#a>\n# DELETE { }\nSELECT * WHERE { ?s ?p ?o } LIMIT 5"
    assert sparql.prepare(q, 10).endswith("LIMIT 5")
    assert sparql.prepare("ASK { ?s ?p ?o }", 10) == "ASK { ?s ?p ?o }"
    for bad in ["DELETE WHERE { ?s ?p ?o }", "# SELECT\nDROP ALL", "CONSTRUCT { } WHERE { }"]:
        with pytest.raises(DataError, match="only SELECT"):
            sparql.prepare(bad, 10)


def test_results_become_typed_rows():
    answer = {
        "head": {"vars": ["name", "n"]},
        "results": {
            "bindings": [
                {
                    "name": {"type": "literal", "value": "Úřad"},
                    "n": {
                        "type": "literal",
                        "value": "12",
                        "datatype": "http://www.w3.org/2001/XMLSchema#integer",
                    },
                },  # fmt: skip
                {"name": {"type": "uri", "value": "https://x.test/2"}},
            ]
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and "LIMIT+2" in str(request.url)
        return httpx.Response(200, content=json.dumps(answer).encode())

    client = httpx.Client(transport=httpx.MockTransport(handler))
    out = sparql.run(client, "https://x.test/sparql", "SELECT ?name ?n WHERE {}", 1)
    assert out.columns == ["name", "n"] and out.rows == [["Úřad", 12]] and out.truncated


def test_service_queries_only_endpoints_in_the_catalog(service):
    with pytest.raises(DataError, match="not a distribution"):
        service.sparql("https://evil.test/sparql", "SELECT * WHERE { ?s ?p ?o }")
