"""SPARQL endpoints listed in the Catalog (registers of public administration, MPSV, DIA, …).

Only endpoints that the Catalog lists as a distribution are queried, only with SELECT or ASK,
sent as a GET query (the protocol's read-only form; updates need a separate POST), with a row
limit, a time limit and a cap on the answer's size. The requests go through the same client as
downloads, which refuses private addresses.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

import httpx
from pydantic import BaseModel, Field

from .tables import DataError, Source

TIMEOUT_S = 30.0
MAX_ANSWER_BYTES = 20 * 2**20
ACCEPT = "application/sparql-results+json"

_PROLOGUE = re.compile(r"^\s*((PREFIX\s+\S*:\s*<[^>]*>|BASE\s+<[^>]*>)\s*)*", re.IGNORECASE)
_FORM = re.compile(r"^(SELECT|ASK)\b", re.IGNORECASE)
_LIMIT = re.compile(r"\bLIMIT\s+\d+\s*(OFFSET\s+\d+\s*)?$", re.IGNORECASE)
_NUMERIC = ("integer", "decimal", "double", "float", "long", "int", "short", "nonNegativeInteger")

# A first query that shows what an unknown endpoint holds.
OVERVIEW = (
    "SELECT ?class (COUNT(?s) AS ?n) WHERE { ?s a ?class } GROUP BY ?class "
    "ORDER BY DESC(?n) LIMIT 30"
)


class SparqlResult(BaseModel):
    endpoint: str
    columns: list[str]
    rows: list[list[Any]]
    row_count: int
    truncated: bool = Field(description="More rows exist than max_rows: aggregate or filter")
    source: Source | None = None


def _strip_comments(query: str) -> str:
    """Drop # comments outside IRIs and strings, so a comment cannot hide the query form."""
    out, in_iri, quote = [], False, None
    i = 0
    while i < len(query):
        c = query[i]
        if quote:
            out.append(c)
            if c == "\\" and i + 1 < len(query):
                out.append(query[i + 1])
                i += 1
            elif c == quote:
                quote = None
        elif in_iri:
            out.append(c)
            in_iri = c != ">"
        elif c in "\"'":
            quote = c
            out.append(c)
        elif c == "<":
            in_iri = True
            out.append(c)
        elif c == "#":
            while i < len(query) and query[i] != "\n":
                i += 1
            out.append("\n")
        else:
            out.append(c)
        i += 1
    return "".join(out)


def prepare(query: str, max_rows: int) -> str:
    """The query to send: SELECT or ASK only, with a LIMIT of max_rows + 1 unless it has one."""
    clean = _strip_comments(query).strip()
    body = clean[_PROLOGUE.match(clean).end() :]
    if not _FORM.match(body):
        raise DataError("only SELECT and ASK queries are allowed")
    if body[:3].upper() == "ASK" or _LIMIT.search(clean):
        return clean
    return f"{clean}\nLIMIT {max_rows + 1}"


def _value(term: dict) -> Any:
    value = term.get("value")
    datatype = term.get("datatype", "")
    if term.get("type") in {"literal", "typed-literal"} and datatype.endswith(_NUMERIC):
        try:
            return int(value) if "." not in value and "e" not in value.lower() else float(value)
        except (TypeError, ValueError):
            return value
    if datatype.endswith("#boolean"):
        return value == "true"
    return value


def run(client: httpx.Client, endpoint: str, query: str, max_rows: int) -> SparqlResult:
    sent = prepare(query, max_rows)
    started = time.monotonic()
    body = bytearray()
    try:
        with client.stream(
            "GET",
            endpoint,
            params={"query": sent},
            headers={"Accept": ACCEPT},
            timeout=httpx.Timeout(TIMEOUT_S),
        ) as r:
            for chunk in r.iter_bytes(1 << 16):
                body += chunk
                if len(body) > MAX_ANSWER_BYTES:
                    raise DataError("the answer is too large: aggregate or add a LIMIT")
                if time.monotonic() - started > TIMEOUT_S:
                    raise DataError(f"the endpoint took longer than {TIMEOUT_S:.0f} s")
            if r.status_code >= 400:
                detail = bytes(body[:300]).decode(errors="replace").strip()
                raise DataError(f"the endpoint answered HTTP {r.status_code}: {detail}")
    except httpx.HTTPError as e:
        raise DataError(f"the endpoint could not be reached: {type(e).__name__}: {e}") from e
    try:
        answer = json.loads(bytes(body))
    except json.JSONDecodeError as e:
        raise DataError("the endpoint did not answer with SPARQL JSON results") from e
    if "boolean" in answer:
        return SparqlResult(
            endpoint=endpoint, columns=["result"], rows=[[answer["boolean"]]], row_count=1,
            truncated=False,
        )  # fmt: skip
    columns = (answer.get("head") or {}).get("vars") or []
    bindings = (answer.get("results") or {}).get("bindings") or []
    rows = [[_value(b[c]) if c in b else None for c in columns] for b in bindings]
    return SparqlResult(
        endpoint=endpoint,
        columns=columns,
        rows=rows[:max_rows],
        row_count=min(len(rows), max_rows),
        truncated=len(rows) > max_rows,
    )
