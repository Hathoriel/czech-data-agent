import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "deploy"))
import check_live
import release

OLD, NEW = {"czech": "a" * 40, "desky": "b" * 40}, {"czech": "c" * 40, "desky": "b" * 40}


def changed(name, old, new):
    return old != new


def test_plan_deploys_only_new_code_and_gives_up_on_a_version_that_keeps_failing():
    assert release.plan([(OLD, "success")], OLD, changed, False)[1] == "nothing new to deploy"
    assert release.plan([(OLD, "success")], NEW, changed, False) == (OLD, None)
    once = [(NEW, "failure"), (OLD, "success")]
    assert release.plan(once, NEW, changed, False) == (OLD, None)
    assert "waiting" in release.plan([(NEW, "failure"), *once], NEW, changed, False)[1]
    assert release.plan([(NEW, "failure"), *once], NEW, changed, True) == (OLD, None)


class Fake:
    """Production breaks with the versions in `bad`."""

    new = NEW

    def __init__(self, bad=(), staging_error=None):
        self.bad, self.staging_error, self.deployed = bad, staging_error, []

    def test(self):
        pass

    def staging(self):
        if self.staging_error:
            raise release.Failed(self.staging_error)

    def production(self, refs):
        self.deployed.append(refs)

    def check(self, refs):
        return ["search broken"] if self.deployed[-1] in self.bad else []


def test_a_good_version_is_released():
    r = Fake()
    assert release.ship(r, OLD) is None
    assert r.deployed == [NEW]


def test_a_version_that_fails_on_staging_never_reaches_production():
    r = Fake(staging_error="no module named x")
    assert release.ship(r, OLD).startswith("Not deployed")
    assert r.deployed == []


def test_a_version_that_breaks_production_is_rolled_back():
    r = Fake(bad=[NEW])
    problem = release.ship(r, OLD)
    assert problem.startswith("Rolled back") and "search broken" in problem
    assert r.deployed == [NEW, OLD]


def test_a_failed_rollback_is_said_loudly():
    assert release.ship(Fake(bad=[NEW, OLD]), OLD).startswith("PRODUCTION MAY BE DOWN")
    assert release.ship(Fake(bad=[NEW]), None).startswith("PRODUCTION MAY BE DOWN")


def answers(release_name="r1", **broken):
    def post(url, method, params):
        if method == "tools/list":
            return {"tools": [{"name": t} for _, t, _, _ in check_live.CHECKS] + [{"name": "agent_feedback"}]}, None
        good = {"datasets": 29_000, "result": [{"title": "x"}], "figures": [{"value": 1}],
                "notices": [{"title": "x"}], "boards": [{"office": "x"}]}
        return {"structuredContent": good, **broken.get(params["name"], {})}, release_name
    return post


@pytest.mark.parametrize("broken", [
    {"search_notices": {"isError": True, "content": [{"text": "no such table"}]}},
    {"search_notices": {"structuredContent": {"notices": []}}},
    {"area_report": {"structuredContent": None, "content": [{"text": json.dumps({"figures": []})}]}},
])
def test_check_finds_errors_and_empty_answers(broken):
    assert check_live.problems("http://x", post=answers(), wait_s=0) == []
    assert next(iter(broken)) in check_live.problems("http://x", post=answers(**broken), wait_s=0)[0]


def test_check_wants_the_new_build_to_answer():
    assert check_live.problems("http://x", "r1", answers(), 0) == []
    assert "answered by build r1" in check_live.problems("http://x", "r2", answers(), 0)[0]
