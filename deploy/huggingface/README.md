---
title: Czech Open Data MCP
emoji: 🇨🇿
colorFrom: blue
colorTo: red
sdk: docker
app_port: 7860
pinned: false
license: mit
short_description: MCP server for ~30 000 Czech open datasets (data.gov.cz)
---

A remote [MCP](https://modelcontextprotocol.io) server over the Czech National Data Catalog
(data.gov.cz): search ~30 000 public datasets, load their tables and query them with SQL.

Add `https://hathoriel-czech-open-data.hf.space/mcp` as a remote MCP server (streamable HTTP)
in Claude, ChatGPT, Cursor or any MCP client. Free; each caller gets 60 catalog calls and
20 data calls per minute.

Source: https://github.com/Hathoriel/czech-data-agent
