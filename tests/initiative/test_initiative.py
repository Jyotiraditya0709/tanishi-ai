"""F19: she finds her own work. Worlds are planted as plain rows, the way F12, F13, F16 and F24 leave them.

Fakes: none of the runner (F12), the plan (F16) or the dead-letter writer (F13) exists here. Their rows are planted
by SQL, with the events they would write, following docs/contracts/L3-shared.md.
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from tanishi.core_state import events
from tanishi.core_state.db import migrate, open_db
from tanishi.initiative import daemon, report
from tanishi.initiative.policy import Policy, load
from tanishi.initiative.propose import run_pass

NOW = lambda: datetime.now(UTC)


def ts(delta: timedelta) -> str:
    return (NOW() + delta).isoformat(timespec="microseconds")


H = timedelta(hours=1)
D = timedelta(days=1)
POLICY = Policy(allowed_capabilities=frozenset({"plan", "research", "files.read"}),
                caps={"usd": 20.0, "tokens": 1e7, "seconds": 5e5})


class World:
    def __init__(self) -> None:
        self.conn = open_db()
        migrate(self.conn)

    def goal(self, title: str, status: str = "active", rank: float = 0.5) -> str:
        gid = uuid.uuid4().hex
        self.conn.execute("INSERT INTO goals (id, owner, title, rank, status, created_at) VALUES (?,?,?,?,?,?)",
                          (gid, "user", title, rank, status, ts(-3 * D)))
        self.conn.commit()
        return gid

    def mission(self, state: str = "pending", goal: str | None = None, deadline: timedelta | None = None,
                finished: timedelta | None = None, created: timedelta = -2 * D, caps: tuple[str, ...] = ()) -> str:
        mid = uuid.uuid4().hex
        when = ts(created)
        self.conn.execute(
            "INSERT INTO missions (id, objective, owner, origin, goal_id, state, deadline_at, created_at, updated_at,"
            " finished_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (mid, f"planted {mid[:6]}", "user", "test", goal, state, ts(deadline) if deadline is not None else None,
             when, when, ts(finished) if finished is not None else None))
        for i, cap in enumerate(caps):
            self.step(mid, i, cap, "failed" if state == "failed" else "ready")
        self.conn.commit()
        events.emit("mission_created", {"id": mid, "objective": "planted"}, actor="l3.f12", session_id=mid)
        return mid

    def step(self, mid: str, seq: int, cap: str, state: str = "ready") -> int:
        cur = self.conn.execute(
            "INSERT INTO mission_steps (mission_id, seq, capability, input, idem_key, state, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?)", (mid, seq, cap, "{}", uuid.uuid4().hex, state, ts(-D), ts(-D)))
        self.conn.commit()
        return cur.lastrowid

    def dead_letter(self, cap: str, resolved: bool = False) -> int:
        mid = self.mission("succeeded", finished=-D)
        sid = self.step(mid, 0, cap, "failed")
        cur = self.conn.execute(
            "INSERT INTO dead_letters (mission_id, step_id, capability, reason_code, reason, attempts, created_at,"
            " resolved_at, resolution) VALUES (?,?,?,?,?,?,?,?,?)",
            (mid, sid, cap, "retries_exhausted", "gave up", 3, ts(-2 * H),
             ts(-H) if resolved else None, "dropped" if resolved else None))
        self.conn.commit()
        events.emit("dead_letter", {"id": cur.lastrowid, "capability": cap}, actor="l3.f13", session_id=mid)
        return cur.lastrowid

    def series(self, recent: float, earlier: float, label: str = "real", metric: str = "success_rate",
               unit: str = "ratio", workload: str | None = None) -> None:
        wl = workload or uuid.uuid4().hex[:6]
        for i in range(4):
            for value, when in ((recent, -(i + 1) * D), (earlier, -(10 + i) * D)):
                self.conn.execute(
                    "INSERT INTO measurements (ts, entry, metric, value, unit, subject_kind, subject_id, workload,"
                    " label) VALUES (?,?,?,?,?,?,?,?,?)",
                    (ts(when), "F24", metric, value, unit, "workload", wl, wl, label))
        self.conn.commit()

    def proposals(self) -> list[dict]:
        self.conn.row_factory = __import__("sqlite3").Row
        return [dict(r) for r in self.conn.execute("SELECT * FROM proposals ORDER BY created_at")]


@pytest.fixture
def world() -> World:
    w = World()
    yield w
    w.conn.close()


def sources(w: World) -> dict[str, dict]:
    return {p["source"] + ":" + p["objective"]: p for p in w.proposals()}


def test_needs_and_noise(world: World) -> None:
    g_need = world.goal("write the weekly plan")
    g_busy = world.goal("busy goal")
    world.mission("running", goal=g_busy)
    world.goal("an old plan row", status="plan")
    m_due = world.mission("pending", deadline=10 * H, caps=("files.read",))
    world.mission("pending", deadline=100 * H, caps=("files.read",))      # too far out
    m_post = world.mission("pending", deadline=5 * H, caps=("social.post",))  # outside policy
    m_failed = world.mission("failed", finished=-2 * D, caps=("files.read",))
    g_cov = world.goal("covered by a later mission", status="paused")
    world.mission("failed", goal=g_cov, finished=-2 * D, created=-3 * D)
    world.mission("succeeded", goal=g_cov, finished=-D, created=-D)
    world.mission("cancelled", finished=-D)
    world.mission("failed", finished=-20 * D)                              # too old
    dl_ok = world.dead_letter("files.read")
    dl_out = world.dead_letter("payments.send")
    world.dead_letter("files.read", resolved=True)
    world.series(0.5, 0.9)
    world.series(0.5, 0.9, label="test")
    world.series(0.88, 0.9)
    world.series(200.0, 100.0, metric="latency_ms", unit="ms")

    res = run_pass(POLICY, "schedule")
    props = world.proposals()
    assert len(props) == len(res.made) == 8
    by_src: dict[str, list[dict]] = {}
    for p in props:
        by_src.setdefault(p["source"], []).append(p)
        assert p["state"] in ("started", "waiting") and p["decided_by"] == "auto" and p["decided_at"]
        assert p["value_basis"] and p["expected_value"] >= 0 and json.loads(p["cost"])["seconds"] > 0
        assert json.loads(p["evidence"])
    assert sorted(len(v) for v in by_src.values()) == [1, 1, 2, 2, 2]
    refs = {(i["kind"], str(i["ref"])) for p in props for i in json.loads(p["evidence"])}
    assert ("goal", g_need) in refs and ("goal", g_busy) not in refs
    assert ("mission", m_due) in refs and ("mission", m_post) in refs and ("mission", m_failed) in refs
    assert ("dead_letter", str(dl_ok)) in refs and ("dead_letter", str(dl_out)) in refs
    assert len(by_src["performance"]) == 2

    state_of = {(i["kind"], str(i["ref"])): p for p in props for i in json.loads(p["evidence"])}
    assert state_of[("mission", m_post)]["state"] == "waiting" and state_of[("mission", m_post)]["in_policy"] == 0
    assert state_of[("dead_letter", str(dl_out))]["state"] == "waiting"
    assert state_of[("dead_letter", str(dl_ok))]["state"] == "started"
    assert state_of[("goal", g_need)]["state"] == "started"
    # started proposals have one mission each, waiting ones none; a started dead letter is marked
    for p in props:
        n = world.conn.execute("SELECT COUNT(*) FROM missions WHERE proposal_id = ? AND origin = 'proposal' "
                               "AND owner = 'tanishi'", (p["id"],)).fetchone()[0]
        assert n == (1 if p["state"] == "started" else 0)
    row = world.conn.execute("SELECT resolution FROM dead_letters WHERE id = ?", (dl_ok,)).fetchone()
    assert row[0] == "proposal"

    # events, with the two additions
    made = [e for e in events.iter_events("proposal_made")]
    decided = [e for e in events.iter_events("proposal_decided")]
    assert len(made) == len(decided) == 8
    assert all(isinstance(e.payload["capabilities"], list) for e in made)
    started_ids = {p["id"] for p in props if p["state"] == "started"}
    assert {e.payload["id"] for e in decided if e.payload["state"] == "started" and e.payload.get("mission_id")} \
        == started_ids

    # a quiet rescan adds nothing, and the chain holds
    assert run_pass(POLICY, "schedule").made == []
    assert run_pass(POLICY, "event").made == []
    assert events.verify_chain(world.conn)[0]
    assert world.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert world.conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_zero_budget_waits_and_spend_never_passes_cap(world: World) -> None:
    for i in range(3):
        world.goal(f"goal {i}")
    zero = Policy(allowed_capabilities=POLICY.allowed_capabilities, caps={"usd": 0.0, "tokens": 0.0, "seconds": 0.0})
    run_pass(zero, "schedule")
    assert {p["state"] for p in world.proposals()} == {"waiting"}
    assert {p["in_budget"] for p in world.proposals()} == {0}

    w2 = Policy(allowed_capabilities=POLICY.allowed_capabilities, caps={"seconds": 3700.0, "tokens": 1e9, "usd": 5.0})
    for i in range(4):
        world.goal(f"more {i}")
    run_pass(w2, "schedule")
    started = [p for p in world.proposals() if p["state"] == "started"]
    assert sum(json.loads(p["cost"])["seconds"] for p in started) <= 3700.0
    assert any(p["state"] == "waiting" and p["in_policy"] == 1 and p["in_budget"] == 0 for p in world.proposals())


def test_deadline_enters_horizon_with_time(world: World) -> None:
    world.mission("pending", deadline=timedelta(hours=48, seconds=2), caps=("files.read",))
    assert run_pass(POLICY, "schedule").made == []
    time.sleep(2.2)
    assert len(run_pass(POLICY, "schedule").made) == 1


def test_report_matches_log(world: World) -> None:
    world.goal("one")
    world.dead_letter("payments.send")
    t0 = NOW() - timedelta(hours=3)
    run_pass(POLICY, "schedule")
    t1 = NOW() + timedelta(seconds=1)
    time.sleep(1.1)
    data = report.build(t0, t1)
    assert data["schema"] == "tanishi.weekly_report/v1" and data["chain_ok"] and data["text"]
    assert data["events"]["count"] == sum(data["events"]["by_kind"].values())
    assert data["events"]["first_id"] <= data["events"]["last_id"]
    assert data["dead_letters"] == {"new": 1, "open_at_until": 1}
    assert set(data["proposals"]["started"]) | set(data["proposals"]["waiting"]) == set(data["proposals"]["created"])
    assert data["spend_estimate"]["seconds"] > 0
    empty = report.build(t0 - D, t0 - H)
    assert empty["events"] == {"count": 0, "first_id": None, "last_id": None, "by_kind": {}}


def test_daemon_event_trigger_and_clean_stop(world: World, tmp_path) -> None:
    stop = threading.Event()
    th = threading.Thread(target=daemon.run, args=(POLICY, 600.0, 3600.0, stop))
    th.start()
    try:
        time.sleep(1.5)  # first pass (nothing to find)
        assert world.proposals() == []
        world.dead_letter("files.read")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not world.proposals():
            time.sleep(0.2)
        got = world.proposals()
        assert len(got) == 1 and got[0]["state"] == "started"
    finally:
        stop.set()
        th.join(10)
    assert not th.is_alive()


def test_policy_file(tmp_path) -> None:
    f = tmp_path / "p.json"
    f.write_text(json.dumps({"allowed_capabilities": ["plan"], "budget": {"window_hours": 24, "usd": 1.0},
                             "deadline_horizon_hours": 12}))
    pol = load(f)
    assert pol.allowed_capabilities == {"plan"} and pol.caps == {"usd": 1.0} and pol.window_hours == 24
    assert pol.deadline_horizon_hours == 12
