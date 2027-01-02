"""F19 rule 3: tanishi/initiative/propose.py, the budget arithmetic, the merge, the decision and the crash repairs.

Rows are planted the way a crashed or a finished pass leaves them. Fakes: a `Feed` wrapper that hands two
functions event payloads no real event log can hold (bad JSON, NULL), and a failing `l3.insert` for the rollback.
"""
from __future__ import annotations

import fcntl
import json
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tanishi.core_state import events, l3
from tanishi.initiative import propose
from tanishi.initiative.needs import Need, Situation
from tanishi.initiative.policy import Policy
from tanishi.initiative.propose import (
    ACTOR,
    COST_BY_KIND,
    PassResult,
    _cost_of,
    _decide,
    _leftovers,
    _made_caps,
    _merge,
    _repair_events,
    connect,
    fits_budget,
    pass_lock,
    run_pass,
    spend_in_window,
)
from tanishi.initiative.timeutil import iso

NOW = datetime(2027, 3, 1, 12, 0, 0, tzinfo=UTC)
ALLOW = Policy(allowed_capabilities=frozenset({"plan", "research", "files.read"}), caps={"seconds": 1e9})


@pytest.fixture
def conn() -> sqlite3.Connection:
    c = connect()
    c.row_factory = sqlite3.Row
    yield c
    c.close()


def goal(c: sqlite3.Connection, title: str = "g") -> str:
    gid = uuid.uuid4().hex
    c.execute("INSERT INTO goals (id, owner, title, rank, status, created_at) VALUES (?,?,?,?,?,?)",
              (gid, "user", title, 0.5, "active", iso(NOW - timedelta(days=3))))
    c.commit()
    return gid


def plant(c: sqlite3.Connection, evidence: list[dict] | None = None, kind: str = "goal", created: datetime = NOW,
          state: str = "proposed", decided_by: str | None = None, decided_at: datetime | None = None,
          cost: l3.CostEstimate | None = None) -> str:
    pid = uuid.uuid4().hex
    l3.insert(c, l3.Proposal(
        id=pid, source=l3.ProposalSource(kind), objective=f"do {pid[:6]}", evidence=evidence or [],
        expected_value=5.0, value_basis="b", cost=cost or COST_BY_KIND[kind], in_policy=False, in_budget=False,
        created_at=iso(created)))
    if state != "proposed":
        c.execute("UPDATE proposals SET state = ?, decided_by = ?, decided_at = ? WHERE id = ?",
                  (state, decided_by, iso(decided_at or created) if decided_at != "none" else None, pid))
    c.commit()
    return pid


def dead_letter(c: sqlite3.Connection, resolved_at: str | None = None) -> int:
    mid = uuid.uuid4().hex
    stamp = iso(NOW)
    c.execute("INSERT INTO missions (id, objective, owner, origin, state, created_at, updated_at)"
              " VALUES (?,?,?,?,?,?,?)", (mid, "o", "user", "owner", "failed", stamp, stamp))
    sid = c.execute("INSERT INTO mission_steps (mission_id, seq, capability, input, idem_key, state, created_at,"
                    " updated_at) VALUES (?,?,?,?,?,?,?,?)",
                    (mid, 0, "files.read", "{}", uuid.uuid4().hex, "failed", stamp, stamp)).lastrowid
    cur = c.execute("INSERT INTO dead_letters (mission_id, step_id, capability, reason_code, reason, attempts,"
                    " created_at, resolved_at, resolution) VALUES (?,?,?,?,?,?,?,?,?)",
                    (mid, sid, "files.read", "retries_exhausted", "x", 1, stamp, resolved_at,
                     "dropped" if resolved_at else None))
    c.commit()
    return cur.lastrowid


def prop_row(c: sqlite3.Connection, pid: str) -> sqlite3.Row:
    return c.execute("SELECT * FROM proposals WHERE id = ?", (pid,)).fetchone()


def ev(kind: str) -> list[Any]:
    return list(events.iter_events(kind))


class Feed:
    """A connection whose `SELECT payload FROM events ... kind = '<kind>'` returns the rows given, else the real one."""

    def __init__(self, real: sqlite3.Connection, feeds: dict[str, list[Any]]) -> None:
        self.real, self.feeds = real, feeds

    def execute(self, sql: str, *args: Any) -> Any:
        for kind, rows in self.feeds.items():
            if "SELECT payload FROM events" in sql and f"kind = '{kind}'" in sql:
                return iter([(r,) for r in rows])
        return self.real.execute(sql, *args)


# ---------------------------------------------------------------- constants and small helpers


def test_cost_table_is_exact() -> None:
    assert COST_BY_KIND == {
        "goal": l3.CostEstimate(usd=0.0, tokens=40_000, seconds=1800.0, brain_calls=4),
        "deadline": l3.CostEstimate(usd=0.0, tokens=60_000, seconds=1200.0, brain_calls=5),
        "failed_task": l3.CostEstimate(usd=0.0, tokens=40_000, seconds=900.0, brain_calls=3),
        "dead_letter": l3.CostEstimate(usd=0.0, tokens=20_000, seconds=600.0, brain_calls=2),
        "performance": l3.CostEstimate(usd=0.0, tokens=30_000, seconds=900.0, brain_calls=3)}
    assert ACTOR == "l3.f19"
    for cost in COST_BY_KIND.values():
        assert (cost.usd, type(cost.tokens), type(cost.seconds)) == (0.0, int, float)


def test_cost_of_reads_the_three_resources_and_zeroes_the_rest() -> None:
    assert _cost_of(json.dumps({"usd": 1.5, "tokens": 7, "seconds": 2})) == {"usd": 1.5, "tokens": 7.0, "seconds": 2.0}
    assert _cost_of("{}") == {"usd": 0.0, "tokens": 0.0, "seconds": 0.0}
    assert _cost_of('{"usd": null, "tokens": 0, "extra": 9}') == {"usd": 0.0, "tokens": 0.0, "seconds": 0.0}
    for bad in ("[1, 2]", "3", "null", '"x"', "{not json", "", None):
        assert _cost_of(bad) == {"usd": 0.0, "tokens": 0.0, "seconds": 0.0}     # type: ignore[arg-type]
    assert all(isinstance(v, float) for v in _cost_of('{"tokens": 3}').values())


def test_connect_sets_a_patient_busy_timeout_and_closes_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    c = connect()
    try:
        assert c.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
    finally:
        c.close()

    closed: list[bool] = []

    class Boom:
        def execute(self, *a: Any) -> None:
            raise AssertionError("not reached")

        def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(propose, "open_db", lambda: Boom())

    def fail(_c: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(propose, "migrate", fail)
    with pytest.raises(KeyboardInterrupt):        # even a BaseException closes the connection
        connect()
    assert closed == [True]


def test_pass_lock_is_exclusive_and_lives_next_to_the_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "deep" / "state.db"
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(db))
    lock = Path(str(db.resolve())).with_name("state.db.initiative.lock")
    with pass_lock():
        assert lock.exists()
        with open(lock, "a+") as other, pytest.raises(BlockingIOError):
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with open(lock, "a+") as other:
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)        # released on exit
        fcntl.flock(other, fcntl.LOCK_UN)


def test_pass_lock_for_an_in_memory_database_lives_in_the_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home" / "nested"
    monkeypatch.setenv("TANISHI_HOME", str(home))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", ":memory:")
    with pass_lock():
        assert (home / "initiative.lock").exists()
    assert not list(tmp_path.glob("**/*.initiative.lock"))


# ---------------------------------------------------------------- budget


def started(c: sqlite3.Connection, decided_at: str | None, cost: dict, state: str = "started") -> None:
    c.execute("INSERT INTO proposals (id, source, objective, evidence, expected_value, cost, in_policy, in_budget,"
              " state, decided_by, decided_at, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
              (uuid.uuid4().hex, "goal", "o", "[]", 1.0, json.dumps(cost), 1, 1, state, "auto", decided_at,
               iso(NOW)))
    c.commit()


def test_spend_counts_started_proposals_inside_the_window_and_the_future(conn: sqlite3.Connection) -> None:
    pol = Policy(window_hours=10.0)
    assert spend_in_window(conn, NOW, pol) == {"usd": 0.0, "tokens": 0.0, "seconds": 0.0}
    edge = NOW - timedelta(hours=10)
    started(conn, iso(edge), {"usd": 100, "tokens": 100, "seconds": 100})                       # exactly the start: out
    started(conn, iso(edge + timedelta(microseconds=1)), {"usd": 1, "tokens": 10, "seconds": 100})
    started(conn, iso(NOW), {"usd": 2, "tokens": 20, "seconds": 200})                           # at `at`: in
    started(conn, iso(NOW + timedelta(hours=3)), {"usd": 4, "tokens": 40, "seconds": 400})      # a stepped-back clock
    started(conn, iso(NOW - timedelta(hours=1)), {"usd": 1000}, state="waiting")                # not started
    started(conn, "garbage", {"usd": 1000})
    started(conn, None, {"usd": 1000})
    assert spend_in_window(conn, NOW, pol) == {"usd": 7.0, "tokens": 70.0, "seconds": 700.0}


def test_fits_budget_is_inclusive_of_the_cap_and_missing_caps_are_open(conn: sqlite3.Connection) -> None:
    started(conn, iso(NOW), {"usd": 1, "tokens": 100, "seconds": 50})
    cost = l3.CostEstimate(usd=1.0, tokens=100, seconds=50.0)
    exact = Policy(caps={"usd": 2.0, "tokens": 200.0, "seconds": 100.0})
    assert fits_budget(conn, NOW, cost, exact) is True                       # exactly at every cap
    for r, cap in (("usd", 1.999), ("tokens", 199.0), ("seconds", 99.9)):
        assert fits_budget(conn, NOW, cost, Policy(caps={**exact.caps, r: cap})) is False
    assert fits_budget(conn, NOW, cost, Policy(caps={})) is True
    assert fits_budget(conn, NOW, cost, Policy(caps={"usd": 2.0})) is True   # the other two are uncapped


# ---------------------------------------------------------------- merging needs


def need(kind: str, objective: str, basis: str, evidence: list[dict], caps: list[str], value: float,
         goal_id: str | None = None, letters: list[int] | None = None) -> Need:
    return Need(kind, ["n"], evidence, caps, objective, value, basis, goal_id=goal_id, dead_letters=letters or [])


def test_merge_one_need_passes_everything_through() -> None:
    n = need("goal", "obj", "because", [{"kind": "goal", "ref": "g1"}], ["plan"], 4.5, goal_id="g1", letters=[3])
    assert _merge(Situation("r", [n])) == ("obj", [{"kind": "goal", "ref": "g1"}], ["plan"], [3], "g1", 4.5, "because",
                                           "goal")


def test_merge_of_several_needs() -> None:
    a = need("dead_letter", "first", "basis a", [{"kind": "dead_letter", "ref": 1}, {"kind": "step", "ref": 9}],
             ["files.read", "plan"], 6.5, letters=[1])
    b = need("goal", "second", "basis b", [{"kind": "step", "ref": "9"}, {"kind": "goal", "ref": "g"}], ["plan", "zed"],
             8.0, goal_id="g", letters=[2, 5])
    c = need("deadline", "third", "basis c", [{"kind": "mission", "ref": "m"}], [], 3.0, goal_id="later")
    objective, evidence, caps, letters, goal_id, value, basis, kind = _merge(Situation("r", [a, b, c]))
    assert objective == "first" and kind == "dead_letter"                        # the first need leads
    assert evidence == [{"kind": "dead_letter", "ref": 1}, {"kind": "step", "ref": 9}, {"kind": "goal", "ref": "g"},
                        {"kind": "mission", "ref": "m"}]                           # step 9 and "9" are one item
    assert caps == ["files.read", "plan", "zed"]
    assert letters == [1, 2, 5]
    assert goal_id == "g"                                                          # the first goal, not a later one
    assert value == 8.0
    assert basis == "basis a (same situation also holds 2 more need(s))"


def test_merge_two_needs_count_one_more_and_no_goal_stays_none() -> None:
    a = need("goal", "x", "bx", [{"kind": "goal", "ref": 1}], ["plan"], 1.0)
    b = need("goal", "y", "by", [{"kind": "goal", "ref": 2}], ["plan"], 2.0)
    out = _merge(Situation("r", [a, b]))
    assert out[6] == "bx (same situation also holds 1 more need(s))" and out[4] is None and out[5] == 2.0
    only_second_has_goal = _merge(Situation("r", [a, need("goal", "z", "bz", [], [], 0.5, goal_id="g9")]))
    assert only_second_has_goal[4] == "g9"


# ---------------------------------------------------------------- deciding


def decided_events(pid: str) -> list[events.Event]:
    return [e for e in ev("proposal_decided") if e.payload["id"] == pid]


def test_decide_starts_a_proposal_inside_policy_and_budget(conn: sqlite3.Connection) -> None:
    gid = goal(conn)
    open_letter = dead_letter(conn)
    done_letter = dead_letter(conn, resolved_at=iso(NOW - timedelta(days=1)))
    pid = plant(conn, [{"kind": "goal", "ref": gid}])
    assert _decide(conn, pid, ["plan"], [open_letter, done_letter], gid, ALLOW, "schedule") == "started"
    row = prop_row(conn, pid)
    assert (row["state"], row["in_policy"], row["in_budget"], row["decided_by"]) == ("started", 1, 1, "auto")
    assert row["reason"] == "inside policy and budget (found by a schedule pass)"
    mission = conn.execute("SELECT * FROM missions WHERE proposal_id = ?", (pid,)).fetchall()
    assert len(mission) == 1
    m = mission[0]
    assert (m["origin"], m["owner"], m["goal_id"], m["objective"], m["state"]) == ("proposal", "tanishi", gid,
                                                                                   f"do {pid[:6]}", "pending")
    assert m["created_at"] == row["decided_at"] == m["updated_at"]
    res = conn.execute("SELECT resolution, resolved_at FROM dead_letters WHERE id = ?", (open_letter,)).fetchone()
    assert (res[0], res[1]) == ("proposal", row["decided_at"])
    old = conn.execute("SELECT resolution, resolved_at FROM dead_letters WHERE id = ?", (done_letter,)).fetchone()
    assert (old[0], old[1]) == ("dropped", iso(NOW - timedelta(days=1)))           # never overwritten
    (d,) = decided_events(pid)
    assert d.actor == ACTOR and d.payload["state"] == "started" and d.payload["capabilities"] == ["plan"]
    assert d.payload["mission_id"] == m["id"]
    (created,) = [e for e in ev("mission_created") if e.session_id == m["id"]]
    assert created.actor == ACTOR and created.payload["id"] == m["id"]


def test_decide_reasons_for_waiting(conn: sqlite3.Connection) -> None:
    cases = [
        (["social.post"], ALLOW, "waits for the owner: capability outside policy: social.post", (0, 1)),
        (["zeta", "plan", "alpha"], ALLOW, "waits for the owner: capability outside policy: alpha, zeta", (0, 1)),
        ([], ALLOW, "waits for the owner: capability outside policy: (none listed)", (0, 1)),
        (["plan"], Policy(allowed_capabilities=ALLOW.allowed_capabilities, caps={"seconds": 0.0}),
         "waits for the owner: the budget for this window is used up", (1, 0)),
        (["paused:emergency_stop"], ALLOW,
         "waits for the owner: the mission it would replace is paused (emergency_stop)", (0, 1)),
        (["plan", "paused:emergency_stop", "paused:budget"], ALLOW,
         "waits for the owner: the mission it would replace is paused (budget, emergency_stop)", (0, 1)),
        (["paused:a:b"], ALLOW, "waits for the owner: the mission it would replace is paused (a:b)", (0, 1)),
    ]
    for caps, pol, reason, (in_policy, in_budget) in cases:
        pid = plant(conn)
        assert _decide(conn, pid, caps, [], None, pol, "event") == "waiting"
        row = prop_row(conn, pid)
        assert row["reason"] == reason, caps
        assert (row["state"], row["in_policy"], row["in_budget"], row["decided_by"]) == (
            "waiting", in_policy, in_budget, "auto")
        assert conn.execute("SELECT COUNT(*) FROM missions WHERE proposal_id = ?", (pid,)).fetchone()[0] == 0
        (d,) = decided_events(pid)
        assert d.payload["state"] == "waiting" and "mission_id" not in d.payload and d.payload["capabilities"] == caps
    assert ev("mission_created") == []


def test_a_waiting_decision_leaves_dead_letters_alone(conn: sqlite3.Connection) -> None:
    letter = dead_letter(conn)
    pid = plant(conn)
    _decide(conn, pid, ["social.post"], [letter], None, ALLOW, "schedule")
    assert conn.execute("SELECT resolved_at, resolution FROM dead_letters WHERE id = ?", (letter,)).fetchone()[:] \
        == (None, None)


def test_the_trigger_is_named_in_the_reason(conn: sqlite3.Connection) -> None:
    pid = plant(conn)
    _decide(conn, pid, ["plan"], [], None, ALLOW, "event")
    assert prop_row(conn, pid)["reason"] == "inside policy and budget (found by a event pass)"


def test_a_failed_decision_is_rolled_back_and_raised(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    pid = plant(conn)

    def boom(*a: Any) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr(propose.l3, "insert", boom)
    with pytest.raises(RuntimeError, match="disk full"):
        _decide(conn, pid, ["plan"], [], None, ALLOW, "schedule")
    assert conn.in_transaction is False
    assert prop_row(conn, pid)["state"] == "proposed" and ev("proposal_decided") == []


# ---------------------------------------------------------------- crash repairs


def mission_for(c: sqlite3.Connection, pid: str) -> str:
    mid = uuid.uuid4().hex
    stamp = iso(NOW)
    l3.insert(c, l3.Mission(id=mid, objective="o", owner=l3.Owner.TANISHI, origin=l3.MissionOrigin.PROPOSAL,
                            created_at=stamp, updated_at=stamp, proposal_id=pid))
    c.commit()
    return mid


def made_event(pid: str, caps: list[Any] | None, actor: str = ACTOR) -> None:
    payload: dict[str, Any] = {"id": pid}
    if caps is not None:
        payload["capabilities"] = caps
    events.emit("proposal_made", payload, actor=actor)


def test_made_caps_takes_the_newest_match_of_her_own(conn: sqlite3.Connection) -> None:
    pid = "P1"
    assert _made_caps(conn, pid) is None
    made_event(pid, ["old"])
    made_event(pid, ["x"], actor="someone.else")
    made_event("other", ["nope"])
    assert _made_caps(conn, pid) == ["old"]
    made_event(pid, ["new", 7, "a", None])
    assert _made_caps(conn, pid) == ["new", "a"]           # newest wins; only names are kept
    made_event("P2", None)
    assert _made_caps(conn, "P2") == []


def test_made_caps_skips_unreadable_payloads_and_keeps_looking(conn: sqlite3.Connection) -> None:
    good = json.dumps({"id": "P", "capabilities": ["b", 3, "a"]})
    feed = Feed(conn, {"proposal_made": [None, "{bad", json.dumps({"id": "other", "capabilities": ["x"]}), good,
                      json.dumps({"id": "P", "capabilities": ["older"]})]})
    assert _made_caps(feed, "P") == ["b", "a"]                                  # type: ignore[arg-type]
    assert _made_caps(Feed(conn, {"proposal_made": [None, "{bad"]}), "P") is None   # type: ignore[arg-type]
    assert _made_caps(Feed(conn, {"proposal_made": []}), "P") is None              # type: ignore[arg-type]


def test_repair_writes_the_events_a_dead_process_never_wrote(conn: sqlite3.Connection) -> None:
    gid = goal(conn)
    a = plant(conn, [{"kind": "goal", "ref": gid}], state="started", decided_by="auto", decided_at=NOW)
    b = plant(conn, [{"kind": "goal", "ref": gid}], state="waiting", decided_by="auto",
              decided_at=NOW + timedelta(minutes=1))
    c = plant(conn, [{"kind": "goal", "ref": gid}], state="started", decided_by="auto",
              decided_at=NOW + timedelta(minutes=2))
    mid_c = mission_for(conn, c)
    d = plant(conn, [], state="started", decided_by="owner", decided_at=NOW + timedelta(minutes=3))   # the owner's
    events.emit("proposal_decided", {"id": a}, actor=ACTOR)        # a was written; b and c were not
    events.emit("proposal_decided", {"id": d}, actor="someone")    # only hers count as written
    _repair_events(conn)
    made = {e.payload["id"]: e for e in ev("proposal_made")}
    assert set(made) == {b, c}                                      # a and d are not touched, no made for them
    assert made[b].payload["capabilities"] == ["plan"] and made[b].actor == ACTOR
    late = {e.payload["id"]: e for e in ev("proposal_decided") if e.payload.get("late")}
    assert set(late) == {b, c}
    assert late[b].payload["late"] is True and "mission_id" not in late[b].payload
    assert late[c].payload["late"] is True and late[c].payload["mission_id"] == mid_c
    assert late[c].payload["capabilities"] == ["plan"]
    (mc,) = [e for e in ev("mission_created") if e.session_id == mid_c]
    assert mc.payload["late"] is True and mc.payload["id"] == mid_c and mc.actor == ACTOR
    n = len(ev("proposal_decided"))
    _repair_events(conn)                                            # now everything is written: nothing more
    assert len(ev("proposal_decided")) == n and len(ev("mission_created")) == 1


def test_repair_reuses_a_recorded_capability_list_and_a_recorded_mission_event(conn: sqlite3.Connection) -> None:
    b = plant(conn, [], state="started", decided_by="auto", decided_at=NOW)
    mid = mission_for(conn, b)
    made_event(b, ["files.read", "zed"])
    events.emit("mission_created", {"id": mid}, actor=ACTOR, session_id=mid)
    _repair_events(conn)
    assert len(ev("proposal_made")) == 1                              # the recorded one is not repeated
    (late,) = ev("proposal_decided")
    assert late.payload["capabilities"] == ["files.read", "zed"] and late.payload["mission_id"] == mid
    assert len(ev("mission_created")) == 1                           # already there: not written again


def test_repair_ignores_unreadable_decided_events_and_keeps_going(conn: sqlite3.Connection) -> None:
    a = plant(conn, [], state="started", decided_by="auto", decided_at=NOW)
    b = plant(conn, [], state="waiting", decided_by="auto", decided_at=NOW + timedelta(minutes=1))
    feed = Feed(conn, {"proposal_decided": [None, "[1]", "{bad", json.dumps({"id": a})]})
    _repair_events(feed)                                              # type: ignore[arg-type]
    assert {e.payload["id"] for e in ev("proposal_decided")} == {b}
    assert {e.payload["id"] for e in ev("proposal_made")} == {b}


def test_repair_goes_through_every_decided_proposal(conn: sqlite3.Connection) -> None:
    ids = [plant(conn, [], state="started", decided_by="auto", decided_at=NOW + timedelta(minutes=i)) for i in range(3)]
    events.emit("proposal_decided", {"id": ids[0]}, actor=ACTOR)
    events.emit("proposal_decided", {"id": ids[1]}, actor=ACTOR)
    _repair_events(conn)
    assert [e.payload["id"] for e in ev("proposal_decided") if e.payload.get("late")] == [ids[2]]


def test_leftovers_decides_what_a_crashed_pass_left_proposed(conn: sqlite3.Connection) -> None:
    g1, g2 = goal(conn, "one"), goal(conn, "two")
    p1 = plant(conn, [{"kind": "goal", "ref": g1}], created=NOW)
    p2 = plant(conn, [{"kind": "goal", "ref": g2}], created=NOW + timedelta(minutes=1))
    plant(conn, [], state="waiting", decided_by="auto", decided_at=NOW)          # already decided: left alone
    made_event(p2, ["files.read"])
    pol = Policy(allowed_capabilities=frozenset({"plan"}), caps={"seconds": 1e9})
    assert _leftovers(conn, pol, "event") == [p1, p2]
    assert {e.payload["id"] for e in ev("proposal_made")} == {p1, p2}           # p1 gets a made event, p2 has its own
    assert len([e for e in ev("proposal_made") if e.payload["id"] == p2]) == 1
    assert prop_row(conn, p1)["state"] == "started"
    assert prop_row(conn, p2)["state"] == "waiting"
    assert "files.read" in prop_row(conn, p2)["reason"]
    d2 = decided_events(p2)[0]
    assert d2.payload["capabilities"] == ["files.read", "plan"]                    # the union, sorted
    assert decided_events(p1)[0].payload["capabilities"] == ["plan"]
    made1 = [e for e in ev("proposal_made") if e.payload["id"] == p1][0]
    assert made1.payload["capabilities"] == ["plan"]
    assert conn.execute("SELECT goal_id FROM missions WHERE proposal_id = ?", (p1,)).fetchone()[0] == g1
    assert _leftovers(conn, pol, "event") == []


# ---------------------------------------------------------------- the whole pass


def test_a_pass_sorts_its_proposals_into_started_and_waiting(conn: sqlite3.Connection) -> None:
    g = goal(conn, "make a plan")
    letter = dead_letter(conn)
    conn.execute("UPDATE dead_letters SET capability = 'payments.send' WHERE id = ?", (letter,))
    conn.commit()
    res = run_pass(ALLOW, "schedule")
    assert isinstance(res, PassResult) and len(res.made) == 2
    assert sorted(res.started + res.waiting) == sorted(res.made) and len(res.started) == len(res.waiting) == 1
    (goal_prop,) = [r for r in conn.execute("SELECT * FROM proposals") if r["source"] == "goal"]
    (letter_prop,) = [r for r in conn.execute("SELECT * FROM proposals") if r["source"] == "dead_letter"]
    assert res.started == [goal_prop["id"]] and res.waiting == [letter_prop["id"]]
    assert goal_prop["state"] == "started" and letter_prop["state"] == "waiting"
    assert json.loads(goal_prop["evidence"]) == [{"kind": "goal", "ref": g}]
    assert json.loads(goal_prop["cost"]) == {"usd": 0.0, "tokens": 40000, "seconds": 1800.0, "brain_calls": 4}
    made = {e.payload["id"]: e for e in ev("proposal_made")}
    for pid, e in made.items():                                       # what was written before it was decided
        assert e.payload["in_policy"] == 0 and e.payload["in_budget"] == 0
        assert e.payload["state"] == "proposed"
    assert made[letter_prop["id"]].payload["capabilities"] == ["payments.send"]
    assert run_pass(ALLOW, "schedule") == PassResult([], [], [])
