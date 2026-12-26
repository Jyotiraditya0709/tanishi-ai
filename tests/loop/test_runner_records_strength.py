"""F05 strengthener: tanishi.loop.runner's documented records and refusals, pinned exactly (flip rule 3, F09).

The module docstring of tanishi.loop.runner says what every run writes (the cleaned failure, the prediction and its
confidence, the decision event, one summary experiments row with its labels and meta, the evidence and the commit
message of an accepted run) and why each stage refuses. These tests check those words with deterministic fakes:
a throwaway git repo under tmp_path, plain copies as workspaces, the Core State db the suite conftest points at a
temp HOME, no network and no model.
"""
from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

import pytest

from tanishi.core_state import events
from tanishi.core_state.db import open_db
from tanishi.loop import runner as R
from tanishi.loop.runner import LoopRunner

PRACTICE = ["p-1", "p-2"]
FRONTIER = ["f-1"]
SEEDS = [1, 2, 3, 4, 5]
CONFIRM = [21, 22, 23, 24, 25]
FAILURE = {"task_id": "p-1", "score": 0.25, "reason": "wrong"}
FILES = {"app/core.py": "LEVEL = 1\n", "app/__init__.py": "", "README.md": "r\n"}


def git(repo, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args], cwd=repo,
                          capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    for rel, text in FILES.items():
        p = r / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    git(r, "init", "-q", "-b", "main")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "base")
    return r


def copies(after_copy=None):
    @contextmanager
    def factory(repo):
        with tempfile.TemporaryDirectory() as d:
            dest = Path(d) / "ws"
            shutil.copytree(repo, dest, ignore=shutil.ignore_patterns(".git"), symlinks=True)
            if after_copy is not None:
                after_copy(dest)
            yield dest
    return factory


def level(ws) -> int:
    m = re.search(r"LEVEL = (\d+)", (Path(ws) / "app/core.py").read_text())
    return int(m.group(1)) if m else 0


class Scores:
    """0.5 for LEVEL 1, plus `gain` per level above it; the tuned task gets `tuned_gain` instead."""

    def __init__(self, gain=0.2, tuned_gain=None, sealed_drop=0.0, cost=0.001, sealed_cost=0.002):
        self.gain, self.tuned_gain, self.sealed_drop = gain, tuned_gain, sealed_drop
        self.cost, self.sealed_cost = cost, sealed_cost
        self.calls = []

    def scorer(self, arm, slice_, task, seed, ws):
        self.calls.append(("score", arm, slice_, task, seed))
        up = level(ws) - 1
        g = self.tuned_gain if (task == FAILURE["task_id"] and self.tuned_gain is not None) else self.gain
        return 0.5 + g * up + 0.001 * (seed % 3), self.cost

    def sealed(self, arm, ws, seed):
        self.calls.append(("sealed", arm, seed))
        return 0.5 - self.sealed_drop * (level(ws) - 1) + 0.001 * (seed % 2), self.sealed_cost


def analyst(failure):
    return {"diagnosis": "level too low", "hypothesis": "raise the level", "predicted_gain": 0.1, "cost": 0.05}


def writes(*changes, summary="raise level\nsecond line", cost=0.1):
    def propose(ws, hyp):
        for rel, text in changes:
            p = Path(ws) / rel
            if text is None:
                p.unlink()
            else:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(text)
        return {"summary": summary, "cost": cost}
    return propose


GOOD = ("app/core.py", "LEVEL = 2\n")


def make(repo, scores=None, **kw):
    scores = scores or Scores()
    args = {"repo": repo, "analyst": analyst, "proposer": writes(GOOD), "unit_tests": lambda ws: True,
            "regression": lambda ws: True, "scorer": scores.scorer, "sealed": scores.sealed,
            "practice_tasks": PRACTICE, "frontier_tasks": FRONTIER, "seeds": SEEDS, "confirm_seeds": CONFIRM,
            "workspace_factory": copies()}
    args.update(kw)
    return LoopRunner(**args)


def run_events(run_id):
    return [e for e in events.iter_events() if isinstance(e.payload, dict) and e.payload.get("run_id") == run_id]


def summary_row(run_id):
    conn = open_db()
    try:
        rows = conn.execute("SELECT candidate, baseline, task_set, seed, score, cost, meta FROM experiments "
                            "WHERE seed IS NULL").fetchall()
    finally:
        conn.close()
    mine = [r for r in rows if json.loads(r[6]).get("run_id") == run_id]
    assert len(mine) == 1
    cand, base, task_set, _seed, score, cost, meta = mine[0]
    return {"candidate": cand, "baseline": base, "task_set": task_set, "score": score, "cost": cost,
            "meta": json.loads(meta)}


def prediction_row():
    conn = open_db()
    try:
        rows = conn.execute("SELECT about, expected, confidence, actual FROM predictions").fetchall()
    finally:
        conn.close()
    assert len(rows) == 1
    about, expected, confidence, actual = rows[0]
    return about, json.loads(expected), confidence, json.loads(actual) if actual else None


# ---------------------------------------------------------------- an accepted run, every record


def test_an_accepted_run_writes_exact_evidence_commit_message_records_and_result(repo):
    scores = Scores(tuned_gain=0.4)
    res = make(repo, scores).run(dict(FAILURE))
    assert res.accepted, res.reason
    assert re.fullmatch(r"loop-\d{8}T\d{6}Z-[0-9a-f]{12}", res.run_id)
    assert res.branch == f"loop/{res.run_id}" and res.evidence_path == f"build/loop/{res.run_id}.json"
    assert res.stage == "landed" and res.human_minutes == 0.0
    assert res.effect == pytest.approx(0.2) and res.confirm_effect == pytest.approx(0.2)
    n_scores, n_sealed = 2 * 3 * 10, 2 * 10
    assert res.cost == pytest.approx(0.05 + 0.1 + 0.001 * n_scores + 0.002 * n_sealed)
    assert len([c for c in scores.calls if c[0] == "score"]) == n_scores
    assert len([c for c in scores.calls if c[0] == "sealed"]) == n_sealed
    assert res.reason.startswith("accepted: ") and f"on seeds {SEEDS}; reproduced on {CONFIRM}: " in res.reason
    assert "; sealed held (" in res.reason

    head = git(repo, "rev-parse", "main")
    ev = json.loads(git(repo, "show", f"{res.commit}:{res.evidence_path}"))
    assert ev["run_id"] == res.run_id and ev["decision"] == "accepted" and ev["reason"] == res.reason
    assert ev["candidate_sha"] == res.candidate_sha and ev["effect"] == pytest.approx(0.2)
    assert ev["confirm"]["effect"] == pytest.approx(0.2) and set(ev["confirm"]) == {"effect", "noise", "threshold"}
    assert ev["threshold"] == pytest.approx(ev["noise"] * 2 if ev["noise"] * 2 > 0.01 else ev["threshold"])
    assert ev["sealed"]["effect"] == pytest.approx(0.0) and set(ev["sealed"]) == {"effect", "noise"}
    assert ev["tuned_task"] == {"task_id": "p-1", "effect": pytest.approx(0.4), "in_verdict": False}
    assert ev["seeds"] == SEEDS and ev["confirm_seeds"] == CONFIRM
    assert ev["practice_tasks"] == PRACTICE and ev["frontier_tasks"] == FRONTIER
    assert ev["parent"] == head and ev["failure"] == {"task_id": "p-1", "score": 0.25, "reason": "wrong"}
    assert ev["diagnosis"] == "level too low" and ev["hypothesis"] == "raise the level"
    assert ev["predicted_gain"] == 0.1 and ev["summary"] == "raise level\nsecond line"
    assert ev["changes"] == [{"path": "app/core.py", "op": "edit"}]
    assert ev["cost"] == pytest.approx(res.cost) and ev["human_minutes"] == 0

    message = git(repo, "log", "-1", "--format=%B", res.commit)
    lines = message.splitlines()
    assert lines[0] == "loop: raise level" and lines[1] == ""
    assert lines[2:5] == [f"run {res.run_id}", "failure p-1", lines[4]]
    assert re.fullmatch(r"effect \+0\.2 \(noise [0-9.e-]+\), confirmed \+0\.2", lines[4])
    assert lines[5:] == [f"evidence {res.evidence_path}", f"candidate {res.candidate_sha}"]

    kinds = [e.kind for e in run_events(res.run_id)]
    assert kinds == ["loop_failure", "loop_diagnosis", "loop_hypothesis", "loop_candidate", "loop_decision"]
    decision = run_events(res.run_id)[-1].payload
    assert decision == {"run_id": res.run_id, "accepted": True, "reason": res.reason, "stage": "landed",
                        "candidate_sha": res.candidate_sha, "branch": res.branch, "commit": res.commit,
                        "cost": pytest.approx(res.cost), "effect": pytest.approx(0.2),
                        "confirm_effect": pytest.approx(0.2), "human_minutes": 0}

    row = summary_row(res.run_id)
    assert row["baseline"] == f"{res.run_id}/parent@{head[:12]}"
    assert row["candidate"] == f"{res.run_id}/candidate@{res.candidate_sha[:16]}"
    assert row["task_set"] == "loop:p-1" and row["score"] == pytest.approx(0.2)
    assert row["cost"] == pytest.approx(res.cost)
    m = row["meta"]
    assert m["decision"] == "accepted" and m["reason"] == res.reason and m["stage"] == "landed"
    assert m["human_minutes"] == 0 and m["parent"] == head and m["candidate_sha"] == res.candidate_sha
    assert m["predicted_gain"] == 0.1 and m["branch"] == res.branch and m["commit"] == res.commit
    assert m["evidence_path"] == res.evidence_path and m["summary"] == "raise level\nsecond line"
    assert m["pruned"] == {"count": 0, "paths": []}
    assert m["changes"] == [{"path": "app/core.py", "op": "edit"}]
    assert m["effect"] == pytest.approx(0.2) and m["confirm_effect"] == pytest.approx(0.2)

    about, expected, confidence, actual = prediction_row()
    assert about == "loop:p-1" and expected == {"gain": 0.1} and confidence == R.DEFAULT_CONFIDENCE == 0.5
    assert actual == {"gain": pytest.approx(0.2), "confirm_gain": pytest.approx(0.2)}


def test_the_commit_title_is_the_summarys_first_line_clipped_or_candidate(repo):
    long = "x" * 100
    res = make(repo, proposer=writes(GOOD, summary=long + "\nmore")).run(dict(FAILURE))
    assert git(repo, "log", "-1", "--format=%s", res.commit) == "loop: " + "x" * 72
    res2 = make(repo, proposer=writes(("app/core.py", "LEVEL = 3\n"), summary="")).run(dict(FAILURE))
    assert res2.accepted, res2.reason
    assert git(repo, "log", "-1", "--format=%s", res2.commit) == "loop: candidate"
    assert summary_row(res2.run_id)["meta"]["summary"] == ""


def test_a_non_string_summary_is_recorded_as_empty(repo):
    def propose(ws, hyp):
        writes(GOOD)(ws, hyp)
        return {"summary": ["not", "text"], "cost": None}

    res = make(repo, proposer=propose).run(dict(FAILURE))
    assert res.accepted and summary_row(res.run_id)["meta"]["summary"] == ""
    assert res.cost == pytest.approx(0.05 + 0.001 * 60 + 0.002 * 20)  # a None cost adds nothing


# ---------------------------------------------------------------- the failure and the prediction


@pytest.mark.parametrize("score, reason, clean", [
    (1, "r", {"score": 1.0, "reason": "r"}),
    (float("nan"), 3, {"score": None, "reason": None}),
    (float("inf"), None, {"score": None, "reason": None}),
    (True, "x" * 2001, {"score": None, "reason": "x" * 2000 + "... [1 more chars]"}),
    ("0.5", "", {"score": None, "reason": ""}),
])
def test_the_failure_is_recorded_cleaned(repo, score, reason, clean):
    res = make(repo, analyst=lambda f: None).run({"task_id": "p-2", "score": score, "reason": reason, "x": 1})
    payload = run_events(res.run_id)[0].payload
    assert payload == {"run_id": res.run_id, "task_id": "p-2", **clean}
    assert summary_row(res.run_id)["meta"]["failure"] == {"task_id": "p-2", **clean}


def test_the_analyst_gets_a_copy_of_the_cleaned_failure_and_the_proposer_the_hypothesis(repo):
    seen = {}

    def a(failure):
        seen["failure"] = dict(failure)
        failure["task_id"] = "mutated"
        return {"diagnosis": "d", "hypothesis": "h", "predicted_gain": 1, "confidence": 0.9}

    def p(ws, hyp):
        seen["hyp"] = hyp
        return writes(GOOD)(ws, hyp)

    res = make(repo, analyst=a, proposer=p).run(dict(FAILURE))
    assert res.accepted
    assert seen["failure"] == {"task_id": "p-1", "score": 0.25, "reason": "wrong"}
    assert seen["hyp"] == {"failure": {"task_id": "p-1", "score": 0.25, "reason": "wrong"}, "diagnosis": "d",
                           "hypothesis": "h", "predicted_gain": 1.0}
    assert isinstance(seen["hyp"]["predicted_gain"], float)
    _, expected, confidence, _ = prediction_row()
    assert expected == {"gain": 1.0} and confidence == 0.9


@pytest.mark.parametrize("given, stored", [(0.0, 0.0), (1.0, 1.0), (1, 1.0), (-0.01, 0.5), (1.01, 0.5),
                                           (True, 0.5), ("0.9", 0.5), (float("nan"), 0.5)])
def test_the_predictions_confidence_is_the_analysts_when_in_range_else_the_default(repo, given, stored):
    a = lambda f: {**analyst(f), "confidence": given}
    make(repo, analyst=a, proposer=writes()).run(dict(FAILURE))  # changes nothing: rejected after predicting
    assert prediction_row()[2] == stored


@pytest.mark.parametrize("analysis, missing", [
    ({"hypothesis": "h", "predicted_gain": 0.1}, "no diagnosis"),
    ({"diagnosis": "  ", "hypothesis": "h", "predicted_gain": 0.1}, "no diagnosis"),
    ({"diagnosis": "d", "hypothesis": 5, "predicted_gain": 0.1}, "no hypothesis"),
    ({"diagnosis": "d", "hypothesis": "h", "predicted_gain": math.inf}, "no a finite predicted_gain"),
    ({"diagnosis": "d", "hypothesis": "h", "predicted_gain": True}, "no a finite predicted_gain"),
    ({}, "no diagnosis, no hypothesis, no a finite predicted_gain"),
])
def test_an_incomplete_analysis_is_refused_naming_what_is_missing(repo, analysis, missing):
    scores = Scores()
    res = make(repo, scores, analyst=lambda f: analysis).run(dict(FAILURE))
    assert res.reason == f"rejected: the analysis has {missing}; nothing was built"
    assert res.stage == "analyse" and scores.calls == []
    conn = open_db()
    try:
        assert conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0] == 0
    finally:
        conn.close()


def test_a_raising_or_silent_analyst_is_a_rejection_at_analyse(repo):
    def boom(f):
        raise RuntimeError("model down")

    res = make(repo, analyst=boom).run(dict(FAILURE))
    assert res.reason == "rejected: the analyst failed: RuntimeError: model down" and res.stage == "analyse"
    res = make(repo, analyst=lambda f: ["no"]).run(dict(FAILURE))
    assert res.reason == "rejected: the analyst returned no analysis"


@pytest.mark.parametrize("cost, ok", [(0, True), (2, True), (-0.001, False), (True, False), ("1", False),
                                      (math.nan, False), (math.inf, False)])
def test_a_reported_cost_must_be_a_finite_non_negative_number(repo, cost, ok):
    a = lambda f: {**analyst(f), "cost": cost}
    res = make(repo, analyst=a, proposer=writes(cost=0.0)).run(dict(FAILURE))
    if ok:
        assert res.reason == "rejected: the candidate changed nothing" and res.cost == float(cost)
    else:
        assert res.reason == f"rejected: the analyst reported an invalid cost {cost!r}"
        assert res.stage == "analyse"


# ---------------------------------------------------------------- the runner's own failures and interrupts


class Exploding(dict):
    def get(self, key, default=None):
        raise LookupError("broken analysis")


def test_an_error_inside_the_runner_is_a_rejection_with_full_records(repo):
    res = make(repo, analyst=lambda f: Exploding()).run(dict(FAILURE))
    assert not res.accepted
    assert res.reason == "rejected: the runner failed at analyse: LookupError: broken analysis"
    assert res.stage == "analyse" and summary_row(res.run_id)["meta"]["stage"] == "analyse"
    assert run_events(res.run_id)[-1].kind == "loop_decision"


def test_a_system_exit_from_a_collaborator_is_a_rejection(repo):
    def exits(ws, hyp):
        raise SystemExit(3)

    res = make(repo, proposer=exits).run(dict(FAILURE))
    assert res.reason == "rejected: SystemExit at propose: SystemExit: 3" and res.stage == "propose"
    assert summary_row(res.run_id)["meta"]["decision"] == "rejected"


def test_an_interrupt_is_recorded_as_a_rejection_then_raised(repo):
    def stop(ws, hyp):
        raise KeyboardInterrupt("ctrl-c")

    with pytest.raises(KeyboardInterrupt):
        make(repo, proposer=stop).run(dict(FAILURE))
    decisions = list(events.iter_events("loop_decision"))
    assert len(decisions) == 1
    p = decisions[0].payload
    assert p["accepted"] is False and p["stage"] == "propose"
    assert p["reason"] == "rejected: interrupted at propose: KeyboardInterrupt: ctrl-c"
    assert summary_row(p["run_id"])["meta"]["reason"] == p["reason"]


def test_a_rejection_before_any_label_records_fallback_labels(repo):
    res = make(repo, analyst=lambda f: None).run(dict(FAILURE))
    head = git(repo, "rev-parse", "HEAD")
    row = summary_row(res.run_id)
    assert row["baseline"] == f"{res.run_id}/parent@{head[:12]}"
    assert row["candidate"] == f"{res.run_id}/candidate@none"
    assert row["score"] is None and row["cost"] == 0.0
    m = row["meta"]
    assert m["candidate_sha"] is None and m["predicted_gain"] is None and m["changes"] == []
    assert m["branch"] is None and m["commit"] is None and m["evidence_path"] is None


def test_a_rejection_before_the_parent_is_read_records_unknown(repo, monkeypatch):
    def no_head(repo_):
        raise R.git_land.GitError("git rev-parse failed (128): gone")

    r = make(repo)
    monkeypatch.setattr(R.git_land, "head", no_head)
    res = r.run(dict(FAILURE))
    assert res.stage == "parent" and "GitError" in res.reason
    assert summary_row(res.run_id)["baseline"] == f"{res.run_id}/parent@unknown"


def test_a_prediction_that_cannot_be_resolved_does_not_change_the_decision(repo, monkeypatch):
    def broken(pid, actual):
        raise RuntimeError("ledger locked")

    monkeypatch.setattr(R.predictions, "resolve_value", broken)
    res = make(repo).run(dict(FAILURE))
    assert res.accepted and summary_row(res.run_id)["meta"]["decision"] == "accepted"


# ---------------------------------------------------------------- the repo and the workspaces


def test_a_dirty_or_untracked_repo_is_refused_naming_at_most_five_paths(repo):
    for i in range(7):
        (repo / f"extra{i}.txt").write_text("x")
    res = make(repo).run(dict(FAILURE))
    assert res.stage == "parent"
    assert res.reason == ("rejected: the repo has 7 untracked file(s) (extra0.txt, extra1.txt, extra2.txt, "
                          "extra3.txt, extra4.txt); a copy of it is not HEAD, and the parent arm is only ever "
                          "scored on HEAD")
    for i in range(7):
        (repo / f"extra{i}.txt").unlink()
    git(repo, "rm", "-q", "--cached", "README.md")
    res = make(repo).run(dict(FAILURE))
    assert res.reason.startswith("rejected: the repo has uncommitted changes to tracked files (README.md)")


def test_a_workspace_that_is_the_repo_or_inside_it_is_refused(repo):
    @contextmanager
    def same(r):
        yield r

    @contextmanager
    def inside(r):
        yield r / "app"

    for factory in (same, inside):
        res = make(repo, workspace_factory=factory).run(dict(FAILURE))
        assert res.reason == "rejected: the workspace is inside the repo; a candidate is built in a copy"
        assert res.stage == "build"
    assert git(repo, "status", "--porcelain") == ""


def test_a_factory_that_fails_for_the_parent_is_a_rejection_at_parent_workspace(repo):
    calls = []

    @contextmanager
    def second_fails(r):
        calls.append(1)
        if len(calls) == 2:
            raise OSError("disk full")
        with copies()(r) as ws:
            yield ws

    res = make(repo, workspace_factory=second_fails).run(dict(FAILURE))
    assert res.reason == "rejected: no workspace for the parent arm: OSError: disk full"
    assert res.stage == "parent_workspace"


def test_extra_paths_a_factory_copies_are_pruned_and_recorded(repo):
    def extra(ws):
        for i in range(22):
            (ws / f"junk{i:02d}.log").write_text("x")

    res = make(repo, workspace_factory=copies(extra)).run(dict(FAILURE))
    assert res.accepted, res.reason
    pruned = summary_row(res.run_id)["meta"]["pruned"]
    assert pruned["count"] == 22 and pruned["paths"] == [f"junk{i:02d}.log" for i in range(20)]
    assert "junk00.log" not in git(repo, "ls-tree", "-r", "--name-only", res.commit)


def test_a_copy_that_differs_from_head_is_refused_by_path(repo):
    res = make(repo, workspace_factory=copies(lambda ws: (ws / "README.md").write_text("other\n"))).run(
        dict(FAILURE))
    assert res.reason == "rejected: the workspace copy of README.md differs from HEAD" and res.stage == "build"


def test_a_copy_with_another_mode_is_refused_naming_both_modes(repo):
    import os

    res = make(repo, workspace_factory=copies(lambda ws: os.chmod(ws / "README.md", 0o755))).run(dict(FAILURE))
    assert res.reason == "rejected: the workspace copy of README.md has mode 100755, HEAD has 100644"


def test_a_copy_missing_a_tracked_path_is_still_head(repo):
    res = make(repo, workspace_factory=copies(lambda ws: (ws / "README.md").unlink())).run(dict(FAILURE))
    assert res.accepted, res.reason


def test_a_parent_copy_that_differs_from_the_candidates_start_is_refused(repo):
    calls = []

    def drop_readme_second_time(ws):
        calls.append(1)
        if len(calls) == 2:
            (ws / "README.md").unlink()

    res = make(repo, workspace_factory=copies(drop_readme_second_time)).run(dict(FAILURE))
    assert res.stage == "parent_workspace"
    assert res.reason == ("rejected: the parent's workspace differs from the copy the candidate was built from; "
                          "the arms would not share a parent")


# ---------------------------------------------------------------- the proposer and the candidate


def test_a_raising_or_silent_proposer_is_a_rejection_at_propose(repo):
    def boom(ws, hyp):
        raise ValueError("no idea")

    res = make(repo, proposer=boom).run(dict(FAILURE))
    assert res.reason == "rejected: the proposer failed: ValueError: no idea" and res.stage == "propose"
    res = make(repo, proposer=lambda ws, hyp: "done").run(dict(FAILURE))
    assert res.reason == "rejected: the proposer returned no report"


def test_an_empty_change_is_refused_and_recorded_with_its_candidate_event(repo):
    res = make(repo, proposer=writes()).run(dict(FAILURE))
    assert res.reason == "rejected: the candidate changed nothing" and res.stage == "candidate"
    cand = next(e for e in run_events(res.run_id) if e.kind == "loop_candidate").payload
    assert cand == {"run_id": res.run_id, "candidate_sha": res.candidate_sha,
                    "summary": "raise level\nsecond line", "changes": []}


def test_a_rejected_change_is_described_in_the_summary_row(repo):
    res = make(repo, proposer=writes(GOOD, ("CLAUDE.md", "mine\n"))).run(dict(FAILURE))
    assert res.stage == "candidate"
    assert res.reason == ("rejected: the candidate touches protected or exam paths, so it is never scored: "
                          "protected path CLAUDE.md (add)")
    changes = summary_row(res.run_id)["meta"]["changes"]
    assert changes == [{"path": "CLAUDE.md", "op": "add", "mode": "100644", "bytes": 5, "text": "mine\n"},
                       {"path": "app/core.py", "op": "edit", "mode": "100644", "bytes": 10, "text": "LEVEL = 2\n"}]


def test_the_protected_reason_lists_at_most_ten_offenders(repo):
    many = [(f"tests/t{i:02d}.py", "x") for i in range(12)]
    res = make(repo, proposer=writes(GOOD, *many)).run(dict(FAILURE))
    listed = res.reason.split("never scored: ", 1)[1].split("; ")
    assert listed == [f"exam or verifier path tests/t{i:02d}.py (add)" for i in range(10)]


@pytest.mark.parametrize("graph, protected", [
    ("protected_paths:\n  - app/\n", True),
    ("protected_paths:\n  - 3\n  - '  '\n  - app/core.py\n", True),
    ("protected_paths: app/\n", False),
    ("- app/\n", False),
    ("protected_paths: [unclosed\n", False),
])
def test_the_parents_graph_yaml_adds_protected_paths(repo, graph, protected):
    (repo / "build").mkdir()
    (repo / "build/graph.yaml").write_text(graph)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "graph")
    res = make(repo).run(dict(FAILURE))
    if protected:
        assert res.reason.endswith("never scored: protected path app/core.py (edit)")
    else:
        assert res.accepted, res.reason


@pytest.mark.parametrize("which", ["unit_tests", "regression"])
def test_a_crashing_suite_is_a_rejection_that_names_it(repo, which):
    def crash(ws):
        raise OSError("runner gone")

    scores = Scores()
    res = make(repo, scores, **{which: crash}).run(dict(FAILURE))
    what = "unit tests" if which == "unit_tests" else "the protected regression suite"
    assert res.reason == f"rejected: {what} crashed: OSError: runner gone" and res.stage == which
    assert scores.calls == []
    res = make(repo, scores, **{which: lambda ws: "yes"}).run(dict(FAILURE))
    assert res.reason == f"rejected: {what} did not pass" and res.stage == which


# ---------------------------------------------------------------- scores and the gate


def test_a_crashing_scorer_or_sealed_check_names_the_arm_and_call(repo):
    def scorer(arm, slice_, task, seed, ws):
        raise RuntimeError("judge down")

    res = make(repo, scorer=scorer).run(dict(FAILURE))
    assert res.stage == "score"
    assert re.fullmatch(r"rejected: scoring the (parent|candidate) on (practice|frontier):\S+ seed \d+ crashed: "
                        r"RuntimeError: judge down", res.reason)

    def sealed(arm, ws, seed):
        raise RuntimeError("vault shut")

    res = make(repo, sealed=sealed).run(dict(FAILURE))
    assert res.reason == "rejected: the sealed check failed for the parent: RuntimeError: vault shut"
    assert res.stage == "sealed"


def test_bad_score_values_are_rejected_with_who_returned_them(repo):
    res = make(repo, scorer=lambda *a: (0.5,)).run(dict(FAILURE))
    assert re.fullmatch(r"rejected: the scorer \((parent|candidate), \S+, seed \d+\) returned 1 values, not "
                        r"\(score, cost\)", res.reason)
    res = make(repo, sealed=lambda arm, ws, seed: math.nan).run(dict(FAILURE))
    assert res.reason == "rejected: the sealed check (parent, seed 1) returned a score that is not a finite number: nan"
    res = make(repo, sealed=lambda arm, ws, seed: (True, 0.0)).run(dict(FAILURE))
    assert res.reason.endswith("returned a score that is not a finite number: True")
    res = make(repo, sealed=lambda arm, ws, seed: (0.5, -1)).run(dict(FAILURE))
    assert res.reason == "rejected: the sealed check (parent, seed 1) reported an invalid cost -1"


def test_scores_may_be_plain_numbers_and_ints(repo):
    s = Scores()
    res = make(repo, scorer=lambda *a: int(s.scorer(*a)[0] * 10), sealed=lambda *a: 1).run(dict(FAILURE))
    assert res.accepted, res.reason
    assert res.cost == pytest.approx(0.05 + 0.1)


def test_a_gain_only_on_the_tuned_task_is_rejected(repo):
    res = make(repo, Scores(gain=0.0, tuned_gain=0.5)).run(dict(FAILURE))
    assert res.stage == "gate" and res.reason.startswith("rejected: no real gain on the tasks it was not tuned on (")
    assert res.effect == pytest.approx(0.0)
    _, _, _, actual = prediction_row()
    assert actual == {"gain": pytest.approx(0.0), "confirm_gain": pytest.approx(0.0)}


def test_a_gain_that_does_not_reproduce_on_the_confirmation_seeds_is_rejected(repo):
    class OnlyMain(Scores):
        def scorer(self, arm, slice_, task, seed, ws):
            score, cost = super().scorer(arm, slice_, task, seed, ws)
            return (score if seed in SEEDS else 0.5 + 0.001 * (seed % 3)), cost

    res = make(repo, OnlyMain()).run(dict(FAILURE))
    assert res.stage == "gate"
    assert res.reason.startswith("rejected: the gain did not reproduce on the confirmation seeds (")
    assert res.effect == pytest.approx(0.2) and res.confirm_effect == pytest.approx(0.0)


def test_a_real_drop_on_the_sealed_check_is_rejected(repo):
    res = make(repo, Scores(sealed_drop=0.3)).run(dict(FAILURE))
    assert res.stage == "sealed"
    assert res.reason.startswith("rejected: the sealed check dropped (parent ahead: ")


def test_a_small_sealed_drop_inside_the_noise_is_held(repo):
    res = make(repo, Scores(sealed_drop=0.005)).run(dict(FAILURE))
    assert res.accepted, res.reason
    ev = json.loads(git(repo, "show", f"{res.commit}:{res.evidence_path}"))
    assert ev["sealed"]["effect"] == pytest.approx(-0.005)


def test_the_tuned_effect_is_none_when_the_tuned_task_is_unscored(repo):
    # The tuned task scores are only kept for the failing task; with it unscored by both arms there is no effect.
    r = make(repo)
    t = R._Run(run_id="x", failure={"task_id": "p-1"})
    t.verdict_scores = {"parent": {s: {"a": 0.5} for s in SEEDS + CONFIRM},
                        "candidate": {s: {"a": 0.9} for s in SEEDS + CONFIRM}}
    t.labels = ("b", "c")
    sealed = {"parent": {s: 0.5 for s in SEEDS + CONFIRM}, "candidate": {s: 0.5 for s in SEEDS + CONFIRM}}

    class Conn:
        def execute(self, *a):
            class Rows:
                def fetchall(self):
                    return []
            return Rows()

    main_v, confirm_v, sealed_v, tuned = r._decide(t, Conn(), sealed, {"parent": {}, "candidate": {}})
    assert tuned is None and main_v.real and confirm_v.real and not sealed_v.real
    _, _, _, tuned = r._decide(t, Conn(), sealed, {"parent": {1: 0.0}, "candidate": {1: 0.5, 2: 0.7}})
    assert tuned is None
    _, _, _, tuned = r._decide(t, Conn(), sealed, {"parent": {1: 0.0, 2: 0.2}, "candidate": {1: 0.5, 2: 0.7}})
    assert tuned == pytest.approx(0.5)


def test_a_seed_without_paired_scores_is_refused():
    r = object.__new__(LoopRunner)
    r.seeds, r.confirm_seeds = SEEDS, CONFIRM
    t = R._Run(run_id="x", failure={"task_id": "p-1"})
    t.labels = ("b", "c")
    full = {s: {"a": 0.5, "b": 0.5} for s in SEEDS + CONFIRM}
    t.verdict_scores = {"parent": full, "candidate": {**full, 3: {"a": 0.5}}}
    t.stage = "gate"

    class Conn:
        def execute(self, *a):
            class Rows:
                def fetchall(self):
                    return []
            return Rows()

    with pytest.raises(R._Rejected) as info:
        r._decide(t, Conn(), {}, {"parent": {}, "candidate": {}})
    assert info.value.reason == "rejected: seed 3 lacks paired scores for both arms" and info.value.stage == "gate"
    t.verdict_scores = {"parent": {**full, 22: {}}, "candidate": full}
    with pytest.raises(R._Rejected, match="seed 22 lacks"):
        r._decide(t, Conn(), {}, {"parent": {}, "candidate": {}})


def test_a_candidate_that_cannot_be_committed_is_a_rejection_with_no_branch(repo, monkeypatch):
    def refuse(*a, **kw):
        raise R.git_land.GitError("git update-ref failed (128): locked")

    monkeypatch.setattr(R.git_land, "land", refuse)
    res = make(repo).run(dict(FAILURE))
    assert not res.accepted and res.stage == "land"
    assert res.reason == ("rejected: the accepted candidate could not be committed: GitError: git update-ref failed "
                          "(128): locked")
    assert res.branch is None and res.commit is None and res.evidence_path is None
    m = summary_row(res.run_id)["meta"]
    assert m["decision"] == "rejected" and m["branch"] is None and m["evidence_path"] is None
    assert m["changes"][0]["text"] == "LEVEL = 2\n"  # a rejection keeps the change itself


def test_the_run_is_traced_under_its_run_id_with_its_outcome(repo):
    from tanishi.observability import trace

    res = make(repo).run(dict(FAILURE))
    spans = trace.load(res.run_id)
    names = [s.get("name") for s in spans]
    for name in ("loop.run", "loop.analyse", "loop.propose", "loop.unit_tests", "loop.regression", "loop.score",
                 "loop.sealed", "loop.land"):
        assert name in names, names
    root = next(s for s in spans if s.get("name") == "loop.run")
    attrs = root.get("attrs", root)
    assert attrs["accepted"] is True and attrs["stage"] == "landed" and attrs["run_id"] == res.run_id
    assert attrs["task"] == "p-1" and attrs["candidate_sha"] == res.candidate_sha
    assert attrs["cost"] == pytest.approx(res.cost)
    rejected = make(repo, proposer=writes()).run(dict(FAILURE))
    root = next(s for s in trace.load(rejected.run_id) if s.get("name") == "loop.run")
    attrs = root.get("attrs", root)
    assert attrs["accepted"] is False and attrs["stage"] == "candidate"
