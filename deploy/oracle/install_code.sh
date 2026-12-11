#!/bin/bash
# Installs the given commit into /srv/czech-open-data/app/.venv on the Oracle VM, the way
# deploy/modal_app.py builds its image: pinned dependencies from uv.lock, torch from the CPU
# index (no CUDA), the embedding model and DuckDB's spatial extension downloaded ahead of time.
# With a commit or branch it checks that out first; without one it installs the code as it is
# in app/ (copied there with rsync, as poc.sh does).
set -euo pipefail
ROOT=/srv/czech-open-data
REF=${1:-}
export PATH="$HOME/.local/bin:$PATH" HF_HOME=$ROOT/hf
cd $ROOT/app
if [ -n "$REF" ]; then
  git fetch -q origin
  git checkout -q --detach "origin/$REF" 2>/dev/null || git checkout -q --detach "$REF"
fi
[ -d .venv ] || uv venv -q --python 3.12
uv export --no-dev --no-hashes --no-emit-project --frozen -q \
  | grep -Ev '^(#|-|nvidia-|triton|cuda-)' | grep -v '^ ' > /tmp/requirements.txt
torch=$(grep '^torch==' /tmp/requirements.txt | cut -d';' -f1 | xargs)
uv pip install -q "$torch" --index-url https://download.pytorch.org/whl/cpu
grep -v '^torch==' /tmp/requirements.txt > /tmp/requirements-rest.txt
uv pip install -q -r /tmp/requirements-rest.txt
uv pip install -q --no-deps .
.venv/bin/python -c "
from sentence_transformers import SentenceTransformer
SentenceTransformer('Qwen/Qwen3-Embedding-0.6B')
import duckdb
duckdb.connect().execute('INSTALL spatial')"
echo "Installed $(git rev-parse --short HEAD 2>/dev/null || echo "local copy")"
