"""F13 rule 3: tanishi.missions.heartbeat, the beat worker, timeouts and the watchdog scan.

The worker's loop is driven in the test's own thread against a scripted condition variable, so no thread runs and
nothing sleeps. The scan runs on a real temporary Core State with explicit clock values.
"""
import inspect
import json
import logging
import sqlite3
import types
import typing

import pytest

from tanishi.core_state import l3
from tanishi.missions import create_mission, heartbeat, policy
from tanishi.missions.store import connect

KW = inspect.Parameter.KEYWORD_ONLY
CAPS = {"seconds": 1000, "tokens": 1000, "usd": 1.0, "attempts": 20}


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    monkeypatch.setenv("TANISHI_GUARD", "0")
    monkeypatch.delenv("TANISHI_MISSION_STUCK_GRACE_S", raising=False)


# ---------------------------------------------------------------- constants and the grace setting

def test_defaults_and_signatures():
    assert heartbeat.DEFAULT_TIMEOUT_S == 120.0 and heartbeat.DEFAULT_GRACE_S == 30.0
    assert inspect.signature(heartbeat.scan).parameters["now_ms"].kind is KW
    assert typing.get_type_hints(heartbeat.scan)["now_ms"] == (int | None)
    assert typing.get_type_hints(heartbeat.explicit_timeout)["return"] == (float | None)
    assert typing.get_type_hints(heartbeat.HeartbeatWorker.__init__)["db_path"] == (str | None)


def test_grace_comes_from_the_environment_never_below_zero(monkeypatch):
    assert heartbeat.grace_s() == 30.0
    for text, want in (("2.5", 2.5), ("0", 0.0), ("-5", 0.0), ("abc", 30.0), ("", 30.0)):
        monkeypatch.setenv("TANISHI_MISSION_STUCK_GRACE_S", text)
        assert heartbeat.grace_s() == want, text


# ---------------------------------------------------------------- the worker

class Cond:
    """A condition variable whose waits run a script instead of blocking."""

    def __init__(self, script):
        self.script, self.waits = list(script), []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def wait(self, timeout=None):
        self.waits.append(timeout)
        assert len(self.waits) < 20, "the loop did not stop"
        fn = self.script.pop(0) if self.script else None
        if fn:
            fn()

    def notify_all(self):
        pass


class Closable:
    closed = 0

    def close(self):
        self.closed += 1


def worker(script, target, monkeypatch, *, now=100.0):
    w = heartbeat.HeartbeatWorker(None, 1000)
    w._cond = Cond(script)
    w._target = target
    beats = []
    w._beat = lambda step, fence: beats.append((step, fence))
    monkeypatch.setattr(heartbeat, "time", types.SimpleNamespace(monotonic=lambda: now))

    def quit_():
        w._quit = True

    return w, beats, quit_


def test_a_new_worker_is_a_named_daemon_that_remembers_its_settings():
    w = heartbeat.HeartbeatWorker("/x/db", 4321)
    assert (w.name, w.daemon, w.db_path, w.lease_ms) == ("mission-heartbeat", True, "/x/db", 4321)
    assert w._target is None and w._quit is False and w._conn is None


def test_watch_sets_the_target_with_its_beat_period_and_deadline(monkeypatch):
    monkeypatch.setattr(heartbeat, "time", types.SimpleNamespace(monotonic=lambda: 1000.0))
    for timeout, period in ((8.0, 1.0), (0.1, 0.05), (200.0, 10.0), (80.0, 10.0), (0.4, 0.05)):
        w = heartbeat.HeartbeatWorker(None, 1)
        w._cond = Cond([])
        started = []
        w.start = lambda s=started: s.append(1)
        w.watch(5, 2, timeout)
        assert w._target == (5, 2, pytest.approx(period), 1000.0 + 2 * timeout + 1.0), timeout
        assert started == [1]


def test_watch_starts_the_thread_only_when_it_is_not_running(monkeypatch):
    monkeypatch.setattr(heartbeat, "time", types.SimpleNamespace(monotonic=lambda: 1.0))
    w = heartbeat.HeartbeatWorker(None, 1)
    w._cond = Cond([])
    started = []
    w.start = lambda: started.append(1)
    w.is_alive = lambda: True
    w.watch(1, 1, 10.0)
    assert started == []


def test_clear_drops_the_target_and_close_stops_and_joins_a_live_thread():
    w = heartbeat.HeartbeatWorker(None, 1)
    w._cond = Cond([])
    w._target = (1, 1, 1.0, 1.0)
    w.clear()
    assert w._target is None
    joined = []
    w.join = lambda **kw: joined.append(kw)
    w.is_alive = lambda: False
    w.close()
    assert w._quit is True and joined == []
    w.is_alive = lambda: True
    w.close()
    assert joined == [{"timeout": 5}]


def test_the_loop_beats_once_per_period_for_the_step_it_was_given(monkeypatch):
    w, beats, quit_ = worker([None, None], (5, 2, 0.5, 1000.0), monkeypatch)
    w._cond.script[1] = quit_
    closing = w._conn = Closable()
    w.run()
    assert w._cond.waits == [0.5, 0.5] and beats == [(5, 2)]
    assert closing.closed == 1


def test_a_loop_that_never_opened_a_connection_stops_cleanly(monkeypatch):
    w, beats, _ = worker([None], (5, 2, 0.5, 1000.0), monkeypatch)
    w._quit = True
    w.run()
    assert beats == [] and w._conn is None


def test_a_target_replaced_during_the_wait_is_not_beaten_for_the_old_step(monkeypatch):
    w, beats, quit_ = worker([None, None], (5, 2, 0.5, 1000.0), monkeypatch)
    w._cond.script[0] = lambda: setattr(w, "_target", (6, 3, 0.5, 1000.0))
    w._cond.script[1] = quit_
    w.run()
    assert beats == [] and w._cond.waits == [0.5, 0.5]


def test_past_its_deadline_the_loop_goes_quiet_until_told_again_then_carries_on(monkeypatch):
    w, beats, quit_ = worker([None, None, None, None], (5, 2, 0.5, 1000.0), monkeypatch, now=2000.0)
    w._cond.script[1] = lambda: setattr(w, "_target", (7, 1, 0.25, 9999.0))
    w._cond.script[3] = quit_
    w.run()
    assert w._cond.waits == [0.5, None, 0.25, 0.25]
    assert beats == [(7, 1)]


def test_exactly_at_the_deadline_it_still_beats(monkeypatch):
    w, beats, quit_ = worker([None, None], (5, 2, 0.5, 100.0), monkeypatch, now=100.0)
    w._cond.script[1] = quit_
    w.run()
    assert beats == [(5, 2)]


class DB:
    def __init__(self, error=None):
        self.error, self.calls = error, []

    def execute(self, sql, params=()):
        self.calls.append((sql, params))
        if self.error:
            raise self.error


def test_a_beat_refreshes_the_heartbeat_and_the_lease_on_one_reused_connection(monkeypatch):
    opened = []
    db = DB()

    def fake_connect(path=None, *, migrate=True):
        opened.append((path, migrate))
        return db

    monkeypatch.setattr(heartbeat, "connect", fake_connect)
    monkeypatch.setattr(l3, "wall_ms", lambda: 50_000)
    w = heartbeat.HeartbeatWorker("/p/db", 7000)
    w._beat(11, 3)
    w._beat(11, 3)
    assert opened == [("/p/db", False)]
    assert len(db.calls) == 2
    sql, params = db.calls[0]
    assert params == (50_000, 57_000, 11, 3, 50_000)
    assert "heartbeat_ms = ?" in sql and "fence = ?" in sql and "lease_until_ms > ?" in sql


def test_a_failed_beat_is_logged_by_type_and_swallowed(monkeypatch, caplog):
    monkeypatch.setattr(heartbeat, "connect", lambda *a, **k: DB(sqlite3.OperationalError("database is locked")))
    w = heartbeat.HeartbeatWorker(None, 1000)
    with caplog.at_level(logging.WARNING, logger=heartbeat.logger.name):
        w._beat(1, 1)
    assert "heartbeat write failed: OperationalError" in caplog.text
    assert "locked" not in caplog.text


# ---------------------------------------------------------------- timeouts

def reg(*, contracts=None, tools=None):
    return types.SimpleNamespace(contracts=contracts, tools=tools or {})


def contract(t):
    return types.SimpleNamespace(contract=types.SimpleNamespace(timeout_s=t))


def test_a_steps_own_timeout_wins_unless_it_is_the_plain_default():
    r = reg(contracts={"t": contract(45.0)})
    assert heartbeat.explicit_timeout(r, "t", policy.Policy(timeout_s=30)) == 30.0
    assert heartbeat.explicit_timeout(r, "t", policy.Policy(timeout_s=heartbeat.DEFAULT_TIMEOUT_S)) == 45.0
    assert heartbeat.explicit_timeout(r, "t", policy.Policy()) == 45.0
    assert heartbeat.explicit_timeout(reg(), "t", policy.Policy(timeout_s=heartbeat.DEFAULT_TIMEOUT_S)) is None


def test_a_contract_timeout_counts_only_when_it_is_above_zero():
    for bad in (0, 0.0, -3, None, "5"):
        assert heartbeat.explicit_timeout(reg(contracts={"t": contract(bad)}), "t", policy.Policy()) is None
    assert heartbeat.explicit_timeout(reg(contracts={"t": contract(0.5)}), "t", policy.Policy()) == 0.5
    assert heartbeat.explicit_timeout(reg(contracts={"other": contract(9)}), "t", policy.Policy()) is None
    assert heartbeat.explicit_timeout(reg(contracts=None), "t", policy.Policy()) is None


def test_the_tool_registry_timeout_is_the_last_resort():
    tool = types.SimpleNamespace(timeout_override=33)
    assert heartbeat.explicit_timeout(reg(tools={"t": tool}), "t", policy.Policy()) == 33.0
    handler_owns = types.SimpleNamespace(timeout_override=0)
    assert heartbeat.explicit_timeout(reg(tools={"t": handler_owns}), "t", policy.Policy()) is None
    assert heartbeat.explicit_timeout(reg(tools={}), "t", policy.Policy()) is None
    assert heartbeat.effective_timeout(reg(tools={"t": handler_owns}), "t", policy.Policy()) == 120.0
    assert heartbeat.effective_timeout(reg(tools={"t": tool}), "t", policy.Policy()) == 33.0


# ---------------------------------------------------------------- the watchdog scan

NOW = 10_000_000


def steps(conn, specs):
    """specs: [(state, heartbeat_ms, extra_step_dict)]. Returns the step ids in order."""
    mid = create_mission("w", [{"tool": "ok", "name": f"s{i}", "input": {}, **extra}
                               for i, (_, _, extra) in enumerate(specs)], caps=CAPS)
    ids = [r[0] for r in conn.execute("SELECT id FROM mission_steps WHERE mission_id=? ORDER BY seq", (mid,))]
    for sid, (state, hb, _) in zip(ids, specs, strict=True):
        conn.execute("UPDATE mission_steps SET state=?, heartbeat_ms=?, lease_until_ms=? WHERE id=?",
                     (state, hb, NOW + 99_999, sid))
    return mid, ids


def states(conn, ids):
    return [tuple(conn.execute("SELECT state, fence, lease_until_ms FROM mission_steps WHERE id=?", (i,)).fetchone())
            for i in ids]


def test_a_step_is_stuck_only_past_its_timeout_plus_the_grace_to_the_millisecond(monkeypatch):
    monkeypatch.setenv("TANISHI_MISSION_STUCK_GRACE_S", "1")
    conn = connect()
    try:
        edge = NOW - 121_000  # 120 s timeout + 1 s grace: exactly at the limit is not stuck
        mid, (fresh, at_edge, past, intent_past, idle) = steps(conn, [
            ("claimed", NOW - 5, {}), ("claimed", edge, {}), ("claimed", edge - 1, {}),
            ("intent", edge - 1, {}), ("ready", 1, {})])
        got = heartbeat.scan(conn, now_ms=NOW)
        assert [g["step_id"] for g in got] == [past, intent_past]
        assert got[0] == {"mission_id": mid, "step_id": past, "heartbeat_ms": edge - 1, "now_ms": NOW}
        assert states(conn, [fresh, at_edge, past, intent_past, idle]) == [
            ("claimed", 0, NOW + 99_999), ("claimed", 0, NOW + 99_999), ("unknown", 1, 0), ("unknown", 1, 0),
            ("ready", 0, NOW + 99_999)]
        assert heartbeat.scan(conn, now_ms=NOW) == []  # once
        kinds = [r[0] for r in conn.execute("SELECT kind FROM events WHERE kind IN ('heartbeat_stuck','step_unknown')")]
        assert sorted(kinds) == ["heartbeat_stuck"] * 2 + ["step_unknown"] * 2
        stuck = json.loads(conn.execute("SELECT payload FROM events WHERE kind='heartbeat_stuck' ORDER BY id"
                                        ).fetchone()[0])
        assert stuck == {"step_id": past, "heartbeat_ms": edge - 1, "now_ms": NOW}
    finally:
        conn.close()


def test_the_grace_is_read_in_seconds_and_a_step_uses_its_own_timeout(monkeypatch):
    monkeypatch.setenv("TANISHI_MISSION_STUCK_GRACE_S", "2")
    conn = connect()
    try:
        _, (short_ok, short_stuck, default_ok) = steps(conn, [
            ("claimed", NOW - 7_000, {"timeout_s": 5}),  # 5 s + 2 s grace: exactly 7 s is not stuck
            ("claimed", NOW - 7_001, {"timeout_s": 5}),
            ("claimed", NOW - 100_000, {})])
        got = heartbeat.scan(conn, now_ms=NOW)
        assert [g["step_id"] for g in got] == [short_stuck]
        assert states(conn, [short_ok, default_ok])[0][0] == "claimed"
        assert states(conn, [short_ok, default_ok])[1][0] == "claimed"
    finally:
        conn.close()


def test_the_scan_asks_the_wall_clock_when_not_given_one(monkeypatch):
    monkeypatch.setenv("TANISHI_MISSION_STUCK_GRACE_S", "0")
    monkeypatch.setattr(l3, "wall_ms", lambda: NOW)
    conn = connect()
    try:
        _, (a,) = steps(conn, [("claimed", NOW - 120_001, {})])
        got = heartbeat.scan(conn)
        assert [(g["step_id"], g["now_ms"]) for g in got] == [(a, NOW)]
    finally:
        conn.close()


def test_a_step_that_beat_between_the_look_and_the_write_is_left_alone_and_the_scan_goes_on(monkeypatch):
    monkeypatch.setenv("TANISHI_MISSION_STUCK_GRACE_S", "0")
    conn = connect()
    try:
        _, (first, second) = steps(conn, [("claimed", NOW - 200_000, {}), ("claimed", NOW - 200_000, {})])
        real_load = policy.load
        seen = []

        def load(c, step_id, node_id):
            if step_id == first and not seen:
                seen.append(1)  # the runner's beat lands after the scan read the row
                c.execute("UPDATE mission_steps SET heartbeat_ms=? WHERE id=?", (NOW - 1, first))
            return real_load(c, step_id, node_id)

        monkeypatch.setattr(policy, "load", load)
        got = heartbeat.scan(conn, now_ms=NOW)
        assert [g["step_id"] for g in got] == [second]
        assert states(conn, [first, second]) == [("claimed", 0, NOW + 99_999), ("unknown", 1, 0)]
    finally:
        conn.close()
