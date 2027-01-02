"""F19 rule 3: tanishi/initiative/needs.py, what counts as a need, with every boundary and every formula.

`detect()` is called with a fixed `now` over rows planted by SQL, and whole Need objects are compared, so a changed
number, operator or string shows. Fakes: none (temp Core State).
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tanishi.core_state.db import migrate, open_db
from tanishi.initiative import needs
from tanishi.initiative.needs import (
    HELD_PAUSES,
    Need,
    Situation,
    _caps,
    _clip,
    _performance,
    detect,
    evidence_capabilities,
    evidence_node,
    held_marker,
)
from tanishi.initiative.policy import Policy
from tanishi.initiative.timeutil import iso

NOW = datetime(2027, 3, 1, 12, 0, 0, tzinfo=UTC)
H = timedelta(hours=1)
D = timedelta(days=1)
US = timedelta(microseconds=1)
POL = Policy()


def t(delta: timedelta) -> str:
    return iso(NOW + delta)


@pytest.fixture
def conn() -> sqlite3.Connection:
    c = open_db()
    migrate(c)
    c.row_factory = sqlite3.Row
    yield c
    c.close()


class W:
    """Plants rows. Every helper commits."""

    def __init__(self, c: sqlite3.Connection) -> None:
        self.c = c

    def goal(self, title: Any = "a goal", rank: Any = 0.5, status: str = "active") -> str:
        gid = uuid.uuid4().hex
        self.c.execute("INSERT INTO goals (id, owner, title, rank, status, created_at) VALUES (?,?,?,?,?,?)",
                       (gid, "user", title, rank, status, t(-30 * D)))
        self.c.commit()
        return gid

    def mission(self, state: str = "pending", goal: str | None = None, deadline: timedelta | str | None = None,
                finished: timedelta | str | None = None, created: timedelta | str = -2 * D,
                objective: str = "an objective", pause_code: str | None = None, proposal_id: str | None = None,
                origin: str | None = None) -> str:
        mid = uuid.uuid4().hex
        when = created if isinstance(created, str) else t(created)
        dl = deadline if isinstance(deadline, str) or deadline is None else t(deadline)
        fin = finished if isinstance(finished, str) or finished is None else t(finished)
        self.c.execute(
            "INSERT INTO missions (id, objective, owner, origin, goal_id, proposal_id, state, pause_code, deadline_at,"
            " created_at, updated_at, finished_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (mid, objective, "user", origin or ("proposal" if proposal_id else "owner"), goal, proposal_id, state,
             pause_code, dl, when, when, fin))
        self.c.commit()
        return mid

    def step(self, mid: str, cap: str = "files.read", state: str = "ready", seq: int | None = None) -> int:
        if seq is None:
            seq = self.c.execute("SELECT COALESCE(MAX(seq) + 1, 0) FROM mission_steps WHERE mission_id = ?",
                                 (mid,)).fetchone()[0]
        cur = self.c.execute(
            "INSERT INTO mission_steps (mission_id, seq, capability, input, idem_key, state, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?)", (mid, seq, cap, "{}", uuid.uuid4().hex, state, t(-D), t(-D)))
        self.c.commit()
        return cur.lastrowid

    def node(self, mid: str, cap: str | None = "research", state: str = "planned",
             deadline: timedelta | str | None = None, goal_id: str | None = None) -> str:
        gid = goal_id or self.goal("node", status="plan")
        dl = deadline if isinstance(deadline, str) or deadline is None else t(deadline)
        self.c.execute(
            "INSERT INTO plan_nodes (goal_id, mission_id, kind, capability, state, drop_reason, deadline_at,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (gid, mid, "project", cap, state, "why" if state == "dropped" else None, dl, t(-D), t(-D)))
        self.c.commit()
        return gid

    def letter(self, mid: str, sid: int, cap: str = "files.read", code: str = "retries_exhausted",
               resolved: bool = False) -> int:
        cur = self.c.execute(
            "INSERT INTO dead_letters (mission_id, step_id, capability, reason_code, reason, attempts, created_at,"
            " resolved_at, resolution) VALUES (?,?,?,?,?,?,?,?,?)",
            (mid, sid, cap, code, "r", 3, t(-2 * H), t(-H) if resolved else None, "dropped" if resolved else None))
        self.c.commit()
        return cur.lastrowid

    def proposal(self, evidence: list[Any], state: str = "started") -> str:
        pid = uuid.uuid4().hex
        self.c.execute("INSERT INTO proposals (id, source, objective, evidence, expected_value, cost, in_policy,"
                       " in_budget, state, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (pid, "goal", "o", json.dumps(evidence), 1.0, "{}", 1, 1, state, t(-H)))
        self.c.commit()
        return pid

    def meas(self, value: float, when: timedelta | str, metric: str = "success_rate", unit: str = "ratio",
             label: str = "real", wl: str | None = "wl", subject: str | None = "subj", entry: str = "F24") -> int:
        cur = self.c.execute(
            "INSERT INTO measurements (ts, entry, metric, value, unit, subject_kind, subject_id, workload, label)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (when if isinstance(when, str) else t(when), entry, metric, value, unit, "workload", subject, wl, label))
        self.c.commit()
        return cur.lastrowid


@pytest.fixture
def w(conn: sqlite3.Connection) -> W:
    return W(conn)


def flat(conn: sqlite3.Connection, policy: Policy = POL, now: datetime = NOW) -> list[Need]:
    return [n for s in detect(conn, policy, now) for n in s.needs]


def of_kind(conn: sqlite3.Connection, kind: str, policy: Policy = POL) -> list[Need]:
    return [n for n in flat(conn, policy) if n.kind == kind]


def refs(needs_: list[Need]) -> set[str]:
    return {str(n.evidence[0]["ref"]) for n in needs_}


# ---------------------------------------------------------------- small helpers


def test_constants_and_markers() -> None:
    assert needs.PRIORITY == ("dead_letter", "failed_task", "deadline", "goal", "performance")
    assert needs.OPEN_MISSION == ("pending", "running", "paused")
    assert HELD_PAUSES == ("emergency_stop", "budget")
    assert needs.HIGHER_BETTER_UNITS == {"ratio", "score"} and needs.LOWER_BETTER_UNITS == {"ms", "s", "usd", "tokens"}
    assert held_marker("budget") == "paused:budget"


def test_clip_flattens_whitespace_and_cuts_at_120() -> None:
    assert _clip("  a   b\n\tc ") == "a b c"
    assert _clip(None) == "" and _clip("") == "" and _clip(0) == ""
    assert _clip("x" * 200) == "x" * 120 and _clip("y" * 120) == "y" * 120 and _clip("z" * 119) == "z" * 119
    assert _clip(12345) == "12345"


def test_caps_keeps_only_non_empty_names_sorted_and_unique() -> None:
    assert _caps("b", "", None, 5, "a", "b", 0, ["x"]) == ["a", "b"]
    assert _caps() == []


def test_evidence_node_names_the_node_of_each_kind() -> None:
    series = {5: "key-5"}
    assert evidence_node({"kind": "goal", "ref": "g1"}, series) == "g:g1"
    assert evidence_node({"kind": "plan_node", "ref": "g1"}, series) == "g:g1"
    assert evidence_node({"kind": "mission", "ref": "m1"}, series) == "m:m1"
    assert evidence_node({"kind": "step", "ref": 7}, series) == "s:7"
    assert evidence_node({"kind": "dead_letter", "ref": 3}, series) == "d:3"
    assert evidence_node({"kind": "measurement", "ref": 5}, series) == "ser:key-5"
    assert evidence_node({"kind": "measurement", "ref": "5"}, series) == "ser:key-5"
    assert evidence_node({"kind": "measurement", "ref": 99}, series) == "x:99"           # KeyError
    assert evidence_node({"kind": "measurement", "ref": None}, series) == "x:None"       # TypeError
    assert evidence_node({"kind": "measurement", "ref": "abc"}, series) == "x:abc"       # ValueError
    assert evidence_node({"kind": "measurement", "ref": [1]}, series) == "x:[1]"
    assert evidence_node({"kind": "event", "ref": 1}, series) is None
    assert evidence_node({}, series) is None


# ---------------------------------------------------------------- standing goals


def test_goal_need_fields(conn: sqlite3.Connection, w: W) -> None:
    g = w.goal("  write   the\nplan ", rank=0.123456)
    assert flat(conn) == [Need(
        "goal", [f"g:{g}"], [{"kind": "goal", "ref": g}], ["plan"], "Make progress on the standing goal: write the plan",
        3.741, "standing goal with no open mission and no success in the look-back window; value 3 plus 6 times its rank",
        goal_id=g)]


@pytest.mark.parametrize("rank,value", [(0.0, 3.0), (0.25, 4.5), (0.5, 6.0), (1.0, 9.0), (2.5, 9.0), (-3.0, 3.0),
                                        (None, 6.0), ("abc", 6.0), (7, 9.0)])
def test_goal_value_is_three_plus_six_times_the_clamped_rank(conn: sqlite3.Connection, w: W, rank: Any,
                                                             value: float) -> None:
    w.goal("g", rank=rank)
    (n,) = flat(conn)
    assert n.value == value


def test_goal_objective_falls_back_to_the_id_and_clips_the_title(conn: sqlite3.Connection, w: W) -> None:
    blank, spaces, long = w.goal(""), w.goal("   "), w.goal("q" * 200)
    got = {n.goal_id: n.objective for n in flat(conn)}
    assert got[blank] == f"Make progress on the standing goal: {blank}"
    assert got[spaces] == f"Make progress on the standing goal: {spaces}"
    assert got[long] == "Make progress on the standing goal: " + "q" * 120


def test_goals_that_need_nothing(conn: sqlite3.Connection, w: W) -> None:
    w.goal("inactive first", status="paused")
    w.goal("plan row", status="plan")
    busy = {s: w.goal(f"busy {s}") for s in ("pending", "running", "paused")}
    for s, g in busy.items():
        w.mission(s, goal=g, pause_code="other" if s == "paused" else None)
    won = w.goal("won lately")
    w.mission("succeeded", goal=won, finished=-D)
    edge_in = w.goal("won at the edge of the look-back")
    w.mission("succeeded", goal=edge_in, finished=-7 * D)
    future_in = w.goal("won, stamped a day ahead")
    w.mission("succeeded", goal=future_in, finished=D)
    plain = w.goal("needs work")                                        # after all the skipped ones
    assert refs(of_kind(conn, "goal")) == {plain}


def test_a_win_outside_the_window_or_no_win_does_not_count(conn: sqlite3.Connection, w: W) -> None:
    too_old = w.goal("old win")
    w.mission("succeeded", goal=too_old, finished=-7 * D - US)
    too_new = w.goal("win stamped too far ahead")
    w.mission("succeeded", goal=too_new, finished=D + US)
    unfinished = w.goal("succeeded without a time")
    w.mission("succeeded", goal=unfinished)
    garbage = w.goal("succeeded with a garbage time")
    w.mission("succeeded", goal=garbage, finished="garbage")
    failed = w.goal("failed lately")
    w.mission("failed", goal=failed, finished=-D)
    cancelled = w.goal("cancelled lately")
    w.mission("cancelled", goal=cancelled, finished=-D)
    assert refs(of_kind(conn, "goal")) == {too_old, too_new, unfinished, garbage, failed, cancelled}


def test_the_look_back_follows_the_policy(conn: sqlite3.Connection, w: W) -> None:
    g = w.goal("g")
    w.mission("succeeded", goal=g, finished=-2 * D)
    assert of_kind(conn, "goal", Policy(lookback_days=3.0)) == []
    assert len(of_kind(conn, "goal", Policy(lookback_days=1.0))) == 1


# ---------------------------------------------------------------- deadlines


def test_deadline_mission_need_fields(conn: sqlite3.Connection, w: W) -> None:
    g = w.goal("standing", status="paused")
    m = w.mission("running", goal=g, deadline=40 * H, objective="  ship   it\n now ")
    s1, s2 = w.step(m, "files.read"), w.step(m, "files.read")
    assert s1 != s2
    w.step(m, "zzz.dropped", state="dropped")
    assert of_kind(conn, "deadline") == [Need(
        "deadline", [f"m:{m}"], [{"kind": "mission", "ref": m}], ["files.read"], "Meet the deadline of mission: ship it now",
        5.833, "open mission whose deadline is 40.0 hours away; value 5 plus 5 times how close it is", goal_id=g)]


@pytest.mark.parametrize("left_h,value,text", [(12, 8.75, "12.0"), (0, 10.0, "0.0"), (-10, 10.0, "-10.0"),
                                               (48, 5.0, "48.0"), (24, 7.5, "24.0"), (40, 5.833, "40.0")])
def test_deadline_urgency_scales_with_time_left(conn: sqlite3.Connection, w: W, left_h: float, value: float,
                                                text: str) -> None:
    w.mission("pending", deadline=timedelta(hours=left_h))
    (n,) = of_kind(conn, "deadline")
    assert n.value == value and n.basis == f"open mission whose deadline is {text} hours away; value 5 plus 5 times how close it is"


def test_deadline_urgency_uses_the_horizon_with_a_floor_of_one_hour(conn: sqlite3.Connection, w: W) -> None:
    w.mission("pending", deadline=timedelta(hours=0.5))
    assert of_kind(conn, "deadline", Policy(deadline_horizon_hours=0.5))[0].value == 7.5     # span is 1 hour, not 0.5
    assert of_kind(conn, "deadline", Policy(deadline_horizon_hours=3.0))[0].value == round(5 + 5 * (1 - 0.5 / 3), 3)
    w.mission("pending", deadline=timedelta(0), objective="due right now")
    right_now = [n for n in of_kind(conn, "deadline", Policy(deadline_horizon_hours=0.0)) if "right now" in n.objective]
    assert [n.value for n in right_now] == [10.0]


def test_deadline_window_edges(conn: sqlite3.Connection, w: W) -> None:
    w.mission("pending", deadline=None)                                    # no deadline: skipped before the rest
    w.mission("pending", deadline="garbage")
    w.mission("succeeded", deadline=1 * H)                                 # not open
    w.mission("failed", deadline=1 * H)
    inside = {
        "oldest": w.mission("pending", deadline=-24 * H),
        "newest": w.mission("pending", deadline=48 * H),
        "middle": w.mission("running", deadline=5 * H),
        "paused": w.mission("paused", deadline=6 * H, pause_code="other"),
    }
    w.mission("pending", deadline=-24 * H - US)
    w.mission("pending", deadline=48 * H + US)
    assert refs(of_kind(conn, "deadline")) == set(inside.values())


def test_a_wider_horizon_reaches_further(conn: sqlite3.Connection, w: W) -> None:
    far = w.mission("pending", deadline=60 * H)
    assert of_kind(conn, "deadline") == []
    assert refs(of_kind(conn, "deadline", Policy(deadline_horizon_hours=60.0))) == {far}


def test_mission_caps_come_from_steps_and_nodes_and_pauses(conn: sqlite3.Connection, w: W) -> None:
    bare = w.mission("pending", deadline=1 * H)
    stepped = w.mission("pending", deadline=2 * H)
    w.step(stepped, "b.cap")
    w.step(stepped, "a.cap")
    w.step(stepped, "a.cap")
    w.step(stepped, "gone.cap", state="dropped")
    noded = w.mission("pending", deadline=3 * H)
    w.node(noded, "n.cap")
    w.node(noded, "dead.node", state="dropped")
    w.node(noded, "", state="planned")
    held_budget = w.mission("paused", deadline=4 * H, pause_code="budget")
    w.step(held_budget, "s.cap")
    held_stop = w.mission("paused", deadline=5 * H, pause_code="emergency_stop")
    soft = w.mission("paused", deadline=6 * H, pause_code="owner_needed")
    running_with_code = w.mission("running", deadline=7 * H, pause_code="budget")
    by_ref = {n.evidence[0]["ref"]: n.capabilities for n in of_kind(conn, "deadline")}
    assert by_ref[bare] == ["plan"]
    assert by_ref[stepped] == ["a.cap", "b.cap"]
    assert by_ref[noded] == ["n.cap"]
    assert by_ref[held_budget] == ["paused:budget", "s.cap"]
    assert by_ref[held_stop] == ["paused:emergency_stop"]
    assert by_ref[soft] == ["plan"] and by_ref[running_with_code] == ["plan"]


def test_plan_node_deadline_need_fields(conn: sqlite3.Connection, w: W) -> None:
    m = w.mission("pending")
    g = w.node(m, "research", deadline=10 * H)
    assert of_kind(conn, "deadline") == [Need(
        "deadline", [f"g:{g}", f"m:{m}"], [{"kind": "plan_node", "ref": g}], ["research"],
        f"Meet the deadline of plan task {g}", 6.0,
        "open plan node whose deadline falls inside the horizon; flat value 6")]


def test_plan_node_states_and_window_edges(conn: sqlite3.Connection, w: W) -> None:
    m = w.mission("pending")
    for state in ("done", "failed", "dropped"):
        w.node(m, "x", state=state, deadline=1 * H)
    w.node(m, "x", deadline=None)
    w.node(m, "x", deadline="garbage")
    want = {
        w.node(m, "x", state="planned", deadline=-24 * H),
        w.node(m, "x", state="running", deadline=48 * H),
        w.node(m, "x", state="planned", deadline=1 * H),
    }
    w.node(m, "x", deadline=-24 * H - US)
    w.node(m, "x", deadline=48 * H + US)
    got = {n.evidence[0]["ref"] for n in of_kind(conn, "deadline")}
    assert got == want


def test_a_plan_node_without_a_capability_needs_plan(conn: sqlite3.Connection, w: W) -> None:
    m = w.mission("pending")
    w.node(m, cap=None, deadline=1 * H)
    w.node(m, cap="", deadline=1 * H)
    w.node(m, cap="files.read", deadline=1 * H)
    caps = sorted(tuple(n.capabilities) for n in of_kind(conn, "deadline"))
    assert caps == [("files.read",), ("plan",), ("plan",)]


# ---------------------------------------------------------------- failed tasks


def test_failed_task_need_fields(conn: sqlite3.Connection, w: W) -> None:
    g = w.goal("g", status="paused")
    m = w.mission("failed", goal=g, finished=-2 * D, objective="the\n big   job")
    failed = [w.step(m, "c.cap", "failed"), w.step(m, "a.cap", "failed"), w.step(m, "b.cap", "failed"),
              w.step(m, "d.cap", "failed")]
    w.step(m, "ok.cap", "ready")
    w.step(m, "drop.cap", "dropped")
    (n,) = of_kind(conn, "failed_task")
    assert n == Need(
        "failed_task", [f"m:{m}"],
        [{"kind": "mission", "ref": m}] + [{"kind": "step", "ref": s} for s in failed[:3]],
        ["a.cap", "b.cap", "c.cap", "d.cap", "ok.cap"], "Retry or repair the failed mission: the big job", 7.0,
        "mission failed inside the look-back window and nothing later covers its goal; flat value 7", goal_id=g)


def test_failed_task_window_edges(conn: sqlite3.Connection, w: W) -> None:
    w.mission("failed", finished=None)
    w.mission("failed", finished="garbage")
    w.mission("succeeded", finished=-D)
    w.mission("cancelled", finished=-D)
    want = {w.mission("failed", finished=-7 * D), w.mission("failed", finished=D), w.mission("failed", finished=-D)}
    w.mission("failed", finished=-7 * D - US)
    w.mission("failed", finished=D + US)
    assert refs(of_kind(conn, "failed_task")) == want


def test_a_later_mission_on_the_goal_covers_a_failure(conn: sqlite3.Connection, w: W) -> None:
    covered = {}
    for name, state in (("pending", "pending"), ("running", "running"), ("paused", "paused"), ("done", "succeeded")):
        g = w.goal(name, status="paused")
        f = w.mission("failed", goal=g, finished=-2 * D, created=-5 * D)
        w.mission(state, goal=g, created=-4 * D, pause_code="other" if state == "paused" else None)
        covered[name] = f
    uncovered = {}
    g = w.goal("earlier", status="paused")                                   # a mission created before is no cover
    uncovered["earlier"] = w.mission("failed", goal=g, finished=-2 * D, created=-5 * D)
    w.mission("succeeded", goal=g, created=-6 * D)
    g = w.goal("same time", status="paused")                                # created at the same instant: not later
    uncovered["same"] = w.mission("failed", goal=g, finished=-2 * D, created=-5 * D)
    w.mission("pending", goal=g, created=-5 * D)
    g = w.goal("also failed", status="paused")                              # a later failure is no cover
    uncovered["failed"] = w.mission("failed", goal=g, finished=-2 * D, created=-5 * D)
    w.mission("cancelled", goal=g, created=-4 * D)
    g = w.goal("other goal", status="paused")
    uncovered["other"] = w.mission("failed", goal=g, finished=-2 * D, created=-5 * D)
    w.mission("pending", goal=w.goal("someone else", status="paused"), created=-4 * D)
    uncovered["nogoal"] = w.mission("failed", finished=-2 * D, created=-5 * D)
    w.mission("pending", created=-4 * D)
    g = w.goal("unreadable later time", status="paused")
    uncovered["unreadable"] = w.mission("failed", goal=g, finished=-2 * D, created=-5 * D)
    w.mission("pending", goal=g, created="garbage")
    got = refs(of_kind(conn, "failed_task"))
    assert got == set(uncovered.values())
    assert not got & set(covered.values())


def test_failure_with_unreadable_creation_time_compares_the_later_mission_with_its_finish(conn: sqlite3.Connection,
                                                                                         w: W) -> None:
    g = w.goal("g", status="paused")
    f = w.mission("failed", goal=g, finished=-2 * D, created="garbage")
    w.mission("pending", goal=g, created=-2 * D - H)        # before the failure ended: no cover
    assert refs(of_kind(conn, "failed_task")) == {f}
    w.mission("pending", goal=g, created=-2 * D + H)        # after it ended: covered
    assert of_kind(conn, "failed_task") == []


def test_a_failed_mission_without_failed_steps_cites_only_itself(conn: sqlite3.Connection, w: W) -> None:
    m = w.mission("failed", finished=-D)
    (n,) = of_kind(conn, "failed_task")
    assert n.evidence == [{"kind": "mission", "ref": m}] and n.capabilities == ["plan"]


# ---------------------------------------------------------------- dead letters


def test_dead_letter_need_fields(conn: sqlite3.Connection, w: W) -> None:
    m = w.mission("succeeded", finished=-3 * D)
    s = w.step(m, "files.read", "failed")
    d = w.letter(m, s, cap="files.read", code="retries   exhausted")
    assert of_kind(conn, "dead_letter") == [Need(
        "dead_letter", [f"d:{d}"], [{"kind": "dead_letter", "ref": d}], ["files.read"],
        "Resolve the dead letter on capability files.read (retries exhausted)", 6.5,
        "unresolved dead letter: a step reached failed and nothing has dealt with it; flat value 6.5",
        dead_letters=[d])]


def test_resolved_dead_letters_are_skipped(conn: sqlite3.Connection, w: W) -> None:
    m = w.mission("succeeded", finished=-3 * D)
    s1, s2 = w.step(m, "a", "failed"), w.step(m, "b", "failed")
    w.letter(m, s1, resolved=True)
    open_one = w.letter(m, s2)
    assert [n.dead_letters for n in of_kind(conn, "dead_letter")] == [[open_one]]


# ---------------------------------------------------------------- performance


def series(w: W, recent: list[float], earlier: list[float], **kw: Any) -> tuple[list[int], list[int]]:
    r = [w.meas(v, -(i + 1) * D, **kw) for i, v in enumerate(recent)]
    e = [w.meas(v, -(10 + i) * D, **kw) for i, v in enumerate(earlier)]
    return r, e


def perf(conn: sqlite3.Connection, policy: Policy = POL) -> list[Need]:
    return of_kind(conn, "performance", policy)


def test_performance_need_fields(conn: sqlite3.Connection, w: W) -> None:
    r, e = series(w, [0.5, 0.5, 0.5], [0.9, 0.9, 0.9], wl="the  workload")
    (n,) = perf(conn)
    key = json.dumps(["F24", "success_rate", "workload", "subj", "the  workload"])
    assert n == Need(
        "performance", ["ser:" + key],
        [{"kind": "measurement", "ref": r[0]}, {"kind": "measurement", "ref": e[0]}], ["research"],
        "Investigate the drop in success_rate for F24 (the workload)", 6.222,
        "success_rate got worse by 44.4 percent (recent mean 0.5, earlier mean 0.9); "
        "value 4 plus 5 times the relative drop, capped")


def test_performance_evidence_is_the_newest_rows_and_unit_is_the_newest_recent(conn: sqlite3.Connection, w: W) -> None:
    # inserted out of time order, so that id order is not time order; the newest recent row says "ratio"
    a = w.meas(0.5, -3 * D, unit="ms")
    newest = w.meas(0.5, -1 * D, unit="ratio")
    b = w.meas(0.5, -2 * D, unit="ms")
    oldest_e = w.meas(0.9, -20 * D, unit="ms")
    newest_e = w.meas(0.9, -9 * D, unit="ms")
    mid_e = w.meas(0.9, -12 * D, unit="ms")
    (n,) = perf(conn)                          # "ratio" is higher-better and the mean fell; "ms" would read as better
    assert [i["ref"] for i in n.evidence] == [newest, newest_e]
    assert {a, b, oldest_e, mid_e}.isdisjoint(i["ref"] for i in n.evidence)


@pytest.mark.parametrize("recent,earlier,unit,metric,fires", [
    (0.5, 0.9, "ratio", "whatever", True), (0.9, 0.5, "ratio", "whatever", False),
    (0.5, 0.9, "score", "whatever", True),
    (200.0, 100.0, "ms", "whatever", True), (100.0, 200.0, "ms", "whatever", False),
    (3.0, 2.0, "s", "x", True), (3.0, 2.0, "usd", "x", True), (3.0, 2.0, "tokens", "x", True),
    (5.0, 10.0, "n", "throughput_per_hour", True), (10.0, 5.0, "n", "throughput_per_hour", False),
    (5.0, 10.0, "n", "verified_missions", True), (5.0, 10.0, "n", "score", True),
    (10.0, 5.0, "n", "interventions", True), (5.0, 10.0, "n", "interventions", False),
    (10.0, 5.0, "n", "latency_ms", True), (10.0, 5.0, "n", "cost_usd", True),
    (10.0, 5.0, "n", "duplicated_effects", True), (10.0, 5.0, "n", "tokens", True),
    (5.0, 10.0, "n", "unknown_metric", False), (10.0, 5.0, "n", "unknown_metric", False),
    (10.0, 5.0, "ms", "success_rate", True),        # the unit says lower is better, whatever the metric says
    (5.0, 10.0, "ms", "success_rate", False),
    (10.0, 5.0, "usd", "unknown_metric", True),
    (5.0, 10.0, "ratio", "latency_ms", True),       # the unit says higher is better
])
def test_performance_direction_comes_from_the_unit_then_the_metric(conn: sqlite3.Connection, w: W, recent: float,
                                                                   earlier: float, unit: str, metric: str,
                                                                   fires: bool) -> None:
    series(w, [recent] * 3, [earlier] * 3, unit=unit, metric=metric)
    assert bool(perf(conn)) is fires


def test_performance_value_cases(conn: sqlite3.Connection, w: W) -> None:
    series(w, [200.0] * 3, [100.0] * 3, unit="ms", metric="latency_ms", wl="lat")
    series(w, [0.0] * 3, [1.0] * 3, unit="ratio", metric="success_rate", wl="collapse")
    series(w, [1.0, 1.0, 1.0], [1.0001234567] * 3 if False else [1.0] * 3, unit="ratio", wl="flat")
    by_wl = {n.objective.split("(")[-1].rstrip(")"): n for n in perf(conn)}
    assert set(by_wl) == {"lat", "collapse"}
    assert by_wl["lat"].value == 9.0 and "got worse by 100.0 percent (recent mean 200, earlier mean 100)" in by_wl["lat"].basis
    assert by_wl["collapse"].value == 9.0 and "by 100.0 percent (recent mean 0, earlier mean 1)" in by_wl["collapse"].basis


def test_performance_value_rounds_to_three_places_and_caps_at_one(conn: sqlite3.Connection, w: W) -> None:
    series(w, [0.8765433] * 3, [1.0] * 3, wl="small")          # rel 0.1234567
    series(w, [10.0] * 3, [1.0] * 3, unit="ms", metric="latency_ms", wl="huge")   # rel 9, capped
    by_wl = {n.objective.split("(")[-1].rstrip(")"): n for n in perf(conn)}
    assert by_wl["small"].value == 4.617 and "got worse by 12.3 percent (recent mean 0.8765, earlier mean 1)" in by_wl["small"].basis
    assert by_wl["huge"].value == 9.0 and "got worse by 900.0 percent" in by_wl["huge"].basis


def test_performance_zero_earlier_mean_does_not_divide_by_zero(conn: sqlite3.Connection, w: W) -> None:
    series(w, [5.0] * 3, [0.0] * 3, unit="ms", metric="latency_ms")
    (n,) = perf(conn)
    assert n.value == 9.0 and "got worse by 500000000000000.0 percent" in n.basis


def test_performance_threshold_is_strictly_greater(conn: sqlite3.Connection, w: W) -> None:
    series(w, [0.75] * 3, [1.0] * 3)          # a drop of exactly 0.25
    assert perf(conn, Policy(performance_drop=0.25)) == []
    assert len(perf(conn, Policy(performance_drop=0.24))) == 1
    assert perf(conn, Policy(performance_drop=0.26)) == []


def test_performance_needs_three_points_on_each_side(conn: sqlite3.Connection, w: W) -> None:
    series(w, [0.5, 0.5], [0.9] * 5, wl="two-recent")
    series(w, [0.5] * 5, [0.9, 0.9], wl="two-earlier")
    series(w, [0.5] * 3, [0.9] * 3, wl="three-each")
    series(w, [0.5] * 4, [0.9] * 4, wl="four-each")
    assert {n.objective.split("(")[-1].rstrip(")") for n in perf(conn)} == {"three-each", "four-each"}


def test_performance_window_edges(conn: sqlite3.Connection, w: W) -> None:
    # three recent rows: the last is exactly 7 days old (that is "earlier"), so recent has 2 and nothing fires ...
    for v, d in ((0.5, -1 * D), (0.5, -2 * D), (0.5, -7 * D)):
        w.meas(v, d, wl="seven")
    for i in range(3):
        w.meas(0.9, -(10 + i) * D, wl="seven")
    assert perf(conn) == []
    w.meas(0.5, -7 * D + US, wl="seven")                       # ... one microsecond later it is recent
    assert len(perf(conn)) == 1


def test_performance_earlier_edge_and_the_present(conn: sqlite3.Connection, w: W) -> None:
    for i in range(3):
        w.meas(0.5, -(i + 1) * D, wl="e")
    w.meas(0.9, -28 * D, wl="e")                               # exactly 28 days: outside
    w.meas(0.9, -10 * D, wl="e")
    w.meas(0.9, -11 * D, wl="e")
    assert perf(conn) == []
    w.meas(0.9, -28 * D + US, wl="e")                          # one microsecond inside
    assert len(perf(conn)) == 1


def test_performance_ignores_future_and_unreal_and_unreadable_rows(conn: sqlite3.Connection, w: W) -> None:
    w.meas(0.5, "garbage", wl="x")                              # skipped before the good ones
    w.meas(0.5, -1 * D, wl="x", label="test")
    w.meas(0.5, US, wl="x")                                     # in the future
    for v, d in ((0.5, -1 * D), (0.5, -2 * D), (0.5, -3 * D), (0.9, -10 * D), (0.9, -11 * D), (0.9, -12 * D)):
        w.meas(v, d, wl="x")
    (n,) = perf(conn)
    assert "recent mean 0.5," in n.basis
    w.meas(0.5, timedelta(0), wl="x")                           # exactly now counts as recent
    assert len(perf(conn)) == 1


def test_performance_now_is_an_inclusive_edge(conn: sqlite3.Connection, w: W) -> None:
    w.meas(0.5, timedelta(0), wl="y")
    w.meas(0.5, -1 * D, wl="y")
    assert perf(conn) == []                                     # two recent only
    w.meas(0.5, -2 * D, wl="y")
    for i in range(3):
        w.meas(0.9, -(10 + i) * D, wl="y")
    assert len(perf(conn)) == 1


def test_performance_skips_small_and_unknown_series_and_keeps_going(conn: sqlite3.Connection, w: W) -> None:
    series(w, [0.5], [0.9], wl="too small")
    series(w, [1.0] * 3, [2.0] * 3, unit="n", metric="mystery", wl="unknown")
    series(w, [0.5] * 3, [0.9] * 3, wl="good")
    assert [n.objective.split("(")[-1].rstrip(")") for n in perf(conn)] == ["good"]


def test_performance_objective_names_the_subject_when_there_is_no_workload(conn: sqlite3.Connection, w: W) -> None:
    series(w, [0.5] * 3, [0.9] * 3, wl=None, subject="the subject")
    series(w, [0.5] * 3, [0.9] * 3, wl="", subject="second subject")
    assert sorted(n.objective for n in perf(conn)) == [
        "Investigate the drop in success_rate for F24 (second subject)",
        "Investigate the drop in success_rate for F24 (the subject)"]


def test_performance_can_be_called_directly_with_rows(conn: sqlite3.Connection, w: W) -> None:
    series(w, [0.5] * 3, [0.9] * 3)
    rows = conn.execute("SELECT id, ts, entry, metric, value, unit, subject_kind, subject_id, workload, label "
                        "FROM measurements").fetchall()
    assert len(_performance(rows, POL, NOW)) == 1
    assert _performance(rows, Policy(performance_drop=0.5), NOW) == []
    assert _performance(rows, POL, NOW - 40 * D) == []


# ---------------------------------------------------------------- situations


def test_needs_that_belong_together_form_one_situation_ordered_by_kind(conn: sqlite3.Connection, w: W) -> None:
    g = w.goal("standing")
    m = w.mission("failed", goal=g, finished=-D)
    s = w.step(m, "files.read", "failed")
    d = w.letter(m, s)
    (sit,) = detect(conn, POL, NOW)
    assert isinstance(sit, Situation)
    assert [n.kind for n in sit.needs] == ["dead_letter", "failed_task", "goal"]
    assert refs(sit.needs) == {str(d), m, g}
    assert len({n.kind for n in sit.needs}) == 3


def test_a_goal_and_a_mission_under_it_are_one_situation(conn: sqlite3.Connection, w: W) -> None:
    g = w.goal("standing")
    w.mission("failed", goal=g, finished=-D)
    assert [len(s.needs) for s in detect(conn, POL, NOW)] == [2]


def test_situations_are_ordered_by_their_best_value(conn: sqlite3.Connection, w: W) -> None:
    w.goal("low", rank=0.0)
    w.goal("high", rank=1.0)
    w.goal("mid", rank=0.5)
    assert [s.needs[0].value for s in detect(conn, POL, NOW)] == [9.0, 6.0, 3.0]
    m = w.mission("failed", finished=-D)                                    # a 7.0 failure joins in between
    vals = [max(n.value for n in s.needs) for s in detect(conn, POL, NOW)]
    assert vals == sorted(vals, reverse=True) and vals == [9.0, 7.0, 6.0, 3.0]
    assert m


def test_a_dead_letter_joins_its_mission_and_step(conn: sqlite3.Connection, w: W) -> None:
    m = w.mission("failed", finished=-D)
    s = w.step(m, "files.read", "failed")
    w.letter(m, s)
    (sit,) = detect(conn, POL, NOW)
    assert sorted(n.kind for n in sit.needs) == ["dead_letter", "failed_task"]


def test_a_plan_node_joins_its_goal_and_mission(conn: sqlite3.Connection, w: W) -> None:
    g = w.goal("the standing goal")
    m = w.mission("pending", deadline=5 * H)
    w.node(m, "research", goal_id=g)
    (sit,) = detect(conn, POL, NOW)
    assert sorted(n.kind for n in sit.needs) == ["deadline", "deadline", "goal"] or \
        sorted(n.kind for n in sit.needs) == ["deadline", "goal"]


def test_an_open_proposal_on_any_cited_thing_blocks_the_situation(conn: sqlite3.Connection, w: W) -> None:
    expired_owner = w.proposal([{"kind": "goal", "ref": "nothing"}], state="expired")
    assert expired_owner
    g_expired = w.goal("blocked only by an expired proposal")
    w.proposal([{"kind": "goal", "ref": g_expired}], state="expired")            # an expired one is first and blocks nothing
    g_plain = w.goal("free")
    g_goal = w.goal("blocked by a goal ref")
    w.proposal([{"kind": "goal", "ref": g_goal}], state="waiting")
    m_mission = w.mission("pending", deadline=3 * H)
    w.proposal([{"kind": "mission", "ref": m_mission}], state="started")
    m_step = w.mission("failed", finished=-D)
    s = w.step(m_step, "files.read", "failed")
    w.proposal([{"kind": "step", "ref": s}], state="proposed")
    m_letter = w.mission("succeeded", finished=-D)
    s2 = w.step(m_letter, "files.read", "failed")
    d = w.letter(m_letter, s2)
    w.proposal([{"kind": "dead_letter", "ref": d}], state="declined")
    got = {n.kind + ":" + str(n.evidence[0]["ref"]) for n in flat(conn)}
    assert got == {f"goal:{g_expired}", f"goal:{g_plain}"}


def test_a_proposal_that_cites_a_plan_node_goal_blocks_its_mission_too(conn: sqlite3.Connection, w: W) -> None:
    m = w.mission("pending", deadline=5 * H)
    g = w.node(m, "research", deadline=4 * H)
    w.proposal([{"kind": "plan_node", "ref": g}])
    assert flat(conn) == []


def test_a_proposal_blocks_the_mission_it_started(conn: sqlite3.Connection, w: W) -> None:
    pid = w.proposal([{"kind": "event", "ref": "x"}])
    w.mission("pending", deadline=3 * H, proposal_id=pid)
    assert flat(conn) == []
    other = w.proposal([{"kind": "event", "ref": "x"}], state="expired")
    w.mission("pending", deadline=3 * H, proposal_id=other)
    assert len(flat(conn)) == 1                                              # an expired proposal blocks nothing


def test_measurement_evidence_blocks_the_whole_series(conn: sqlite3.Connection, w: W) -> None:
    r, e = series(w, [0.5] * 3, [0.9] * 3, wl="blocked")
    series(w, [0.5] * 3, [0.9] * 3, wl="free")
    w.proposal([{"kind": "measurement", "ref": e[1]}])                        # any row of the series
    assert [n.objective.split("(")[-1].rstrip(")") for n in perf(conn)] == ["free"]
    assert r


def test_a_proposal_citing_a_vanished_measurement_blocks_nothing_else(conn: sqlite3.Connection, w: W) -> None:
    series(w, [0.5] * 3, [0.9] * 3, wl="here")
    w.proposal([{"kind": "measurement", "ref": 99999}, {"kind": "measurement", "ref": None}])
    assert len(perf(conn)) == 1


def test_bad_evidence_text_and_shapes_are_ignored(conn: sqlite3.Connection, w: W) -> None:
    conn.execute("PRAGMA ignore_check_constraints = ON")
    for text in ("not json", '{"kind": "goal"}', "5", '["x", 3, null]'):
        conn.execute("INSERT INTO proposals (id, source, objective, evidence, expected_value, cost, in_policy,"
                     " in_budget, state, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (uuid.uuid4().hex, "goal", "o", text, 1.0, "{}", 1, 1, "started", t(-H)))
    conn.commit()
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    w.goal("still found")
    assert len(flat(conn)) == 1


def test_a_blocked_situation_does_not_stop_the_others(conn: sqlite3.Connection, w: W) -> None:
    g1 = w.goal("blocked", rank=1.0)
    w.proposal([{"kind": "goal", "ref": g1}])
    g2 = w.goal("free", rank=0.0)
    assert refs(flat(conn)) == {g2}


# ---------------------------------------------------------------- evidence_capabilities


def test_evidence_capabilities_of_each_kind(conn: sqlite3.Connection, w: W) -> None:
    g = w.goal("standing", status="paused")
    m = w.mission("paused", goal=g, pause_code="budget")
    w.step(m, "b.cap")
    w.step(m, "a.cap")
    w.step(m, "dropped.cap", state="dropped")
    w.node(m, "node.cap")
    w.node(m, "dead.cap", state="dropped")
    failed_step = w.step(w.mission("failed"), "step.cap", "failed")
    dm = w.mission("succeeded", finished=-D)
    ds = w.step(dm, "x", "failed")
    open_letter = w.letter(dm, ds, cap="letter.cap")
    dm2 = w.mission("succeeded", finished=-D)
    ds2 = w.step(dm2, "y", "failed")
    done_letter = w.letter(dm2, ds2, cap="done.cap", resolved=True)

    def ev(*items: dict) -> tuple:
        return evidence_capabilities(conn, list(items))

    assert ev({"kind": "mission", "ref": m}) == (["a.cap", "b.cap", "node.cap", "paused:budget"], [], g)
    assert ev({"kind": "step", "ref": failed_step}) == (["step.cap"], [], None)
    assert ev({"kind": "dead_letter", "ref": open_letter}) == (["letter.cap"], [open_letter], None)
    assert ev({"kind": "dead_letter", "ref": done_letter}) == (["done.cap"], [], None)
    assert ev({"kind": "measurement", "ref": 5}) == (["research"], [], None)
    assert ev({"kind": "event", "ref": 5}) == ([], [], None)
    assert ev() == ([], [], None)


def test_evidence_capabilities_of_a_goal_and_plan_nodes(conn: sqlite3.Connection, w: W) -> None:
    plain = w.goal("no plan node")
    m = w.mission("pending")
    with_cap = w.node(m, "node.cap")
    without_cap = w.node(m, None)
    empty_cap = w.node(m, "")

    def ev(kind: str, ref: str) -> tuple:
        return evidence_capabilities(conn, [{"kind": kind, "ref": ref}])

    assert ev("goal", plain) == (["plan"], [], plain)
    assert ev("goal", with_cap) == (["node.cap"], [], None)
    assert ev("plan_node", with_cap) == (["node.cap"], [], None)
    assert ev("plan_node", without_cap) == (["plan"], [], None)
    assert ev("plan_node", empty_cap) == (["plan"], [], None)
    assert ev("plan_node", "no such node") == ([], [], None)
    assert ev("goal", 77) == (["plan"], [], "77")


def test_evidence_capabilities_of_missions_in_odd_states(conn: sqlite3.Connection, w: W) -> None:
    assert evidence_capabilities(conn, [{"kind": "mission", "ref": "vanished"}]) == (["plan"], [], None)
    g1, g2 = w.goal("one"), w.goal("two")
    a = w.mission("pending", goal=g1)
    b = w.mission("pending", goal=g2)
    assert evidence_capabilities(conn, [{"kind": "mission", "ref": a}, {"kind": "mission", "ref": b}])[2] == g1
    bare = w.mission("pending")
    assert evidence_capabilities(conn, [{"kind": "mission", "ref": bare}, {"kind": "mission", "ref": b}])[2] == g2
    for code, want in (("emergency_stop", ["paused:emergency_stop"]), ("owner_needed", ["plan"]),
                       ("stuck", ["plan"])):
        m = w.mission("paused", pause_code=code)
        assert evidence_capabilities(conn, [{"kind": "mission", "ref": m}])[0] == want
    running = w.mission("running", pause_code="budget")
    assert evidence_capabilities(conn, [{"kind": "mission", "ref": running}])[0] == ["plan"]
    w.step(running, "only.cap")
    assert evidence_capabilities(conn, [{"kind": "mission", "ref": running}])[0] == ["only.cap"]


def test_evidence_capabilities_several_items_combine_sorted(conn: sqlite3.Connection, w: W) -> None:
    g = w.goal("standing")
    m = w.mission("pending")
    w.step(m, "z.cap")
    caps, letters, goal_id = evidence_capabilities(conn, [
        {"kind": "measurement", "ref": 1}, {"kind": "goal", "ref": g}, {"kind": "mission", "ref": m}])
    assert (caps, letters, goal_id) == (["plan", "research", "z.cap"], [], g)


def test_a_row_exactly_seven_days_old_counts_as_earlier(conn: sqlite3.Connection, w: W) -> None:
    for i in range(3):
        w.meas(0.5, -(i + 1) * D, wl="edge")
    w.meas(0.9, -7 * D, wl="edge")               # the third earlier row, exactly on the boundary
    w.meas(0.9, -10 * D, wl="edge")
    assert perf(conn) == []                      # only two earlier rows so far besides it
    w.meas(0.9, -11 * D, wl="edge")
    assert len(perf(conn)) == 1
    (n,) = perf(conn)
    assert n.evidence[1]["ref"] == conn.execute("SELECT id FROM measurements WHERE ts = ?", (t(-7 * D),)).fetchone()[0]
