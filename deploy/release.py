"""Deploy what was merged, but only when it works; otherwise put the last good version back.

    python3 deploy/release.py <checkout of uredni-desky> [--force] [--staging-only]

Run by .github/workflows/deploy.yml from this repo's checkout. Stops when neither server's code
changed since the last good release. Otherwise: tests of both repos → a staging copy on Modal →
check_live.py on it → production → check_live.py on the public address → on a problem the last good
pair of commits is deployed again (Modal's own rollback needs a paid plan) and checked.

GitHub remembers the releases as deployments of the environment "production". A failure opens an
issue labelled `deploy-failed`; the next good release closes it. The same pair of commits gets
MAX_TRIES attempts, then waits for a new commit.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

from check_live import PUBLIC, problems

ROOT = Path(__file__).resolve().parents[1]
REPO = "Hathoriel/czech-data-agent"
LABEL = "deploy-failed"
MAX_TRIES = 2
STAGING = "czech-open-data-staging"
STAGING_URL = "https://lukas-kotol--czech-open-data-staging.us-east.modal.run"
SNAPSHOT_TEST = "tests/test_hosting.py::test_worker_snapshot_matches_the_server"  # publish renews it
# What a release is made of; static.json is written by the release itself.
SERVED = {"czech": ["src", "deploy/modal_app.py", "deploy/weekly_app.py", "deploy/cloudflare",
                    "pyproject.toml", "uv.lock", ":!deploy/cloudflare/static.json"],
          "desky": ["src", "pyproject.toml"]}


class Failed(Exception):
    pass


def out(*cmd: str, cwd: Path = ROOT) -> str:
    return subprocess.run(cmd, cwd=cwd, check=True, text=True, capture_output=True).stdout.strip()


def step(what: str, cmd: list[str], cwd: Path, env: dict | None = None) -> None:
    """Run, show the output and keep its end for the issue."""
    print(f"::group::{what}", flush=True)
    p = subprocess.Popen(cmd, cwd=cwd, env={**os.environ, **(env or {})}, text=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    lines = []
    for line in p.stdout:
        print(line, end="", flush=True)
        lines.append(line)
    print("::endgroup::", flush=True)
    if p.wait():
        raise Failed(f"{what} failed:\n{''.join(lines)[-3000:]}")


def api(path: str, data: dict | None = None):
    cmd = ["gh", "api", f"repos/{REPO}/{path}"]
    if data is not None:
        cmd += ["--method", "POST", "--input", "-"]
    p = subprocess.run(cmd, input=json.dumps(data) if data is not None else None, check=True,
                       text=True, capture_output=True)
    return json.loads(p.stdout)


def history() -> list[tuple[dict, str]]:
    """Releases from the newest: the commits and how it ended."""
    return [(d["payload"], next((s["state"] for s in api(f"deployments/{d['id']}/statuses")), "none"))
            for d in api("deployments?environment=production&per_page=30")]


def record(refs: dict, state: str, note: str) -> None:
    made = api("deployments", {"ref": refs["czech"], "environment": "production", "auto_merge": False,
                               "required_contexts": [], "payload": refs, "description": note[:140]})
    api(f"deployments/{made['id']}/statuses", {"state": state, "description": note[:140],
                                               "auto_inactive": False, "log_url": run_url()})


def run_url() -> str:
    return f"https://github.com/{REPO}/actions/runs/{os.environ.get('GITHUB_RUN_ID', '')}"


def plan(past: list[tuple[dict, str]], new: dict, changed, force: bool) -> tuple[dict | None, str | None]:
    """The last good release and why there is nothing to do (None: go on)."""
    good = next((refs for refs, state in past if state == "success"), None)
    if force:
        return good, None
    if good and not any(changed(name, good[name], new[name]) for name in new):
        return good, "nothing new to deploy"
    if sum(refs == new and state == "failure" for refs, state in past) >= MAX_TRIES:
        return good, f"this version failed {MAX_TRIES} times, waiting for a new commit"
    return good, None


def release_id(refs: dict) -> str:
    """As deploy/modal_app.py sends it in X-Release."""
    return f"{refs['czech'][:12]}-{refs['desky'][:12]}"


class Release:
    def __init__(self, desky: Path) -> None:
        self.repos = {"czech": ROOT, "desky": desky}
        self.new = {name: out("git", "rev-parse", "HEAD", cwd=repo) for name, repo in self.repos.items()}

    def changed(self, name: str, old: str, new: str) -> bool:
        return bool(out("git", "diff", "--name-only", old, new, "--", *SERVED[name], cwd=self.repos[name]))

    def test(self) -> None:
        for name, repo in self.repos.items():
            skip = ["--deselect", SNAPSHOT_TEST] if name == "czech" else []
            step(f"{name}: install", ["uv", "sync", "--frozen", "-q"], repo)
            step(f"{name}: tests", ["uv", "run", "--frozen", "pytest", "-q", *skip], repo)

    def staging(self) -> None:
        env = {"MODAL_APP_NAME": STAGING, "CODE_REF": self.new["czech"], "DESKY_REF": self.new["desky"]}
        try:
            step("staging: deploy", ["uvx", "modal", "deploy", "deploy/modal_app.py"], ROOT, env)
            if bad := problems(STAGING_URL, release_id(self.new)):
                raise Failed("The staging copy does not work:\n" + "\n".join(bad))
        finally:
            subprocess.run(["uvx", "modal", "app", "stop", "--yes", STAGING], check=False)

    def production(self, refs: dict) -> None:
        """Deploys from checkouts of exactly these commits."""
        for name, repo in self.repos.items():
            out("git", "checkout", "-q", "--force", refs[name], cwd=repo)
        env = {"DESKY_REF": refs["desky"], "UREDNI_DESKY_REPO": str(self.repos["desky"])}
        step("production: deploy", ["uv", "run", "--frozen", "czech-data-agent", "publish",
                                    "--code-ref", refs["czech"]], ROOT, env)

    def check(self, refs: dict | None) -> list[str]:
        return problems(PUBLIC, release_id(refs) if refs else None)


def ship(r, good: dict | None, staging_only: bool = False) -> str | None:
    """Returns what went wrong, with what became of production; None when released."""
    try:
        r.test()
        r.staging()
    except Failed as error:
        return f"Not deployed, production still runs the previous version.\n\n{error}"
    if staging_only:
        return None
    try:
        r.production(r.new)
        if not (bad := r.check(r.new)):
            return None
        reason = "Production did not work after the deploy:\n" + "\n".join(bad)
    except Failed as error:
        reason = str(error)
    if good is None:
        return f"PRODUCTION MAY BE DOWN: there is no earlier good release to go back to.\n\n{reason}"
    try:
        r.production(good)
        bad = r.check(None)  # releases older than X-Release do not name themselves
    except Failed as error:
        bad = [str(error)]
    if bad:
        return "PRODUCTION MAY BE DOWN: going back failed too.\n\n" + "\n".join(bad) + f"\n\nThe cause:\n{reason}"
    return f"Rolled back, production works on the previous version.\n\n{reason}"


def report(refs: dict, good: dict | None, problem: str) -> None:
    def compare(name: str, repo: str) -> str:
        if not good:
            return f"- {name}: {refs[name][:12]}"
        return f"- {name}: https://github.com/Hathoriel/{repo}/compare/{good[name][:12]}...{refs[name][:12]}"

    headline, _, details = problem.partition("\n\n")
    body = (f"{headline}\n\n{compare('czech', 'czech-data-agent')}\n{compare('desky', 'uredni-desky')}\n\n"
            f"```text\n{details.replace('```', chr(39) * 3)[-5000:]}\n```\n\n[Log]({run_url()})\n")
    subprocess.run(["gh", "label", "create", LABEL, "-R", REPO, "--color", "b60205", "--force"], check=True)
    if numbers := open_issues():
        cmd = ["gh", "issue", "comment", str(numbers[0]), "-R", REPO, "--body-file", "-"]
    else:
        cmd = ["gh", "issue", "create", "-R", REPO, "--title", f"Deploy failed: {release_id(refs)}",
               "--label", LABEL, "--body-file", "-"]
    subprocess.run(cmd, input=body, text=True, check=True)


def open_issues() -> list[int]:
    return [i["number"] for i in json.loads(
        out("gh", "issue", "list", "-R", REPO, "--label", LABEL, "--json", "number"))]


def main(desky: Path, force: bool, staging_only: bool) -> int:
    r = Release(desky)
    good, stop = plan(history(), r.new, r.changed, force or staging_only)
    print(f"new {release_id(r.new)}, running {release_id(good) if good else 'unknown'}")
    if stop:
        print(f"::notice::{stop}")
        return 0
    problem = ship(r, good, staging_only)
    if staging_only:
        print(problem or "staging works")
        return int(problem is not None)
    record(r.new, "failure" if problem else "success", (problem or "released").partition("\n")[0])
    if problem:
        print(f"::error::{problem.partition(chr(10))[0]}")
        report(r.new, good, problem)
        return 1
    for number in open_issues():
        out("gh", "issue", "close", str(number), "-R", REPO, "--comment",
            f"Released {release_id(r.new)}: {run_url()}")
    print(f"::notice::released {release_id(r.new)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]).resolve(), "--force" in sys.argv, "--staging-only" in sys.argv))
