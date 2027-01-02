"""Direct tests of tanishi.plans.engine (part 1): constants, catalog, construction, lifecycle, entry points, the first plan."""
import asyncio
import concurrent.futures as cf
import json
import signal
import sqlite3
import threading
import typing
from types import SimpleNamespace

import f16_r3_support as s
import pytest

from tanishi.core_state import l3
from tanishi.missions.runner import Fenced, RunnerLocked
from tanishi.missions.safety import sqlite_is_fixed
from tanishi.missions.store import connect
from tanishi.plans import brain as brains
from tanishi.plans import engine, store
from tanishi.plans.engine import Flight, Outcome, PlanRunner

pytestmark = pytest.mark.skipif(not sqlite_is_fixed(tuple(sqlite3.sqlite_version_info[:3])),
                                reason="SQLite can corrupt WAL: the runner refuses to start")


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    monkeypatch.setenv("TANISHI_GUARD", "0")
    old = signal.getsignal(signal.SIGTERM)
    yield
    signal.signal(signal.SIGTERM, old)


def test_constants():
    assert (engine.EXIT_OK, engine.EXIT_FAILED, engine.EXIT_USAGE, engine.EXIT_PAUSED) == (0, 1, 2, 5)
    assert engine.MAX_ASKS == 5 and engine.MAX_UNMET_ROUNDS == 3 and engine.MAX_REPLANS == 20 and engine.MAX_CLAIMS == 3
    assert engine.TICK_S == 0.2


def test_annotations_resolve():
    for fn in (PlanRunner.__init__, PlanRunner._first_plan, PlanRunner._next_trigger, PlanRunner._check, PlanRunner._commit_done,
               PlanRunner._finish, engine.catalog):
        assert typing.get_type_hints(fn, globalns=vars(engine))


def test_flight_and_outcome_are_dataclasses_with_defaults():
    fut = cf.Future()
    f = Flight("n", None, fut)
    assert (f.node, f.step, f.future, f.kind) == ("n", None, fut, "act")
    assert Flight("n", None, fut, "check") == Flight("n", None, fut, kind="check")
    o = Outcome("ok")
    assert (o.kind, o.output, o.verification, o.check_ok, o.check_detail, o.message) == ("ok", None, None, True, None, "")
    assert Outcome("ok", {"a": 1}, None, False, {"d": 1}, "m").check_ok is False
    assert Outcome("ok") == Outcome("ok") and Outcome("ok") != Outcome("failed")


def _entry(desc="does a thing", permission=l3.Permission.ALONE, personal=False, schema=None):
    return SimpleNamespace(contract=SimpleNamespace(description=desc, permission=permission, personal=personal,
                                                    args_schema=schema or {"type": "object"}))


def test_catalog_lists_what_a_task_may_name():
    reg = SimpleNamespace(contracts={
        "zeta": _entry("z", schema={"type": "object", "x": 1}), "alpha": _entry("a"), "blank": _entry(""),
        "refused": _entry("r", permission=l3.Permission.REFUSED), "mine": _entry("m", personal=True)})
    got = engine.catalog(reg, personal_ok=True)
    assert [c["name"] for c in got] == ["alpha", "mine", "zeta"]
    assert got[2] == {"name": "zeta", "description": "z", "args": {"type": "object", "x": 1}}
    assert [c["name"] for c in engine.catalog(reg, personal_ok=False)] == ["alpha", "zeta"]
    with pytest.raises(TypeError):
        engine.catalog(reg, True)
    assert engine.catalog(SimpleNamespace(contracts={}), personal_ok=True) == []
    other = SimpleNamespace(contracts={"p": _entry("d", permission=l3.Permission.GATED)})
    assert [c["name"] for c in engine.catalog(other, personal_ok=True)] == ["p"]


def test_construction():
    r = PlanRunner(object())
    assert r.max_parallel == 4 and r.until_idle is True and r.require_contract is True and r.planner is None
    assert PlanRunner(object(), max_parallel=1).max_parallel == 1
    assert PlanRunner(object(), max_parallel=0).max_parallel == 1 and PlanRunner(object(), max_parallel=-3).max_parallel == 1
    assert PlanRunner(object(), max_parallel="6").max_parallel == 6 and PlanRunner(object(), max_parallel=2).max_parallel == 2
    with pytest.raises(TypeError):
        PlanRunner(object(), 3)
    assert r._bg is None and r._bg_thread is None and r.keys == {} and r.projects == {} and r.handled == {} and r.inflight == {}
    assert r._paused is False and r.max_unmet == 3 and r._last_renew == 0.0 and r.replans == 0
    assert r._denied_calls == set() and r._denied_new == [] and r._prechecked == set()
    assert r._brain_pool._max_workers == 1 and r._brain_pool._thread_name_prefix == "plan-brain"
    fake = s.FakePlanner([{}])
    assert PlanRunner(object(), planner=fake).planner is fake
    assert PlanRunner(object(), lease_ms=1234).lease_ms == 1234
    r._brain_pool.shutdown()


def test_start_and_close_run_a_background_loop():
    r = PlanRunner(object())
    r.start()
    try:
        assert isinstance(r._bg, asyncio.AbstractEventLoop) and r._bg_thread.is_alive()
        assert r._bg_thread.daemon is True and r._bg_thread.name == "plan-calls"
        fut = r._run(asyncio.sleep(0, result=41))
        assert isinstance(fut, cf.Future) and fut.result(timeout=5) == 41
        thread = r._bg_thread
    finally:
        r.close()
    assert r._bg is None and not thread.is_alive() and r.conn is None


def test_close_stops_the_loop_joins_the_thread_and_drops_queued_brain_calls():
    r = PlanRunner(object())
    loop_calls, joins, shut = [], [], []
    r._bg = SimpleNamespace(call_soon_threadsafe=lambda fn: loop_calls.append(fn), stop="STOP")
    r._bg_thread = SimpleNamespace(join=lambda timeout=None: joins.append(timeout))
    r._brain_pool = SimpleNamespace(shutdown=lambda **kw: shut.append(kw))
    r.close()
    assert loop_calls == ["STOP"] and joins == [2] and r._bg is None
    assert shut == [{"wait": False, "cancel_futures": True}]
    r2 = PlanRunner(object())  # never started: nothing to stop, and closing twice is fine
    r2.close()
    r2.close()
    r3 = PlanRunner(object())
    r3._bg = SimpleNamespace(call_soon_threadsafe=lambda fn: None, stop=None)
    r3._bg_thread = None  # a loop with no thread: no join
    r3.close()
    assert r3._bg is None


def _fresh_runner(planner=None, reg=None):
    r = PlanRunner(reg if reg is not None else object(), planner=planner)
    return r


def test_pursue_locked_and_fenced(monkeypatch):
    r = _fresh_runner(s.FakePlanner([{}]))
    monkeypatch.setattr(r, "start", s.Recorder(lambda: (_ for _ in ()).throw(RunnerLocked("held"))))
    assert r.pursue({"title": "T"}) == 4
    r = _fresh_runner(s.FakePlanner([{}]))
    monkeypatch.setattr(r, "start", s.Recorder(lambda: (_ for _ in ()).throw(RunnerLocked("held"))))
    assert r.resume("x") == 4
    for call in ("pursue", "resume"):
        r = _fresh_runner(s.FakePlanner([{}]))
        st = s.step()
        refused, closed = [], []
        monkeypatch.setattr(r, "start", lambda: None)
        monkeypatch.setattr(r, "close", lambda: closed.append(1))
        monkeypatch.setattr(r, "_refused", lambda step: refused.append(step))
        monkeypatch.setattr(r, "_work", lambda mid: (_ for _ in ()).throw(Fenced(st)))
        r.conn = connect()
        monkeypatch.setattr(store, "create_objective", lambda conn, spec: "mid1")
        monkeypatch.setattr(store, "load_objective", lambda conn, mid: {"state": "running", "pause_code": None, "personal": True})
        code = r.pursue({"title": "T"}) if call == "pursue" else r.resume("mid1")
        assert code == 75 and refused == [st] and closed == [1]
        r.conn.close()


def test_pursue_prints_the_id_and_chooses_the_brain(monkeypatch):
    printed, chosen = [], []
    monkeypatch.setattr(engine, "print", lambda *a, **kw: printed.append((a, kw)), raising=False)
    monkeypatch.setattr(brains, "select", lambda personal=False: chosen.append(personal) or s.FakePlanner([{}]))
    for spec, want in (({"title": "T"}, True), ({"title": "T", "personal": False}, False)):
        r = PlanRunner(object())
        monkeypatch.setattr(r, "start", lambda r=r: setattr(r, "conn", connect()))
        monkeypatch.setattr(r, "_work", lambda mid: 7)
        monkeypatch.setattr(r, "close", lambda: None)
        assert r.pursue(spec) == 7
        assert chosen[-1] is want and isinstance(r.planner, s.FakePlanner)
        (args, kw), = printed[-1:]
        body = json.loads(args[0])
        assert set(body) == {"objective_id", "mission_id"} and body["objective_id"] == body["mission_id"] and kw == {"flush": True}
    given = s.FakePlanner([{}])
    r = PlanRunner(object(), planner=given)
    monkeypatch.setattr(r, "start", lambda: setattr(r, "conn", connect()))
    monkeypatch.setattr(r, "_work", lambda mid: 0)
    monkeypatch.setattr(r, "close", lambda: None)
    n = len(chosen)
    r.pursue({"title": "T"})
    assert r.planner is given and len(chosen) == n


def test_pursue_and_resume_always_close_and_survive_a_thread(monkeypatch):
    for call in ("pursue", "resume"):
        r = PlanRunner(object(), planner=s.FakePlanner([{}]))
        result = []
        conn0 = connect()
        mid = store.create_objective(conn0, {"title": "T"})
        conn0.close()
        monkeypatch.setattr(r, "_work", lambda mid: 9)
        t = threading.Thread(target=lambda: result.append(r.pursue({"title": "T"}) if call == "pursue" else r.resume(mid)))
        t.start()
        t.join(30)
        assert result == [9] and r.conn is None and r._bg is None  # signal.signal refuses off the main thread: carried on


def test_sigterm_asks_the_runner_to_stop(monkeypatch):
    for call in ("pursue", "resume"):
        r = PlanRunner(object(), planner=s.FakePlanner([{}]))
        conn0 = connect()
        mid = store.create_objective(conn0, {"title": "T"})
        conn0.close()
        seen = []

        def work(m, r=r, seen=seen):
            handler = signal.getsignal(signal.SIGTERM)
            handler(signal.SIGTERM, None)
            seen.append(r._stop)
            return 0

        monkeypatch.setattr(r, "_work", work)
        assert (r.pursue({"title": "T"}) if call == "pursue" else r.resume(mid)) == 0
        assert seen == [True]


def _mission(state, pause_code=None, spec=None):
    conn = connect()
    mid = store.create_objective(conn, spec or {"title": "T"})
    conn.execute("UPDATE missions SET state=?, pause_code=? WHERE id=?", (state, pause_code, mid))
    conn.close()
    return mid


def test_resume_outcomes(monkeypatch, capsys):
    r = PlanRunner(object(), planner=s.FakePlanner([{}]))
    assert r.resume("nosuch") == 2
    assert capsys.readouterr().out == "no objective nosuch\n"
    for state, code in (("succeeded", 0), ("failed", 1), ("cancelled", 1)):
        mid = _mission(state)
        assert PlanRunner(object(), planner=s.FakePlanner([{}])).resume(mid) == code
        assert capsys.readouterr().out == f"objective {mid} already ended {state}\n"
    mid = _mission("paused", "budget")
    assert PlanRunner(object(), planner=s.FakePlanner([{}])).resume(mid) == 5
    assert capsys.readouterr().out == f"objective {mid} is paused (budget) and waits for the owner\n"


def test_resume_of_a_plan_limit_pause_goes_on_running(monkeypatch):
    mid = _mission("paused", "plan_limit", {"title": "T", "personal": False})
    seen = []
    chosen = []
    monkeypatch.setattr(brains, "select", lambda personal=False: chosen.append(personal) or s.FakePlanner([{}]))
    r = PlanRunner(object())
    monkeypatch.setattr(r, "_work", lambda m: seen.append((m, r.conn.execute("SELECT state, pause_code FROM missions WHERE id=?", (m,)).fetchone()[:])) or 3)
    assert r.resume(mid) == 3
    assert seen == [(mid, ("running", None))] and chosen == [False]
    conn = connect()
    ev = conn.execute("SELECT payload FROM events WHERE kind='mission_state' AND session_id=? ORDER BY id DESC LIMIT 1", (mid,)).fetchone()[0]
    assert json.loads(ev)["from"] == "paused" and json.loads(ev)["to"] == "running"
    mid2 = _mission("running", None)
    seen2 = []
    r2 = PlanRunner(object(), planner=s.FakePlanner([{}]))
    monkeypatch.setattr(r2, "_work", lambda m: seen2.append(m) or 0)
    assert r2.resume(mid2) == 0 and seen2 == [mid2]
    mid3 = _mission("pending", None)
    chosen.clear()
    r3 = PlanRunner(object())
    monkeypatch.setattr(r3, "_work", lambda m: 0)
    r3.resume(mid3)
    assert chosen == [True]  # personal unless the file said otherwise


def test_request_shape():
    r = PlanRunner(object())
    r.obj = {"id": "m1", "title": "T", "detail": "D", "deadline": "2030-01-01T00:00:00+00:00", "commitment": "C", "extra": 1}
    r.catalog = [{"name": "x"}]
    assert r._request("plan") == {"schema": "tanishi.plan_request/v1", "kind": "plan",
                                  "objective": {"id": "m1", "title": "T", "detail": "D", "deadline": "2030-01-01T00:00:00+00:00", "commitment": "C"},
                                  "capabilities": [{"name": "x"}]}
    assert r._request("replan", trigger={"t": 1}, problems=["p"])["trigger"] == {"t": 1}
    assert r._request("replan", problems=["p"])["problems"] == ["p"] and r._request("plan")["kind"] == "plan"


def test_ask_keeps_settling_while_the_brain_thinks(monkeypatch):
    gate = threading.Event()

    class Slow(s.FakePlanner):
        def _ask(self, request):
            gate.wait(10)
            return {"tasks": []}

    r = PlanRunner(object(), planner=Slow([{}]))
    pumps = []
    monkeypatch.setattr(r, "_pump", lambda: (pumps.append(1), gate.set() if len(pumps) >= 2 else None))
    r.inflight["n"] = Flight("n", None, cf.Future())
    waits = []
    real_wait = cf.wait
    monkeypatch.setattr(cf, "wait", lambda fs, timeout=None, return_when=None: waits.append((len(list(fs)), timeout, return_when)) or real_wait(fs, timeout=0.05, return_when=return_when))
    assert r._ask({"kind": "plan"}) == {"tasks": []}
    assert len(pumps) >= 2 and waits and all(w == (2, 0.2, cf.FIRST_COMPLETED) for w in waits)
    r._brain_pool.shutdown()
    r2 = PlanRunner(object(), planner=s.FakePlanner([brains.BrainError("nope")]))
    with pytest.raises(brains.BrainError):
        r2._ask({})
    r2._brain_pool.shutdown()
