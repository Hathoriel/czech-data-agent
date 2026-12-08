# Host the MCP server as a multi-tenant Apify Server Actor

People should be able to use the tools from Claude, ChatGPT or any MCP client by pasting one
URL, without installing Python, downloading a 1 GB model or keeping a Mac awake. Apify runs
the server (`usesStandbyMode`, `webServerMcpPath: /mcp`), handles authentication with Apify
tokens and bills callers per event, paying out 80 %.

- The image bakes in the embedding model and a prebuilt index, so a cold start only loads files.
  Rebuilding the index on Apify would take tens of minutes of CPU for every build.
- One multi-tenant run serves every caller: the catalog and the download cache are public data,
  so there is nothing to keep apart. The MCP transport is stateless, so runs can scale out.
- Each successful tool call is charged with the request's `X-Actor-Request-ID` (`catalog-lookup`
  for search and detail tools, `data-query` for downloads and SQL). Failed calls are free: tools
  report failures as MCP errors (`isError`) so they can be told apart. `catalog_info` is free.
- No LLM runs on our side, so our cost is hosting only. The caller's own assistant is the agent.
- Downloads land in a cache folder that a background thread keeps under
  `CZECH_DATA_AGENT_CACHE_GB` (default 4), deleting the least recently used files first but never
  files used in the last 15 minutes. The SSRF guard (catalog URLs only), download limits and the
  locked-down DuckDB connection (ADR 0005) are unchanged.
- Apify cuts a request off when it has sent no response within 5 minutes. A 300 s download plus a
  30 s query would not fit, so the image sets `CZECH_DATA_AGENT_DOWNLOAD_TIMEOUT_S=240`.

Freshness: the daily `refresh` rebuilds the index locally; publishing a new build (`apify push`)
ships it. Moving the index to an Apify key-value store would let a run pick up a new index
without a rebuild, at the cost of a slower cold start; we will do that if daily builds get in
the way.

## Considered options

- **Our own server (Fly.io, a VPS)**: more control, but we would build authentication, billing
  and payouts ourselves.
- **Single-tenant runs** (one run per user): isolation we do not need, a cold start per user, and
  Apify does not pay out pay-per-event for them.
