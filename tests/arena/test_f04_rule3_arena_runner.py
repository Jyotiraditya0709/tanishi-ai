"""F04 rule-3 strengthener for tanishi.arena.runner: its annotations resolve and `run` keeps its defaults."""
from __future__ import annotations

import collections.abc
import inspect
import typing

from f04_rule3_helpers import fresh, resolve_all

from tanishi.arena import runner


def test_every_annotation_in_the_arena_runner_resolves():
    runner = fresh("tanishi.arena.runner")
    assert resolve_all(runner) > 8
    assert typing.get_type_hints(runner.run)["seeds"] == int | collections.abc.Sequence[int]
    assert typing.get_type_hints(runner._seed_list)["seeds"] == int | collections.abc.Sequence[int]


def test_run_defaults_to_three_seeds_and_keeps_its_keyword_only_marker():
    runner = fresh("tanishi.arena.runner")
    p = inspect.signature(runner.run).parameters
    assert p["seeds"].default == 3
    kinds = {n: x.kind for n, x in p.items()}
    assert kinds["seeds"] is inspect.Parameter.POSITIONAL_OR_KEYWORD
    assert all(kinds[n] is inspect.Parameter.KEYWORD_ONLY for n in ("executor", "env_passthrough", "loopback_ports"))
    assert runner._seed_list(3) == (0, 1, 2)


def _nobody(brief, candidate, seed):
    return ""


def test_a_run_with_no_seed_count_uses_three_and_its_annotations_resolve():
    assert runner.run([], "cand", executor=_nobody).seeds == 3
    assert runner.run([], "cand", 2, executor=_nobody).seeds == 2
    assert runner.run([], "cand", [7, 8, 9, 10], executor=_nobody).seed_values == (7, 8, 9, 10)
    assert typing.get_type_hints(runner.run)["seeds"] == int | collections.abc.Sequence[int]
    assert typing.get_type_hints(runner._seed_list)["seeds"] == int | collections.abc.Sequence[int]
    kinds = {n: x.kind for n, x in inspect.signature(runner.run).parameters.items()}
    assert kinds["executor"] is inspect.Parameter.KEYWORD_ONLY and kinds["seeds"] is not inspect.Parameter.KEYWORD_ONLY
