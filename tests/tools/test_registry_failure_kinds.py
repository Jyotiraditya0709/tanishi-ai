"""tanishi.tools.registry (ToolRegistry): the failure kind of a call, as returned and as recorded in tool_result.

- A ToolFailure's kind is returned as ToolResult.failure_kind and recorded as `failure_kind`.
- A failure with no known kind records no `failure_kind` at all (readers then read the message).
- An exception a handler raises gets its kind from its type: timeout, not_found, denied, invalid_args or other.
- A call that did not finish (here: the approval callback raised) records success false, kind "cancelled".
"""
import asyncio

import pytest

from tanishi.core_state import events
from tanishi.tools import registry as registry_module
from tanishi.tools.registry import ToolDefinition, ToolFailure, ToolRegistry


@pytest.fixture(autouse=True)
def _temp_home(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / ".tanishi"))
    monkeypatch.setenv("TANISHI_GUARD", "0")
    monkeypatch.setattr(registry_module.tool_cfg, "TOOL_RETRIES", 0)


def run(handler, **definition):
    registry = ToolRegistry()
    registry.register(ToolDefinition(name="t", description="", input_schema={}, handler=handler,
                                     timeout_override=0, **definition))
    result = asyncio.run(registry.execute("t", {}))
    return result, list(events.iter_events("tool_result"))[-1].payload


def test_a_tool_failure_kind_is_returned_and_recorded():
    async def handler():
        return ToolFailure("Nothing here", kind="not_found")

    result, event = run(handler)
    assert result.success is False and result.failure_kind == "not_found"
    assert event["success"] is False and event["failure_kind"] == "not_found"


def test_a_failure_with_no_known_kind_records_no_kind():
    async def handler():
        return ToolFailure("It went wrong")

    result, event = run(handler)
    assert result.success is False and result.failure_kind == ""
    assert event["success"] is False and "failure_kind" not in event
    assert event["error"] == "It went wrong"


def test_a_success_records_no_kind():
    async def handler():
        return "fine"

    result, event = run(handler)
    assert result.success is True and event["success"] is True and "failure_kind" not in event


@pytest.mark.parametrize("exc, kind", [
    (TimeoutError(), "timeout"),  # asyncio.TimeoutError is the same class
    (FileNotFoundError(), "not_found"),
    (ProcessLookupError(), "not_found"),
    (PermissionError(), "denied"),
    (TypeError(), "invalid_args"),
    (ValueError(), "invalid_args"),
    (KeyError("k"), "invalid_args"),
    (NotADirectoryError(), "invalid_args"),
    (IsADirectoryError(), "invalid_args"),
    (RuntimeError(), "other"),
    (OSError(), "other"),
])
def test_an_exception_kind_comes_from_its_type(exc, kind):
    assert registry_module._exception_kind(exc) == kind


@pytest.mark.parametrize("exc, kind", [
    (PermissionError("no"), "denied"),
    (FileNotFoundError("gone"), "not_found"),
    (ValueError("bad"), "invalid_args"),
    (RuntimeError("odd"), "other"),
])
def test_a_raising_handler_records_the_kind_of_its_exception(exc, kind):
    async def handler():
        raise exc

    result, event = run(handler)
    assert result.success is False and result.failure_kind == kind
    assert event["failure_kind"] == kind


def test_a_call_that_did_not_finish_records_a_cancelled_failure():
    def approve(name, tool_input):
        raise RuntimeError("the approval prompt broke")

    async def handler():
        return "never runs"

    registry = ToolRegistry()
    registry.register(ToolDefinition(name="t", description="", input_schema={}, handler=handler,
                                     requires_approval=True, timeout_override=0))
    registry.set_approval_callback(approve)
    with pytest.raises(RuntimeError):
        asyncio.run(registry.execute("t", {}))
    event = list(events.iter_events("tool_result"))[-1].payload
    assert event["success"] is False
    assert event["error"] == "did not finish" and event["failure_kind"] == "cancelled"
