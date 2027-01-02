"""Direct tests of tanishi.plans.engine (part 2): _work, the first plan, the drive loop, triggers and replanning."""
import json
import sqlite3
from types import SimpleNamespace

import f16_r3_support as s
import pytest

from tanishi.core_state import l3
from tanishi.missions.safety import sqlite_is_fixed
from tanishi.missions.store import tx
from tanishi.plans import brain as brains
from tanishi.plans import engine, store
from tanishi.plans.engine import Flight

pytestmark = pytest.mark.skipif(not sqlite_is_fixed(tuple(sqlite3.sqlite_version_info[:3])),
                                reason="SQLite can corrupt WAL: the runner refuses to start")


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    monkeypatch.setenv("TANISHI_GUARD", "0")


def _reg(**contracts):
    return SimpleNamespace(contracts={n: SimpleNamespace(contract=SimpleNamespace(description=f"d-{n}", permission=l3.Permission.ALONE,
                                                                                 personal=p, args_schema={"type": "object"},
                                                                                 idempotency=i)) for n, (p, i) in contracts.items()})


PURE, KEYED = l3.Idempotency.PURE, l3.Idempotency.KEYED


def _ready_runner(planner, reg=None, spec=None):
    conn, mid = s.fresh(spec)
    r = s.runner(conn, reg if reg is not None else _reg(act=(False, KEYED), r=(False, PURE)), planner)
    return r, conn, mid


def test_work_sets_up_and_plans_only_when_there_is_no_plan(monkeypatch):
    planner = s.FakePlanner([{}])
    r, conn, mid = _ready_runner(planner, _reg(act=(False, KEYED), r=(False, PURE), mine=(True, PURE)))
    first, drive = s.Recorder(None), s.Recorder(11)
    monkeypatch.setattr(r, "_first_plan", first)
    monkeypatch.setattr(r, "_drive", drive)
    assert r._work(mid) == 11
    assert r.obj["id"] == mid and first.calls == [((mid,), {})] and drive.calls == [((mid,), {})]
    assert [c["name"] for c in r.catalog] == ["act", "mine", "r"]
    assert r.readonly == {"mine", "r"} and r.keys == {} and r.handled == {} and r._denied_calls == set() and r.replans == 0
    monkeypatch.setattr(r, "_first_plan", s.Recorder(6))
    drive.calls.clear()
    assert r._work(mid) == 6 and drive.calls == []  # a plan that ended the objective is not driven
    # a stored plan is not asked for again; what was handled and refused is loaded
    store.write_plan(conn, mid, s.reply([s.T("a")]), "ollama:fake", "fake")
    with tx(conn):
        store.ev(conn, "replan_handled", {"ref": "task:1", "applied": True}, mid)
        store.ev(conn, "replan_handled", {"ref": "task:2", "applied": False}, mid)
    store.note_denied(conn, mid, "r", {"k": 1})
    fresh_first = s.Recorder(None)
    monkeypatch.setattr(r, "_first_plan", fresh_first)
    assert r._work(mid) == 11 and fresh_first.calls == []
    assert list(r.keys) == ["a"] and r.handled == {"task:1": True, "task:2": False} and r.replans == 2
    assert r._denied_calls == {("r", '{"k":1}')}


def test_work_keeps_personal_capabilities_from_the_claude_plan_brain(monkeypatch):
    reg = _reg(act=(False, KEYED), mine=(True, KEYED))
    for name, names in ((l3.CLAUDE_PLAN, ["act"]), ("ollama:fake", ["act", "mine"]), (None, ["act", "mine"])):
        planner = s.FakePlanner([{}], name=name)
        r, conn, mid = _ready_runner(planner, reg)
        monkeypatch.setattr(r, "_first_plan", lambda m: 0)
        monkeypatch.setattr(r, "_drive", lambda m: 0)
        r._work(mid)
        assert [c["name"] for c in r.catalog] == names


def _plan_reply(*tasks):
    return {"objective_check": s.check(all="ok"), "tasks": list(tasks)}


def _t(key, **kw):
    t = s.T(key, **kw)
    t["done_check"] = {"capability": "r", "args": {}, "expect": {"done": True}}
    return t


def test_first_plan_stores_a_valid_reply():
    planner = s.FakePlanner([_plan_reply(_t("a"), _t("b", deps=["a"]))], model="m1")
    r, conn, mid = _ready_runner(planner)
    r.obj = store.load_objective(conn, mid)
    r.catalog, r.readonly = engine.catalog(r.registry, personal_ok=True), {"r"}
    assert r._first_plan(mid) is None and list(r.keys) == ["a", "b"] and r.projects == {}
    assert len(planner.requests) == 1 and "problems" not in planner.requests[0]
    assert planner.requests[0]["kind"] == "plan" and planner.requests[0]["objective"]["id"] == mid
    steps = s.q(conn, "SELECT brain, model FROM mission_steps WHERE mission_id=?", mid)
    assert {(x[0], x[1]) for x in steps} == {("ollama:fake", "m1")}
    w = s.events_of(conn, "plan_written", mid=mid)[0][4]
    assert w["brain"] == "ollama:fake"
    assert conn.execute("SELECT plan_version FROM missions WHERE id=?", (mid,)).fetchone()[0] == 1


def test_first_plan_is_checked_against_the_catalog_deadline_and_readonly():
    late = _plan_reply(_t("a", deadline="2031-01-01T00:00:00+00:00"))
    acting = _plan_reply({**_t("a"), "done_check": {"capability": "act", "args": {}, "expect": {"done": True}}})
    ghost = _plan_reply({**_t("a"), "capability": "ghost"})
    planner = s.FakePlanner([late, acting, ghost, _plan_reply(_t("a"))])
    r, conn, mid = _ready_runner(planner, spec={"title": "T", "deadline": "2030-01-01T00:00:00+00:00"})
    r.obj = store.load_objective(conn, mid)
    r.catalog, r.readonly = engine.catalog(r.registry, personal_ok=True), {"r"}
    assert r._first_plan(mid) is None
    reqs = planner.requests
    assert len(reqs) == 4 and "problems" not in reqs[0]
    assert reqs[1]["problems"] == ["task a has a deadline later than the objective's deadline"]
    assert "which acts" in reqs[2]["problems"][0] and "not in the catalog" in reqs[3]["problems"][0]


def test_first_plan_survives_an_unusable_answer_and_gives_up_after_five():
    planner = s.FakePlanner([brains.BrainError("no json"), _plan_reply(_t("a"))])
    r, conn, mid = _ready_runner(planner)
    r.obj = store.load_objective(conn, mid)
    r.catalog, r.readonly = engine.catalog(r.registry, personal_ok=True), {"r"}
    assert r._first_plan(mid) is None
    assert planner.requests[1]["problems"] == ["the previous answer could not be used: no json"]
    bad = s.FakePlanner([{"tasks": []}])
    r, conn, mid = _ready_runner(bad)
    r.obj = store.load_objective(conn, mid)
    r.catalog, r.readonly = engine.catalog(r.registry, personal_ok=True), {"r"}
    assert r._first_plan(mid) == 1
    assert len(bad.requests) == 5 and bad.requests[4]["problems"] == ["the plan has no objective_check", "the plan has no tasks"]
    m = conn.execute("SELECT state, pause_reason FROM missions WHERE id=?", (mid,)).fetchone()
    assert m["state"] == "failed"
    assert s.q(conn, "SELECT 1 FROM plan_nodes WHERE mission_id=?", mid) == []


def test_first_plan_pauses_on_the_plan_limit():
    reason = "x" * 300
    planner = s.FakePlanner([brains.PlanLimitReached(reason)])
    r, conn, mid = _ready_runner(planner)
    r.obj = store.load_objective(conn, mid)
    r.catalog, r.readonly = [], set()
    assert r._first_plan(mid) == 5 and r._paused is True and len(planner.requests) == 1
    m = conn.execute("SELECT state, pause_code, pause_reason FROM missions WHERE id=?", (mid,)).fetchone()
    assert (m["state"], m["pause_code"], m["pause_reason"]) == ("paused", "plan_limit", "x" * 200)


def test_pause_only_moves_a_live_mission():
    r, conn, mid = _ready_runner(s.FakePlanner([{}]))
    assert r._pause(mid, "plan_limit", "wait") == 5 and r._paused is True
    assert conn.execute("SELECT state FROM missions WHERE id=?", (mid,)).fetchone()[0] == "paused"
    assert r._pause(mid, "other", "again") == 5  # already paused: left as it is
    assert conn.execute("SELECT pause_code FROM missions WHERE id=?", (mid,)).fetchone()[0] == "plan_limit"
    r2, conn2, mid2 = _ready_runner(s.FakePlanner([{}]))
    conn2.execute("UPDATE missions SET state='running' WHERE id=?", (mid2,))
    r2._pause(mid2, "plan_limit", "r")
    ev = s.events_of(conn2, "mission_state", mid=mid2)[-1][4]
    assert (ev["from"], ev["to"], ev["pause_code"], ev["reason"]) == ("running", "paused", "plan_limit", "r")
    r3, conn3, mid3 = _ready_runner(s.FakePlanner([{}]))
    conn3.execute("UPDATE missions SET state='succeeded' WHERE id=?", (mid3,))
    assert r3._pause(mid3, "plan_limit", "r") == 5
    assert conn3.execute("SELECT state FROM missions WHERE id=?", (mid3,)).fetchone()[0] == "succeeded"


# ---------------------------------------------------------------- the drive loop, with every step stubbed

class Loop:
    """Stubs for everything _drive calls, so each branch is reached on purpose."""

    def __init__(self, monkeypatch, **over):
        self.r = s.runner(None, object(), s.FakePlanner([{}]))
        self.log = []
        self.monkeypatch = monkeypatch
        self.nodes = []
        self.settings = {"met": True, "ready": [], "recheck": False, "awaiting": False, "trigger": None, "replan": True}
        self.settings.update(over)
        for name in ("_pump", "_apply_pending_drops", "_reset_running", "_recover", "_start_ready"):
            self.stub(name, lambda *a, _n=name: self.log.append(_n))
        self.stub("_next_trigger", lambda mid: (self.log.append("_next_trigger"), self.settings["trigger"])[1])
        self.stub("_replan", lambda mid, why, ref: (self.log.append(("_replan", why, ref)), self.settings["replan"])[1])
        self.stub("_awaiting_lease", lambda mid: self.settings["awaiting"])
        self.stub("_recheck_pending", lambda mid: (self.log.append("_recheck"), self.settings["recheck"])[1])
        self.stub("_ready", lambda mid: self.settings["ready"])
        self.stub("_current", lambda mid: self.nodes)
        self.stub("_objective_met", lambda mid: (self.log.append("_met"), self.settings["met"])[1])
        self.stub("_finish", lambda *a, **kw: (self.log.append(("_finish", a, kw)), 100)[1])
        self.stub("_stuck", lambda mid, nodes: (self.log.append(("_stuck", nodes)), 200)[1])
        self.sleeps = []
        monkeypatch.setattr(engine.time, "sleep", lambda t: self.sleeps.append(t))

    def stub(self, name, fn):
        self.monkeypatch.setattr(self.r, name, fn)


def test_drive_stops_when_told_to(monkeypatch):
    lp = Loop(monkeypatch)
    lp.r._stop = True
    assert lp.r._drive("m") == 5 and lp.log == []
    lp = Loop(monkeypatch)
    lp.r._paused = True
    assert lp.r._drive("m") == 5 and lp.log == ["_pump"]


def test_drive_replans_on_a_trigger_until_the_cap(monkeypatch):
    lp = Loop(monkeypatch, trigger=({"type": "x"}, "ref1"))
    calls = []
    lp.stub("_replan", lambda mid, why, ref: calls.append((why, ref)) or setattr(lp.r, "replans", lp.r.replans + 1) or (_ for _ in ()).throw(StopIteration) if len(calls) >= 3 else calls.append((why, ref)))
    lp.r.replans = engine.MAX_REPLANS - 2
    with pytest.raises(StopIteration):
        lp.r._drive("m")
    assert calls[0] == ({"type": "x"}, "ref1")
    # at the cap a trigger is not even looked for
    lp2 = Loop(monkeypatch, trigger=({"type": "x"}, "ref1"))
    lp2.r.replans = engine.MAX_REPLANS
    lp2.r._drive("m")
    assert "_next_trigger" not in lp2.log and not any(isinstance(e, tuple) and e[0] == "_replan" for e in lp2.log)
    lp3 = Loop(monkeypatch, trigger=({"type": "x"}, "ref1"))
    lp3.r.replans = engine.MAX_REPLANS - 1
    done = []

    def once(mid, why, ref):
        done.append(ref)
        lp3.settings["trigger"] = None
        return True

    lp3.stub("_replan", once)
    lp3.r._drive("m")
    assert done == ["ref1"] and "_next_trigger" in lp3.log


def test_drive_returns_when_a_replan_paused_the_run(monkeypatch):
    lp = Loop(monkeypatch, trigger=({"type": "x"}, "ref1"))
    lp.stub("_replan", lambda mid, why, ref: setattr(lp.r, "_paused", True))
    assert lp.r._drive("m") == 5


def test_drive_waits_for_a_dead_runners_lease(monkeypatch):
    lp = Loop(monkeypatch, awaiting=True)
    n = []
    lp.stub("_awaiting_lease", lambda mid: (n.append(1), len(n) < 2)[1])
    assert lp.r._drive("m") == 100
    assert lp.sleeps == [0.5] and lp.log.count("_recover") == 1 and lp.log.count("_start_ready") == 1  # slept, recovered, went round again
    lp = Loop(monkeypatch, awaiting=True)  # something in flight: no waiting for leases
    lp.r.inflight["n"] = Flight("n", None, s.done_future())
    asked = []
    lp.stub("_awaiting_lease", lambda mid: asked.append(bool(lp.r.inflight)) or False)
    waited = []
    lp.monkeypatch.setattr(engine.cf, "wait", lambda fs, timeout=None, return_when=None: (waited.append((len(fs), timeout, return_when)), lp.r.inflight.clear())[0])
    assert lp.r._drive("m") == 100 and waited == [(1, 0.2, engine.cf.FIRST_COMPLETED)] and lp.sleeps == [] and asked == [False]


def test_drive_rechecks_before_judging(monkeypatch):
    lp = Loop(monkeypatch, recheck=True)
    n = []
    lp.stub("_recheck_pending", lambda mid: (n.append(1), len(n) == 1)[1])
    assert lp.r._drive("m") == 100 and len(n) == 2 and lp.log.count("_start_ready") == 2


def test_drive_fails_when_a_ready_task_could_not_be_started(monkeypatch):
    lp = Loop(monkeypatch, ready=[5])
    assert lp.r._drive("m") == 100
    assert lp.log[-1] == ("_finish", ("m", "failed", "a task could not be started", "a task could not be started"), {})
    assert "_met" not in lp.log


def test_drive_is_stuck_on_an_unanswered_failure_but_not_on_a_handled_one(monkeypatch):
    for state in ("failed", "planned", "running"):
        lp = Loop(monkeypatch)
        lp.nodes = [{"id": "n1", "state": "done"}, {"id": "n2", "state": state}]
        assert lp.r._drive("m") == 200 and lp.log[-1] == ("_stuck", lp.nodes)
    lp = Loop(monkeypatch)
    lp.nodes = [{"id": "n1", "state": "done"}, {"id": "n2", "state": "failed"}]
    lp.r.handled = {"task:n2": True}
    assert lp.r._drive("m") == 100 and lp.log[-1] == ("_finish", ("m", "succeeded"), {})
    lp = Loop(monkeypatch)  # a handled failure only absolves itself, and only when it failed
    lp.nodes = [{"id": "n1", "state": "planned"}, {"id": "n2", "state": "failed"}]
    lp.r.handled = {"task:n1": True, "task:n2": True}
    assert lp.r._drive("m") == 200
    lp = Loop(monkeypatch)
    lp.nodes = [{"id": "n1", "state": "failed"}, {"id": "n2", "state": "done"}]
    lp.r.handled = {"task:n2": True}
    assert lp.r._drive("m") == 200
    lp = Loop(monkeypatch)
    lp.nodes = [{"id": "n1", "state": "dropped"}, {"id": "n2", "state": "done"}]
    assert lp.r._drive("m") == 100 and lp.log[-1] == ("_finish", ("m", "succeeded"), {})


def test_drive_asks_again_when_the_objective_is_not_met(monkeypatch):
    lp = Loop(monkeypatch, met=False)
    assert lp.r._drive("m") == 100
    asked = [e for e in lp.log if isinstance(e, tuple) and e[0] == "_replan"]
    why = {"type": "objective_unmet", "missing": "the objective's done-check does not pass"}
    assert asked == [("_replan", why, "unmet:1"), ("_replan", why, "unmet:2"), ("_replan", why, "unmet:3")]
    assert lp.log[-1] == ("_finish", ("m", "failed", "the objective's done-check does not pass",
                                      "every task is done or dropped and the objective is not met"), {})
    lp = Loop(monkeypatch, met=False)
    lp.r.max_unmet = 1
    lp.r._drive("m")
    assert [e[2] for e in lp.log if isinstance(e, tuple) and e[0] == "_replan"] == ["unmet:1"]
    lp = Loop(monkeypatch, met=False, replan=False)  # the brain changed nothing: no point going round again
    lp.r._drive("m")
    assert [e[2] for e in lp.log if isinstance(e, tuple) and e[0] == "_replan"] == ["unmet:1"] and lp.log[-1][0] == "_finish"
    lp = Loop(monkeypatch, met=False)
    n = []
    lp.stub("_objective_met", lambda mid: (n.append(1), len(n) > 1)[1])
    assert lp.r._drive("m") == 100 and lp.log[-1] == ("_finish", ("m", "succeeded"), {})
    assert len([e for e in lp.log if isinstance(e, tuple) and e[0] == "_replan"]) == 1


# ---------------------------------------------------------------- triggers, replanning, drops

def _plan_in_db(planner=None, tasks=None):
    planner = planner or s.FakePlanner([{}])
    tasks = tasks or [s.T("a", title="Task A"), s.T("b", deps=["a"])]
    conn, mid, nodes, _ = s.planned(tasks)
    r = s.runner(conn, _reg(act=(False, KEYED), r=(False, PURE)), planner)
    r.obj = store.load_objective(conn, mid)
    r.keys = dict(nodes)
    r.catalog = engine.catalog(r.registry, personal_ok=True)
    r.readonly = {"r"}
    return r, conn, mid, nodes


def test_next_trigger_information_first_then_failures():
    r, conn, mid, nodes = _plan_in_db()
    assert r._next_trigger(mid) is None
    ref1 = store.save_information(mid, "first words")
    ref2 = store.save_information(mid, "second words")
    with tx(conn):
        store.ev(conn, "plan_information", {"mission_id": mid, "ref": ref1, "chars": 11}, mid)
        store.ev(conn, "plan_information", {"mission_id": mid, "ref": ref2, "chars": 12}, mid)
    ids = [e[0] for e in s.events_of(conn, "plan_information")]
    s.set_node(conn, nodes["a"], "failed")
    s.set_step(conn, nodes["a"], "failed", error={"kind": "x", "message": "broke"}, attempt=1)
    assert r._next_trigger(mid) == ({"type": "information", "text": "first words"}, f"info:{ids[0]}")
    r.handled[f"info:{ids[0]}"] = False  # handled, even if it changed nothing
    assert r._next_trigger(mid) == ({"type": "information", "text": "second words"}, f"info:{ids[1]}")
    r.handled[f"info:{ids[1]}"] = True
    assert r._next_trigger(mid) == ({"type": "task_failed", "task": "a", "error": "broke"}, f"task:{nodes['a']}")
    r.handled[f"task:{nodes['a']}"] = False
    assert r._next_trigger(mid) is None


def test_next_trigger_ignores_unhandled_tasks_that_did_not_fail():
    r, conn, mid, nodes = _plan_in_db()
    s.set_node(conn, nodes["a"], "running")
    s.set_node(conn, nodes["b"], "done")
    assert r._next_trigger(mid) is None
    s.set_node(conn, nodes["b"], "failed")
    assert r._next_trigger(mid)[1] == f"task:{nodes['b']}"
    r.handled[f"task:{nodes['b']}"] = True
    assert r._next_trigger(mid) is None


def test_current_lists_the_node_of_every_key():
    r, conn, mid, nodes = _plan_in_db()
    s.set_node(conn, nodes["a"], "done")
    assert sorted((n["id"], n["state"]) for n in r._current(mid)) == sorted([(nodes["a"], "done"), (nodes["b"], "planned")])
    r.keys = {}
    assert r._current(mid) == []
    r.keys = {"b": nodes["b"]}
    assert r._current(mid) == [{"id": nodes["b"], "state": "planned"}]


def test_replan_applies_a_valid_reply_and_keeps_the_maps():
    planner = s.FakePlanner([{"tasks": [_t("c", deps=["b"])]}])
    r, conn, mid, nodes = _plan_in_db(planner)
    why = {"type": "information", "text": "new"}
    assert r._replan(mid, why, "info:1") is True
    assert r.replans == 1 and "c" in r.keys and r.handled == {"info:1": True}
    req = planner.requests[0]
    assert req["kind"] == "replan" and req["trigger"] == why and "problems" not in req
    assert [t["key"] for t in req["plan"]["tasks"]] == ["a", "b"] and req["plan"]["objective_check"] == s.check(all="ok")
    ev = s.events_of(conn, "plan_replanned", mid=mid)[0][4]
    assert ev["brain"] == "ollama:fake" and ev["why"] == {"type": "information", "chars": 3} and ev["nodes"] == {"c": r.keys["c"]}
    assert conn.execute("SELECT model FROM mission_steps WHERE node_id=?", (r.keys["c"],)).fetchone()[0] == "fake"
    assert r._replan(mid, {"type": "x"}, "t:2") is False  # the same reply again changes nothing
    assert r.replans == 2 and r.handled["t:2"] is False


def test_replan_knows_the_tasks_and_projects_already_in_the_plan():
    conn, mid, nodes, pnodes = s.planned([s.T("a")], projects=[{"key": "p", "title": "P"}])
    reply = {"tasks": [_t("n", deps=["a"], project="p")]}
    planner = s.FakePlanner([reply])
    r = s.runner(conn, _reg(act=(False, KEYED), r=(False, PURE)), planner)
    r.obj = store.load_objective(conn, mid)
    r.keys, r.projects = dict(nodes), dict(pnodes)
    r.catalog, r.readonly = engine.catalog(r.registry, personal_ok=True), {"r"}
    assert r._replan(mid, {"type": "x"}, "r1") is True and len(planner.requests) == 1
    assert conn.execute("SELECT parent_id FROM goals WHERE id=?", (r.keys["n"],)).fetchone()[0] == pnodes["p"]
    conn2, mid2, nodes2, _ = s.planned([s.T("a")])
    r2 = s.runner(conn2, _reg(act=(False, KEYED), r=(False, PURE)), s.FakePlanner([{"tasks": [_t("n", deps=["a"])]}]))
    r2.obj = store.load_objective(conn2, mid2)
    r2.keys = dict(nodes2)
    r2.catalog, r2.readonly = engine.catalog(r2.registry, personal_ok=True), {"r"}
    assert r2._replan(mid2, {"type": "x"}, "r1") is True


def test_replan_repairs_and_gives_up():
    bad = {"tasks": [{"key": "c"}]}
    planner = s.FakePlanner([brains.BrainError("no json"), bad, {"tasks": [_t("c", cap="r")]}])
    r, conn, mid, nodes = _plan_in_db(planner)
    assert r._replan(mid, {"type": "x"}, "r1") is True and r.replans == 1
    reqs = planner.requests
    assert "problems" not in reqs[0] and reqs[1]["problems"] == ["the previous answer could not be used: no json"]
    assert reqs[2]["problems"] == ["task c has no capability", "task c has no done_check"]
    planner = s.FakePlanner([bad])
    r, conn, mid, nodes = _plan_in_db(planner)
    assert r._replan(mid, {"type": "x"}, "r9") is False and len(planner.requests) == 5
    assert r.handled == {"r9": False}
    h = s.events_of(conn, "replan_handled", mid=mid)
    assert h[-1][4] == {"mission_id": mid, "ref": "r9", "applied": False, "error": "no usable reply"}
    assert s.events_of(conn, "plan_replanned", mid=mid) == []


def test_replan_pauses_on_the_plan_limit_and_does_not_ask_again():
    planner = s.FakePlanner([brains.PlanLimitReached("y" * 300)])
    r, conn, mid, nodes = _plan_in_db(planner)
    assert r._replan(mid, {"type": "x"}, "r1") is False and len(planner.requests) == 1 and r._paused is True
    m = conn.execute("SELECT state, pause_code, pause_reason FROM missions WHERE id=?", (mid,)).fetchone()
    assert (m["state"], m["pause_code"], m["pause_reason"]) == ("paused", "plan_limit", "y" * 200)
    assert "r1" not in r.handled


def test_reply_that_is_only_a_drop_is_accepted():
    r, conn, mid, nodes = _plan_in_db(s.FakePlanner([{"drop": [{"key": "b", "reason": "skip it"}]}]))
    assert r._replan(mid, {"type": "x"}, "r1") is True
    assert s.node_state(conn, nodes["b"]) == "dropped"


def test_pending_drops_happen_once_the_task_is_not_in_flight():
    r, conn, mid, nodes = _plan_in_db(tasks=[s.T("a"), s.T("b"), s.T("c")])
    with tx(conn):
        for k in ("a", "b"):
            store.ev(conn, "task_drop_requested", {"mission_id": mid, "node_id": nodes[k], "reason": f"r-{k}"}, mid)
    r.inflight[nodes["a"]] = Flight(nodes["a"], None, s.done_future())
    r._apply_pending_drops(mid)
    assert s.node_state(conn, nodes["a"]) == "planned" and s.node_state(conn, nodes["b"]) == "dropped"
    assert conn.execute("SELECT drop_reason FROM plan_nodes WHERE goal_id=?", (nodes["b"],)).fetchone()[0] == "r-b"
    r.inflight.clear()
    r._apply_pending_drops(mid)
    assert s.node_state(conn, nodes["a"]) == "dropped"
