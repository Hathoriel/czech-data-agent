# Hybrid search: dense + BM25 + member index, fused with weighted RRF

Dense embeddings alone missed queries that hinge on an exact word: a place ("Humpolec", "Plzeň"),
a code, or a term the embedding model maps loosely to Czech catalog vocabulary. Families made it
worse: "ZPS obec Humpolec" is one of 2 676 members hidden behind the single entry "ZPS obec …".

We search three indexes and fuse their rankings with Reciprocal Rank Fusion, `w / (60 + rank)`:

- **dense** (weight 1): Qwen3-Embedding-0.6B over each Search Entry's Search Text, in ChromaDB;
- **lexical** (weight 1): BM25 over each entry's title (twice), description, keywords and
  publisher, after case and diacritics folding, Czech stopwords and 4-character prefix stemming;
- **members** (weight 0.5): BM25 over the titles of all 30 788 datasets, each hit counted for the
  entry that contains it. The best members are returned as Matching Members.

RRF uses ranks, not scores, so cosine similarities and BM25 scores never need calibrating.

Measured on `eval/search_queries.json` (55 cases), hit@1 / hit@5 / MRR@10:

| | before (dense, no families) | dense | lexical | hybrid | hybrid + members |
|---|---|---|---|---|---|
| | 0.84 / 0.89 / 0.86 | 0.80 / 0.91 / 0.84 | 0.75 / 0.89 / 0.81 | 0.82 / 0.91 / 0.86 | **0.87 / 0.91 / 0.89** |

(The "before" column ran on an earlier, easier version of a few cases, so it is indicative only.)

The weights and the stem length were picked by a grid search over the same set (stem 4/5/6,
lexical and member weight 0–1). Stem length 4 won at every weight. With 55 cases there is a risk of
overfitting: grow the set before tuning again.

## Considered options

- **Dense only**: simplest, but loses on names and codes.
- **A cross-encoder reranker**: likely better, but another model to download and ~10× the query
  latency on a laptop. Revisit once queries come from the agent rather than from people.
- **Score-weighted fusion**: requires normalising incomparable scores; RRF does not.
