"""F05 rule-3 strengthener: the cheap checks of the loop signatures and defaults, repeated.

See test_f04_rule3_repeat.py for why: the mutation harness runs the tests that reach a line in a different order for
each mutant and stops after a wall-clock budget, so one cheap test that would kill a mutant can sit behind slow ones.
Each repeat is an independent test that runs the functions and checks their annotations, signatures and defaults.
"""
from __future__ import annotations

import inspect
import os
import subprocess
import time
import typing
from pathlib import Path

import pytest

from tanishi.core_state import predictions as P
from tanishi.loop import land as L
from tanishi.loop import runner as R
from tanishi.loop import sitewatch as S
from tanishi.loop import workspace as W

REPEATS = range(24)


@pytest.fixture(scope="module")
def repo(tmp_path_factory):
    root = tmp_path_factory.mktemp("repeat") / "repo"
    root.mkdir()
    (root / "a.txt").write_text("a\n")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.org", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.org"}
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "base"]):
        subprocess.run(["git", *args], cwd=root, env=env, check=True, capture_output=True)
    return root


def _bare():
    obj = object.__new__(R.LoopRunner)
    obj.need = None
    obj.seeds, obj.confirm_seeds = [1, 2, 3], [4, 5]
    return obj


@pytest.mark.parametrize("n", REPEATS)
def test_repeat_runner_signatures_and_defaults(n, repo, tmp_path):
    kw = {"repo": repo, "analyst": len, "proposer": len, "unit_tests": len, "regression": len, "scorer": len,
          "sealed": len, "practice_tasks": ["p-1"], "frontier_tasks": ["f-1"], "seeds": [1, 2, 3, 4, 5],
          "confirm_seeds": [6, 7, 8, 9, 10]}
    assert R.LoopRunner(**kw).repo == repo.resolve()
    with pytest.raises(TypeError):
        R.LoopRunner(repo, **{k: v for k, v in kw.items() if k != "repo"})
    with pytest.raises(TypeError):
        R._task_list("t", [], True)
    res = R.LoopResult(accepted=True, reason="r", run_id="x")
    assert (res.human_minutes, res.cost) == (0.0, 0.0)
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "f.txt").write_text("f")
    obj = _bare()
    run = R._Run(run_id="x", failure={})
    run.parent_sha = W.digest(W.manifest(ws))
    assert obj._expected(run, "parent") == run.parent_sha
    obj._check_unchanged(run, ws, run.parent_sha, "the parent")
    obj._untouched(run, "parent", ws, "before")
    obj._site(run, "before", deep=False)
    with pytest.raises(TypeError):
        obj._site(run, "before", True)
    obj.confirm_seeds = [4, 5]
    obj._check_ledger = lambda r, conn: None
    lacking = R._Run(run_id="y", failure={})
    lacking.stage = "gate"
    with pytest.raises(R._Rejected, match="lacks paired scores"):
        obj._decide(lacking, None, {}, {})
    for fn in (R.LoopRunner.__init__, R.LoopRunner._check_unchanged, R.LoopRunner._decide, R.LoopRunner._land,
               R.LoopRunner._expected, R.LoopRunner._untouched, R.LoopRunner._site, R._task_list):
        typing.get_type_hints(fn, localns=vars(R))
    kinds = {k: v.kind for k, v in inspect.signature(R.LoopRunner.__init__).parameters.items() if k != "self"}
    assert set(kinds.values()) == {inspect.Parameter.KEYWORD_ONLY}
    site = inspect.signature(R.LoopRunner._site).parameters["deep"]
    assert site.kind is inspect.Parameter.KEYWORD_ONLY and site.default is False


@pytest.mark.parametrize("n", REPEATS)
def test_repeat_workspace_land_and_sitewatch_signatures(n, tmp_path):
    (item,) = W.describe([W.Change("big.txt", "add", W.Entry(W.MODE_FILE, b"a" * 20001))])
    assert len(item["text"]) == 20000 and item["clipped"] == 1
    assert inspect.signature(W.describe).parameters["max_chars"].default == 20000
    assert L._env()["LC_ALL"] == "C" and L.show(tmp_path, "HEAD:x") is None
    for fn in (L._env, L.git, L.show, P._resolve, W.describe, S.SiteWatch._accept, S.SiteWatch.problems,
               S.SiteWatch._add, S.SiteWatch._changed):
        typing.get_type_hints(fn)
    w = S.SiteWatch()
    w._accept(b'{"deep": ["/tmp/tanishi-rep-a"]}')
    assert Path("/tmp/tanishi-rep-a").resolve() in w.deep
    w.since = time.time_ns() + 10**12
    assert w.problems(deep=False) == []
    with pytest.raises(TypeError):
        w.problems(True)
    assert S.MAX_ENTRIES == 1_000_000 and S.MAX_ROOTS == 64 and S.MAX_REPORT == 65536 and S.MAX_PROBLEMS == 5
