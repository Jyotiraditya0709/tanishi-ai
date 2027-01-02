"""F04 rule-3 strengthener: the annotations and signatures of tanishi.arena.judge, tanishi.arena.ollama,
tanishi.arena.runner, tanishi.sandbox.backends and tanishi.sandbox.core are real.

These modules use `from __future__ import annotations`, so an annotation is just text until something resolves it.
Resolving every one with typing.get_type_hints means a corrupted annotation such as `str & None` raises here.
Signature shape (keyword-only marker, defaults) is pinned too, because a `*,` turned into `/,` changes how callers
must pass arguments.
"""
from __future__ import annotations

import collections.abc
import importlib
import inspect
import os
import typing

import pytest

judge = importlib.import_module("tanishi.arena.judge")
ollama = importlib.import_module("tanishi.arena.ollama")
arena_runner = importlib.import_module("tanishi.arena.runner")
backends = importlib.import_module("tanishi.sandbox.backends")
core = importlib.import_module("tanishi.sandbox.core")

MODULES = [judge, ollama, arena_runner, backends, core]


def _own(mod):
    for obj in vars(mod).values():
        if getattr(obj, "__module__", None) != mod.__name__:
            continue
        if inspect.isfunction(obj):
            yield obj
        elif inspect.isclass(obj):
            yield obj
            for member in vars(obj).values():
                fn = member.fget if isinstance(member, property) else member
                if inspect.isfunction(fn):
                    yield fn


@pytest.mark.parametrize("mod", MODULES, ids=lambda m: m.__name__)
def test_every_annotation_resolves(mod):
    seen = 0
    for obj in _own(mod):
        typing.get_type_hints(obj, localns=dict(vars(arena_runner)))  # judge's ExecutorFor names runner.Attempt
        seen += 1
    assert seen > 3


def test_judge_signature_shapes():
    p = inspect.signature(judge.judge).parameters
    assert [n for n, x in p.items() if x.kind is inspect.Parameter.KEYWORD_ONLY] == ["executor_for", "environ", "on_run"]
    assert [n for n, x in p.items() if x.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD] == [
        "need", "baseline", "candidate", "tasks_dir", "seeds"]
    hints = typing.get_type_hints(judge.judge, localns=dict(vars(arena_runner)))
    assert typing.get_origin(hints["executor_for"]) is not None and type(None) in typing.get_args(hints["executor_for"])
    assert hints["environ"] == collections.abc.Mapping[str, str] | None
    assert hints["baseline"] == str | os.PathLike
    assert hints["return"] is judge.Decision
    assert typing.get_type_hints(judge.main)["argv"] == collections.abc.Sequence[str] | None
    assert typing.get_type_hints(judge._seeds)["seeds"] == collections.abc.Sequence[int] | str | None


def test_exit_codes_are_distinct_and_documented():
    assert (judge.EXIT_JUDGED, judge.EXIT_ERROR, judge.EXIT_USAGE, judge.EXIT_REFUSED) == (0, 1, 2, 3)


def test_arena_run_defaults_and_keyword_only_marker():
    p = inspect.signature(arena_runner.run).parameters
    assert p["seeds"].default == 3
    kinds = {n: x.kind for n, x in p.items()}
    assert kinds["seeds"] is inspect.Parameter.POSITIONAL_OR_KEYWORD
    assert all(kinds[n] is inspect.Parameter.KEYWORD_ONLY for n in ("executor", "env_passthrough", "loopback_ports"))


def test_sandbox_defaults_are_the_documented_limits():
    p = inspect.signature(core.Sandbox.__init__).parameters
    assert p["max_processes"].default == 64 and p["max_disk_mb"].default == 128
    box = core.Sandbox()
    assert box.max_processes == 64 and box.max_disk_mb == 128


def test_pick_loopback_backend_annotation():
    assert typing.get_type_hints(backends.pick_loopback_backend)["trusted"] == (bool | None)
