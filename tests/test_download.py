import httpx
import pytest

from czech_data_agent.catalog import download_dump

BODY = bytes(range(256)) * 400  # 100 KiB
LAST_MODIFIED = "Sun, 13 Dec 2026 18:22:50 GMT"


class _Cut(httpx.SyncByteStream):
    """Sends `data`, then drops the connection the way data.gov.cz does."""

    def __init__(self, data: bytes):
        self.data = data

    def __iter__(self):
        yield self.data
        raise httpx.RemoteProtocolError("peer closed connection without sending complete message")


def _server(cut_every: int, honour_range: bool = True, cuts: int = 10**6):
    """Serves BODY; the first `cuts` responses stop after `cut_every` bytes."""
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        rng = request.headers.get("range")
        seen.append(rng)
        start = int(rng.removeprefix("bytes=").rstrip("-")) if rng and honour_range else 0
        rest = BODY[start:]
        headers = {"last-modified": LAST_MODIFIED, "content-length": str(len(rest))}
        status = 206 if start else 200
        if start:
            headers["content-range"] = f"bytes {start}-{len(BODY) - 1}/{len(BODY)}"
        if len(rest) > cut_every and len(seen) <= cuts:
            return httpx.Response(status, headers=headers, stream=_Cut(rest[:cut_every]))
        return httpx.Response(status, headers=headers, content=rest)

    return handler, seen


def test_resumes_where_the_connection_dropped(tmp_path):
    handler, seen = _server(cut_every=30_000)
    dest = tmp_path / "nkod.trig"
    client = httpx.Client(transport=httpx.MockTransport(handler))

    assert download_dump(dest, client=client, pause=0) == LAST_MODIFIED

    assert dest.read_bytes() == BODY
    assert not dest.with_suffix(".trig.part").exists()
    assert seen[0] is None and seen[1] == "bytes=30000-"  # continued, not restarted


def test_starts_over_when_the_server_ignores_the_range(tmp_path):
    # A 200 to a ranged request (e.g. the dump was republished: If-Range) sends it whole.
    handler, seen = _server(cut_every=30_000, honour_range=False, cuts=1)
    dest = tmp_path / "nkod.trig"
    client = httpx.Client(transport=httpx.MockTransport(handler))

    download_dump(dest, client=client, pause=0)

    assert dest.read_bytes() == BODY
    assert seen == [None, "bytes=30000-"]


def test_ignores_a_part_file_left_by_an_earlier_run(tmp_path):
    handler, seen = _server(cut_every=len(BODY) + 1)
    dest = tmp_path / "nkod.trig"
    (tmp_path / "nkod.trig.part").write_bytes(b"bytes of an older dump")
    client = httpx.Client(transport=httpx.MockTransport(handler))

    download_dump(dest, client=client, pause=0)

    assert dest.read_bytes() == BODY
    assert seen == [None]


def test_gives_up_after_the_last_attempt(tmp_path):
    handler, seen = _server(cut_every=10)
    client = httpx.Client(transport=httpx.MockTransport(handler))

    with pytest.raises(httpx.RemoteProtocolError):
        download_dump(tmp_path / "nkod.trig", client=client, attempts=3, pause=0)

    assert len(seen) == 3
    assert not (tmp_path / "nkod.trig").exists()
