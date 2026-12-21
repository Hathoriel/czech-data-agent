"""Do both MCP servers answer real questions? Used before and after a deploy (release.py).

    python3 deploy/check_live.py [base address] [--release CZECH-DESKY]

Calls only tools that answer from the servers' own data: a publisher's outage must not look like
a bad release. With --release the answers must come from that build, not from an old container.
"""

import json
import sys
import time
import urllib.error
import urllib.request

PUBLIC = "https://mcp.czech-open-data.workers.dev"
CZECH, DESKY = "/mcp", "/uredni-desky/mcp"
CLIENT = "deploy-checker/1.0"  # the feedback triage leaves out clients named like this
TRIES, WAIT_S = 4, 20  # the first call may wait for a cold start


def _has(*path):
    """The value at the path is there and not empty."""

    def check(answer) -> bool:
        for key in path:
            answer = answer[key]
        return bool(answer)

    return check


# server, tool, arguments, what a good answer looks like
CHECKS = [
    (CZECH, "catalog_info", {}, lambda a: a["datasets"] > 10_000),
    (CZECH, "search_datasets", {"query": "počet obyvatel obcí", "limit": 3}, _has("result", 0, "title")),
    (CZECH, "resolve_place", {"name": "Brno"}, bool),
    (CZECH, "area_report", {"place": "Brno"}, _has("figures", 0, "value")),
    (DESKY, "search_notices", {"query": "prodej pozemku", "limit": 3}, _has("notices", 0, "title")),
    (DESKY, "search_notices", {"query": "uzavírka silnice", "place": "Brno", "radius_km": 30, "limit": 3},
     _has("notices", 0, "title")),
    (DESKY, "list_boards", {"place": "Brno"}, _has("boards", 0, "office")),
]


def post(url: str, method: str, params: dict) -> tuple[dict, str | None]:
    """The JSON-RPC result and the build that answered."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "User-Agent": CLIENT}
    with urllib.request.urlopen(urllib.request.Request(url, body, headers), timeout=180) as r:
        text, release = r.read().decode(), r.headers.get("X-Release")
    if text.startswith(("event:", "data:")):
        text = next(line[5:] for line in text.splitlines() if line.startswith("data:"))
    message = json.loads(text)
    if "error" in message:
        raise ValueError(f"error {message['error']}")
    return message["result"], release


def call(url: str, tool: str, args: dict, good, release: str | None, post=post) -> None:
    result, served_by = post(url, "tools/call", {"name": tool, "arguments": args})
    if result.get("isError"):
        raise ValueError(f"tool error: {json.dumps(result.get('content'), ensure_ascii=False)[:400]}")
    answer = result.get("structuredContent")
    if answer is None:
        answer = json.loads(result["content"][0]["text"])
    try:
        fine = good(answer)
    except (KeyError, IndexError, TypeError):
        fine = False
    if not fine:
        raise ValueError(f"unexpected answer: {json.dumps(answer, ensure_ascii=False)[:400]}")
    if release and served_by != release:
        raise ValueError(f"answered by build {served_by}, expected {release}")


def problems(base: str, release: str | None = None, post=post, wait_s: float = WAIT_S) -> list[str]:
    """What does not work, one line each; every check gets several tries."""
    checks = [(f"{path} {tool}", lambda p=path, t=tool, a=args, g=good: call(base + p, t, a, g, release, post))
              for path, tool, args, good in CHECKS]
    checks += [(f"{path} tools/list", lambda p=path: _tools(base, p, post)) for path in (CZECH, DESKY)]
    out = []
    for name, check in checks:
        for attempt in range(TRIES):
            try:
                check()
                print(f"ok   {name}", flush=True)
                break
            except (OSError, ValueError, KeyError, StopIteration) as error:
                last = f"{name}: {error}"
                print(f"try {attempt + 1} {last}", flush=True)
                if attempt < TRIES - 1:
                    time.sleep(wait_s)
        else:
            out.append(last)
            if len(out) == 2:  # broken for good; do not keep callers waiting for a rollback
                break
    return out


def _tools(base: str, path: str, post) -> None:
    listed = {t["name"] for t in post(base + path, "tools/list", {})[0]["tools"]}
    needed = {tool for server, tool, _, _ in CHECKS if server == path} | {"agent_feedback"}
    if missing := needed - listed:
        raise ValueError(f"missing tools: {', '.join(sorted(missing))}")


if __name__ == "__main__":
    args = sys.argv[1:]
    build = args.pop(args.index("--release") + 1) if "--release" in args else None
    bases = [a for a in args if a != "--release"]
    sys.exit("\n".join(problems(bases[0] if bases else PUBLIC, build)) or None)
