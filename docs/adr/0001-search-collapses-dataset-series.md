# Search indexes Dataset Series, not their members

About 11 300 of the Catalog's 30 788 Datasets are Series Members; two Ministry of Transport series alone (vehicle inspections, emission measurements) contribute almost 10 000 near-identical monthly members. Indexing every member would flood semantic search results with copies of the same thing, so the search index holds one Search Entry per standalone Dataset and one per Dataset Series. Members stay in the stored Catalog Snapshot and remain reachable by IRI (e.g. through `get_dataset`) and through their series.
