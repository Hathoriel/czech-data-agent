# Czech Data Agent

An AI agent and MCP server that finds, downloads and analyses Czech public open data, answering questions with numbers and cited sources.

## Language

### Catalog

**Catalog**:
The Czech National Data Catalog (NKD, formerly NKOD) at data.gov.cz, which lists every published open dataset of the Czech public sector.
_Czech_: Národní katalog (otevřených) dat, NKD, NKOD
_Avoid_: portal, registry

**Catalog Snapshot**:
One downloaded copy of the whole Catalog as published in its daily dump, from which the project's own data is built.
_Czech_: export katalogu
_Avoid_: dump (in prose), backup

**Dataset**:
One published collection of data with a title, description and Publisher, as listed in the Catalog.
_Czech_: datová sada
_Avoid_: table, file, data source

**Dataset Series**:
A Dataset that groups many periodic member Datasets (e.g. one per month or per municipality) under one title.
_Czech_: série datových sad
_Avoid_: collection, group

**Series Member**:
A Dataset that belongs to a Dataset Series and differs from its siblings mainly by period or territory.
_Czech_: člen série

**Distribution**:
One concrete downloadable form of a Dataset, such as a CSV file or an API endpoint, with its own format and URL.
_Czech_: distribuce
_Avoid_: file, download, resource

**Publisher**:
The public authority responsible for a Dataset.
_Czech_: poskytovatel
_Avoid_: owner, author, provider

**Theme**:
One of the EU data themes (e.g. Transport, Economy) assigned to a Dataset by its Publisher.
_Czech_: téma
_Avoid_: category, tag

**Keyword**:
A free-text label assigned to a Dataset by its Publisher.
_Czech_: klíčové slovo
_Avoid_: tag

**Dataset Family**:
A group of near-identical Datasets from one Publisher that differ only by place or period (e.g. "ZPS obec Humpolec", "ZPS obec Telč", …) but which the Publisher did not declare as a Dataset Series. Detected by this project, not published in the Catalog.
_Czech_: rodina datových sad
_Avoid_: implicit series, cluster, group

**Family Member**:
A Dataset that belongs to a Dataset Family.

**Variant**:
What tells the members of a Dataset Family apart, such as a municipality name or a year.
_Avoid_: suffix, key

**Data Access**:
What a Distribution can be used for: `table` (CSV, Excel, JSON; queryable), `archive` (ZIP of unknown content), `geo`, `xml`, `linked_data`, `api`, `document` or `unknown`. A Dataset, Series or Family takes the most useful Data Access among its Distributions. Classified by this project, not published in the Catalog.
_Avoid_: type, kind (alone), queryability

### Search

**Search Entry**:
The unit the search returns: a standalone Dataset, a whole Dataset Series or a whole Dataset Family; never an individual Series Member or Family Member.
_Avoid_: document, hit, chunk

**Search Text**:
The Czech text built from a Search Entry's title, description, Keywords, Publisher, Themes and a few example members, which is what gets embedded.
_Avoid_: document, content

**Matching Member**:
A member of a Dataset Series or Dataset Family that fits the query, shown with the Search Entry so the caller sees the exact Dataset (e.g. the one for Humpolec).

**Cached Distribution**:
A Distribution downloaded on request and loaded into DuckDB tables under `data/cache/`, reused until it is revalidated.
_Avoid_: mirror, copy

**Catalog Freshness**:
When data.gov.cz published the dump behind the current Catalog Snapshot, and when the search indexes were rebuilt from it.
_Czech_: aktuálnost katalogu

**Warm Copy**:
A Cached Distribution loaded ahead of time by `warm` (the most queried ones and those Area Reports come from) and shipped with the index, so a server that just started copies it instead of downloading it.
_Avoid_: preload, mirror

**Code List Column**:
A text column of a loaded table with few distinct values (sex, indicator, year as text), listed with its values in previews and Data Profiles; a value such as "Celkem" that stands for all the others is the Total Row.
_Czech_: číselník

**Map Layer**:
One layer of map data (SHP, GeoJSON, KML, GML, GPKG or an ArcGIS layer) loaded as a table of its features: their attributes, geometry type, centre and area or length, without the geometry itself.
_Czech_: mapová vrstva

**DataStat Slice**:
The rows of a ČSÚ table for chosen territories, periods and indicators, cut by ČSÚ's DataStat API instead of downloading the whole table.
_Czech_: výběr z DataStatu

**Probe Call**:
A tool call by a directory crawler or health checker rather than by an assistant helping someone; usage statistics count it apart.
