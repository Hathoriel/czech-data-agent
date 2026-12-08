# Query distributions on demand, not a mirror of the catalog

Data is downloaded only when a caller asks for a specific distribution (`preview_data`, `query_data`), cached per URL under `data/cache/` and revalidated with ETag/Last-Modified after 12 hours. Each download is loaded once into its own DuckDB file, one table per file or spreadsheet sheet. We do not mirror the catalog: most of its ~30 000 datasets are map data, XML or documents that SQL cannot use, a mirror would take hundreds of GB, and the ~2 400 daily datasets would need a crawler running all the time.

Czech exports are normalised on load: Windows-1250 is re-encoded to UTF-8, semicolon delimiters and decimal commas are detected, and a CSV whose types break deep in the file falls back to text columns instead of failing.

Downloads are untrusted. Only URLs that the catalog lists are fetched (no arbitrary hosts), with a size limit of 500 MB. Archives are unpacked with limits on size and file count and are checked for paths that escape the folder. Queries run on a read-only connection with external access disabled and the configuration locked, so SQL cannot read local files, reach the network, install extensions or write. Each query is interrupted after 30 seconds.
