"""Upload a locally built index to the public server: `czech-data-agent refresh --push` runs it.

Usage: uvx --with modal python deploy/push_index.py DATA_DIR

The files go into a new version folder of the `czech-open-data-index` volume, then CURRENT is
pointed at it (the same layout `refresh_data` in modal_app.py writes). Server containers copy
the current version when they start, so the next cold start serves the new index.
"""

import fnmatch
import io
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import modal

BATCH_BYTES = 50_000_000
ATTEMPTS = 5
VERSIONS_KEPT = 2  # the newest and the one before, for a container that started just before
SKIP = ("nkod.trig", "cache", "usage", "pushed.txt", "*.part", "*.tmp", "*.log", ".DS_Store")


def _skipped(rel: Path) -> bool:
    return any(fnmatch.fnmatch(part, pattern) for part in rel.parts for pattern in SKIP)


def _groups(files: list[Path]) -> list[list[Path]]:
    """Batches of about BATCH_BYTES: one ~400 MB batch kept losing its connection."""
    groups: list[list[Path]] = [[]]
    size = 0
    for path in files:
        if groups[-1] and size + path.stat().st_size > BATCH_BYTES:
            groups.append([])
            size = 0
        groups[-1].append(path)
        size += path.stat().st_size
    return groups


def _upload(volume: modal.Volume, group: list[Path], data: Path, name: str) -> None:
    for attempt in range(1, ATTEMPTS + 1):
        try:
            with volume.batch_upload(force=True) as batch:  # force: a retry rewrites a part
                for path in group:
                    batch.put_file(str(path), f"/{name}/{path.relative_to(data)}")
            return
        except Exception as e:  # Modal raises grpclib and its own errors for a lost link
            if attempt == ATTEMPTS:
                raise
            print(f"Upload of {len(group)} files failed ({type(e).__name__}), retrying")
            time.sleep(10 * attempt)


def main(data: Path) -> None:
    if not (data / "snapshot-info.json").exists() or not (data / "chroma").is_dir():
        sys.exit(f"{data} holds no built index")
    volume = modal.Volume.from_name("czech-open-data-index")
    name = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    files = [
        p for p in sorted(data.rglob("*")) if p.is_file() and not _skipped(p.relative_to(data))
    ]
    for group in _groups(files):
        _upload(volume, group, data, name)
    # The version is complete before CURRENT names it.
    with volume.batch_upload(force=True) as batch:
        batch.put_file(io.BytesIO(name.encode()), "/CURRENT")
    versions = sorted(
        e.path for e in volume.listdir("/") if e.type == modal.volume.FileEntryType.DIRECTORY
    )
    for old in versions[:-VERSIONS_KEPT]:
        volume.remove_file(old, recursive=True)
    size = sum(p.stat().st_size for p in files) / 1e6
    print(f"Pushed {name}: {len(files)} files, {size:.0f} MB")


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
