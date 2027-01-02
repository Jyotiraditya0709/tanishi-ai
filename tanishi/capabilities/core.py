"""The capability contract: observe, plan, act, verify, record, for every tool.

A capability is a tool plus its contract (typed arguments, timeout, permission, cost, retry policy, idempotency and a
verify step). `call()` is the one way to run it inside a mission. The act itself is `ToolRegistry.execute()`, which asks
the Warden first, so nothing here can reach a tool around the registry or the Warden.
"""
from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import inspect
import logging
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from tanishi.core_state import events, l3
from tanishi.tools import registry as reg
from tanishi.tools.registry import (
    FAILURE_KINDS,
    REFUSED,
    ToolDefinition,
    ToolFailure,
    ToolRegistry,
    ToolResult,
)

from . import store
from .schema import validate

logger = logging.getLogger(__name__)

ACTOR = "l3.f14"
# failure_kind of a call whose act happened but whose state check failed, raised or was missing. Never retried.
UNVERIFIED = "unverified"
_OUTPUT_CLIP = 4000

# name (tool name or contract name) -> its latest contract, for contract_for()
_contracts: dict[str, l3.CapabilityContract] = {}


@dataclasses.dataclass
class _Entry:
    """What stands behind one registered capability. The registry's handler reads `adapter` at each call."""

    contract: l3.CapabilityContract
    adapter: Callable[..., Any]
    adapter_name: str
    observe: Callable[[dict], Any] | None
    verify: Callable[..., l3.Verification]
    lookup: Callable[[str], l3.LookupResult] | None
    legacy_timeout: float | None  # what a plain ToolRegistry.execute() outside a call() waits (None: no cap)


@dataclasses.dataclass
class _CallCtx:
    """What call() hands to the registered handler for one act. The handler takes it once and clears the variable,
    so code running inside the act (another tool, a spawned task) never inherits it."""

    tool_name: str
    timeout_s: float
    observe: Callable[[dict], Any] | None = None
    before: Any = None
    observe_error: BaseException | None = None
    acted: bool = False


# Set by call() around the act, so the registered handler knows it runs inside the cycle.
_in_call: contextvars.ContextVar[_CallCtx | None] = contextvars.ContextVar("tanishi_capability_call", default=None)


# ---------------------------------------------------------------- lookups


def contract_for(name: str) -> l3.CapabilityContract | None:
    """The current contract of a capability, by tool name or contract name; None if it has none."""
    return _contracts.get(name)


def _entry(registry: ToolRegistry, name: str) -> _Entry | None:
    found = registry.contracts.get(name)
    if found is not None:
        return found
    for e in registry.contracts.values():
        if e.contract.name == name:
            return e
    return None


def _remember(c: l3.CapabilityContract) -> None:
    _contracts[c.tool_name] = c
    _contracts[c.name] = c


# ---------------------------------------------------------------- before-verify hook (F12)

_before_verify: contextvars.ContextVar[Callable[[], None] | None] = contextvars.ContextVar(
    "tanishi_before_verify", default=None)


@contextmanager
def before_verify(hook: Callable[[], None]) -> Iterator[None]:
    """Inside the block, `hook()` runs after a successful act and before the verify step. The mission runner uses it
    to recheck its fence, so a stale runner never inspects the service. An exception from `hook` is not caught."""
    token = _before_verify.set(hook)
    try:
        yield
    finally:
        _before_verify.reset(token)


# ---------------------------------------------------------------- mission scope


@contextmanager
def mission_scope(mission_id: str) -> Iterator[None]:
    """Run the block inside a mission: a tool with no contract is refused, and a contracted tool only runs through
    `call()`. F12's runner enters this for every step it runs."""
    if not isinstance(mission_id, str) or not mission_id:
        raise ValueError("mission_id must be a non-empty str")
    token = reg._mission.set(mission_id)
    try:
        if events.current_task() == (None, None):
            with events.task_scope(mission_id, mission_id):
                yield
        else:
            yield
    finally:
        reg._mission.reset(token)


# ---------------------------------------------------------------- registration


def _check_contract(c: l3.CapabilityContract) -> None:
    if not c.name or not c.tool_name:
        raise ValueError("a contract needs a name and a tool_name")
    if c.migrated != l3.MigrationStatus.CONTRACT:
        raise ValueError("register_capability takes a migrated contract")
    if not (0 < c.timeout_s <= 3600):
        raise ValueError("timeout_s must be above 0 and at most 3600")
    r = c.retry
    if not (isinstance(r.max_attempts, int) and 1 <= r.max_attempts <= 10):
        raise ValueError("retry.max_attempts must be an int from 1 to 10")
    bad = [k for k in r.retry_on if k not in FAILURE_KINDS]
    if bad:
        raise ValueError(f"retry_on holds unknown failure kinds: {bad}")
    if c.idempotency != l3.Idempotency.PURE and "timeout" in r.retry_on:
        raise ValueError("a contract that is not pure must not retry a timeout: the outcome is unknown")
    if c.idempotency == l3.Idempotency.LOOKUP and not c.has_lookup:
        raise ValueError("idempotency 'lookup' needs has_lookup")
    if not isinstance(c.args_schema, dict) or c.args_schema.get("type") != "object":
        raise ValueError("args_schema must be a JSON Schema object")
    if not c.verify:
        raise ValueError("a contract says what its verify step inspects")


async def _invoke(fn: Callable[..., Any], *a: Any) -> Any:
    """Call a sync or async function without blocking the loop."""
    if inspect.iscoroutinefunction(fn):
        return await fn(*a)
    out = await asyncio.to_thread(fn, *a)
    if inspect.isawaitable(out):
        out = await out
    return out


async def _in_daemon_thread(fn: Callable[..., Any], kwargs: dict) -> Any:
    """Run a sync adapter in its own daemon thread. A timed-out adapter is abandoned there, so neither the call nor
    the end of the event loop waits for it (the default executor would make asyncio.run() wait)."""
    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()
    ctx = contextvars.copy_context()

    def settle(setter: Callable[[Any], None], value: Any) -> None:
        if not fut.done():
            setter(value)

    def post(setter: Callable[[Any], None], value: Any) -> None:
        try:
            loop.call_soon_threadsafe(settle, setter, value)
        except RuntimeError:  # the loop ended while an abandoned adapter was still running
            pass

    def work() -> None:
        try:
            out = ctx.run(fn, **kwargs)
        except BaseException as e:  # noqa: BLE001
            post(fut.set_exception, e)
        else:
            post(fut.set_result, out)

    threading.Thread(target=work, name="capability-adapter", daemon=True).start()
    return await fut


async def _run_adapter(fn: Callable[..., Any], args: dict, timeout_s: float | None) -> Any:
    if inspect.iscoroutinefunction(fn):
        coro = fn(**args)
        return await (coro if timeout_s is None else asyncio.wait_for(coro, timeout=timeout_s))
    work = _in_daemon_thread(fn, args)
    return await (work if timeout_s is None else asyncio.wait_for(work, timeout=timeout_s))


def _make_handler(entry: _Entry) -> Callable[..., Any]:
    async def handler(**args: Any) -> Any:
        ctx = _in_call.get()
        if ctx is not None:
            _in_call.set(None)  # taken: nothing running inside this act may reuse it
            if ctx.tool_name != entry.contract.tool_name:
                ctx = None
        if ctx is None:
            if reg.current_mission() is not None:
                return ToolFailure("Inside a mission this tool runs only through its capability contract.")
            # As before F14: the registry's own timeout and retries apply to what this raises.
            return await _run_adapter(entry.adapter, args, entry.legacy_timeout)
        if ctx.observe is not None:  # only now: the Warden has allowed this act, so the state may be read
            try:
                ctx.before = await _invoke(ctx.observe, dict(args))
            except Exception as e:  # noqa: BLE001
                ctx.observe_error = e
                return ToolFailure("observe step failed: the tool did not run")
        ctx.acted = True
        try:
            return await _run_adapter(entry.adapter, args, ctx.timeout_s)
        except (asyncio.TimeoutError, TimeoutError):
            return ToolFailure(f"Timeout after {ctx.timeout_s}s", kind="timeout")
        except (Exception, SystemExit) as e:  # noqa: BLE001 - the contract's retry policy decides, not the registry
            return ToolFailure(f"{type(e).__name__}: {e}", kind=reg._exception_kind(e))

    return handler


def register_capability(registry: ToolRegistry, contract: l3.CapabilityContract, adapter: Callable[..., Any], *,
                        observe: Callable[[dict], Any] | None = None,
                        verify: Callable[[dict, Any, ToolResult], l3.Verification],
                        lookup: Callable[[str], l3.LookupResult] | None = None,
                        adapter_name: str | None = None, persist: bool = True) -> l3.CapabilityContract:
    """Add a capability: its contract, the adapter behind it and its observe and verify steps. It is registered in
    `registry` under `contract.tool_name`. Raises ValueError for a contract that breaks the rules. Returns the
    contract as stored (its version is the latest in the Core State)."""
    _check_contract(contract)
    if not callable(adapter) or not callable(verify):
        raise ValueError("adapter and verify must be callable")
    if persist:
        contract = store.persist_contracts([contract])[0]
    existing = registry.tools.get(contract.tool_name)
    legacy = existing if existing is not None and contract.tool_name not in registry.contracts else None
    if legacy is not None:
        legacy_timeout = reg._registry_timeout_seconds(legacy)
    else:
        legacy_timeout = contract.timeout_s
    entry = _Entry(contract, adapter, adapter_name or contract.adapter, observe, verify, lookup, legacy_timeout)
    gated = contract.permission in (l3.Permission.GATED, l3.Permission.OWNER_SENDS)
    registry.tools[contract.tool_name] = ToolDefinition(
        name=contract.tool_name,
        description=contract.description,
        input_schema=contract.args_schema,
        handler=_make_handler(entry),
        requires_approval=legacy.requires_approval if legacy is not None else gated,
        category=legacy.category if legacy is not None else "capability",
        risk_level=legacy.risk_level if legacy is not None else ("medium" if gated else "low"),
        timeout_override=0,  # the handler owns the timing: the contract's timeout, and no registry retries in a call
    )
    registry.contracts[contract.tool_name] = entry
    _remember(contract)
    return contract


def swap_adapter(registry: ToolRegistry, name: str, adapter: Callable[..., Any], *, adapter_name: str) -> Callable:
    """Put a different implementation behind an existing contract. Returns the previous adapter."""
    entry = _entry(registry, name)
    if entry is None:
        raise KeyError(f"{name} has no capability contract")
    if not callable(adapter) or not adapter_name:
        raise ValueError("a callable adapter and an adapter_name are needed")
    previous = entry.adapter
    at = store.set_adapter(entry.contract.name, entry.contract.version, adapter_name)
    entry.adapter, entry.adapter_name = adapter, adapter_name
    entry.contract = dataclasses.replace(entry.contract, adapter=adapter_name, updated_at=at)
    _remember(entry.contract)
    return previous


async def lookup(registry: ToolRegistry, name: str, idem_key: str) -> l3.LookupResult:
    """Ask a capability whether the effect of `idem_key` happened. `cannot_tell` when it has no lookup."""
    entry = _entry(registry, name)
    if entry is None or entry.lookup is None or not entry.contract.has_lookup:
        return l3.LookupResult.CANNOT_TELL
    try:
        return l3.LookupResult(await _invoke(entry.lookup, idem_key))
    except Exception:  # noqa: BLE001
        return l3.LookupResult.CANNOT_TELL


# ---------------------------------------------------------------- the cycle


def _clip(value: Any) -> Any:
    value = events.redact(value)  # exactly what the tool_result event does
    if isinstance(value, str) and len(value) > _OUTPUT_CLIP:
        return value[:_OUTPUT_CLIP] + "...[clipped]"
    return value


def _failed_verification(why: str, exc: BaseException | None = None) -> l3.Verification:
    ev = {"error": type(exc).__name__} if exc is not None else {}
    return l3.Verification(ok=False, checked=why, evidence=ev, at=l3.now_iso())


def _write(result: l3.CallResult, mission_id: str | None) -> l3.CallResult:
    """Record one attempt: the row, then the capability_call event (after the registry's tool_result event)."""
    store.record_call(result)
    try:
        event_id = events.emit("capability_call", result.to_payload(), actor=ACTOR, session_id=mission_id)
        store.set_event_id(result.id, event_id)
        result = dataclasses.replace(result, event_id=event_id)
    except Exception as e:  # noqa: BLE001 - the act already happened and its row is written
        logger.warning("capability_call event not written: %s", type(e).__name__)
    return result


def _pre_act_refusal(name: str, version: int | None, why: str, kind: str, *, mission_id: str | None,
                     step_id: int | None, idem_key: str | None, brain: str | None, model: str | None,
                     personal: bool, attempt: int = 1) -> l3.CallResult:
    """A refusal before anything ran and before the Warden was asked (no contract, bad arguments, a personal step for
    the Claude plan). The row says warden 'deny', since nothing was allowed."""
    now = l3.now_iso()
    if personal and brain == l3.CLAUDE_PLAN:
        brain = None  # the table refuses a personal row with brain 'claude-plan'; the output says what happened
    return _write(l3.CallResult(
        id=uuid.uuid4().hex, capability=name, contract_version=version, mission_id=mission_id, step_id=step_id,
        idem_key=idem_key, attempt=attempt, status=l3.CallStatus.REFUSED, failure_kind=kind,
        warden=l3.WardenDecision.DENY, output=_clip(why), verification=None, cost=l3.CostActual(), duration_ms=0.0,
        brain=brain, model=model, personal=personal, started_at=now, finished_at=now), mission_id)


async def _attempt(registry: ToolRegistry, entry: _Entry, name: str, args: dict, attempt: int, *,
                   state_check: Callable[..., Any] | None = None, mission_id: str | None,
                   step_id: int | None, idem_key: str | None, brain: str | None,
                   model: str | None, personal: bool) -> l3.CallResult:
    c = entry.contract
    started, t0 = l3.now_iso(), time.perf_counter()
    status = l3.CallStatus.FAILED
    warden = l3.WardenDecision.ALLOW if reg.guard_on() else l3.WardenDecision.OFF
    verification: l3.Verification | None = None

    def row(*, s: l3.CallStatus, k: str | None, out: Any, v: l3.Verification | None) -> l3.CallResult:
        ms = (time.perf_counter() - t0) * 1000
        return _write(l3.CallResult(
            id=uuid.uuid4().hex, capability=name, contract_version=c.version, mission_id=mission_id,
            step_id=step_id, idem_key=idem_key, attempt=attempt, status=s,
            failure_kind=None if s == l3.CallStatus.OK else (k or "other"), warden=warden, output=_clip(out),
            verification=v, cost=l3.CostActual(seconds=round(ms / 1000, 4)), duration_ms=ms, brain=brain,
            model=model, personal=personal, started_at=started, finished_at=l3.now_iso()), mission_id)

    ctx = _CallCtx(c.tool_name, c.timeout_s, observe=entry.observe)
    token = _in_call.set(ctx)
    try:
        res = await registry.execute(c.tool_name, dict(args), actor=ACTOR, session_id=mission_id)
    except BaseException as e:  # cancelled or interrupted: the act may have happened, so it still leaves a row
        _in_call.set(None)
        row(s=l3.CallStatus.UNKNOWN if ctx.acted else l3.CallStatus.FAILED, k="cancelled", out=type(e).__name__,
            v=None)
        raise
    finally:
        _in_call.reset(token)

    if ctx.observe_error is not None:
        return row(s=l3.CallStatus.FAILED, k="other", out="observe step failed",
                   v=_failed_verification("observe step raised", ctx.observe_error))
    if not res.success:
        k = res.failure_kind or "other"
        if res.failure_kind == REFUSED:
            status = l3.CallStatus.REFUSED
            if res.error.startswith("Warden denied"):
                warden = l3.WardenDecision.DENY
        elif k == "timeout":
            status = l3.CallStatus.UNKNOWN
        return row(s=status, k=k, out=res.error, v=None)

    # The act happened. A verify that fails, raises or exits leaves it acted but unverified: never rerun.
    try:
        v = await _invoke(state_check or entry.verify, dict(args), ctx.before, res)
        if not isinstance(v, l3.Verification):
            raise TypeError("verify must return a Verification")
        verification = v if v.at else dataclasses.replace(v, at=l3.now_iso())
    except (Exception, SystemExit) as e:  # noqa: BLE001 - a verify that breaks is a call that is not ok
        return row(s=l3.CallStatus.FAILED, k=UNVERIFIED, out=res.output,
                   v=_failed_verification("verify step raised", e))
    if not verification.ok:
        return row(s=l3.CallStatus.FAILED, k=UNVERIFIED, out=res.output, v=verification)
    return row(s=l3.CallStatus.OK, k=None, out=res.output, v=verification)


async def call(registry: ToolRegistry, name: str, args: dict, *, mission_id: str | None = None,
               brain: str | None = None, model: str | None = None, personal: bool | None = None,
               step_id: int | None = None, idem_key: str | None = None,
               state_check: Callable[..., Any] | None = None, **_unused: Any) -> l3.CallResult:
    """One call through the contract: observe, plan, act, verify, record. Returns the CallResult of the last attempt.

    Never raises for a tool or verify problem: the result says what happened. An unknown outcome (timeout) is not
    retried. Every attempt leaves a `capability_calls` row and a `capability_call` event."""
    l3.check_brain(brain)
    mission_id = mission_id or reg.current_mission()
    entry = _entry(registry, name)
    common = dict(mission_id=mission_id, step_id=step_id, idem_key=idem_key, brain=brain, model=model)
    if entry is None:
        return _pre_act_refusal(name, None, f"{name} has no capability contract", REFUSED,
                                personal=True if personal is None else personal, **common)
    c = entry.contract
    is_personal = c.personal if personal is None else bool(personal)
    if brain == l3.CLAUDE_PLAN and (c.personal or is_personal):
        return _pre_act_refusal(name, c.version, "a personal step never goes to the Claude plan brain", REFUSED,
                                personal=True, **common)
    if c.permission == l3.Permission.REFUSED:
        return _pre_act_refusal(name, c.version, f"{name} is refused by its contract", REFUSED,
                                personal=is_personal, **common)
    if not isinstance(args, dict):
        return _pre_act_refusal(name, c.version, "arguments must be an object", "invalid_args",
                                personal=is_personal, **common)
    errors = validate(args, c.args_schema)
    if errors:
        return _pre_act_refusal(name, c.version, "; ".join(errors)[:500], "invalid_args",
                                personal=is_personal, **common)

    last: l3.CallResult | None = None
    for attempt in range(1, c.retry.max_attempts + 1):
        last = await _attempt(registry, entry, name, args, attempt, personal=is_personal,
                              state_check=state_check, **common)
        again = (last.status == l3.CallStatus.FAILED and last.failure_kind in c.retry.retry_on
                 and attempt < c.retry.max_attempts)
        if not again:
            break
        delay = c.retry.backoff_s * (c.retry.backoff_factor ** (attempt - 1))
        if delay > 0:
            await asyncio.sleep(delay)
    assert last is not None
    return last
