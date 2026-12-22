"""Command line: build the Catalog Snapshot and search indexes, search, evaluate, serve MCP."""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
import typer

from .catalog import (
    download_dump,
    extract_datasets,
    load_snapshot,
    load_store,
    published_at,
    save_snapshot,
)
from .changes import ChangeLog, diff
from .embeddings import DEFAULT_MODEL
from .entries import build_entries, save_entries
from .search import DenseIndex
from .service import CatalogService, Paths, default_embedder

app = typer.Typer(
    help="Czech Data Agent: search and analyse Czech open data.", no_args_is_help=True
)


def _read_info(paths: Paths) -> dict:
    return json.loads(paths.info.read_text()) if paths.info.exists() else {}


def _catalog_day(paths: Paths) -> str:
    """The day the dump was published (YYYY-MM-DD), else today."""
    from email.utils import parsedate_to_datetime

    published = _read_info(paths).get("catalog_published_at")
    try:
        return parsedate_to_datetime(published).date().isoformat()
    except (TypeError, ValueError):
        return datetime.now(UTC).date().isoformat()


def _count_kinds(changes) -> str:
    from collections import Counter

    counts = Counter(c.kind for c in changes)
    return ", ".join(f"{n} {k}" for k, n in counts.most_common()) or "none"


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
    previous = load_snapshot(paths.snapshot) if paths.snapshot.exists() else None
    save_snapshot(datasets, paths.snapshot)
    by_iri = {d.iri: d for d in datasets}
    entries = build_entries(by_iri)
    save_entries(entries, paths.entries)
    if previous is not None:
        group_of = {m: e.id for e in entries for m in e.members}
        day = _catalog_day(paths)
        found = diff(previous, by_iri, day, group_of)
        ChangeLog(paths.changes).append(found)
        typer.echo(f"Changes since the previous snapshot: {_count_kinds(found)}")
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
def refresh(
    force: bool = typer.Option(False, help="Rebuild even if the catalog is unchanged."),
    push: bool = typer.Option(
        False, help="Upload the rebuilt index to the public server (`modal token new`)."
    ),
):
    """Rebuild everything if data.gov.cz has published a newer catalog. Safe to run from cron:
    deploy/weekly_app.py runs it every Sunday on Modal."""
    paths = Paths()
    current = _read_info(paths).get("catalog_published_at")
    try:
        latest = published_at()
    except httpx.HTTPError as e:
        # data.gov.cz down or misconfigured (2026-12-15: its new CDN served a *.azureedge.net
        # certificate and 404s): keep serving the catalog we have and try again next night.
        typer.echo(f"data.gov.cz unreachable ({e}); keeping the catalog of {current}.")
        if push and not _pushed(paths):
            _push_index(paths)
        raise typer.Exit(CATALOG_UNREACHABLE) from None
    if not force and current and current == latest:
        typer.echo(f"Catalog unchanged (published {current}).")
        if push and not _pushed(paths):  # the last push failed
            _push_index(paths)
        return
    typer.echo(f"Catalog published {latest} (had {current}); rebuilding …")
    ingest(skip_download=False)
    index(model=_read_info(paths).get("model", DEFAULT_MODEL))
    svc = _build_service(paths)
    places = svc.places(rebuild=True)
    typer.echo(f"Places: {len(places.places)}, valid from {places.valid_from}")
    figures = svc.area_data(rebuild=True)
    typer.echo(f"Area figures: {len(figures['values'])} territories")
    profile(limit=0, workers=3, retry_errors=False, keep_cache=False, upgrade=False)  # new ones
    # Then a few hundred older profiles a night, until all list their code-list values.
    profile(limit=UPGRADE_PER_NIGHT, workers=3, retry_errors=False, keep_cache=False, upgrade=True)
    try:
        warm(limit=WARM_COUNT, max_mb=WARM_MAX_MB, hosted_usage=push, days=30)
    except Exception as e:  # warming only saves callers time: never lose a refresh over it
        typer.echo(f"Warm copies not rebuilt: {e}")
    if push:
        _push_index(paths)


UPGRADE_PER_NIGHT = 500
CATALOG_UNREACHABLE = 75  # EX_TEMPFAIL: shows in `launchctl list` without a traceback
WARM_COUNT = 25
WARM_MAX_MB = 1500


def _warm_targets(svc: CatalogService, events: list[dict], limit: int) -> list[str]:
    """Distribution URLs worth having loaded before anyone asks: those queried most by real
    callers, then the tables area figures and the place register come from."""
    from collections import Counter

    from .areas import INDICATORS
    from .places import STRUCTURE_DATASET
    from .usage import is_probe

    counts: Counter[str] = Counter()
    for e in events:
        if e.get("tool") in {"query_data", "preview_data"} and e.get("ok") and not is_probe(e):
            ref = (e.get("args") or {}).get("distribution")
            try:
                counts[svc._catalog_url(ref)] += 1
            except Exception:  # no longer in the catalog
                continue
    urls = [u for u, _ in counts.most_common()]
    for dataset in [STRUCTURE_DATASET, *dict.fromkeys(i.dataset for i in INDICATORS)]:
        detail = svc.get(dataset)
        dists = getattr(detail, "distributions", None) or []
        if url := next((d.url for d in dists if d.access == "table"), None):
            urls.append(url)
    return list(dict.fromkeys(urls))[:limit]


@app.command()
def warm(
    limit: int = typer.Option(WARM_COUNT, help="How many distributions to keep loaded."),
    max_mb: int = typer.Option(WARM_MAX_MB, help="Stop adding copies past this many MB."),
    hosted_usage: bool = typer.Option(False, help="Rank by the public server's usage log."),
    days: int = typer.Option(30, help="Usage of the last N days."),
) -> None:
    """Load the most used distributions ahead of time into data/warm, which `refresh --push`
    ships with the index: a server that just woke up copies them instead of downloading."""
    import shutil
    from datetime import timedelta

    from .tables import DataError
    from .usage import read_events, usage_dir

    paths = Paths()
    svc = _build_service(paths)
    since = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    events = read_events(usage_dir(), since) if usage_dir().exists() else []
    if hosted_usage:
        events += _hosted_events(since)
    targets = _warm_targets(svc, events, limit)
    new = paths.root / "warm.tmp"
    shutil.rmtree(new, ignore_errors=True)
    new.mkdir(parents=True)
    used = 0
    for url in targets:
        try:
            size = svc.tables.export_seed(url, new)
        except DataError as e:
            typer.echo(f"  ✗ {url[:80]}: {str(e)[:80]}")
            continue
        if used + size > max_mb * 2**20:
            shutil.rmtree(new / svc.tables._dir(url).name, ignore_errors=True)
            typer.echo(f"  – {url[:80]}: over {max_mb} MB in all, left out")
            continue
        used += size
        typer.echo(f"  ✓ {url[:80]}  {size / 2**20:.0f} MB")
    shutil.rmtree(paths.warm, ignore_errors=True)
    new.rename(paths.warm)
    typer.echo(f"Warm copies: {len(list(paths.warm.iterdir()))}, {used / 2**20:.0f} MB")


def _oracle_host() -> str:
    """user@host of the always-on server on Oracle Cloud (deploy/oracle), or "" when there is
    none: then Modal is the only public server. From CZECH_DATA_AGENT_ORACLE_HOST, else from
    deploy/oracle/.env (git-ignored, written by deploy/oracle/wizard.sh) or the retry job's
    oracle.env in ~/Library/Application Support/czech-open-data."""
    import os

    key = "CZECH_DATA_AGENT_ORACLE_HOST"
    if value := os.environ.get(key):
        return value
    files = [
        Path(__file__).resolve().parents[2] / "deploy" / "oracle" / ".env",
        Path.home() / "Library" / "Application Support" / "czech-open-data" / "oracle.env",
    ]
    for env in files:
        for line in env.read_text().splitlines() if env.exists() else []:
            name, _, value = line.partition("=")
            if name.strip() == key:
                return value.strip().strip("'\"")
    return ""


def _hosted_events(since: str) -> list[dict]:
    """The usage log of the public servers: Modal's, plus the Oracle VM's when there is one."""
    import subprocess
    import tempfile

    from .usage import read_events

    events = []
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(
            ["uvx", "modal", "volume", "get", USAGE_VOLUME, "/", tmp, "--force"],
            check=True,
            capture_output=True,
        )
        events += read_events(Path(tmp), since)
    if host := _oracle_host():
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(
                ["rsync", "-a", f"{host}:{ORACLE_ROOT}/usage/", f"{tmp}/"],
                check=True,
                capture_output=True,
            )
            events += read_events(Path(tmp), since)
    return sorted(events, key=lambda e: e.get("ts", ""))


def _push_index(paths: Paths) -> None:
    """Upload the index to Modal and, when there is one, the Oracle VM. Modal keeps it too:
    the Worker falls back to Modal while the VM is down."""
    import subprocess
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    script = root / "deploy" / "push_index.py"
    cmd = ["uvx", "--with", "modal", "python", str(script), str(paths.root)]
    subprocess.run(cmd, cwd=root, check=True)
    if host := _oracle_host():
        oracle = root / "deploy" / "oracle" / "push_index.sh"
        subprocess.run([str(oracle), host, str(paths.root)], cwd=root, check=True)
    (paths.root / "pushed.txt").write_text(_read_info(paths).get("indexed_at", ""))


def _pushed(paths: Paths) -> bool:
    """Whether the public server has the index built here."""
    marker = paths.root / "pushed.txt"
    return marker.exists() and marker.read_text() == _read_info(paths).get("indexed_at", "")


@app.command()
def profile(
    limit: int = typer.Option(0, help="Profile at most this many entries (0: all)."),
    workers: int = typer.Option(4, help="Downloads in parallel."),
    retry_errors: bool = typer.Option(False, help="Try again entries whose download failed."),
    keep_cache: bool = typer.Option(False, help="Keep the downloaded files afterwards."),
    upgrade: bool = typer.Option(
        False, help="Also profile again entries profiled by older code (no code-list values)."
    ),
) -> None:
    """Download each queryable entry once and store its tables and columns (Data Profiles),
    so search results show them. Profiles already made are skipped."""
    import shutil
    from concurrent.futures import ThreadPoolExecutor, as_completed

    from .tables import DataError

    svc = CatalogService()
    targets = svc.profile_targets(retry_errors, upgrade)
    if limit:
        targets = targets[:limit]
    typer.echo(f"{len(targets)} entries to profile, {len(svc.profiles)} profiles so far")
    ok = failed = 0

    def one(url: str) -> str | None:
        try:
            svc.preview(url)
            return None
        except DataError as e:
            return str(e)
        finally:
            if not keep_cache:
                shutil.rmtree(svc.tables._dir(url), ignore_errors=True)

    started = time.time()
    with ThreadPoolExecutor(workers) as pool:
        futures = {pool.submit(one, url): entry for entry, url in targets}
        for i, future in enumerate(as_completed(futures), 1):
            error = future.result()
            ok, failed = ok + (error is None), failed + (error is not None)
            if error:
                typer.echo(f"  ✗ {futures[future][:70]}: {error[:90]}")
            if i % 25 == 0 or i == len(targets):
                rate = i / max(time.time() - started, 1e-9)
                typer.echo(f"{i}/{len(targets)}  ok {ok}  failed {failed}  ({rate:.1f}/s)")


USAGE_VOLUME = "czech-open-data-usage"  # deploy/modal_app.py writes the usage log here
ORACLE_ROOT = "/srv/czech-open-data"  # deploy/oracle/setup.sh
DATA_FILES = [
    "catalog.jsonl.gz",
    "entries.jsonl.gz",
    "snapshot-info.json",
    "places.json",
    "areas.json.gz",
    "profiles.jsonl",
    "changes.jsonl",
    "chroma/**",
]


@app.command()
def publish(
    code_ref: str = typer.Option("", help="Git commit to deploy (default: HEAD, must be pushed)."),
    upload_data: bool = typer.Option(
        False, help="Also upload the local index to the Hugging Face dataset (`hf auth login`)."
    ),
    dataset: str = typer.Option(
        "Hathoriel/czech-data-agent-index", help="Hugging Face dataset for the prebuilt index."
    ),
) -> None:
    """Deploy the public server on Modal (`modal token new`) with the given commit, and on the
    Oracle VM when CZECH_DATA_AGENT_ORACLE_HOST is set. Its data comes from `refresh --push`,
    so this is needed only when the code changes."""
    import os
    import subprocess
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    ref = code_ref or subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True)
    ref = ref.strip()
    pushed = subprocess.run(
        ["git", "branch", "-r", "--contains", ref], cwd=root, capture_output=True, text=True
    ).stdout.strip()
    if not pushed:
        raise typer.BadParameter(f"commit {ref[:8]} is not pushed to GitHub yet")

    data_ref = "main"
    if upload_data:
        from huggingface_hub import HfApi

        paths = Paths()
        missing = [f for f in DATA_FILES if "*" not in f and not (paths.root / f).exists()]
        if missing:
            raise typer.BadParameter(f"build these first: {', '.join(missing)}")
        api = HfApi()
        api.create_repo(dataset, repo_type="dataset", exist_ok=True)
        data = api.upload_folder(
            repo_id=dataset,
            repo_type="dataset",
            folder_path=paths.root,
            allow_patterns=DATA_FILES,
            delete_patterns=["chroma/**"],  # an old index must not mix with the new one
            commit_message=f"Index of {_read_info(paths).get('catalog_published_at', '?')}",
        )
        data_ref = data.oid
        typer.echo(f"Data: {dataset} @ {data_ref[:8]}")
    env = {**os.environ, "CODE_REF": ref, "DATA_REF": data_ref, "DATASET": dataset}
    # recreate: clients keep streams open for up to 10 minutes and only one container may run, so
    # with the default rolling strategy the new one waits for the old and every caller with it.
    # Calls in progress are retried on the new container.
    deploy = ["uvx", "modal", "deploy", "--strategy", "recreate", "deploy/modal_app.py"]
    subprocess.run(deploy, cwd=root, env=env, check=True)
    # Rolling here: a weekly run in progress finishes on the old version.
    subprocess.run(["uvx", "modal", "deploy", "deploy/weekly_app.py"], cwd=root, env=env, check=True)
    if host := _oracle_host():
        typer.echo(f"Oracle: installing {ref[:8]} on {host}")
        # A copy: the checkout inside may change the script while bash still reads it.
        installer = f"{ORACLE_ROOT}/app/deploy/oracle/install_code.sh"
        script = f"cp {installer} /tmp/install_code.sh && bash /tmp/install_code.sh {ref}"
        restart = "sudo systemctl restart czech-open-data"
        subprocess.run(["ssh", host, f"{script} && {restart}"], check=True)
    publish_worker()


WORKER = Path(__file__).resolve().parents[2] / "deploy" / "cloudflare"
PUBLIC_MCP_URL = "https://mcp.czech-open-data.workers.dev/mcp"


def write_worker_snapshot(desky: bool = True) -> Path:
    """deploy/cloudflare/static.json: the handshake, lists and landing page the Worker serves
    without waking Modal. Written from this code, so it matches what the server answers.
    desky=False keeps the committed answers of the úřední desky server."""
    import json

    from .hosting import static_responses

    path = WORKER / "static.json"
    snapshot = static_responses(PUBLIC_MCP_URL)
    snapshot["desky"] = (
        _desky_snapshot() if desky else json.loads(path.read_text(encoding="utf-8"))["desky"]
    )
    path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=1, sort_keys=True) + "\n")
    return path


def _desky_snapshot() -> dict:
    """The same answers for the úřední desky server (/uredni-desky/mcp), from its checkout
    (UREDNI_DESKY_REPO, default ../uredni-desky): its package is not a dependency of this one,
    so they come from `uv run --with-editable` in a separate process."""
    import json
    import os
    import subprocess

    repo = Path(os.environ.get("UREDNI_DESKY_REPO", WORKER.parents[2] / "uredni-desky"))
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    if (ref := os.environ.get("DESKY_REF")) and not head.startswith(ref):
        typer.echo(f"Warning: {repo} is at {head[:8]}, the deploy uses DESKY_REF {ref[:8]}")
    script = (
        "import json; from czech_data_agent.hosting import mcp_snapshot; "
        "from uredni_desky.server import mcp; print(json.dumps(mcp_snapshot(mcp)))"
    )
    out = subprocess.check_output(
        ["uv", "run", "--with-editable", str(repo), "python", "-c", script],
        cwd=WORKER.parents[1],
        text=True,
    )
    return json.loads(out)


@app.command("snapshot")
def snapshot() -> None:
    """Rewrite deploy/cloudflare/static.json after a change to a tool or the instructions,
    without deploying; tests/test_hosting.py checks it is current."""
    typer.echo(f"Snapshot: {write_worker_snapshot(desky=False)}")


@app.command("publish-worker")
def publish_worker() -> None:
    """Deploy the Cloudflare Worker (`npx wrangler login`) with a fresh snapshot of the static
    answers; `publish` runs this after every Modal deploy."""
    import subprocess

    typer.echo(f"Snapshot: {write_worker_snapshot()}")
    subprocess.run(["npx", "wrangler", "deploy"], cwd=WORKER, check=True)


def _build_service(paths: Paths | None = None) -> CatalogService:
    """For build steps: ČSÚ's full tables run to hundreds of MB, more than a tool call may
    spend on a download, so allow 30 minutes."""
    from dataclasses import replace

    svc = CatalogService(paths or Paths())
    svc.tables.limits = replace(
        svc.tables.limits, download_timeout_s=1800, listing_timeout_s=1800, total_timeout_s=3600
    )
    return svc


@app.command()
def areas() -> None:
    """Extract the key figures of every place from ČSÚ tables, for area_report."""
    svc = _build_service()
    started = time.time()
    data = svc.area_data(rebuild=True)
    typer.echo(
        f"{len(data['values'])} territories, {len(data['indicators'])} indicators "
        f"in {time.time() - started:.0f} s → {svc.paths.areas}"
    )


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
def ask(
    question: str = typer.Argument(None, help="Omit for an interactive conversation."),
    model: str = typer.Option("claude-opus-5-5", help="Claude model for the agent."),
    effort: str = typer.Option("medium", help="low | medium | high | xhigh | max"),
    mcp_url: str = typer.Option(
        None, help="Remote MCP server, e.g. https://mcp.czech-open-data.workers.dev/mcp."
    ),
) -> None:
    """Answer a question with the LangGraph agent (needs ANTHROPIC_API_KEY)."""
    import asyncio

    from .agent import Agent

    def show(node: str, message) -> None:
        for call in getattr(message, "tool_calls", None) or []:
            args = json.dumps(call["args"], ensure_ascii=False)
            typer.secho(f"  → {call['name']} {args[:160]}", fg="cyan")
        if node == "tools" and getattr(message, "status", "") == "error":
            typer.secho(f"  ✗ {str(message.content)[:160]}", fg="yellow")

    async def main() -> None:
        async with await Agent.connect(model, effort, mcp_url) as agent:
            pending = question
            while True:
                if not pending:
                    pending = typer.prompt("\n?", default="", show_default=False)
                    if not pending:
                        return
                answer = await agent.ask(pending, thread="cli", on_step=show)
                typer.echo(f"\n{answer.text}\n")
                typer.secho(
                    f"{answer.steps} steps, {len(answer.tool_calls)} tool calls, "
                    f"{answer.input_tokens:,} in / {answer.output_tokens:,} out tokens",
                    dim=True,
                )
                if question:
                    return
                pending = None

    asyncio.run(main())


@app.command("evaluate-agent")
def evaluate_agent(
    model: str = typer.Option("claude-opus-5-5"),
    effort: str = typer.Option("medium"),
    limit: int = typer.Option(None, help="Only the first N questions."),
) -> None:
    """Run the agent on eval/answer_questions.json and grade the answers (costs API tokens)."""
    import asyncio

    from .agent import Agent
    from .answer_eval import evaluate, load_cases

    cases = load_cases()[:limit]

    def show(g) -> None:
        mark = "✓" if g.correct else "✗"
        typer.echo(
            f"{mark} {g.case.question[:70]:<70} {g.seconds:5.0f}s {len(g.answer.tool_calls):2d} calls"
            f"  source={'yes' if g.source_used else 'no '}"
            + (f"  missing={g.missing}" if g.missing else "")
        )

    async def main():
        async with await Agent.connect(model, effort) as agent:
            return await evaluate(agent, cases, on_case=show)

    results = asyncio.run(main())
    n = len(results)
    tokens_in = sum(g.answer.input_tokens for g in results)
    tokens_out = sum(g.answer.output_tokens for g in results)
    typer.echo(
        f"\n{model} ({effort}): correct {sum(g.correct for g in results)}/{n}, "
        f"right source {sum(g.source_used for g in results)}/{n}, "
        f"{sum(len(g.answer.tool_calls) for g in results) / n:.1f} tool calls and "
        f"{sum(g.seconds for g in results) / n:.0f} s per question, "
        f"{tokens_in:,} in / {tokens_out:,} out tokens"
    )


@app.command()
def stats(
    days: int = typer.Option(30, help="Only the last N days."),
    hosted: bool = typer.Option(False, help="Read the public server's log from its Modal volume."),
    as_json: bool = typer.Option(False, "--json", help="Print the summary as JSON."),
    with_probes: bool = typer.Option(
        False, help="Count calls by directory crawlers and checkers as usage too."
    ),
    exclude_caller: list[str] = typer.Option(  # noqa: B008
        [], help="Leave out a caller id (as `Callers` lists them), e.g. your own smoke tests."
    ),
) -> None:
    """What agents did with the tools, and what they said in agent_feedback. Calls by
    crawlers and checkers are counted apart; see `Callers` to spot and exclude your own."""
    from datetime import timedelta

    from .usage import read_events, summarize, usage_dir

    since = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    events = _hosted_events(since) if hosted else read_events(usage_dir(), since)
    s = summarize(events, include_probes=with_probes, exclude_callers=exclude_caller)
    if as_json:
        typer.echo(json.dumps(s, ensure_ascii=False, indent=2, default=str))
        return
    if not events:
        typer.echo("No usage events yet.")
        return
    typer.echo(
        f"{s['period'][0][:16]} → {s['period'][1][:16]}   "
        f"{s['tool_calls']} tool calls, {s['sessions']} sessions, {s['callers']} callers"
    )
    typer.echo("\nTool                calls  errors   p50 ms   p95 ms")
    for tool, t in s["per_tool"].items():
        typer.echo(f"{tool:<18} {t['calls']:>6} {t['errors']:>7} {t['p50_ms']:>8} {t['p95_ms']:>8}")

    def block(title: str, rows: list) -> None:
        if rows:
            typer.echo(f"\n{title}")
            for key, n in rows:
                typer.echo(f"  {n:>4}  {key if isinstance(key, str) else ' · '.join(key)}")

    if s["probe_calls"] and not with_probes:
        typer.echo(
            f"\n(left out: {s['probe_calls']} calls by crawlers and checkers, --with-probes)"
        )
    typer.echo("\nCallers (hashed IP)       calls  main client")
    for caller, n, client in s["top_callers"]:
        typer.echo(f"  {caller:<22} {n:>6}  {client[:60]}")
    block("Clients", s["clients"])
    block("Top searches", s["top_searches"])
    block("Searches with no result", s["empty_searches"])
    block("Most queried distributions", s["top_queried"])
    block("Most common errors", s["top_errors"])
    share = f", {s['feedback_share']:.0%} of sessions" if s["feedback_share"] is not None else ""
    typer.echo(f"\nFeedback: {s['feedback_count']}{share}, avg rating {s['avg_rating']}")
    block("Outcomes", s["outcomes"])
    for f in s["recent_feedback"]:
        typer.echo(f"  [{f['ts'][:16]}] {f.get('outcome')} {f.get('rating')}/5  {f.get('task')}")
        for key in ("problems", "suggestion"):
            if f.get(key):
                typer.echo(f"      {key}: {f[key]}")


@app.command()
def serve(
    http: bool = typer.Option(False, help="Serve streamable HTTP on /mcp (remote clients)."),
) -> None:
    """Run the MCP server: stdio for local clients, --http for remote ones."""
    from .server import run

    run(http=http)


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    app()
