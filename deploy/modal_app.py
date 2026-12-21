"""The public MCP server on Modal: `czech-data-agent publish` runs `modal deploy` on this file.

The image installs the server from GitHub at CODE_REF and bakes in the embedding model.
The index is built on the maintainer's Mac every night (`refresh --push`, deploy/launchd) and
uploaded as a new version to the `czech-open-data-index` volume.
Each server container copies the newest version to its disk when it starts, so callers never see
half a rebuild; until the first refresh it uses the index baked in from the Hugging Face dataset
at DATA_REF. Containers scale to zero when idle; one container serves every caller (the rate
limiter keeps its counts in memory).

The same container also serves the úřední desky MCP server (github.com/Hathoriel/uredni-desky)
at /uredni-desky/mcp: it uses the same embedding model, so the model is loaded once for both.
Its data is a snapshot pushed from the Mac every night to the `uredni-desky-index` volume
(`uredni-desky publish`) and is read straight from the volume, without a copy.
"""

import os
import shutil
import subprocess
from pathlib import Path

import modal

REPO = "https://github.com/Hathoriel/czech-data-agent"
DATASET = os.environ.get("DATASET", "Hathoriel/czech-data-agent-index")
CODE_REF = os.environ.get("CODE_REF", "main")
DESKY_REPO = "https://github.com/Hathoriel/uredni-desky"
DESKY_REF = os.environ.get("DESKY_REF", "master")
DATA_REF = os.environ.get("DATA_REF", "main")
# deploy/release.py tries every version as czech-open-data-staging first.
APP_NAME = os.environ.get("MODAL_APP_NAME", "czech-open-data")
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

    extensions = os.environ["CZECH_DATA_AGENT_DUCKDB_EXTENSIONS"]
    duckdb.connect(config={"extension_directory": extensions}).execute("INSTALL spatial")


def _download_data() -> None:
    from huggingface_hub import snapshot_download

    snapshot_download(DATASET, repo_type="dataset", revision=DATA_REF, local_dir="/data")


# The module is imported again inside the container, where there is no uv.lock to read.
requirements = _requirements() if modal.is_local() else ["torch"]
torch = next(r for r in requirements if r.startswith("torch")).split(";")[0].strip()
image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("git", "poppler-utils", "tesseract-ocr", "tesseract-ocr-ces")  # get_notice reads unread PDFs
    .env(
        {
            "HF_HOME": "/hf",
            "HF_HUB_DISABLE_XET": "1",
            "CZECH_DATA_AGENT_DATA": "/data",
            "CZECH_DATA_AGENT_CACHE_GB": "8",
            "CZECH_DATA_AGENT_DOWNLOAD_TIMEOUT_S": "240",
            "CZECH_DATA_AGENT_MAX_DATA_JOBS": "3",
            "CZECH_DATA_AGENT_DUCKDB_MEMORY": "1GB",
            # HOME is unset at run time, so ~/.duckdb is no place for the spatial extension
            "CZECH_DATA_AGENT_DUCKDB_EXTENSIONS": "/duckdb-extensions",
            "TOKENIZERS_PARALLELISM": "false",
            "PYTHONUNBUFFERED": "1",  # refresh progress shows up in the logs as it happens
            "CZECH_DATA_AGENT_USAGE_DIR": "/usage",
            "UREDNI_DESKY_FEEDBACK_DIR": "/usage/uredni-desky",  # its agent_feedback log
            # deploy/cloudflare forwards this address to the Modal URL
            "CZECH_DATA_AGENT_PUBLIC_URL": "https://mcp.czech-open-data.workers.dev/mcp",
        }
    )
    .pip_install(torch, index_url="https://download.pytorch.org/whl/cpu")
    .pip_install(*[r for r in requirements if not r.startswith("torch")])
    .run_function(_download_model)
    .run_function(_install_spatial)
    .pip_install(f"git+{REPO}@{CODE_REF}", extra_options="--no-deps")
    # Its serving code needs nothing the line above did not install.
    .pip_install(f"git+{DESKY_REPO}@{DESKY_REF}", extra_options="--no-deps")
    # Its index needs SQLite 3.43+ (FTS5 contentless_unindexed), newer than the image's.
    .pip_install("pysqlite3-binary")
    .run_function(_download_data)
    # Written into the usage and feedback logs. Last, so a new commit rebuilds nothing above.
    .env(
        {
            "CZECH_DATA_AGENT_CODE_REF": CODE_REF,
            "UREDNI_DESKY_CODE_REF": DESKY_REF,
            "MODAL_APP_NAME": APP_NAME,  # this module is imported again in the container
        }
    )
)

app = modal.App(APP_NAME, image=image)
# The usage log outlives the container (`czech-data-agent stats --hosted` reads it). One container
# at most, so one writer per file.
usage = modal.Volume.from_name(f"{APP_NAME}-usage", create_if_missing=True)
# Index versions, one folder each, and CURRENT naming the newest. Written by deploy/push_index.py.
index_volume = modal.Volume.from_name("czech-open-data-index", create_if_missing=True)
INDEX = Path("/index")
desky_volume = modal.Volume.from_name("uredni-desky-index", create_if_missing=True)
DESKY = Path("/uredni-desky")
DESKY_PREFIX = "/uredni-desky"


def _current() -> Path | None:
    pointer = INDEX / "CURRENT"
    if not pointer.exists():
        return None
    version = INDEX / pointer.read_text().strip()
    return version if version.is_dir() else None


@app.cls(
    cpu=1,  # search is ~0.5 s on one core; downloads wait on the network, not the CPU
    memory=4096,
    timeout=600,
    scaledown_window=120,  # billed while idle too: sleep two minutes after the last call
    max_containers=1,
    volumes={"/usage": usage, INDEX: index_volume, DESKY: desky_volume},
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

        # Úřední desky embed their queries with the same model: share the loaded one.
        from uredni_desky.embeddings import SentenceTransformerEmbedder as DeskyEmbedder

        desky_load = DeskyEmbedder._model.func

        def _desky_model(embedder):
            return model if embedder.name == name else desky_load(embedder)

        desky_prop = cached_property(_desky_model)
        desky_prop.__set_name__(DeskyEmbedder, "_model")
        DeskyEmbedder._model = desky_prop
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
        self.desky = _desky_data()
        if self.desky is not None:
            try:  # a problem there must not take this server down
                _open_desky(self.desky)
                print(f"startup: úřední desky {self.desky.name} opened in "
                      f"{time.monotonic() - done:.1f} s")
            except Exception as error:
                print(f"startup: úřední desky not served: {error!r}")
                self.desky = None

    @modal.asgi_app(label=APP_NAME)
    def serve(self):
        from czech_data_agent.hosting import http_app

        if self.desky is None:
            return named(http_app())
        from uredni_desky.server import http_app as desky_app

        return named(Combined(http_app(), desky_app()))


def named(asgi):
    """Every answer says which build made it: X-Release, checked by deploy/check_live.py."""
    refs = os.environ["CZECH_DATA_AGENT_CODE_REF"], os.environ["UREDNI_DESKY_CODE_REF"]
    header = (b"x-release", "-".join(ref[:12] for ref in refs).encode())

    async def app(scope, receive, send):
        async def send_named(message):
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", []), header]}
            await send(message)

        await asgi(scope, receive, send_named)

    return app


def _open_desky(data: Path) -> None:
    import pysqlite3.dbapi2 as sqlite3  # only for úřední desky; the rest keeps the stdlib one
    import uredni_desky.index
    import uredni_desky.store

    uredni_desky.index.sqlite3 = sqlite3
    uredni_desky.store.sqlite3 = sqlite3
    os.environ["UREDNI_DESKY_DATA"] = str(data)  # read when the server module is imported
    os.environ["UREDNI_DESKY_READONLY"] = "1"  # the volume copy is never written to
    from uredni_desky.server import service

    service().search("warm-up")


def _desky_data() -> Path | None:
    """The úřední desky snapshot current on the volume, or None before the first push."""
    pointer = DESKY / "CURRENT"
    if not pointer.exists():
        return None
    version = DESKY / pointer.read_text().strip()
    return version if (version / "index" / "meta.json").exists() else None


class Combined:
    """Both MCP servers in one ASGI app: /uredni-desky/... goes to úřední desky (prefix
    removed), everything else to czech-data-agent. Runs both lifespans (their MCP session
    managers start there)."""

    def __init__(self, main, desky):
        self.main, self.desky = main, desky

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            await receive()  # lifespan.startup
            async with (
                self.main.router.lifespan_context(self.main),
                self.desky.router.lifespan_context(self.desky),
            ):
                await send({"type": "lifespan.startup.complete"})
                await receive()  # lifespan.shutdown
            await send({"type": "lifespan.shutdown.complete"})
            return
        path = scope.get("path", "")
        if scope["type"] == "http" and (path == DESKY_PREFIX or path.startswith(DESKY_PREFIX + "/")):
            if scope["method"] != "POST":
                # Tools answer within their POST; a standing GET stream would only keep the
                # container awake (billed). Browsers get a pointer to the project.
                from starlette.responses import PlainTextResponse

                text = ("Úřední desky MCP server (streamable HTTP, POST to this address). "
                        "https://github.com/Hathoriel/uredni-desky\n")
                return await PlainTextResponse(text, headers={"Allow": "POST"})(
                    scope, receive, send)
            inner = path[len(DESKY_PREFIX):] or "/"
            if inner == "/":
                inner = "/mcp"  # a client added with the bare /uredni-desky address
            scope = {**scope, "path": inner, "raw_path": inner.encode()}
            return await self.desky(scope, receive, send)
        return await self.main(scope, receive, send)
