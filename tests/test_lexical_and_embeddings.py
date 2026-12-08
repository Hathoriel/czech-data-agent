from czech_data_agent.embeddings import CachedEmbedder
from czech_data_agent.lexical import BM25, tokenize
from czech_data_agent.search import reciprocal_rank_fusion


def test_tokenize_folds_case_diacritics_and_inflection():
    assert tokenize("Nehody s účastí CHODCŮ") == tokenize("nehodách účast chodci")


def test_tokenize_drops_stopwords():
    assert tokenize("kolik je škol v kraji") == ["skol", "kraj"]


def test_bm25_ranks_more_specific_match_first():
    index = BM25(
        [
            ("a", "Zastávky MHD Plzeň"),
            ("b", "Zastávky veřejné dopravy v kraji"),
            ("c", "Rozpočet města Plzeň"),
        ]
    )
    assert [i for i, _ in index.search("zastávky v Plzni")][:1] == ["a"]


def test_bm25_respects_allowed_ids():
    index = BM25([("a", "ZPS obec Humpolec"), ("b", "ZPS obec Telč")])
    assert [i for i, _ in index.search("ZPS Humpolec", allowed={"b"})] == ["b"]


def test_rrf_rewards_agreement_between_rankings():
    fused = reciprocal_rank_fusion([["a", "b", "c"], ["b", "c", "a"]])
    assert fused[0][0] == "b"


def test_rrf_weights_favour_the_stronger_ranking():
    fused = reciprocal_rank_fusion([["a", "b"], ["b", "a"]], weights=[1.0, 0.5])
    assert fused[0][0] == "a"


def test_cached_embedder_embeds_each_text_once(tmp_path, embedder):
    cached = CachedEmbedder(embedder, tmp_path / "cache.sqlite")
    first = cached.embed_documents(["jedna", "dva"])
    calls = embedder.calls
    again = CachedEmbedder(embedder, tmp_path / "cache.sqlite").embed_documents(["dva", "jedna"])
    assert embedder.calls == calls  # served from disk
    assert again == [first[1], first[0]]


def test_cached_embedder_keeps_queries_apart_from_documents(tmp_path, embedder):
    cached = CachedEmbedder(embedder, tmp_path / "cache.sqlite")
    cached.embed_documents(["text"])
    calls = embedder.calls
    cached.embed_query("text")
    assert embedder.calls == calls + 1


def test_cached_embedder_works_from_other_threads(tmp_path, embedder):
    from concurrent.futures import ThreadPoolExecutor

    cached = CachedEmbedder(embedder, tmp_path / "cache.sqlite")
    with ThreadPoolExecutor(4) as pool:
        vectors = list(pool.map(cached.embed_query, ["a", "b", "a", "c"] * 5))
    assert vectors[0] == vectors[2]
