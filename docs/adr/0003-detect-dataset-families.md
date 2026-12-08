# Detect Dataset Families the Catalog does not declare

After collapsing declared series (ADR 0001), more than 12 000 of the remaining 19 500 Search Entries were still near-copies: regions publish base-map data per municipality ("ZPS obec Humpolec", four layers each, ~10 000 datasets), the Industrial Property Office publishes daily increments, ministries publish invoices per year. These flooded results for any query naming a place ("nezaměstnanost na Vysočině" returned "ZPS obec Vysoké").

We group them ourselves into Dataset Families: Datasets of one Publisher whose titles share a stem once up to five trailing words are removed and numbers are masked, **and** whose descriptions are identical once those same words and numbers are masked; groups need at least five members. The description condition is what keeps genuinely different tables apart (e.g. the many "Sčítání 2021 - …" tables). This turns 19 502 entries into 6 552 (145 families). Members remain searchable through a separate member index and are shown as Matching Members, so "ZPS obec Humpolec" still finds the exact dataset.

## Consequences

- Detection is heuristic. A few small families group loosely related datasets (e.g. one region's conference pages); harmless because members stay reachable, but worth watching in evaluation.
- Family ids are derived from the grouping key, so they change if a family's description template changes upstream.
