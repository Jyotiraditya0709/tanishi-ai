"""F22 rule 3: direct unit tests of tanishi.arena.notes_f21_learner: kept_notes, _learn, stated_facts, mission_of."""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import typing
from types import SimpleNamespace

import pytest

import tanishi.arena.notes_f21_learner  # noqa: F401 - the module under test, by its full name
from tanishi.arena import notes_f21_learner as nl


def make_db(path, events, skills=()):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, kind TEXT, payload TEXT)")
    conn.execute("CREATE TABLE skills (id TEXT, body TEXT)")
    for eid, kind, payload in events:
        conn.execute("INSERT INTO events (id, kind, payload) VALUES (?, ?, ?)", (eid, kind, payload))
    for sid, body in skills:
        conn.execute("INSERT INTO skills VALUES (?, ?)", (sid, body))
    conn.commit()
    conn.close()


def j(**kw):
    return json.dumps(kw)


# ------------------------------------------------------------------ type hints

def test_signatures_are_real_types():
    assert typing.get_type_hints(nl.kept_notes)["return"] == list[str]
    assert "core_state_db" in typing.get_type_hints(nl.kept_notes)
    assert typing.get_type_hints(nl.judge_sets_of)["return"] == dict | None


# ------------------------------------------------------------------ kept_notes

def test_no_file_no_notes(tmp_path):
    assert nl.kept_notes(tmp_path / "nope.db") == []
    assert nl.kept_notes(tmp_path) == []  # a folder is not a database


def test_kept_in_order_of_keeping_and_revoked_removed(tmp_path):
    db = tmp_path / "c.db"
    make_db(db, [
        (5, "skill_kept", j(id="b")),
        (1, "skill_kept", j(id="a")),
        (3, "skill_kept", j(skill_id="c")),
        (4, "skill_revoked", j(id="a")),
        (6, "skill_kept", j(id="d")),
        (7, "skill_rolled_back", j(skill_id="d")),
        (8, "skill_other", j(id="z")),
        (9, "skill_kept", j(id="a")),
    ], [("a", "body a"), ("b", "body b"), ("c", "body c"), ("d", "body d"), ("z", "body z")])
    # by id: a kept(1), c kept(3), a revoked(4), b kept(5), d kept(6), d rolled back(7), a kept again(9)
    assert nl.kept_notes(db) == ["body c", "body b", "body a"]
    assert nl.kept_notes(str(db)) == ["body c", "body b", "body a"]


def test_bad_rows_are_skipped_not_fatal(tmp_path):
    db = tmp_path / "c.db"
    make_db(db, [
        (1, "skill_kept", "not json"),
        (2, "skill_kept", "[1, 2]"),
        (3, "skill_kept", ""),
        (4, "skill_kept", None),
        (5, "skill_kept", j(id=7)),
        (6, "skill_kept", j(other=1)),
        (7, "skill_kept", j(id="good")),
    ], [("good", "fine")])
    assert nl.kept_notes(db) == ["fine"]


def test_body_from_skills_table_else_payload(tmp_path):
    db = tmp_path / "c.db"
    make_db(db, [
        (1, "skill_kept", j(id="t", body="payload body")),
        (2, "skill_kept", j(id="p", body="from payload")),
        (3, "skill_kept", j(id="q", text="from text")),
        (4, "skill_kept", j(id="blank", body="   ")),
        (5, "skill_kept", j(id="num", body=5)),
        (6, "skill_kept", j(id="none", body=None)),
        (7, "skill_kept", j(id="tblank")),
        (8, "skill_kept", j(id="tnull")),
    ], [("t", "table body"), ("tblank", "  "), ("tnull", None)])
    assert nl.kept_notes(db) == ["table body", "from payload", "from text"]


def test_blank_revoked_body_still_revokes_and_keeps_text_as_is(tmp_path):
    db = tmp_path / "c.db"
    make_db(db, [(1, "skill_kept", j(id="a")), (2, "skill_revoked", j(id="a")), (3, "skill_revoked", j(id="ghost")),
                 (4, "skill_kept", j(id="b"))], [("a", " x "), ("b", " y ")])
    assert nl.kept_notes(db) == [" y "]


def test_kept_notes_never_writes(tmp_path):
    db = tmp_path / "c.db"
    make_db(db, [(1, "skill_kept", j(id="a"))], [("a", "x")])
    before = db.read_bytes()
    nl.kept_notes(db)
    assert db.read_bytes() == before and sorted(p.name for p in tmp_path.iterdir()) == ["c.db"]


# ------------------------------------------------------------------ _learn

class Run:
    def __init__(self, rc=0, out="", err=""):
        self.rc, self.out, self.err, self.calls = rc, out, err, []

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        return SimpleNamespace(returncode=self.rc, stdout=self.out, stderr=self.err)


def patch_run(monkeypatch, **kw):
    run = Run(**kw)
    monkeypatch.setattr(subprocess, "run", run)
    return run


def test_learn_runs_the_compiler_module_with_exact_options(monkeypatch):
    run = patch_run(monkeypatch, out='{"candidates": ["a"]}\n')
    env = {"K": "V"}
    assert nl._learn(env, "compile", "--mission", "m.json") == {"candidates": ["a"]}
    cmd, kw = run.calls[0]
    assert cmd == [sys.executable, "-m", "tanishi.compiler.learn", "compile", "--mission", "m.json"]
    assert kw == {"env": env, "capture_output": True, "text": True, "timeout": 3600, "check": False}


def test_learn_takes_the_last_nonblank_line(monkeypatch):
    patch_run(monkeypatch, out='{"n": 1}\n{"n": 2}\n\n  \n{"n": 3}\n\n')
    assert nl._learn({}, "compile") == {"n": 3}


def test_learn_empty_output_is_empty_answer(monkeypatch):
    patch_run(monkeypatch, out="\n \n")
    assert nl._learn({}, "compile") == {}


@pytest.mark.parametrize("rc", [1, 2, 4, -1, 255])
def test_learn_failure_exit_raises_with_the_step_name(monkeypatch, rc):
    patch_run(monkeypatch, rc=rc, out='{"x": 1}')
    with pytest.raises(RuntimeError) as e:
        nl._learn({}, "promote", "--candidate", "c")
    assert str(e.value) == f"F21 promote failed with exit {rc}"


def test_learn_refusal_prefers_stderr_and_keeps_its_last_300(monkeypatch):
    long = "".join(str(i % 10) for i in range(400))
    patch_run(monkeypatch, rc=3, err="  " + long + "  \n", out="stdout text")
    assert nl._learn({}, "compile") == {"refused": long[-300:]}


def test_learn_refusal_falls_back_to_stdout_then_a_fixed_text(monkeypatch):
    patch_run(monkeypatch, rc=3, err="  \n", out=" why not \n")
    assert nl._learn({}, "compile") == {"refused": "why not"}
    patch_run(monkeypatch, rc=3, err=None, out=None)
    assert nl._learn({}, "compile") == {"refused": "refused with no reason"}
    patch_run(monkeypatch, rc=3, err="", out="")
    assert nl._learn({}, "compile") == {"refused": "refused with no reason"}


def test_learn_refusal_with_stderr_only(monkeypatch):
    patch_run(monkeypatch, rc=3, err="only err", out="")
    assert nl._learn({}, "compile") == {"refused": "only err"}


# ------------------------------------------------------------------ stated_facts / _note_of

@pytest.mark.parametrize("text,want", [
    ("1 zorp = 7 pints", ["1 zorp = 7 pints"]),
    ("a zorp is worth 7 pints", ["1 zorp = 7 pints"]),
    ("Each ZORP holds exactly 7 pints.", ["1 ZORP = 7 pints"]),
    ("every tin contains about 2.5 cups", ["1 tin = 2.5 cups"]),
    ("7 pints per zorp", ["1 zorp = 7 pints"]),
    ("12 eggs in a dozen", ["1 dozen = 12 eggs"]),
    ("3.5 cups for each tin", ["1 tin = 3.5 cups"]),
    ("2 bolts for one nut", ["1 nut = 2 bolts"]),
    ("nothing stated here", []),
    ("", []),
    # a stop word as the unit or as the word states no fact, and must not hide a later real one
    ("1 the = 3 pints and 1 zorp = 7 pints", ["1 zorp = 7 pints"]),
    ("1 zorp = 3 the; a tin is worth 4 cups", ["1 tin = 4 cups"]),
    ("1 answer = 3 pints", []),
    ("1 zorp = 3 number", []),
    # the same fact twice is one fact
    ("a zorp is worth 7 pints. 7 pints per zorp.", ["1 zorp = 7 pints"]),
    # two facts, first pattern's first, in the order found
    ("a zorp is worth 7 pints, 4 cups per tin", ["1 zorp = 7 pints", "1 tin = 4 cups"]),
])
def test_stated_facts(text, want):
    assert nl.stated_facts(text) == want


def test_note_of_is_the_reason_when_it_already_states_the_fact():
    assert nl._note_of("1 zorp = 7 pints") == "1 zorp = 7 pints"
    assert nl._note_of("wrong") == "wrong"
    assert nl._note_of("") == ""


def test_note_of_appends_restated_facts():
    assert nl._note_of("a zorp is worth 7 pints") == "a zorp is worth 7 pints (1 zorp = 7 pints)"
    assert nl._note_of("a zorp is worth 7 pints and 4 cups per tin") == (
        "a zorp is worth 7 pints and 4 cups per tin (1 zorp = 7 pints; 1 tin = 4 cups)")
    assert nl._note_of("1 zorp = 7 pints, 4 cups per tin") == "1 zorp = 7 pints, 4 cups per tin (1 tin = 4 cups)"


# ------------------------------------------------------------------ mission_of

def record(**kw):
    r = {"task_id": "t-1", "prompt": "How many?", "reply": "ten", "family": "fam", "score": 0.0, "reason": "nope"}
    r.update(kw)
    return r


def test_mission_of_failed_run():
    m = nl.mission_of({"history": "h9"}, record())
    assert m == {
        "mission_id": "h9-t-1", "objective": "How many?", "family": "fam", "status": "failed", "brain": "ollama",
        "steps": [{"step_id": "1", "capability": "answer", "action": "How many?", "output": "ten", "verified": False,
                   "verifier_note": "nope"}]}


@pytest.mark.parametrize("score,ok", [(1.0, True), (1.5, True), (2.0, True), (0.999, False), (0.0, False), (-1.0, False)])
def test_mission_of_verified_boundary(score, ok):
    m = nl.mission_of({"history": "h"}, record(score=score, reason="ignored when verified"))
    assert m["status"] == ("completed" if ok else "failed")
    step = m["steps"][0]
    assert step["verified"] is ok
    if ok:
        assert step["verifier_note"] == ""
    else:
        assert step["verifier_note"] == "ignored when verified"


def test_mission_of_note_restates_and_handles_missing_reason():
    m = nl.mission_of({"history": "h"}, record(reason="a zorp is worth 7 pints"))
    assert m["steps"][0]["verifier_note"] == "a zorp is worth 7 pints (1 zorp = 7 pints)"
    assert nl.mission_of({"history": "h"}, record(reason=None))["steps"][0]["verifier_note"] == ""
    r = record()
    del r["reason"]
    assert nl.mission_of({"history": "h"}, r)["steps"][0]["verifier_note"] == ""
    assert nl.mission_of({"history": "h"}, record(reason=12))["steps"][0]["verifier_note"] == "12"
