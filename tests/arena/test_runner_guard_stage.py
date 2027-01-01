"""tanishi.arena.runner (F01): the executor stage turns the guard off only when its payload says the caller runs with
it explicitly off (`guard_off` is True); left out, or any other value, the attempt keeps the default, on.

The stage is called in process with a recording executor; `_forced_off` is reset around each test."""
from __future__ import annotations

import pytest

from tanishi import safety_switch
from tanishi.arena import runner
from tanishi.arena.task import Task


@pytest.fixture(autouse=True)
def _switch(monkeypatch):
    monkeypatch.setattr(safety_switch, "_forced_off", None)
    monkeypatch.delenv("TANISHI_GUARD", raising=False)


def _brief():
    return Task(id="f01-stage", family="impl", tier="practice", prompt="say hi", verifier="x.y", timeout_s=5,
                tags=["impl"]).brief()


def _stage(**extra):
    seen = []

    def executor(brief, candidate, seed):
        seen.append(safety_switch.guard_enabled())
        return "hi"

    out = runner._executor_stage(brief=_brief(), setup=None, candidate="c", seed=1, executor=executor, timeout_s=5,
                                 **extra)
    assert out["output"] == "hi"
    return seen[0]


def test_a_stage_with_no_guard_setting_keeps_the_guard_on():
    assert _stage() is True
    assert safety_switch._forced_off is None


@pytest.mark.parametrize("value", [False, 1, "yes", None])
def test_only_the_value_true_turns_it_off(value):
    assert _stage(guard_off=value) is True


def test_guard_off_true_turns_it_off_for_the_attempt():
    assert _stage(guard_off=True) is False
    assert safety_switch._forced_off == "the Arena caller runs with the guard off"


class _Captured(Exception):
    pass


@pytest.mark.parametrize("value, guard_off", [(None, False), ("1", False), ("0", True), ("off", True)])
def test_the_attempt_payload_carries_the_callers_guard(monkeypatch, value, guard_off):
    """`_isolated_attempt` tells the executor stage `guard_off` = the caller's guard is explicitly off."""
    if value is not None:
        monkeypatch.setenv("TANISHI_GUARD", value)
    seen = []

    def stage(home, env, name, payload, timeout_s, sandbox=None):
        seen.append((name, payload["guard_off"]))
        raise _Captured

    monkeypatch.setattr(runner, "_stage", stage)
    task = Task(id="f01-payload", family="impl", tier="practice", prompt="say hi", verifier="x.y", timeout_s=5,
                tags=["impl"])
    with pytest.raises(_Captured):
        runner._isolated_attempt(task, "c", 1, lambda brief, candidate, seed: "hi", ())
    assert seen == [("executor", guard_off)]


def test_the_executor_stage_annotations_resolve():
    """The stage's annotations are strings (`from __future__ import annotations`); they must still evaluate."""
    import typing

    assert _stage() is True
    hints = typing.get_type_hints(runner._executor_stage)
    assert hints["setup"] == str | None and hints["guard_off"] is bool and hints["return"] is dict
