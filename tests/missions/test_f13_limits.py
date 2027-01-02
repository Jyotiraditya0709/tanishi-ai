"""F13: caps and reservations, retries and dead letters, approvals, owner commands, honest reports, the watchdog.

The reservation tests need only a database. Tests that run the runner need a SQLite that is safe for WAL, so they
skip on CI's older one (as F12's do). Tools here are small fakes registered in a real ToolRegistry.
"""
import json
import sqlite3
import threading

import pytest

from tanishi.core_state import db, l3
from tanishi.missions import budget, create_mission, heartbeat, owner
from tanishi.missions.report import report_json
from tanishi.missions.runner import run_until_idle
from tanishi.missions.safety import sqlite_is_fixed
from tanishi.missions.store import connect
from tanishi.tools.registry import ToolDefinition, ToolFailure, ToolRegistry

SAFE = sqlite_is_fixed(tuple(sqlite3.sqlite_version_info[:3]))
needs_runner = pytest.mark.skipif(not SAFE, reason="this SQLite can corrupt a WAL database; the runner refuses it")
CAPS = {"seconds": 100, "tokens": 1000, "usd": 1.0, "attempts": 20}


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    monkeypatch.setenv("TANISHI_GUARD", "0")
    monkeypatch.setenv("TANISHI_MISSION_STUCK_GRACE_S", "0")


def q(sql, *a):
    c = connect()
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


def registry(calls, *, flaky=0, approval=False):
    reg = ToolRegistry()
    seen = {"n": 0}

    async def ok(**kw):
        calls.append(("ok", kw))
        return "fine"

    async def bad(**kw):
        calls.append(("bad", kw))
        return ToolFailure("it broke", kind="other")

    async def flaky_tool(**kw):
        seen["n"] += 1
        calls.append(("flaky", kw))
        return ToolFailure("not yet", kind="bad_status") if seen["n"] <= flaky else "fine"

    async def boom(**kw):
        calls.append(("boom", kw))
        raise RuntimeError("crashed")

    for name, fn, appr in (("ok", ok, False), ("bad", bad, False), ("flaky", flaky_tool, False),
                           ("boom", boom, False), ("gated", ok, approval)):
        reg.register(ToolDefinition(name=name, description="", input_schema={}, handler=fn, requires_approval=appr,
                                    timeout_override=0))
    return reg


# ---------------------------------------------------------------- reservations

def _mission(caps=None):
    return create_mission("reserve", [{"tool": "ok", "name": "a", "input": {}}], caps=caps or CAPS)


def test_reserve_all_or_nothing_and_unknown_mission():
    mid = _mission({"seconds": 10, "tokens": 100, "usd": 0.3, "attempts": 5})
    hold = budget.reserve(mid, tokens=60, attempts=1, step_id=None)
    assert set(hold) == {"tokens", "attempts"}
    with pytest.raises(budget.BudgetExceeded) as e:
        budget.reserve(mid, tokens=30, seconds=11)  # tokens fit, seconds do not: nothing is held
    assert e.value.resource == "seconds"
    assert q("SELECT reserved FROM budgets WHERE mission_id=? AND resource='tokens'", mid)[0][0] == 60
    with pytest.raises((KeyError, LookupError, ValueError)):
        budget.reserve("nope", tokens=1)
    assert [r[0] for r in q("SELECT action FROM (SELECT json_extract(payload,'$.action') AS action FROM events "
                            "WHERE kind='budget') WHERE action='refused'")] == ["refused"]


def test_money_tolerance_three_dimes_fit_a_thirty_cent_cap():
    mid = _mission({"seconds": 10, "tokens": 100, "usd": 0.30, "attempts": 5})
    for _ in range(3):
        budget.reserve(mid, usd=0.10)
    with pytest.raises(budget.BudgetExceeded):
        budget.reserve(mid, usd=0.10)


def test_settle_charges_actual_and_release_frees_all():
    mid = _mission()
    h = budget.reserve(mid, tokens=400, attempts=1)
    budget.settle(h, tokens=150)
    row = q("SELECT reserved, spent FROM budgets WHERE mission_id=? AND resource='tokens'", mid)[0]
    assert (row[0], row[1]) == (0, 150)
    assert q("SELECT spent FROM budgets WHERE mission_id=? AND resource='attempts'", mid)[0][0] == 1
    with pytest.raises(ValueError):
        budget.settle(h, tokens=1)  # never charged twice
    h2 = budget.reserve(mid, tokens=500)
    budget.release(h2)
    assert q("SELECT reserved FROM budgets WHERE mission_id=? AND resource='tokens'", mid)[0][0] == 0


def test_threads_never_overspend():
    mid = _mission({"seconds": 10, "tokens": 100, "usd": 1, "attempts": 5})
    granted, errors = [], []

    def go():
        try:
            granted.append(budget.reserve(mid, tokens=30))
        except budget.BudgetExceeded:
            pass
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    ts = [threading.Thread(target=go) for _ in range(12)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errors and len(granted) == 3
    assert q("SELECT reserved FROM budgets WHERE mission_id=? AND resource='tokens'", mid)[0][0] == 90


# ---------------------------------------------------------------- the runner

@needs_runner
def test_retries_dead_letter_and_independent_step_continues():
    calls = []
    mid = create_mission("x", [
        {"tool": "bad", "name": "broken", "input": {"n": 1}, "retries": 2},
        {"tool": "ok", "name": "after-broken", "input": {}, "after": ["broken"]},
        {"tool": "ok", "name": "independent", "input": {}}], caps=CAPS)
    run_until_idle(registry(calls), max_wall_s=30)
    assert [c[0] for c in calls].count("bad") == 3 and [c[0] for c in calls].count("ok") == 1
    dead = q("SELECT reason_code, attempts, reason FROM dead_letters WHERE mission_id=?", mid)
    assert len(dead) == 1 and dead[0][0] == "retries_exhausted" and dead[0][1] == 3 and "it broke" in dead[0][2]
    rep = report_json(connect(), mid)
    assert rep["state"] == "failed" and [i.split(":")[0] for i in rep["did"]] == ["independent"]
    assert {i.split(":")[0] for i in rep["not_done"]} == {"broken", "after-broken"}
    assert "broken" in next(i for i in rep["not_done"] if i.startswith("after-broken"))
    stored = json.loads(q("SELECT report FROM missions WHERE id=?", mid)[0][0])
    assert stored["did"] == rep["did"] and stored["why"] == rep["why"] and rep["why"]


@needs_runner
def test_flaky_tool_succeeds_inside_its_retries_and_is_charged_per_call():
    calls = []
    mid = create_mission("x", [{"tool": "flaky", "name": "f", "input": {}, "retries": 3,
                                "estimate": {"tokens": 10}}], caps=CAPS)
    run_until_idle(registry(calls, flaky=2), max_wall_s=30)
    assert len(calls) == 3
    assert q("SELECT state FROM missions WHERE id=?", mid)[0][0] == "succeeded"
    spent = dict(q("SELECT resource, spent FROM budgets WHERE mission_id=?", mid))
    assert spent["tokens"] == 30 and spent["attempts"] == 3
    assert q("SELECT count(*) FROM budget_reservations WHERE state='held'")[0][0] == 0


@needs_runner
def test_an_exception_is_an_unknown_outcome_not_a_retry():
    calls = []
    mid = create_mission("x", [{"tool": "boom", "name": "b", "input": {}, "retries": 3}], caps=CAPS)
    run_until_idle(registry(calls), max_wall_s=30)
    assert calls and not q("SELECT 1 FROM dead_letters")  # the registry's own retries aside, the runner did not retry
    assert q("SELECT state FROM missions WHERE id=?", mid)[0][0] == "paused"


@needs_runner
def test_a_cap_refuses_before_the_call_and_names_the_resource():
    calls = []
    mid = create_mission("x", [
        {"tool": "ok", "name": "big", "input": {}, "estimate": {"tokens": 5000}},
        {"tool": "ok", "name": "small", "input": {}, "estimate": {"tokens": 10}}], caps=CAPS)
    run_until_idle(registry(calls), max_wall_s=30)
    assert len(calls) == 1  # only small
    rep = report_json(connect(), mid)
    assert rep["state"] == "paused" and "token" in rep["why"].lower()
    assert q("SELECT pause_code FROM missions WHERE id=?", mid)[0][0] == "budget"
    assert not q("SELECT 1 FROM dead_letters")


@needs_runner
def test_approval_waits_then_runs_and_every_owner_act_is_counted_once():
    calls = []
    reg = registry(calls, approval=True)
    mid = create_mission("x", [{"tool": "gated", "name": "send", "input": {"to": "a"}},
                               {"tool": "ok", "name": "after-send", "input": {}, "after": ["send"]}], caps=CAPS)
    run_until_idle(reg, max_wall_s=30)
    assert calls == []
    assert tuple(q("SELECT state, pause_code FROM missions WHERE id=?", mid)[0]) == ("paused", "owner_needed")
    assert not q("SELECT 1 FROM dead_letters") and not q("SELECT 1 FROM interventions")
    c = connect()
    owner.approve(c, mid, "send")
    owner.message(c, mid, "please hurry")
    c.close()
    run_until_idle(reg, max_wall_s=30)
    assert [k for k, _ in calls] == ["ok", "ok"]
    assert q("SELECT state FROM missions WHERE id=?", mid)[0][0] == "succeeded"
    assert [r[0] for r in q("SELECT kind FROM interventions ORDER BY id")] == ["approval", "message"]
    evs = q("SELECT payload FROM events WHERE kind='intervention'")
    assert len(evs) == 2 and all("hurry" not in e[0] for e in evs)
    assert all(r[0] for r in q("SELECT event_id FROM interventions"))


@needs_runner
def test_fix_and_restart_reopen_a_dead_step_with_fresh_retries():
    calls = []
    reg = registry(calls, flaky=4)
    mid = create_mission("x", [{"tool": "flaky", "name": "f", "input": {"v": 1}, "retries": 1},
                               {"tool": "ok", "name": "g", "input": {}, "after": ["f"]}], caps=CAPS)
    run_until_idle(reg, max_wall_s=30)  # calls 1 and 2 fail
    assert q("SELECT state FROM missions WHERE id=?", mid)[0][0] == "failed"
    c = connect()
    owner.restart(c, mid)  # fresh retries: calls 3 and 4 fail again
    with pytest.raises(owner.OwnerError):
        owner.fix(c, mid, "no-such-step", {})
    c.close()
    run_until_idle(reg, max_wall_s=30)
    assert q("SELECT state FROM missions WHERE id=?", mid)[0][0] == "failed"
    assert len(q("SELECT 1 FROM dead_letters")) == 1  # the row was reopened, not duplicated
    c = connect()
    owner.fix(c, mid, "f", {"v": 2})
    c.close()
    assert q("SELECT resolution FROM dead_letters")[0][0] == "owner_fixed"
    run_until_idle(reg, max_wall_s=30)
    assert q("SELECT state FROM missions WHERE id=?", mid)[0][0] == "succeeded"
    assert [r[0] for r in q("SELECT kind FROM interventions ORDER BY id")] == ["restart", "fix"]
    assert q("SELECT report FROM missions WHERE id=?", mid)[0][0] is None


def test_an_unknown_mission_or_step_is_refused_and_writes_nothing():
    mid = _mission()
    c = connect()
    for fn in (lambda: owner.message(c, "nope", "x"), lambda: owner.approve(c, mid, "zzz"),
               lambda: owner.restart(c, "nope"), lambda: owner.fix(c, mid, "zzz", {})):
        with pytest.raises(owner.OwnerError):
            fn()
    c.close()
    assert not q("SELECT 1 FROM interventions") and not q("SELECT 1 FROM events WHERE kind='intervention'")


def test_caps_and_estimates_are_validated_before_anything_is_stored():
    for bad in ({"tool": "ok", "name": "a", "retries": -1}, {"tool": "ok", "name": "a", "estimate": {"tokens": -1}},
                {"tool": "ok", "name": "a", "estimate": {"bogus": 1}}, {"tool": "ok", "name": "a", "timeout_s": 0}):
        with pytest.raises((ValueError, TypeError)):
            create_mission("x", [bad], caps=CAPS)
    with pytest.raises((ValueError, TypeError, KeyError)):
        create_mission("x", [{"tool": "ok", "name": "a"}])  # a named plan must say its caps
    assert q("SELECT count(*) FROM missions")[0][0] == 0
    mid = create_mission("x", [{"tool": "ok", "input": {}}])  # D55: no caps at all means the default caps
    assert {r[0] for r in q("SELECT resource FROM budgets WHERE mission_id=?", mid)} == {
        "seconds", "tokens", "usd", "attempts"}


# ---------------------------------------------------------------- the watchdog

def test_watchdog_flags_a_silent_step_once_as_unknown_and_never_a_beating_one():
    mid = create_mission("x", [{"tool": "ok", "name": "a", "input": {}, "timeout_s": 2}], caps=CAPS)
    c = connect()
    now = l3.wall_ms()
    c.execute("UPDATE mission_steps SET state='intent', fence=1, heartbeat_ms=?, lease_until_ms=? WHERE mission_id=?",
              (now, now + 60_000, mid))
    assert heartbeat.scan(c, now_ms=now + 1000) == []  # 1 s of silence is inside timeout_s
    found = heartbeat.scan(c, now_ms=now + 3000)
    assert [f["mission_id"] for f in found] == [mid]
    assert heartbeat.scan(c, now_ms=now + 9000) == []  # once per episode
    row = c.execute("SELECT state, fence FROM mission_steps WHERE mission_id=?", (mid,)).fetchone()
    assert (row["state"], row["fence"]) == ("unknown", 2)
    assert c.execute("SELECT count(*) FROM events WHERE kind='heartbeat_stuck'").fetchone()[0] == 1
    c.close()
    assert db  # module imported for the fixture's env
