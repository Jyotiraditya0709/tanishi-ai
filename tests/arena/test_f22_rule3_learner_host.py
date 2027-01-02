"""F22 rule 3: direct unit tests of tanishi.arena.notes_learner_host (run in-process; stdin and stdout are faked)."""
# ruff: noqa: RUF059
from __future__ import annotations

import io
import json
import os
import runpy
import sys
import textwrap

import pytest

import tanishi.arena.notes_learner_host  # noqa: F401 - the module under test, by its full name
from tanishi.arena import notes_learner_host as nh

MARK = "F22-LEARNER "

LEARNER = textwrap.dedent('''
    import json, os
    def learn_step(context, record, notes):
        with open(os.path.join(os.getcwd(), "seen.json"), "w") as f:
            json.dump({"cwd": os.getcwd(), "context": context, "record": record, "notes": notes}, f)
        return notes + ["learned"]
''')


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A scratch folder on sys.path holding learner modules; sys.path, cwd and sys.modules restored afterwards."""
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "modules", dict(sys.modules))
    monkeypatch.chdir(tmp_path)
    mods = tmp_path / "mods"
    mods.mkdir()
    return mods


def feed(monkeypatch, job):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(job)))


def job_for(box, tmp_path, module="f22_host_learner", make=True, **over):
    work = tmp_path / "work"
    if make and not over.get("check"):
        work.mkdir(exist_ok=True)  # the harness makes the work folder; the host only fills it
    job = {"sys_path": [str(box)], "module": module, "files": {}, "context": {"workdir": str(work)},
           "record": {"r": 1}, "notes": ["n0"]}
    job.update(over)
    return job, work


def test_check_mode_reports_ok_and_does_nothing_else(box, tmp_path, monkeypatch, capsys):
    (box / "f22_host_learner.py").write_text(LEARNER)
    before = list(sys.path)
    cwd = os.getcwd()
    job, work = job_for(box, tmp_path, check=True, files={"x.txt": "no"})
    job["sys_path"] = [str(box), 5, None, str(tmp_path)]
    feed(monkeypatch, job)
    assert nh.main() == 0
    assert capsys.readouterr().out == "\n" + MARK + '{"ok": true}' + "\n"
    assert sys.path == [str(box), str(tmp_path)] + before  # only strings, in order, ahead of the old path
    assert os.getcwd() == cwd and not work.exists()  # nothing staged, no chdir


def test_check_mode_refuses_a_module_without_learn_step(box, tmp_path, monkeypatch, capsys):
    (box / "f22_host_nolearn.py").write_text("x = 1\n")
    job, _ = job_for(box, tmp_path, module="f22_host_nolearn", check=True)
    feed(monkeypatch, job)
    with pytest.raises(TypeError, match="no learn_step"):
        nh.main()
    assert capsys.readouterr().out == ""


def test_check_mode_refuses_a_non_callable_learn_step(box, tmp_path, monkeypatch):
    (box / "f22_host_noncall.py").write_text("learn_step = 3\n")
    job, _ = job_for(box, tmp_path, module="f22_host_noncall", check=True)
    feed(monkeypatch, job)
    with pytest.raises(TypeError):
        nh.main()


def test_false_check_flag_runs_the_learner(box, tmp_path, monkeypatch, capsys):
    (box / "f22_host_learner.py").write_text(LEARNER)
    job, work = job_for(box, tmp_path, check=False)
    feed(monkeypatch, job)
    assert nh.main() == 0
    assert capsys.readouterr().out == "\n" + MARK + json.dumps({"notes": ["n0", "learned"]}) + "\n"


def test_work_mode_stages_files_and_runs_learner(box, tmp_path, monkeypatch, capsys):
    (box / "f22_host_learner.py").write_text(LEARNER)
    job, work = job_for(box, tmp_path)
    job["files"] = {"a/b/one.txt": "uno \u00e9", "a/b/two.txt": "dos", "top.txt": "t"}  # two files in one folder
    job["context"].update({"baseline": "@base/cfg.json", "other": "@keep"})
    job["context"]["judge_sets"] = {"famA": {"fresh": "@judge/f.yaml", "plain": "literal", "none": None}, "famB": {}}
    feed(monkeypatch, job)
    assert nh.main() == 0
    out = capsys.readouterr().out
    assert out == "\n" + MARK + json.dumps({"notes": ["n0", "learned"]}) + "\n"
    assert (work / "a" / "b" / "one.txt").read_text(encoding="utf-8") == "uno \u00e9"
    assert (work / "a" / "b" / "two.txt").read_text() == "dos"
    assert (work / "top.txt").read_text() == "t"
    seen = json.loads((work / "seen.json").read_text())
    assert os.path.realpath(seen["cwd"]) == os.path.realpath(work)
    ctx = seen["context"]
    assert ctx["baseline"] == os.path.join(str(work), "base/cfg.json")
    assert ctx["other"] == "@keep"  # only `baseline` and judge sets are resolved
    assert ctx["judge_sets"] == {"famA": {"fresh": os.path.join(str(work), "judge/f.yaml"), "plain": "literal",
                                          "none": None}, "famB": {}}
    assert ctx["workdir"] == str(work)
    assert seen["record"] == {"r": 1} and seen["notes"] == ["n0"]


def test_missing_baseline_and_judge_sets_stay_empty(box, tmp_path, monkeypatch):
    (box / "f22_host_learner.py").write_text(LEARNER)
    job, work = job_for(box, tmp_path)
    feed(monkeypatch, job)
    assert nh.main() == 0
    ctx = json.loads((work / "seen.json").read_text())["context"]
    assert ctx["baseline"] is None and ctx["judge_sets"] == {}


def test_non_at_baseline_is_kept_and_a_bare_at_is_the_workdir(box, tmp_path, monkeypatch):
    (box / "f22_host_learner.py").write_text(LEARNER)
    job, work = job_for(box, tmp_path)
    job["context"]["baseline"] = "/abs/path.json"
    job["context"]["judge_sets"] = {"f": {"k": "@"}}
    feed(monkeypatch, job)
    nh.main()
    ctx = json.loads((work / "seen.json").read_text())["context"]
    assert ctx["baseline"] == "/abs/path.json"
    assert ctx["judge_sets"] == {"f": {"k": str(work) + "/"}}


def test_non_string_baseline_is_not_touched(box, tmp_path, monkeypatch):
    (box / "f22_host_learner.py").write_text(LEARNER)
    job, work = job_for(box, tmp_path)
    job["context"]["baseline"] = ["@x"]
    feed(monkeypatch, job)
    nh.main()
    assert json.loads((work / "seen.json").read_text())["context"]["baseline"] == ["@x"]


@pytest.mark.parametrize("bad", ["notes", ("a", "b"), ["a", 1], [None], {"a": "b"}, 7, None])
def test_learner_must_return_a_list_of_strings(box, tmp_path, monkeypatch, capsys, bad):
    (box / "f22_host_bad.py").write_text(f"def learn_step(c, r, n):\n    return {bad!r}\n")
    job, _ = job_for(box, tmp_path, module="f22_host_bad")
    feed(monkeypatch, job)
    with pytest.raises(TypeError, match="list of strings"):
        nh.main()
    assert capsys.readouterr().out == ""


def test_empty_list_of_notes_is_fine(box, tmp_path, monkeypatch, capsys):
    (box / "f22_host_empty.py").write_text("def learn_step(c, r, n):\n    return []\n")
    job, _ = job_for(box, tmp_path, module="f22_host_empty")
    feed(monkeypatch, job)
    assert nh.main() == 0
    assert capsys.readouterr().out == "\n" + MARK + '{"notes": []}' + "\n"


def test_run_as_a_script_exits_with_main_status(box, tmp_path, monkeypatch, capsys):
    (box / "f22_host_learner.py").write_text(LEARNER)
    job, _ = job_for(box, tmp_path, check=True)
    feed(monkeypatch, job)
    with pytest.raises(SystemExit) as e:
        runpy.run_path(nh.__file__, run_name="__main__")
    assert e.value.code == 0
    assert capsys.readouterr().out == "\n" + MARK + '{"ok": true}' + "\n"


def test_imported_as_a_module_runs_nothing(box, tmp_path, monkeypatch, capsys):
    feed(monkeypatch, {"would": "fail"})
    ns = runpy.run_path(nh.__file__, run_name="f22_host_not_main")
    assert ns["MARK"] == MARK and callable(ns["main"])
    assert capsys.readouterr().out == ""
