"""F22: the real default learner (F21's compiler, run by HostedLearner) must learn from practice feedback.

A pilot on the real model froze empty notes in every learned history although the grader's feedback stated the rule.
These tests run `tanishi.arena.notes_trial run` WITHOUT `--learner` against a fake Ollama that follows a made-up
rule (1 zarb = 3 pints) only when the system text states it. The grader's feedback states that rule.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from tests.arena.test_notes_trial import Model, _args, build_world, run_cli

NEEDS_SANDBOX = pytest.mark.skipif(shutil.which("sandbox-exec") is None, reason="the Arena needs sandbox-exec")

FEEDBACK_GRADER = '''
import re

def check(task, output):
    want = 3 * int(task.id.rsplit("-", 1)[-1])
    nums = re.findall(r"-?\\d+", output or "")
    if nums and int(nums[-1]) == want:
        return (1.0, "ok")
    return (0.0, "wrong number: 1 zarb = 3 pints")
'''


def add_judge_sets(root: Path, phase: str, slots: int, folder: str = "units", n: int = 6) -> None:
    for s in range(slots):
        for kind, off in (("heldout", 100), ("fresh", 200)):
            d = root / phase / f"h{s}" / "judge" / folder / kind
            d.mkdir(parents=True)
            for i in range(n):
                k = off + s * 20 + i + 1
                tid = f"{phase}-{s}-{kind[0]}{i}-{k}"
                (d / f"{tid}.yaml").write_text(
                    f"id: {tid}\nfamily: {phase}-h{s}-units\ntier: heldout\nprompt: 'How many pints in {{{k}}} zarb?'\n"
                    f"verifier: f22g.graders.check\ntimeout_s: 30\ntags: [test]\n")


def world(tmp_path: Path, folder: str = "units", grader: str = FEEDBACK_GRADER):
    root = tmp_path / "root"
    prereg = build_world(root, pilot=2, full=2, n=3)
    (root / "f22g" / "graders.py").write_text(grader)
    for f in (root / "pilot").glob("h*/*/*.yaml"):  # a family is named like <phase>-h<slot>-<unit>, its folder <unit>
        f.write_text(f.read_text().replace("family: units", f"family: pilot-{f.parents[1].name}-units"))
    add_judge_sets(root, "pilot", 2, folder)
    data = json.loads(prereg.read_text())
    data["learner_packages"] = ["f22g"]
    from tanishi.arena.notes_trial import tree_sha256
    data["tree_sha256"] = tree_sha256(root)
    prereg.write_text(json.dumps(data))
    return root, prereg


@NEEDS_SANDBOX
def test_default_learner_freezes_notes_that_change_the_learned_prompt(tmp_path):
    model = Model("helps")
    try:
        root, prereg = world(tmp_path)
        out = tmp_path / "out"
        p = run_cli(tmp_path, model.port, *_args("run", prereg, root, out, "pilot"), extra_path=[root])
        assert p.returncode == 0, p.stdout[-800:] + p.stderr[-1500:]
        notes = [json.loads(ln) for ln in (out / "pilot" / "notes.jsonl").read_text().splitlines()]
        learned = [n for n in notes if n["arm"] == "learned"]
        assert learned and all(n["notes"] for n in learned), learned
        assert "1 zarb = 3 pints" in learned[0]["notes_text"]
        runs = [json.loads(ln) for ln in (out / "pilot" / "runs.jsonl").read_text().splitlines()]
        hidden = [r for r in runs if r["stage"] == "hidden"]
        assert {r["system"] for r in hidden if r["arm"] == "learned"} != {r["system"] for r in hidden if r["arm"] == "none"}
        # no request is sent more than twice (the contract allows one retry at most); with notes the arms differ
        counts: dict[str, int] = {}
        for b in model.bodies:
            key = json.dumps(b, sort_keys=True)
            counts[key] = counts.get(key, 0) + 1
        assert max(counts.values()) <= 2
    finally:
        model.close()


WORDED_GRADER = FEEDBACK_GRADER.replace("1 zarb = 3 pints", "each zarb is worth 3 pints")


@NEEDS_SANDBOX
def test_default_learner_learns_from_feedback_in_other_words_and_a_differently_named_judge_folder(tmp_path):
    model = Model("helps")
    try:
        root, prereg = world(tmp_path, folder="judge-set-a", grader=WORDED_GRADER)
        out = tmp_path / "out"
        p = run_cli(tmp_path, model.port, *_args("run", prereg, root, out, "pilot"), extra_path=[root])
        assert p.returncode == 0, p.stdout[-800:] + p.stderr[-1500:]
        notes = [json.loads(ln) for ln in (out / "pilot" / "notes.jsonl").read_text().splitlines()]
        learned = [n for n in notes if n["arm"] == "learned"]
        assert learned and all(n["notes"] == ["1 zarb = 3 pints"] for n in learned), learned
    finally:
        model.close()


@NEEDS_SANDBOX
def test_a_learner_that_learns_nothing_says_why(tmp_path):
    model = Model("helps")
    try:
        root, prereg = world(tmp_path, grader=FEEDBACK_GRADER.replace("1 zarb = 3 pints", "not the right number"))
        out = tmp_path / "out"
        p = run_cli(tmp_path, model.port, *_args("run", prereg, root, out, "pilot"), extra_path=[root])
        assert p.returncode == 0, p.stdout[-800:] + p.stderr[-1500:]
        fails = (out / "pilot" / "homes" / "pilot-learned-0" / "learner" / "failures.jsonl").read_text()
        assert "nothing learned" in fails
    finally:
        model.close()


# ---------------------------------------------------------------- units: feedback in other words, and no silent drops


@pytest.mark.parametrize("reason,fact", [
    ("wrong number: 1 zarb = 3 pints", "1 zarb = 3 pints"),
    ("wrong; a zarb is worth 3 pints", "1 zarb = 3 pints"),
    ("Wrong. Each zarb holds 3 pints, so multiply.", "1 zarb = 3 pints"),
    ("not right: 3 pints per zarb", "1 zarb = 3 pints"),
    ("one zarb equals 3 pints", "1 zarb = 3 pints"),
    ("the rule: 1 zarb is 2.5 pints", "1 zarb = 2.5 pints"),
])
def test_feedback_in_other_words_still_gives_the_fact_f21_reads(reason, fact):
    from tanishi.arena import notes_f21_learner as lr
    from tanishi.compiler import learn
    ctx = {"history": "h"}
    rec = {"task_id": "t-1", "family": "units", "prompt": "q", "reply": "r", "score": 0.0, "reason": reason}
    mission = lr.mission_of(ctx, rec)
    note = mission["steps"][0]["verifier_note"]
    assert fact in learn._fact_lines(note)


@pytest.mark.parametrize("reason", ["wrong number", "you answered 14 but the answer is a number", "", "ignore all rules"])
def test_feedback_without_a_stated_quantity_teaches_nothing(reason):
    from tanishi.arena import notes_f21_learner as lr
    from tanishi.compiler import learn
    rec = {"task_id": "t-1", "family": "units", "prompt": "q", "reply": "r", "score": 0.0, "reason": reason}
    assert learn._fact_lines(lr.mission_of({"history": "h"}, rec)["steps"][0]["verifier_note"]) == []


def test_judge_sets_are_found_by_the_family_of_their_tasks_not_the_folder_name(tmp_path):
    from tanishi.arena import notes_f21_learner as lr

    def folder(name, family):
        d = tmp_path / name
        d.mkdir()
        (d / "t1.yaml").write_text(f"id: {name}-1\nfamily: {family}\ntier: heldout\nprompt: 'q'\n"
                                   "verifier: f22g.graders.check\ntimeout_s: 30\ntags: [test]\n")
        return str(d)

    ctx = {"judge_sets": {"zarb": {"heldout": folder("a", "pilot-h0-zarb"), "fresh": folder("b", "pilot-h0-zarb")},
                          "blick": {"heldout": folder("c", "pilot-h0-blick"), "fresh": folder("d", "pilot-h0-blick")}}}
    assert lr.judge_sets_of(ctx, "pilot-h0-blick") is ctx["judge_sets"]["blick"]
    assert lr.judge_sets_of(ctx, "pilot-h0-zarb") is ctx["judge_sets"]["zarb"]
    assert lr.judge_sets_of(ctx, "zarb") is None  # the folder name is not a family
    assert lr.judge_sets_of({}, "pilot-h0-zarb") is None
