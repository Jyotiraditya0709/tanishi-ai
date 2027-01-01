"""
Tanishi Tool Registry — Hands for the brain.

This is the central hub that:
1. Defines tools in Claude's native tool-use format
2. Routes tool calls to the right handler
3. Manages tool permissions and safety

When Claude decides to use a tool, it returns a tool_use block.
We execute it here and feed the result back. Claude then responds
with the final answer incorporating the tool's output.
"""

import asyncio
import contextvars
import json
import inspect
import logging
import time
import uuid
from typing import Any, Callable, Optional, Self
from dataclasses import dataclass, field

from tanishi.config import tool_params as tool_cfg
from tanishi.core_state import predictions
from tanishi.core_state.events import current_task, emit, redact
from tanishi import safety_switch
from tanishi.guard import check as guard_check

logger = logging.getLogger(__name__)

# What the caller gets when a tool is refused because its tool_call event could not be written.
EVENT_LOG_UNAVAILABLE = "Event log unavailable: the tool was not run."

# The Warden gate (node W1, on by default since F01). None: follow TANISHI_GUARD, read at each call
# (tanishi/safety_switch.py: on unless explicitly 0/false/off/no). True or False forces it, for tests.
_GUARD_ON: bool | None = None


# The mission the running code belongs to (F14). Set by tanishi.capabilities.mission_scope(). Inside a mission a tool
# with no capability contract is refused (see ToolRegistry._refuse).
_mission: contextvars.ContextVar[str | None] = contextvars.ContextVar("tanishi_mission", default=None)


def current_mission() -> str | None:
    """The id of the mission the running code belongs to, or None outside any mission."""
    return _mission.get()


def guard_on() -> bool:
    """Is the Warden gate on for this call? Off only when TANISHI_GUARD explicitly says so (or a test forces it)."""
    return safety_switch.guard_enabled() if _GUARD_ON is None else bool(_GUARD_ON)


def _record(kind: str, payload: dict, session_id: str | None) -> None:
    """Emit a tool_result event. The tool has already run, so a broken log only warns (decision 0008)."""
    try:
        emit(kind, payload, session_id=session_id)
    except Exception as e:  # noqa: BLE001 - never log the payload: it may hold what we failed to redact
        logger.warning("could not record %s event: %s", kind, type(e).__name__)


def _jsonable(value: Any) -> Any:
    """Tool input as plain JSON, whatever the model sent; emit() then redacts and clips it."""
    value = redact(value)  # caps the nesting first, so neither json nor repr can recurse too deep
    try:
        return json.loads(json.dumps(value, allow_nan=False))
    except (TypeError, ValueError):
        try:
            text = repr(value)
        except Exception:  # noqa: BLE001 - a broken __repr__ must not stop the call being logged
            text = f"<{type(value).__name__}>"
        return {"unserialisable": text}


def _predict(tool_name: str) -> str | None:
    """Write the prediction for one tool call (node CS5). The ledger only learns, so a broken one only warns."""
    try:
        p_success, latency_ms = predictions.tool_forecast(tool_name)
        return predictions.predict(f"tool:{tool_name}", {"success": True, "latency_ms": latency_ms}, p_success)
    except Exception as e:  # noqa: BLE001
        logger.warning("could not write the prediction for tool %s: %s", tool_name, type(e).__name__)
        return None


def _resolve(prediction_id: str | None, success: bool, latency_ms: float | None) -> None:
    if prediction_id is None:
        return
    try:
        predictions.resolve(prediction_id, {"success": success, "latency_ms": latency_ms})
    except Exception as e:  # noqa: BLE001
        logger.warning("could not resolve the prediction for a tool call: %s", type(e).__name__)


@dataclass
class ToolResult:
    """Result from executing a tool."""
    success: bool
    output: str
    tool_name: str
    execution_time_ms: float = 0
    error: str = ""
    failure_kind: str = ""  # on a failure, what kind it was when known (see FAILURE_KINDS), else ""


# What kind of failure a call was, when the code that saw it knows. Recorded as `failure_kind` in the call's
# tool_result event, so readers never have to guess the kind from a message that holds model-supplied text.
# "refused" and "cancelled" mean the tool did not get to try: the call was declined (by the user, or because
# no one could be asked) or was cancelled. They say nothing about whether the tool can do the job.
FAILURE_KINDS = ("timeout", "denied", "bad_status", "not_found", "nonzero_exit", "invalid_args", "other")
REFUSED = "refused"
CANCELLED = "cancelled"


class ToolFailure(str):
    """What a tool returns when it could not do its job: the message, marked as a failure.

    It is still a str, so a handler called directly reads the same as before. Unlike an exception it is not
    retried, since the tool may already have acted. The registry never guesses failure from the text.
    `kind`, when given, is one of FAILURE_KINDS and is recorded with the call.
    """

    kind: str | None

    def __new__(cls, message: object = "", kind: str | None = None) -> Self:
        self = super().__new__(cls, message)
        self.kind = kind if kind in FAILURE_KINDS else None
        return self


def _exception_kind(exc: BaseException) -> str:
    """The failure kind of an exception a handler raised, from its type (never its message)."""
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "timeout"
    if isinstance(exc, (FileNotFoundError, ProcessLookupError)):
        return "not_found"
    if isinstance(exc, PermissionError):
        return "denied"
    if isinstance(exc, (TypeError, ValueError, KeyError, NotADirectoryError, IsADirectoryError)):
        return "invalid_args"
    return "other"


@dataclass
class ToolDefinition:
    """A registered tool."""
    name: str
    description: str
    input_schema: dict
    handler: Callable
    requires_approval: bool = False  # If True, ask user before executing
    category: str = "general"        # "search", "filesystem", "system", "code", "communication"
    risk_level: str = "low"          # "low", "medium", "high"
    timeout_override: Optional[float] = None  # None=DEFAULT_TOOL_TIMEOUT; 0=handler owns timeout


def _registry_timeout_seconds(tool: ToolDefinition) -> Optional[float]:
    """Return registry wait_for cap in seconds, or None if the handler owns timing."""
    if tool.timeout_override is not None:
        if tool.timeout_override == 0:
            return None
        return tool.timeout_override
    return tool_cfg.DEFAULT_TOOL_TIMEOUT


async def _run_handler_with_timeout(
    handler: Callable,
    tool_input: dict,
    timeout_s: Optional[float],
) -> Any:
    if inspect.iscoroutinefunction(handler):
        coro = handler(**tool_input)
        if timeout_s is None:
            return await coro
        return await asyncio.wait_for(coro, timeout=timeout_s)
    if timeout_s is None:
        return await asyncio.to_thread(handler, **tool_input)
    return await asyncio.wait_for(
        asyncio.to_thread(handler, **tool_input),
        timeout=timeout_s,
    )


class ToolRegistry:
    """
    Central registry for all Tanishi tools.

    Tools are registered here and exposed to Claude's tool-use API.
    When Claude wants to use a tool, we look it up here and execute it.
    """

    def __init__(self):
        self.tools: dict[str, ToolDefinition] = {}
        self._approval_callback: Optional[Callable] = None
        # F14: tool name -> its capability contract, for the tools that have one. A tool missing here cannot run
        # inside a mission. tanishi.capabilities.register_capability() fills it.
        self.contracts: dict[str, Any] = {}

    def register(self, tool: ToolDefinition):
        """Register a tool. A plain registration has no capability contract (and so cannot run in a mission)."""
        self.tools[tool.name] = tool
        self.contracts.pop(tool.name, None)

    def set_approval_callback(self, callback: Callable):
        """Set the function to call when a tool needs user approval."""
        self._approval_callback = callback

    def get_claude_tools(self) -> list[dict]:
        """
        Get all tools in Claude's native format.
        This is passed to the `tools` parameter of the API call.
        """
        return [
            {
                "name": tool.name,
                "description": tool.description,
                "input_schema": tool.input_schema,
            }
            for tool in self.tools.values()
        ]

    async def execute(self, tool_name: str, tool_input: dict, actor: str = "tanishi",
                      session_id: str | None = None) -> ToolResult:
        """
        Execute a tool by name with given input.

        Returns ToolResult with the output or error. Every call is recorded in the
        Core State event log as a tool_call event followed by a tool_result event; both
        carry the same call_id, and the task_id and session_id of the current task.
        Fails closed: if the tool_call event cannot be written, the tool does not run.
        Before the tool_call event, a prediction (expected success and latency) goes into the
        prediction ledger (node CS5). It is scored only when the tool's handler ran to an outcome: a call
        refused before the tool ran (unknown name, approval missing or denied, no tool_call event) or
        cancelled says nothing about the tool. An unknown name, or a tool that needs approval when there is
        no approval callback, is not predicted at all; the other refused calls leave the prediction unscored.

        When the gate is on (the default; TANISHI_GUARD=0 turns it off) the Warden is asked first, before all of the
        above. An unreachable Warden is a deny (the guard client fails closed). A deny
        returns at once: no prediction, no events. An ask makes the call need approval, exactly like a
        requires_approval tool. actor and session_id go to the Warden only; events keep the task's session.
        """
        if guard_on():
            if session_id is None:
                session_id = current_task()[1]
            # Off the event loop: a slow or hung Warden must not freeze the runtime (it times out and denies).
            d = await asyncio.to_thread(guard_check, tool_name, tool_input or {},
                                        actor=actor, session_id=session_id)
            if d.decision == "deny":  # refused: the tool never got to try
                return ToolResult(success=False, output="", tool_name=tool_name,
                                  error=f"Warden denied {tool_name}: {d.reason}", failure_kind=REFUSED)
            guard_ask = (d.decision == "ask")
        else:
            guard_ask = False
        task_id, session_id = current_task()
        ids = {"tool": tool_name, "call_id": uuid.uuid4().hex, "task_id": task_id}
        tool = self.tools.get(tool_name)
        need_approval = tool is not None and (guard_ask or tool.requires_approval)
        prediction_id = None
        if tool is not None and not (need_approval and self._approval_callback is None):
            prediction_id = _predict(tool_name)
        try:
            emit("tool_call", {**ids, "input": _jsonable(tool_input)}, session_id=session_id)
        except Exception as e:  # noqa: BLE001 - never log the payload: it may hold what we failed to redact
            logger.warning("tool %s not run, its tool_call event could not be recorded: %s",
                           tool_name, type(e).__name__)
            return ToolResult(success=False, output="", tool_name=tool_name, error=EVENT_LOG_UNAVAILABLE)
        result: ToolResult | None = None
        try:
            start = time.time()
            result = await self._refuse(tool_name, tool, tool_input, start, need_approval)
            if result is None:
                result = await self._run(tool, tool_input, start)
                _resolve(prediction_id, result.success, round(result.execution_time_ms, 1))
            return result
        finally:
            if result is None:  # cancelled, or the approval callback raised
                _record("tool_result", {**ids, "success": False, "error": "did not finish",
                                        "failure_kind": CANCELLED}, session_id)
            else:
                payload = {
                    **ids,
                    "success": result.success,
                    "output": result.output,
                    "error": result.error,
                    "ms": round(result.execution_time_ms, 1),
                }
                if not result.success and result.failure_kind:
                    payload["failure_kind"] = result.failure_kind
                _record("tool_result", payload, session_id)

    async def _refuse(self, tool_name: str, tool: ToolDefinition | None, tool_input: dict,
                      start: float, need_approval: bool) -> ToolResult | None:
        """The refusal for a call that must not reach the tool (unknown name, approval missing or denied), else None."""
        if tool is None:
            return ToolResult(
                success=False,
                output="",
                tool_name=tool_name,
                error=f"Unknown tool: {tool_name}. I must be dreaming about capabilities I don't have yet.",
            )

        # F14: inside a mission, only a tool that has a capability contract may run.
        if current_mission() is not None and tool_name not in self.contracts:
            return ToolResult(
                success=False,
                output="",
                tool_name=tool_name,
                execution_time_ms=(time.time() - start) * 1000,
                error=f"'{tool_name}' has no capability contract, so it cannot run inside a mission.",
                failure_kind=REFUSED,
            )

        # Check if approval needed (fail-closed: no callback => deny)
        if need_approval:
            if self._approval_callback is None:
                elapsed = (time.time() - start) * 1000
                return ToolResult(
                    success=False,
                    output="",
                    tool_name=tool_name,
                    execution_time_ms=elapsed,
                    error=(
                        f"'{tool_name}' requires approval, but no approval mechanism is "
                        "available in this context. Denied."
                    ),
                    failure_kind=REFUSED,
                )

            approved = self._approval_callback(tool_name, tool_input)
            if inspect.isawaitable(approved):
                approved = await approved
            if not approved:
                elapsed = (time.time() - start) * 1000
                return ToolResult(
                    success=False,
                    output="",
                    tool_name=tool_name,
                    execution_time_ms=elapsed,
                    error=f"'{tool_name}' was denied.",
                    failure_kind=REFUSED,
                )
        return None

    async def _run(self, tool: ToolDefinition, tool_input: dict, start: float) -> ToolResult:
        """Run the handler, with the registry's timeout and retries. The call has passed _refuse()."""
        tool_name = tool.name
        max_attempts = 1 + tool_cfg.TOOL_RETRIES
        last_error, last_kind = "", ""
        timeout_s = _registry_timeout_seconds(tool)
        for _attempt in range(max_attempts):
            try:
                result = await _run_handler_with_timeout(
                    tool.handler,
                    tool_input,
                    timeout_s,
                )
                elapsed = (time.time() - start) * 1000
                if isinstance(result, (dict, list)):
                    normalized = json.dumps(result, ensure_ascii=False)
                else:
                    normalized = str(result) if not isinstance(result, str) else result

                if isinstance(result, ToolFailure):
                    return ToolResult(success=False, output="", tool_name=tool_name,
                                      execution_time_ms=elapsed, error=str(result),
                                      failure_kind=result.kind or "")

                return ToolResult(
                    success=True,
                    output=normalized,
                    tool_name=tool_name,
                    execution_time_ms=elapsed,
                )
            except asyncio.TimeoutError:
                cap = timeout_s if timeout_s is not None else tool_cfg.DEFAULT_TOOL_TIMEOUT
                last_error, last_kind = f"Timeout after {cap}s", "timeout"
            except Exception as e:
                last_error, last_kind = f"{type(e).__name__}: {str(e)}", _exception_kind(e)

        elapsed = (time.time() - start) * 1000
        return ToolResult(
            success=False,
            output="",
            tool_name=tool_name,
            execution_time_ms=elapsed,
            error=last_error,
            failure_kind=last_kind,
        )

    def list_tools(self) -> list[dict]:
        """List all registered tools with metadata."""
        return [
            {
                "name": t.name,
                "description": t.description,
                "category": t.category,
                "risk_level": t.risk_level,
                "requires_approval": t.requires_approval,
            }
            for t in self.tools.values()
        ]

    def get_tools_summary(self) -> str:
        """Get a human-readable summary of available tools."""
        if not self.tools:
            return "No tools registered. I'm all brain, no hands."

        by_category: dict[str, list[str]] = {}
        for t in self.tools.values():
            by_category.setdefault(t.category, []).append(t.name)

        lines = [f"**{len(self.tools)} tools available:**"]
        for cat, names in by_category.items():
            lines.append(f"  [{cat}] {', '.join(names)}")
        return "\n".join(lines)
