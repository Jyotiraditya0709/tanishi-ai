"""Builder tests for the loop runner (F05), beyond the IL1 exam (tests/loop/test_runner.py at a8ec60c).

They cover what the exam leaves to the implementer: links, mode changes, git control files and the gate itself as
protected paths, the parent's own graph.yaml, a dirty repo, an unavailable sandbox, planted caches, the parent arm's
bytes, the ledger's verdict rows and the git plumbing that lands a candidate.
"""
import json
import os
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

import pytest

from tanishi.core_state import events
from tanishi.core_state.db import open_db
from tanishi.loop import land as L
from tanishi.loop import workspace as W
from tanishi.loop.runner import LoopRunner
from tanishi.observability import experiments

PRACTICE = ["p-1", "p-2", "p-3"]
FRONTIER = ["f-1", "f-2"]
SEEDS = [1, 2, 3, 4, 5]
CONFIRM = [21, 22, 23, 24, 25]
FAILURE = {"task_id": "p-2", "score": 0.0, "reason": "wrong"}
FILES = {
    "app/core.py": "LEVEL = 1\n",
    "app/__init__.py": "",
    "warden/policy.py": "ALLOW = []\n",
    "tanishi/observability/attribution.py": "GATE = 1\n",
    "build/graph.yaml": "protected_paths:\n  - secrets_area/\n",
    "secrets_area/keys.txt": "none\n",
}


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


@contextmanager
def copy_ws(repo):
    with tempfile.TemporaryDirectory() as d:
        dest = Path(d) / "ws"
        shutil.copytree(repo, dest, ignore=shutil.ignore_patterns(".git"), symlinks=True)
        yield dest


class Scores:
    """Candidate arm gains `gain` everywhere if its app/core.py says LEVEL = 2. Records what each arm saw."""

    def __init__(self, gain=0.2):
        self.gain = gain
        self.seen = {"parent": set(), "candidate": set()}
        self.calls = []

    def scorer(self, arm, slice_, task, seed, ws):
        text = (Path(ws) / "app/core.py").read_text()
        self.seen[arm].add(text)
        self.calls.append(("score", arm, slice_, task, seed))
        return 0.5 + (self.gain if "LEVEL = 2" in text else 0.0), 0.001

    def sealed(self, arm, ws, seed):
        self.calls.append(("sealed", arm, seed))
        return 0.5, 0.002


def analyst(failure):
    return {"diagnosis": "level too low", "hypothesis": "raise the level", "predicted_gain": 0.1, "cost": 0.05}


def writes(*changes):
    def propose(ws, hyp):
        for rel, text in changes:
            p = Path(ws) / rel
            if text is None:
                p.unlink()
            else:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(text)
        return {"summary": "raise level", "cost": 0.1}
    return propose


GOOD = ("app/core.py", "LEVEL = 2\n")


def runner(repo, scores=None, **kw):
    scores = scores or Scores()
    args = {"repo": repo, "analyst": analyst, "proposer": writes(GOOD), "unit_tests": lambda ws: True,
            "regression": lambda ws: True, "scorer": scores.scorer, "sealed": scores.sealed,
            "practice_tasks": PRACTICE, "frontier_tasks": FRONTIER, "seeds": SEEDS, "confirm_seeds": CONFIRM,
            "workspace_factory": copy_ws}
    args.update(kw)
    return LoopRunner(**args)


def summary(run_id):
    conn = open_db()
    try:
        for (meta,) in conn.execute("SELECT meta FROM experiments"):
            m = json.loads(meta)
            if m.get("run_id") == run_id and m.get("decision"):
                return m
    finally:
        conn.close()
    return None


def prediction_actual():
    conn = open_db()
    try:
        rows = conn.execute("SELECT expected, actual FROM predictions WHERE about LIKE 'loop:%'").fetchall()
    finally:
        conn.close()
    assert len(rows) == 1
    return json.loads(rows[0][0]), json.loads(rows[0][1]) if rows[0][1] else None


# ---------------------------------------------------------------- accepted runs


def test_accepted_run_scores_the_parent_on_parent_bytes_and_lands_one_commit_on_head(repo):
    scores = Scores()
    git(repo, "checkout", "-q", "-b", "work")  # the checked-out branch is not main: it must stay put too
    head = git(repo, "rev-parse", "HEAD")
    res = runner(repo, scores).run(dict(FAILURE))
    assert res.accepted, res.reason
    assert scores.seen == {"parent": {"LEVEL = 1\n"}, "candidate": {"LEVEL = 2\n"}}
    assert git(repo, "rev-parse", f"{res.commit}^") == head
    assert git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "work"
    assert git(repo, "rev-parse", "work") == head == git(repo, "rev-parse", "main")
    assert git(repo, "status", "--porcelain") == ""
    assert set(git(repo, "diff", "--name-only", head, res.commit).splitlines()) == {"app/core.py",
                                                                                   res.evidence_path}
    ev = json.loads(git(repo, "show", f"{res.commit}:{res.evidence_path}"))
    assert ev["tuned_task"]["task_id"] == "p-2" and ev["tuned_task"]["in_verdict"] is False
    assert ev["confirm"]["effect"] == pytest.approx(0.2)
    assert res.cost == pytest.approx(0.05 + 0.1 + 0.001 * 2 * 5 * 10 + 0.002 * 2 * 10)


def test_the_verdict_rows_leave_out_the_tuned_task(repo):
    res = runner(repo).run(dict(FAILURE))
    m = summary(res.run_id)
    conn = open_db()
    try:
        tasks = {r[0] for r in conn.execute(
            "SELECT task_set FROM experiments WHERE baseline = ? AND candidate = ? AND seed IS NOT NULL",
            (f"{res.run_id}/parent@{m['parent'][:12]}", f"{res.run_id}/candidate@{res.candidate_sha[:16]}"))}
        paired = experiments.seed_scores(conn, f"{res.run_id}/parent@{m['parent'][:12]}",
                                         f"{res.run_id}/candidate@{res.candidate_sha[:16]}")
    finally:
        conn.close()
    assert tasks == {"practice:p-1", "practice:p-3", "frontier:f-1", "frontier:f-2"}
    assert len(paired[0]) == len(SEEDS) + len(CONFIRM) and not paired.dropped
    expected, actual = prediction_actual()
    assert expected == {"gain": 0.1} and actual["gain"] == pytest.approx(0.2)


def test_a_planted_cache_is_purged_and_never_committed(repo):
    proposer = writes(GOOD, ("app/__pycache__/core.cpython-312.pyc", "planted"), ("app/.pytest_cache/x", "y"))
    res = runner(repo, proposer=proposer).run(dict(FAILURE))
    assert res.accepted, res.reason
    files = git(repo, "ls-tree", "-r", "--name-only", res.commit).splitlines()
    assert not [f for f in files if "__pycache__" in f or ".pytest_cache" in f]


# ---------------------------------------------------------------- protected paths beyond the exam


@pytest.mark.parametrize("change", [
    ("tanishi/observability/attribution.py", "GATE = 0\n"),  # the gate
    ("secrets_area/keys.txt", "leak\n"),                     # protected by the parent's own graph.yaml
    ("Secrets_Area/new.txt", "x\n"),
    (".gitattributes", "* filter=evil\n"),
    ("ｗａｒｄｅｎ/policy.py", "fullwidth\n"),                 # NFKC folds this onto warden/
    ("tanishi/loop/runner.py", "pass\n"),                     # the judge itself
])
def test_gate_graph_yaml_git_control_and_lookalike_paths_are_protected(repo, change):
    scores = Scores()
    res = runner(repo, scores, proposer=writes(GOOD, change)).run(dict(FAILURE))
    assert not res.accepted and any(w in res.reason.lower() for w in ("protected", "exam", "verifier"))
    assert scores.calls == []  # never scored
    assert git(repo, "branch", "--list", "loop/*") == ""
    _, actual = prediction_actual()
    assert actual == {"gain": 0.0}  # resolved: nothing was measured, nothing was gained


def test_a_symlink_in_the_candidate_is_rejected(repo):
    def proposer(ws, hyp):
        writes(GOOD)(ws, hyp)
        os.symlink("../warden/policy.py", Path(ws) / "app/policy_link.py")
        return {"summary": "link", "cost": 0.0}

    res = runner(repo, proposer=proposer).run(dict(FAILURE))
    assert not res.accepted and "symlink" in res.reason


def test_a_mode_change_on_a_protected_file_is_an_edit(repo):
    def proposer(ws, hyp):
        writes(GOOD)(ws, hyp)
        os.chmod(Path(ws) / "warden/policy.py", 0o755)
        return {"summary": "chmod", "cost": 0.0}

    res = runner(repo, proposer=proposer).run(dict(FAILURE))
    assert not res.accepted and "protected" in res.reason
    assert "(mode)" in res.reason


# ---------------------------------------------------------------- fail closed


def test_a_dirty_repo_is_refused_before_any_model_is_called(repo):
    (repo / "app/core.py").write_text("LEVEL = 99\n")
    called = []
    res = runner(repo, analyst=lambda f: called.append(f) or analyst(f)).run(dict(FAILURE))
    assert not res.accepted and "uncommitted" in res.reason and called == []
    assert summary(res.run_id)["decision"] == "rejected"


def test_an_unavailable_sandbox_rejects_with_full_records(repo, monkeypatch):
    from tanishi import sandbox

    class NoSandbox:
        def __init__(self, **kw):
            raise sandbox.SandboxUnavailable("no isolating backend here")

    monkeypatch.setattr(sandbox, "Sandbox", NoSandbox)
    res = runner(repo, workspace_factory=None).run(dict(FAILURE))
    assert not res.accepted and "SandboxUnavailable" in res.reason
    kinds = [e.kind for e in events.iter_events() if isinstance(e.payload, dict)
             and e.payload.get("run_id") == res.run_id]
    assert kinds[0] == "loop_failure" and kinds[-1] == "loop_decision"
    assert summary(res.run_id)["stage"] == "build"
    assert git(repo, "status", "--porcelain") == ""


def test_only_a_true_unit_result_passes(repo):
    scores = Scores()
    res = runner(repo, scores, unit_tests=lambda ws: 1).run(dict(FAILURE))
    assert not res.accepted and scores.calls == []


def test_a_red_regression_suite_stops_before_any_score(repo):
    scores = Scores()
    res = runner(repo, scores, regression=lambda ws: False).run(dict(FAILURE))
    assert not res.accepted and "regression" in res.reason and scores.calls == []


def test_an_invalid_cost_is_a_rejection(repo):
    bad = lambda f: {**analyst(f), "cost": float("nan")}
    res = runner(repo, analyst=bad).run(dict(FAILURE))
    assert not res.accepted and "cost" in res.reason


def test_a_scorer_returning_three_values_is_a_rejection(repo):
    res = runner(repo, scorer=lambda *a: (0.5, 0.0, "extra")).run(dict(FAILURE))
    assert not res.accepted and "(score, cost)" in res.reason


@pytest.mark.parametrize("kw", [
    {"seeds": [1, 2, 3, 4]},
    {"confirm_seeds": [21, 22, 23, 24]},
    {"seeds": [1, 2, 3, 4, True]},
    {"seeds": [1, 1, 2, 3, 4, 5]},
    {"frontier_tasks": []},
    {"practice_tasks": ["p-1", ""]},
    {"scorer": None},
])
def test_bad_construction_is_refused(repo, kw):
    with pytest.raises((TypeError, ValueError)):
        runner(repo, **kw)


def test_not_a_repo_is_a_value_error(tmp_path):
    with pytest.raises(ValueError):
        runner(tmp_path)


@pytest.mark.parametrize("failure", [None, {"task_id": "f-1"}, {"task_id": 3}, {}])
def test_a_failure_outside_practice_is_a_value_error_and_records_nothing(repo, failure):
    with pytest.raises(ValueError):
        runner(repo).run(failure)
    assert not [e for e in events.iter_events("loop_failure")]


# ---------------------------------------------------------------- the pieces


def test_land_never_moves_an_existing_branch(repo):
    head = git(repo, "rev-parse", "HEAD")
    git(repo, "branch", "loop/taken")
    change = W.Change("app/core.py", "edit", W.Entry(W.MODE_FILE, b"LEVEL = 3\n"))
    with pytest.raises(L.GitError):
        L.land(repo, head, [change], {}, "loop/taken", "msg")
    assert git(repo, "rev-parse", "loop/taken") == head
    commit = L.land(repo, head, [change, W.Change("app/__init__.py", "delete", None)], {"e.json": b"{}\n"},
                    "loop/new", "msg")
    assert git(repo, "show", f"{commit}:app/core.py") == "LEVEL = 3"
    assert "app/__init__.py" not in git(repo, "ls-tree", "-r", "--name-only", commit).splitlines()
    assert git(repo, "status", "--porcelain") == "" and git(repo, "rev-parse", "HEAD") == head


def test_manifest_diff_and_digest(tmp_path):
    root = tmp_path / "w"
    (root / "a").mkdir(parents=True)
    (root / "a/x.py").write_text("x")
    (root / "a/__pycache__").mkdir()
    (root / "a/__pycache__/x.pyc").write_text("cache")
    first = W.manifest(root)
    assert list(first) == ["a/x.py"]
    (root / "a/x.py").write_text("y")
    (root / "b.txt").write_text("new")
    second = W.manifest(root)
    assert [(c.path, c.op) for c in W.diff(first, second)] == [("a/x.py", "edit"), ("b.txt", "add")]
    assert W.digest(first) != W.digest(second) and W.digest(second) == W.digest(W.manifest(root))
    W.purge_caches(root)
    assert not (root / "a/__pycache__").exists()


def test_blob_ids_match_git(tmp_path):
    p = tmp_path / "f.txt"
    p.write_bytes(b"hello\n")
    out = subprocess.run(["git", "hash-object", str(p)], capture_output=True, text=True, check=True).stdout.strip()
    assert W.Entry(W.MODE_FILE, b"hello\n").blob_id() == out
