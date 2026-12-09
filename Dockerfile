# Apify Server Actor (see ADR 0006). Bakes in the embedding model and a prebuilt search index,
# so a cold start only loads files: build the index first with `ingest` + `index`.
FROM apify/actor-python:3.12

ENV HF_HOME=/home/myuser/hf \
    HF_HUB_DISABLE_XET=1 \
    CZECH_DATA_AGENT_DATA=/home/myuser/data \
    CZECH_DATA_AGENT_CACHE_GB=4 \
    CZECH_DATA_AGENT_DOWNLOAD_TIMEOUT_S=240 \
    CZECH_DATA_AGENT_MAX_DATA_JOBS=3 \
    CZECH_DATA_AGENT_DUCKDB_MEMORY=800MB \
    TOKENIZERS_PARALLELISM=false

# Dependencies pinned by uv.lock, but CPU-only PyTorch: the default Linux wheel pulls ~3 GB of
# CUDA libraries we never use.
COPY --chown=myuser:myuser pyproject.toml uv.lock ./
RUN pip install --no-cache-dir uv \
 && uv export --no-dev --no-hashes --no-emit-project --frozen -q -o /tmp/all.txt \
 && grep -vE '^(nvidia-|triton|cuda-|torch==)' /tmp/all.txt > /tmp/requirements.txt \
 && TORCH=$(grep -E '^torch==' /tmp/all.txt | cut -d' ' -f1) \
 && pip install --no-cache-dir "$TORCH" --index-url https://download.pytorch.org/whl/cpu \
 && pip install --no-cache-dir -r /tmp/requirements.txt

RUN python -c "from sentence_transformers import SentenceTransformer as S; S('Qwen/Qwen3-Embedding-0.6B')"

# places.json and areas.json.gz are required: building them on a hosted run would take minutes
# of downloads. profiles.jsonl and changes.jsonl are optional (the [l] globs let COPY pass).
COPY --chown=myuser:myuser data/catalog.jsonl.gz data/entries.jsonl.gz data/snapshot-info.json \
     data/places.json data/areas.json.gz data/profiles.json[l] data/changes.json[l] /home/myuser/data/
COPY --chown=myuser:myuser data/chroma /home/myuser/data/chroma

COPY --chown=myuser:myuser README.md LICENSE ./
COPY --chown=myuser:myuser src ./src
RUN pip install --no-cache-dir --no-deps .

CMD ["czech-data-agent", "serve", "--http"]
