"""Edges of ToolRegistry.execute() and its refusals that the gate tests leave open (F09).

The Warden is never reached: guard_check is replaced by a recorder (tanishi.tools.registry.guard_check) and the
gate forced through registry._GUARD_ON. Time is a fake clock on the registry's own `time` name, so the measured
milliseconds are exact. Events and predictions are recorded by replacing the registry's _record/_predict/_resolve.
"""
from __future__ import annotations

import asyncio

import pytest

from tanishi.core_state.events import task_scope
from tanishi.guard import Decision
from tanishi.tools import registry
from tanishi.tools.registry import CANCELLED, ToolDefinition, ToolFailure, ToolRegistry


class _Clock:
    """Each call to time() moves the clock on by `step` seconds."""

    def __init__(self, step: float):
        self.now = 1000.0
        self.step = step

    def time(self) -> float:
        value = self.now
        self.now += self.step
        return value


@pytest.fixture
def seen(monkeypatch):
    """Record tool_result events, predictions and their resolutions instead of writing them."""
    out = {"results": [], "predicted": [], "resolved": []}

    def record(kind, payload, session_id):
        out["results"].append((kind, payload))

    def predict(tool_name):
        out["predicted"].append(tool_name)
        return f"pred-{len(out['predicted'])}"

    def resolve(prediction_id, success, latency_ms):
        out["resolved"].append((prediction_id, success, latency_ms))

    monkeypatch.setattr(registry, "_record", record)
    monkeypatch.setattr(registry, "_predict", predict)
    monkeypatch.setattr(registry, "_resolve", resolve)
    monkeypatch.setattr(registry, "_GUARD_ON", False)
    return out


def _reg(handler=lambda: "ok", **kw) -> ToolRegistry:
    reg = ToolRegistry()
    reg.register(ToolDefinition(name="probe", description="probe", input_schema={}, handler=handler, **kw))
    return reg


# ---------- the Warden is told the task's session ----------

def test_the_warden_is_told_the_current_tasks_session_when_none_is_given(monkeypatch, seen):
    asked: list = []

    def fake_check(tool_name, args, actor="tanishi", session_id=None):
        asked.append((tool_name, actor, session_id))
        return Decision("allow", "ok")

    monkeypatch.setattr(registry, "_GUARD_ON", True)
    monkeypatch.setattr(registry, "guard_check", fake_check)
    reg = _reg()
    with task_scope("task-7", "session-9"):
        assert asyncio.run(reg.execute("probe", {})).success
        assert asyncio.run(reg.execute("probe", {}, actor="arena", session_id="given")).success
    assert asked == [("probe", "tanishi", "session-9"), ("probe", "arena", "given")]


# ---------- what is predicted ----------

def test_an_unknown_tool_is_not_predicted(seen):
    res = asyncio.run(ToolRegistry().execute("no_such_tool", {}))
    assert not res.success and "Unknown tool" in res.error
    assert seen["predicted"] == []


def test_a_tool_that_needs_approval_with_no_one_to_ask_is_not_predicted(seen):
    res = asyncio.run(_reg(requires_approval=True).execute("probe", {}))
    assert not res.success and "requires approval" in res.error
    assert seen["predicted"] == []


def test_a_tool_that_runs_is_predicted_and_resolved_with_its_latency_to_a_tenth_of_a_ms(monkeypatch, seen):
    monkeypatch.setattr(registry, "time", _Clock(0.0123456))
    res = asyncio.run(_reg().execute("probe", {}))
    assert res.success
    assert res.execution_time_ms == pytest.approx(12.3456)
    assert seen["predicted"] == ["probe"]
    assert seen["resolved"] == [("pred-1", True, 12.3)]
    ((kind, payload),) = seen["results"]
    assert kind == "tool_result" and payload["ms"] == 12.3


# ---------- refusal timing ----------

def test_a_refusal_with_no_approver_reports_its_time_in_ms(monkeypatch, seen):
    monkeypatch.setattr(registry, "time", _Clock(0.25))
    res = asyncio.run(_reg(requires_approval=True).execute("probe", {}))
    assert not res.success and res.failure_kind == registry.REFUSED
    assert res.execution_time_ms == pytest.approx(250.0)


def test_a_refusal_by_the_approver_reports_its_time_in_ms(monkeypatch, seen):
    monkeypatch.setattr(registry, "time", _Clock(0.25))
    reg = _reg(requires_approval=True)
    reg.set_approval_callback(lambda name, args: False)
    res = asyncio.run(reg.execute("probe", {}))
    assert not res.success and res.error == "'probe' was denied." and res.failure_kind == registry.REFUSED
    assert res.execution_time_ms == pytest.approx(250.0)


# ---------- the tool_result event ----------

def test_a_failure_of_unknown_kind_records_no_failure_kind(seen):
    res = asyncio.run(_reg(handler=lambda: ToolFailure("could not")).execute("probe", {}))
    assert not res.success and res.failure_kind == ""
    ((_, payload),) = seen["results"]
    assert payload["success"] is False and "failure_kind" not in payload


def test_a_success_records_no_failure_kind(seen):
    assert asyncio.run(_reg().execute("probe", {})).success
    ((_, payload),) = seen["results"]
    assert payload["success"] is True and "failure_kind" not in payload


def test_a_cancelled_call_is_recorded_as_a_failure(seen):
    async def slow():
        await asyncio.sleep(10)

    reg = _reg(handler=slow, timeout_override=0)

    async def run():
        task = asyncio.create_task(reg.execute("probe", {}))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    ((kind, payload),) = seen["results"]
    assert kind == "tool_result"
    assert payload["success"] is False and payload["failure_kind"] == CANCELLED
    assert seen["resolved"] == []
