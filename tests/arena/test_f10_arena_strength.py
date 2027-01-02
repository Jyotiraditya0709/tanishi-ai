"""F10's changes to the Arena (F09 rule 3): what a run keeps of the reply, and the judge's `on_run` hook type."""
from __future__ import annotations

import importlib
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


def test_on_run_annotation_is_a_callable_or_none():
    # get_type_hints cannot resolve every name of judge() here, so compare the annotation text and evaluate it.
    ann = judge_mod.judge.__annotations__["on_run"]
    assert ann == "Callable[[str, int, runner.RunResult], None] | None"
    value = eval(ann, {"Callable": Callable, "runner": runner_mod})
    assert value == Callable[[str, int, runner_mod.RunResult], None] | None
    with pytest.raises(TypeError):
        eval(ann.replace("|", "&"), {"Callable": Callable, "runner": runner_mod})
