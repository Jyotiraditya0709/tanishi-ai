"""F12 rule-3 strengthening: what one act does and how its outcome is judged, in tanishi.missions.runner.

Names: tanishi.missions.runner, tanishi.capabilities. The registry is a fake with a programmable execute(); the F14
`call` and `lookup` are replaced by small async fakes. No process, no sleep.
"""
# ruff: noqa: F811, RUF059
import asyncio
import dataclasses
import importlib
import inspect
import json
import types
import typing

import pytest
from f12_rule3_kit import FakeReg, FakeTime, fail_result, ok_result, world  # noqa: F401

from tanishi.core_state import events, l3
from tanishi.missions.store import tx

runner = importlib.import_module("tanishi.missions.runner")
capabilities = importlib.import_module("tanishi.capabilities")
caps_core = importlib.import_module("tanishi.capabilities.core")
VER = l3.Verification(ok=True, checked="c", evidence={"e": 1}, at="T")


def srow(world, sid):
    return world.q("SELECT * FROM mission_steps WHERE id=?", sid)[0]


def kinds(world, kind, mid=None):
    sql = "SELECT * FROM events WHERE kind=?" + (" AND session_id=?" if mid else "") + " ORDER BY id"
    return world.q(sql, *((kind, mid) if mid else (kind,)))


def claimed(world, registry=None, steps=None, state="claimed", **opts):
    mid = world.mission(steps)
    r = world.open(registry, **opts)
    step = r._claim()
    if state == "intent":
        r._guard(step, "state='intent'", ("claimed",))
    return r, step, mid


# ================================================================ _act


def _reg(behave=None, **tool):
    reg = FakeReg()
    reg.add("c", **tool)
    if behave:
        reg.behave["c"] = behave
    return reg


def test_act_returns_the_tools_output_as_a_dict_and_names_the_step_to_the_registry(world):
    seen = {}

    def behave(name, tool_input):
        call = runner.current_call()
        seen["key"], seen["token"] = call.idem_key, call
        return ok_result(output='{"a": 1}')

    reg = _reg(behave)
    r, step, mid = claimed(world, reg, steps=[{"capability": "c", "input": {"n": 3}}])
    assert r._act(step) == ("ok", ({"a": 1}, None))
    assert reg.calls == [("c", {"n": 3}, "tanishi", mid, None)]
    assert seen["key"] == step.idem_key
    assert runner.current_call() is None  # the step's call is not left behind
    assert r._loop is not None
    reg.behave["c"] = lambda n, i: ok_result(output="plain text")
    assert r._act(step) == ("ok", ({"text": "plain text"}, None))
    reg.behave["c"] = lambda n, i: ok_result(output="[1, 2]")
    assert r._act(step) == ("ok", ({"value": [1, 2]}, None))


def test_act_keeps_the_event_loop_it_made(world):
    reg = _reg()
    r, step, _ = claimed(world, reg)
    r._act(step)
    loop = r._loop
    r._act(step)
    assert r._loop is loop
    r._loop.close()


def test_act_hands_the_tool_a_handler_that_notes_exceptions_and_puts_the_original_back(world):
    original = lambda **kw: "x"
    reg = FakeReg()
    reg.add("c", original)
    inside = {}

    def behave(name, tool_input):
        inside["handler"] = reg.tools["c"].handler
        return ok_result()

    reg.behave["c"] = behave
    r, step, _ = claimed(world, reg)
    r._act(step)
    assert inside["handler"] is not original and reg.tools["c"].handler is original
    r2, step2, _ = claimed(world, reg, adapters={"c": object()})
    r2._act(step2)
    assert inside["handler"] is original and reg.tools["c"].handler is original  # an adapter tool notes its own


def test_act_restores_the_handler_even_when_the_registry_breaks(world):
    original = lambda **kw: "x"
    reg = FakeReg()
    reg.add("c", original)
    reg.behave["c"] = lambda n, i: (_ for _ in ()).throw(RuntimeError("registry broke"))
    r, step, _ = claimed(world, reg)
    assert r._act(step) == ("unknown", "registry broke")
    assert reg.tools["c"].handler is original and runner.current_call() is None


def test_act_an_exception_in_the_registry_is_an_unknown_outcome_with_a_clipped_message(world):
    reg = _reg(lambda n, i: (_ for _ in ()).throw(RuntimeError("e" * 300)))
    r, step, _ = claimed(world, reg)
    assert r._act(step) == ("unknown", "e" * 200)


def test_act_a_fence_inside_the_registry_is_not_swallowed(world):
    reg = _reg()
    r, step, _ = claimed(world, reg)
    reg.behave["c"] = lambda n, i: (_ for _ in ()).throw(runner.Fenced(step))
    with pytest.raises(runner.Fenced):
        r._act(step)
    assert runner.current_call() is None


@pytest.mark.parametrize("error,approved,want", [
    ("Warden denied c: no", False, "denied"), ("Warden denied c: no", True, "denied"),
    ("c requires approval", False, "needs_approval"), ("c requires approval", True, "denied"),
    ("declined", False, "denied")])
def test_act_a_refusal_is_a_denial_unless_it_only_wants_an_approval(world, error, approved, want):
    reg = _reg(lambda n, i: fail_result(error, "refused"))
    r, step, _ = claimed(world, reg)
    step.policy.approved = approved
    assert r._act(step) == (want, error)


@pytest.mark.parametrize("error", ["requires approval " + "z" * 400, "no " + "y" * 400])
def test_act_a_refusal_message_is_clipped_to_three_hundred(world, error):
    reg = _reg(lambda n, i: fail_result(error, "refused"))
    r, step, _ = claimed(world, reg)
    kind, msg = r._act(step)
    assert len(msg) == 300 and msg == error[:300]
    step.policy.approved = True
    assert r._act(step) == ("denied", error[:300])


def test_act_a_failure_that_is_not_a_refusal(world):
    long = "f" * 400
    reg = _reg(lambda n, i: fail_result(long, "other"))
    r, step, _ = claimed(world, reg)
    assert r._act(step) == ("clean", "f" * 300)
    reg.behave["c"] = lambda n, i: fail_result(long, "timeout")
    assert r._act(step) == ("unknown", "f" * 300)
    reg.behave["c"] = lambda n, i: fail_result("", "")
    assert r._act(step) == ("clean", "")


def test_act_a_failure_after_an_exception_is_unknown_and_after_a_refused_connection_not_sent(world):
    def raised(name, tool_input):
        runner.current_call().raised = OSError("reset")
        return fail_result("e" * 400, "other")

    def not_sent(name, tool_input):
        runner.current_call().not_sent = True
        runner.current_call().raised = ConnectionRefusedError("no")
        return fail_result("e", "other")

    reg = _reg(raised)
    r, step, _ = claimed(world, reg)
    assert r._act(step) == ("unknown", "e" * 300)
    reg.behave["c"] = not_sent
    assert r._act(step) == ("not_sent", "connection refused: nothing was sent")


def test_act_a_handler_that_raises_is_noted_through_the_wrapper(world):
    reg = FakeReg()

    def handler(**kw):
        raise ValueError("handler broke")

    reg.add("c", handler)

    async def behave(name, tool_input):
        try:
            reg.tools["c"].handler(**tool_input)
        except ValueError as exc:
            return fail_result(str(exc), "other")

    reg.behave["c"] = behave
    r, step, _ = claimed(world, reg)
    assert r._act(step) == ("unknown", "handler broke")


def test_act_a_real_adapter_that_is_refused_is_not_sent(world):
    class Svc:
        def act(self, tool_input, idem_key):
            raise ConnectionRefusedError("down")

    from tanishi.tools.registry import ToolRegistry

    reg = ToolRegistry()
    mid = world.mission([{"capability": "svc.do", "input": {"n": 1}}])
    r = world.open(reg, adapters={"svc.do": Svc()})
    step = r._claim()
    assert r._act(step) == ("not_sent", "connection refused: nothing was sent")
    assert "svc.do" in reg.tools and mid


def test_act_demands_a_contract_when_it_is_required(world):
    reg = _reg()
    r, step, _ = claimed(world, reg, require_contract=True)
    assert r._act(step) == ("denied", "c has no capability contract, so it cannot run inside a mission")
    assert reg.calls == []
    r2, step2, _ = claimed(world, reg, require_contract=True, adapters={"c": object()})
    assert r2._act(step2)[0] == "ok"
    r3, step3, _ = claimed(world, reg)
    assert r3._act(step3)[0] == "ok"


def test_act_sends_a_contracted_capability_down_the_contract_path(world, monkeypatch):
    reg = _reg()
    reg.contracts["c"] = types.SimpleNamespace(contract=types.SimpleNamespace(name="c"))
    r, step, _ = claimed(world, reg, require_contract=True)
    seen = {}

    def fake(step_):
        seen["call"] = runner.current_call()
        return ("ok", "via contract")

    monkeypatch.setattr(r, "_act_contract", fake)
    assert r._act(step) == ("ok", "via contract")
    assert seen["call"].idem_key == step.idem_key and reg.calls == [] and runner.current_call() is None
    assert r._loop is not None


def _approval_probe(world, previous, approved, asks):
    """Run an act whose tool asks the approval callback four questions; return the answers."""
    answers = []

    def behave(name, tool_input):
        cb = reg._approval_callback
        answers.append(("during", cb is previous))
        if cb is not None:
            answers.append(cb("c", {"n": 1}))
            answers.append(cb("c", {"n": 1}))
            answers.append(cb("other", {"n": 1}))
            answers.append(cb("c", {"n": 2}))
        return ok_result()

    reg = _reg(behave)
    reg._approval_callback = previous
    r, step, _ = claimed(world, reg, steps=[{"capability": "c", "input": {"n": 1}}])
    step.policy.approved = approved
    r._act(step)
    return reg, answers


def test_act_an_approved_step_is_approved_once_for_its_own_call_only(world):
    reg, answers = _approval_probe(world, None, True, True)
    assert answers == [("during", False), True, False, False, False]
    assert reg._approval_callback is None  # put back
    previous = lambda name, tool_input: "yes" if name == "other" else 0
    reg, answers = _approval_probe(world, previous, True, True)
    assert answers == [("during", False), True, False, True, False]
    assert reg._approval_callback is previous


def test_act_an_unapproved_step_leaves_the_approval_callback_alone(world):
    previous = lambda name, tool_input: True
    reg, answers = _approval_probe(world, previous, False, True)
    assert answers == [("during", True), True, True, True, True] and reg._approval_callback is previous
    reg, answers = _approval_probe(world, None, False, True)
    assert answers == [("during", True)] and reg._approval_callback is None


# ================================================================ _bounded


def _bounded(r, step, coro_fn, monkeypatch):
    seen = []
    real = asyncio.wait_for

    async def spy(coro, timeout):
        seen.append(timeout)
        return await real(coro, timeout=timeout)

    monkeypatch.setattr(runner.asyncio, "wait_for", spy)

    async def go():
        return await r._bounded(step, coro_fn())

    return asyncio.run(go()), seen


async def _value():
    return "v"


def test_bounded_runs_unbounded_when_nothing_limits_the_act(world, monkeypatch):
    r, step, _ = claimed(world, _reg())
    assert _bounded(r, step, _value, monkeypatch) == ("v", [])


def test_bounded_uses_the_explicit_timeout_and_the_wall_clock_whichever_is_less(world, monkeypatch):
    clock = FakeTime()
    monkeypatch.setattr(runner, "time", clock)
    r, step, _ = claimed(world, _reg(timeout_override=7))
    assert _bounded(r, step, _value, monkeypatch) == ("v", [7.0])
    r._deadline = 1010.0
    assert _bounded(r, step, _value, monkeypatch) == ("v", [7.0])
    r._deadline = 1003.0
    assert _bounded(r, step, _value, monkeypatch) == ("v", [3.0])
    r._deadline = 999.0  # already past: a small positive floor, not zero or negative
    assert _bounded(r, step, _value, monkeypatch) == ("v", [0.05])
    r._deadline = 1000.04
    assert _bounded(r, step, _value, monkeypatch)[1] == [0.05]
    r2, step2, _ = claimed(world, _reg(timeout_override=0))
    r2._deadline = 1020.0
    assert _bounded(r2, step2, _value, monkeypatch) == ("v", [20.0])  # only the wall clock
    r2._deadline = None
    assert _bounded(r2, step2, _value, monkeypatch) == ("v", [])


def test_bounded_cuts_off_a_slow_act(world):
    r, step, _ = claimed(world, _reg(timeout_override=0.01))

    async def slow():
        await asyncio.sleep(5)

    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(r._bounded(step, slow()))


# ================================================================ _act_contract


class Entry(types.SimpleNamespace):
    pass


def _entry(adapter, schema=None, name="cap", verify=None):
    contract = types.SimpleNamespace(name=name, args_schema=schema)
    return Entry(adapter=adapter, contract=contract, verify=verify)


def _result(status="ok", failure_kind=None, output=None, verification=None, cost=None):
    return types.SimpleNamespace(status=status, failure_kind=failure_kind, output=output, verification=verification,
                                 cost=cost)


class FakeCall:
    """Stands in for tanishi.capabilities.call: records its arguments, runs the entry's adapter, returns `result`."""

    def __init__(self, result=None, entry=None, raise_=None):
        self.result, self.entry, self.raise_ = result or _result(), entry, raise_
        self.seen, self.adapter_seen, self.hook, self.scope = [], [], None, None

    async def __call__(self, registry, name, args, *, mission_id, step_id, idem_key, brain, model, personal):
        self.seen.append({"registry": registry, "name": name, "args": dict(args), "mission_id": mission_id,
                          "step_id": step_id, "idem_key": idem_key, "brain": brain, "model": model,
                          "personal": personal})
        self.hook = caps_core._before_verify.get()
        self.scope = caps_core.reg.current_mission()
        if self.raise_:
            raise self.raise_
        if self.entry is not None and self.entry.adapter is not None:
            self.adapter_seen.append(inspect.iscoroutinefunction(self.entry.adapter))
            try:
                out = self.entry.adapter(**args)
                if inspect.isawaitable(out):
                    await out
            except Exception as exc:  # noqa: BLE001 - F14 turns it into a failed result
                return _result("failed", "other", str(exc))
        return self.result


def _contract_setup(world, monkeypatch, adapter=None, schema=None, result=None, steps=None, raise_=None, entry=True,
                    **step_kw):
    reg = FakeReg()
    reg.add("c")
    e = _entry(adapter, schema) if entry else None
    if e is not None:
        reg.contracts["c"] = e
    r, step, mid = claimed(world, reg, steps=steps, state="intent")
    fake = FakeCall(result, e, raise_)
    monkeypatch.setattr(capabilities, "call", fake)
    return r, step, mid, e, fake


def test_act_contract_calls_the_contract_layer_inside_the_mission_with_the_step_identity(world, monkeypatch):
    steps = [{"capability": "c", "input": {"n": 1}, "brain": "claude-plan", "model": "m", "personal": False}]
    r, step, mid, e, fake = _contract_setup(world, monkeypatch, steps=steps)
    assert r._act_contract(step) == ("ok", ({"value": None}, None))
    assert fake.seen == [{"registry": r.registry, "name": "c", "args": {"n": 1}, "mission_id": mid,
                          "step_id": step.id, "idem_key": step.idem_key, "brain": "claude-plan", "model": "m",
                          "personal": False}]
    assert fake.scope == mid and caps_core.reg.current_mission() is None
    assert callable(fake.hook) and caps_core._before_verify.get() is None
    fake.hook()  # the step is in intent with a live lease: the recheck passes
    r.conn.execute("UPDATE mission_steps SET fence=fence+1")
    with pytest.raises(runner.Fenced):
        fake.hook()


def test_act_contract_the_fence_hook_stops_a_stale_runner_before_it_verifies(world, monkeypatch):
    r, step, mid, e, fake = _contract_setup(world, monkeypatch)
    r._act_contract(step)
    r.conn.execute("UPDATE mission_steps SET state='unknown'")
    with pytest.raises(runner.Fenced):
        fake.hook()
    r.conn.execute("UPDATE mission_steps SET state='intent', lease_until_ms=?", (l3.wall_ms() - 1,))
    with pytest.raises(runner.Fenced):
        fake.hook()


def test_act_contract_adds_the_key_to_the_args_only_when_the_contract_declares_it(world, monkeypatch):
    declared = {"properties": {"idem_key": {"type": "string"}, "n": {}}}
    r, step, mid, e, fake = _contract_setup(world, monkeypatch, schema=declared, steps=[{"capability": "c",
                                                                                         "input": {"n": 1}}])
    r._act_contract(step)
    assert fake.seen[0]["args"] == {"n": 1, "idem_key": step.idem_key}
    assert step.input == {"n": 1}  # the step's own input is not edited
    r, step, mid, e, fake = _contract_setup(world, monkeypatch, schema=declared,
                                            steps=[{"capability": "c", "input": {"n": 1, "idem_key": "mine"}}])
    r._act_contract(step)
    assert fake.seen[0]["args"]["idem_key"] == "mine"
    for schema in ({"properties": {"n": {}}}, {}, None, {"properties": None}):
        r, step, mid, e, fake = _contract_setup(world, monkeypatch, schema=schema)
        r._act_contract(step)
        assert "idem_key" not in fake.seen[0]["args"], schema
    r, step, mid, e, fake = _contract_setup(world, monkeypatch, entry=False)
    assert r._act_contract(step) == ("ok", ({"value": None}, None)) and fake.seen[0]["args"] == step.input


class KeyAdapter:
    def __init__(self):
        self.seen = []

    def __call__(self, n=0, idem_key=None):
        self.seen.append({"n": n, "idem_key": idem_key})
        return "fine"


class PlainAdapter:
    def __init__(self):
        self.seen = []

    def __call__(self, **kw):
        self.seen.append(kw)


class AsyncCallable:
    def __init__(self):
        self.seen = []

    async def __call__(self, n=0, idem_key=None):
        self.seen.append({"n": n, "idem_key": idem_key})


def test_act_contract_gives_an_adapter_that_wants_it_the_step_key(world, monkeypatch):
    inner = KeyAdapter()
    r, step, mid, e, fake = _contract_setup(world, monkeypatch, adapter=inner,
                                            steps=[{"capability": "c", "input": {"n": 4}}])
    r._act_contract(step)
    assert inner.seen == [{"n": 4, "idem_key": step.idem_key}] and e.adapter is inner
    assert fake.adapter_seen == [False]
    inner2 = KeyAdapter()
    r, step, mid, e, fake = _contract_setup(world, monkeypatch, adapter=inner2,
                                            steps=[{"capability": "c", "input": {"n": 4, "idem_key": "own"}}])
    r._act_contract(step)
    assert inner2.seen == [{"n": 4, "idem_key": "own"}]


def test_act_contract_does_not_push_a_key_at_an_adapter_that_does_not_take_one(world, monkeypatch):
    inner = PlainAdapter()
    r, step, mid, e, fake = _contract_setup(world, monkeypatch, adapter=inner,
                                            steps=[{"capability": "c", "input": {"n": 4}}])
    r._act_contract(step)
    assert inner.seen == [{"n": 4}]

    class NoSignature:
        calls: typing.ClassVar[list] = []

        @property
        def __signature__(self):
            raise ValueError("no signature")

        def __call__(self, **kw):
            NoSignature.calls.append(kw)

    r, step, mid, e, fake = _contract_setup(world, monkeypatch, adapter=NoSignature(),
                                            steps=[{"capability": "c", "input": {"n": 1}}])
    assert r._act_contract(step)[0] == "ok"
    assert NoSignature.calls == [{"n": 1}]

    class BadSignature(NoSignature):
        @property
        def __signature__(self):
            raise TypeError("no signature")

    NoSignature.calls = []
    r, step, mid, e, fake = _contract_setup(world, monkeypatch, adapter=BadSignature())
    assert r._act_contract(step)[0] == "ok"


def test_act_contract_watches_async_adapters_with_an_async_wrapper(world, monkeypatch):
    inner = AsyncCallable()
    r, step, mid, e, fake = _contract_setup(world, monkeypatch, adapter=inner,
                                            steps=[{"capability": "c", "input": {"n": 2}}])
    r._act_contract(step)
    assert fake.adapter_seen == [True] and inner.seen == [{"n": 2, "idem_key": step.idem_key}] and e.adapter is inner

    async def coro_fn(n=0):
        return n

    r, step, mid, e, fake = _contract_setup(world, monkeypatch, adapter=coro_fn)
    r._act_contract(step)
    assert fake.adapter_seen == [True]
    r, step, mid, e, fake = _contract_setup(world, monkeypatch, adapter=KeyAdapter())
    r._act_contract(step)
    assert fake.adapter_seen == [False]


@pytest.mark.parametrize("adapter_kind", ["sync", "async"])
def test_act_contract_notes_an_exception_raised_by_the_adapter(world, monkeypatch, adapter_kind):
    boom = RuntimeError("adapter blew up")

    def sync_adapter(**kw):
        raise boom

    async def async_adapter(**kw):
        raise boom

    r, step, mid, e, fake = _contract_setup(world, monkeypatch, adapter=sync_adapter if adapter_kind == "sync"
                                            else async_adapter)
    call = runner.Call(idem_key=step.idem_key)
    token = runner._CURRENT.set(call)
    try:
        assert r._act_contract(step) == ("unknown", "adapter blew up")
    finally:
        runner._CURRENT.reset(token)
    assert call.raised is boom


def test_act_contract_puts_the_adapter_back_when_the_call_itself_breaks(world, monkeypatch):
    inner = PlainAdapter()
    r, step, mid, e, fake = _contract_setup(world, monkeypatch, adapter=inner, raise_=RuntimeError("layer broke"))
    with pytest.raises(RuntimeError, match="layer broke"):
        r._act_contract(step)
    assert e.adapter is inner
    r, step, mid, e, fake = _contract_setup(world, monkeypatch, adapter=None, raise_=RuntimeError("again"))
    with pytest.raises(RuntimeError):
        r._act_contract(step)
    assert e.adapter is None


def test_act_contract_records_what_the_call_says_it_cost(world, monkeypatch):
    cost = l3.CostActual(usd=0.5, tokens=9, seconds=1.5, brain_calls=2)
    r, step, mid, e, fake = _contract_setup(world, monkeypatch, result=_result(cost=cost))
    r._act_contract(step)
    assert r._cost == {"usd": 0.5, "tokens": 9, "seconds": 1.5, "brain_calls": 2}
    for not_a_cost in (None, {"usd": 1}, 5):
        r, step, mid, e, fake = _contract_setup(world, monkeypatch, result=_result(cost=not_a_cost))
        r._act_contract(step)
        assert r._cost is None
    r, step, mid, e, fake = _contract_setup(world, monkeypatch, result=types.SimpleNamespace(
        status="ok", failure_kind=None, output=None, verification=None))
    r._act_contract(step)
    assert r._cost is None


class Status(str):
    """Like l3's StrEnum: str() gives the value."""


def _bad(checked="observe step raised: x"):
    return l3.Verification(ok=False, checked=checked)


@pytest.mark.parametrize("res,raised,want", [
    (_result("ok", None, '{"a": 1}', VER), False, ("ok", ({"a": 1}, VER))),
    (_result("ok", None, "words", None), False, ("ok", ({"text": "words"}, None))),
    (_result(Status("ok"), None, None), False, ("ok", ({"value": None}, None))),
    (_result("plan_limit", "plan_limit", "resets at noon"), False, ("plan_limit", "resets at noon")),
    (_result("plan_limit", "plan_limit", None), False, ("plan_limit", "plan_limit")),
    (_result("refused", "invalid_args", "bad args"), False, ("clean", "bad args")),
    (_result("refused", "denied", "warden said no"), False, ("denied", "warden said no")),
    (_result("refused", None, None), False, ("denied", "")),
    (_result("unknown", "timeout", "lost it"), False, ("unknown", "lost it")),
    (_result("unknown", None, None), False, ("unknown", "")),
    (_result("failed", "other", "it broke"), False, ("clean", "it broke")),
    (_result("failed", None, None), False, ("clean", "")),
    (_result("failed", "other", "it broke"), True, ("unknown", "it broke")),
    (_result("failed", "timeout", "slow"), False, ("unknown", "slow")),
    (_result("failed", "timeout", "slow"), True, ("unknown", "slow")),
    (_result("failed", "other", "x", _bad("observe step raised: x")), True, ("clean", "x")),
    (_result("failed", "other", "x", _bad("the file is missing")), False, ("verify_failed", "the file is missing")),
    (_result("failed", "other", "x", _bad("the file is missing")), True, ("verify_failed", "the file is missing")),
    (_result("failed", "other", "x", VER), False, ("clean", "x")),
    (_result("failed", "other", "x", VER), True, ("unknown", "x")),
    (_result("something_else", "other", "x"), False, ("clean", "x")),
    (_result("something_else", "other", "x"), True, ("unknown", "x")),
])
def test_act_contract_reads_the_result_into_an_outcome(world, monkeypatch, res, raised, want):
    r, step, mid, e, fake = _contract_setup(world, monkeypatch, result=res)
    call = runner.Call(idem_key=step.idem_key)
    call.raised = RuntimeError("x") if raised else None
    token = runner._CURRENT.set(call)
    try:
        assert r._act_contract(step) == want
    finally:
        runner._CURRENT.reset(token)


def test_act_contract_clips_the_message_and_works_without_a_step_call(world, monkeypatch):
    long = "m" * 400
    r, step, mid, e, fake = _contract_setup(world, monkeypatch, result=_result("failed", "other", long))
    assert runner.current_call() is None
    assert r._act_contract(step) == ("clean", "m" * 300)  # no call in progress: nothing was noted
    for status in ("plan_limit", "refused", "unknown"):
        r, step, mid, e, fake = _contract_setup(world, monkeypatch, result=_result(status, "x", long))
        assert r._act_contract(step)[1] == "m" * 300
    r, step, mid, e, fake = _contract_setup(world, monkeypatch, result=_result("failed", "timeout", None))
    assert r._act_contract(step) == ("unknown", "timeout")
    r, step, mid, e, fake = _contract_setup(world, monkeypatch, result=_result("failed", None, "out"))
    assert r._act_contract(step) == ("clean", "out")


# ================================================================ _finish_ok


class Verifier:
    def __init__(self, raw=None, exc=None, lookup=None):
        self.raw, self.exc, self.seen = raw, exc, []
        if lookup is not None:
            self.lookup = lookup

    def verify(self, tool_input, output):
        self.seen.append((tool_input, output))
        if self.exc:
            raise self.exc
        return self.raw


class AsyncVerifier(Verifier):
    async def verify(self, tool_input, output):
        return Verifier.verify(self, tool_input, output)


def _intent(world, adapter=None, **kw):
    reg = FakeReg()
    reg.add("svc")
    mid = world.mission([{"capability": "svc", "input": {"n": 1}}])
    r = world.open(reg, adapters={"svc": adapter} if adapter else None, **kw)
    step = r._claim()
    r._guard(step, "state='intent'", ("claimed",))
    return r, step, mid


def test_finish_ok_commits_a_verified_step(world):
    v = Verifier({"ok": True, "checked": "the row exists", "evidence": {"row": 1}})
    r, step, mid = _intent(world, v)
    r._finish_ok(step, {"out": 1})
    row = srow(world, step.id)
    assert row["state"] == "done" and json.loads(row["output"]) == {"out": 1}
    assert json.loads(row["verification"])["checked"] == "the row exists"
    assert v.seen == [({"n": 1}, {"out": 1})]
    assert len(kinds(world, "step_done", mid)) == 1


def test_finish_ok_awaits_an_async_verify(world):
    v = AsyncVerifier({"ok": True, "checked": "async proof"})
    r, step, mid = _intent(world, v)
    r._loop = asyncio.new_event_loop()
    r._finish_ok(step, {})
    assert json.loads(srow(world, step.id)["verification"])["checked"] == "async proof"
    r._loop.close()


def test_finish_ok_prefers_the_verification_it_was_given(world):
    v = Verifier({"ok": False, "checked": "should not be asked"})
    r, step, mid = _intent(world, v)
    r._finish_ok(step, {"o": 2}, l3.Verification(ok=True, checked="contract proof", evidence={"k": 1}, at="T9"))
    assert v.seen == []
    ver = json.loads(srow(world, step.id)["verification"])
    assert ver == {"ok": True, "checked": "contract proof", "evidence": {"k": 1}, "at": "T9"}


def test_finish_ok_without_a_verify_records_a_digest_of_the_output(world):
    import hashlib

    r, step, mid = _intent(world)
    r._finish_ok(step, {"b": 2, "a": 1})
    ver = json.loads(srow(world, step.id)["verification"])
    assert ver["ok"] is True and ver["checked"] == "the tool reported success (no verify step yet)"
    assert ver["evidence"] == {"output_sha256": hashlib.sha256(b'{"a":1,"b":2}').hexdigest()}
    r2, step2, _ = _intent(world, types.SimpleNamespace(verify=None))
    r2._finish_ok(step2, {})
    assert json.loads(srow(world, step2.id)["verification"])["checked"].startswith("the tool reported")


def test_finish_ok_fails_a_step_whose_verification_says_no(world):
    v = Verifier({"ok": False, "checked": "c" * 400})
    r, step, mid = _intent(world, v)
    r._finish_ok(step, {})
    row = srow(world, step.id)
    dead = world.q("SELECT * FROM dead_letters")[0]
    assert row["state"] == "failed" and dead["reason_code"] == "verify_failed"
    assert dead["reason"] == ("verification failed: " + "c" * 400)[:300] and len(dead["reason"]) == 300


def test_finish_ok_a_verify_that_cannot_inspect_sends_the_step_to_lookup(world):
    v = Verifier(exc=RuntimeError("cannot reach the service"), lookup=lambda key: {"status": "absent"})
    r, step, mid = _intent(world, v)
    r._finish_ok(step, {})
    assert srow(world, step.id)["state"] == "ready"
    assert len(kinds(world, "step_unknown", mid)) == 1 and len(kinds(world, "step_resolved", mid)) == 1
    v2 = Verifier(raw="not a dict", lookup=lambda key: {"status": "done", "output": {"r": 1}})
    r, step, mid = _intent(world, v2)
    r._finish_ok(step, {})
    assert srow(world, step.id)["state"] == "done"


def test_finish_ok_first_rechecks_the_fence(world):
    v = Verifier({"ok": True, "checked": "x"})
    r, step, mid = _intent(world, v)
    r.conn.execute("UPDATE mission_steps SET fence=fence+1")
    with pytest.raises(runner.Fenced):
        r._finish_ok(step, {})
    assert v.seen == []
    v2 = Verifier({"ok": True, "checked": "x"})
    r2, step2, mid2 = _intent(world, v2)
    r2.conn.execute("UPDATE mission_steps SET state='unknown' WHERE id=?", (step2.id,))
    r2._finish_ok(step2, {})  # an unknown step may still be finished
    assert srow(world, step2.id)["state"] == "done"


# ================================================================ _to_unknown, _resolve, _verify_after_lookup


def test_to_unknown_marks_the_step_and_says_so(world):
    r, step, mid = _intent(world)
    r._to_unknown(step)
    assert srow(world, step.id)["state"] == "unknown"
    assert json.loads(kinds(world, "step_unknown", mid)[0]["payload"])["step_id"] == step.id
    r._to_unknown(step)  # unknown stays unknown
    assert srow(world, step.id)["state"] == "unknown"
    r.conn.execute("UPDATE mission_steps SET state='claimed'")
    with pytest.raises(runner.Fenced):
        r._to_unknown(step)


def test_resolve_a_done_lookup_commits_what_the_service_said(world):
    looker = Verifier(lookup=lambda key: {"status": "done", "output": {"r": key[:3]}, "evidence": {"p": 1}})
    r, step, mid = _intent(world, looker)
    r._resolve(step)
    row = srow(world, step.id)
    assert row["state"] == "done" and json.loads(row["output"]) == {"r": step.idem_key[:3]}
    assert json.loads(row["verification"]) == {"ok": True, "checked": "lookup by idempotency key",
                                               "evidence": {"p": 1}, "at": json.loads(row["verification"])["at"]}
    assert json.loads(kinds(world, "step_resolved", mid)[0]["payload"])["lookup"] == "done"
    assert len(kinds(world, "step_done", mid)) == 1


def test_resolve_a_done_lookup_with_a_plain_or_missing_output(world):
    for output, want in (("plain", {"value": "plain"}), (None, {"value": None}), ([1], {"value": [1]}),
                         ({"a": float("nan")}, {"a": "nan"})):
        looker = Verifier(lookup=lambda key, o=output: {"status": "done", "output": o})
        r, step, mid = _intent(world, looker)
        r._resolve(step)
        row = srow(world, step.id)
        assert json.loads(row["output"]) == want
        assert json.loads(row["verification"])["evidence"] == {}


def test_resolve_an_absent_lookup_puts_the_step_back(world):
    r, step, mid = _intent(world, Verifier(lookup=lambda key: {"status": "absent"}))
    r._resolve(step)
    row = srow(world, step.id)
    assert (row["state"], row["lease_owner"], row["lease_until_ms"]) == ("ready", None, 0)
    assert json.loads(kinds(world, "step_resolved", mid)[0]["payload"])["lookup"] == "absent"
    assert kinds(world, "step_done", mid) == []


def test_resolve_a_lookup_that_cannot_tell_pauses_the_step_and_the_mission(world):
    r, step, mid = _intent(world, Verifier(lookup=lambda key: {"status": "cannot_tell"}))
    r._resolve(step)
    row = srow(world, step.id)
    assert (row["state"], row["lease_owner"]) == ("paused", None)
    assert json.loads(kinds(world, "step_resolved", mid)[0]["payload"])["lookup"] == "cannot_tell"
    assert json.loads(kinds(world, "step_paused", mid)[0]["payload"])["reason"] == \
        "outcome unknown and cannot be looked up"
    m = world.q("SELECT * FROM missions WHERE id=?", mid)[0]
    assert (m["state"], m["pause_code"]) == ("paused", "owner_needed")
    assert m["pause_reason"] == "step 0 (svc) may have happened and cannot be checked"
    r2, step2, mid2 = _intent(world)  # no lookup at all
    r2.conn.execute("UPDATE missions SET state='paused', pause_code='other' WHERE id=?", (mid2,))
    r2._resolve(step2)
    assert srow(world, step2.id)["state"] == "paused"
    assert world.q("SELECT pause_code FROM missions WHERE id=?", mid2)[0][0] == "other"  # already paused: left


def test_resolve_points_at_after_lookup_once_the_lookup_is_answered(world, monkeypatch):
    order = []
    r, step, mid = _intent(world, Verifier(lookup=lambda key: order.append("lookup") or {"status": "absent"}))
    monkeypatch.setattr(r, "_point", lambda name, s: order.append(name))
    r._resolve(step)
    assert order == ["lookup", "after_lookup"]


# ---- contracted resolves


def _contracted(world, monkeypatch, status, verify=None, steps=None):
    reg = FakeReg()
    reg.add("svc")
    reg.contracts["svc"] = _entry(None, None, "svc", verify)
    mid = world.mission(steps or [{"capability": "svc", "input": {"n": 1}}])
    r = world.open(reg)
    step = r._claim()
    r._guard(step, "state='intent'", ("claimed",))
    asked = []

    async def fake_lookup(registry, name, key):
        asked.append((registry, name, key))
        return status

    monkeypatch.setattr(capabilities, "lookup", fake_lookup)
    return r, step, mid, asked


def test_resolve_contracted_done_with_a_verify_that_sees_the_state(world, monkeypatch):
    seen = []

    def verify(args, before, res):
        seen.append((args, before, res.success, res.output, res.tool_name))
        return l3.Verification(ok=True, checked="the service has it", evidence={"seen": 1}, at="T")

    r, step, mid, asked = _contracted(world, monkeypatch, l3.LookupResult.DONE, verify)
    r._resolve(step)
    assert asked == [(r.registry, "svc", step.idem_key)] and r._loop is not None
    assert seen == [({"n": 1}, None, True, "", "svc")]
    row = srow(world, step.id)
    assert row["state"] == "done"
    assert json.loads(row["output"]) == {"lookup": "done", "evidence": {"seen": 1}}
    assert json.loads(row["verification"])["checked"] == "the service has it"
    assert json.loads(kinds(world, "step_resolved", mid)[0]["payload"])["lookup"] == "done"


def test_resolve_contracted_done_without_a_usable_proof_keeps_the_lookups_word(world, monkeypatch):
    for verify in (None, lambda a, b, c: {"ok": False, "checked": "not there"},
                   lambda a, b, c: (_ for _ in ()).throw(RuntimeError("cannot verify"))):
        r, step, mid, asked = _contracted(world, monkeypatch, l3.LookupResult.DONE, verify)
        r._resolve(step)
        row = srow(world, step.id)
        assert row["state"] == "done" and json.loads(row["output"]) == {"lookup": "done"}
        ver = json.loads(row["verification"])
        assert ver["checked"] == "lookup by idempotency key" and ver["evidence"] == {"lookup": "done"}


def test_resolve_contracted_absent_and_cannot_tell_never_verify(world, monkeypatch):
    called = []
    verify = lambda a, b, c: called.append(1) or l3.Verification(ok=True, checked="x")
    r, step, mid, asked = _contracted(world, monkeypatch, l3.LookupResult.ABSENT, verify)
    r._resolve(step)
    assert srow(world, step.id)["state"] == "ready" and called == []
    r, step, mid, asked = _contracted(world, monkeypatch, l3.LookupResult.CANNOT_TELL, verify)
    r._resolve(step)
    assert srow(world, step.id)["state"] == "paused" and called == []


def test_resolve_contracted_done_first_rechecks_the_fence(world, monkeypatch):
    called = []
    verify = lambda a, b, c: called.append(1) or l3.Verification(ok=True, checked="x")
    r, step, mid, asked = _contracted(world, monkeypatch, l3.LookupResult.DONE, verify)
    r.conn.execute("UPDATE mission_steps SET fence=fence+1")
    with pytest.raises(runner.Fenced):
        r._resolve(step)
    assert called == []


def test_a_done_lookup_of_a_plain_tool_is_not_sent_to_a_contract_verify(world):
    r, step, mid = _intent(world, Verifier(lookup=lambda key: {"status": "done", "output": {"x": 1}}))
    r.registry.contracts = {}
    r._resolve(step)
    assert srow(world, step.id)["state"] == "done"


def test_verify_after_lookup(world):
    r, step, mid = _intent(world)
    assert r._verify_after_lookup(step) is None  # no entry
    r.registry.contracts["svc"] = _entry(None, None, "svc", None)
    assert r._verify_after_lookup(step) is None  # no verify
    good = l3.Verification(ok=True, checked="fine", evidence={"a": 1}, at="T")
    args = []

    def verify(a, b, c):
        args.append((a, b, c.success, c.tool_name))
        return good

    r.registry.contracts["svc"] = _entry(None, None, "svc", verify)
    got = r._verify_after_lookup(step)
    assert got == good and args == [({"n": 1}, None, True, "svc")]
    assert args[0][0] is not step.input  # a copy
    r.registry.contracts["svc"] = _entry(None, None, "svc", lambda a, b, c: l3.Verification(ok=False, checked="no"))
    assert r._verify_after_lookup(step) is None
    r.registry.contracts["svc"] = _entry(None, None, "svc", lambda a, b, c: {"ok": True, "checked": "dict form"})
    assert r._verify_after_lookup(step).checked == "dict form"
    r.registry.contracts["svc"] = _entry(None, None, "svc", lambda a, b, c: "junk")
    assert r._verify_after_lookup(step) is None

    async def averify(a, b, c):
        return good

    r.registry.contracts["svc"] = _entry(None, None, "svc", averify)
    r._loop = asyncio.new_event_loop()
    assert r._verify_after_lookup(step) == good
    r._loop.close()


# ================================================================ _commit_done and _fail


def test_commit_done_writes_result_verification_and_events_together(world, monkeypatch):
    r, step, mid = _intent(world)
    points = []
    monkeypatch.setattr(r, "_point", lambda name, s: points.append((name, r.conn.in_transaction)))
    r._commit_done(step, {"o": 1}, VER, ("intent",))
    row = srow(world, step.id)
    assert (row["state"], row["lease_owner"], row["lease_until_ms"], row["error"]) == ("done", None, 0, None)
    assert json.loads(row["output"]) == {"o": 1} and row["finished_at"]
    assert json.loads(row["verification"]) == {"ok": True, "checked": "c", "evidence": {"e": 1}, "at": "T"}
    done = json.loads(kinds(world, "step_done", mid)[0]["payload"])
    assert done["verification"] == {"ok": True, "checked": "c", "evidence": {"e": 1}, "at": "T"}
    assert kinds(world, "step_resolved", mid) == []
    assert points == [("in_result_tx", True), ("after_result", False)]
    with pytest.raises(runner.Fenced):
        r._commit_done(step, {}, VER, ("intent",))  # it is done now


def test_commit_done_records_how_it_was_resolved_and_finishes_the_plan_node(world):
    r, step, mid = _intent(world)
    r._commit_done(step, {}, VER, ("intent",), resolved="done")
    assert json.loads(kinds(world, "step_resolved", mid)[0]["payload"])["lookup"] == "done"
    mid2 = world.mission([{"tool": "svc", "name": "a", "input": {}}])
    step2 = r._claim()
    assert step2.node_id
    r._commit_done(step2, {}, VER, ("claimed",))
    node = world.q("SELECT * FROM plan_nodes WHERE goal_id=?", step2.node_id)[0]
    assert node["state"] == "done" and node["updated_at"]
    assert mid2


def test_commit_done_only_from_the_states_named(world):
    r, step, mid = _intent(world)
    with pytest.raises(runner.Fenced):
        r._commit_done(step, {}, VER, ("claimed",))
    assert srow(world, step.id)["state"] == "intent"


def test_fail_makes_one_dead_letter_and_says_so_twice(world):
    r, step, mid = _intent(world)
    with tx(r.conn):
        events.append(r.conn, "step_intent", {"step_id": step.id}, "t", mid)
        events.append(r.conn, "step_intent", {"step_id": step.id}, "t", mid)
    r._fail(step, ("intent",), "some_code", "the reason")
    row = srow(world, step.id)
    assert (row["state"], row["attempt"], row["lease_owner"], row["lease_until_ms"]) == ("failed", 1, None, 0)
    assert json.loads(row["error"]) == {"kind": "some_code", "message": "the reason"} and row["finished_at"]
    dead = world.q("SELECT * FROM dead_letters")[0]
    assert (dead["mission_id"], dead["step_id"], dead["capability"], dead["reason_code"], dead["reason"],
            dead["attempts"]) == (mid, step.id, "svc", "some_code", "the reason", 2)
    assert json.loads(dead["last_error"]) == {"kind": "some_code", "message": "the reason"}
    failed = json.loads(kinds(world, "step_failed", mid)[0]["payload"])
    assert failed["reason_code"] == "some_code" and failed["reason"] == "the reason" and failed["attempt"] == 2
    letter = json.loads(kinds(world, "dead_letter", mid)[0]["payload"])
    assert letter["reason_code"] == "some_code" and letter["step_id"] == step.id


def test_fail_undoes_the_attempt_only_when_asked_and_fails_the_plan_node(world):
    r, step, mid = _intent(world)
    r._fail(step, ("intent",), "c", "r", undo_attempt=True)
    assert srow(world, step.id)["attempt"] == 0
    mid2 = world.mission([{"tool": "svc", "name": "a", "input": {}}])
    step2 = r._claim()
    r._fail(step2, ("claimed",), "c", "r")
    assert srow(world, step2.id)["attempt"] == 1
    assert world.q("SELECT state FROM plan_nodes WHERE goal_id=?", step2.node_id)[0][0] == "failed"
    assert mid2


def test_fail_again_updates_the_same_dead_letter(world):
    r, step, mid = _intent(world)
    r._fail(step, ("intent",), "first", "one")
    r.conn.execute("UPDATE mission_steps SET state='intent', lease_until_ms=?, error=NULL, finished_at=NULL "
                   "WHERE id=?", (l3.wall_ms() + 60000, step.id))
    r._fail(step, ("intent",), "second", "two")
    dead = world.q("SELECT * FROM dead_letters")
    assert len(dead) == 1 and (dead[0]["reason_code"], dead[0]["reason"]) == ("second", "two")
    assert len(kinds(world, "dead_letter", mid)) == 2


# ================================================================ _quarantine


def test_quarantine_parks_the_step_and_pauses_the_mission(world):
    r, step, mid = _intent(world)
    r._quarantine(step, ValueError("odd"))
    row = srow(world, step.id)
    assert (row["state"], row["lease_owner"], row["lease_until_ms"]) == ("paused", None, 0)
    reason = "the runner hit ValueError while handling step 0; the step is paused"
    assert json.loads(kinds(world, "step_paused", mid)[0]["payload"])["reason"] == reason
    m = world.q("SELECT * FROM missions WHERE id=?", mid)[0]
    assert (m["state"], m["pause_code"], m["pause_reason"]) == ("paused", "other", reason)


def test_quarantine_leaves_an_already_stopped_mission_alone(world):
    r, step, mid = _intent(world)
    r.conn.execute("UPDATE missions SET state='paused', pause_code='owner_needed', pause_reason='first' WHERE id=?",
                   (mid,))
    r._quarantine(step, RuntimeError("x"))
    m = world.q("SELECT * FROM missions WHERE id=?", mid)[0]
    assert (m["pause_code"], m["pause_reason"]) == ("owner_needed", "first")
    assert srow(world, step.id)["state"] == "paused"


def test_quarantine_throws_away_a_half_written_transaction(world):
    r, step, mid = _intent(world)
    r.conn.execute("BEGIN IMMEDIATE")
    r.conn.execute("UPDATE mission_steps SET input='{\"half\": \"written\"}'")
    r._quarantine(step, RuntimeError("mid-transaction"))
    assert not r.conn.in_transaction
    assert json.loads(srow(world, step.id)["input"]) == {"n": 1}
    assert srow(world, step.id)["state"] == "paused"


def test_quarantine_of_a_fenced_step_is_refused(world):
    r, step, mid = _intent(world)
    r.conn.execute("UPDATE mission_steps SET fence=fence+1")
    with pytest.raises(runner.Fenced):
        r._quarantine(step, RuntimeError("x"))
    assert dataclasses.is_dataclass(step)
