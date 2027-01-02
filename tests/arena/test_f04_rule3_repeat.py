"""F04 rule-3 strengthener: the cheap checks of the arena and sandbox signatures, repeated.

The mutation harness runs the tests that reach a mutant's line in an order that differs from mutant to mutant and
gives up after a wall-clock budget, so a set of slow tests can end before a fast test that would kill the mutant has
run. Each repeat below is an independent test that runs the function, then checks its annotations, signature and
defaults, so one of them is likely to run early. The checks are the ones made once in test_f04_rule3_*.py.
"""
from __future__ import annotations

import collections.abc
import inspect
import typing

import pytest

from tanishi.arena import judge, ollama
from tanishi.arena import runner as arena_runner
from tanishi.sandbox import backends, core

REPEATS = range(24)


def _nobody(brief, candidate, seed):
    return ""


@pytest.mark.parametrize("n", REPEATS)
def test_repeat_endpoint_and_sandbox_signatures(n):
    assert ollama.parse_endpoint(None).port == 11434
    assert typing.get_type_hints(ollama.parse_endpoint)["base_url"] == str | None
    box = core.Sandbox()
    assert box.max_processes == 64 and box.max_disk_mb == 128
    p = inspect.signature(core.Sandbox.__init__).parameters
    assert p["max_processes"].default == 64 and p["max_disk_mb"].default == 128
    assert typing.get_type_hints(backends.pick_loopback_backend)["trusted"] == bool | None
    with pytest.raises(backends.SandboxUnavailable):
        backends.pick_loopback_backend(False)


@pytest.mark.parametrize("n", REPEATS)
def test_repeat_arena_runner_and_judge_signatures(n):
    assert arena_runner.run([], "cand", executor=_nobody).seeds == 3
    assert inspect.signature(arena_runner.run).parameters["seeds"].default == 3
    assert typing.get_type_hints(arena_runner.run)["seeds"] == int | collections.abc.Sequence[int]
    assert typing.get_type_hints(arena_runner._seed_list)["seeds"] == int | collections.abc.Sequence[int]
    assert (judge.EXIT_JUDGED, judge.EXIT_ERROR, judge.EXIT_USAGE, judge.EXIT_REFUSED) == (0, 1, 2, 3)
    assert judge._seeds(None) == (list(judge.DEFAULT_SEEDS), None)
    assert judge._seeds([1, 2])[1] is not None
    kinds = {k: v.kind for k, v in inspect.signature(judge.judge).parameters.items()}
    assert [k for k, v in kinds.items() if v is inspect.Parameter.KEYWORD_ONLY] == ["executor_for", "environ", "on_run"]
    for fn in (judge.judge, judge._config, judge._seeds, judge._tasks, judge._load_tasks, judge._counted_before,
               judge.main, judge.ollama_executor_for):
        typing.get_type_hints(fn, localns=dict(vars(arena_runner)))
