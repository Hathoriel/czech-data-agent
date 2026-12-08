# Czech Data Agent

An AI agent and MCP server for **Czech public open data**. Ask a question in plain Czech, get the matching datasets from the national catalog ([data.gov.cz](https://data.gov.cz), ~30 000 datasets), and, in upcoming steps, the computed answer with a cited source.

> Status: **step 1 of 5**, semantic search over the catalog, exposed as an MCP server.

## Why

The Czech National Data Catalog lists tens of thousands of datasets, but finding the right one means guessing the exact words its publisher used. General chatbots answer from news articles, not from the data. This project:

1. **Finds** datasets by meaning: "srazili chodce" finds *Nehody s účastí chodců*.
2. *(next)* **Downloads and computes**: DuckDB over the actual CSV, not numbers quoted from articles.
3. *(next)* **Answers with a citation** and says when the data ends (e.g. "data stop in 2021").

Plugged into Claude, ChatGPT or Cursor through [MCP](https://modelcontextprotocol.io), it gives any AI assistant first-hand access to Czech public data.

## How it works

```
data.gov.cz daily dump (TriG, ~200 MB)
        │  pyoxigraph: load + SPARQL extraction (~6 s)
        ▼
Catalog Snapshot (30 788 datasets, 303 series)
        │  one Search Entry per standalone dataset or whole series (19 502)
        ▼
Qwen3-Embedding-0.6B (Hugging Face, runs locally)
        ▼
ChromaDB (cosine) + metadata filters (publisher, theme, format)
        ▼
MCP server: search_datasets · get_dataset · list_publishers
```

Design decisions are recorded in [`docs/adr/`](docs/adr/) and the domain vocabulary in [`GLOSSARY.md`](GLOSSARY.md).

## Quick start

Requires [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run czech-data-agent ingest     # download the catalog and build the snapshot
uv run czech-data-agent index      # embed ~19 500 entries (first run downloads the model)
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

## MCP tools

| Tool | What it does |
|---|---|
| `search_datasets(query, limit?, publisher?, theme?, format?)` | Semantic search; returns datasets and whole series with formats, period and a data.gov.cz link |
| `get_dataset(iri)` | Full detail including every distribution's download URL; for a series, its latest members |
| `list_publishers(query?)` | Publishing authorities and how many datasets each publishes |

## Roadmap

1. ✅ Catalog ingest, embeddings, vector search, MCP server
2. Data access: download distributions, clean, query with DuckDB; precomputed dataset profiles
3. LangGraph agent (`answer_question`) + evaluation set and metrics
4. Place resolution (municipality codes) + area reports
5. Change alerts

## Development

```bash
uv run pytest
uv run ruff check . && uv run ruff format .
```

Tests use a small TriG fixture and a deterministic stand-in embedder, so they run in under a second without downloading a model.

## Data licence

Catalog metadata comes from the Czech National Data Catalog, operated by the Digital and Information Agency (DIA). Each dataset carries its own terms of use, linked from its catalog page.

## Licence

MIT
