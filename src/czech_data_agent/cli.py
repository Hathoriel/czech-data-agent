"""Command line: build the Catalog Snapshot and search indexes, search, evaluate, serve MCP."""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime

import typer

from .catalog import (
    download_dump,
    extract_datasets,
    load_store,
    published_at,
    save_snapshot,
)
from .embeddings import DEFAULT_MODEL
from .entries import build_entries, save_entries
from .search import DenseIndex
from .service import CatalogService, Paths, default_embedder

app = typer.Typer(
    help="Czech Data Agent: search and analyse Czech open data.", no_args_is_help=True
)


def _read_info(paths: Paths) -> dict:
    return json.loads(paths.info.read_text()) if paths.info.exists() else {}


def _write_info(paths: Paths, **fields) -> None:
    paths.info.write_text(json.dumps(_read_info(paths) | fields, ensure_ascii=False, indent=1))


@app.command()
def ingest(
    skip_download: bool = typer.Option(False, help="Reuse an already downloaded dump."),
) -> None:
    """Download the Catalog dump, store the Catalog Snapshot and build Search Entries."""
    paths = Paths()
    if not skip_download or not paths.dump.exists():
        typer.echo(f"Downloading catalog dump to {paths.dump} …")
        _write_info(paths, catalog_published_at=download_dump(paths.dump))
    t = time.perf_counter()
    datasets = extract_datasets(load_store(paths.dump))
    save_snapshot(datasets, paths.snapshot)
    entries = build_entries({d.iri: d for d in datasets})
    save_entries(entries, paths.entries)
    kinds = {k: sum(e.kind == k for e in entries) for k in ("dataset", "series", "family")}
    _write_info(paths, datasets=len(datasets), search_entries=len(entries), **kinds)
    typer.echo(
        f"{len(datasets)} datasets → {len(entries)} search entries "
        f"({kinds['dataset']} datasets, {kinds['series']} series, {kinds['family']} families) "
        f"in {time.perf_counter() - t:.1f}s"
    )


@app.command()
def index(model: str = typer.Option(DEFAULT_MODEL, help="Hugging Face embedding model.")) -> None:
    """Embed every Search Entry into the dense index (cached texts are not re-embedded)."""
    from .entries import load_entries

    paths = Paths()
    entries = load_entries(paths.entries).values()
    dense = DenseIndex(paths.index, default_embedder(paths, model))
    t = time.perf_counter()

    def progress(done: int, total: int) -> None:
        rate = done / (time.perf_counter() - t)
        typer.echo(f"  {done}/{total}  ({rate:.0f}/s, ~{(total - done) / rate / 60:.1f} min left)")

    n = dense.build(entries, on_progress=progress)
    _write_info(paths, indexed_at=datetime.now(UTC).isoformat(timespec="seconds"), model=model)
    typer.echo(f"Indexed {n} search entries in {(time.perf_counter() - t) / 60:.1f} min")


@app.command()
def refresh(force: bool = typer.Option(False, help="Rebuild even if the catalog is unchanged.")):
    """Rebuild everything if data.gov.cz has published a newer catalog. Safe to run from cron."""
    paths = Paths()
    current = _read_info(paths).get("catalog_published_at")
    latest = published_at()
    if not force and current and current == latest:
        typer.echo(f"Catalog unchanged (published {current}).")
        return
    typer.echo(f"Catalog published {latest} (had {current}); rebuilding …")
    ingest(skip_download=False)
    index(model=_read_info(paths).get("model", DEFAULT_MODEL))


@app.command()
def search(
    query: str,
    limit: int = 10,
    publisher: str | None = None,
    theme: str | None = None,
    format: str | None = None,
    mode: str = typer.Option("hybrid+members", help="dense | lexical | hybrid | hybrid+members"),
) -> None:
    """Search from the terminal."""
    svc = CatalogService()
    for r in svc.search(query, limit, publisher=publisher, theme=theme, format=format, mode=mode):
        group = f"  [{r.kind}, {r.member_count} sad]" if r.member_count else ""
        typer.echo(f"{r.score:.4f}  {r.title}{group}")
        typer.echo(f"        {r.publisher} · {', '.join(r.formats) or '–'}")
        for m in r.matching_members:
            typer.echo(f"        ↳ {m.title}")


@app.command()
def explain(query: str, top: int = 5) -> None:
    """Show what each index returned for a query and how fusion ranked it."""
    from .lexical import tokenize
    from .search import dense_text

    svc = CatalogService()
    typer.echo(f"Query tokens for BM25: {tokenize(query)}\n")
    rankings = svc.searcher.rankings(query)
    for name, ids in rankings.items():
        typer.echo(f"[{name}]")
        for rank, i in enumerate(ids[:top], 1):
            typer.echo(f"  {rank}. {svc.entries[i].title}  ({svc.entries[i].kind})")
    typer.echo("\n[fused]")
    for r in svc.search(query, top):
        ranks = {n: ids.index(r.id) + 1 for n, ids in rankings.items() if r.id in ids}
        typer.echo(f"  {r.score:.4f}  {r.title}  ranks={ranks}")
        for m in r.matching_members:
            typer.echo(f"           ↳ {m.title}")
    best = svc.entries[svc.search(query, 1)[0].id]
    typer.echo(f"\nSearch Text embedded for the top entry:\n{dense_text(best)}")


@app.command()
def evaluate(
    modes: list[str] = typer.Option(  # noqa: B008
        ["dense", "lexical", "hybrid", "hybrid+members"], "--mode"
    ),
    show_misses: bool = True,
) -> None:
    """Measure search quality on eval/search_queries.json."""
    from .evaluation import evaluate as run_eval
    from .evaluation import load_cases

    svc, cases = CatalogService(), load_cases()
    typer.echo(f"{len(cases)} queries\n{'mode':16s} hit@1  hit@5  MRR@10")
    reports = [run_eval(svc, cases, m) for m in modes]
    for r in reports:
        typer.echo(f"{r.mode:16s} {r.hit_at_1:.2f}   {r.hit_at_5:.2f}   {r.mrr_at_10:.2f}")
    if show_misses:
        best = reports[-1]
        typer.echo(f"\nNot at rank 1 with {best.mode}:")
        for c in best.results:
            if c.rank != 1:
                typer.echo(f"  {c.rank or '-':>2}  {c.query}  →  {' | '.join(c.top)}")


@app.command()
def serve() -> None:
    """Run the MCP server over stdio."""
    from .server import run

    run()


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    app()
