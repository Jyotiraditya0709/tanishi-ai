"""create_mission (caps, after) and run_until_idle, the names F13 relies on. Runs in-process with a fake registry."""
import asyncio
import json
import sqlite3

import pytest

from tanishi.core_state import db, events
from tanishi.missions import create_mission
from tanishi.missions.runner import RunnerLocked, run_until_idle
from tanishi.missions.safety import UnsafeSQLite, sqlite_is_fixed
from tanishi.tools.registry import ToolDefinition, ToolRegistry

SAFE = sqlite_is_fixed(tuple(sqlite3.sqlite_version_info[:3]))
CAPS = {"seconds": 60, "tokens": 1000, "usd": 0, "attempts": 10}


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    monkeypatch.setenv("TANISHI_GUARD", "0")


def _conn():
    c = db.open_db()
    db.migrate(c)
    return c


def _rows(sql, *a):
    c = db.open_db()
    db.migrate(c)
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


def test_create_mission_writes_everything_in_one_go():
    mid = create_mission("count things", [{"tool": "t", "name": "a", "input": {"x": 1}},
                                          {"tool": "t", "name": "b", "input": {}, "after": ["a"]}], caps=CAPS)
    assert _rows("SELECT state FROM missions WHERE id=?", mid) == [("pending",)]
    steps = _rows("SELECT seq, capability, state, idem_key, node_id FROM mission_steps WHERE mission_id=? ORDER BY seq", mid)
    assert [s[:3] for s in steps] == [(0, "t", "ready"), (1, "t", "ready")] and len({s[3] for s in steps}) == 2
    assert _rows("SELECT count(*) FROM plan_deps")[0][0] == 1
    assert sorted(r[0] for r in _rows("SELECT resource FROM budgets WHERE mission_id=?", mid)) == [
        "attempts", "seconds", "tokens", "usd"]
    assert events.verify_chain(_conn()) == (True, None)


@pytest.mark.parametrize("caps", [{"seconds": 1}, {**CAPS, "usd": -1}, {**CAPS, "tokens": float("nan")},
                                  {**CAPS, "bogus": 1}])
def test_bad_caps_store_nothing(caps):
    with pytest.raises((ValueError, TypeError, KeyError)):
        create_mission("x", [{"tool": "t", "input": {}}], caps=caps)
    assert _rows("SELECT count(*) FROM missions")[0][0] == 0


def test_bad_steps_store_nothing():
    for steps in ([], [{"tool": "t", "name": "a", "after": ["zz"]}],
                  [{"tool": "t", "name": "a", "after": ["b"]}, {"tool": "t", "name": "b", "after": ["a"]}]):
        with pytest.raises((ValueError, TypeError)):
            create_mission("x", steps, caps=CAPS)
    assert _rows("SELECT count(*) FROM missions")[0][0] == 0


def _registry(calls, fail=()):
    reg = ToolRegistry()

    async def t(**kw):
        calls.append(kw)
        if kw.get("x") in fail:
            from tanishi.tools.registry import ToolFailure
            return ToolFailure("no", kind="not_found")
        return {"done": kw}
    reg.register(ToolDefinition(name="t", description="", input_schema={}, handler=t))
    return reg


@pytest.mark.skipif(not SAFE, reason=f"SQLite {sqlite3.sqlite_version} can corrupt WAL: the runner refuses to start")
def test_after_lets_independent_steps_run_and_blocks_dependents():
    calls = []
    mid = create_mission("branches", [{"tool": "t", "name": "a", "input": {"x": 1}},
                                      {"tool": "t", "name": "b", "input": {"x": 2}, "after": ["a"]},
                                      {"tool": "t", "name": "c", "input": {"x": 3}}], caps=CAPS)
    run_until_idle(_registry(calls, fail=(1,)), max_wall_s=30)
    assert [c["x"] for c in calls] == [1, 1, 1, 3]  # a is tried 3 times, c does not wait for it, b never runs
    states = dict(_rows("SELECT seq, state FROM mission_steps WHERE mission_id=?", mid))
    assert states == {0: "failed", 1: "dropped", 2: "done"}
    assert _rows("SELECT state FROM missions WHERE id=?", mid) == [("failed",)]
    assert json.loads(_rows("SELECT report FROM missions WHERE id=?", mid)[0][0])["not_done"]


@pytest.mark.skipif(not SAFE, reason="SQLite can corrupt WAL: the runner refuses to start")
def test_run_until_idle_from_inside_a_loop_is_awaitable():
    calls = []
    create_mission("one", [{"tool": "t", "input": {"x": 9}}], caps=CAPS)

    async def main():
        await run_until_idle(_registry(calls), max_wall_s=30)
    asyncio.run(main())
    assert [c["x"] for c in calls] == [9]


@pytest.mark.skipif(SAFE, reason="needs an unsafe SQLite to see the refusal")
def test_run_until_idle_refuses_an_unsafe_sqlite():
    with pytest.raises(UnsafeSQLite) as e:
        run_until_idle(_registry([]))
    assert "SQLite " + sqlite3.sqlite_version in str(e.value).splitlines()[-1]


def test_a_second_runner_is_refused(tmp_path):
    if not SAFE:
        pytest.skip("SQLite can corrupt WAL: the runner refuses to start")
    import fcntl
    with open(tmp_path / "cs.db.runner.lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(RunnerLocked):
            run_until_idle(_registry([]))
