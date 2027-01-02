"""F22 rule 3: direct unit tests of tanishi.arena.notes_f21_learner: judge sets, promote_reported, learn_step.
F21's command line (`_learn`) and the Core State reader (`kept_notes`) are faked; no process is started."""
# ruff: noqa: RUF059
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

import tanishi.arena.notes_f21_learner  # noqa: F401 - the module under test, by its full name
from tanishi.arena import notes_f21_learner as nl

REPO = str(Path(nl.__file__).resolve().parents[2])


def task_file(folder: Path, name: str, family: str):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.yaml").write_text(
        f"id: {name}\nfamily: {family}\ntier: heldout\nprompt: 'q'\nverifier: m.check\ntimeout_s: 5\ntags: [t]\n")


def sets_in(root: Path, label: str, held: str | None, fresh: str | None):
    h, f = root / label / "heldout", root / label / "fresh"
    h.mkdir(parents=True, exist_ok=True)
    f.mkdir(parents=True, exist_ok=True)
    if held:
        task_file(h, "h1", held)
    if fresh:
        task_file(f, "f1", fresh)
    return {"heldout": str(h), "fresh": str(f)}


# ------------------------------------------------------------------ judge_sets_of

def test_judge_set_is_found_by_the_family_in_its_task_files_not_its_label(tmp_path):
    a = sets_in(tmp_path, "units", "pilot-h0-units", "pilot-h0-units")
    b = sets_in(tmp_path, "other", "pilot-h0-other", "pilot-h0-other")
    ctx = {"judge_sets": {"units": a, "other": b}}
    assert nl.judge_sets_of(ctx, "pilot-h0-other") == b
    assert nl.judge_sets_of(ctx, "pilot-h0-units") == a
    assert nl.judge_sets_of(ctx, "units") is None  # the folder label is never the key
    assert nl.judge_sets_of(ctx, "nothing") is None


def test_family_in_either_judge_folder_is_enough(tmp_path):
    only_held = sets_in(tmp_path, "x", "fam-a", None)
    only_fresh = sets_in(tmp_path, "y", None, "fam-b")
    ctx = {"judge_sets": {"x": only_held, "y": only_fresh}}
    assert nl.judge_sets_of(ctx, "fam-a") == only_held
    assert nl.judge_sets_of(ctx, "fam-b") == only_fresh


def test_no_judge_sets_means_none():
    assert nl.judge_sets_of({}, "f") is None
    assert nl.judge_sets_of({"judge_sets": None}, "f") is None
    assert nl.judge_sets_of({"judge_sets": {}}, "f") is None


def test_unloadable_task_files_name_no_family(tmp_path):
    s = sets_in(tmp_path, "u", "fam", None)
    (Path(s["heldout"]) / "broken.yaml").write_text("id: [unclosed\n")
    (Path(s["heldout"]) / "notes.txt").write_text("family: other\n")
    assert nl._families_in(s["heldout"]) == {"fam"}
    assert nl._families_in(str(tmp_path / "missing-folder")) == set()


# ------------------------------------------------------------------ _record

def test_record_appends_one_line_per_call_and_caps_the_error(tmp_path):
    nl._record(tmp_path, {"run_key": "k1"}, "promote", "e" * 400)
    nl._record(tmp_path, {}, "compile", "short")
    lines = (tmp_path / "failures.jsonl").read_text().split("\n")
    assert lines[-1] == "" and len(lines) == 3
    assert json.loads(lines[0]) == {"run_key": "k1", "step": "promote", "error": "e" * 300}
    assert json.loads(lines[1]) == {"run_key": None, "step": "compile", "error": "short"}


# ------------------------------------------------------------------ promote_reported

class Learn:
    def __init__(self, answers=None):
        self.answers, self.calls = list(answers or []), []

    def __call__(self, env, *args):
        self.calls.append((env, args))
        a = self.answers.pop(0) if self.answers else {}
        if isinstance(a, Exception):
            raise a
        return a


def fail_rows(work: Path):
    f = work / "failures.jsonl"
    return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []


@pytest.fixture
def world(tmp_path, monkeypatch):
    home = tmp_path / "home"
    work = home / "work"
    work.mkdir(parents=True)
    kept = []
    monkeypatch.setattr(nl, "kept_notes", lambda db: kept.append(db) or ["kept!"])
    s = sets_in(tmp_path / "judge", "units", "fam", "fam")
    ctx = {"workdir": str(work), "judge_sets": {"units": s}}
    return home, work, ctx, s, kept


def test_promote_reported_promotes_each_candidate_in_the_history_home(world, monkeypatch):
    home, work, ctx, s, kept = world
    (work / "candidates.json").write_text(json.dumps({"candidates": ["c1", 2], "family": "fam"}))
    learn = Learn([{}, {}])
    monkeypatch.setattr(nl, "_learn", learn)
    assert nl.promote_reported(ctx, {"family": "fam", "run_key": "r"}) == ["kept!"]
    assert kept == [home / "core_state.db"]
    assert [a for _, a in learn.calls] == [
        ("promote", "--candidate", "c1", "--heldout", s["heldout"], "--fresh", s["fresh"]),
        ("promote", "--candidate", "2", "--heldout", s["heldout"], "--fresh", s["fresh"])]
    env = learn.calls[0][0]
    assert env["TANISHI_HOME"] == str(home) and env["TANISHI_CORE_STATE_DB"] == str(home / "core_state.db")
    assert env["PYTHONPATH"] == REPO  # no learner_packages folder: only the repo
    assert all(k in env for k in os.environ)
    assert not (work / "candidates.json").exists()  # the report is consumed
    assert fail_rows(work) == []


def test_promote_reported_puts_learner_packages_first(world, monkeypatch):
    home, work, ctx, s, kept = world
    (home / "learner_packages").mkdir()
    learn = Learn()
    monkeypatch.setattr(nl, "_learn", learn)
    (work / "candidates.json").write_text(json.dumps({"candidates": ["c"]}))
    nl.promote_reported(ctx, {"family": "fam", "run_key": "r"})
    assert learn.calls[0][0]["PYTHONPATH"] == os.pathsep.join([str(home / "learner_packages"), REPO])


def test_promote_reported_a_packages_file_is_not_a_folder(world, monkeypatch):
    home, work, ctx, s, kept = world
    (home / "learner_packages").write_text("x")
    learn = Learn()
    monkeypatch.setattr(nl, "_learn", learn)
    (work / "candidates.json").write_text(json.dumps({"candidates": ["c"]}))
    nl.promote_reported(ctx, {"family": "fam", "run_key": "r"})
    assert learn.calls[0][0]["PYTHONPATH"] == REPO


@pytest.mark.parametrize("content", [None, "not json", "{", ""])
def test_promote_reported_with_no_usable_report_promotes_nothing(world, monkeypatch, content):
    home, work, ctx, s, kept = world
    if content is not None:
        (work / "candidates.json").write_text(content)
    learn = Learn()
    monkeypatch.setattr(nl, "_learn", learn)
    assert nl.promote_reported(ctx, {"family": "fam", "run_key": "r"}) == ["kept!"]
    assert learn.calls == [] and fail_rows(work) == []


def test_promote_reported_missing_report_key_is_no_candidates(world, monkeypatch):
    home, work, ctx, s, kept = world
    (work / "candidates.json").write_text("{}")
    learn = Learn()
    monkeypatch.setattr(nl, "_learn", learn)
    nl.promote_reported(ctx, {"family": "fam", "run_key": "r"})
    assert learn.calls == [] and fail_rows(work) == []


def test_promote_reported_without_judge_sets_records_it_and_promotes_nothing(world, monkeypatch):
    home, work, ctx, s, kept = world
    (work / "candidates.json").write_text(json.dumps({"candidates": ["c1"]}))
    learn = Learn()
    monkeypatch.setattr(nl, "_learn", learn)
    nl.promote_reported(ctx, {"family": "unknown-fam", "run_key": "rk"})
    assert learn.calls == []
    assert fail_rows(work) == [{"run_key": "rk", "step": "promote",
                                "error": "no judge sets for family 'unknown-fam': candidates not judged"}]


def test_promote_reported_no_candidates_and_no_sets_is_quiet(world, monkeypatch):
    home, work, ctx, s, kept = world
    monkeypatch.setattr(nl, "_learn", Learn())
    nl.promote_reported(ctx, {"family": "unknown-fam", "run_key": "rk"})
    assert fail_rows(work) == []


def test_promote_reported_records_a_refusal_and_a_crash_and_goes_on(world, monkeypatch):
    home, work, ctx, s, kept = world
    (work / "candidates.json").write_text(json.dumps({"candidates": ["a", "b", "c", "d"]}))
    learn = Learn([{"refused": "not better"}, RuntimeError("boom " + "z" * 400), {"refused": ""}, {"other": 1}])
    monkeypatch.setattr(nl, "_learn", learn)
    nl.promote_reported(ctx, {"family": "fam", "run_key": "rk"})
    assert len(learn.calls) == 4
    assert fail_rows(work) == [
        {"run_key": "rk", "step": "promote", "error": "refused: not better"},
        {"run_key": "rk", "step": "promote", "error": ("boom " + "z" * 400)[:300]}]


# ------------------------------------------------------------------ learn_step

RECORD = {"run_key": "rk7", "task_id": "t", "prompt": "Wie viele \u00e9?", "reply": "r", "family": "fam", "score": 0.0,
          "reason": "bad"}


@pytest.fixture
def step(tmp_path, monkeypatch):
    home = tmp_path / "a" / "b" / "home"  # parents do not exist yet
    work = home / "work"
    kept = []
    monkeypatch.setattr(nl, "kept_notes", lambda db: kept.append(db) or ["n1"])
    s = sets_in(tmp_path / "judge", "units", "fam", "fam")
    ctx = {"workdir": str(work), "history": "h1", "baseline": tmp_path / "base.json", "judge_sets": {"units": s}}
    return home, work, ctx, s, kept


def test_learn_step_writes_the_mission_compiles_and_promotes(step, monkeypatch):
    home, work, ctx, s, kept = step
    learn = Learn([{"candidates": ["c1", "c2"]}, {}, {}])
    monkeypatch.setattr(nl, "_learn", learn)
    assert nl.learn_step(ctx, RECORD, []) == ["n1"]
    assert kept == [home / "core_state.db"]
    mission_path = work / "mission-rk7.json"
    text = mission_path.read_text(encoding="utf-8")
    assert "Wie viele \u00e9?" in text and "\\u00e9" not in text  # not escaped
    assert json.loads(text) == nl.mission_of(ctx, RECORD)
    assert [a for _, a in learn.calls] == [
        ("compile", "--mission", str(mission_path), "--baseline", str(ctx["baseline"])),
        ("promote", "--candidate", "c1", "--heldout", s["heldout"], "--fresh", s["fresh"]),
        ("promote", "--candidate", "c2", "--heldout", s["heldout"], "--fresh", s["fresh"])]
    env = learn.calls[0][0]
    assert env["TANISHI_HOME"] == str(home) and env["TANISHI_CORE_STATE_DB"] == str(home / "core_state.db")
    assert all(k in env for k in os.environ)
    assert not (work / "failures.jsonl").exists()


def test_learn_step_records_failures_and_goes_on(step, monkeypatch):
    home, work, ctx, s, kept = step
    learn = Learn([RuntimeError("compile died " + "y" * 400)])
    monkeypatch.setattr(nl, "_learn", learn)
    assert nl.learn_step(ctx, RECORD, []) == ["n1"]
    assert [a[0] for _, a in learn.calls] == ["compile"]  # nothing compiled, nothing to promote
    assert fail_rows(work) == [{"run_key": "rk7", "step": "compile", "error": ("compile died " + "y" * 400)[:300]}]


def test_learn_step_compile_refusal_is_recorded(step, monkeypatch):
    home, work, ctx, s, kept = step
    monkeypatch.setattr(nl, "_learn", Learn([{"refused": "because"}]))
    nl.learn_step(ctx, RECORD, [])
    assert fail_rows(work) == [{"run_key": "rk7", "step": "compile", "error": "refused: because"}]


def test_learn_step_promote_refusal_and_crash_are_recorded_separately(step, monkeypatch):
    home, work, ctx, s, kept = step
    learn = Learn([{"candidates": ["c1", "c2", "c3"]}, {"refused": "nope"}, ValueError("bad " + "q" * 400), {}])
    monkeypatch.setattr(nl, "_learn", learn)
    nl.learn_step(ctx, RECORD, [])
    assert len(learn.calls) == 4
    assert fail_rows(work) == [
        {"run_key": "rk7", "step": "promote", "error": "refused: nope"},
        {"run_key": "rk7", "step": "promote", "error": ("bad " + "q" * 400)[:300]}]


def test_learn_step_without_judge_sets_compiles_but_promotes_nothing(step, monkeypatch):
    home, work, ctx, s, kept = step
    learn = Learn([{"candidates": ["c1"]}])
    monkeypatch.setattr(nl, "_learn", learn)
    rec = dict(RECORD, family="some-other-family")
    assert nl.learn_step(ctx, rec, []) == ["n1"]
    assert [a[0] for _, a in learn.calls] == ["compile"]


def test_learn_step_with_no_candidates_key(step, monkeypatch):
    home, work, ctx, s, kept = step
    learn = Learn([{}])
    monkeypatch.setattr(nl, "_learn", learn)
    nl.learn_step(ctx, RECORD, [])
    assert len(learn.calls) == 1 and not (work / "failures.jsonl").exists()
