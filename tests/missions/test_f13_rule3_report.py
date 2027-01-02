"""F13 rule 3: tanishi.missions.report, the honest stop. One item per step, each naming its state and its reason."""
import typing

import pytest

from tanishi.missions import create_mission
from tanishi.missions.report import _error, build_report, report_json, step_graph
from tanishi.missions.store import connect

CAPS = {"seconds": 1000, "tokens": 1000, "usd": 1.0, "attempts": 20}


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    monkeypatch.setenv("TANISHI_GUARD", "0")


@pytest.fixture
def conn():
    c = connect()
    yield c
    c.close()


def _set(conn, mid, seq, state, error=None):
    conn.execute("UPDATE mission_steps SET state=?, error=?, verification=? WHERE mission_id=? AND seq=?",
                 (state, error, '{"ok": true}' if state == "done" else None, mid, seq))


def _dead(conn, mid, seq, code, reason, attempts):
    sid = conn.execute("SELECT id FROM mission_steps WHERE mission_id=? AND seq=?", (mid, seq)).fetchone()[0]
    conn.execute("INSERT INTO dead_letters(mission_id, step_id, capability, reason_code, reason, attempts, created_at)"
                 " VALUES (?,?,?,?,?,?,?)", (mid, sid, "ok", code, reason, attempts, "2027-01-01T00:00:00+00:00"))


def _ids(conn, mid):
    return [r[0] for r in conn.execute("SELECT id FROM mission_steps WHERE mission_id=? ORDER BY seq", (mid,))]


def test_error_text_that_is_not_a_json_object_is_no_error_at_all():
    assert typing.get_type_hints(_error)["text"] == (str | None)
    assert _error(None) == {} and _error("") == {}
    assert _error("{not json") == {} and _error("[1]") == {} and _error("3") == {}
    assert _error('{"kind": "budget"}') == {"kind": "budget"}


def test_every_state_gets_its_own_sentence_and_the_roots_make_the_why(conn):
    names = ["ok", "bud", "ret", "other", "nodl", "nodl2", "dropb", "dropb2", "dropx", "appr", "pz", "cl", "it",
             "un", "w2", "w1", "idle"]
    steps = [{"tool": "t", "name": n, "input": {}} for n in names]
    steps[8]["after"] = ["bud"]
    steps[14]["after"] = ["bud", "ret", "ok"]
    steps[15]["after"] = ["ok", "bud"]
    mid = create_mission("r", steps, caps=CAPS)
    _set(conn, mid, 0, "done")
    for seq in (1, 2, 3, 4, 5):
        _set(conn, mid, seq, "failed")
    _set(conn, mid, 4, "failed", '{"message": "it broke"}')
    _dead(conn, mid, 1, "budget", "the usd cap", 1)
    _dead(conn, mid, 2, "retries_exhausted", "flaky", 3)
    _dead(conn, mid, 3, "bad_input", "nope", 2)
    _set(conn, mid, 6, "dropped", '{"kind": "budget", "message": "not run: tokens cap"}')
    _set(conn, mid, 7, "dropped", '{"kind": "budget"}')
    _set(conn, mid, 8, "dropped", '{"kind": "blocked"}')
    _set(conn, mid, 9, "paused", '{"kind": "needs_approval"}')
    _set(conn, mid, 10, "paused", '{"kind": "unknown_outcome"}')
    for seq, st in ((11, "claimed"), (12, "intent"), (13, "unknown")):
        _set(conn, mid, seq, st)
    rep = build_report(conn, mid)
    assert rep.did == ("ok: done and verified",)
    assert rep.not_done == (
        "bud: not run, a cap stopped it: the usd cap",
        "ret: dead-lettered after 3 attempts (retries used up): flaky",
        "other: dead-lettered (bad_input) after 2 attempts: nope",
        "nodl: failed: it broke",
        "nodl2: failed: no reason recorded",
        "dropb: not run: tokens cap",
        "dropb2: not run: a cap stopped it",
        "dropx: not run, it waited on bud",
        "appr: waiting for the owner's approval; it has not been called",
        "pz: outcome unknown, it may have happened and cannot be looked up; the owner is needed",
        "cl: outcome unknown, it may have happened (stuck or still being looked up)",
        "it: outcome unknown, it may have happened (stuck or still being looked up)",
        "un: outcome unknown, it may have happened (stuck or still being looked up)",
        "w2: not run, it waited on bud, ret",
        "w1: not run, it waited on bud",
        "idle: not run yet",
    )
    roots = [i for i in rep.not_done if not i.startswith(("dropx", "w2", "w1", "idle"))]
    assert rep.why == "; ".join(roots)
    assert isinstance(rep.did, tuple) and isinstance(rep.not_done, tuple)


def test_steps_without_a_plan_node_wait_for_every_lower_step(conn):
    mid = create_mission("r", [{"capability": "ok", "input": {}} for _ in range(3)], caps=CAPS)
    a, b, c = _ids(conn, mid)
    _set(conn, mid, 0, "failed", '{"message": "x"}')
    assert step_graph(conn, mid) == {a: ("failed", []), b: ("ready", [a]), c: ("ready", [a, b])}
    rep = build_report(conn, mid)
    assert rep.not_done == ("step0: failed: x", "step1: not run, it waited on step0",
                            "step2: not run, it waited on step0, step1")
    assert rep.why == "step0: failed: x"


def test_step_graph_follows_the_plan_dependencies(conn):
    mid = create_mission("r", [{"tool": "t", "name": "a", "input": {}},
                               {"tool": "t", "name": "b", "input": {}, "after": ["a"]},
                               {"tool": "t", "name": "c", "input": {}}], caps=CAPS)
    a, b, c = _ids(conn, mid)
    assert step_graph(conn, mid) == {a: ("ready", []), b: ("ready", [a]), c: ("ready", [])}
    assert build_report(conn, mid).not_done == ("a: not run yet", "b: not run, it waited on a", "c: not run yet")


def test_with_nothing_wrong_the_why_lists_what_has_not_run_and_with_nothing_left_it_is_empty(conn):
    mid = create_mission("r", [{"tool": "t", "name": "a", "input": {}}], caps=CAPS)
    assert build_report(conn, mid).why == "a: not run yet"
    _set(conn, mid, 0, "done")
    rep = build_report(conn, mid)
    assert (rep.did, rep.not_done, rep.why) == (("a: done and verified",), (), "")


def test_report_json_falls_back_to_the_pause_reason_or_the_state(conn):
    mid = create_mission("r", [{"tool": "t", "name": "a", "input": {}}], caps=CAPS)
    _set(conn, mid, 0, "done")
    r = report_json(conn, mid)
    assert r == {"mission_id": mid, "state": "pending", "did": ["a: done and verified"], "not_done": [],
                 "why": "the mission is pending"}
    conn.execute("UPDATE missions SET state='succeeded', finished_at='2027-01-01T00:00:00+00:00' WHERE id=?", (mid,))
    assert report_json(conn, mid)["why"] == ""
    conn.execute("UPDATE missions SET state='failed', pause_reason='waiting for the owner' WHERE id=?", (mid,))
    assert report_json(conn, mid)["why"] == "waiting for the owner"
    with pytest.raises(KeyError):
        report_json(conn, "nope")
