# <img src="assets/icon.png" alt="" width="40" height="40" align="top"> Czech Data Agent

[![Glama score](https://glama.ai/mcp/servers/Hathoriel/czech-data-agent/badges/score.svg)](https://glama.ai/mcp/servers/Hathoriel/czech-data-agent)
[![mcptry](https://mcptry.com/badge/io.github.Hathoriel/czech-open-data)](https://mcptry.com/servers/io.github.Hathoriel/czech-open-data)

An AI agent and MCP server for **Czech public open data**. Ask a question in plain Czech and get an answer computed from the national catalog's data ([data.gov.cz](https://data.gov.cz), ~30 000 datasets), with the source cited.

![Claude Code answering “Jak stárne Kraj Vysočina ve srovnání s celou republikou?” with the public server](assets/demo.gif)

## Why

The Czech National Data Catalog lists tens of thousands of datasets, but finding the right one means guessing the exact words its publisher used. General chatbots answer from news articles, not from the data. This project:

1. **Finds** datasets by meaning: "srazili chodce" finds *Nehody s účastí chodců*.
2. **Downloads and computes**: DuckDB over the actual CSV, not numbers quoted from articles.
3. **Answers with a citation** and says when the data ends (e.g. "data stop in 2021").

Plugged into Claude, ChatGPT or Cursor through [MCP](https://modelcontextprotocol.io), it gives any AI assistant first-hand access to Czech public data.

## How it works

```
data.gov.cz daily dump (TriG, ~200 MB)          ← `refresh` re-runs everything only when it changed
        │  pyoxigraph: load + SPARQL extraction (~6 s)
        ▼
Catalog Snapshot (30 788 datasets, 303 series)
        │  collapse series + detect Dataset Families ("ZPS obec …" ×2 676)
        ▼
6 235 Search Entries (5 800 datasets, 303 series, 132 families)
        │
        ├─ dense:   Qwen3-Embedding-0.6B → ChromaDB (cosine)   meaning: "srazili chodce" ≈ "nehody chodců"
        ├─ lexical: BM25 over entries, Czech folding + stemming  exact words, names, codes
        └─ members: BM25 over all 30 788 titles → parent entry  "Humpolec" inside a 2 676-member family
        ▼
weighted Reciprocal Rank Fusion (1 : 1 : 0.5)
        ▼
MCP server: search_datasets · search_members · get_dataset · list_publishers · resolve_place · area_report · catalog_changes · catalog_info
        │
        ▼  on demand, for one distribution
download (cached, ETag) → unzip safely → fix Czech CSV quirks → DuckDB tables
        ▼
preview_data · query_data (read-only SQL, no file or network access, 30 s limit)
```

### Which datasets can be queried

Every distribution is classified by **Data Access** (`access.py`) from its format, media type and URL,
and each search result carries it, so the assistant knows what it can do with a dataset:

| access | datasets | search entries | what it is |
|---|---:|---:|---|
| `table` | 6 129 | 4 454 | CSV, Excel, JSON: `query_data` works |
| `archive` | 351 | 44 | ZIP of unknown content: `preview_data` shows whether a table is inside |
| `geo` | 10 522 | 263 | map data: SHP, GeoJSON, GML, the "ZPS obec …" digital technical maps (JVF) |
| `xml` | 11 828 | 250 | XML, e.g. ÚPV patents (ST.96), ČSÚ XML exports |
| `linked_data` | 779 | 509 | RDF, JSON-LD |
| `api` | 604 | 508 | an API or map service, no file to download |
| `document` | 234 | 171 | HTML pages, PDFs |
| `unknown` | 38 | 36 | no format given |

On a random sample of 150 `table` datasets, 138 (92 %) loaded and answered SQL. The rest failed
at the source: dead links (404/403), folder listings instead of files (ČHMÚ), an expired TLS
certificate, or files over 500 MB.

Search quality is measured, not guessed: `uv run czech-data-agent evaluate` runs 55 labelled
queries (`eval/search_queries.json`) through every mode.

| mode | hit@1 | hit@5 | MRR@10 |
|---|---|---|---|
| dense only | 0.80 | 0.91 | 0.84 |
| lexical only | 0.75 | 0.89 | 0.81 |
| hybrid (dense + lexical) | 0.82 | 0.91 | 0.86 |
| **hybrid + members** (default) | **0.87** | **0.91** | **0.89** |

`uv run czech-data-agent explain "<query>"` shows each index's ranking and how they were fused.

`uv run czech-data-agent profile` downloads each queryable entry once and stores its tables and
columns. Search results then carry them as `data_profile`, so an assistant can write SQL without a
preview first, and see which sources are down. `preview_data` and `query_data` update profiles too
and return a `source.citation` for the answer.

### Keeping the catalog fresh

data.gov.cz republishes the dump daily. `uv run czech-data-agent refresh` checks its
`Last-Modified` header and rebuilds only when it changed; embeddings are cached by text hash, so a
daily rebuild embeds only new or edited entries (seconds to a few minutes). The public server's
index is rebuilt every morning on the maintainer's Mac and uploaded with `refresh --push`
([`deploy/launchd`](deploy/launchd), `install.sh`); for your own copy, run it from cron, e.g.
`15 6 * * * cd /path/to/czech-data-agent && uv run czech-data-agent refresh`. The `catalog_info`
tool reports when the catalog was published and indexed. Each refresh also records what changed
since the previous snapshot (the dump has no modification dates), profiles new datasets and
rebuilds the place register and area figures.

Design decisions are recorded in [`docs/adr/`](docs/adr/) and the domain vocabulary in [`GLOSSARY.md`](GLOSSARY.md).

## Use it without installing anything

The server runs publicly, free, at

```
https://mcp.czech-open-data.workers.dev/mcp
```

Add it as a remote MCP server (streamable HTTP): in Claude, *Settings → Connectors → Add custom
connector*; in Claude Code, `claude mcp add --transport http czech-data <url>`; in ChatGPT, Cursor
or VS Code as a remote/HTTP MCP server. The first call after a quiet spell takes ~30 s while the
server starts. Each caller gets 60 catalog calls and 20 data calls per minute. Overview page:
[huggingface.co/spaces/Hathoriel/czech-open-data](https://huggingface.co/spaces/Hathoriel/czech-open-data).

The server is also listed on [Glama](https://glama.ai/mcp/servers/Hathoriel/czech-data-agent), where
you can browse its tools, see its quality score and try it in the browser with the
[MCP Inspector](https://glama.ai/mcp/inspector).

## Quick start

Requires [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run czech-data-agent ingest     # download the catalog and build the snapshot
uv run czech-data-agent index      # embed ~6 200 entries (first run downloads the model)
uv run czech-data-agent search "nehody chodců v Brně"
```

### Use it from Claude

Claude Code:

```bash
claude mcp add czech-data -- uv run --directory /path/to/czech-data-agent czech-data-agent serve
```

Claude Desktop (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "czech-data": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/czech-data-agent", "czech-data-agent", "serve"]
    }
  }
}
```

### Over HTTP

`uv run czech-data-agent serve --http` serves the same tools as streamable HTTP on
`http://127.0.0.1:8000/mcp`. The public server runs [`deploy/modal_app.py`](deploy/modal_app.py)
on [Modal](https://modal.com) and sleeps when nobody calls it. Its index comes from
`uv run czech-data-agent refresh --push` (`--hosted` rebuilds it on Modal instead). `uv run czech-data-agent publish`
deploys a new version of the code, then the Cloudflare Worker in front of it
([`deploy/cloudflare`](deploy/cloudflare)). The Worker answers the MCP handshake, the tool list
and the landing page from a snapshot of the server's answers (`static.json`), so only tool calls
wake the server. The Hugging Face dataset
[`Hathoriel/czech-data-agent-index`](https://huggingface.co/datasets/Hathoriel/czech-data-agent-index)
holds a prebuilt index for running your own copy.
Each caller gets 60 catalog calls and 20 data calls per minute, and at most 4 downloads or
queries run at once (`CZECH_DATA_AGENT_RATE_*` to change).

### Ask the agent

```bash
export ANTHROPIC_API_KEY=...
uv run czech-data-agent ask "Kolik se v Česku narodilo dětí v roce 2025?"
uv run czech-data-agent ask            # a conversation with follow-up questions
uv run czech-data-agent evaluate-agent # graded answers on eval/answer_questions.json
```

A LangGraph loop over the same MCP tools: it searches the catalog, previews a table, computes
the answer in SQL, fixes its own SQL errors and cites the dataset
([ADR 0007](docs/adr/0007-langgraph-agent-over-mcp.md)). `--mcp-url` points it at the public server
instead of a local one.

## MCP tools

| Tool | What it does |
|---|---|
| `search_datasets(query, limit?, publisher?, theme?, format?, queryable_only?)` | Hybrid search; returns datasets and whole series with formats, Data Access, period, a data.gov.cz link and, once loaded, the tables and columns (`data_profile`) |
| `search_members(id, query, limit?)` | Find the one member you need inside a series or family, e.g. Humpolec in "ZPS obec …" |
| `catalog_info()` | When the catalog was published and indexed, and how many entries it has |
| `get_dataset(iri)` | Full detail including every distribution's download URL; for a series, its latest members |
| `list_publishers(query?)` | Publishing authorities and how many datasets each publishes |
| `resolve_place(name, level?)` | A municipality, ORP, district or region with its ČSÚ, NUTS/LAU and RÚIAN codes, also from inflected names ("v Brně") |
| `area_report(place, level?)` | A place's key figures from ČSÚ (population, age structure, births, deaths, migration) with the value five years earlier, for the place, its region and Czechia; precomputed by `czech-data-agent areas` |
| `catalog_changes(since?, query?, kinds?)` | What was added, removed or updated in the catalog, and new releases of series, from the daily snapshots `refresh` compares |
| `preview_data(distribution, refresh?)` | Downloads a distribution (cached, ZIPs unpacked, folder listings and page redirects followed) and shows each table's rows, columns with types and sample rows |
| `query_data(distribution, sql, max_rows?)` | Runs read-only DuckDB SQL over those tables and returns a citation; only URLs listed in the catalog are fetched, and only from public addresses |
| `agent_feedback(task, outcome, rating, …)` | Free; the assistant reports how the task went, which `stats` summarises |

## What it can do

- **Find the right dataset by meaning**, in Czech or English: "srazili chodce" finds
  *Nehody s účastí chodců*. Series and per-municipality families are grouped, so one result
  stands for a whole monthly series or 6 000 municipalities.
- **Compute answers from the data itself**: it downloads CSV, Excel, JSON and ZIP files
  listed in the catalog, follows folder listings and redirects, and runs SQL over them, with
  the dataset cited.
- **Know where a place is**: any municipality, ORP, district or region, also from inflected
  names ("v Brně"), with its official codes.
- **Sum up a place in one call**: population, age structure, births, deaths and migration,
  with the value five years earlier and the same figures for its region and Czechia.
- **Say what's new**: datasets added, removed or updated in the catalog, and new releases of
  series.
- **Stay current**: the public server's catalog is refreshed from data.gov.cz every morning.
- **Learn from use**: assistants report how each task went (`agent_feedback`), and
  `czech-data-agent stats` shows what they searched for, what failed and what they suggest.

## Development

```bash
uv run pytest
uv run ruff check . && uv run ruff format .
```

Tests use a small TriG fixture and a deterministic stand-in embedder, so they run in under a second without downloading a model.
`CZECH_DATA_AGENT_LIVE=1 uv run pytest tests/live` runs the main flows against the real catalog and
sources through an MCP client; run it before publishing a build.

## Data licence

Catalog metadata comes from the Czech National Data Catalog, operated by the Digital and Information Agency (DIA). Each dataset carries its own terms of use, linked from its catalog page.

## Licence

MIT
