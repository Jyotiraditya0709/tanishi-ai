"""Rule-3 tests for tanishi.compiler.learn: compile_mission, the Core State mission reader, after_mission, baselines."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from tanishi.compiler import learn
from tanishi.core_state import l3
from tests.compiler.f21_rule3_kit import events_of, make_home, mission, write_baseline


@pytest.fixture
def home(tmp_path, monkeypatch):
    return make_home(tmp_path, monkeypatch)



def skills():
    conn = learn._db()
    try:
        return learn._all_skills(conn)
    finally:
        conn.close()


def test_compile_records_one_candidate(home, tmp_path):
    base = write_baseline(tmp_path / "b.json", name="b", system="Answer.", options={"temperature": 0})
    base_bytes = base.read_bytes()
    assert learn.compile_mission(mission(), base) == [skills()[0].id]
    (s,) = skills()
    assert (s.name, s.version, s.kind, s.state, s.parent_id) == (
        "pints:furlong", 1, l3.SkillKind.LESSON, l3.SkillState.CANDIDATE, None)
    assert s.body == "1 furlong = 7 pints"
    assert s.scope == {"task_families": ["pints"], "families": ["pints"]}
    jc = s.provenance["judge_config"]
    base_sha = learn._sha(base_bytes)
    cand = Path(jc["path"])
    assert cand == home / "learning" / "candidates" / f"{s.id}.json"
    assert jc == {"path": str(cand), "sha256": learn._sha(cand.read_bytes()), "baseline_sha": base_sha}
    assert s.provenance == {"mission_ids": ["m1"], "experience_event_ids": [], "compiler_pass": "mission_lessons",
                            "compiler_version": "f21-1", "steps": ["s1"], "judge_config": jc}
    want = {"name": "b+lesson", "model": "stub:1", "system": "Answer.\n\n1 furlong = 7 pints",
            "options": {"temperature": 0}}
    assert cand.read_bytes() == (json.dumps(want, sort_keys=True, ensure_ascii=False, indent=1) + "\n").encode()
    assert (home / "learning" / "baselines" / f"{base_sha}.json").read_bytes() == base_bytes
    (ev,) = events_of("skill_candidate")
    assert ev.actor == "l3.f21" and ev.payload["id"] == s.id and ev.payload["state"] == "candidate"
    assert s.created_at == s.updated_at and s.kept_at is None and s.revoked_at is None


def test_compile_unnamed_baseline_and_empty_system(home, tmp_path):
    base = write_baseline(tmp_path / "b.json", name="", system="")
    (sid,) = learn.compile_mission(mission(note="1 mile = 8 furlongs"), base)
    cfg = json.loads(Path(skills()[0].provenance["judge_config"]["path"]).read_text())
    assert cfg["name"] == "lesson" and cfg["system"] == "1 mile = 8 furlongs" and cfg["options"] == {}
    assert skills()[0].name == "pints:mile" and skills()[0].id == sid


def test_compile_same_mission_same_lesson_is_the_same_candidate(home, tmp_path):
    base = write_baseline(tmp_path / "b.json")
    (first,) = learn.compile_mission(mission(), base)
    assert learn.compile_mission(mission(), base) == [first]
    assert len(skills()) == 1 and len(events_of("skill_candidate")) == 1
    # the same mission id with a changed lesson is a new candidate, not the old one
    (other,) = learn.compile_mission(mission(note="1 furlong = 9 pints"), base)
    assert other != first and len(skills()) == 2


def test_compile_versions_chain_by_name(home, tmp_path):
    base = write_baseline(tmp_path / "b.json")
    (a,) = learn.compile_mission(mission("m1", note="1 furlong = 7 pints"), base)
    (b,) = learn.compile_mission(mission("m2", note="1 furlong = 8 pints"), base)
    (c,) = learn.compile_mission(mission("m3", note="1 furlong = 9 pints"), base)
    (d,) = learn.compile_mission(mission("m4", family="quarts", note="1 furlong = 9 pints"), base)
    by_id = {s.id: s for s in skills()}
    assert (by_id[a].version, by_id[a].parent_id) == (1, None)
    assert (by_id[b].version, by_id[b].parent_id) == (2, a)
    assert (by_id[c].version, by_id[c].parent_id) == (3, b)  # the newest version is the parent
    assert (by_id[d].name, by_id[d].version, by_id[d].parent_id) == ("quarts:furlong", 1, None)


def test_compile_same_lesson_from_another_mission_is_a_new_version(home, tmp_path):
    base = write_baseline(tmp_path / "b.json")
    (a,) = learn.compile_mission(mission("m1"), base)
    (b,) = learn.compile_mission(mission("m2"), base)
    assert a != b
    assert {s.id: s.provenance["mission_ids"] for s in skills()} == {a: ["m1"], b: ["m2"]}


def test_compile_names_by_first_fact_and_lists_steps(home, tmp_path):
    base = write_baseline(tmp_path / "b.json")
    steps = [{"step_id": 1, "verified": False, "verifier_note": "no facts"},
             {"step_id": 2, "verified": False, "verifier_note": "1 rod = 3 feet"},
             {"step_id": "x", "verified": False, "verifier_note": "1 rod = 3 feet and 1 foot = 12 inches"}]
    learn.compile_mission(mission(steps=steps), base)
    (s,) = skills()
    assert s.name == "pints:rod" and s.body == "1 rod = 3 feet\n1 foot = 12 inches"
    assert s.provenance["steps"] == ["2", "x"]


def test_compile_nothing_learned_skips_with_an_event(home, tmp_path):
    base = write_baseline(tmp_path / "b.json")
    assert learn.compile_mission(mission(note="no fact here"), base) == []
    assert skills() == [] and events_of("skill_candidate") == []
    (ev,) = events_of("skill_compile_skipped")
    assert ev.actor == "l3.f21"
    assert ev.payload == {"mission_id": "m1",
                          "reason": "no failed step carried a verifier note, so nothing was learned"}


def test_compile_refuses_a_bad_mission_before_touching_state(home, tmp_path):
    base = write_baseline(tmp_path / "b.json")
    with pytest.raises(ValueError):
        learn.compile_mission({"mission_id": "m"}, base)
    assert not (home / "learning").exists()


def test_compile_closes_its_connection(home, tmp_path, monkeypatch):
    opened = []
    real = learn._db

    def spy():
        conn = real()
        opened.append(conn)
        return conn
    monkeypatch.setattr(learn, "_db", spy)
    learn.compile_mission(mission(), write_baseline(tmp_path / "b.json"))
    learn.compile_mission(mission(note="nothing"), write_baseline(tmp_path / "b.json"))
    assert len(opened) == 2
    for conn in opened:
        with pytest.raises(Exception, match="closed"):
            conn.execute("select 1")


def _put_mission(conn, mid="mx", state=l3.MissionState.SUCCEEDED, steps=()):
    now = l3.now_iso()
    with conn:
        l3.insert(conn, l3.Mission(id=mid, objective="convert pints", owner=l3.Owner.TANISHI,
                                   origin=l3.MissionOrigin.TEST, created_at=now, updated_at=now, state=state))
        for seq, (capability, inp, out, verification, brain) in enumerate(steps, 1):
            l3.insert(conn, l3.MissionStep(mission_id=mid, seq=seq, capability=capability, input=inp, output=out,
                                           verification=verification, idem_key=f"k{mid}{seq}", created_at=now,
                                           updated_at=now, brain=brain))


def test_mission_from_core_state(home):
    conn = learn._db()
    big = {"family": "pints", "pad": "x" * 600}
    _put_mission(conn, "mx", steps=[
        ("cap.a", {"b": 2, "a": 1}, {"z": 0}, l3.Verification(ok=False, checked="wrong answer",
                                                                evidence={"hint": "1 furlong = 7 pints"}), None),
        ("cap.b", big, "y" * 700, l3.Verification(ok=True, checked="", evidence={}), "ollama:m:1"),
        ("cap.c", "plain", None, None, "ollama:other:2"),
    ])
    conn.close()
    m = learn._mission_from_core_state("mx")
    assert m["mission_id"] == "mx" and m["objective"] == "convert pints"
    assert m["family"] == "pints" and m["status"] == "completed" and m["brain"] == "ollama:m:1"
    first, second, third = m["steps"]
    assert first["capability"] == "cap.a" and first["action"] == '{"a": 1, "b": 2}' and first["output"] == '{"z": 0}'
    assert first["verified"] is False
    assert first["verifier_note"] == 'wrong answer {"hint": "1 furlong = 7 pints"}'
    assert second["verified"] is True and second["verifier_note"] == "{}"
    assert len(second["action"]) == 500 and len(second["output"]) == 500
    assert third["verified"] is False and third["verifier_note"] == "" and third["action"] == '"plain"'
    assert third["output"] == "null"
    assert [s["step_id"] for s in m["steps"]] == sorted((s["step_id"] for s in m["steps"]), key=int)
    assert all(isinstance(s["step_id"], str) for s in m["steps"])
    assert learn._lesson(m)[0] == "1 furlong = 7 pints"


def test_mission_from_core_state_defaults_and_failure(home):
    conn = learn._db()
    _put_mission(conn, "my", state=l3.MissionState.FAILED, steps=[("c", {"family": 3}, None, None, None)])
    _put_mission(conn, "mz", state=l3.MissionState.RUNNING)
    conn.close()
    m = learn._mission_from_core_state("my")
    assert m["family"] == "general" and m["status"] == "failed" and m["brain"] == ""
    z = learn._mission_from_core_state("mz")
    assert z["status"] == "failed" and z["steps"] == [] and z["family"] == "general"
    with pytest.raises(ValueError, match="no mission 'nope' in the Core State"):
        learn._mission_from_core_state("nope")


def test_mission_from_core_state_orders_by_seq_and_first_brain(home):
    conn = learn._db()
    _put_mission(conn, "mo", steps=[("c1", {"family": "one"}, 1, None, "ollama:a:1"),
                                    ("c2", {"family": "two"}, 2, None, "ollama:b:2")])
    conn.close()
    m = learn._mission_from_core_state("mo")
    assert [s["capability"] for s in m["steps"]] == ["c1", "c2"]
    assert m["family"] == "two" and m["brain"] == "ollama:a:1"  # the last family wins, the first brain stays


def test_mission_from_core_state_closes_connection(home, monkeypatch):
    opened = []
    real = learn._db
    monkeypatch.setattr(learn, "_db", lambda: opened.append(real()) or opened[-1])
    with pytest.raises(ValueError):
        learn._mission_from_core_state("nope")
    with pytest.raises(Exception, match="closed"):
        opened[0].execute("select 1")


def test_default_baseline(home, monkeypatch):
    path = learn._default_baseline()
    assert path == home / "learning" / "baseline.json"
    assert json.loads(path.read_text()) == {"name": "baseline", "model": "gemma3:4b", "system": "", "options": {}}
    assert path.read_text() == json.dumps(
        {"model": "gemma3:4b", "name": "baseline", "options": {}, "system": ""}) + "\n"
    path.write_text(json.dumps({"name": "mine", "model": "m:1", "system": "", "options": {}}))
    monkeypatch.setenv("TANISHI_LEARN_MODEL", "other:2")
    assert json.loads(learn._default_baseline().read_text())["name"] == "mine"  # never rewritten
    path.unlink()
    assert json.loads(learn._default_baseline().read_text())["model"] == "other:2"


def test_after_mission_compiles_from_core_state_and_publishes(home, tmp_path):
    conn = learn._db()
    _put_mission(conn, "ma", state=l3.MissionState.FAILED, steps=[
        ("c", {"family": "pints"}, None, l3.Verification(ok=False, checked="1 furlong = 7 pints"), None)])
    conn.close()
    ids = learn.after_mission("ma")
    assert ids == [skills()[0].id] and skills()[0].name == "pints:furlong"
    assert skills()[0].provenance["mission_ids"] == ["ma"]
    assert json.loads((home / "learning" / "baseline.json").read_text())["model"] == "gemma3:4b"
    pub = json.loads((home / "learning" / "published.json").read_text())
    assert pub["counts"]["skills"] == 1 and pub["skills"][0]["id"] == ids[0]


def test_after_mission_uses_the_given_baseline(home, tmp_path):
    conn = learn._db()
    _put_mission(conn, "mb", steps=[
        ("c", {"family": "pints"}, None, l3.Verification(ok=False, checked="1 furlong = 7 pints"), None)])
    conn.close()
    base = write_baseline(tmp_path / "given.json", name="given")
    for given in (str(base), base):
        assert len(learn.after_mission("mb", given)) == 1
    assert not (home / "learning" / "baseline.json").exists()
    cfg = json.loads(Path(skills()[0].provenance["judge_config"]["path"]).read_text())
    assert cfg["name"] == "given+lesson"


def test_after_mission_nothing_learned_still_publishes(home):
    conn = learn._db()
    _put_mission(conn, "mn", steps=[("c", {"family": "pints"}, None, l3.Verification(ok=True, checked="fine"), None)])
    conn.close()
    assert learn.after_mission("mn") == []
    assert len(events_of("skill_compile_skipped")) == 1
    assert json.loads((home / "learning" / "published.json").read_text())["counts"]["skills"] == 0
