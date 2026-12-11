"""The public MCP server on Modal: `czech-data-agent publish` runs `modal deploy` on this file.

The image installs the server from GitHub at CODE_REF and bakes in the embedding model.
The index is built on the maintainer's Mac every night (`refresh --push`, deploy/launchd) and
uploaded as a new version to the `czech-open-data-index` volume; `refresh_data` does the same
rebuild here, on demand only (`refresh --hosted`).
Each server container copies the newest version to its disk when it starts, so callers never see
half a rebuild; until the first refresh it uses the index baked in from the Hugging Face dataset
at DATA_REF. Containers scale to zero when idle; one container serves every caller (the rate
limiter keeps its counts in memory).
"""

import os
import shutil
import subprocess
from pathlib import Path

import modal

REPO = "https://github.com/Hathoriel/czech-data-agent"
DATASET = os.environ.get("DATASET", "Hathoriel/czech-data-agent-index")
CODE_REF = os.environ.get("CODE_REF", "main")
DATA_REF = os.environ.get("DATA_REF", "main")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _requirements() -> list[str]:
    """Pinned dependencies from uv.lock, without CUDA (torch comes from the CPU index)."""
    out = subprocess.check_output(
        ["uv", "export", "--no-dev", "--no-hashes", "--no-emit-project", "--frozen", "-q"],
        cwd=ROOT,
        text=True,
    )
    lines = [line.strip() for line in out.splitlines()]  # keep markers: pip skips pywin32
    return [
        line
        for line in lines
        if line and not line.startswith(("#", "-", "nvidia-", "triton", "cuda-"))
    ]


def _download_model() -> None:
    from sentence_transformers import SentenceTransformer

    SentenceTransformer("Qwen/Qwen3-Embedding-0.6B")


def _install_spatial() -> None:
    """DuckDB's spatial extension reads map data (SHP, GeoJSON, KML, GML, GPKG); installed
    here so the first map query does not wait for it."""
    import duckdb

    duckdb.connect().execute("INSTALL spatial")


def _download_data() -> None:
    from huggingface_hub import snapshot_download

    snapshot_download(DATASET, repo_type="dataset", revision=DATA_REF, local_dir="/data")


# The module is imported again inside the container, where there is no uv.lock to read.
requirements = _requirements() if modal.is_local() else ["torch"]
torch = next(r for r in requirements if r.startswith("torch")).split(";")[0].strip()
image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("git")
    .env(
        {
            "HF_HOME": "/hf",
            "HF_HUB_DISABLE_XET": "1",
            "CZECH_DATA_AGENT_DATA": "/data",
            "CZECH_DATA_AGENT_CACHE_GB": "8",
            "CZECH_DATA_AGENT_DOWNLOAD_TIMEOUT_S": "240",
            "CZECH_DATA_AGENT_MAX_DATA_JOBS": "3",
            "CZECH_DATA_AGENT_DUCKDB_MEMORY": "1GB",
            "TOKENIZERS_PARALLELISM": "false",
            "PYTHONUNBUFFERED": "1",  # refresh progress shows up in the logs as it happens
            "CZECH_DATA_AGENT_USAGE_DIR": "/usage",
            # deploy/cloudflare forwards this address to the Modal URL
            "CZECH_DATA_AGENT_PUBLIC_URL": "https://mcp.czech-open-data.workers.dev/mcp",
        }
    )
    .pip_install(torch, index_url="https://download.pytorch.org/whl/cpu")
    .pip_install(*[r for r in requirements if not r.startswith("torch")])
    .run_function(_download_model)
    .run_function(_install_spatial)
    .pip_install(f"git+{REPO}@{CODE_REF}", extra_options="--no-deps")
    .run_function(_download_data)
)

app = modal.App("czech-open-data", image=image)
# The usage log outlives the container (`czech-data-agent stats --hosted` reads it). One container
# at most, so one writer per file.
usage = modal.Volume.from_name("czech-open-data-usage", create_if_missing=True)
# Index versions, one folder each, and CURRENT naming the newest. Written by refresh_data and
# deploy/push_index.py.
index_volume = modal.Volume.from_name("czech-open-data-index", create_if_missing=True)
INDEX = Path("/index")
VERSIONS_KEPT = 2  # the newest and the one before, for a container that started just before
NOT_KEPT = ("nkod.trig", "cache", "usage", "*.part", "*.tmp")  # rebuilt or downloaded each run


def _current() -> Path | None:
    pointer = INDEX / "CURRENT"
    if not pointer.exists():
        return None
    version = INDEX / pointer.read_text().strip()
    return version if version.is_dir() else None


def _published(folder: Path) -> str | None:
    import json

    info = folder / "snapshot-info.json"
    return json.loads(info.read_text()).get("catalog_published_at") if info.exists() else None


@app.function(
    cpu=2,
    memory=8192,  # the catalog dump is loaded into memory to be read with SPARQL
    timeout=4 * 3600,
    volumes={INDEX: index_volume},
)
def refresh_data(force: bool = False) -> str:
    """Rebuild the index if the catalog changed, and make it the server's current version."""
    from datetime import UTC, datetime

    work = Path("/work")
    current = _current()
    shutil.copytree(current or "/data", work, ignore=shutil.ignore_patterns(*NOT_KEPT))
    before = _published(work)
    cmd = ["czech-data-agent", "refresh"] + (["--force"] if force else [])
    subprocess.run(cmd, env={**os.environ, "CZECH_DATA_AGENT_DATA": str(work)}, check=True)
    after = _published(work)
    if current is not None and after == before and not force:
        return f"unchanged ({after})"

    name = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    shutil.copytree(work, INDEX / name, ignore=shutil.ignore_patterns(*NOT_KEPT))
    tmp = INDEX / "CURRENT.tmp"
    tmp.write_text(name)
    tmp.replace(INDEX / "CURRENT")
    versions = sorted(p for p in INDEX.iterdir() if p.is_dir())
    for old in versions[:-VERSIONS_KEPT]:
        shutil.rmtree(old)
    index_volume.commit()
    return f"{name}: catalog of {after} (had {before})"


@app.cls(
    cpu=1,  # search is ~0.5 s on one core; downloads wait on the network, not the CPU
    memory=4096,
    timeout=600,
    scaledown_window=120,  # billed while idle too: sleep two minutes after the last call
    max_containers=1,
    volumes={"/usage": usage, INDEX: index_volume},
    # PROXY_SECRET, shared with the Cloudflare Worker: CZECH_DATA_AGENT_PROXY_SECRET
    secrets=[modal.Secret.from_name("czech-open-data-proxy")],
    # A start restores memory saved after the embedding model loaded, instead of importing
    # torch and reading the model again (most of a cold start).
    enable_memory_snapshot=True,
)
@modal.concurrent(max_inputs=32)
class Server:
    @modal.enter(snap=True)
    def load_model(self) -> None:
        """Runs once, before the snapshot: nothing here may depend on the index version."""
        import time
        from functools import cached_property

        started = time.monotonic()
        import chromadb  # noqa: F401  (imported here so the snapshot holds them)
        import duckdb  # noqa: F401

        from czech_data_agent.embeddings import SentenceTransformerEmbedder

        preloaded = SentenceTransformerEmbedder()
        model, name, load = (
            preloaded._model,
            preloaded.name,
            SentenceTransformerEmbedder._model.func,
        )

        def _model(embedder):  # every embedder of the default model shares the loaded one
            return model if embedder.name == name else load(embedder)

        prop = cached_property(_model)
        prop.__set_name__(SentenceTransformerEmbedder, "_model")
        SentenceTransformerEmbedder._model = prop
        print(f"startup: model loaded for the snapshot in {time.monotonic() - started:.1f} s")

    @modal.enter(snap=False)
    def open_index(self) -> None:
        import time

        started = time.monotonic()
        current = _current()
        if current is not None:  # a local copy: the volume may change under a running container
            # Warm copies of the most used tables stay on the volume: each is copied on its
            # first use, so a start does not wait on copying them all (`czech-data-agent warm`).
            shutil.copytree(current, "/data-live", ignore=shutil.ignore_patterns("warm"))
            os.environ["CZECH_DATA_AGENT_DATA"] = "/data-live"
            os.environ["CZECH_DATA_AGENT_WARM"] = str(current / "warm")
        copied = time.monotonic()
        from czech_data_agent.hosting import start_cache_cleanup
        from czech_data_agent.server import service

        service().search("warm-up")  # open the index before the first caller waits on it
        start_cache_cleanup()
        done = time.monotonic()
        print(f"startup: index copied in {copied - started:.1f} s, opened in {done - copied:.1f} s")

    @modal.asgi_app(label="czech-open-data")
    def serve(self):
        from czech_data_agent.hosting import http_app

        return http_app()
