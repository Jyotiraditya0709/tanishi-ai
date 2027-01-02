"""F05 rule-3 strengthener: the loop signatures and defaults, checked again from another directory.

See tests/api/test_f04_rule3_sig_first.py for why the same cheap checks live in several directories.
"""
from __future__ import annotations

import inspect
import time
import typing

import pytest

from tanishi.loop import land as L
from tanishi.loop import runner as R
from tanishi.loop import sitewatch as S
from tanishi.loop import workspace as W


@pytest.mark.parametrize("n", range(8))
def test_workspace_runner_and_sitewatch_defaults(n, tmp_path):
    (item,) = W.describe([W.Change("big.txt", "add", W.Entry(W.MODE_FILE, b"a" * 20001))])
    assert len(item["text"]) == 20000 and item["clipped"] == 1
    assert inspect.signature(W.describe).parameters["max_chars"].default == 20000
    res = R.LoopResult(accepted=True, reason="r", run_id="x")
    assert (res.human_minutes, res.cost) == (0.0, 0.0)
    with pytest.raises(TypeError):
        R._task_list("t", [], True)
    obj = object.__new__(R.LoopRunner)
    run = R._Run(run_id="x", failure={})
    run.parent_sha = "pp"
    assert obj._expected(run, "parent") == "pp"
    with pytest.raises(TypeError):
        obj._site(run, "before", True)
    kinds = {k: v.kind for k, v in inspect.signature(R.LoopRunner.__init__).parameters.items() if k != "self"}
    assert set(kinds.values()) == {inspect.Parameter.KEYWORD_ONLY}
    for fn in (R.LoopRunner.__init__, R.LoopRunner._check_unchanged, R.LoopRunner._decide, R.LoopRunner._land,
               R.LoopRunner._expected, R.LoopRunner._untouched, R.LoopRunner._site, R._task_list, L._env, L.git,
               L.show, W.describe, S.SiteWatch._accept, S.SiteWatch.problems):
        typing.get_type_hints(fn, localns=vars(R) | vars(S) | vars(L) | vars(W))
    w = S.SiteWatch()
    w._accept(b'{"deep": ["/tmp/tanishi-sig-a"]}')
    w.since = time.time_ns() + 10**12
    assert w.problems(deep=False) == []
    with pytest.raises(TypeError):
        w.problems(True)
    assert S.MAX_ENTRIES == 1_000_000 and S.MAX_ROOTS == 64 and S.MAX_REPORT == 65536 and S.MAX_PROBLEMS == 5
