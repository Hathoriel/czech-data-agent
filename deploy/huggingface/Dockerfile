# Hugging Face Space (Docker SDK). Installs the server from GitHub at the commit in CODE_REF and
# the prebuilt index from the dataset revision in DATA_REF; `czech-data-agent publish` updates both.
FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/* \
 && useradd -m -u 1000 user
USER user
WORKDIR /home/user
ENV PATH=/home/user/.local/bin:$PATH \
    HF_HOME=/home/user/hf \
    CZECH_DATA_AGENT_DATA=/home/user/data \
    CZECH_DATA_AGENT_CACHE_GB=20 \
    CZECH_DATA_AGENT_DOWNLOAD_TIMEOUT_S=240 \
    CZECH_DATA_AGENT_MAX_DATA_JOBS=3 \
    CZECH_DATA_AGENT_DUCKDB_MEMORY=2GB \
    TOKENIZERS_PARALLELISM=false \
    PORT=7860

COPY --chown=user CODE_REF ./
RUN git clone -q https://github.com/Hathoriel/czech-data-agent.git app \
 && git -C app checkout -q "$(cat CODE_REF)" \
 && pip install --user --no-cache-dir uv \
 && cd app && uv export --no-dev --no-hashes --no-emit-project --frozen -q -o /tmp/all.txt \
 && grep -vE '^(nvidia-|triton|cuda-|torch==)' /tmp/all.txt > /tmp/requirements.txt \
 && TORCH=$(grep -E '^torch==' /tmp/all.txt | cut -d' ' -f1) \
 && pip install --user --no-cache-dir "$TORCH" --index-url https://download.pytorch.org/whl/cpu \
 && pip install --user --no-cache-dir -r /tmp/requirements.txt \
 && pip install --user --no-cache-dir --no-deps . \
 && python -c "from sentence_transformers import SentenceTransformer as S; S('Qwen/Qwen3-Embedding-0.6B')"

COPY --chown=user DATA_REF ./
RUN python -c "import os; from huggingface_hub import snapshot_download as d; \
d('Hathoriel/czech-data-agent-index', repo_type='dataset', revision=open('DATA_REF').read().strip(), \
local_dir=os.environ['CZECH_DATA_AGENT_DATA'])"

EXPOSE 7860
CMD ["czech-data-agent", "serve", "--http"]
