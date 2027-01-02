"""F04 rule-3 strengthener for tanishi.arena.runner: its annotations resolve and `run` keeps its defaults."""
from __future__ import annotations

import collections.abc
import inspect
import typing

from f04_rule3_helpers import fresh, resolve_all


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
