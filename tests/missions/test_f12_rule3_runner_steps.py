"""F12 rule-3 strengthening: claim, recovery, the execute flow, budgets and mission settling in tanishi.missions.runner.

Names: tanishi.missions.runner. A temp Core State, a fake registry and a fake heartbeat thread. No process, no sleep.
"""
# ruff: noqa: F811, RUF059, PLC3002
import json
import types

import pytest
from f12_rule3_kit import FakeBeat, FakeReg, FakeTime, world  # noqa: F401

from tanishi.core_state import events, l3
from tanishi.missions import budget, policy
from tanishi.missions.store import tx

runner = __import__("importlib").import_module("tanishi.missions.runner")
VER = l3.Verification(ok=True, checked="c", evidence={"e": 1}, at="T")
CAPS = {"seconds": 100, "tokens": 1000, "usd": 1.0, "attempts": 50}


def claim_first(world, steps=None, registry=None, **kw):
    mid = world.mission(steps, **kw)
    r = world.open(registry)
    return r, r._claim(), mid


def srow(world, sid):
    return world.q("SELECT * FROM mission_steps WHERE id=?", sid)[0]


def mrow(world, mid):
    return world.q("SELECT * FROM missions WHERE id=?", mid)[0]


def kinds(world, kind, mid=None):
    sql = "SELECT * FROM events WHERE kind=?" + (" AND session_id=?" if mid else "") + " ORDER BY id"
    return world.q(sql, *((kind, mid) if mid else (kind,)))


def graph_steps(*specs):
    return [{"tool": "c", "name": n, "input": {}, **({"after": a} if a else {}), **extra} for n, a, extra in specs]


# ================================================================ _claim


def test_claim_leases_the_first_ready_step_and_starts_the_mission(world):
    mid = world.mission([{"capability": "one", "input": {"n": 1}, "brain": "claude-plan", "personal": False},
                         {"capability": "two"}, {"capability": "three"}], caps=CAPS)
    r = world.open(lease_ms=4000)
    before = l3.wall_ms()
    step = r._claim()
    assert not r.conn.in_transaction
    assert (step.seq, step.capability, step.input, step.fence, step.attempt, step.brain, step.personal, step.node_id,
            step.mission_id) == (0, "one", {"n": 1}, 1, 1, "claude-plan", False, None, mid)
    assert step.policy == policy.Policy() and step.model is None
    row = srow(world, step.id)
    assert (row["state"], row["lease_owner"], row["fence"], row["attempt"]) == ("claimed", r.owner, 1, 1)
    assert before + 4000 <= row["lease_until_ms"] <= l3.wall_ms() + 4000 and row["heartbeat_ms"] >= before
    assert row["idem_key"] == step.idem_key and row["updated_at"]
    m = mrow(world, mid)
    assert m["state"] == "running" and m["started_at"] and m["finished_at"] is None and m["report"] is None
    ev = kinds(world, "mission_state", mid)
    assert len(ev) == 1 and json.loads(ev[0]["payload"]) == {
        "mission_id": mid, "from": "pending", "to": "running", "pause_code": None, "reason": None}
    assert r._claim() is None  # step 0 is live; the others wait for it
    assert not r.conn.in_transaction


def test_claim_goes_in_order_and_does_not_restart_a_running_mission(world):
    mid = world.mission([{"capability": "a"}, {"capability": "b"}])
    r = world.open()
    first = r._claim()
    r._commit_done(first, {}, VER, ("claimed",))
    second = r._claim()
    assert second.seq == 1 and second.capability == "b"
    assert len(kinds(world, "mission_state", mid)) == 1  # already running: no second transition


def test_claim_takes_a_step_whose_lease_ran_out_and_nothing_else(world):
    r, step, _ = claim_first(world)
    assert r._claim() is None
    r.conn.execute("UPDATE mission_steps SET lease_until_ms=?", (l3.wall_ms() - 1,))
    again = world.open()._claim()
    assert again.id == step.id and (again.fence, again.attempt) == (2, 2)


def test_claim_ignores_a_mission_that_is_not_pending_or_running(world):
    mid = world.mission()
    r = world.open()
    for state in ("paused", "failed", "cancelled", "succeeded"):
        r.conn.execute("UPDATE missions SET state=?, pause_code=NULL WHERE id=?", (state, mid)) if state != "paused" \
            else r.conn.execute("UPDATE missions SET state='paused', pause_code='other' WHERE id=?", (mid,))
        assert r._claim() is None, state


def test_claim_follows_the_plan_dependencies(world):
    world.mission(graph_steps(("a", None, {}), ("b", ["a"], {}), ("c", None, {})))
    r = world.open()
    a = r._claim()
    assert a.node_id and a.capability == "c"
    c = r._claim()  # b waits for a; c does not
    assert c.seq == 2
    assert r._claim() is None
    r._commit_done(a, {}, VER, ("claimed",))
    b = r._claim()
    assert b.seq == 1 and b.policy.timeout_s is None


# ================================================================ _mission_state


def test_mission_state_transitions_write_the_row_and_the_event(world):
    mid = world.mission([{"capability": "a"}, {"capability": "b"}])
    r = world.open()
    with tx(r.conn):
        r._mission_state(mid, "pending", "running", started=True)
    m = mrow(world, mid)
    assert m["state"] == "running" and m["started_at"] and m["finished_at"] is None and m["report"] is None
    started = m["started_at"]
    with tx(r.conn):
        r._mission_state(mid, "running", "paused", pause_code="owner_needed", reason="because")
    m = mrow(world, mid)
    assert (m["state"], m["pause_code"], m["pause_reason"], m["finished_at"], m["started_at"]) == (
        "paused", "owner_needed", "because", None, started)
    report = json.loads(m["report"])
    assert set(report) == {"did", "not_done", "why"} and len(report["not_done"]) == 2
    with tx(r.conn):
        r._mission_state(mid, "paused", "running")
    m = mrow(world, mid)
    assert (m["state"], m["pause_code"], m["pause_reason"], m["report"], m["started_at"]) == (
        "running", None, None, None, started)
    ev = [json.loads(e["payload"]) for e in kinds(world, "mission_state", mid)]
    assert ev[1] == {"mission_id": mid, "from": "running", "to": "paused", "pause_code": "owner_needed",
                     "reason": "because"}


def test_mission_state_finishes_and_keeps_or_replaces_the_report(world):
    mid = world.mission()
    r = world.open()
    with tx(r.conn):
        r._mission_state(mid, "pending", "failed", reason="x")
    m = mrow(world, mid)
    assert m["state"] == "failed" and m["finished_at"] and m["report"] and m["started_at"] is None
    stamp, kept = m["finished_at"], m["report"]
    mid2 = world.mission()
    with tx(r.conn):
        r._mission_state(mid2, "pending", "cancelled")
    m2 = mrow(world, mid2)
    assert m2["finished_at"] and m2["report"]
    mid3 = world.mission()
    with tx(r.conn):
        r._mission_state(mid3, "pending", "succeeded", report=l3.MissionReport(did=("d",), why="w"))
    m3 = mrow(world, mid3)
    assert m3["state"] == "succeeded" and m3["finished_at"] and m3["report"] is None  # succeeded clears it
    mid4 = world.mission()
    given = l3.MissionReport(did=("a",), not_done=("b",), why="because")
    with tx(r.conn):
        r._mission_state(mid4, "pending", "pending", report=given)
    assert json.loads(mrow(world, mid4)["report"]) == {"did": ["a"], "not_done": ["b"], "why": "because"}
    assert mrow(world, mid4)["finished_at"] is None
    with tx(r.conn):
        r._mission_state(mid4, "pending", "pending")  # no report given: the stored one stays
    assert json.loads(mrow(world, mid4)["report"])["why"] == "because"
    assert (stamp, kept) == (mrow(world, mid)["finished_at"], mrow(world, mid)["report"])


# ================================================================ _foreign_live


def test_foreign_live_sees_only_another_runners_live_lease(world):
    mid = world.mission()
    mine = world.open()
    step = mine._claim()
    assert mine._foreign_live() is False  # my own lease
    other = world.open()
    assert other._foreign_live() is True
    mine.conn.execute("UPDATE mission_steps SET lease_until_ms=?", (l3.wall_ms() - 1,))
    assert other._foreign_live() is False  # expired
    mine.conn.execute("UPDATE mission_steps SET lease_until_ms=?", (l3.wall_ms() + 60000,))
    mine.conn.execute("UPDATE missions SET state='paused', pause_code='other' WHERE id=?", (mid,))
    assert other._foreign_live() is False  # its mission is not running
    mine.conn.execute("UPDATE missions SET state='running', pause_code=NULL WHERE id=?", (mid,))
    mine.conn.execute("UPDATE mission_steps SET state='intent' WHERE id=?", (step.id,))
    assert other._foreign_live() is True
    mine.conn.execute("UPDATE mission_steps SET state='unknown' WHERE id=?", (step.id,))
    assert other._foreign_live() is True
    mine.conn.execute("UPDATE mission_steps SET state='ready' WHERE id=?", (step.id,))
    assert other._foreign_live() is False


# ================================================================ _recover


class Adapter:
    """A service that knows which idempotency keys it has seen."""

    def __init__(self, seen=(), cannot=False):
        self.seen, self.cannot = set(seen), cannot

    def lookup(self, key):
        if self.cannot:
            return {"status": "cannot_tell"}
        return {"status": "done", "output": {"r": key[:4]}, "evidence": {"seen": True}} if key in self.seen \
            else {"status": "absent"}


def _stuck(world, adapters, n=1, state="intent", lease=0):
    mids = [world.mission([{"capability": "svc"}]) for _ in range(n)]
    r = world.open(adapters=adapters)
    steps = []
    for _ in range(n):
        s = r._claim()
        steps.append(s)
        r.conn.execute("UPDATE mission_steps SET state=?, lease_until_ms=? WHERE id=?", (state, lease, s.id))
    return r, steps, mids


def test_recover_resolves_every_expired_step_and_counts_them(world):
    reg = FakeReg()
    r, steps, _ = _stuck(world, None, n=3)
    r.registry, r.adapters = reg, {"svc": Adapter({steps[0].idem_key})}
    r.lease_ms = 9000
    assert r._recover() == 3
    rows = [srow(world, s.id) for s in steps]
    assert [x["state"] for x in rows] == ["done", "ready", "ready"]
    assert rows[0]["fence"] == 2 and rows[0]["attempt"] == 2
    assert len(kinds(world, "step_unknown")) == 3
    assert json.loads(rows[0]["output"]) == {"r": steps[0].idem_key[:4]}
    assert r._recover() == 0


def test_recover_counts_one_as_one_and_leaves_a_live_lease_alone(world):
    r, steps, _ = _stuck(world, {"svc": Adapter()}, n=1)
    assert r._recover() == 1
    r2, steps2, _ = _stuck(world, {"svc": Adapter()}, n=1, lease=l3.wall_ms() + 60000)
    assert r2._recover() == 0 and srow(world, steps2[0].id)["state"] == "intent"


def test_recover_takes_unknown_steps_too_and_sets_the_lease_for_the_resolve(world):
    r, steps, _ = _stuck(world, {"svc": Adapter()}, state="unknown")
    seen = {}

    def spy(step):
        seen["row"] = srow(world, step.id)
        seen["step"] = step

    r._resolve = spy
    before = l3.wall_ms()
    assert r._recover() == 1
    row = seen["row"]
    assert (row["state"], row["lease_owner"], row["fence"], row["attempt"]) == ("unknown", r.owner, 2, 2)
    assert before + r.lease_ms <= row["lease_until_ms"] <= l3.wall_ms() + r.lease_ms
    assert seen["step"].fence == 2 and seen["step"].id == steps[0].id


def test_recover_passes_a_fence_up_and_quarantines_any_other_failure(world):
    r, steps, _ = _stuck(world, {"svc": Adapter()}, n=2)
    calls = []

    def resolve(step):
        calls.append(step.id)
        if step.id == steps[0].id:
            raise RuntimeError("could not resolve")

    r._resolve = resolve
    assert r._recover() == 2
    assert calls == [steps[0].id, steps[1].id]
    assert srow(world, steps[0].id)["state"] == "paused"  # quarantined; the next one was still looked at
    r2, steps2, _ = _stuck(world, {"svc": Adapter()})

    def fenced(step):
        raise runner.Fenced(step)

    r2._resolve = fenced
    with pytest.raises(runner.Fenced):
        r2._recover()


# ================================================================ _execute


class Script:
    """Stubs for the parts _execute calls, logging to one list; the DB writes of _execute itself stay real."""

    def __init__(self, world, monkeypatch, *, act=("ok", ({}, None)), reg=None, steps=None, **kw):
        self.log = []
        self.reg = reg or FakeReg()
        self.reg.add("c")
        self.r, self.step, self.mid = claim_first(world, steps, self.reg, **kw)
        r = self.r
        self.act_result = act
        self.clock = FakeTime()
        monkeypatch.setattr(runner, "time", self.clock)

        def act_fn(step):
            self.log.append(("act", srow(world, step.id)["state"]))
            self.clock.now += 2.5
            return self.act_result

        monkeypatch.setattr(r, "_act", act_fn)
        monkeypatch.setattr(r, "_point", lambda name, step: self.log.append(("point", name)))
        monkeypatch.setattr(r, "_watch", lambda step: self.log.append("watch"))
        monkeypatch.setattr(r, "_close_hold", lambda *a: self.log.append(("close_hold", *a[1:])))
        for name in ("_finish_ok", "_pause_for_approval", "_fail", "_to_unknown", "_resolve"):
            monkeypatch.setattr(r, name, (lambda n: lambda *a, **k: self.log.append((n, *a[1:], k)))(name))


def test_execute_runs_the_whole_sequence_in_order(world, monkeypatch):
    s = Script(world, monkeypatch, act=("ok", ({"o": 1}, None)))
    s.r._execute(s.step)
    names = [x for x in s.log if isinstance(x, tuple) and x[0] == "point"]
    assert [n[1] for n in names] == ["after_claim", "after_intent", "after_recheck", "after_act"]
    assert ("act", "intent") in s.log
    hold = next(x for x in s.log if isinstance(x, tuple) and x[0] == "close_hold")
    assert hold[2:] == ("ok", ({"o": 1}, None), 2.5) and "attempts" in hold[1]
    assert s.log.index("watch") < s.log.index(("point", "after_intent")) < s.log.index(("act", "intent"))
    assert ("point", "after_act") == [x for x in s.log if isinstance(x, tuple) and x[0] == "point"][-1]
    fin = next(x for x in s.log if isinstance(x, tuple) and x[0] == "_finish_ok")
    assert fin[1:3] == ({"o": 1}, None)
    row = srow(world, s.step.id)
    assert row["state"] == "intent" and row["lease_until_ms"] > l3.wall_ms()
    ev = kinds(world, "step_intent", s.mid)
    assert len(ev) == 1 and json.loads(ev[0]["payload"])["step_id"] == s.step.id


def test_execute_fails_a_step_whose_capability_is_not_registered(world, monkeypatch):
    s = Script(world, monkeypatch)
    s.r.registry.tools.clear()
    s.r._execute(s.step)
    assert s.log[0] == ("point", "after_claim")
    fail = s.log[1]
    assert fail[0] == "_fail" and fail[1:3] == (("claimed",), "no_contract")
    assert fail[3] == "no capability named c is registered"
    assert len(s.log) == 2 and kinds(world, "step_intent") == []


def test_execute_pauses_for_an_approval_only_a_plain_tool_that_asks_and_was_not_approved(world, monkeypatch):
    s = Script(world, monkeypatch)
    s.reg.tools["c"].requires_approval = True
    s.r._execute(s.step)
    assert s.log[:3] == [("point", "after_claim"), "watch", ("_pause_for_approval", ("claimed",), {})]
    assert len(s.log) == 3
    for contracted, approved, asks in ((True, False, True), (False, True, True), (False, False, False)):
        s = Script(world, monkeypatch)
        s.reg.tools["c"].requires_approval = asks
        if contracted:
            s.reg.contracts["c"] = types.SimpleNamespace(contract=types.SimpleNamespace(name="c"))
        s.step.policy.approved = approved
        s.r._execute(s.step)
        assert "_pause_for_approval" not in [x[0] for x in s.log if isinstance(x, tuple)], (contracted, approved, asks)
        assert ("act", "intent") in s.log


def test_execute_treats_a_tool_without_the_flag_as_not_asking(world, monkeypatch):
    s = Script(world, monkeypatch)
    s.reg.tools["c"] = types.SimpleNamespace(handler=lambda **k: 1, timeout_override=0)
    s.r._execute(s.step)
    assert ("act", "intent") in s.log


def test_execute_stops_when_a_cap_refuses_the_attempt(world, monkeypatch):
    s = Script(world, monkeypatch)
    monkeypatch.setattr(s.r, "_reserve", lambda step: None)
    s.r._execute(s.step)
    assert s.log == [("point", "after_claim"), "watch"]
    assert srow(world, s.step.id)["state"] == "claimed"


def test_execute_plan_limit_pauses_the_mission_and_returns_the_attempt(world, monkeypatch):
    s = Script(world, monkeypatch, act=("plan_limit", "the plan limit"))
    s.r._execute(s.step)
    row = srow(world, s.step.id)
    assert (row["state"], row["attempt"], row["lease_owner"], row["lease_until_ms"]) == ("ready", 0, None, 0)
    m = mrow(world, s.mid)
    assert (m["state"], m["pause_code"], m["pause_reason"]) == ("paused", "plan_limit", "the plan limit")
    assert [x[0] for x in s.log if isinstance(x, tuple) and x[0].startswith("_")] == []


def test_execute_plan_limit_leaves_an_already_paused_mission_alone(world, monkeypatch):
    s = Script(world, monkeypatch, act=("plan_limit", "limit"))
    s.r.conn.execute("UPDATE missions SET state='paused', pause_code='owner_needed', pause_reason='first' WHERE id=?",
                     (s.mid,))
    s.r._execute(s.step)
    assert (mrow(world, s.mid)["pause_code"], mrow(world, s.mid)["pause_reason"]) == ("owner_needed", "first")
    assert len(kinds(world, "mission_state", s.mid)) == 1  # the claim's, nothing after


@pytest.mark.parametrize("kind,data,expect", [
    ("needs_approval", "waiting", ("_pause_for_approval", ("intent",), {})),
    ("verify_failed", "x" * 400, ("_fail", ("intent",), "verify_failed", ("verification failed: " + "x" * 400)[:300], {})),
    ("verify_failed", "bad", ("_fail", ("intent",), "verify_failed", "verification failed: bad", {})),
    ("denied", "the warden said no", ("_fail", ("intent",), "warden_denied", "the warden said no", {}))])
def test_execute_routes_each_outcome(world, monkeypatch, kind, data, expect):
    s = Script(world, monkeypatch, act=(kind, data))
    s.r._execute(s.step)
    assert s.log[-1] == expect and len(ev := [x for x in s.log if isinstance(x, tuple) and x[0].startswith("_")]) == 1, ev


def test_execute_an_unknown_outcome_is_looked_up_never_rerun(world, monkeypatch):
    s = Script(world, monkeypatch, act=("unknown", "boom"))
    s.r._execute(s.step)
    assert [x[0] for x in s.log if isinstance(x, tuple) and x[0].startswith("_")] == ["_to_unknown", "_resolve"]
    for other in ("weird", "", "ok2"):
        s = Script(world, monkeypatch, act=(other, "?"))
        s.r._execute(s.step)
        assert [x[0] for x in s.log if isinstance(x, tuple) and x[0].startswith("_")] == ["_to_unknown", "_resolve"]


def _retry_loop(world, monkeypatch, steps=None, kind="clean", limit=20):
    """Claim and execute until the step stops coming back. Returns how many acts it got."""
    reg = FakeReg()
    reg.add("c")
    mid = world.mission(steps)
    r = world.open(reg)
    acts = []
    monkeypatch.setattr(r, "_act", lambda step: acts.append(step.attempt) or (kind, "it failed"))
    monkeypatch.setattr(r, "_watch", lambda step: None)
    for _ in range(limit):
        step = r._claim()
        if step is None:
            break
        r._execute(step)
    return r, mid, acts


def test_a_clean_failure_is_retried_up_to_the_default_number_of_acts(world, monkeypatch):
    r, mid, acts = _retry_loop(world, monkeypatch)
    assert len(acts) == 3
    row = world.q("SELECT * FROM mission_steps")[0]
    dead = world.q("SELECT * FROM dead_letters")[0]
    assert row["state"] == "failed" and (dead["reason_code"], dead["reason"], dead["attempts"]) == (
        "retries_exhausted", "it failed", 3)
    r2 = world.open(FakeReg(), max_acts=2)
    assert r2.max_acts == 2


def test_a_not_sent_failure_counts_as_an_act_too(world, monkeypatch):
    r, mid, acts = _retry_loop(world, monkeypatch, kind="not_sent")
    assert len(acts) == 3 and world.q("SELECT state FROM mission_steps")[0][0] == "failed"


@pytest.mark.parametrize("retries,acts", [(0, 1), (1, 2), (2, 3), (4, 5)])
def test_a_step_policy_sets_how_many_acts_it_gets(world, monkeypatch, retries, acts):
    steps = graph_steps(("a", None, {"retries": retries}))
    _, _, seen = _retry_loop(world, monkeypatch, steps)
    assert len(seen) == acts


def test_retries_are_counted_from_the_base_the_owner_set(world, monkeypatch):
    steps = graph_steps(("a", None, {"retries": 1}))
    reg = FakeReg()
    reg.add("c")
    world.mission(steps)
    r = world.open(reg)
    node = world.q("SELECT goal_id FROM plan_nodes")[0][0]
    r.conn.execute("UPDATE plan_nodes SET commitment=? WHERE goal_id=?",
                   (json.dumps({"approved": False, "base": 1, "retries": 1}), node))
    for i in range(1, 3):  # two earlier acts, before the owner reset the count
        with tx(r.conn):
            events.append(r.conn, "step_intent", {"step_id": 1}, "t", None)
    acts = []
    monkeypatch.setattr(r, "_act", lambda step: acts.append(1) or ("clean", "no"))
    monkeypatch.setattr(r, "_watch", lambda step: None)
    for _ in range(10):
        step = r._claim()
        if step is None:
            break
        r._execute(step)
    assert len(acts) == 1  # calls 3 (2 earlier + this one) minus base 1 = 2, not below the limit of 2


# ================================================================ _watch, _pause_for_approval


def test_watch_records_the_timeout_and_tells_the_heartbeat(world):
    reg = FakeReg()
    reg.add("c", timeout_override=7)
    mid = world.mission(graph_steps(("a", None, {})))
    r = world.open(reg)
    step = r._claim()
    r._watch(step)
    assert len(FakeBeat.made) == 1 and FakeBeat.made[0].db_path == world.db_path and FakeBeat.made[0].lease_ms == 5000
    assert FakeBeat.made[0].watched == [(step.id, step.fence, 7.0)]
    assert step.policy.timeout_s == 7.0
    node = world.q("SELECT commitment FROM plan_nodes")[0][0]
    assert json.loads(node)["timeout_s"] == 7.0
    r._watch(step)  # the timeout is already recorded: no second write, and the same worker
    assert len(FakeBeat.made) == 1 and len(FakeBeat.made[0].watched) == 2
    assert len(world.q("SELECT * FROM events WHERE kind='step_policy'")) == 0
    assert mid


def test_watch_on_a_plain_step_records_a_policy_event(world):
    reg = FakeReg()
    reg.add("c", timeout_override=0)
    r, step, mid = claim_first(world, registry=reg)
    r._watch(step)
    assert step.policy.timeout_s == 120.0
    ev = kinds(world, "step_policy", mid)
    assert len(ev) == 1 and json.loads(ev[0]["payload"])["policy"]["timeout_s"] == 120.0
    assert FakeBeat.made[0].watched == [(step.id, step.fence, 120.0)]


def test_pause_for_approval_parks_the_step_without_charging_an_attempt(world):
    r, step, mid = claim_first(world)
    r._pause_for_approval(step, ("claimed",))
    row = srow(world, step.id)
    assert (row["state"], row["attempt"], row["lease_owner"], row["lease_until_ms"]) == ("paused", 0, None, 0)
    assert json.loads(row["error"]) == {"kind": "needs_approval", "message": "waiting for the owner's approval"}
    ev = json.loads(kinds(world, "step_paused", mid)[0]["payload"])
    assert ev["reason"] == "waiting for the owner's approval" and ev["attempt"] == 0 and ev["step_id"] == step.id
    assert ev["fence"] == step.fence


# ================================================================ _reserve, _drop_for_budget, _close_hold


def _holds(world):
    return {(x["resource"], x["amount"], x["state"]) for x in world.q("SELECT * FROM budget_reservations")}


def test_reserve_holds_one_attempt_and_the_estimate_and_nothing_else(world):
    r, step, mid = claim_first(world, caps={**CAPS, "brain_calls": 5})
    hold = r._reserve(step)
    assert set(hold) == {"attempts"} and _holds(world) == {("attempts", 1.0, "held")}
    step.policy.estimate = {"tokens": 5, "usd": 0.25, "seconds": 2.0, "brain_calls": 1}
    hold = r._reserve(step)
    assert set(hold) == {"attempts", "tokens", "usd", "seconds", "brain_calls"}
    assert {(a, b) for a, b, _ in _holds(world)} >= {("tokens", 5.0), ("usd", 0.25), ("seconds", 2.0),
                                                     ("brain_calls", 1.0)}
    step.policy.estimate = {"tokens": 3}
    r._reserve(step)
    assert len(world.q("SELECT * FROM budget_reservations WHERE amount=3")) == 1


def test_reserve_with_no_caps_at_all_holds_nothing(world):
    r, step, mid = claim_first(world)
    r.conn.execute("DELETE FROM budgets")
    assert r._reserve(step) == {} and world.q("SELECT * FROM budget_reservations") == []


def test_reserve_drops_a_step_the_cap_would_not_allow(world):
    r, step, mid = claim_first(world, caps={**CAPS, "tokens": 10})
    step.policy.estimate = {"tokens": 50}
    assert r._reserve(step) is None
    row = srow(world, step.id)
    assert (row["state"], row["attempt"], row["lease_owner"], row["lease_until_ms"]) == ("dropped", 0, None, 0)
    err = json.loads(row["error"])
    assert err["kind"] == "budget"
    assert err["message"].startswith("not run: the tokens cap would be exceeded (the tokens cap would be exceeded:")
    assert "; it was called" not in err["message"]
    ev = json.loads(kinds(world, "step_dropped", mid)[0]["payload"])
    assert ev == {"step_id": step.id, "mission_id": mid, "seq": 0, "capability": "c", "reason": err["message"]}
    assert world.q("SELECT * FROM dead_letters") == []


def test_reserve_names_how_often_the_step_was_called_before(world):
    r, step, mid = claim_first(world, caps={**CAPS, "usd": 0.5})
    with tx(r.conn):
        events.append(r.conn, "step_intent", {"step_id": step.id}, "t", mid)
        events.append(r.conn, "step_intent", {"step_id": step.id}, "t", mid)
    step.policy.estimate = {"usd": 0.9}
    assert r._reserve(step) is None
    msg = json.loads(srow(world, step.id)["error"])["message"]
    assert msg.startswith("not run: the usd (money, cost) cap would be exceeded (") and msg.endswith(
        "; it was called 2 time(s) before")


def test_reserve_refuses_a_step_with_a_zero_estimate_once_a_cap_is_spent(world):
    r, step, mid = claim_first(world)
    r.conn.execute("UPDATE budgets SET spent = cap + 5 WHERE resource='tokens'")
    assert r._reserve(step) is None
    assert "cap is already used up" in json.loads(srow(world, step.id)["error"])["message"]


def test_the_reason_for_a_dropped_step_is_clipped_to_four_hundred(world, monkeypatch):
    r, step, mid = claim_first(world)

    def refuse(*a, **k):
        raise budget.BudgetExceeded("r" * 500, "m" * 500)

    monkeypatch.setattr(runner.budget, "reserve", refuse)
    assert r._reserve(step) is None
    assert len(json.loads(srow(world, step.id)["error"])["message"]) == 400


def test_a_dropped_plan_step_drops_its_node_too(world):
    r, step, mid = claim_first(world, graph_steps(("a", None, {})))
    assert step.node_id
    r._drop_for_budget(step, "no money")
    node = world.q("SELECT * FROM plan_nodes")[0]
    assert (node["state"], node["drop_reason"]) == ("dropped", "no money")
    assert srow(world, step.id)["finished_at"]
    r2, step2, _ = claim_first(world)
    r2._drop_for_budget(step2, "plain")
    assert world.q("SELECT state FROM plan_nodes")[0][0] == "dropped" and len(world.q("SELECT * FROM plan_nodes")) == 1


def _hold_and_close(world, *, estimate=None, kind="ok", data=({}, None), took=0.0, cost=None):
    r, step, mid = claim_first(world, caps={**CAPS, "brain_calls": 5})
    step.policy.estimate = estimate or {}
    hold = r._reserve(step)
    r._cost = cost
    r._close_hold(step, hold, kind, data, took)
    spent = {x["resource"]: x["spent"] for x in world.q("SELECT * FROM budgets WHERE mission_id=?", mid)}
    reserved = {x["resource"]: x["reserved"] for x in world.q("SELECT * FROM budgets WHERE mission_id=?", mid)}
    return r, spent, reserved


def test_close_hold_without_a_hold_does_nothing(world):
    r, step, mid = claim_first(world)
    r._cost = {"tokens": 5}
    r._close_hold(step, {}, "ok", ({"usage": {"tokens": 9}}, None), 3.0)
    assert {x["spent"] for x in world.q("SELECT * FROM budgets")} == {0.0}
    assert r._cost == {"tokens": 5}


@pytest.mark.parametrize("kind", ["denied", "plan_limit", "needs_approval"])
def test_close_hold_gives_back_a_call_that_never_reached_the_tool(world, kind):
    r, spent, reserved = _hold_and_close(world, estimate={"tokens": 5}, kind=kind, took=4.0)
    assert set(spent.values()) == {0.0} and set(reserved.values()) == {0.0}
    assert {s for _, _, s in _holds(world)} == {"released"}


def test_close_hold_charges_the_estimate_and_the_time_and_no_more(world):
    r, spent, reserved = _hold_and_close(world, estimate={"tokens": 5, "usd": 0.25, "seconds": 2.0}, took=0.5)
    assert spent["tokens"] == 5 and spent["usd"] == 0.25 and spent["seconds"] == 2.0 and spent["attempts"] == 1
    assert spent["brain_calls"] == 0 and set(reserved.values()) == {0.0}
    r, spent, _ = _hold_and_close(world, estimate={"seconds": 2.0}, took=7.5)
    assert spent["seconds"] == 7.5


def test_close_hold_never_charges_less_than_the_estimate_but_charges_unreserved_time(world):
    _, spent, _ = _hold_and_close(world, estimate={}, took=0.5)
    assert spent["tokens"] == 0 and spent["usd"] == 0 and spent["brain_calls"] == 0
    assert spent["seconds"] == 0.5 and spent["attempts"] == 1
    _, spent, _ = _hold_and_close(world, estimate={}, took=0.0)
    assert spent["seconds"] == 0.0


def test_close_hold_a_result_can_only_raise_the_charge(world):
    usage = {"tokens": 40, "usd": 0.5, "seconds": 9.0, "brain_calls": 2}
    _, spent, _ = _hold_and_close(world, estimate={"tokens": 5}, data=({"usage": usage}, None))
    assert spent["tokens"] == 40 and spent["usd"] == 0.5 and spent["seconds"] == 9.0 and spent["brain_calls"] == 2
    _, spent, _ = _hold_and_close(world, estimate={"tokens": 50}, data=({"usage": {"tokens": 1}}, None))
    assert spent["tokens"] == 50
    _, spent, _ = _hold_and_close(world, estimate={}, cost={"tokens": 7, "usd": 0.125})
    assert spent["tokens"] == 7 and spent["usd"] == 0.125
    r, spent, _ = _hold_and_close(world, estimate={}, cost={"tokens": 7})
    assert r._cost is None


def test_close_hold_distrusts_odd_numbers_in_a_result(world):
    for bad in (True, "9", float("nan"), float("inf"), -3, None, [1]):
        _, spent, _ = _hold_and_close(world, estimate={}, data=({"usage": {"tokens": bad, "usd": bad}}, None))
        assert spent["tokens"] == 0 and spent["usd"] == 0, bad
    _, spent, _ = _hold_and_close(world, estimate={}, data=({"usage": {"usd": 0.5, "tokens": 0}}, None))
    assert spent["usd"] == 0.5


def test_close_hold_reads_usage_only_from_a_successful_result(world):
    usage = ({"usage": {"tokens": 99}}, None)
    for kind in ("clean", "unknown", "verify_failed"):
        _, spent, _ = _hold_and_close(world, estimate={}, kind=kind, data=usage)
        assert spent["tokens"] == 0, kind
    _, spent, _ = _hold_and_close(world, estimate={}, kind="ok", data=("text", None))
    assert spent["tokens"] == 0
    _, spent, _ = _hold_and_close(world, estimate={}, kind="ok", data=(["x"], None))
    assert spent["tokens"] == 0
    _, spent, _ = _hold_and_close(world, estimate={}, kind="ok", data=(None, {"usage": {"tokens": 5}}))
    assert spent["tokens"] == 0
    _, spent, _ = _hold_and_close(world, estimate={}, kind="ok", data=({"no": "usage"}, None))
    assert spent["tokens"] == 0 and spent["seconds"] == 0


# ================================================================ _contracted and _entry_of


def _entries():
    return {"tool.name": types.SimpleNamespace(contract=types.SimpleNamespace(name="cap.name")),
            "other.tool": types.SimpleNamespace(contract=types.SimpleNamespace(name="other.cap")),
            "bare": types.SimpleNamespace()}


def test_contracted_by_tool_name_or_contract_name(world):
    reg = FakeReg()
    reg.contracts = _entries()
    r = world.runner(reg)
    assert r._contracted("tool.name") and r._contracted("cap.name") and r._contracted("bare")
    assert r._contracted("other.cap") and not r._contracted("nothing")
    del reg.contracts["bare"]
    assert not r._contracted("bare")
    r.registry = object()
    assert r._contracted("tool.name") is False
    r.registry = types.SimpleNamespace(contracts=None)
    assert r._contracted("x") is False
    reg.contracts = {"k": types.SimpleNamespace()}  # an entry with no contract attached
    r.registry = reg
    assert r._contracted("other") is False


def test_entry_of_finds_by_key_then_by_contract_name(world):
    reg = FakeReg()
    reg.contracts = {k: v for k, v in _entries().items() if k != "bare"}
    r = world.runner(reg)
    assert r._entry_of("tool.name") is reg.contracts["tool.name"]
    assert r._entry_of("other.cap") is reg.contracts["other.tool"]
    assert r._entry_of("cap.name") is reg.contracts["tool.name"]
    assert r._entry_of("nothing") is None
    r.registry = object()
    assert r._entry_of("x") is None
    r.registry = types.SimpleNamespace(contracts=None)
    assert r._entry_of("x") is None


# ================================================================ settling a mission


def _settle_setup(world, steps, **kw):
    mid = world.mission(steps, **kw)
    r = world.open()
    return r, mid


def _set(world, r, mid, **states):
    for seq, (state, error) in states.items():
        sid = world.q("SELECT id FROM mission_steps WHERE mission_id=? AND seq=?", mid, int(seq[1:]))[0][0]
        if state == "done":
            r.conn.execute("UPDATE mission_steps SET state='done', verification=?, output='{}', lease_owner=NULL "
                           "WHERE id=?", (json.dumps({"ok": True, "checked": "c", "evidence": {}, "at": "t"}), sid))
        elif state == "failed":
            r.conn.execute("UPDATE mission_steps SET state='failed', error=?, finished_at='t' WHERE id=?",
                           (json.dumps({"kind": "x"}), sid))
            r.conn.execute("INSERT INTO dead_letters(mission_id, step_id, capability, reason_code, reason, attempts, "
                           "last_error, created_at) VALUES (?,?,?,?,?,?,?,?)",
                           (mid, sid, "c", "x", "y", 1, "{}", "t"))
        elif state == "dropped":
            r.conn.execute("UPDATE mission_steps SET state='dropped', error=?, finished_at='t' WHERE id=?",
                           (error, sid))
        else:
            r.conn.execute("UPDATE mission_steps SET state=?, lease_until_ms=?, lease_owner='x', error=? WHERE id=?",
                           (state, l3.wall_ms() + 60000 if state in ("claimed", "intent", "unknown") else 0,
                            error, sid))


def test_settle_succeeds_a_mission_whose_steps_are_all_done_or_dropped(world):
    r, mid = _settle_setup(world, [{"capability": "a"}, {"capability": "b"}, {"capability": "c"}])
    r.conn.execute("UPDATE missions SET state='running' WHERE id=?", (mid,))
    _set(world, r, mid, s0=("done", None), s1=("dropped", None), s2=("done", None))
    r._settle(mid)
    m = mrow(world, mid)
    assert m["state"] == "succeeded" and m["finished_at"] and m["report"] is None
    ev = json.loads(kinds(world, "mission_state", mid)[-1]["payload"])
    assert (ev["from"], ev["to"]) == ("running", "succeeded")


def test_settle_leaves_a_mission_that_can_still_move(world):
    r, mid = _settle_setup(world, [{"capability": "a"}, {"capability": "b"}])
    _set(world, r, mid, s0=("done", None))
    r._settle(mid)
    assert mrow(world, mid)["state"] == "pending" and kinds(world, "mission_state", mid) == []
    for state in ("claimed", "intent", "unknown"):
        r, mid = _settle_setup(world, [{"capability": "a"}, {"capability": "b"}])
        _set(world, r, mid, s0=(state, None))
        r._settle(mid)
        assert mrow(world, mid)["state"] == "pending", state


@pytest.mark.parametrize("in_flight", ["claimed", "intent", "unknown"])
@pytest.mark.parametrize("other", ["paused", "failed", "done"])
def test_settle_waits_while_any_step_is_in_flight(world, in_flight, other):
    r, mid = _settle_setup(world, graph_steps(("a", None, {}), ("b", None, {})))
    _set(world, r, mid, s0=(in_flight, None), s1=(other, None))
    r._settle(mid)
    assert mrow(world, mid)["state"] == "pending" and kinds(world, "mission_state", mid) == []


def test_settle_ignores_missing_and_finished_missions(world):
    r, mid = _settle_setup(world, [{"capability": "a"}])
    r._settle("nope")
    for state in ("paused", "failed", "cancelled", "succeeded"):
        r.conn.execute("UPDATE missions SET state='pending' WHERE id=?", (mid,))
        _set(world, r, mid, s0=("done", None))
        r.conn.execute("UPDATE missions SET state=?, pause_code=? WHERE id=?",
                       (state, "other" if state == "paused" else None, mid))
        r._settle(mid)
        assert mrow(world, mid)["state"] == state
    assert kinds(world, "mission_state", mid) == []


def test_settle_drops_what_can_never_run_and_fails_the_mission(world):
    r, mid = _settle_setup(world, [{"capability": "a"}, {"capability": "b"}, {"capability": "c"}])
    _set(world, r, mid, s0=("failed", None))
    r._settle(mid)
    rows = world.q("SELECT seq, state, error FROM mission_steps WHERE mission_id=? ORDER BY seq", mid)
    assert [x["state"] for x in rows] == ["failed", "dropped", "dropped"]  # the chain: b, then c behind it
    assert json.loads(rows[1]["error"]) == {"kind": "blocked", "message": "a step it needs failed"}
    drops = [json.loads(e["payload"]) for e in kinds(world, "step_dropped", mid)]
    assert [d["seq"] for d in drops] == [1, 2] and drops[0]["reason"] == "a step it needs failed"
    assert drops[0]["capability"] == "c" or drops[0]["capability"] == "b"
    m = mrow(world, mid)
    assert m["state"] == "failed" and m["pause_reason"] == "a step failed and nothing else can run"
    assert json.loads(m["report"])["not_done"]


def test_settle_pauses_for_the_owner_when_a_step_waits_for_them(world):
    r, mid = _settle_setup(world, [{"capability": "a"}, {"capability": "b"}])
    _set(world, r, mid, s0=("paused", json.dumps({"kind": "needs_approval"})))
    r._settle(mid)
    m = mrow(world, mid)
    assert (m["state"], m["pause_code"], m["pause_reason"]) == ("paused", "owner_needed",
                                                                "a step waits for the owner: see the report")
    assert m["report"]


def test_settle_pauses_for_budget_and_prefers_a_failure_and_a_pause_over_it(world):
    budget_error = json.dumps({"kind": "budget", "message": "m"}, separators=(",", ":"))
    r, mid = _settle_setup(world, [{"capability": "a"}])
    _set(world, r, mid, s0=("dropped", budget_error))
    r._settle(mid)
    m = mrow(world, mid)
    assert (m["state"], m["pause_code"], m["pause_reason"]) == ("paused", "budget", "a cap stopped a step: see the report")
    r, mid = _settle_setup(world, [{"capability": "a"}, {"capability": "b"}])
    _set(world, r, mid, s0=("dropped", budget_error), s1=("failed", None))
    r._settle(mid)
    assert mrow(world, mid)["state"] == "failed"
    r, mid = _settle_setup(world, [{"capability": "a"}])
    _set(world, r, mid, s0=("dropped", json.dumps({"kind": "other"}, separators=(",", ":"))))
    r._settle(mid)
    assert mrow(world, mid)["state"] == "succeeded"


def test_settle_all_settles_every_open_mission(world):
    r, mid = _settle_setup(world, [{"capability": "a"}])
    other = world.mission([{"capability": "a"}])
    _set(world, r, mid, s0=("done", None))
    _set(world, r, other, s0=("done", None))
    r.conn.execute("UPDATE missions SET state='running' WHERE id=?", (other,))
    done = world.mission([{"capability": "a"}])
    _set(world, r, done, s0=("done", None))
    r.conn.execute("UPDATE missions SET state='cancelled' WHERE id=?", (done,))
    r._settle_all()
    assert (mrow(world, mid)["state"], mrow(world, other)["state"], mrow(world, done)["state"]) == (
        "succeeded", "succeeded", "cancelled")


def test_blocked_finds_ready_steps_behind_a_failed_or_dropped_step(world):
    r, mid = _settle_setup(world, [{"capability": "a"}, {"capability": "b"}])
    assert r._blocked(mid) == []
    _set(world, r, mid, s0=("failed", None))
    assert [x["seq"] for x in r._blocked(mid)] == [1]
    assert set(r._blocked(mid)[0].keys()) == {"id", "seq", "capability"}
    r2, mid2 = _settle_setup(world, [{"capability": "a"}, {"capability": "b"}])
    _set(world, r2, mid2, s0=("dropped", None))  # a plain drop (no error) does not block
    assert r2._blocked(mid2) == []
    _set(world, r2, mid2, s0=("dropped", json.dumps({"kind": "x"})))
    assert [x["seq"] for x in r2._blocked(mid2)] == [1]
    r3, mid3 = _settle_setup(world, graph_steps(("a", None, {}), ("b", ["a"], {}), ("c", None, {})))
    assert r3._blocked(mid3) == []
    _set(world, r3, mid3, s0=("failed", None))
    assert [x["seq"] for x in r3._blocked(mid3)] == [1]  # c does not wait for a


G = runner.Runner._movable


@pytest.mark.parametrize("graph,want", [
    ({}, False),
    ({1: ("ready", [])}, True),
    ({1: ("done", []), 2: ("ready", [1])}, True),
    ({1: ("dropped", []), 2: ("ready", [1])}, True),
    ({1: ("ready", []), 2: ("ready", [1])}, True),
    ({1: ("ready", [2]), 2: ("ready", [])}, True),
    ({1: ("failed", []), 2: ("ready", [1])}, False),
    ({1: ("claimed", []), 2: ("ready", [1])}, False),
    ({1: ("paused", []), 2: ("ready", [1])}, False),
    ({1: ("failed", []), 2: ("ready", [1]), 3: ("ready", [2])}, False),
    ({1: ("paused", [])}, False), ({1: ("done", [])}, False), ({1: ("claimed", [])}, False),
    ({1: ("ready", [2]), 2: ("ready", [1])}, False),
    ({1: ("done", []), 2: ("ready", [1]), 3: ("failed", [])}, True),
    ({1: ("failed", []), 2: ("ready", [1]), 3: ("done", []), 4: ("ready", [3, 1])}, False),
    ({1: ("done", []), 2: ("ready", []), 3: ("ready", [1, 2])}, True),
])
def test_movable(graph, want):
    assert G(graph) is want
