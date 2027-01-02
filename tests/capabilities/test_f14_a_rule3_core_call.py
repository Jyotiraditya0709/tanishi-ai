"""F14 rule 3: fast tests of tanishi.capabilities.core, part 2: call() and its attempts. A fake Warden, a temporary
Core State, clocks and sleeps replaced by fakes. No real process, no network."""
import asyncio
import json
import sqlite3
import threading
import types

import pytest

from tanishi.capabilities import core
from tanishi.core_state import db, events, l3
from tanishi.tools import registry as reg
from tanishi.tools.registry import ToolFailure, ToolRegistry

P, I = l3.Permission, l3.Idempotency
MISSION = "r3-call-mission"


_STATEMENTS: dict = {}


@pytest.fixture(autouse=True)
def _fast_migrations(monkeypatch):
    """Every emit() and connect() re-parses the migration files (a pure function of the text, so remember it), and each
    commit waits for the disk (a temporary file here, so do not). Only the speed of these tests changes."""
    real = db._statements
    real_wal = db._enable_wal

    def fast_wal(conn):
        mode = real_wal(conn)
        conn.execute("PRAGMA synchronous = OFF")
        return mode

    monkeypatch.setattr(db, "_enable_wal", fast_wal)

    def fast(sql):
        if sql not in _STATEMENTS:
            _STATEMENTS[sql] = real(sql)
        return list(_STATEMENTS[sql])

    monkeypatch.setattr(db, "_statements", fast)


class FakeWarden:
    def __init__(self, decision="allow"):
        self.requests = []
        self.decision = decision

    def __call__(self, tool_name, args, actor="tanishi", session_id=None):
        from tanishi.guard.client import Decision
        self.requests.append((tool_name, dict(args), actor))
        return Decision(self.decision, "stand-in", 0)


@pytest.fixture
def warden(monkeypatch):
    w = FakeWarden()
    monkeypatch.setattr(reg, "_GUARD_ON", True)
    monkeypatch.setattr(reg, "guard_check", w)
    return w


@pytest.fixture
def mission():
    c = db.open_db()
    db.migrate(c)
    l3.insert(c, l3.Mission(id=MISSION, objective="r3", origin=l3.MissionOrigin.TEST, state=l3.MissionState.RUNNING,
                            owner=l3.Owner.USER, created_at=l3.now_iso(), updated_at=l3.now_iso()))
    c.commit()
    c.close()
    return MISSION


def _contract(name="r3_call", **kw):
    base = {
        "name": name, "version": 1, "tool_name": name, "adapter": "fake", "description": "probe",
        "args_schema": {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"],
                        "additionalProperties": False},
        "timeout_s": 2, "permission": P.ALONE, "cost": l3.CostEstimate(), "retry": l3.RetryPolicy(),
        "idempotency": I.PURE, "has_lookup": False, "verify": "the probe", "migrated": l3.MigrationStatus.CONTRACT,
        "updated_at": l3.now_iso(), "personal": False}
    base.update(kw)
    return l3.CapabilityContract(**base)


def _ok(args, before, result):
    return l3.Verification(ok=True, checked="probe", evidence={"before": before})


def _setup(adapter=None, verify=_ok, persist=False, observe=None, **ckw):
    r = ToolRegistry()
    name = ckw.get("name", "r3_call")
    core.register_capability(r, _contract(**ckw), adapter or (lambda n: f"did {n}"), verify=verify,
                             observe=observe, persist=persist)
    return r, name


def _call(r, name, args=None, **kw):
    return asyncio.run(core.call(r, name, {"n": 1} if args is None else args, **kw))


def _rows():
    c = sqlite3.connect(db.resolve_path())
    c.row_factory = sqlite3.Row
    try:
        return c.execute("SELECT * FROM capability_calls ORDER BY started_at, attempt").fetchall()
    finally:
        c.close()


def _sleeps(monkeypatch):
    slept = []
    real = asyncio

    class Aio:
        def __getattr__(self, n):
            return getattr(real, n)

        async def sleep(self, d):
            slept.append(d)

    monkeypatch.setattr(core, "asyncio", Aio())
    return slept


# ---------------------------------------------------------------- the happy path and what it records


def test_an_ok_call_returns_and_records_everything(mission):
    r, name = _setup(observe=lambda a: {"seen": a["n"]})
    res = _call(r, name, {"n": 7}, mission_id=mission, step_id=None, idem_key="k-1", brain="ollama:gemma3:4b",
                model="gemma3:4b")
    assert res.status == l3.CallStatus.OK and res.failure_kind is None and res.output == "did 7"
    assert res.verification.ok and res.verification.evidence == {"before": {"seen": 7}} and res.verification.at
    assert (res.capability, res.contract_version, res.mission_id, res.idem_key, res.attempt) == (
        name, 1, mission, "k-1", 1)
    assert (res.brain, res.model, res.personal, res.warden) == ("ollama:gemma3:4b", "gemma3:4b", False,
                                                                l3.WardenDecision.OFF)
    assert res.started_at <= res.finished_at and res.event_id is not None
    (row,) = _rows()
    assert (row["id"], row["status"], row["failure_kind"], row["warden"]) == (res.id, "ok", None, "off")
    assert (row["event_id"], row["idem_key"], row["brain"], row["model"], row["attempt"]) == (
        res.event_id, "k-1", "ollama:gemma3:4b", "gemma3:4b", 1)
    assert row["personal"] == 0 and row["duration_ms"] == res.duration_ms and json.loads(row["output"]) == "did 7"
    ev = [e for e in events.iter_events() if e.kind == "capability_call"]
    assert len(ev) == 1 and ev[0].id == res.event_id and ev[0].payload["id"] == res.id
    assert ev[0].session_id == mission


def test_the_guard_on_is_recorded_as_allow(warden):
    r, name = _setup()
    res = _call(r, name)
    assert res.warden == l3.WardenDecision.ALLOW and [w[0] for w in warden.requests] == [name]
    assert warden.requests[0][2] == "l3.f14"
    assert _rows()[0]["warden"] == "allow"


def test_the_mission_defaults_to_the_current_one(mission):
    r, name = _setup()

    async def go():
        with core.mission_scope(mission):
            return await core.call(r, name, {"n": 1})

    assert asyncio.run(go()).mission_id == mission
    assert _call(r, name).mission_id is None


def test_the_capability_can_be_called_by_its_contract_name():
    r, _ = _setup(name="r3_cn", tool_name="r3_cn_tool")
    res = _call(r, "r3_cn")
    assert res.status == l3.CallStatus.OK and res.capability == "r3_cn"


def test_extra_keywords_are_ignored_and_positionals_are_refused():
    r, name = _setup()
    assert _call(r, name, whatever=1).status == l3.CallStatus.OK
    with pytest.raises(TypeError):
        core.call(r, name, {"n": 1}, "mission")


def test_an_unknown_brain_is_refused_before_anything_is_written(mission):
    r, name = _setup()
    with pytest.raises(ValueError):
        asyncio.run(core.call(r, name, {"n": 1}, brain="claude"))
    assert _rows() == []


# ---------------------------------------------------------------- refusals before the Warden


def test_no_contract_is_a_refusal_that_says_so(mission):
    r = ToolRegistry()
    res = _call(r, "r3_ghost", {}, mission_id=mission, step_id=None, idem_key="k", model="m", brain="claude-plan")
    assert res.status == l3.CallStatus.REFUSED and res.failure_kind == "refused" and res.warden == l3.WardenDecision.DENY
    assert res.output == "r3_ghost has no capability contract" and res.contract_version is None
    assert res.personal is True and res.brain is None and res.model == "m" and res.idem_key == "k"
    assert (res.attempt, res.duration_ms, res.verification, res.cost) == (1, 0.0, None, l3.CostActual())
    assert res.started_at == res.finished_at and res.mission_id == mission and res.event_id is not None
    (row,) = _rows()
    assert row["status"] == "refused" and row["warden"] == "deny" and row["personal"] == 1 and row["brain"] is None


def test_no_contract_keeps_an_explicit_personal_flag_and_a_local_brain():
    r = ToolRegistry()
    res = _call(r, "r3_ghost", {}, personal=False, brain="ollama:m")
    assert res.personal is False and res.brain == "ollama:m"
    assert _call(r, "r3_ghost", {}, personal=True).personal is True
    assert _call(r, "r3_ghost", {}).personal is True


def test_a_personal_step_never_goes_to_the_claude_plan():
    ran = []
    r, name = _setup(adapter=lambda n: ran.append(n), personal=True)
    res = _call(r, name, brain="claude-plan", model="sonnet")
    assert res.status == l3.CallStatus.REFUSED and res.failure_kind == "refused" and not ran
    assert res.output == "a personal step never goes to the Claude plan brain"
    assert res.personal is True and res.brain is None and res.model == "sonnet" and res.contract_version == 1
    assert res.warden == l3.WardenDecision.DENY
    # a non-personal contract, but the step says it is personal
    r2, n2 = _setup(adapter=lambda n: ran.append(n), name="r3_np", personal=False)
    res2 = _call(r2, n2, brain="claude-plan", personal=True)
    assert res2.status == l3.CallStatus.REFUSED and res2.personal is True and not ran
    # personal contract and the step says it is not: the contract still wins for the Claude plan
    res3 = _call(r, name, brain="claude-plan", personal=False)
    assert res3.status == l3.CallStatus.REFUSED and res3.personal is True


def test_the_claude_plan_may_run_a_non_personal_step_and_a_personal_one_may_run_locally():
    r, name = _setup(personal=False)
    res = _call(r, name, brain="claude-plan", model="sonnet")
    assert res.status == l3.CallStatus.OK and res.brain == "claude-plan" and res.personal is False
    r2, n2 = _setup(name="r3_pers", personal=True)
    res2 = _call(r2, n2)
    assert res2.status == l3.CallStatus.OK and res2.personal is True and res2.brain is None
    res3 = _call(r2, n2, personal=False, brain="ollama:gemma3:4b")
    assert res3.status == l3.CallStatus.OK and res3.personal is False
    res4 = _call(r, name, personal=True)
    assert res4.status == l3.CallStatus.OK and res4.personal is True
    res5 = _call(r, name, personal=0)
    assert res5.personal is False


def test_a_contract_that_refuses_is_refused():
    ran = []
    r, name = _setup(adapter=lambda n: ran.append(n), permission=P.REFUSED, personal=True)
    res = _call(r, name, personal=False)
    assert res.status == l3.CallStatus.REFUSED and res.failure_kind == "refused" and not ran
    assert res.output == f"{name} is refused by its contract" and res.personal is False
    assert res.warden == l3.WardenDecision.DENY and res.contract_version == 1


def test_arguments_that_are_not_an_object_are_invalid():
    r, name = _setup()
    res = asyncio.run(core.call(r, name, [1, 2]))
    assert res.status == l3.CallStatus.REFUSED and res.failure_kind == "invalid_args"
    assert res.output == "arguments must be an object" and res.personal is False
    res = asyncio.run(core.call(r, name, None))
    assert res.failure_kind == "invalid_args"
    r2, n2 = _setup(name="r3_pv", personal=True)
    assert asyncio.run(core.call(r2, n2, "x")).personal is True


def test_invalid_arguments_list_every_problem_and_are_cut_at_500():
    r, name = _setup()
    res = _call(r, name, {"n": "x", "extra": 1})
    assert res.status == l3.CallStatus.REFUSED and res.failure_kind == "invalid_args"
    assert res.output == "args.n: expected integer, got str; args.extra: not a declared argument"
    assert res.warden == l3.WardenDecision.DENY and res.personal is False
    many = {"n": 1, **{f"{'k' * 40}{i}": 1 for i in range(30)}}
    res = _call(r, name, many)
    assert len(res.output) == 500 and res.output.startswith("args.k")
    short = next(x for x in _rows() if x["failure_kind"] == "invalid_args")
    assert json.loads(short["output"]).startswith("args.n")


# ---------------------------------------------------------------- failures of the act


def test_a_warden_denial_is_a_refusal_and_the_tool_and_observe_never_run(warden):
    warden.decision = "deny"
    ran, obs = [], []
    r, name = _setup(adapter=lambda n: ran.append(n), observe=lambda a: obs.append(a))
    res = _call(r, name)
    assert res.status == l3.CallStatus.REFUSED and res.failure_kind == "refused"
    assert res.warden == l3.WardenDecision.DENY and res.output == f"Warden denied {name}: stand-in"
    assert not ran and not obs and res.verification is None


def test_an_approval_that_is_missing_or_declined_is_a_refusal_but_not_a_warden_denial(warden):
    ran = []
    r, name = _setup(adapter=lambda n: ran.append(n), permission=P.GATED, idempotency=I.NONE)
    res = _call(r, name)
    assert res.status == l3.CallStatus.REFUSED and res.failure_kind == "refused"
    assert res.warden == l3.WardenDecision.ALLOW and "requires approval" in res.output and not ran
    r.set_approval_callback(lambda n, a: False)
    res = _call(r, name)
    assert res.status == l3.CallStatus.REFUSED and res.warden == l3.WardenDecision.ALLOW
    assert res.output == f"'{name}' was denied." and not ran
    r.set_approval_callback(lambda n, a: True)
    assert _call(r, name).status == l3.CallStatus.OK and ran == [1]


def test_a_failure_of_the_adapter_is_failed_with_its_kind_and_an_empty_kind_is_other():
    r, name = _setup(adapter=lambda n: ToolFailure("no", kind="bad_status"))
    res = _call(r, name)
    assert res.status == l3.CallStatus.FAILED and res.failure_kind == "bad_status" and res.output == "no"
    assert res.verification is None
    r2, n2 = _setup(adapter=lambda n: ToolFailure("plain"), name="r3_plain")
    res = _call(r2, n2)
    assert res.status == l3.CallStatus.FAILED and res.failure_kind == "other"
    r3, n3 = _setup(adapter=lambda n: 1 / 0, name="r3_zero")
    res = _call(r3, n3)
    assert res.status == l3.CallStatus.FAILED and res.failure_kind == "other" and "ZeroDivisionError" in res.output


def test_a_timeout_is_unknown_and_runs_once_even_if_the_contract_retries_timeouts():
    runs = []

    def slow(n):
        runs.append(n)
        threading.Event().wait(0.5)

    r, name = _setup(adapter=slow, timeout_s=0.02,
                     retry=l3.RetryPolicy(max_attempts=3, retry_on=("timeout",)))
    res = _call(r, name)
    assert res.status == l3.CallStatus.UNKNOWN and res.failure_kind == "timeout" and runs == [1]
    assert res.output == "Timeout after 0.02s" and res.attempt == 1
    assert [x["attempt"] for x in _rows()] == [1]


def test_an_observe_that_fails_means_the_tool_did_not_run_and_is_recorded():
    ran = []

    def observe(a):
        raise RuntimeError("cannot look at it")

    r, name = _setup(adapter=lambda n: ran.append(n), observe=observe)
    res = _call(r, name)
    assert res.status == l3.CallStatus.FAILED and res.failure_kind == "other" and not ran
    assert res.output == "observe step failed"
    assert res.verification.ok is False and res.verification.checked == "observe step raised"
    assert res.verification.evidence == {"error": "RuntimeError"}


def test_observe_is_asked_only_after_the_warden_allows(warden):
    obs = []
    r, name = _setup(observe=lambda a: obs.append(a) or {"ok": 1})
    assert _call(r, name).status == l3.CallStatus.OK and len(obs) == 1


# ---------------------------------------------------------------- the verify step


def test_a_verify_that_says_no_is_failed_unverified_and_keeps_its_evidence():
    r, name = _setup(verify=lambda a, b, res: l3.Verification(ok=False, checked="state", evidence={"x": 1}))
    res = _call(r, name)
    assert res.status == l3.CallStatus.FAILED and res.failure_kind == "unverified" and res.output == "did 1"
    assert res.verification.ok is False and res.verification.evidence == {"x": 1} and res.verification.at


@pytest.mark.parametrize("exc", [RuntimeError("v"), SystemExit(1)])
def test_a_verify_that_raises_is_unverified(exc):
    def verify(a, b, res):
        raise exc

    r, name = _setup(verify=verify)
    res = _call(r, name)
    assert res.status == l3.CallStatus.FAILED and res.failure_kind == "unverified" and res.output == "did 1"
    assert res.verification.ok is False and res.verification.checked == "verify step raised"
    assert res.verification.evidence == {"error": type(exc).__name__}


def test_a_verify_that_returns_something_else_is_unverified():
    r, name = _setup(verify=lambda a, b, res: True)
    res = _call(r, name)
    assert res.status == l3.CallStatus.FAILED and res.failure_kind == "unverified"
    assert res.verification.evidence == {"error": "TypeError"}


def test_a_verify_time_is_filled_only_when_missing():
    r, name = _setup(verify=lambda a, b, res: l3.Verification(ok=True, checked="c", at="2020-01-01T00:00:00+00:00"))
    assert _call(r, name).verification.at == "2020-01-01T00:00:00+00:00"
    r2, n2 = _setup(verify=lambda a, b, res: l3.Verification(ok=True, checked="c"), name="r3_noat")
    assert _call(r2, n2).verification.at.startswith("20")


def test_verify_gets_the_arguments_the_observation_and_the_result_and_may_be_async():
    seen = []

    async def verify(args, before, result):
        seen.append((args, before, result.output, result.success))
        return l3.Verification(ok=True, checked="c")

    r, name = _setup(verify=verify, observe=lambda a: {"o": a["n"]})
    assert _call(r, name, {"n": 4}).status == l3.CallStatus.OK
    assert seen == [({"n": 4}, {"o": 4}, "did 4", True)]


def test_a_state_check_replaces_the_default_verify():
    r, name = _setup(verify=lambda a, b, res: l3.Verification(ok=False, checked="default"))
    res = _call(r, name, state_check=lambda a, b, res: l3.Verification(ok=True, checked="mine"))
    assert res.status == l3.CallStatus.OK and res.verification.checked == "mine"


def test_an_unverified_call_is_never_retried():
    runs = []
    r, name = _setup(adapter=lambda n: runs.append(n) or "x", verify=lambda a, b, res: l3.Verification(ok=False, checked="c"),
                     retry=l3.RetryPolicy(max_attempts=3, retry_on=("other", "bad_status")))
    res = _call(r, name)
    assert res.failure_kind == "unverified" and runs == [1]


# ---------------------------------------------------------------- retry and backoff


def test_retry_runs_up_to_the_limit_and_sleeps_with_backoff(monkeypatch):
    slept = _sleeps(monkeypatch)
    runs = []
    r, name = _setup(adapter=lambda n: runs.append(1) or ToolFailure("no", kind="bad_status"),
                     retry=l3.RetryPolicy(max_attempts=4, backoff_s=1.0, backoff_factor=3.0, retry_on=("bad_status",)))
    res = _call(r, name)
    assert len(runs) == 4 and res.attempt == 4 and res.status == l3.CallStatus.FAILED
    assert slept == [1.0, 3.0, 9.0]
    assert [x["attempt"] for x in _rows()] == [1, 2, 3, 4]


def test_retry_with_three_attempts_sleeps_twice(monkeypatch):
    slept = _sleeps(monkeypatch)
    r, name = _setup(adapter=lambda n: ToolFailure("no", kind="bad_status"),
                     retry=l3.RetryPolicy(max_attempts=3, backoff_s=0.5, backoff_factor=2.0, retry_on=("bad_status",)))
    res = _call(r, name)
    assert res.attempt == 3 and slept == [0.5, 1.0]


def test_no_backoff_means_no_sleep(monkeypatch):
    slept = _sleeps(monkeypatch)
    runs = []
    r, name = _setup(adapter=lambda n: runs.append(1) or ToolFailure("no", kind="bad_status"),
                     retry=l3.RetryPolicy(max_attempts=3, backoff_s=0.0, retry_on=("bad_status",)))
    assert _call(r, name).attempt == 3 and slept == [] and len(runs) == 3


def test_retry_stops_at_the_first_success_and_only_for_listed_kinds(monkeypatch):
    slept = _sleeps(monkeypatch)
    runs = []

    def flaky(n):
        runs.append(1)
        return ToolFailure("no", kind="bad_status") if len(runs) < 3 else "fine"

    r, name = _setup(adapter=flaky, retry=l3.RetryPolicy(max_attempts=5, backoff_s=2.0, retry_on=("bad_status",)))
    res = _call(r, name)
    assert res.status == l3.CallStatus.OK and res.attempt == 3 and slept == [2.0, 4.0]
    r2, n2 = _setup(adapter=lambda n: runs.append("x") or ToolFailure("no", kind="not_found"), name="r3_nf",
                    retry=l3.RetryPolicy(max_attempts=5, backoff_s=2.0, retry_on=("bad_status",)))
    runs.clear()
    assert _call(r2, n2).failure_kind == "not_found" and runs == ["x"]
    r3, n3 = _setup(name="r3_one")
    assert _call(r3, n3).attempt == 1


def test_a_refusal_is_not_retried():
    runs = []
    r, name = _setup(adapter=lambda n: runs.append(1), permission=P.GATED, idempotency=I.NONE,
                     retry=l3.RetryPolicy(max_attempts=3, retry_on=("other", "bad_status")))
    assert _call(r, name).status == l3.CallStatus.REFUSED and len(_rows()) == 1 and not runs


# ---------------------------------------------------------------- interruptions


def _execute_that(monkeypatch, r, act, exc):
    async def execute(tool, args, actor="x", session_id=None):
        if act:
            core._in_call.get().acted = True
        raise exc

    monkeypatch.setattr(r, "execute", execute)


def test_a_cancelled_act_leaves_an_unknown_row_and_reraises(monkeypatch):
    r, name = _setup()
    _execute_that(monkeypatch, r, True, asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        _call(r, name)
    (row,) = _rows()
    assert row["status"] == "unknown" and row["failure_kind"] == "cancelled" and json.loads(row["output"]) == "CancelledError"
    assert row["verification"] is None and core._in_call.get() is None


def test_an_interrupt_before_the_act_is_failed_not_unknown(monkeypatch):
    r, name = _setup()
    _execute_that(monkeypatch, r, False, KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        _call(r, name)
    (row,) = _rows()
    assert row["status"] == "failed" and row["failure_kind"] == "cancelled" and json.loads(row["output"]) == "KeyboardInterrupt"


# ---------------------------------------------------------------- what the act may see and what it is given


def test_code_inside_the_act_never_inherits_the_call_context():
    seen = []
    r, name = _setup(adapter=lambda n: seen.append(core._in_call.get()) or "x")
    assert _call(r, name).status == l3.CallStatus.OK and seen == [None] and core._in_call.get() is None


def test_an_observe_that_changes_its_argument_does_not_change_the_act():
    got = []

    def observe(a):
        a["n"] = 50

    r, name = _setup(adapter=lambda n: got.append(n) or "x", observe=observe)
    args = {"n": 2}
    assert _call(r, name, args).status == l3.CallStatus.OK and got == [2] and args == {"n": 2}


def test_an_async_adapter_and_a_sync_adapter_both_work():
    async def a(n):
        return f"async {n}"

    r, name = _setup(adapter=a)
    assert _call(r, name, {"n": 2}).output == "async 2"
    r2, n2 = _setup(name="r3_sy")
    assert _call(r2, n2, {"n": 2}).output == "did 2"


# ---------------------------------------------------------------- timing, clipping, the event


def test_duration_and_seconds_come_from_the_clock(monkeypatch):
    ticks = []

    def perf():
        ticks.append(1)
        return 100.0 if len(ticks) == 1 else 100.123456

    monkeypatch.setattr(core, "time", types.SimpleNamespace(perf_counter=perf))
    r, name = _setup()
    res = _call(r, name)
    assert res.duration_ms == pytest.approx(123.456, abs=1e-6) and res.cost == l3.CostActual(seconds=0.1235)
    (row,) = _rows()
    assert row["duration_ms"] == pytest.approx(123.456, abs=1e-6)
    assert json.loads(row["cost"])["seconds"] == 0.1235


def test_a_long_output_is_clipped_and_a_secret_is_redacted():
    r, name = _setup(adapter=lambda n: "y" * 4500)
    res = _call(r, name)
    assert res.output == "y" * 4000 + "...[clipped]"
    assert json.loads(_rows()[0]["output"]) == res.output
    r2, n2 = _setup(adapter=lambda n: "token sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789 end", name="r3_sec")
    out = _call(r2, n2).output
    assert "sk-ant" not in out and out.endswith(" end")
    r3, n3 = _setup(adapter=lambda n: "z" * 4000, name="r3_edge")
    assert _call(r3, n3).output == "z" * 4000


def test_a_failing_event_write_leaves_the_row_and_an_unset_event_id(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("event log down")

    monkeypatch.setattr(core.events, "emit", boom)
    r, name = _setup()
    res = _call(r, name)
    assert res.status == l3.CallStatus.OK and res.event_id is None
    (row,) = _rows()
    assert row["id"] == res.id and row["event_id"] is None


def test_a_refusal_leaves_a_capability_call_event_too():
    r = ToolRegistry()
    res = _call(r, "r3_nobody", {})
    (ev,) = [e for e in events.iter_events() if e.kind == "capability_call"]
    assert ev.id == res.event_id and ev.payload["id"] == res.id and ev.payload["status"] == "refused"
    assert events.verify_chain(db.open_db())[0]
