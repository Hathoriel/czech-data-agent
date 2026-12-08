# Build the catalog from the daily dump, not the SPARQL endpoint

The Catalog is read from its daily TriG dump (`https://data.gov.cz/soubor/nkod.trig`, ~200 MB) loaded into an in-process Oxigraph store, instead of paging through the public SPARQL or GraphQL endpoints. Loading takes seconds, puts no load on the public endpoint, needs no pagination, and gives a reproducible Catalog Snapshot for evaluation. The live endpoints stay available for per-request lookups later.
