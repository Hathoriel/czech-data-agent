"""The weekly data runs on Modal: `modal deploy deploy/weekly_app.py` (deploy.yml does it).

Every Sunday night two scheduled functions rebuild the data the public server reads:

- `desky`: new and removed notices, their documents (OCR included), a new index. It works on a
  local copy of the store, saved to the `uredni-desky-state` volume after the harvest and after
  every batch of documents, so a run that dies loses little. Embeddings run on a GPU.
- `catalog`: czech-data-agent's `refresh`, when data.gov.cz has published a newer catalog. Its
  state is the published index itself.

Both publish the way deploy/push_index.py does: a new version folder, then CURRENT names it. A
run that failed publishes nothing; mcp-feedback's daily check then reports old data.

By hand: `uvx modal run deploy/weekly_app.py::desky --documents-limit 500`.
"""

import json
import os
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import modal

REPO = "https://github.com/Hathoriel/czech-data-agent"
DESKY_REPO = "https://github.com/Hathoriel/uredni-desky"
CODE_REF = os.environ.get("CODE_REF", "main")
DESKY_REF = os.environ.get("DESKY_REF", "master")
ROOT = Path(__file__).resolve().parent.parent
MODEL = "Qwen/Qwen3-Embedding-0.6B"
SUNDAY = modal.Cron("0 2 * * 0", timezone="Europe/Prague")
# Czech sites answer faster and time out less often than from the US (15 % surcharge).
REGION = "eu"
CORES = 4  # physical, so 8 threads
VERSIONS_KEPT = 2
SAVE_EVERY = 50_000
GPUS = 2  # an L4 embeds ~50 headers a second; a week brings about 20 000


def _requirements() -> list[str]:
    """Pinned dependencies from uv.lock, without CUDA, as in modal_app.py."""
    out = subprocess.check_output(
        ["uv", "export", "--no-dev", "--no-hashes", "--no-emit-project", "--frozen", "-q"],
        cwd=ROOT,
        text=True,
    )
    return [
        line.strip()
        for line in out.splitlines()
        if line.strip() and not line.strip().startswith(("#", "-", "nvidia-", "triton", "cuda-"))
    ]


def _download_model() -> None:
    from sentence_transformers import SentenceTransformer

    SentenceTransformer(MODEL)


requirements = _requirements() if modal.is_local() else ["torch"]
torch = next(r for r in requirements if r.startswith("torch")).split(";")[0].strip()
base = modal.Image.debian_slim(python_version="3.12").env(
    {"HF_HOME": "/hf", "HF_HUB_DISABLE_XET": "1", "TOKENIZERS_PARALLELISM": "false"}
)
image = (
    base.apt_install(
        "git", "ca-certificates", "poppler-utils", "tesseract-ocr", "tesseract-ocr-ces"
    )
    .env(
        {
            "CZECH_DATA_AGENT_DATA": "/work/catalog",
            "CZECH_DATA_AGENT_USAGE_DIR": "/usage",  # which tables to keep warm
            "UREDNI_DESKY_DATA": "/work/desky",
            "OMP_THREAD_LIMIT": "1",  # one thread per Tesseract; several run at once
            "PYTHONUNBUFFERED": "1",
        }
    )
    .pip_install(torch, index_url="https://download.pytorch.org/whl/cpu")
    .pip_install(*[r for r in requirements if not r.startswith("torch")])
    # What only the harvester needs, and SQLite 3.43+ for its index (see modal_app.py).
    .pip_install("selectolax==1.0.2", "openpyxl==3.1.5", "xlrd==2.0.2", "pysqlite3-binary")
    .run_function(_download_model)
    .pip_install(f"git+{REPO}@{CODE_REF}", extra_options="--no-deps")
    .pip_install(f"git+{DESKY_REPO}@{DESKY_REF}", extra_options="--no-deps")
)
gpu_image = base.pip_install(
    torch, *[r for r in requirements if r.startswith(("sentence-transformers", "transformers"))]
).run_function(_download_model)

app = modal.App("czech-open-data-weekly")
usage = modal.Volume.from_name("czech-open-data-usage")
catalog_volume = modal.Volume.from_name("czech-open-data-index")
desky_volume = modal.Volume.from_name("uredni-desky-index")
state_volume = modal.Volume.from_name("uredni-desky-state")
CATALOG, DESKY, STATE = Path("/catalog"), Path("/desky"), Path("/state")


def _log(line: str) -> None:
    print(f"{datetime.now():%H:%M:%S} {line}", flush=True)


def _current(root: Path) -> Path:
    return root / (root / "CURRENT").read_text().strip()


def _publish(files: list[Path], base: Path, root: Path, volume: modal.Volume) -> str:
    """Copy files (paths under base) into a new version of the volume and make it current."""
    name = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    for path in files:
        target = root / name / path.relative_to(base)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
    volume.commit()  # the version is complete before CURRENT names it
    (root / "CURRENT").write_text(name)
    volume.commit()
    versions = sorted(p for p in root.iterdir() if p.is_dir())
    for old in versions[:-VERSIONS_KEPT]:
        shutil.rmtree(old)
    volume.commit()
    return name


# ── úřední desky ─────────────────────────────────────────────────────────────────────────────


@app.cls(image=gpu_image, gpu="L4", timeout=1800, scaledown_window=60, max_containers=GPUS)
class Embedder:
    @modal.enter()
    def load(self) -> None:
        from sentence_transformers import SentenceTransformer

        self.model = SentenceTransformer(MODEL)
        self.model.max_seq_length = 512  # as uredni_desky.embeddings does

    @modal.method()
    def embed(self, texts: list[str]):
        return self.model.encode(
            texts, batch_size=64, normalize_embeddings=True, show_progress_bar=False
        ).astype("float32")


class RemoteEmbedder:
    """uredni_desky's Embedder interface over the GPU container; only texts missing from the
    embedding cache get here."""

    name = MODEL

    def __init__(self, save) -> None:
        self.count = self.saved = 0
        self.save = save  # called every SAVE_EVERY texts, so a run that dies keeps the vectors

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if self.count - self.saved >= SAVE_EVERY:
            self.save()
            self.saved = self.count
        self.count += len(texts)
        parts = [texts[i : i + 128] for i in range(0, len(texts), 128)]
        return [v for part in Embedder().embed.map(parts) for v in part.tolist()]


STATE_FILES = (
    "desky.sqlite",
    "embeddings.sqlite",
    "boards.json",
    "discovered.json",
    "nkod.trig",
    "harvested.txt",
)


def _load_state(data: Path) -> None:
    """The newest saved state, with file times: they say when the board list was last renewed."""
    source = _current(STATE)
    data.mkdir(parents=True, exist_ok=True)
    mtimes = json.loads((source / "mtimes.json").read_text())
    for name in STATE_FILES:
        if (source / name).exists():
            shutil.copyfile(source / name, data / name)
            if name in mtimes:
                os.utime(data / name, (mtimes[name], mtimes[name]))


def _save_state(data: Path) -> None:
    import sqlite3

    for name in ("desky.sqlite", "embeddings.sqlite"):  # all of the WAL into the one file copied
        db = sqlite3.connect(data / name)
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db.close()
    files = [data / name for name in STATE_FILES if (data / name).exists()]
    (data / "mtimes.json").write_text(json.dumps({p.name: p.stat().st_mtime for p in files}))
    _publish([*files, data / "mtimes.json"], data, STATE, state_volume)


@app.function(
    image=image,
    cpu=CORES,
    memory=8192,
    timeout=10 * 3600,
    schedule=SUNDAY,
    region=REGION,
    max_containers=1,
    retries=modal.Retries(max_retries=1, initial_delay=60.0),
    volumes={DESKY: desky_volume, STATE: state_volume},
)
def desky(
    documents_limit: int = 30_000, documents_hours: float = 4.0, publish: bool = True
) -> dict:
    """documents_hours caps the cost of a run; what is left waits for the next one."""
    import pysqlite3

    sys.modules["sqlite3"] = pysqlite3
    sys.modules["sqlite3.dbapi2"] = pysqlite3.dbapi2
    from uredni_desky.update import run_update, snapshot

    data = Path("/work/desky")
    started = time.monotonic()
    shutil.rmtree(data, ignore_errors=True)
    _load_state(data)
    _log(f"state loaded in {time.monotonic() - started:.0f} s")
    embedder = RemoteEmbedder(lambda: _save_state(data))
    report = run_update(
        data,
        _log,
        documents_limit=documents_limit,
        embedder=embedder,
        workers=2 * CORES,
        harvest_processes=CORES,
        documents_batch=5000,
        harvest_every=timedelta(hours=12),  # Modal restarts a preempted run from the start
        documents_seconds=documents_hours * 3600,
        checkpoint=lambda: _save_state(data),
    )
    _save_state(data)
    _log(f"embedded {embedder.count} texts")
    # without the board list or new boards the rest is still worth publishing
    failed = [k for k in report["failed"] if k in ("harvest", "documents", "index")]
    if failed:
        raise RuntimeError(f"not published, these steps failed: {', '.join(failed)}")
    if publish:
        out = Path("/work/snapshot")
        size = snapshot(data, out)
        files = [p for p in out.rglob("*") if p.is_file()]
        name = _publish(files, out, DESKY, desky_volume)
        _log(f"published {name}, {size / 1e6:.0f} MB")
    _log(f"finished in {(time.monotonic() - started) / 60:.0f} min")
    return report


# ── czech-data-agent ─────────────────────────────────────────────────────────────────────────


@app.function(
    image=image,
    cpu=2,
    memory=8192,
    timeout=8 * 3600,
    schedule=SUNDAY,
    region=REGION,
    max_containers=1,
    retries=modal.Retries(max_retries=1, initial_delay=60.0),
    volumes={CATALOG: catalog_volume, "/usage": usage.read_only()},
)
def catalog() -> str:
    import typer

    from czech_data_agent.cli import CATALOG_UNREACHABLE, refresh

    data = Path("/work/catalog")
    shutil.rmtree(data, ignore_errors=True)
    shutil.copytree(_current(CATALOG), data)
    info = data / "snapshot-info.json"
    before = json.loads(info.read_text())
    try:
        refresh(force=False, push=False)
    except typer.Exit as stop:
        if stop.exit_code == CATALOG_UNREACHABLE:  # keep serving what we have
            return "data.gov.cz unreachable"
        raise
    if json.loads(info.read_text()) == before:
        return "unchanged"
    skip = {"nkod.trig", "cache", "usage"}
    files = [p for p in data.rglob("*") if p.is_file() and p.relative_to(data).parts[0] not in skip]
    name = _publish(files, data, CATALOG, catalog_volume)
    _log(f"published {name}")
    return name
