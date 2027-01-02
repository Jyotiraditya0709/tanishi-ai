"""F14 rule 3: fast tests of tanishi.capabilities.core, part 1: contract rules, registration, the registered handler,
the daemon-thread runner, mission scope, lookup and swap. No real process, no network, no sleeps."""
import asyncio
import contextvars
import dataclasses
import sqlite3
import threading

import pytest

from tanishi.capabilities import core
from tanishi.core_state import db, events, l3
from tanishi.tools import registry as reg
from tanishi.tools.registry import ToolDefinition, ToolFailure, ToolRegistry

P, I = l3.Permission, l3.Idempotency


def _contract(name="r3c", **kw):
    base = {
        "name": name, "version": 1, "tool_name": name, "adapter": "fake", "description": "probe",
        "args_schema": {"type": "object", "properties": {"n": {"type": "integer"}}, "required": [],
                        "additionalProperties": False},
        "timeout_s": 2, "permission": P.ALONE, "cost": l3.CostEstimate(), "retry": l3.RetryPolicy(),
        "idempotency": I.PURE, "has_lookup": False, "verify": "the probe", "migrated": l3.MigrationStatus.CONTRACT,
        "updated_at": l3.now_iso(), "personal": False}
    base.update(kw)
    return l3.CapabilityContract(**base)


def _verify(args, before, result):
    return l3.Verification(ok=True, checked="probe", evidence={})


def _register(r, name="r3c", adapter=None, **kw):
    c = kw.pop("contract", None) or _contract(name)
    return core.register_capability(r, c, adapter or (lambda **a: "done"), verify=kw.pop("verify", _verify),
                                    persist=kw.pop("persist", False), **kw)


# ---------------------------------------------------------------- the contract rules


@pytest.mark.parametrize("kw,msg", [
    ({"name": ""}, "needs a name and a tool_name"),
    ({"tool_name": ""}, "needs a name and a tool_name"),
    ({"migrated": l3.MigrationStatus.NOT_MIGRATED}, "takes a migrated contract"),
    ({"timeout_s": 0}, "timeout_s must be above 0"),
    ({"timeout_s": -1}, "timeout_s must be above 0"),
    ({"timeout_s": 3600.5}, "timeout_s must be above 0"),
    ({"retry": l3.RetryPolicy(max_attempts=0)}, "max_attempts must be an int from 1 to 10"),
    ({"retry": l3.RetryPolicy(max_attempts=11)}, "max_attempts must be an int from 1 to 10"),
    ({"retry": l3.RetryPolicy(max_attempts=2.5)}, "max_attempts must be an int from 1 to 10"),
    ({"retry": l3.RetryPolicy(retry_on=("nope",))}, "unknown failure kinds: \\['nope'\\]"),
    ({"idempotency": I.NONE, "retry": l3.RetryPolicy(max_attempts=2, retry_on=("timeout",))}, "must not retry a timeout"),
    ({"idempotency": I.KEYED, "retry": l3.RetryPolicy(max_attempts=2, retry_on=("timeout",))}, "must not retry a timeout"),
    ({"idempotency": I.LOOKUP, "has_lookup": False}, "needs has_lookup"),
    ({"args_schema": {"type": "string"}}, "args_schema must be a JSON Schema object"),
    ({"args_schema": {}}, "args_schema must be a JSON Schema object"),
    ({"args_schema": ["object"]}, "args_schema must be a JSON Schema object"),
    ({"verify": ""}, "says what its verify step inspects"),
])
def test_a_contract_that_breaks_a_rule_is_refused(kw, msg):
    with pytest.raises(ValueError, match=msg):
        core._check_contract(_contract(**kw))
    with pytest.raises(ValueError, match=msg):
        _register(ToolRegistry(), contract=_contract(**kw))


@pytest.mark.parametrize("kw", [
    {"timeout_s": 0.001}, {"timeout_s": 1}, {"timeout_s": 3600},
    {"retry": l3.RetryPolicy(max_attempts=1)}, {"retry": l3.RetryPolicy(max_attempts=10)},
    {"retry": l3.RetryPolicy(max_attempts=2, retry_on=("timeout", "bad_status", "other"))},
    {"idempotency": I.NONE, "retry": l3.RetryPolicy(max_attempts=2, retry_on=("bad_status",))},
    {"idempotency": I.LOOKUP, "has_lookup": True}, {"idempotency": I.KEYED}, {"permission": P.REFUSED},
])
def test_a_contract_on_the_edge_of_the_rules_is_accepted(kw):
    core._check_contract(_contract(**kw))


def test_register_refuses_a_non_callable_adapter_or_verify():
    with pytest.raises(ValueError, match="adapter and verify must be callable"):
        core.register_capability(ToolRegistry(), _contract(), "nope", verify=_verify, persist=False)
    with pytest.raises(ValueError, match="adapter and verify must be callable"):
        core.register_capability(ToolRegistry(), _contract(), lambda: 1, verify=None, persist=False)


# ---------------------------------------------------------------- registration


def test_register_a_new_capability_sets_up_the_tool_and_entry():
    r = ToolRegistry()
    c = _register(r, "r3_new")
    assert c.name == "r3_new"
    td = r.tools["r3_new"]
    assert (td.name, td.description, td.input_schema) == ("r3_new", "probe", c.args_schema)
    assert td.requires_approval is False and td.category == "capability" and td.risk_level == "low"
    assert td.timeout_override == 0
    e = r.contracts["r3_new"]
    assert e.contract == c and e.adapter_name == "fake" and e.observe is None and e.lookup is None
    assert e.legacy_timeout == 2
    assert core.contract_for("r3_new") == c and core.contract_for("nothing-like-this") is None


def test_register_keeps_the_given_adapter_name_and_steps():
    r = ToolRegistry()
    obs, look = (lambda a: 1), (lambda k: "done")
    core.register_capability(r, _contract("r3_named"), lambda **a: 1, observe=obs, verify=_verify, lookup=look,
                             adapter_name="mine", persist=False)
    e = r.contracts["r3_named"]
    assert e.adapter_name == "mine" and e.observe is obs and e.lookup is look and e.verify is _verify


@pytest.mark.parametrize("perm,gated", [(P.GATED, True), (P.OWNER_SENDS, True), (P.ALONE, False), (P.SANDBOX, False),
                                        (P.BUDGET, False), (P.REFUSED, False)])
def test_a_gated_permission_needs_approval_and_is_medium_risk(perm, gated):
    r = ToolRegistry()
    _register(r, "r3_perm", contract=_contract("r3_perm", permission=perm))
    td = r.tools["r3_perm"]
    assert td.requires_approval is gated and td.risk_level == ("medium" if gated else "low")
    assert td.category == "capability"


def test_a_contract_over_a_plain_tool_keeps_its_approval_category_risk_and_timeout():
    r = ToolRegistry()
    r.register(ToolDefinition(name="r3_old", description="old", input_schema={"type": "object"}, handler=lambda: 1,
                              requires_approval=True, category="filesystem", risk_level="high", timeout_override=7))
    _register(r, "r3_old")
    td = r.tools["r3_old"]
    assert td.requires_approval is True and td.category == "filesystem" and td.risk_level == "high"
    assert r.contracts["r3_old"].legacy_timeout == 7 and td.timeout_override == 0
    r2 = ToolRegistry()
    r2.register(ToolDefinition(name="r3_old2", description="old", input_schema={"type": "object"}, handler=lambda: 1,
                               timeout_override=0))
    _register(r2, "r3_old2")
    assert r2.contracts["r3_old2"].legacy_timeout is None
    r3 = ToolRegistry()
    r3.register(ToolDefinition(name="r3_old3", description="old", input_schema={"type": "object"}, handler=lambda: 1))
    _register(r3, "r3_old3")
    assert r3.contracts["r3_old3"].legacy_timeout == reg.tool_cfg.DEFAULT_TOOL_TIMEOUT


def test_registering_a_contract_again_is_not_a_legacy_tool():
    r = ToolRegistry()
    _register(r, "r3_twice", contract=_contract("r3_twice", permission=P.ALONE, timeout_s=2))
    _register(r, "r3_twice", contract=_contract("r3_twice", permission=P.GATED, timeout_s=5))
    td = r.tools["r3_twice"]
    assert td.requires_approval is True and td.risk_level == "medium" and td.category == "capability"
    assert r.contracts["r3_twice"].legacy_timeout == 5


def test_register_persists_and_returns_the_stored_contract():
    r = ToolRegistry()
    first = _register(r, "r3_db", persist=True)
    assert first.version == 1
    second = _register(r, "r3_db", contract=_contract("r3_db", description="second"), persist=True)
    assert second.version == 2 and r.contracts["r3_db"].contract.version == 2
    assert core.contract_for("r3_db").version == 2
    c = sqlite3.connect(db.resolve_path())
    assert c.execute("SELECT COUNT(*) FROM capability_contracts WHERE name='r3_db'").fetchone() == (2,)
    c.close()
    _register(ToolRegistry(), "r3_nodb", persist=False)
    c = sqlite3.connect(db.resolve_path())
    assert c.execute("SELECT COUNT(*) FROM capability_contracts WHERE name='r3_nodb'").fetchone() == (0,)
    c.close()


def test_a_capability_is_found_by_tool_name_or_contract_name():
    r = ToolRegistry()
    _register(r, "r3_tool", contract=_contract("r3_cname", tool_name="r3_tool"))
    by_tool, by_name = core._entry(r, "r3_tool"), core._entry(r, "r3_cname")
    assert by_tool is by_name is r.contracts["r3_tool"]
    assert core._entry(r, "r3_zzz") is None
    assert core._entry(ToolRegistry(), "r3_tool") is None
    assert core.contract_for("r3_cname") is core.contract_for("r3_tool")


# ---------------------------------------------------------------- the registered handler, directly


def _go(coro):
    return asyncio.run(coro)


def _handler(adapter, name="r3_h", **kw):
    r = ToolRegistry()
    _register(r, name, adapter=adapter, **kw)
    return r, r.tools[name].handler


def test_handler_outside_a_call_runs_the_adapter_as_before():
    r, h = _handler(lambda n=0: f"sync {n}")
    assert _go(h(n=3)) == "sync 3"

    async def a(n=0):
        return f"async {n}"

    r, h = _handler(a, "r3_h2")
    assert _go(h(n=4)) == "async 4"


def test_handler_outside_a_call_inside_a_mission_is_refused():
    ran = []
    r, h = _handler(lambda: ran.append(1))

    async def go():
        with core.mission_scope("r3-m"):
            return await h()

    out = _go(go())
    assert isinstance(out, ToolFailure) and not ran
    assert str(out) == "Inside a mission this tool runs only through its capability contract."


def test_handler_outside_a_call_keeps_the_legacy_timeout():
    async def slow():
        await asyncio.sleep(5)

    r = ToolRegistry()
    r.register(ToolDefinition(name="r3_lt", description="d", input_schema={"type": "object"}, handler=lambda: 1,
                              timeout_override=0.02))
    _register(r, "r3_lt", adapter=slow)
    with pytest.raises(TimeoutError):
        _go(r.tools["r3_lt"].handler())
    # no legacy cap: a tool that owned its timing waits as long as the adapter takes
    r2 = ToolRegistry()
    r2.register(ToolDefinition(name="r3_nt", description="d", input_schema={"type": "object"}, handler=lambda: 1,
                               timeout_override=0))

    async def quick():
        await asyncio.sleep(0.05)
        return "late but fine"

    _register(r2, "r3_nt", adapter=quick)
    assert _go(r2.tools["r3_nt"].handler()) == "late but fine"


def test_handler_with_a_context_for_another_tool_is_treated_as_no_context():
    ran = []
    r, h = _handler(lambda: ran.append(1) or "plain")

    async def go():
        core._in_call.set(core._CallCtx("someone_else", 1.0))
        out = await h()
        return out, core._in_call.get()

    out, left = _go(go())
    assert out == "plain" and ran == [1] and left is None


def test_handler_takes_the_context_and_clears_it():
    seen = []
    r, h = _handler(lambda: seen.append(core._in_call.get()) or "x")

    async def go():
        ctx = core._CallCtx("r3_h", 1.0)
        core._in_call.set(ctx)
        out = await h()
        return out, ctx, core._in_call.get()

    out, ctx, left = _go(go())
    assert out == "x" and ctx.acted is True and left is None and seen == [None]
    assert core._CallCtx("t", 1.0).acted is False


def test_handler_observes_before_acting_with_a_copy_of_the_arguments():
    log = []

    def observe(args):
        log.append(("observe", dict(args)))
        args["n"] = 99  # a careless observe must not change what the adapter gets
        return {"seen": 1}

    r, h = _handler(lambda n: log.append(("act", n)) or "done", observe=observe)

    async def go():
        ctx = core._CallCtx("r3_h", 1.0, observe=observe)
        core._in_call.set(ctx)
        return await h(n=5), ctx

    out, ctx = _go(go())
    assert out == "done" and ctx.before == {"seen": 1} and ctx.observe_error is None
    assert log == [("observe", {"n": 5}), ("act", 5)]


def test_handler_observe_may_be_async():
    async def observe(args):
        return {"async": args["n"]}

    r, h = _handler(lambda n: "x")

    async def go():
        ctx = core._CallCtx("r3_h", 1.0, observe=observe)
        core._in_call.set(ctx)
        await h(n=2)
        return ctx

    assert _go(go()).before == {"async": 2}


def test_handler_a_failed_observe_means_the_tool_did_not_run():
    ran = []

    def observe(args):
        raise RuntimeError("cannot look")

    r, h = _handler(lambda n: ran.append(n) or "x")

    async def go():
        ctx = core._CallCtx("r3_h", 1.0, observe=observe)
        core._in_call.set(ctx)
        return await h(n=1), ctx

    out, ctx = _go(go())
    assert isinstance(out, ToolFailure) and str(out) == "observe step failed: the tool did not run"
    assert isinstance(ctx.observe_error, RuntimeError) and ctx.acted is False and not ran


@pytest.mark.parametrize("exc,kind,text", [
    (ValueError("bad"), "invalid_args", "ValueError: bad"),
    (FileNotFoundError("gone"), "not_found", "FileNotFoundError: gone"),
    (PermissionError("no"), "denied", "PermissionError: no"),
    (RuntimeError("x"), "other", "RuntimeError: x"),
    (SystemExit(3), "other", "SystemExit: 3"),
])
def test_handler_turns_an_adapter_exception_into_a_typed_failure(exc, kind, text):
    def boom(n):
        raise exc

    r, h = _handler(boom)

    async def go():
        core._in_call.set(core._CallCtx("r3_h", 1.0))
        return await h(n=1)

    out = _go(go())
    assert isinstance(out, ToolFailure) and str(out) == text and out.kind == kind


def test_handler_timeout_in_a_call_is_a_timeout_failure():
    async def slow(n):
        await asyncio.sleep(5)

    r, h = _handler(slow)

    async def go():
        ctx = core._CallCtx("r3_h", 0.02)
        core._in_call.set(ctx)
        return await h(n=1), ctx

    out, ctx = _go(go())
    assert isinstance(out, ToolFailure) and out.kind == "timeout" and str(out) == "Timeout after 0.02s"
    assert ctx.acted is True


def test_handler_passes_a_tool_failure_through():
    r, h = _handler(lambda n: ToolFailure("no luck", kind="bad_status"))

    async def go():
        core._in_call.set(core._CallCtx("r3_h", 1.0))
        return await h(n=1)

    out = _go(go())
    assert isinstance(out, ToolFailure) and out.kind == "bad_status"


# ---------------------------------------------------------------- the runners


def test_invoke_runs_sync_async_and_awaitable_returns():
    async def a(x):
        return x + 1

    async def go():
        async def later():
            return "later"

        return (await core._invoke(lambda x: x * 2, 4), await core._invoke(a, 4),
                await core._invoke(lambda: later()))

    assert _go(go()) == (8, 5, "later")


def test_run_adapter_sync_and_async_with_and_without_a_timeout():
    async def a(x):
        return ("a", x)

    async def go():
        return (await core._run_adapter(lambda x: ("s", x), {"x": 1}, None), await core._run_adapter(a, {"x": 2}, None),
                await core._run_adapter(lambda x: ("s", x), {"x": 3}, 5), await core._run_adapter(a, {"x": 4}, 5))

    assert _go(go()) == (("s", 1), ("a", 2), ("s", 3), ("a", 4))


def test_run_adapter_times_out_async_and_sync_adapters():
    release = threading.Event()

    async def slow_async():
        await asyncio.sleep(5)

    def slow_sync():
        release.wait(5)

    async def go(fn):
        with pytest.raises((asyncio.TimeoutError, TimeoutError)):
            await core._run_adapter(fn, {}, 0.02)

    _go(go(slow_async))
    _go(go(slow_sync))
    release.set()


def test_daemon_thread_returns_and_raises_and_carries_the_context():
    var = contextvars.ContextVar("r3_var", default="unset")

    def read():
        return var.get(), threading.current_thread().name, threading.current_thread().daemon

    def boom(**k):
        raise KeyError("k")

    async def go():
        var.set("seen")
        got = await asyncio.wait_for(core._in_daemon_thread(read, {}), 2)
        with pytest.raises(KeyError):
            await asyncio.wait_for(core._in_daemon_thread(boom, {}), 2)
        with pytest.raises(SystemExit):
            await asyncio.wait_for(core._in_daemon_thread(lambda: (_ for _ in ()).throw(SystemExit(2)), {}), 2)
        return got

    assert _go(go()) == ("seen", "capability-adapter", True)


def test_daemon_thread_abandoned_adapter_finishing_later_does_no_harm(monkeypatch):
    release = threading.Event()
    done = threading.Event()
    hooked = []
    monkeypatch.setattr(threading, "excepthook", lambda a: hooked.append(a))

    def slow():
        release.wait(5)
        done.set()
        return "late"

    loop = asyncio.new_event_loop()
    problems = []
    loop.set_exception_handler(lambda lp, ctx: problems.append(ctx))
    with pytest.raises((asyncio.TimeoutError, TimeoutError)):
        loop.run_until_complete(asyncio.wait_for(core._in_daemon_thread(slow, {}), 0.02))
    # the future was cancelled by the timeout; the late result must not be set on it
    release.set()
    assert done.wait(5)
    for t in threading.enumerate():
        if t.name == "capability-adapter":
            t.join(5)
    loop.run_until_complete(asyncio.sleep(0.05))
    assert problems == []
    loop.close()
    assert hooked == []


def test_daemon_thread_finishing_after_the_loop_closed_is_silent(monkeypatch):
    release = threading.Event()
    hooked = []
    monkeypatch.setattr(threading, "excepthook", lambda a: hooked.append(a))

    def slow():
        release.wait(5)
        return "late"

    loop = asyncio.new_event_loop()
    with pytest.raises((asyncio.TimeoutError, TimeoutError)):
        loop.run_until_complete(asyncio.wait_for(core._in_daemon_thread(slow, {}), 0.02))
    loop.close()
    release.set()
    for t in threading.enumerate():
        if t.name == "capability-adapter":
            t.join(5)
    assert hooked == []


# ---------------------------------------------------------------- mission scope and before_verify


def test_mission_scope_sets_the_mission_and_the_task():
    with pytest.raises(ValueError):
        with core.mission_scope(""):
            pass
    with pytest.raises(ValueError):
        with core.mission_scope(None):
            pass
    with pytest.raises(ValueError):
        with core.mission_scope(7):
            pass
    assert reg.current_mission() is None
    with core.mission_scope("r3-scope"):
        assert reg.current_mission() == "r3-scope" and events.current_task() == ("r3-scope", "r3-scope")
    assert reg.current_mission() is None and events.current_task() == (None, None)


def test_mission_scope_keeps_an_existing_task():
    with events.task_scope("outer-task", "outer-session"):
        with core.mission_scope("r3-scope2"):
            assert reg.current_mission() == "r3-scope2" and events.current_task() == ("outer-task", "outer-session")
        assert reg.current_mission() is None
    with core.mission_scope("r3-a"):
        with core.mission_scope("r3-b"):
            assert reg.current_mission() == "r3-b"
        assert reg.current_mission() == "r3-a"


def test_mission_scope_restores_after_an_error():
    with pytest.raises(RuntimeError):
        with core.mission_scope("r3-err"):
            raise RuntimeError("x")
    assert reg.current_mission() is None and events.current_task() == (None, None)


def test_before_verify_sets_and_restores_the_hook():
    def hook():
        return None

    assert core._before_verify.get() is None
    with core.before_verify(hook):
        assert core._before_verify.get() is hook
    assert core._before_verify.get() is None
    with pytest.raises(RuntimeError):
        with core.before_verify(hook):
            raise RuntimeError("x")
    assert core._before_verify.get() is None


# ---------------------------------------------------------------- lookup and swap


def _lookup_registry(fn, has_lookup=True, name="r3_lk"):
    r = ToolRegistry()
    idem = I.LOOKUP if has_lookup else I.NONE
    core.register_capability(r, _contract(name, idempotency=idem, has_lookup=has_lookup), lambda **a: 1,
                             verify=_verify, lookup=fn, persist=False)
    return r


def test_lookup_answers_from_the_capability():
    seen = []

    def fn(key):
        seen.append(key)
        return "done"

    async def afn(key):
        return l3.LookupResult.ABSENT

    r = _lookup_registry(fn)
    assert _go(core.lookup(r, "r3_lk", "k1")) == l3.LookupResult.DONE and seen == ["k1"]
    r2 = _lookup_registry(afn, name="r3_lk2")
    assert _go(core.lookup(r2, "r3_lk2", "k")) == l3.LookupResult.ABSENT
    assert _go(core.lookup(_lookup_registry(lambda k: "cannot_tell", name="r3_lk3"), "r3_lk3", "k")) \
        == l3.LookupResult.CANNOT_TELL


def test_lookup_cannot_tell_without_a_lookup_or_an_entry_or_on_trouble():
    r = _lookup_registry(lambda k: "done")
    assert _go(core.lookup(r, "no_such", "k")) == l3.LookupResult.CANNOT_TELL
    assert _go(core.lookup(_lookup_registry(None), "r3_lk", "k")) == l3.LookupResult.CANNOT_TELL
    # a lookup function the contract does not declare is not asked
    r2 = ToolRegistry()
    asked = []
    core.register_capability(r2, _contract("r3_nl"), lambda **a: 1, verify=_verify,
                             lookup=lambda k: asked.append(k) or "done", persist=False)
    assert _go(core.lookup(r2, "r3_nl", "k")) == l3.LookupResult.CANNOT_TELL and not asked

    def boom(k):
        raise RuntimeError("down")

    assert _go(core.lookup(_lookup_registry(boom, name="r3_lb"), "r3_lb", "k")) == l3.LookupResult.CANNOT_TELL
    assert _go(core.lookup(_lookup_registry(lambda k: "maybe", name="r3_lm"), "r3_lm", "k")) \
        == l3.LookupResult.CANNOT_TELL


def test_swap_adapter_replaces_the_adapter_everywhere():
    r = ToolRegistry()
    first = lambda **a: "first"  # noqa: E731
    core.register_capability(r, _contract("r3_swap"), first, verify=_verify, persist=True)
    old = core.swap_adapter(r, "r3_swap", lambda **a: "second", adapter_name="alt")
    assert old is first
    e = r.contracts["r3_swap"]
    assert e.adapter_name == "alt" and e.contract.adapter == "alt" and core.contract_for("r3_swap").adapter == "alt"
    assert e.contract.updated_at != "" and core.contract_for("r3_swap") is e.contract
    assert _go(r.tools["r3_swap"].handler()) == "second"
    c = sqlite3.connect(db.resolve_path())
    assert c.execute("SELECT adapter FROM capability_contracts WHERE name='r3_swap'").fetchone() == ("alt",)
    c.close()
    assert core.swap_adapter(r, "r3_swap", first, adapter_name="fake") is not first


def test_swap_adapter_refuses_the_unknown_and_the_unusable():
    r = ToolRegistry()
    core.register_capability(r, _contract("r3_sw2"), lambda **a: 1, verify=_verify, persist=False)
    with pytest.raises(KeyError, match="r3_nope has no capability contract"):
        core.swap_adapter(r, "r3_nope", lambda: 1, adapter_name="x")
    with pytest.raises(ValueError):
        core.swap_adapter(r, "r3_sw2", "not callable", adapter_name="x")
    with pytest.raises(ValueError):
        core.swap_adapter(r, "r3_sw2", lambda: 1, adapter_name="")
    with pytest.raises(TypeError):
        core.swap_adapter(r, "r3_sw2", lambda: 1, "positional")
    assert r.contracts["r3_sw2"].adapter_name == "fake"


# ---------------------------------------------------------------- small helpers


def test_clip_redacts_and_clips_only_long_strings():
    assert core._clip("x" * 4000) == "x" * 4000
    assert core._clip("x" * 4001) == "x" * 4000 + "...[clipped]"
    assert core._clip("") == ""
    assert core._clip("short") == "short"
    big = list(range(5000))
    assert core._clip(big) == big
    assert core._clip({"a": "y" * 9000}) == {"a": "y" * 9000}
    assert core._clip(None) is None and core._clip(3) == 3
    out = core._clip("key sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789 end")
    assert "sk-ant" not in out and out.endswith(" end")
    assert core._OUTPUT_CLIP == 4000


def test_failed_verification_names_the_error_type_only():
    v = core._failed_verification("why", RuntimeError("secret detail"))
    assert v.ok is False and v.checked == "why" and v.evidence == {"error": "RuntimeError"} and v.at
    v2 = core._failed_verification("plain")
    assert v2.ok is False and v2.evidence == {} and v2.checked == "plain" and v2.at


def test_module_constants():
    assert core.ACTOR == "l3.f14" and core.UNVERIFIED == "unverified"
    ctx = core._CallCtx("t", 3.0)
    assert (ctx.tool_name, ctx.timeout_s, ctx.observe, ctx.before, ctx.observe_error, ctx.acted) == (
        "t", 3.0, None, None, None, False)
    assert core._in_call.get() is None and core._before_verify.get() is None
    assert dataclasses.is_dataclass(core._Entry)
