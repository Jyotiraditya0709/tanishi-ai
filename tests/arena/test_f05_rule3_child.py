"""F05 rule-3 strengthener: the module-level lines of the loop modules, judged in a fresh interpreter.

A class body, a default and a signature run once, when the module is imported. The interpreter that runs the test
imported it at collection, so a child process is what runs those lines while the test runs. The child prints what it
saw as JSON and the test checks it. The child imports the same copy of `tanishi` the test does (same environment).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from tanishi.loop import land as L
from tanishi.loop import runner as R
from tanishi.loop import workspace as W

CHILD = r'''
import inspect, json, typing
from dataclasses import FrozenInstanceError
from tanishi.loop import land, runner, sitewatch, workspace
from tanishi.core_state import predictions

def all_hints(mod):
    n = 0
    for obj in vars(mod).values():
        if getattr(obj, "__module__", None) != mod.__name__:
            continue
        if inspect.isfunction(obj) or inspect.isclass(obj):
            typing.get_type_hints(obj, localns=vars(mod)); n += 1
        if inspect.isclass(obj):
            for m in vars(obj).values():
                fn = getattr(m, "__wrapped__", m)
                if inspect.isfunction(fn):
                    typing.get_type_hints(fn, localns=vars(mod)); n += 1
    return n

res = runner.LoopResult(accepted=True, reason="r", run_id="x")
try:
    res.cost = 1.0
    frozen = False
except FrozenInstanceError:
    frozen = True
init = inspect.signature(runner.LoopRunner.__init__).parameters
tl = inspect.signature(runner._task_list).parameters
site = inspect.signature(runner.LoopRunner._site).parameters["deep"]
unt = inspect.signature(runner.LoopRunner._untouched).parameters["bytes_too"]
out = {
    "defaults": [res.human_minutes, res.cost, res.branch, res.stage],
    "frozen": frozen,
    "init_keyword_only": all(p.kind is p.KEYWORD_ONLY for n, p in init.items() if n != "self"),
    "task_list_keyword_only": tl["allow_empty"].kind is tl["allow_empty"].KEYWORD_ONLY,
    "site": [site.kind is site.KEYWORD_ONLY, site.default],
    "untouched_keyword_only": unt.kind is unt.KEYWORD_ONLY,
    "hints": [all_hints(m) for m in (runner, workspace, land, sitewatch, predictions)],
    "describe_default": inspect.signature(workspace.describe).parameters["max_chars"].default,
    "problems_keyword_only": [p.kind is p.KEYWORD_ONLY for n, p in
                              inspect.signature(sitewatch.SiteWatch.problems).parameters.items() if n != "self"],
    "limits": [sitewatch.MAX_ROOTS, sitewatch.MAX_ENTRIES, sitewatch.MAX_REPORT, sitewatch.MAX_PROBLEMS],
    "entry_frozen": workspace.Entry.__dataclass_params__.frozen and workspace.Change.__dataclass_params__.frozen,
}
print(json.dumps(out))
'''


def test_the_loop_modules_import_with_the_documented_defaults_signatures_and_annotations(tmp_path):
    assert (L, R, W) is not None
    root = str(Path(R.__file__).resolve().parents[2])  # the copy of tanishi this test imported
    env = {**os.environ, "PYTHONPATH": root + os.pathsep + os.environ.get("PYTHONPATH", "")}
    done = subprocess.run([sys.executable, "-c", CHILD], capture_output=True, text=True, cwd=tmp_path, env=env,
                          check=False)
    assert done.returncode == 0, done.stderr[-2000:]
    seen = json.loads(done.stdout.strip().splitlines()[-1])
    assert seen["defaults"] == [0.0, 0.0, None, ""] and seen["frozen"] is True
    assert seen["init_keyword_only"] and seen["task_list_keyword_only"] and seen["untouched_keyword_only"]
    assert seen["site"] == [True, False]
    assert all(n > 4 for n in seen["hints"])
    assert seen["describe_default"] == 20000
    assert seen["problems_keyword_only"] == [True, True, True]
    assert seen["limits"] == [64, 1_000_000, 65536, 5] and seen["entry_frozen"]
