"""F01 builder tests: an Arena attempt runs with its caller's Warden guard, never with less.

Attempts get a fixed minimal environment, so TANISHI_GUARD cannot reach them by inheritance. The runner passes the
caller's posture in the stage payload instead: a caller with the guard explicitly off gets attempts with it off; a
caller with the guard on gets attempts with it on, which with no Warden in reach means every tool call fails closed.
"""
import json

import pytest

from tanishi.arena.runner import run
from tanishi.arena.task import Task


def _task():
    return Task(id="f01-guard", family="impl", tier="practice", prompt="run the probe",
                verifier="f01_guard_executors.report", timeout_s=10, tags=["impl"])


def _attempt(executor_name="run_probe_tool"):
    import f01_guard_executors

    res = run([_task()], "f01", seeds=1, executor=getattr(f01_guard_executors, executor_name), env_passthrough=())
    return json.loads(res.results[0].reason)


def test_caller_with_the_guard_off_gets_attempts_with_it_off(outer_db, monkeypatch):
    monkeypatch.setenv("TANISHI_GUARD", "0")
    seen = _attempt()
    assert seen["guard_on"] is False and seen["ran"] is True and seen["success"] is True
    assert seen["guard_env"] is False, "the attempt's environment stays minimal"


@pytest.mark.parametrize("value", [None, "1", "anything"])
def test_caller_with_the_guard_on_gets_attempts_with_it_on(outer_db, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("TANISHI_GUARD", raising=False)
    else:
        monkeypatch.setenv("TANISHI_GUARD", value)
    seen = _attempt()
    assert seen["guard_on"] is True
    assert seen["ran"] is False and seen["success"] is False and "Warden denied" in seen["error"]
