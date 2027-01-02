"""Rule-3 tests for tanishi.compiler.learn: crash repair, state writes, attempts, publish and the command line."""
from __future__ import annotations

import json
import sys

import pytest

from tanishi.compiler import learn
from tanishi.core_state import events as core_events
from tanishi.core_state import l3
from tests.compiler.f21_rule3_kit import (
    events_of,
    make_home,
    mission,
    new_attempt,
    new_skill,
    write_baseline,
    write_task,
)


@pytest.fixture
def home(tmp_path, monkeypatch):
    return make_home(tmp_path, monkeypatch)


S = l3.SkillState
P = l3.AttemptPhase


def fetch(conn, sid):
    return learn._load_skill(conn, sid)


@pytest.fixture
def conn(home):
    c = learn._db()
    yield c
    c.close()


def test_db_closes_and_reraises_when_repair_fails(home, monkeypatch):
    opened = []
    real = learn.open_db
    monkeypatch.setattr(learn, "open_db", lambda: opened.append(real()) or opened[-1])

    def boom(conn):
        raise KeyboardInterrupt("stop")
    monkeypatch.setattr(learn, "_repair", boom)
    with pytest.raises(KeyboardInterrupt):
        learn._db()
    with pytest.raises(Exception, match="closed"):
        opened[0].execute("select 1")


def test_db_runs_repair_and_returns_open_connection(home, monkeypatch):
    seen = []
    monkeypatch.setattr(learn, "_repair", lambda c: seen.append(c))
    c = learn._db()
    assert seen == [c] and c.execute("select count(*) from skills").fetchone()[0] == 0
    c.close()


def test_repair_restores_a_missing_attempt_row(conn):
    new_skill(conn, "a")
    now = l3.now_iso()
    with conn:
        l3.insert(conn, l3.Mission(id="m9", objective="o", owner=l3.Owner.TANISHI, origin=l3.MissionOrigin.TEST,
                                   created_at=now, updated_at=now))
    payload = {"skill_id": "a", "phase": "heldout", "passed": True, "judge": "F04", "ts": "2027-02-02T00:00:00Z",
               "task_set": "ts1", "mission_id": "m9", "result": {"decision": "accepted"}, "brain": "ollama:x:1"}
    eid = core_events.emit("skill_attempt", payload, actor="l3.f21")
    learn._repair(conn)
    (att,) = learn._attempts(conn, "a")
    assert (att.phase, att.passed, att.judge, att.ts, att.task_set, att.mission_id, att.result, att.brain,
            att.event_id) == (P.HELDOUT, True, "F04", "2027-02-02T00:00:00Z", "ts1", "m9",
                              {"decision": "accepted"}, "ollama:x:1", eid)
    learn._repair(conn)  # idempotent: the event now has its row
    assert len(learn._attempts(conn, "a")) == 1


def test_repair_attempt_minimal_payload_and_falsy_passed(conn):
    new_skill(conn, "a")
    core_events.emit("skill_attempt", {"skill_id": "a", "phase": "fresh", "passed": 0, "judge": "F04", "ts": "t"},
                     actor="l3.f21")
    learn._repair(conn)
    (att,) = learn._attempts(conn, "a")
    assert att.passed is False and att.task_set is None and att.mission_id is None and att.result is None
    assert att.brain is None


def test_repair_attempt_skips_what_is_not_ours(conn):
    new_skill(conn, "a")
    ok = {"skill_id": "a", "phase": "heldout", "passed": True, "judge": "F04", "ts": "t"}
    core_events.emit("skill_attempt", ok, actor="someone.else")
    core_events.emit("skill_attempt", dict(ok, skill_id="ghost"), actor="l3.f21")
    core_events.emit("skill_attempt", {"note": "no skill id"}, actor="l3.f21")
    core_events.emit("skill_attempt", ["not", "a", "dict"], actor="l3.f21")
    learn._repair(conn)
    assert learn._attempts(conn, "a") == []
    core_events.emit("skill_attempt", ok, actor="l3.f21")
    learn._repair(conn)
    assert len(learn._attempts(conn, "a")) == 1


def test_repair_attempt_skips_events_with_a_row(conn):
    new_skill(conn, "a")
    eid = core_events.emit("skill_attempt", {"skill_id": "a", "phase": "use", "passed": True, "judge": "j",
                                              "ts": "t"}, actor="l3.f21")
    new_attempt(conn, "a", P.USE, True, event_id=eid)
    learn._repair(conn)
    assert len(learn._attempts(conn, "a")) == 1


def test_repair_finishes_a_kept_skill(conn):
    new_skill(conn, "k")
    kept = {"id": "k", "kept_at": "2027-03-03T00:00:00Z", "rollback": {"to": None, "how": "h"}}
    core_events.emit("skill_kept", kept, actor="l3.f21")
    learn._repair(conn)
    sk = fetch(conn, "k")
    assert sk.state == S.KEPT and sk.kept_at == "2027-03-03T00:00:00Z" and sk.rollback == {"to": None, "how": "h"}
    assert sk.updated_at != "2027-01-01T00:00:00Z"
    assert sk.revoked_at is None and sk.revoke_reason is None


def test_repair_finishes_a_revoked_skill(conn):
    new_skill(conn, "r", state=S.KEPT)
    core_events.emit("skill_revoked", {"id": "r", "revoked_at": "2027-04-04T00:00:00Z", "revoke_reason": "why",
                                       "exam_task_ref": "/x.yaml"}, actor="l3.f21")
    learn._repair(conn)
    sk = fetch(conn, "r")
    assert (sk.state, sk.revoked_at, sk.revoke_reason, sk.exam_task_ref) == (
        S.REVOKED, "2027-04-04T00:00:00Z", "why", "/x.yaml")
    assert sk.kept_at == "2027-01-01T00:00:00Z"


def test_repair_state_events_that_change_nothing(conn):
    new_skill(conn, "revoked", state=S.REVOKED, revoked_at="t0", revoke_reason="first")
    new_skill(conn, "kept", state=S.KEPT, kept_at="t1")
    new_skill(conn, "cand")
    core_events.emit("skill_kept", {"id": "revoked", "kept_at": "late"}, actor="l3.f21")  # never un-revokes
    core_events.emit("skill_kept", {"id": "kept", "kept_at": "other"}, actor="l3.f21")  # already kept
    core_events.emit("skill_revoked", {"id": "revoked", "revoked_at": "other", "revoke_reason": "x"},
                     actor="l3.f21")  # already revoked
    core_events.emit("skill_kept", {"id": "cand"}, actor="someone.else")  # not ours
    core_events.emit("skill_kept", {"id": "ghost"}, actor="l3.f21")
    core_events.emit("skill_kept", ["list"], actor="l3.f21")
    learn._repair(conn)
    assert (fetch(conn, "revoked").state, fetch(conn, "revoked").revoked_at) == (S.REVOKED, "t0")
    assert (fetch(conn, "kept").state, fetch(conn, "kept").kept_at) == (S.KEPT, "t1")
    assert fetch(conn, "cand").state == S.CANDIDATE


def test_repair_finishes_revocation_after_failed_use(conn, home):
    new_skill(conn, "k", state=S.KEPT)
    new_attempt(conn, "k", P.USE, False, result={"task_id": "t/1"})
    learn._repair(conn)
    sk = fetch(conn, "k")
    assert sk.state == S.REVOKED and sk.exam_task_ref is None
    assert sk.revoke_reason == "failed in real use (revocation finished after an interrupted run)"
    (ev,) = events_of("skill_revoked")
    assert ev.actor == "l3.f21" and ev.payload["id"] == "k"


def test_repair_links_the_exam_task_of_the_last_failure(conn, home):
    new_skill(conn, "k", state=S.KEPT)
    exam = home / "learning" / "exam_tasks"
    write_task(exam, "exam-t_2", "p")
    new_attempt(conn, "k", P.USE, False, result={"task_id": "t 1"})
    new_attempt(conn, "k", P.USE, False, result={"task_id": "t:2"})
    new_attempt(conn, "k", P.USE, True, result={"task_id": "t3"})
    learn._repair(conn)
    assert fetch(conn, "k").exam_task_ref == str(exam / "exam-t_2.yaml")


def test_repair_failed_use_without_a_task_id(conn, home):
    new_skill(conn, "a", state=S.KEPT)
    new_skill(conn, "b", state=S.KEPT)
    write_task(home / "learning" / "exam_tasks", "exam-", "p", fname="exam-")
    new_attempt(conn, "a", P.USE, False, result="plain text")
    new_attempt(conn, "b", P.USE, False, result={"other": 1})
    learn._repair(conn)
    assert fetch(conn, "a").state == S.REVOKED and fetch(conn, "b").state == S.REVOKED
    assert fetch(conn, "a").exam_task_ref == str(home / "learning" / "exam_tasks" / "exam-.yaml")


def test_repair_leaves_good_kept_skills_alone(conn):
    new_skill(conn, "k1", state=S.KEPT)
    new_skill(conn, "k2", state=S.KEPT)
    new_attempt(conn, "k1", P.USE, True)
    new_attempt(conn, "k2", P.HELDOUT, False)  # a failed judgement in the past does not revoke a kept skill
    new_attempt(conn, "k2", P.FRESH, False)
    learn._repair(conn)
    assert fetch(conn, "k1").state == S.KEPT and fetch(conn, "k2").state == S.KEPT
    assert events_of("skill_revoked") == []


@pytest.mark.parametrize("phase", [P.HELDOUT, P.FRESH])
def test_repair_rejects_a_candidate_with_a_failed_judgement(conn, phase):
    new_skill(conn, "c")
    new_attempt(conn, "c", phase, False, result={"decision": "rejected"})
    learn._repair(conn)
    assert fetch(conn, "c").state == S.REJECTED


def test_repair_keeps_a_candidate_that_was_only_refused_or_passed(conn):
    new_skill(conn, "refused")
    new_skill(conn, "passed")
    new_skill(conn, "used")
    new_skill(conn, "mixed")
    new_attempt(conn, "refused", P.HELDOUT, False, result={"decision": "refused"})
    new_attempt(conn, "passed", P.HELDOUT, True, result={"decision": "accepted"})
    new_attempt(conn, "used", P.USE, False)
    new_attempt(conn, "mixed", P.HELDOUT, False, result={"decision": "refused"})
    new_attempt(conn, "mixed", P.FRESH, False, result={"decision": "rejected"})
    learn._repair(conn)
    assert [fetch(conn, i).state for i in ("refused", "passed", "used")] == [S.CANDIDATE] * 3
    assert fetch(conn, "mixed").state == S.REJECTED


def test_attempts_are_in_insert_order_and_per_skill(conn):
    new_skill(conn, "a")
    new_skill(conn, "b")
    for i, sid in enumerate(("a", "b", "a")):
        new_attempt(conn, sid, P.USE, bool(i % 2), result={"i": i})
    assert [a.result["i"] for a in learn._attempts(conn, "a")] == [0, 2]
    assert [a.result["i"] for a in learn._attempts(conn, "b")] == [1]
    assert learn._attempts(conn, "none") == []


def test_skills_are_listed_by_creation(conn):
    new_skill(conn, "late", created="2027-05-01T00:00:00Z")
    new_skill(conn, "early", created="2027-01-01T00:00:00Z")
    new_skill(conn, "early2", created="2027-01-01T00:00:00Z")
    assert [s.id for s in learn._all_skills(conn)] == ["early", "early2", "late"]
    assert learn._load_skill(conn, "early").id == "early" and learn._load_skill(conn, "zzz") is None


def test_save_state(conn):
    sk = new_skill(conn, "a")
    new = learn._save_state(conn, sk, state=S.REJECTED)
    assert new.state == S.REJECTED and new.updated_at != sk.updated_at and new.id == "a"
    assert fetch(conn, "a").state == S.REJECTED and fetch(conn, "a").updated_at == new.updated_at
    assert fetch(conn, "a").body == sk.body and fetch(conn, "a").scope == sk.scope
    pinned = learn._save_state(conn, new, state=S.KEPT, updated_at="2030-01-01T00:00:00Z", kept_at="k",
                               rollback={"to": None, "how": "h"})
    assert pinned.updated_at == "2030-01-01T00:00:00Z"
    got = fetch(conn, "a")
    assert (got.state, got.updated_at, got.kept_at, got.rollback) == (S.KEPT, "2030-01-01T00:00:00Z", "k",
                                                                       {"to": None, "how": "h"})
    other = new_skill(conn, "b")
    learn._save_state(conn, fetch(conn, "a"), state=S.REVOKED, revoked_at="r", revoke_reason="r")
    assert fetch(conn, "b").state == other.state  # only the one skill changes


def test_record_attempt_writes_event_then_row(conn):
    sk = new_skill(conn, "a")
    learn._record_attempt(conn, sk, phase="fresh", passed=True, judge="F04", task_set="ts9",
                          result={"decision": "accepted"}, model="gemma3:4b")
    (att,) = learn._attempts(conn, "a")
    assert (att.phase, att.passed, att.judge, att.task_set, att.result, att.brain, att.mission_id) == (
        P.FRESH, True, "F04", "ts9", {"decision": "accepted"}, "ollama:gemma3:4b", None)
    (ev,) = events_of("skill_attempt")
    assert ev.actor == "l3.f21" and att.event_id == ev.id and att.ts == ev.payload["ts"]
    assert ev.payload["skill_id"] == "a" and ev.payload["phase"] == "fresh" and ev.payload["passed"] == 1
    learn._record_attempt(conn, sk, phase="use", passed=False, judge="v.ok", task_set=None, result={}, model="m")
    assert [a.passed for a in learn._attempts(conn, "a")] == [True, False]


def test_published_counts(conn):
    new_skill(conn, "c", created="2027-01-03T00:00:00Z")
    new_skill(conn, "r", state=S.REJECTED, created="2027-01-01T00:00:00Z")
    new_skill(conn, "k", state=S.KEPT, created="2027-01-02T00:00:00Z")
    new_skill(conn, "v", state=S.REVOKED, created="2027-01-04T00:00:00Z")
    new_attempt(conn, "r", P.HELDOUT, False, result={"judge_attempt_id": "j1", "decision": "rejected"})
    new_attempt(conn, "k", P.HELDOUT, True, result={"judge_attempt_id": "j2"})
    new_attempt(conn, "k", P.FRESH, True, result={"judge_attempt_id": "j3"})
    new_attempt(conn, "k", P.USE, True, result="not a dict")
    new_attempt(conn, "v", P.USE, False)
    new_attempt(conn, "v", P.USE, False, result={"task_id": "t"})
    got = learn.published()
    assert got["counts"] == {"skills": 4, "heldout": {"passed": 1, "failed": 1}, "fresh": {"passed": 1, "failed": 0},
                             "use": {"passed": 1, "failed": 2}, "candidate": 1, "rejected": 1, "kept": 1,
                             "revoked": 1}
    assert [(s["id"], s["name"], s["version"], s["state"]) for s in got["skills"]] == [
        ("r", "pints:r", 1, "rejected"), ("k", "pints:k", 1, "kept"), ("c", "pints:c", 1, "candidate"),
        ("v", "pints:v", 1, "revoked")]
    by = {s["id"]: s["attempts"] for s in got["skills"]}
    assert by["r"] == [{"phase": "heldout", "passed": False, "judge_attempt_id": "j1"}]
    assert by["k"] == [{"phase": "heldout", "passed": True, "judge_attempt_id": "j2"},
                       {"phase": "fresh", "passed": True, "judge_attempt_id": "j3"},
                       {"phase": "use", "passed": True, "judge_attempt_id": None}]
    assert by["c"] == [] and [a["judge_attempt_id"] for a in by["v"]] == [None, None]


def test_published_empty(home):
    assert learn.published() == {"skills": [], "counts": {
        "skills": 0, "heldout": {"passed": 0, "failed": 0}, "fresh": {"passed": 0, "failed": 0},
        "use": {"passed": 0, "failed": 0}, "candidate": 0, "rejected": 0, "kept": 0, "revoked": 0}}


def test_publish_writes_sorted_indented_json(home, tmp_path):
    default = learn.publish()
    assert default == home / "learning" / "published.json"
    text = default.read_text()
    assert text == json.dumps(learn.published(), sort_keys=True, indent=1) + "\n"
    out = tmp_path / "sub" / "o.json"
    assert learn.publish(out) == out and out.read_text() == text


def test_publish_quietly_reports_and_swallows(home, monkeypatch, capsys):
    learn._publish_quietly()
    assert (home / "learning" / "published.json").exists()
    assert capsys.readouterr().err == ""
    monkeypatch.setattr(learn, "publish", lambda: (_ for _ in ()).throw(OSError("disk")))
    learn._publish_quietly()
    assert capsys.readouterr().err == "learn: could not rewrite published.json (OSError)\n"


def test_main_compile_from_file_and_from_core_state(home, tmp_path, capsys):
    base = write_baseline(tmp_path / "b.json")
    mfile = tmp_path / "m.json"
    mfile.write_text(json.dumps(mission("mf")), encoding="utf-8")
    assert learn.main(["compile", "--mission", str(mfile), "--baseline", str(base)]) == 0
    out = json.loads(capsys.readouterr().out)
    (sid,) = out["candidates"]
    assert (home / "learning" / "published.json").exists()
    conn = learn._db()
    with conn:
        now = l3.now_iso()
        l3.insert(conn, l3.Mission(id="mcs", objective="o", owner=l3.Owner.TANISHI, origin=l3.MissionOrigin.TEST,
                                   created_at=now, updated_at=now, state=l3.MissionState.FAILED))
        l3.insert(conn, l3.MissionStep(mission_id="mcs", seq=1, capability="c", input={"family": "pints"},
                                       idem_key="k1", created_at=now, updated_at=now,
                                       verification=l3.Verification(ok=False, checked="1 mile = 8 furlongs")))
    conn.close()
    assert learn.main(["compile", "--mission", "mcs", "--baseline", str(base)]) == 0
    (sid2,) = json.loads(capsys.readouterr().out)["candidates"]
    assert sid2 != sid
    assert learn.main(["compile", "--mission", "nope", "--baseline", str(base)]) == 1
    assert "learn: error (ValueError: no mission 'nope' in the Core State)" in capsys.readouterr().err


def test_main_dispatches_each_command(home, tmp_path, capsys, monkeypatch):
    calls = []
    monkeypatch.setattr(learn, "promote", lambda *a: calls.append(("promote", a)) or "kept")
    monkeypatch.setattr(learn, "use", lambda *a: calls.append(("use", a)) or {"score": 1})
    monkeypatch.setattr(learn, "rollback", lambda *a: calls.append(("rollback", a)) or a[0])
    assert learn.main(["promote", "--candidate", "c1", "--heldout", "h", "--fresh", "f", "--seeds", "1,2"]) == 0
    assert json.loads(capsys.readouterr().out) == {"skill": "c1", "state": "kept"}
    assert learn.main(["promote", "--candidate", "c1", "--heldout", "h", "--fresh", "f"]) == 0
    capsys.readouterr()
    assert learn.main(["use", "--task", "t.yaml", "--baseline", "b.json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"score": 1}
    assert learn.main(["rollback", "--skill", "s1"]) == 0
    assert json.loads(capsys.readouterr().out) == {"rolled_back": "s1"}
    from pathlib import Path
    assert calls == [("promote", ("c1", Path("h"), Path("f"), "1,2")), ("promote", ("c1", Path("h"), Path("f"), None)),
                     ("use", (Path("t.yaml"), Path("b.json"))), ("rollback", ("s1",))]
    assert (home / "learning" / "published.json").exists()


def test_main_publish_prints_the_path_and_does_not_republish(home, tmp_path, capsys, monkeypatch):
    assert learn.main(["publish"]) == 0
    assert capsys.readouterr().out == f"{home / 'learning' / 'published.json'}\n"
    out = tmp_path / "o.json"
    monkeypatch.setattr(learn, "_publish_quietly", lambda: pytest.fail("publish does not publish twice"))
    assert learn.main(["publish", "--out", str(out)]) == 0
    assert capsys.readouterr().out == f"{out}\n" and out.exists()


def test_main_refusal_and_error_exit_codes(home, capsys, monkeypatch):
    def refuse(*a):
        raise learn.Refusal("not today")
    monkeypatch.setattr(learn, "rollback", refuse)
    assert learn.main(["rollback", "--skill", "s"]) == 3
    assert capsys.readouterr().err == "learn: refused: not today\n"
    assert (home / "learning" / "published.json").exists()  # a refusal still rewrites the published file
    (home / "learning" / "published.json").unlink()

    def fail(*a):
        raise TypeError("bad thing")
    monkeypatch.setattr(learn, "rollback", fail)
    assert learn.main(["rollback", "--skill", "s"]) == 1
    assert capsys.readouterr().err == "learn: error (TypeError: bad thing)\n"
    assert not (home / "learning" / "published.json").exists()  # an error does not


def test_main_usage_error_exits_2(capsys):
    with pytest.raises(SystemExit) as e:
        learn.main(["bogus"])
    assert e.value.code == 2


def test_main_reads_sys_argv_when_not_given(home, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["learn", "publish"])
    assert learn.main() == 0
    assert capsys.readouterr().out.strip().endswith("published.json")
