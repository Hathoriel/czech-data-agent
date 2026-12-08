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

### Search

**Search Entry**:
The unit the search returns: either a standalone Dataset or a whole Dataset Series, never an individual Series Member.
_Avoid_: document, hit, chunk

**Search Text**:
The Czech text built from a Search Entry's title, description, Keywords, Publisher and Themes, which is what gets embedded.
_Avoid_: document, content
