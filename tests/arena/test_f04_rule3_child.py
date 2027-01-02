"""F04 rule-3 strengthener: the module-level lines of the arena and sandbox modules, judged in a fresh interpreter.

A signature, a default or a constant runs once, when its module is imported; the interpreter that runs the test did
that at collection. A child process imports the modules again while the test runs, prints what it saw as JSON, and the
test checks it. The child imports the same copy of `tanishi` as the test (PYTHONPATH is set to it).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from tanishi.arena import judge, ollama
from tanishi.arena import runner as arena_runner
from tanishi.sandbox import backends, core

CHILD = r'''
import collections.abc, inspect, json, os, typing
from tanishi.arena import judge, ollama, runner
from tanishi.sandbox import backends, core

def all_hints(mod, localns=None):
    n = 0
    for obj in vars(mod).values():
        if getattr(obj, "__module__", None) != mod.__name__:
            continue
        if inspect.isfunction(obj) or inspect.isclass(obj):
            typing.get_type_hints(obj, localns=localns); n += 1
        if inspect.isclass(obj):
            for m in vars(obj).values():
                fn = m.fget if isinstance(m, property) else m
                if inspect.isfunction(fn):
                    typing.get_type_hints(fn, localns=localns); n += 1
    return n

sb = inspect.signature(core.Sandbox.__init__).parameters
jp = inspect.signature(judge.judge).parameters
rp = inspect.signature(runner.run).parameters
out = {
    "hints": [all_hints(judge, vars(runner)), all_hints(ollama), all_hints(runner), all_hints(backends), all_hints(core)],
    "sandbox": [sb["max_processes"].default, sb["max_disk_mb"].default, sb["cpu_seconds"].default],
    "judge_kw": [n for n, p in jp.items() if p.kind is p.KEYWORD_ONLY],
    "run_seeds": rp["seeds"].default,
    "run_kw": [n for n, p in rp.items() if p.kind is p.KEYWORD_ONLY],
    "exit": [judge.EXIT_JUDGED, judge.EXIT_ERROR, judge.EXIT_USAGE, judge.EXIT_REFUSED],
    "endpoint": typing.get_type_hints(ollama.parse_endpoint)["base_url"] == (str | None),
    "pick": typing.get_type_hints(backends.pick_loopback_backend)["trusted"] == (bool | None),
}
print(json.dumps(out))
'''


def test_the_arena_and_sandbox_modules_import_with_the_documented_defaults_and_annotations(tmp_path):
    assert (judge, ollama, arena_runner, backends, core) is not None
    root = str(Path(judge.__file__).resolve().parents[2])  # the copy of tanishi this test imported
    env = {**os.environ, "PYTHONPATH": root + os.pathsep + os.environ.get("PYTHONPATH", "")}
    done = subprocess.run([sys.executable, "-c", CHILD], capture_output=True, text=True, cwd=tmp_path, env=env,
                          check=False)
    assert done.returncode == 0, done.stderr[-2000:]
    seen = json.loads(done.stdout.strip().splitlines()[-1])
    assert all(n > 3 for n in seen["hints"])
    assert seen["sandbox"][:2] == [64, 128]
    assert seen["judge_kw"] == ["executor_for", "environ", "on_run"]
    assert seen["run_seeds"] == 3 and seen["run_kw"] == ["executor", "env_passthrough", "loopback_ports"]
    assert seen["exit"] == [0, 1, 2, 3]
    assert seen["endpoint"] and seen["pick"]
