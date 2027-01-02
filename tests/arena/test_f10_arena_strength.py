"""F10's changes to the Arena (F09 rule 3): what a run keeps of the reply, and the judge's `on_run` hook type."""
from __future__ import annotations

import importlib
import importlib.util
import inspect
import sys
from collections.abc import Callable

import pytest

runner_mod = importlib.import_module("tanishi.arena.runner")
judge_mod = importlib.import_module("tanishi.arena.judge")
task_mod = importlib.import_module("tanishi.arena.task")


def _executor(task, candidate, seed):  # picklable, never called: the attempt is replaced below
    return "unused"


def _run_with_outputs(monkeypatch, outputs):
    it = iter(outputs)

    def attempt(task, candidate, seed, executor, passthrough, ports=()):
        return {"score": 1.0, "reason": "ok", "cost": 0.0, "failure_kind": None, "error": None, "output": next(it)}

    monkeypatch.setattr(runner_mod, "_isolated_attempt", attempt)
    task = task_mod.Task(id="t1", family="f", tier="practice", prompt="p", verifier="json.loads", timeout_s=5, tags=[])
    return runner_mod.run([task], "cfg", seeds=len(outputs), executor=_executor)


def test_a_run_keeps_the_reply_only_when_it_is_text(monkeypatch):
    res = _run_with_outputs(monkeypatch, ["the reply é", "", 12, None, ["x"], b"bytes"])
    assert [r.output for r in res.results] == ["the reply é", "", None, None, None, None]
    assert [r.seed for r in res.results] == [0, 1, 2, 3, 4, 5]


def _fresh_copy(module):
    """The module's source run again as a second copy under another name, so that its module-level lines (the
    signature of judge) run inside this test. Nothing global is touched."""
    name = "_f10_copy_" + module.__name__.rsplit(".", 1)[-1]
    spec = importlib.util.spec_from_file_location(name, module.__file__)
    copy = importlib.util.module_from_spec(spec)
    sys.modules[name] = copy
    try:
        spec.loader.exec_module(copy)
    finally:
        sys.modules.pop(name, None)
    return copy


def test_on_run_annotation_is_a_callable_or_none():
    # get_type_hints cannot resolve every name of judge() here, so compare the annotation text and evaluate it.
    ann = _fresh_copy(judge_mod).judge.__annotations__["on_run"]
    assert ann == judge_mod.judge.__annotations__["on_run"]
    assert ann == "Callable[[str, int, runner.RunResult], None] | None"
    value = eval(ann, {"Callable": Callable, "runner": runner_mod})
    assert value == Callable[[str, int, runner_mod.RunResult], None] | None
    with pytest.raises(TypeError):
        eval(ann.replace("|", "&"), {"Callable": Callable, "runner": runner_mod})


def test_on_run_is_annotated_as_seen_through_the_signature():
    param = inspect.signature(judge_mod.judge).parameters["on_run"]
    assert param.annotation == "Callable[[str, int, runner.RunResult], None] | None"
    assert param.kind is inspect.Parameter.KEYWORD_ONLY and param.default is None
    assert [n for n, p in inspect.signature(judge_mod.judge).parameters.items()
            if p.kind is inspect.Parameter.KEYWORD_ONLY] == ["executor_for", "environ", "on_run"]
    assert judge_mod.judge.__annotations__["return"] == "Decision"
