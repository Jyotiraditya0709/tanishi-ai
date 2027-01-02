"""F12 rule-3 strengthening: the small, direct pieces of tanishi.missions.runner.

Names: tanishi.missions.runner, tanishi.missions, tanishi.missions.safety, tanishi.missions.store.
Fakes for the heartbeat thread and the registry; a temp Core State; no process, no kill, no real sleep.
"""
# ruff: noqa: UP045, F811
import asyncio
import dataclasses
import importlib
import inspect
import os
import signal
import sqlite3
import typing

import pytest
from f12_rule3_kit import FakeBeat, FakeReg, fresh, resolve_all, world  # noqa: F401

from tanishi.core_state import db, l3
from tanishi.missions import budget
from tanishi.tools.registry import ToolFailure

runner = importlib.import_module("tanishi.missions.runner")


@pytest.fixture
def rn(fresh):
    """tanishi.missions.runner, and a second copy of it executed inside the test (so its def lines, defaults and
    constants run here): the test runs once against the imported module and once against the copy."""
    return fresh(runner)


# ================================================================ names, defaults, annotations


def test_constants(rn):
    assert (rn.EXIT_OK, rn.EXIT_UNSAFE_SQLITE, rn.EXIT_LOCKED, rn.EXIT_FENCED) == (0, 3, 4, 75)
    assert rn.DEFAULT_LEASE_MS == 5000 and rn.MAX_LEASE_WAIT_S == 12.0 and rn.DEFAULT_MAX_ACTS == 3
    assert rn.CLEAN_FAILURES == ("invalid_args", "not_found", "denied")
    assert rn.POINTS == ("after_claim", "after_intent", "after_recheck", "after_act", "in_result_tx",
                             "after_result", "after_lookup")
    assert rn.MAX_TEXT == 20_000
    assert rn.l3_actor() == "tanishi"
    assert rn.Runner._COLS == ("id, mission_id, seq, node_id, capability, input, idem_key, fence, attempt, brain, "
                                   "model, personal")


def test_every_annotation_resolves_and_the_unions_are_unions(rn):
    resolve_all(rn)
    h = typing.get_type_hints(rn.Runner.__init__)
    assert h["adapters"] == typing.Optional[dict[str, typing.Any]]
    assert h["lease_ms"] == typing.Optional[int] and h["pause_at"] == typing.Optional[str]
    assert h["max_wall_s"] == typing.Optional[float] and h["db_path"] == typing.Optional[str]
    assert typing.get_type_hints(rn.Runner._claim)["return"] == typing.Optional[rn.Step]
    assert typing.get_type_hints(rn.Runner._parse_pause)["text"] == typing.Optional[str]
    assert typing.get_type_hints(rn.Runner._mission_state)["report"] == typing.Optional[l3.MissionReport]
    assert typing.get_type_hints(rn.Runner._mission_state)["pause_code"] == typing.Optional[str]
    assert typing.get_type_hints(rn.Runner._mission_state)["reason"] == typing.Optional[str]
    assert typing.get_type_hints(rn.Runner._finish_ok)["verified"] == typing.Optional[l3.Verification]
    assert typing.get_type_hints(rn.Runner._verify_after_lookup)["return"] == typing.Optional[l3.Verification]
    assert typing.get_type_hints(rn.Runner._commit_done)["resolved"] == typing.Optional[str]
    assert typing.get_type_hints(rn.current_call)["return"] == typing.Optional[rn.Call]
    assert typing.get_type_hints(rn.run_until_idle)["adapters"] == typing.Optional[dict[str, typing.Any]]
    assert typing.get_type_hints(rn.run_until_idle)["db_path"] == typing.Optional[str]
    assert typing.get_type_hints(rn.Step)["node_id"] == typing.Optional[str]
    ret = typing.get_type_hints(rn.Runner._reserve)["return"]
    assert type(None) in typing.get_args(ret) and dict in typing.get_args(ret) or dict[str, int] in typing.get_args(ret)
    ctx = typing.get_type_hints(rn)["_CURRENT"]
    assert type(None) in typing.get_args(typing.get_args(ctx)[0])


def _kinds(fn):
    return {n: p.kind for n, p in inspect.signature(fn).parameters.items()}


def test_signatures_keep_their_keyword_only_markers_and_defaults(rn):
    K, P = inspect.Parameter.KEYWORD_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD
    init = inspect.signature(rn.Runner.__init__).parameters
    assert init["registry"].kind is P
    assert all(init[n].kind is K for n in ("adapters", "lease_ms", "pause_at", "max_wall_s", "max_acts", "until_idle",
                                           "db_path", "require_contract"))
    assert (init["adapters"].default, init["lease_ms"].default, init["pause_at"].default, init["max_wall_s"].default,
            init["max_acts"].default, init["until_idle"].default, init["db_path"].default,
            init["require_contract"].default) == (None, None, None, None, 3, True, None, False)
    ms = inspect.signature(rn.Runner._mission_state).parameters
    assert [ms[n].kind for n in ("mission_id", "frm", "to")] == [P, P, P]
    assert all(ms[n].kind is K for n in ("pause_code", "reason", "started", "report"))
    assert (ms["pause_code"].default, ms["reason"].default, ms["started"].default, ms["report"].default) == (
        None, None, False, None)
    fail = inspect.signature(rn.Runner._fail).parameters
    assert fail["reason"].kind is P and fail["undo_attempt"].kind is K and fail["undo_attempt"].default is False
    ch = inspect.signature(rn.Runner._close_hold).parameters
    assert ch["took_s"].default == 0.0 and type(ch["took_s"].default) is float
    cd = inspect.signature(rn.Runner._commit_done).parameters
    assert cd["resolved"].default is None
    fo = inspect.signature(rn.Runner._finish_ok).parameters
    assert fo["verified"].default is None
    sj = inspect.signature(rn.safe_json).parameters
    assert sj["depth"].default == 0 and type(sj["depth"].default) is int
    rui = inspect.signature(rn.run_until_idle).parameters
    assert rui["registry"].kind is P
    assert all(rui[n].kind is K for n in ("max_wall_s", "adapters", "db_path", "require_contract"))
    assert (rui["max_wall_s"].default, rui["adapters"].default, rui["db_path"].default,
            rui["require_contract"].default) == (120.0, None, None, False)
    assert isinstance(inspect.getattr_static(rn.Runner, "_parse_pause"), staticmethod)
    assert isinstance(inspect.getattr_static(rn.Runner, "_movable"), staticmethod)


def test_the_small_records(rn):
    step = rn.Step(id=1, mission_id="m", seq=0, node_id=None, capability="c", input={}, idem_key="k", fence=2,
                       attempt=3, brain=None)
    assert dataclasses.is_dataclass(rn.Step) and dataclasses.is_dataclass(rn.Call)
    assert step.model is None and step.personal is True
    assert step.policy.approved is False and step.policy is not rn.Step(
        id=2, mission_id="m", seq=0, node_id=None, capability="c", input={}, idem_key="k", fence=0, attempt=0,
        brain=None).policy
    call = rn.Call(idem_key="k")
    assert (call.idem_key, call.raised, call.not_sent) == ("k", None, False)
    err = rn.Fenced(step)
    assert str(err) == "step 1 fenced at fence 2" and err.step is step and isinstance(err, Exception)
    assert issubclass(rn.RunnerLocked, RuntimeError)
    assert rn.current_call() is None
    token = rn._CURRENT.set(call)
    try:
        assert rn.current_call() is call
    finally:
        rn._CURRENT.reset(token)


# ================================================================ adapter_tool, _noting_raises, lookup_dict


class Sync:
    def __init__(self, result=None, exc=None):
        self.result, self.exc, self.seen = result, exc, []

    def act(self, tool_input, idem_key):
        self.seen.append((tool_input, idem_key))
        if self.exc:
            raise self.exc
        return self.result


class Aio(Sync):
    async def act(self, tool_input, idem_key):
        return Sync.act(self, tool_input, idem_key)


def _call_handler(tool, call, **kw):
    token = runner._CURRENT.set(call)
    try:
        return asyncio.run(tool.handler(**kw))
    finally:
        runner._CURRENT.reset(token)


def test_adapter_tool_shape():
    tool = runner.adapter_tool("svc.do", Sync(), "my words")
    assert (tool.name, tool.description, tool.input_schema, tool.timeout_override) == (
        "svc.do", "my words", {"type": "object"}, 0)
    assert inspect.iscoroutinefunction(tool.handler)
    assert runner.adapter_tool("svc.do", Sync()).description == "mission capability svc.do"
    assert runner.adapter_tool("svc.do", Sync(), "").description == "mission capability svc.do"


def test_adapter_tool_runs_only_inside_a_step():
    tool = runner.adapter_tool("svc.do", Sync(result="x"))
    out = asyncio.run(tool.handler(a=1))
    assert isinstance(out, ToolFailure) and str(out) == "svc.do runs only inside a mission step"
    assert out.kind == "invalid_args"


def test_adapter_tool_passes_input_and_key_and_awaits_async_adapters():
    sync, aio = Sync(result={"r": 1}), Aio(result={"r": 2})
    call = runner.Call(idem_key="K1")
    assert _call_handler(runner.adapter_tool("a", sync), call, n=5) == {"r": 1}
    assert _call_handler(runner.adapter_tool("a", aio), call, n=6) == {"r": 2}
    assert sync.seen == [({"n": 5}, "K1")] and aio.seen == [({"n": 6}, "K1")]
    assert call.raised is None and call.not_sent is False


def test_adapter_tool_a_refused_connection_is_proven_not_sent():
    exc = ConnectionRefusedError("nobody home")
    call = runner.Call(idem_key="K")
    out = _call_handler(runner.adapter_tool("a", Sync(exc=exc)), call)
    assert isinstance(out, ToolFailure) and str(out) == "ConnectionRefusedError: connection refused"
    assert out.kind is None and call.raised is exc and call.not_sent is True


def test_adapter_tool_any_other_exception_is_an_unknown_outcome_with_a_clipped_message():
    exc = ConnectionResetError("r" * 300)
    call = runner.Call(idem_key="K")
    out = _call_handler(runner.adapter_tool("a", Sync(exc=exc)), call)
    assert str(out) == "ConnectionResetError: " + "r" * 200 and out.kind is None
    assert call.raised is exc and call.not_sent is False
    call2 = runner.Call(idem_key="K")
    out = _call_handler(runner.adapter_tool("a", Aio(exc=ValueError("v"))), call2)
    assert str(out) == "ValueError: v" and call2.raised.args == ("v",)


def test_noting_raises_for_both_kinds_of_handler():
    call = runner.Call(idem_key="K")
    boom = RuntimeError("b")

    def sync_ok(**kw):
        return ("s", kw)

    async def async_ok(**kw):
        return ("a", kw)

    def sync_bad(**kw):
        raise boom

    async def async_bad(**kw):
        raise boom

    s, a = runner._noting_raises(sync_ok, call), runner._noting_raises(async_ok, call)
    assert not inspect.iscoroutinefunction(s) and inspect.iscoroutinefunction(a)
    assert s(x=1) == ("s", {"x": 1}) and asyncio.run(a(x=2)) == ("a", {"x": 2}) and call.raised is None
    sb = runner._noting_raises(sync_bad, call)
    with pytest.raises(RuntimeError):
        sb()
    assert call.raised is boom
    call.raised = None
    ab = runner._noting_raises(async_bad, call)
    assert inspect.iscoroutinefunction(ab)
    with pytest.raises(RuntimeError):
        asyncio.run(ab())
    assert call.raised is boom


class Looker:
    def __init__(self, fn):
        self.lookup = fn


def test_lookup_dict_answers():
    assert runner.lookup_dict(object(), "k") == {"status": "cannot_tell"}
    assert runner.lookup_dict(None, "k") == {"status": "cannot_tell"}
    bad = type("B", (), {"lookup": 5})()
    assert runner.lookup_dict(bad, "k") == {"status": "cannot_tell"}
    keys = []
    assert runner.lookup_dict(Looker(lambda k: keys.append(k) or l3.LookupResult.DONE), "K9") == {"status": "done"}
    assert keys == ["K9"]
    assert runner.lookup_dict(Looker(lambda k: l3.LookupResult.ABSENT), "k") == {"status": "absent"}
    assert runner.lookup_dict(Looker(lambda k: l3.LookupResult.CANNOT_TELL), "k") == {"status": "cannot_tell"}
    done = {"status": "done", "output": {"a": float("nan")}, "evidence": {"b": 1}}
    assert runner.lookup_dict(Looker(lambda k: done), "k") == {"status": "done", "output": {"a": "nan"},
                                                               "evidence": {"b": 1}}
    for status in ("absent", "cannot_tell"):
        assert runner.lookup_dict(Looker(lambda k, s=status: {"status": s}), "k") == {"status": status}


def test_lookup_dict_distrusts_everything_else():
    cannot = {"status": "cannot_tell"}
    assert runner.lookup_dict(Looker(lambda k: {"status": "weird"}), "k") == cannot
    assert runner.lookup_dict(Looker(lambda k: {"nostatus": 1}), "k") == cannot
    assert runner.lookup_dict(Looker(lambda k: "done"), "k") == cannot
    assert runner.lookup_dict(Looker(lambda k: None), "k") == cannot

    class Getter:
        def get(self, key, default=None):
            return "done"

    assert runner.lookup_dict(Looker(lambda k: Getter()), "k") == cannot

    def boom(k):
        raise RuntimeError("lookup died")

    assert runner.lookup_dict(Looker(boom), "k") == cannot


def test_lookup_dict_awaits_an_async_lookup():
    async def lookup(k):
        return {"status": "done", "output": k}

    assert runner.lookup_dict(Looker(lookup), "key") == {"status": "done", "output": "key"}

    async def lookup2(k):
        return l3.LookupResult.ABSENT

    assert runner.lookup_dict(Looker(lookup2), "key") == {"status": "absent"}


# ================================================================ _verification, safe_json, _as_dict


def test_verification_of_a_verification_object_is_cleaned():
    v = l3.Verification(ok=True, checked="c" * 25000, evidence={"x": float("inf"), "b": b"ab"}, at="T0")
    out = runner._verification(v, "NOW")
    assert out.ok is True and out.at == "T0" and len(out.checked) == 20000
    assert out.evidence["x"] == "inf" and out.evidence["b"]["bytes"] == 2
    assert runner._verification(l3.Verification(ok=False, checked="x"), "N").ok is False


def test_verification_of_a_dict():
    out = runner._verification({"ok": 1, "checked": "c" * 30000, "evidence": {"k": 1}, "at": "T1"}, "NOW")
    assert (out.ok, len(out.checked), out.evidence, out.at) == (True, 20000, {"k": 1}, "T1")
    bare = runner._verification({}, "NOW")
    assert (bare.ok, bare.checked, bare.evidence, bare.at) == (False, "", {}, "NOW")
    assert runner._verification({"ok": 0, "evidence": None, "at": ""}, "NOW").at == "NOW"
    assert runner._verification({"ok": 0, "evidence": None}, "NOW").evidence == {}
    extra = runner._verification({"ok": True, "checked": "c", "evidence": {"k": 1}, "proof": "p", "n": 2}, "T")
    assert extra.evidence == {"k": 1, "verify_extra": {"proof": "p", "n": 2}}
    noextra = runner._verification({"ok": True, "checked": "c", "evidence": {"k": 1}, "at": "A"}, "T")
    assert noextra.evidence == {"k": 1}
    for bad in (None, "ok", [1], 5, ("ok",)):
        with pytest.raises(TypeError, match="verify must return a dict"):
            runner._verification(bad, "T")


def _nest(levels, make):
    value: typing.Any = "leaf"
    for _ in range(levels):
        value = make(value)
    return value


def test_safe_json_scalars():
    for v in (None, True, False, 0, 7, -3, 2.5, "text", ""):
        assert runner.safe_json(v) is v or runner.safe_json(v) == v
    assert runner.safe_json(float("nan")) == "nan" and runner.safe_json(float("inf")) == "inf"
    assert runner.safe_json(-float("inf")) == "-inf"
    assert runner.safe_json(True) is True and runner.safe_json(None) is None
    assert runner.safe_json({1, 2}) == "[set]" and runner.safe_json(object()) == "[object]"
    assert runner.safe_json(b"ab") == {"bytes": 2, "sha256": __import__("hashlib").sha256(b"ab").hexdigest()}
    assert runner.safe_json(bytearray(b"ab"))["bytes"] == 2


def test_safe_json_clips_long_strings_exactly():
    exactly = "x" * 20000
    assert runner.safe_json(exactly) == exactly
    assert runner.safe_json(exactly + "y") == exactly + "... [1 more chars]"
    assert runner.safe_json("z" * 25000) == "z" * 20000 + "... [5000 more chars]"
    assert runner.safe_json("z" * 19999) == "z" * 19999


def test_safe_json_containers():
    assert runner.safe_json({"a": [1, (2, 3)], 5: None}) == {"a": [1, [2, 3]], "5": None}
    long_key = "k" * 250
    assert list(runner.safe_json({long_key: 1})) == ["k" * 200]
    assert len(runner.safe_json({str(i): i for i in range(500)})) == 500
    assert len(runner.safe_json({str(i): i for i in range(501)})) == 500
    assert runner.safe_json({str(i): i for i in range(501)})["499"] == 499
    assert len(runner.safe_json(list(range(500)))) == 500 and len(runner.safe_json(list(range(501)))) == 500
    assert runner.safe_json(list(range(501)))[499] == 499
    assert len(runner.safe_json(tuple(range(600)))) == 500


def test_safe_json_nesting_is_cut_past_depth_twenty():
    for make, step in ((lambda v: {"k": v}, lambda n: n["k"]), (lambda v: [v], lambda n: n[0])):
        assert runner.safe_json(_nest(20, make)) == _nest(20, make)  # the leaf sits at depth 20
        node = runner.safe_json(_nest(21, make))  # the leaf would sit at depth 21
        for _ in range(21):
            node = step(node)
        assert node == "[nested too deep]"
    assert runner.safe_json("s", 20) == "s" and runner.safe_json("s", 21) == "[nested too deep]"
    assert runner.safe_json({"a": 1}, 19) == {"a": 1} and runner.safe_json({"a": 1}, 20) == {"a": "[nested too deep]"}
    assert runner.safe_json({"a": 1}, 21) == "[nested too deep]"
    assert runner.safe_json(None, 21) == "[nested too deep]"


def test_as_dict():
    assert runner._as_dict('{"a": 1}') == {"a": 1}
    assert runner._as_dict("plain words") == {"text": "plain words"}
    assert runner._as_dict("") == {"text": ""}
    assert runner._as_dict("[1, 2]") == {"value": [1, 2]} and runner._as_dict("5") == {"value": 5}
    assert runner._as_dict({"a": float("nan")}) == {"a": "nan"}
    assert runner._as_dict(7) == {"value": 7} and runner._as_dict(None) == {"value": None}
    assert runner._as_dict(["x"]) == {"value": ["x"]}


# ================================================================ run_until_idle


class FakeRunnerClass:
    instances: typing.ClassVar[list] = []
    code = 0

    def __init__(self, registry, **kw):
        self.registry, self.kw = registry, kw
        FakeRunnerClass.instances.append(self)

    def run(self):
        return FakeRunnerClass.code


def test_run_until_idle_builds_a_runner_and_raises_when_locked(monkeypatch):
    monkeypatch.setattr(runner, "Runner", FakeRunnerClass)
    FakeRunnerClass.instances = []
    FakeRunnerClass.code = 0
    assert runner.run_until_idle("REG") is None
    inst = FakeRunnerClass.instances[0]
    assert inst.registry == "REG"
    assert inst.kw == {"adapters": None, "max_wall_s": 120.0, "db_path": None, "require_contract": False}
    runner.run_until_idle("R2", max_wall_s=3.5, adapters={"a": 1}, db_path="/x", require_contract=True)
    assert FakeRunnerClass.instances[1].kw == {"adapters": {"a": 1}, "max_wall_s": 3.5, "db_path": "/x",
                                               "require_contract": True}
    FakeRunnerClass.code = runner.EXIT_LOCKED
    with pytest.raises(runner.RunnerLocked, match="another runner holds the lock"):
        runner.run_until_idle("REG")
    for code in (runner.EXIT_FENCED, runner.EXIT_OK, 3):
        FakeRunnerClass.code = code
        runner.run_until_idle("REG")


def test_run_until_idle_inside_a_running_loop_returns_an_awaitable(monkeypatch):
    monkeypatch.setattr(runner, "Runner", FakeRunnerClass)
    FakeRunnerClass.instances = []
    FakeRunnerClass.code = 0

    async def main():
        pending = runner.run_until_idle("REG", max_wall_s=1.0)
        assert inspect.isawaitable(pending) and FakeRunnerClass.instances == []
        await pending
        assert len(FakeRunnerClass.instances) == 1
        FakeRunnerClass.code = runner.EXIT_LOCKED
        with pytest.raises(runner.RunnerLocked):
            await runner.run_until_idle("REG")

    asyncio.run(main())


# ================================================================ Runner: construction


def test_init_defaults_and_attributes(world):
    r = world.runner()
    assert (r.max_acts, r.until_idle, r.require_contract, r.max_wall_s, r.db_path) == (3, True, False, None, world.db_path)
    assert r.lease_ms == 5000 and r.pause is None and r.adapters == {}
    assert len(r.owner) == 32 and r.owner != world.runner().owner
    assert (r.conn, r._lock, r._stop, r._loop, r.sqlite_version, r._beat, r._cost, r._deadline) == (
        None, None, False, None, "", None, None, None)
    assert r._was_durable is db._durable


def test_init_reads_its_options(world, monkeypatch):
    r = world.runner(lease_ms=1234, pause_at="after_act:2", max_wall_s=9.5, max_acts=7, until_idle=False,
                     require_contract=True)
    assert (r.lease_ms, r.pause, r.max_wall_s, r.max_acts, r.until_idle, r.require_contract) == (
        1234, ("after_act", 2), 9.5, 7, False, True)
    assert world.runner(lease_ms=0).lease_ms == 0
    monkeypatch.setenv("TANISHI_RUNNER_LEASE_MS", "777")
    monkeypatch.setenv("TANISHI_RUNNER_PAUSE_AT", "after_claim:0")
    r = world.runner()
    assert r.lease_ms == 777 and r.pause == ("after_claim", 0)
    assert world.runner(lease_ms=50, pause_at="after_act:1").lease_ms == 50
    assert world.runner(pause_at="after_act:1").pause == ("after_act", 1)  # the argument beats the environment
    assert world.runner(pause_at="").pause is None  # an empty argument is an argument


def test_init_registers_a_tool_for_each_adapter_not_already_registered(world):
    reg = FakeReg()
    mine = reg.add("have")
    adapters = {"have": Sync(), "new": Sync()}
    r = world.runner(reg, adapters=adapters)
    assert r.adapters is adapters
    assert reg.tools["have"] is mine
    assert reg.tools["new"].name == "new" and inspect.iscoroutinefunction(reg.tools["new"].handler)
    reg2 = FakeReg()
    world.runner(reg2, adapters=None)
    assert reg2.tools == {}


@pytest.mark.parametrize("text,want", [(None, None), ("", None), ("after_act:2", ("after_act", 2)),
                                       ("in_result_tx:0", ("in_result_tx", 0)), ("after_lookup:-1", ("after_lookup", -1)),
                                       ("after_claim:12", ("after_claim", 12))])
def test_parse_pause(text, want):
    assert runner.Runner._parse_pause(text) == want


@pytest.mark.parametrize("text", ["after_act", "after_act:", "after_act:x", "after_act:1.5", "bogus:1", "bogus:x",
                                  ":1", "after_act :1", "AFTER_ACT:1", "bogus", "after_act:1x"])
def test_parse_pause_refuses(text):
    with pytest.raises(ValueError, match="TANISHI_RUNNER_PAUSE_AT"):
        runner.Runner._parse_pause(text)


# ================================================================ _point, _guard, _payload


def _step(**kw):
    base = {"id": 1, "mission_id": "m", "seq": 2, "node_id": None, "capability": "c", "input": {}, "idem_key": "k",
            "fence": 1, "attempt": 1, "brain": None}
    return runner.Step(**{**base, **kw})


def test_point_stops_the_process_once_at_the_named_point(world, monkeypatch):
    killed = []
    monkeypatch.setattr(runner.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    r = world.runner(pause_at="after_act:2")
    r._point("after_claim", _step(seq=2))
    r._point("after_act", _step(seq=1))
    r._point("after_act", _step(seq=3))
    assert killed == [] and r.pause == ("after_act", 2)
    r._point("after_act", _step(seq=2))
    assert killed == [(os.getpid(), signal.SIGSTOP)] and r.pause is None
    r._point("after_act", _step(seq=2))
    assert len(killed) == 1
    world.runner()._point("after_act", _step(seq=2))
    assert len(killed) == 1


def test_payload_names_the_step(world):
    r = world.runner()
    step = _step(brain="claude-plan")
    assert r._payload(step) == {"step_id": 1, "mission_id": "m", "seq": 2, "capability": "c", "idem_key": "k",
                                "fence": 1, "attempt": 1, "brain": "claude-plan"}
    assert r._payload(step, attempt=0, reason="r")["attempt"] == 0 and r._payload(step, reason="r")["reason"] == "r"


def _claimed(world, **kw):
    mid = world.mission(**kw)
    r = world.open()
    return r, r._claim(), mid


def test_guard_writes_only_the_one_matching_row(world):
    r, step, _ = _claimed(world)
    r._guard(step, "heartbeat_ms=:now", ("claimed",))
    row = world.q("SELECT * FROM mission_steps WHERE id=?", step.id)[0]
    assert row["heartbeat_ms"] > 0 and row["updated_at"]
    r._guard(step, "error=:err", ("claimed", "intent"), err='{"k":1}')
    assert world.q("SELECT error FROM mission_steps WHERE id=?", step.id)[0][0] == '{"k":1}'
    r._guard(step, "lease_until_ms=:now + :ttl", ("claimed",))
    assert world.q("SELECT lease_until_ms FROM mission_steps")[0][0] > l3.wall_ms() + r.lease_ms - 1000
    with pytest.raises(runner.Fenced):  # the wrong state
        r._guard(step, "heartbeat_ms=:now", ("intent",))
    with pytest.raises(runner.Fenced):  # the wrong fence
        r._guard(dataclasses.replace(step, fence=step.fence + 1), "heartbeat_ms=:now", ("claimed",))
    with pytest.raises(runner.Fenced):  # the wrong step
        r._guard(dataclasses.replace(step, id=999), "heartbeat_ms=:now", ("claimed",))
    r.conn.execute("UPDATE mission_steps SET lease_until_ms=?", (l3.wall_ms() - 1,))
    with pytest.raises(runner.Fenced):  # an expired lease
        r._guard(step, "heartbeat_ms=:now", ("claimed",))
    r.conn.execute("UPDATE mission_steps SET lease_until_ms=?", (l3.wall_ms() + 60_000,))
    r._guard(step, "heartbeat_ms=:now", ("claimed",))


def test_recheck_reads_the_fence_without_writing(world):
    r, step, _ = _claimed(world)
    before = world.q("SELECT updated_at, heartbeat_ms FROM mission_steps")[0][:]
    r._recheck(step, ("claimed",))
    r._recheck(step, ("intent", "claimed"))
    assert world.q("SELECT updated_at, heartbeat_ms FROM mission_steps")[0][:] == before
    for bad in (dataclasses.replace(step, fence=step.fence + 1), dataclasses.replace(step, id=77)):
        with pytest.raises(runner.Fenced):
            r._recheck(bad, ("claimed",))
    with pytest.raises(runner.Fenced):
        r._recheck(step, ("intent",))
    r.conn.execute("UPDATE mission_steps SET lease_until_ms=?", (l3.wall_ms() - 1,))
    with pytest.raises(runner.Fenced):
        r._recheck(step, ("claimed",))


# ================================================================ lifecycle: lock path, start, close


def test_lock_path_sits_next_to_the_database(world, tmp_path):
    r = world.runner(db_path=str(tmp_path / "sub" / "x.db"))
    assert r.lock_path() == tmp_path.resolve() / "sub" / "x.db.runner.lock"
    assert world.runner(db_path=":memory:").lock_path() == tmp_path.resolve() / "runner.lock" or \
        world.runner(db_path=":memory:").lock_path() == tmp_path / "runner.lock"
    assert world.runner(db_path=None).lock_path().name == "w.db.runner.lock"


def test_take_lock_creates_a_private_directory_and_refuses_a_second_holder(world, tmp_path):
    target = tmp_path / "a" / "b" / "x.db"
    r1, r2 = world.runner(db_path=str(target)), world.runner(db_path=str(target))
    r1._take_lock()
    parent = target.parent
    assert parent.is_dir() and (parent.stat().st_mode & 0o777) == 0o700 and r1._lock is not None
    assert r1.lock_path().exists()
    with pytest.raises(runner.RunnerLocked, match="another runner holds the lock"):
        r2._take_lock()
    assert r2._lock is None
    r1._lock.close()
    r1._lock = None
    r2._take_lock()  # the directory exists already: that is fine
    assert r2._lock is not None
    r2._lock.close()
    r2._lock = None


def test_start_checks_sqlite_takes_the_lock_records_and_recovers(world, monkeypatch):
    order = []
    monkeypatch.setattr(runner.budget, "release_stale", lambda conn: order.append(("stale", conn)))
    r = world.runner()
    monkeypatch.setattr(r, "_recover", lambda: order.append("recover") or 0)
    r.start()
    assert r.sqlite_version == "3.99.0" and r._lock is not None and r.conn is not None
    assert order == [("stale", r.conn), "recover"]
    ev = world.q("SELECT * FROM events WHERE kind='runner_started'")
    assert len(ev) == 1 and ev[0]["actor"] == "l3.f12"
    payload = __import__("json").loads(ev[0]["payload"])
    assert payload == {"runner": r.owner, "sqlite_version": "3.99.0", "pid": os.getpid()}
    assert not r.conn.in_transaction


def test_start_refuses_an_unsafe_sqlite_before_taking_the_lock(world, monkeypatch):
    def unsafe():
        raise runner.UnsafeSQLite("nope") if hasattr(runner, "UnsafeSQLite") else RuntimeError("nope")

    monkeypatch.setattr(runner, "require_safe_sqlite", unsafe)
    r = world.runner()
    with pytest.raises(RuntimeError):
        r.start()
    assert r._lock is None and r.conn is None


def test_start_while_another_runner_holds_the_lock(world, monkeypatch):
    monkeypatch.setattr(runner.Runner, "_recover", lambda self: 0)
    first, second = world.runner(), world.runner()
    first.start()
    with pytest.raises(runner.RunnerLocked):
        second.start()
    assert second.conn is None


def test_start_keeps_the_connection_when_recovery_is_fenced_but_closes_on_any_other_error(world, monkeypatch):
    r = world.runner()

    def fenced():
        raise runner.Fenced(_step())

    monkeypatch.setattr(r, "_recover", fenced)
    with pytest.raises(runner.Fenced):
        r.start()
    assert r.conn is not None and r._lock is not None  # run() writes lease_refused on it, then closes
    r.close()
    for exc in (RuntimeError("recovery broke"), KeyboardInterrupt()):
        r2 = world.runner()

        def broken(exc=exc):
            raise exc

        monkeypatch.setattr(r2, "_recover", broken)
        with pytest.raises(type(exc)):
            r2.start()
        assert r2.conn is None and r2._lock is None


class BadConn:
    closed = 0

    def close(self):
        BadConn.closed += 1
        raise sqlite3.OperationalError("cannot close")


class BadLock:
    def close(self):
        raise OSError("cannot close")


def test_close_tolerates_a_failing_connection_and_lock_and_restores_durability(world):
    r = world.runner()
    r.close()  # nothing open: nothing to do
    beat, loop = FakeBeat(None, 1), asyncio.new_event_loop()
    r._beat, r.conn, r._lock, r._loop = beat, BadConn(), BadLock(), loop
    db.set_durable(True)
    r._was_durable = False
    r.close()
    assert beat.closed == 1 and BadConn.closed == 1 and loop.is_closed()
    assert (r._beat, r.conn, r._lock, r._loop) == (None, None, None, None)
    assert db._durable is False
    r._was_durable = True
    r.close()
    assert db._durable is True


def test_close_really_closes_a_started_runner(world, monkeypatch):
    monkeypatch.setattr(runner.Runner, "_recover", lambda self: 0)
    db.set_durable(False)
    r = world.runner()
    r.start()
    conn = r.conn
    r._loop = asyncio.new_event_loop()
    r.close()
    assert db._durable is False
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")
    again = world.runner()
    again.start()  # the lock is free again
    again.close()


# ================================================================ _run and the lease beat


def test_run_reuses_one_event_loop_and_returns_the_result(world):
    r = world.open()

    async def value(x):
        return x

    assert r._run(value(1)) == 1
    loop = r._loop
    assert loop is not None and not loop.is_closed()
    assert r._run(value(2)) == 2 and r._loop is loop
    r.conn.close()
    r.conn = None
    loop.close()


def test_the_beat_renews_only_this_runners_live_leases(world, monkeypatch):
    w = world
    w.mission([{"capability": "c"}], caps=None)
    w.mission([{"capability": "c"}])
    r = w.open(lease_ms=3000)
    mine = r._claim()
    r2 = w.open(lease_ms=3000)
    other = r2._claim()
    assert other is not None and other.id != mine.id
    now = l3.wall_ms()
    r.conn.execute("UPDATE mission_steps SET lease_until_ms=? WHERE id=?", (now + 1500, mine.id))
    r.conn.execute("UPDATE mission_steps SET lease_until_ms=? WHERE id=?", (now + 1500, other.id))
    delays = []
    real_sleep = asyncio.sleep

    async def fake_sleep(delay, *a):
        delays.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(runner.asyncio, "sleep", fake_sleep)

    async def act():
        for _ in range(5):
            await real_sleep(0)
        return "done"

    assert r._run(act()) == "done"
    assert delays and set(delays) == {1.0}  # lease_ms / 3000
    lease = {row["id"]: row for row in w.q("SELECT id, lease_until_ms, heartbeat_ms FROM mission_steps")}
    assert lease[mine.id]["lease_until_ms"] >= now + 3000 and lease[mine.id]["heartbeat_ms"] >= now
    assert lease[other.id]["lease_until_ms"] == now + 1500  # not mine: not renewed
    r.conn.execute("UPDATE mission_steps SET lease_until_ms=?, state='ready' WHERE id=?", (now + 1, mine.id))
    r.conn.execute("UPDATE mission_steps SET state='intent', lease_until_ms=? WHERE id=?", (now - 5, mine.id))
    assert r._run(act()) == "done"
    assert w.q("SELECT lease_until_ms FROM mission_steps WHERE id=?", mine.id)[0][0] == now - 5  # already expired
    r.conn.execute("UPDATE mission_steps SET state='ready', lease_until_ms=? WHERE id=?", (now + 9000, mine.id))
    assert r._run(act()) == "done"
    assert w.q("SELECT lease_until_ms FROM mission_steps WHERE id=?", mine.id)[0][0] == now + 9000  # not in flight
    r._loop.close()
    r2.conn.close()
    r.conn.close()
    r.conn = r2.conn = None


def test_stop_sets_the_flag(world):
    r = world.runner()
    assert r._stop is False
    r.stop()
    assert r._stop is True


def test_budget_module_is_the_one_the_runner_uses():
    assert runner.budget is budget
