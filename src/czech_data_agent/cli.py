"""Command line: build the Catalog Snapshot and search index, search, run the MCP server."""

from __future__ import annotations

import logging
import time

import typer

from .catalog import download_dump, extract_datasets, load_snapshot, load_store, save_snapshot
from .embeddings import DEFAULT_MODEL, SentenceTransformerEmbedder
from .search import SearchIndex
from .service import CatalogService, Paths

app = typer.Typer(
    help="Czech Data Agent: search and analyse Czech open data.", no_args_is_help=True
)


@app.command()
def ingest(
    skip_download: bool = typer.Option(False, help="Reuse an already downloaded dump."),
) -> None:
    """Download the Catalog dump and store it as a Catalog Snapshot."""
    paths = Paths()
    if not skip_download or not paths.dump.exists():
        typer.echo(f"Downloading catalog dump to {paths.dump} …")
        download_dump(paths.dump)
    t = time.perf_counter()
    datasets = extract_datasets(load_store(paths.dump))
    save_snapshot(datasets, paths.snapshot)
    series = sum(d.is_series for d in datasets)
    members = sum(d.is_series_member for d in datasets)
    typer.echo(
        f"{len(datasets)} datasets ({series} series, {members} series members) "
        f"→ {paths.snapshot} in {time.perf_counter() - t:.1f}s"
    )


@app.command()
def index(model: str = typer.Option(DEFAULT_MODEL, help="Hugging Face embedding model.")) -> None:
    """Embed every Search Entry into the vector index."""
    paths = Paths()
    datasets = load_snapshot(paths.snapshot).values()
    idx = SearchIndex(paths.index, SentenceTransformerEmbedder(model))
    t = time.perf_counter()

    def progress(done: int, total: int) -> None:
        rate = done / (time.perf_counter() - t)
        typer.echo(f"  {done}/{total}  ({rate:.0f}/s, ~{(total - done) / rate / 60:.1f} min left)")

    n = idx.build(datasets, on_progress=progress)
    typer.echo(f"Indexed {n} search entries in {(time.perf_counter() - t) / 60:.1f} min")


@app.command()
def search(
    query: str,
    limit: int = 10,
    publisher: str | None = None,
    theme: str | None = None,
    format: str | None = None,
) -> None:
    """Semantic search from the terminal."""
    svc = CatalogService()
    for r in svc.search(query, limit, publisher=publisher, theme=theme, format=format):
        series = f"  [série, {r.series_member_count} členů]" if r.is_series else ""
        typer.echo(f"{r.score:.3f}  {r.title}{series}")
        typer.echo(f"       {r.publisher} · {', '.join(r.formats) or '–'} · {r.catalog_url}")


@app.command()
def serve() -> None:
    """Run the MCP server over stdio."""
    from .server import run

    run()


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    app()
