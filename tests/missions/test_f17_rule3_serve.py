"""F17 rule 3: tanishi.missions.serve (the one runner's loop, its caps on acts and brain calls, its hooks and its registry
for an objective). The runner parts it wraps are replaced by recorders; the Core State and the budgets are real."""
import json
import logging
import os
import sqlite3
import sys
import types
import typing
from datetime import UTC, datetime

import f17r3_kit as kit
import pytest

from tanishi.core_state import db
from tanishi.missions import budget, hands, policy, runner, safety
from tanishi.missions import objective as objective_mod
from tanishi.missions import serve as serve_mod
from tanishi.missions.store import connect
from tanishi.plans import brain as brains
from tanishi.plans.engine import Outcome, PlanRunner
from tanishi.tools.registry import ToolRegistry


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    kit.fresh_db(tmp_path, monkeypatch)
    c = connect()
    yield c
    c.close()


def _objective(conn, **kw):
    from tanishi.plans import store as plans

    return plans.create_objective(conn, {"title": "Get it done", "detail": "d", "origin": "test", **kw})


def _set(conn, mid, state="running", **cols):
    sets = ", ".join(f"{k}=?" for k in ("state", *cols))
    conn.execute(f"UPDATE missions SET {sets} WHERE id=?", (state, *cols.values(), mid))


# ---------------------------------------------------------------- constants and small helpers


def test_constants():
    assert (serve_mod.ACTOR, serve_mod.POLL_S, serve_mod.PLAN_LIMIT_RETRY_S, serve_mod.TICK_S) == ("l3.f17", 2.0, 300.0, 300.0)
    assert (serve_mod.MAX_UNMET, serve_mod.MAX_PARALLEL) == (8, 2)
    assert serve_mod.OPEN_WEB == ("web_search", "fetch_webpage")
    assert serve_mod.__all__ == ["Serve", "StepRunner", "main", "plan_brain_chosen"]
    assert serve_mod._OBJECTIVES == "SELECT session_id FROM events WHERE kind='objective_set'"


@pytest.mark.parametrize("value,want", [("claude", True), ("claude:opus", True), ("  claude:sonnet ", True),
                                        ("claude:a:b", True), ("", False), ("ollama:claude", False), ("claudex", False),
                                        ("Claude", False), ("cl", False)])
def test_plan_brain_chosen(monkeypatch, value, want):
    monkeypatch.setenv("TANISHI_PLAN_BRAIN", value)
    assert serve_mod.plan_brain_chosen() is want


def test_plan_brain_chosen_without_the_variable(monkeypatch):
    monkeypatch.delenv("TANISHI_PLAN_BRAIN", raising=False)
    assert serve_mod.plan_brain_chosen() is False


def test_epoch_reads_an_iso_time_or_gives_zero():
    t = datetime(2027, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert serve_mod._epoch(t.isoformat()) == t.timestamp()
    assert serve_mod._epoch("2027-01-02T03:04:05.500000+00:00") == t.timestamp() + 0.5
    for bad in (None, "", "garbage", "2027-13-45"):
        assert serve_mod._epoch(bad) == 0.0


class Clock:
    def __init__(self, start=100.0):
        self.now = start
        self.slept = []

    def monotonic(self):
        return self.now

    def sleep(self, s):
        self.slept.append(s)
        self.now += s


def test_sleep_waits_in_tenths_until_the_time_is_up_or_the_runner_is_told_to_stop(monkeypatch):
    c = Clock()
    monkeypatch.setattr(serve_mod, "time", types.SimpleNamespace(monotonic=c.monotonic, sleep=c.sleep))
    s = serve_mod.Serve()
    serve_mod._sleep(2.0, s)
    assert set(c.slept) == {0.1} and 19 <= len(c.slept) <= 21 and 2.0 <= c.now - 100.0 < 2.2
    c.slept.clear()
    s.stopping = True
    serve_mod._sleep(5.0, s)
    assert c.slept == []
    s.stopping = False
    c2 = Clock()
    monkeypatch.setattr(serve_mod, "time", types.SimpleNamespace(monotonic=c2.monotonic, sleep=lambda x: (c2.sleep(x), setattr(s, "stopping", len(c2.slept) >= 3))[0]))
    serve_mod._sleep(5.0, s)
    assert len(c2.slept) == 3
    c3 = Clock()
    monkeypatch.setattr(serve_mod, "time", types.SimpleNamespace(monotonic=c3.monotonic, sleep=c3.sleep))
    s.stopping = False
    serve_mod._sleep(0, s)
    assert c3.slept == []


# ---------------------------------------------------------------- the Serve object


def test_serve_starts_not_stopping_and_not_until_idle(monkeypatch):
    s = serve_mod.Serve()
    assert (s.until_idle, s.stopping, s.current, s._last_tick) == (False, False, None, 0.0)
    assert s.runner_id == f"missions-run-{os.getpid()}"
    assert serve_mod.Serve(until_idle=True).until_idle is True
    seen = []

    class Fake:
        def __init__(self, until_idle=False):
            seen.append(until_idle)

        def run(self):
            return 42

    monkeypatch.setattr(serve_mod, "Serve", Fake)
    assert serve_mod.main() == 42 and serve_mod.main(until_idle=True) == 42 and serve_mod.main(True) == 42
    assert seen == [False, True, True]


def test_stop_flags_the_loop_and_stops_the_runner_in_hand(monkeypatch):
    s = serve_mod.Serve()
    s.stop()
    assert s.stopping is True
    stops = []
    s.current = types.SimpleNamespace(stop=lambda: stops.append(1))
    s.stop(15, None)
    assert stops == [1]


def test_install_handles_sigterm_with_stop(monkeypatch):
    import signal

    seen = []
    monkeypatch.setattr(serve_mod.signal, "signal", lambda sig, h: seen.append((sig, h)))
    s = serve_mod.Serve()
    s._install()
    assert seen == [(signal.SIGTERM, s.stop)]


def test_runnable_objectives_are_the_live_ones_and_the_plan_limit_pauses_that_have_waited(conn, monkeypatch):
    T = 1_800_000_000.0
    monkeypatch.setattr(serve_mod.time, "time", lambda: T)
    iso = lambda t: datetime.fromtimestamp(t, UTC).isoformat()
    pending, running = _objective(conn), _objective(conn)
    old_limit, new_limit, edge = _objective(conn), _objective(conn), _objective(conn)
    other_pause, done, failed = _objective(conn), _objective(conn), _objective(conn)
    plain = _plain_mission(conn)
    _set(conn, pending, "pending")
    _set(conn, running, "running")
    _set(conn, old_limit, "paused", pause_code="plan_limit", updated_at=iso(T - 300.5))
    _set(conn, new_limit, "paused", pause_code="plan_limit", updated_at=iso(T - 299.5))
    _set(conn, edge, "paused", pause_code="plan_limit", updated_at=iso(T - 300))
    _set(conn, other_pause, "paused", pause_code="budget", updated_at=iso(T - 5000))
    _set(conn, done, "succeeded", finished_at=iso(T))
    _set(conn, failed, "failed", finished_at=iso(T))
    got = serve_mod.Serve().runnable_objectives(conn)
    assert got == [m for m in (pending, running, old_limit) if m in got] and set(got) == {pending, running, old_limit}
    assert plain not in got and new_limit not in got and edge not in got and other_pause not in got


def test_runnable_objectives_come_oldest_first(conn):
    a, b, c = _objective(conn), _objective(conn), _objective(conn)
    for i, m in enumerate((c, a, b)):
        conn.execute("UPDATE missions SET created_at=? WHERE id=?", (f"2027-01-0{i + 1}T00:00:00+00:00", m))
    assert serve_mod.Serve().runnable_objectives(conn) == [c, a, b]


def test_other_missions_are_live_ones_that_are_not_objectives(conn):
    s = serve_mod.Serve()
    assert s.other_missions(conn) is False
    _objective(conn)
    assert s.other_missions(conn) is False  # an objective is not "other"
    plain = _plain_mission(conn)
    assert s.other_missions(conn) is True
    _set(conn, plain, "succeeded", finished_at="2027-01-01T00:00:00+00:00")
    assert s.other_missions(conn) is False
    _set(conn, plain, "running")
    assert s.other_missions(conn) is True
    _set(conn, plain, "paused", pause_code="owner_needed")
    assert s.other_missions(conn) is False
    _set(conn, plain, "pending")
    assert s.other_missions(conn) is True


def _plain_mission(conn):
    """A mission with no objective_set event (F12's own kind)."""
    from tanishi.missions import create

    return create.create_mission("do it", [{"capability": "x.y", "input": {}}], conn=conn)


# ---------------------------------------------------------------- the registry for an objective


@pytest.fixture
def built(monkeypatch):
    reg = ToolRegistry()
    box = {"reg": reg}
    import tanishi.runner.__main__ as rmain

    monkeypatch.setattr(rmain, "_build_registry", lambda: (box["reg"], {"adapters": 1}))
    return box


def test_a_personal_objective_gets_no_hands(built):
    for obj in ({"personal": True, "title": "t http://127.0.0.1:9"}, {"title": "t http://127.0.0.1:9"}):
        reg, h = serve_mod._registry_for(obj)
        assert reg is built["reg"] and h is None
        assert "http_get" not in reg.tools and "browser_read" not in reg.contracts


def test_a_non_personal_objective_gets_the_hands_for_its_own_origins_and_no_open_web(built):
    reg = built["reg"]
    for name in serve_mod.OPEN_WEB + ("other_tool",):
        reg.contracts[name] = object()
        reg.tools[name] = object()
    obj = {"personal": False, "title": "Read http://127.0.0.1:9/a", "detail": "then post to http://127.0.0.1:10/orders"}
    got, h = serve_mod._registry_for(obj)
    try:
        assert got is reg and isinstance(h, hands.Hands)
        assert h.allowed_origins == ["http://127.0.0.1:9", "http://127.0.0.1:10"]
        for name in ("browser_read", "browser_submit_form", "http_get", "http_post_json", "workspace_write", "workspace_check"):
            assert name in reg.tools and name in reg.contracts
        for name in serve_mod.OPEN_WEB:
            assert name not in reg.tools and name not in reg.contracts
        assert "other_tool" in reg.tools and "other_tool" in reg.contracts
    finally:
        h.close()


def test_the_objective_text_is_its_title_and_its_detail(built):
    _r, h = serve_mod._registry_for({"personal": False, "title": "Go to http://127.0.0.1:9", "detail": None})
    assert h.allowed_origins == ["http://127.0.0.1:9"]
    h.close()
    _r, h = serve_mod._registry_for({"personal": False, "title": None, "detail": "Go to http://127.0.0.1:8"})
    assert h.allowed_origins == ["http://127.0.0.1:8"]
    h.close()
    _r, h = serve_mod._registry_for({"personal": False})
    assert h.allowed_origins == []
    h.close()
    _r, h = serve_mod._registry_for({"personal": False, "title": "a http://127.0.0.1:7", "detail": "b http://127.0.0.1:6"})
    assert h.allowed_origins == ["http://127.0.0.1:7", "http://127.0.0.1:6"]
    h.close()


def test_registry_for_annotations_evaluate():
    typing.get_type_hints(serve_mod._registry_for, vars(serve_mod))
    typing.get_type_hints(serve_mod._epoch)
    typing.get_type_hints(serve_mod.main)
    typing.get_type_hints(serve_mod.Serve.__init__)
    typing.get_type_hints(serve_mod.Serve.hooks, vars(serve_mod))


# ---------------------------------------------------------------- StepRunner


def _settle_probe(monkeypatch):
    seen = []
    monkeypatch.setattr(runner.Runner, "_settle", lambda self, mid: seen.append(mid))
    return seen


def test_step_runner_claims_around_objectives(conn):
    assert serve_mod.StepRunner._CLAIM != runner.Runner._CLAIM
    assert ("AND NOT EXISTS (SELECT 1 FROM events e WHERE e.session_id = m.id AND e.kind = 'objective_set')"
            in serve_mod.StepRunner._CLAIM)
    assert "WHERE m.state IN ('pending', 'running') AND NOT EXISTS" in serve_mod.StepRunner._CLAIM
    assert serve_mod.StepRunner._CLAIM.count("NOT EXISTS (SELECT 1 FROM events e") == 1


def test_step_runner_settles_only_what_is_not_an_objective(conn, monkeypatch):
    seen = _settle_probe(monkeypatch)
    obj = _objective(conn)
    plain = _plain_mission(conn)
    done_plain = _plain_mission(conn)
    _set(conn, done_plain, "succeeded", finished_at="2027-01-01T00:00:00+00:00")
    r = serve_mod.StepRunner(ToolRegistry())
    r.conn = conn
    r._settle_all()
    assert seen == [plain]
    seen.clear()
    r._settle(obj)
    assert seen == []
    r._settle(plain)
    assert seen == [plain]
    assert obj


# ---------------------------------------------------------------- hooks


@pytest.fixture
def hook_env(monkeypatch):
    log = {"after": [], "emit": [], "tick": []}
    from tanishi.compiler import learn
    from tanishi.proof import harness

    def after_mission(mid):
        log["after"].append(mid)
        r = log.get("after_result", [1, 2])
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(learn, "after_mission", after_mission)
    monkeypatch.setattr(harness, "tick", lambda rid: log["tick"].append(rid) or (_ for _ in ()).throw(log["tick_error"])
                        if log.get("tick_error") else log["tick"].append(rid))
    real_emit = serve_mod.events.emit

    def emit(kind, payload, actor=None, session_id=None):
        log["emit"].append((kind, payload, actor, session_id))
        if log.get("emit_error"):
            raise log["emit_error"]
        return real_emit(kind, payload, actor=actor, session_id=session_id)

    monkeypatch.setattr(serve_mod.events, "emit", emit)
    return log


def _ended(conn, state="succeeded", finished="2027-01-01T00:00:00+00:00"):
    m = _objective(conn)
    _set(conn, m, state, finished_at=finished)
    return m


def test_hooks_compile_each_ended_mission_once_and_write_the_marker(conn, hook_env):
    a = _ended(conn, "succeeded", "2027-01-02T00:00:00+00:00")
    b = _ended(conn, "failed", "2027-01-01T00:00:00+00:00")
    c = _ended(conn, "cancelled", "2027-01-03T00:00:00+00:00")
    live = _objective(conn)
    _set(conn, live, "running")
    s = serve_mod.Serve()
    s.hooks(conn)
    assert hook_env["after"] == [b, a, c]  # by the time each ended
    kinds = [(k, p, act, sid) for k, p, act, sid in hook_env["emit"]]
    assert kinds == [("after_mission_hook", {"mission_id": m, "candidates": 2, "ok": True}, "l3.f17", m) for m in (b, a, c)]
    s.hooks(conn)  # the markers are in the log: nothing is compiled twice
    assert hook_env["after"] == [b, a, c]


def test_hooks_note_a_compiler_that_fails_and_go_on(conn, hook_env):
    a = _ended(conn)
    hook_env["after_result"] = ValueError("bad")
    serve_mod.Serve().hooks(conn)
    assert hook_env["emit"] == [("after_mission_hook", {"mission_id": a, "ok": False, "error": "ValueError"}, "l3.f17", a)]
    hook_env["after_result"] = []
    b = _ended(conn, "failed", "2027-01-05T00:00:00+00:00")
    serve_mod.Serve().hooks(conn)
    assert any(p == {"mission_id": b, "candidates": 0, "ok": True} for _k, p, _a, _s in hook_env["emit"])


def test_hooks_survive_a_marker_that_cannot_be_written(conn, hook_env, caplog):
    a = _ended(conn, "succeeded", "2027-01-01T00:00:00+00:00")
    b = _ended(conn, "succeeded", "2027-01-02T00:00:00+00:00")
    hook_env["emit_error"] = RuntimeError("log full")
    with caplog.at_level(logging.WARNING, logger=serve_mod.logger.name):
        serve_mod.Serve().hooks(conn)
    assert hook_env["after"] == [a, b]
    assert [r.getMessage() for r in caplog.records if "marker" in r.getMessage()] == [
        "after_mission marker not written: RuntimeError"] * 2


def test_hooks_write_the_proof_tick_every_five_minutes(conn, hook_env, monkeypatch):
    now = {"t": 1000.0}
    monkeypatch.setattr(serve_mod.time, "monotonic", lambda: now["t"])
    s = serve_mod.Serve()
    s.hooks(conn)
    assert hook_env["tick"] == [s.runner_id] and s._last_tick == 1000.0
    now["t"] = 1299.9
    s.hooks(conn)
    assert len(hook_env["tick"]) == 1
    now["t"] = 1300.0
    s.hooks(conn)
    assert len(hook_env["tick"]) == 2 and s._last_tick == 1300.0
    now["t"] = 1500.0
    s.hooks(conn)
    assert len(hook_env["tick"]) == 2


def test_hooks_survive_a_tick_that_fails(conn, hook_env, monkeypatch, caplog):
    hook_env["tick_error"] = RuntimeError("no harness")
    monkeypatch.setattr(serve_mod.time, "monotonic", lambda: 5000.0)
    s = serve_mod.Serve()
    with caplog.at_level(logging.WARNING, logger=serve_mod.logger.name):
        s.hooks(conn)
    assert s._last_tick == 5000.0
    assert "proof tick not written: RuntimeError" in [r.getMessage() for r in caplog.records]


def test_hooks_ignore_markers_without_a_mission(conn, hook_env):
    a = _ended(conn)
    events_mod = serve_mod.events
    events_mod.emit("after_mission_hook", {"ok": True}, actor="x", session_id=None)
    serve_mod.Serve().hooks(conn)
    assert hook_env["after"] == [a]


# ---------------------------------------------------------------- drive


class FakeRunner:
    made: typing.ClassVar[list] = []

    def __init__(self, registry, **kw):
        self.registry, self.kw = registry, kw
        self.seen_current = None
        FakeRunner.made.append(self)

    def resume(self, mid):
        self.seen_current = FakeRunner.owner.current
        if FakeRunner.boom:
            raise FakeRunner.boom
        return FakeRunner.code

    def stop(self):
        pass


FakeRunner.owner = None
FakeRunner.boom = None
FakeRunner.code = 0


def test_drive_runs_one_objective_and_puts_its_caps_in_place(conn, monkeypatch):
    mid = _objective(conn, personal=False)
    FakeRunner.made, FakeRunner.boom, FakeRunner.code = [], None, 7
    s = serve_mod.Serve()
    FakeRunner.owner = s
    closed, installs = [], []
    h = types.SimpleNamespace(close=lambda: closed.append(1))
    monkeypatch.setattr(serve_mod, "_registry_for", lambda obj: ("REG", h))
    monkeypatch.setattr(serve_mod, "_objective_runner_class", lambda: FakeRunner)
    monkeypatch.setattr(s, "_install", lambda: installs.append(1))
    assert s.drive(mid) == 7
    assert FakeRunner.made[0].registry == "REG" and FakeRunner.made[0].seen_current is FakeRunner.made[0]
    assert s.current is None and closed == [1] and installs == [1]
    caps = {r[0]: r[1] for r in conn.execute("SELECT resource, cap FROM budgets WHERE mission_id=?", (mid,))}
    assert caps["brain_calls"] == 40.0 and set(caps) >= {"seconds", "tokens", "usd", "attempts"}


def test_drive_without_hands_and_after_a_failure_still_cleans_up(conn, monkeypatch):
    mid = _objective(conn)
    s = serve_mod.Serve()
    FakeRunner.made, FakeRunner.code = [], 0
    FakeRunner.owner = s
    FakeRunner.boom = RuntimeError("crash")
    closed, installs = [], []
    monkeypatch.setattr(serve_mod, "_registry_for", lambda obj: ("REG", types.SimpleNamespace(close=lambda: closed.append(1))))
    monkeypatch.setattr(serve_mod, "_objective_runner_class", lambda: FakeRunner)
    monkeypatch.setattr(s, "_install", lambda: installs.append(1))
    with pytest.raises(RuntimeError):
        s.drive(mid)
    assert s.current is None and closed == [1] and installs == [1]
    FakeRunner.boom = None
    monkeypatch.setattr(serve_mod, "_registry_for", lambda obj: ("REG", None))
    assert s.drive(mid) == 0 and closed == [1]


def test_drive_of_an_unknown_mission_builds_nothing(conn, monkeypatch):
    s = serve_mod.Serve()
    monkeypatch.setattr(serve_mod, "_registry_for", lambda obj: pytest.fail("registry built"))
    monkeypatch.setattr(serve_mod, "_objective_runner_class", lambda: pytest.fail("runner built"))
    with pytest.raises(sqlite3.IntegrityError):  # the caps are given before the objective is looked at (see the run note)
        s.drive("nope")
    assert s.current is None


def test_run_others_runs_the_step_runner_and_lets_go(monkeypatch):
    import tanishi.runner.__main__ as rmain

    monkeypatch.setattr(rmain, "_build_registry", lambda: ("REG", {"a": 1}))
    s = serve_mod.Serve()
    seen = {}

    class Step:
        def __init__(self, registry, **kw):
            seen["init"] = (registry, kw)

        def run(self):
            seen["current"] = s.current
            if seen.get("boom"):
                raise seen["boom"]

    monkeypatch.setattr(serve_mod, "StepRunner", Step)
    s.run_others()
    assert seen["init"] == ("REG", {"adapters": {"a": 1}, "until_idle": True, "require_contract": True})
    assert isinstance(seen["current"], Step) and s.current is None
    seen["boom"] = RuntimeError("x")
    with pytest.raises(RuntimeError):
        s.run_others()
    assert s.current is None


# ---------------------------------------------------------------- the loop


@pytest.fixture
def loop(monkeypatch):
    """A Serve whose parts are scripted; the run ends when `until_idle` finds nothing, or after 6 turns (a failure)."""
    s = serve_mod.Serve(until_idle=True)
    log = []
    script = {"objectives": [[]], "others": [False], "drive_raises": {}, "stop_in_drive": None}
    s.turns = 0

    def runnable(conn):
        s.turns += 1
        if s.turns > 6:
            raise AssertionError("the loop did not end")
        return list(script["objectives"][min(s.turns - 1, len(script["objectives"]) - 1)])

    def others(conn):
        return script["others"][min(s.turns - 1, len(script["others"]) - 1)]

    def drive(mid):
        log.append(("drive", mid))
        if script["stop_in_drive"] == mid:
            s.stopping = True
        if mid in script["drive_raises"]:
            raise script["drive_raises"][mid]
        return 0

    monkeypatch.setattr(s, "runnable_objectives", runnable)
    monkeypatch.setattr(s, "other_missions", others)
    monkeypatch.setattr(s, "drive", drive)
    monkeypatch.setattr(s, "run_others", lambda: log.append(("others",)))
    monkeypatch.setattr(s, "hooks", lambda conn: log.append(("hooks",)))
    monkeypatch.setattr(s, "_install", lambda: log.append(("install",)))
    monkeypatch.setattr(serve_mod, "_sleep", lambda secs, serve: log.append(("sleep", secs)))
    monkeypatch.setattr(safety, "require_safe_sqlite", lambda *a, **k: "3.50.7")
    monkeypatch.setenv("TANISHI_PLAN_BRAIN", "")
    durable = []
    real_durable = db.set_durable
    monkeypatch.setattr(db, "set_durable", lambda v: (durable.append(v), real_durable(v))[1])
    s.durable = durable
    clock = Clock(10.0)
    monkeypatch.setattr(serve_mod, "time", types.SimpleNamespace(monotonic=clock.monotonic, sleep=clock.sleep, time=lambda: 0.0))
    return s, log, script, clock


def test_run_with_nothing_to_do_ends_at_once_in_until_idle(loop):
    s, log, _script, _c = loop
    assert s.run() == 0
    assert log == [("install",), ("hooks",)] and s.durable[0] is True


def test_run_refuses_an_unsafe_sqlite(loop, monkeypatch, capsys):
    s, log, _script, _c = loop

    def unsafe(*a, **k):
        raise safety.UnsafeSQLite("SQLite 3.40 can corrupt WAL")

    monkeypatch.setattr(safety, "require_safe_sqlite", unsafe)
    assert s.run() == runner.EXIT_UNSAFE_SQLITE
    assert capsys.readouterr().err == "SQLite 3.40 can corrupt WAL\n"
    assert log == [] and s.durable == []  # nothing was set up


def test_run_makes_the_database_durable_and_chooses_the_plan_brain(loop, monkeypatch):
    s, _log, _script, _c = loop
    monkeypatch.setenv("TANISHI_CLAUDE_PLAN", "x")
    monkeypatch.delenv("TANISHI_CLAUDE_PLAN")
    monkeypatch.setenv("TANISHI_PLAN_BRAIN", "claude:opus")
    s.run()
    assert s.durable[0] is True and os.environ["TANISHI_CLAUDE_PLAN"] == "1"
    monkeypatch.setenv("TANISHI_CLAUDE_PLAN", "owner-set")
    s2 = serve_mod.Serve(until_idle=True)
    monkeypatch.setattr(s2, "runnable_objectives", lambda conn: [])
    monkeypatch.setattr(s2, "other_missions", lambda conn: False)
    monkeypatch.setattr(s2, "hooks", lambda conn: None)
    monkeypatch.setattr(s2, "_install", lambda: None)
    s2.run()
    assert os.environ["TANISHI_CLAUDE_PLAN"] == "owner-set"


def test_run_without_the_plan_brain_leaves_the_environment_alone(loop, monkeypatch):
    s, _log, _script, _c = loop
    monkeypatch.setenv("TANISHI_CLAUDE_PLAN", "x")
    monkeypatch.delenv("TANISHI_CLAUDE_PLAN")
    monkeypatch.setenv("TANISHI_PLAN_BRAIN", "ollama:gemma3:4b")
    s.run()
    assert "TANISHI_CLAUDE_PLAN" not in os.environ


def test_run_drives_each_objective_in_order_and_then_runs_the_others(loop):
    s, log, script, _c = loop
    script["objectives"] = [["a", "b"], []]
    script["others"] = [True, False]
    assert s.run() == 0
    assert log[0] == ("install",) and s.durable[0] is True
    body = log[1:]
    assert body[:2] == [("drive", "a"), ("sleep", 2.0)]
    drives = [e for e in body if e[0] == "drive"]
    assert drives == [("drive", "a"), ("drive", "b")]
    assert body.index(("others",)) > body.index(("drive", "b")) and body.count(("others",)) == 1
    assert body.count(("hooks",)) == 2


def test_run_stops_driving_when_told_to_stop_and_does_not_run_the_others(loop):
    s, log, script, _c = loop
    script["objectives"] = [["a", "b"]]
    script["others"] = [True]
    script["stop_in_drive"] = "a"
    assert s.run() == 0
    assert [e for e in log if e[0] == "drive"] == [("drive", "a")]
    assert ("others",) not in log
    assert log.count(("hooks",)) == 1


def test_run_checks_for_a_stop_before_each_objective(loop):
    s, log, script, _c = loop
    script["objectives"] = [["a", "b", "c"]]
    s.stopping = False
    script["stop_in_drive"] = "b"
    s.run()
    assert [e for e in log if e[0] == "drive"] == [("drive", "a"), ("drive", "b")]


def test_run_never_starts_when_already_stopping(loop):
    s, log, _script, _c = loop
    s.stopping = True
    assert s.run() == 0
    assert log == [("install",)] and s.durable[0] is True


def test_run_logs_an_objective_that_crashed_and_goes_on(loop, caplog):
    s, log, script, _c = loop
    script["objectives"] = [["a", "b"], []]
    script["drive_raises"] = {"a": RuntimeError("boom")}
    with caplog.at_level(logging.WARNING, logger=serve_mod.logger.name):
        assert s.run() == 0
    assert [e for e in log if e[0] == "drive"] == [("drive", "a"), ("drive", "b")]
    rec = [r for r in caplog.records if "stopped with" in r.getMessage()]
    assert len(rec) == 1 and rec[0].getMessage() == "objective a stopped with RuntimeError"
    assert rec[0].exc_info is not None and rec[0].exc_info[0] is RuntimeError


def test_run_does_not_swallow_a_keyboard_interrupt(loop):
    s, _log, script, _c = loop
    script["objectives"] = [["a"]]
    script["drive_raises"] = {"a": KeyboardInterrupt()}
    with pytest.raises(KeyboardInterrupt):
        s.run()


@pytest.mark.parametrize("elapsed,sleeps", [(0.5, True), (0.999, True), (1.0, False), (1.5, False), (30.0, False)])
def test_run_waits_a_poll_after_an_objective_that_could_not_move(loop, elapsed, sleeps):
    s, log, script, clock = loop
    script["objectives"] = [["a"], []]

    def slow_drive(mid):
        log.append(("drive", mid))
        clock.now += elapsed
        return 0

    s.drive = slow_drive
    s.run()
    assert (("sleep", 2.0) in log) is sleeps


def test_run_waits_a_poll_when_there_is_no_objective_and_is_not_until_idle(loop):
    s, log, script, _c = loop
    s.until_idle = False
    script["objectives"] = [[], []]
    script["others"] = [True, True]

    def stop_after_two(conn):
        log.append(("hooks",))
        if log.count(("hooks",)) == 2:
            s.stopping = True

    s.hooks = stop_after_two
    assert s.run() == 0
    assert log.count(("sleep", 2.0)) == 2 and log.count(("others",)) == 2


def test_run_keeps_going_when_there_is_something_and_only_ends_in_until_idle_when_there_is_nothing(loop):
    s, log, script, _c = loop
    script["objectives"] = [[], [], []]
    script["others"] = [True, False, False]
    s.run()
    assert s.turns == 2  # with others the first turn goes on; the second has nothing
    assert log.count(("others",)) == 1
    s2, log2, script2, _c2 = loop  # same objects: exercise until_idle False with objectives present
    s2.turns = 0
    s2.until_idle = True
    script2["objectives"] = [["a"], []]
    script2["others"] = [False, False]
    log2.clear()
    s2.run()
    assert s2.turns == 2


def test_run_does_not_end_on_until_idle_while_objectives_or_others_remain(loop):
    s, log, script, _c = loop
    script["objectives"] = [["a"], ["a"], []]
    script["others"] = [False, False, False]
    s.run()
    assert s.turns == 3
    s.turns, log[:] = 0, []
    script["objectives"] = [[], [], []]
    script["others"] = [True, True, False]
    s.run()
    assert s.turns == 3


def test_run_without_until_idle_only_stops_when_told(loop):
    s, log, script, _c = loop
    s.until_idle = False
    script["objectives"] = [[]]
    script["others"] = [False]

    def hooks(conn):
        log.append(("hooks",))
        if s.turns >= 3:
            s.stopping = True

    s.hooks = hooks
    assert s.run() == 0 and s.turns == 3
    assert log.count(("sleep", 2.0)) == 3


# ---------------------------------------------------------------- the objective runner


@pytest.fixture
def orunner(conn, monkeypatch):
    cls = serve_mod._objective_runner_class()
    r = cls(ToolRegistry())
    r.conn = conn
    yield r
    r._brain_pool.shutdown(wait=False)


def _mission_with_steps(conn, n=2, estimate=None):
    mid = _objective(conn, personal=False)
    objective_mod.ensure_caps(conn, mid)
    _set(conn, mid, "running")
    steps = []
    for i in range(n):
        kit.add_step(conn, mid, i, "x.y", {"n": i}, f"key-{mid[:6]}-{i}", state="claimed")
        sid = conn.execute("SELECT id FROM mission_steps WHERE idem_key=?", (f"key-{mid[:6]}-{i}",)).fetchone()[0]
        steps.append(types.SimpleNamespace(id=sid, mission_id=mid, node_id=f"node-{i}", seq=i, idem_key=f"key-{mid[:6]}-{i}",
                                           policy=policy.Policy(estimate=estimate if estimate is not None else {})))
    return mid, steps


def _budget(conn, mid, resource):
    r = conn.execute("SELECT cap, reserved, spent FROM budgets WHERE mission_id=? AND resource=?", (mid, resource)).fetchone()
    return None if r is None else (r["cap"], r["reserved"], r["spent"])


def test_the_objective_runner_is_a_plan_runner_with_two_in_parallel_and_eight_rounds(orunner):
    assert isinstance(orunner, PlanRunner)
    assert orunner.max_parallel == 2 and orunner.max_unmet == 8 and orunner._holds == {} and orunner._mid is None
    r2 = serve_mod._objective_runner_class()(ToolRegistry(), lease_ms=1234)
    try:
        assert r2.lease_ms == 1234
    finally:
        r2._brain_pool.shutdown(wait=False)


def test_the_runner_remembers_the_mission_it_works_on(orunner, monkeypatch):
    monkeypatch.setattr(PlanRunner, "_work", lambda self, mid: 9)
    assert orunner._work("m1") == 9 and orunner._mid == "m1"


def test_claimed_steps_each_reserve_an_attempt_and_their_estimate(orunner, conn, monkeypatch):
    mid, steps = _mission_with_steps(conn, 2, {"seconds": 2.0, "tokens": 10})
    monkeypatch.setattr(PlanRunner, "_claim_steps", lambda self, sids: list(steps))
    monkeypatch.setattr(serve_mod.time, "monotonic", lambda: 55.0)
    assert orunner._claim_steps([1, 2]) == steps
    assert _budget(conn, mid, "attempts")[1] == 2.0 and _budget(conn, mid, "seconds")[1] == 4.0
    assert _budget(conn, mid, "tokens")[1] == 20.0 and _budget(conn, mid, "usd")[1] == 0.0
    assert set(orunner._holds) == {steps[0].id, steps[1].id}
    hold, t0 = orunner._holds[steps[0].id]
    assert t0 == 55.0 and set(hold) == {"attempts", "seconds", "tokens"}


def test_claimed_steps_with_no_estimate_reserve_only_the_attempt(orunner, conn, monkeypatch):
    mid, steps = _mission_with_steps(conn, 1, {})
    monkeypatch.setattr(PlanRunner, "_claim_steps", lambda self, sids: list(steps))
    orunner._claim_steps([1])
    assert _budget(conn, mid, "attempts")[1] == 1.0
    assert _budget(conn, mid, "seconds")[1] == 0.0 and _budget(conn, mid, "tokens")[1] == 0.0


def test_a_step_the_cap_refuses_goes_back_with_the_ones_after_it_and_the_mission_pauses(orunner, conn, monkeypatch):
    mid, steps = _mission_with_steps(conn, 3, {})
    conn.execute("UPDATE budgets SET cap=1 WHERE mission_id=? AND resource='attempts'", (mid,))
    for s in steps:
        conn.execute("INSERT INTO goals(id, parent_id, owner, title, rank, status, created_at) VALUES (?,?,?,?,?,?,?)",
                     (s.node_id, None, "user", "t", 0.5, "plan", "2027-01-01T00:00:00+00:00"))
        conn.execute("INSERT INTO plan_nodes(goal_id, mission_id, kind, capability, done_check, state, plan_version, "
                     "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                     (s.node_id, mid, "task", "x.y", "{}", "running", 1, "2027-01-01", "2027-01-01"))
    monkeypatch.setattr(PlanRunner, "_claim_steps", lambda self, sids: list(steps))
    guards, pauses = [], []
    orunner._guard = lambda step, sql, states, **kw: guards.append((step.id, sql, states))
    orunner._pause = lambda m, code, text: pauses.append((m, code, text))
    got = orunner._claim_steps([1, 2, 3])
    assert got == [steps[0]]
    assert guards == [(s.id, "state='ready', attempt=attempt-1, lease_owner=NULL, lease_until_ms=0", ("claimed",))
                      for s in steps[1:]]
    states = {r[0]: r[1] for r in conn.execute("SELECT goal_id, state FROM plan_nodes WHERE mission_id=?", (mid,))}
    assert states == {"node-0": "running", "node-1": "planned", "node-2": "planned"}
    assert len(pauses) == 1 and pauses[0][:2] == (mid, "budget")
    assert pauses[0][2].startswith("a cap stopped a task: the attempts cap would be exceeded")
    assert set(orunner._holds) == {steps[0].id}


def test_a_cap_already_used_up_refuses_even_a_free_step(orunner, conn, monkeypatch):
    mid, steps = _mission_with_steps(conn, 1, {})
    conn.execute("UPDATE budgets SET spent=cap+1 WHERE mission_id=? AND resource='usd'", (mid,))
    monkeypatch.setattr(PlanRunner, "_claim_steps", lambda self, sids: list(steps))
    pauses = []
    orunner._guard = lambda *a, **k: None
    orunner._pause = lambda m, code, text: pauses.append((m, code, text))
    assert orunner._claim_steps([1]) == []
    assert pauses and pauses[0][2].startswith("a cap stopped a task: the usd cap is already used up")


def test_a_step_that_ends_settles_its_hold_and_charges_the_time(orunner, conn, monkeypatch):
    mid, steps = _mission_with_steps(conn, 1, {"seconds": 5.0})
    clock = {"t": 100.0}
    monkeypatch.setattr(serve_mod.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(PlanRunner, "_claim_steps", lambda self, sids: list(steps))
    orunner._claim_steps([1])
    settled = []
    monkeypatch.setattr(PlanRunner, "_settle", lambda self, step, out: settled.append((step.id, out.kind)))
    clock["t"] = 103.5
    orunner._settle(steps[0], Outcome("ok"))
    assert settled == [(steps[0].id, "ok")] and steps[0].id not in orunner._holds
    assert _budget(conn, mid, "attempts")[1:] == (0.0, 1.0)  # the attempt is charged in full
    assert _budget(conn, mid, "seconds")[1:] == (0.0, 3.5)  # and the time that really passed


@pytest.mark.parametrize("kind", ["denied", "plan_limit"])
def test_a_step_the_warden_refused_or_the_plan_limit_stopped_costs_nothing(orunner, conn, monkeypatch, kind):
    mid, steps = _mission_with_steps(conn, 1, {"seconds": 5.0})
    monkeypatch.setattr(PlanRunner, "_claim_steps", lambda self, sids: list(steps))
    orunner._claim_steps([1])
    monkeypatch.setattr(PlanRunner, "_settle", lambda self, step, out: None)
    orunner._settle(steps[0], Outcome(kind))
    assert _budget(conn, mid, "attempts")[1:] == (0.0, 0.0) and _budget(conn, mid, "seconds")[1:] == (0.0, 0.0)


@pytest.mark.parametrize("kind", ["failed", "unknown", "verify_failed"])
def test_every_other_outcome_is_charged(orunner, conn, monkeypatch, kind):
    mid, steps = _mission_with_steps(conn, 1, {})
    monkeypatch.setattr(PlanRunner, "_claim_steps", lambda self, sids: list(steps))
    orunner._claim_steps([1])
    monkeypatch.setattr(PlanRunner, "_settle", lambda self, step, out: None)
    orunner._settle(steps[0], Outcome(kind))
    assert _budget(conn, mid, "attempts")[1:] == (0.0, 1.0)


def test_a_step_that_breaks_the_settling_still_settles_its_hold(orunner, conn, monkeypatch):
    mid, steps = _mission_with_steps(conn, 1, {})
    monkeypatch.setattr(PlanRunner, "_claim_steps", lambda self, sids: list(steps))
    orunner._claim_steps([1])

    def boom(self, step, out):
        raise RuntimeError("settle broke")

    monkeypatch.setattr(PlanRunner, "_settle", boom)
    with pytest.raises(RuntimeError, match="settle broke"):
        orunner._settle(steps[0], Outcome("ok"))
    assert _budget(conn, mid, "attempts")[1:] == (0.0, 1.0)


def test_a_step_with_no_hold_settles_without_the_budget(orunner, conn, monkeypatch):
    mid, steps = _mission_with_steps(conn, 1, {})
    seen = []
    monkeypatch.setattr(PlanRunner, "_settle", lambda self, step, out: seen.append(out.kind))
    orunner._settle(steps[0], Outcome("ok"))
    assert seen == ["ok"] and _budget(conn, mid, "attempts")[1:] == (0.0, 0.0)


def test_a_hold_that_cannot_be_settled_is_noted_and_not_raised(orunner, conn, monkeypatch, caplog):
    _mid, steps = _mission_with_steps(conn, 1, {})
    monkeypatch.setattr(PlanRunner, "_claim_steps", lambda self, sids: list(steps))
    orunner._claim_steps([1])
    hold, _t0 = orunner._holds[steps[0].id]
    budget.release(hold, conn=conn)  # already given back: settling it again is refused
    monkeypatch.setattr(PlanRunner, "_settle", lambda self, step, out: None)
    with caplog.at_level(logging.WARNING, logger=serve_mod.logger.name):
        orunner._settle(steps[0], Outcome("ok"))
    assert "budget hold not settled: ValueError" in [r.getMessage() for r in caplog.records]
    orunner._holds[steps[0].id] = ({"attempts": 999999}, 0.0)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=serve_mod.logger.name):
        orunner._settle(steps[0], Outcome("denied"))
    assert "budget hold not settled: KeyError" in [r.getMessage() for r in caplog.records]


# ---- the brain calls


def _ask_env(orunner, monkeypatch, reply=None, error=None):
    def parent_ask(self, request):
        if error:
            raise error
        return reply if reply is not None else {"ok": True}

    monkeypatch.setattr(PlanRunner, "_ask", parent_ask)


def test_a_brain_call_reserves_one_call_and_settles_it_with_the_time(orunner, conn, monkeypatch):
    mid, _steps = _mission_with_steps(conn, 0)
    orunner._mid = mid
    _ask_env(orunner, monkeypatch, {"plan": 1})
    clock = Clock(50.0)
    monkeypatch.setattr(serve_mod, "time", types.SimpleNamespace(monotonic=clock.monotonic, sleep=clock.sleep))
    monkeypatch.setattr(PlanRunner, "_ask", lambda self, request: (setattr(clock, "now", clock.now + 2.5), {"plan": 1})[1])
    assert orunner._ask({"kind": "plan"}) == {"plan": 1}
    assert _budget(conn, mid, "brain_calls")[1:] == (0.0, 1.0)
    assert _budget(conn, mid, "seconds")[1:] == (0.0, 2.5)


def test_a_brain_call_that_fails_gives_its_hold_back_and_still_charges_the_time(orunner, conn, monkeypatch):
    mid, _s = _mission_with_steps(conn, 0)
    orunner._mid = mid
    clock = Clock(50.0)
    monkeypatch.setattr(serve_mod, "time", types.SimpleNamespace(monotonic=clock.monotonic, sleep=clock.sleep))

    def failing(self, request):
        clock.now += 1.5
        raise brains.BrainError("no reply")

    monkeypatch.setattr(PlanRunner, "_ask", failing)
    with pytest.raises(brains.BrainError):
        orunner._ask({})
    assert _budget(conn, mid, "brain_calls")[1:] == (0.0, 0.0)
    assert _budget(conn, mid, "seconds")[1:] == (0.0, 1.5)


def test_a_brain_call_that_the_cap_refuses_pauses_the_mission_and_is_a_plan_limit(orunner, conn, monkeypatch):
    mid, _s = _mission_with_steps(conn, 0)
    orunner._mid = mid
    conn.execute("UPDATE budgets SET spent=cap WHERE mission_id=? AND resource='brain_calls'", (mid,))
    _ask_env(orunner, monkeypatch)
    calls = []
    monkeypatch.setattr(PlanRunner, "_ask", lambda self, request: calls.append(1))
    pauses = []
    orunner._pause = lambda m, code, text: pauses.append((m, code, text))
    with pytest.raises(brains.PlanLimitReached) as e:
        orunner._ask({})
    assert type(e.value).__name__ == "_BudgetStop" and str(e.value).startswith("the brain_calls cap would be exceeded")
    assert e.value.__suppress_context__ is True and calls == []
    assert len(pauses) == 1 and pauses[0][:2] == (mid, "budget")
    assert pauses[0][2] == f"a cap stopped a call to the plan brain: {e.value}"


def test_a_brain_call_after_a_cap_already_used_up_is_refused_too(orunner, conn, monkeypatch):
    mid, _s = _mission_with_steps(conn, 0)
    orunner._mid = mid
    conn.execute("UPDATE budgets SET spent=cap+1 WHERE mission_id=? AND resource='tokens'", (mid,))
    orunner._pause = lambda *a: None
    monkeypatch.setattr(PlanRunner, "_ask", lambda self, request: pytest.fail("asked"))
    with pytest.raises(brains.PlanLimitReached, match="the tokens cap is already used up"):
        orunner._ask({})


def test_a_brain_call_outside_a_mission_is_not_metered(orunner, conn, monkeypatch):
    _ask_env(orunner, monkeypatch, {"x": 1})
    assert orunner._mid is None
    assert orunner._ask({}) == {"x": 1}
    assert conn.execute("SELECT count(*) FROM budgets").fetchone()[0] == 0


def test_a_brain_call_with_no_brain_cap_is_not_held_or_charged(orunner, conn, monkeypatch):
    mid, _s = _mission_with_steps(conn, 0)
    orunner._mid = mid
    conn.execute("DELETE FROM budgets WHERE mission_id=? AND resource='brain_calls'", (mid,))
    _ask_env(orunner, monkeypatch, {"x": 1})
    assert orunner._ask({}) == {"x": 1}
    assert _budget(conn, mid, "seconds")[1:] == (0.0, 0.0)


def test_a_brain_call_whose_settling_fails_is_noted_and_the_reply_still_returned(orunner, conn, monkeypatch, caplog):
    mid, _s = _mission_with_steps(conn, 0)
    orunner._mid = mid

    def settle(hold, **kw):
        raise ValueError("already settled")

    monkeypatch.setattr(serve_mod.budget, "settle", settle)
    _ask_env(orunner, monkeypatch, {"x": 1})
    with caplog.at_level(logging.WARNING, logger=serve_mod.logger.name):
        assert orunner._ask({}) == {"x": 1}
    assert "brain call not settled: ValueError" in [r.getMessage() for r in caplog.records]


# ---- quarantine and the key the hands see


def test_a_quarantined_step_is_logged_with_its_error_and_handed_on(orunner, monkeypatch, caplog):
    seen = []
    monkeypatch.setattr(PlanRunner, "_quarantine", lambda self, step, exc: seen.append((step, exc)))
    step = types.SimpleNamespace(seq=3, mission_id="m9")
    exc = KeyError("k")
    with caplog.at_level(logging.WARNING, logger=serve_mod.logger.name):
        orunner._quarantine(step, exc)
    assert seen == [(step, exc)]
    [rec] = [r for r in caplog.records if r.name == serve_mod.logger.name]
    assert rec.getMessage() == "step 3 of m9: KeyError" and rec.exc_info[0] is KeyError and rec.exc_info[1] is exc


def test_the_hands_see_the_key_of_the_step_being_acted_on(orunner, monkeypatch):
    import asyncio

    seen = []

    async def act(self, step, spec):
        seen.append(("act", hands.CURRENT_KEY.get(), spec))
        return "outcome"

    def verify(self, step):
        seen.append(("verify", hands.CURRENT_KEY.get()))
        return "verification"

    monkeypatch.setattr(PlanRunner, "_act_and_check", act)
    monkeypatch.setattr(PlanRunner, "_verify_after_lookup", verify)
    step = types.SimpleNamespace(idem_key="the-key")
    assert asyncio.run(orunner._act_and_check(step, {"s": 1})) == "outcome"
    assert orunner._verify_after_lookup(step) == "verification"
    assert seen == [("act", "the-key", {"s": 1}), ("verify", "the-key")]
    assert hands.CURRENT_KEY.get() is None


def test_the_key_is_put_away_even_when_the_step_breaks(orunner, monkeypatch):
    import asyncio

    async def act(self, step, spec):
        raise RuntimeError("x")

    def verify(self, step):
        raise RuntimeError("y")

    monkeypatch.setattr(PlanRunner, "_act_and_check", act)
    monkeypatch.setattr(PlanRunner, "_verify_after_lookup", verify)
    step = types.SimpleNamespace(idem_key="the-key")
    with pytest.raises(RuntimeError):
        asyncio.run(orunner._act_and_check(step, {}))
    with pytest.raises(RuntimeError):
        orunner._verify_after_lookup(step)
    assert hands.CURRENT_KEY.get() is None


def test_module_still_exports_its_names():
    assert sys.modules["tanishi.missions.serve"] is serve_mod and json.dumps({}) == "{}"
    assert objective_mod.BRAIN_CALL_CAP == 40.0


def test_a_brain_call_holds_exactly_one_call_while_it_runs(orunner, conn, monkeypatch):
    mid, _s = _mission_with_steps(conn, 0)
    orunner._mid = mid
    conn.execute("UPDATE budgets SET cap=1 WHERE mission_id=? AND resource='brain_calls'", (mid,))
    during = []

    def parent(self, request):
        during.append(_budget(conn, mid, "brain_calls"))
        return {"ok": 1}

    monkeypatch.setattr(PlanRunner, "_ask", parent)
    assert orunner._ask({}) == {"ok": 1}
    assert during == [(1.0, 1.0, 0.0)]  # the cap of one call is enough for one call
    assert _budget(conn, mid, "brain_calls") == (1.0, 0.0, 1.0)
    pauses = []
    orunner._pause = lambda m, code, text: pauses.append(code)
    with pytest.raises(brains.PlanLimitReached):  # and the one call is now spent
        orunner._ask({})
    assert pauses == ["budget"]


def test_the_objective_runners_annotations_evaluate():
    cls = serve_mod._objective_runner_class()
    for name in ("__init__", "_work", "_claim_steps", "_settle", "_ask", "_quarantine", "_act_and_check", "_verify_after_lookup"):
        typing.get_type_hints(getattr(cls, name), vars(serve_mod), {"Outcome": Outcome})


def test_drive_of_a_mission_with_no_objective_builds_nothing_and_returns_two(conn, monkeypatch):
    from tanishi.plans import store as plans

    mid = _objective(conn)
    monkeypatch.setattr(plans, "load_objective", lambda c, m: None)
    s = serve_mod.Serve()
    monkeypatch.setattr(serve_mod, "_registry_for", lambda obj: pytest.fail("registry built"))
    monkeypatch.setattr(serve_mod, "_objective_runner_class", lambda: pytest.fail("runner built"))
    assert s.drive(mid) == 2 and s.current is None
    assert _budget(conn, mid, "attempts") is not None  # the caps were given first
