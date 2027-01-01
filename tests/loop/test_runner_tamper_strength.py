"""F05 strengthener: tanishi.loop.runner's tamper checks, each refusal pinned to its documented stage and words.

The module docstring of tanishi.loop.runner (steps 3, 5 and 6) says: a fresh copy is made HEAD or refused; before
every call an arm's workspace holds exactly its hashed bytes and no cache or empty directory; after every call the
arm's own workspace, tidied, hashes as built and the other arm's holds no cache or empty directory; the site area of
the interpreter is unchanged since the run began; the ledger rows equal the scores the run was given. These tests
break each of those once, from a collaborator, and check the rejection. Fakes only: a throwaway repo, plain copies,
the Core State db under the suite's temp HOME.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import ClassVar

import pytest

from tanishi.core_state.db import open_db
from tanishi.loop import runner as R
from tanishi.loop import sitewatch
from tanishi.loop.runner import LoopRunner

PRACTICE = ["p-1", "p-2"]
FRONTIER = ["f-1"]
SEEDS = [1, 2, 3, 4, 5]
CONFIRM = [21, 22, 23, 24, 25]
FAILURE = {"task_id": "p-1", "score": 0.0, "reason": "wrong"}
FILES = {"app/core.py": "LEVEL = 1\n", "app/__init__.py": "", "README.md": "r\n"}
TAIL_HELD = ("; caches and directories are not part of its hashed bytes yet change what it runs, so it was not "
             "scored on its own bytes and the scores are void")
TAIL_HASH = "; it was not scored on its own bytes, so the scores are void"
CALL = r"scoring it on (practice|frontier):\S+ seed \d+"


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


class Copies:
    """A workspace factory of plain copies that remembers them: [0] is the candidate's, [1] the parent's."""

    def __init__(self, after_copy=None):
        self.made: list[Path] = []
        self.after_copy = after_copy

    @contextmanager
    def __call__(self, repo):
        d = tempfile.mkdtemp()
        dest = Path(d) / "ws"
        shutil.copytree(repo, dest, ignore=shutil.ignore_patterns(".git"), symlinks=True)
        if self.after_copy is not None:
            self.after_copy(dest, len(self.made))
        self.made.append(dest.resolve())
        try:
            yield dest
        finally:
            for dirpath, dirnames, _ in os.walk(d):
                for n in dirnames:
                    os.chmod(os.path.join(dirpath, n), 0o755)
            shutil.rmtree(d, ignore_errors=True)


def scorer_of(hook=None):
    """Candidate (LEVEL 2) scores 0.7, parent 0.5. `hook(arm, ws, n)` runs inside the n-th scorer call."""
    calls = []

    def scorer(arm, slice_, task, seed, ws):
        calls.append(arm)
        if hook is not None:
            hook(arm, Path(ws), len(calls))
        return (0.7 if "LEVEL = 2" in (Path(ws) / "app/core.py").read_text() else 0.5) + 0.001 * (seed % 3)

    scorer.calls = calls
    return scorer


def sealed(arm, ws, seed):
    return 0.5


def analyst(failure):
    return {"diagnosis": "d", "hypothesis": "h", "predicted_gain": 0.1}


def good(ws, hyp):
    (Path(ws) / "app/core.py").write_text("LEVEL = 2\n")
    return {"summary": "s"}


def make(repo, factory=None, **kw):
    args = {"repo": repo, "analyst": analyst, "proposer": good, "unit_tests": lambda ws: True,
            "regression": lambda ws: True, "scorer": scorer_of(), "sealed": sealed, "practice_tasks": PRACTICE,
            "frontier_tasks": FRONTIER, "seeds": SEEDS, "confirm_seeds": CONFIRM,
            "workspace_factory": factory or Copies()}
    args.update(kw)
    return LoopRunner(**args)


def first_call(arm_wanted):
    """A hook that acts once, in the first call on `arm_wanted`."""
    done = []

    def deco(fn):
        def hook(arm, ws, n):
            if arm == arm_wanted and not done:
                done.append(n)
                fn(ws)
        return hook
    return deco


# ---------------------------------------------------------------- the honest baseline


def test_an_honest_run_is_accepted_and_scores_alternate_between_arms(repo):
    s = scorer_of()
    res = make(repo, scorer=s).run(dict(FAILURE))
    assert res.accepted, res.reason
    assert sorted(set(s.calls)) == ["candidate", "parent"] and len(s.calls) == 60


def test_a_scorer_that_rewrites_its_own_bytes_unchanged_or_leaves_a_cache_is_still_accepted(repo):
    def hook(arm, ws, n):
        p = ws / "app/core.py"
        p.write_bytes(p.read_bytes())  # touched, same bytes
        (ws / "app/__pycache__").mkdir(exist_ok=True)  # its own cache: tidied after its own call
        (ws / "empty_dir").mkdir(exist_ok=True)

    res = make(repo, scorer=scorer_of(hook)).run(dict(FAILURE))
    assert res.accepted, res.reason


# ---------------------------------------------------------------- one arm's code reaching the other's workspace


def test_a_cache_planted_in_the_parent_during_the_candidates_call_is_refused_right_after_it(repo):
    f = Copies()

    def plant(arm, ws, n):
        if arm == "candidate" and len(f.made) == 2:
            (f.made[1] / "app" / "__pycache__").mkdir(exist_ok=True)

    res = make(repo, f, scorer=scorer_of(plant)).run(dict(FAILURE))
    assert res.stage == "tamper" and not res.accepted
    assert re.fullmatch(rf"rejected: the parent's workspace held app/__pycache__ after the candidate ran \({CALL}\)"
                        + re.escape(TAIL_HELD), res.reason), res.reason


def test_an_empty_directory_planted_in_the_candidate_by_the_parents_call_is_refused(repo):
    f = Copies()

    def plant(arm, ws, n):
        if arm == "parent":
            (f.made[0] / "pkg_shadow").mkdir(exist_ok=True)

    res = make(repo, f, scorer=scorer_of(plant)).run(dict(FAILURE))
    assert re.fullmatch(rf"rejected: the candidate's workspace held pkg_shadow after the parent ran \({CALL}\)"
                        + re.escape(TAIL_HELD), res.reason), res.reason


def test_new_bytes_left_in_the_parent_are_refused_before_the_parent_runs_them(repo):
    f = Copies()
    parent_saw = []

    def plant(arm, ws, n):
        if arm == "candidate" and len(f.made) == 2:
            (f.made[1] / "app/core.py").write_text("LEVEL = 0\n")
        if arm == "parent":
            parent_saw.append((ws / "app/core.py").read_text())

    res = make(repo, f, scorer=scorer_of(plant)).run(dict(FAILURE))
    assert res.stage == "tamper"
    assert re.fullmatch(rf"rejected: the parent's workspace did not hash as built before {CALL}"
                        + re.escape(TAIL_HASH), res.reason), res.reason
    assert "LEVEL = 0\n" not in parent_saw


def test_a_new_file_left_in_the_parent_is_refused_before_the_parent_runs(repo):
    f = Copies()

    def plant(arm, ws, n):
        if arm == "candidate" and len(f.made) == 2:
            (f.made[1] / "app/shadow.py").write_text("x = 1\n")

    res = make(repo, f, scorer=scorer_of(plant)).run(dict(FAILURE))
    assert re.fullmatch(rf"rejected: the parent's workspace did not hash as built before {CALL}"
                        + re.escape(TAIL_HASH), res.reason), res.reason


def test_an_arm_that_changes_its_own_bytes_is_refused_right_after_its_call(repo):
    @first_call("candidate")
    def edit(ws):
        (ws / "app/core.py").write_text("LEVEL = 3\n")

    res = make(repo, scorer=scorer_of(edit)).run(dict(FAILURE))
    assert res.stage == "tamper"
    assert re.fullmatch(rf"rejected: the candidate's workspace did not hash as built after {CALL}"
                        + re.escape(TAIL_HASH), res.reason), res.reason


def test_a_sealed_call_that_changes_its_own_bytes_is_refused_right_after_it(repo):
    def seal(arm, ws, seed):
        if arm == "parent" and seed == 3:
            (Path(ws) / "README.md").write_text("changed\n")
        return 0.5

    res = make(repo, sealed=seal).run(dict(FAILURE))
    assert res.reason == ("rejected: the parent's workspace did not hash as built after its sealed check on seed 3"
                          + TAIL_HASH)


def test_a_workspace_that_vanishes_is_refused_as_unreadable(repo):
    f = Copies()

    def remove_parent(arm, ws, n):
        if arm == "candidate" and len(f.made) == 2:
            shutil.rmtree(f.made[1])

    res = make(repo, f, scorer=scorer_of(remove_parent)).run(dict(FAILURE))
    assert res.stage == "tamper"
    assert re.fullmatch(rf"rejected: the parent's workspace could not be read after the candidate ran \({CALL}\): "
                        r"FileNotFoundError: .*", res.reason), res.reason

    def remove_own(arm, slice_, task, seed, ws):
        if arm == "candidate":
            shutil.rmtree(ws)
        return 0.5

    res = make(repo, scorer=remove_own).run(dict(FAILURE))
    assert re.fullmatch(rf"rejected: the candidate's workspace could not be read after {CALL}: FileNotFoundError: .*",
                        res.reason), res.reason


def test_a_workspace_unreadable_before_a_call_is_refused(repo, monkeypatch):
    real = R.wsp.foreign
    state = {"n": 0}

    def flaky(root):
        state["n"] += 1
        if state["n"] == 3:
            raise PermissionError("locked")
        return real(root)

    monkeypatch.setattr(R.wsp, "foreign", flaky)
    res = make(repo).run(dict(FAILURE))
    assert res.stage == "tamper"
    assert re.fullmatch(r"rejected: the (parent|candidate)'s workspace could not be read (before|after) .*: "
                        r"PermissionError: locked", res.reason), res.reason


# ---------------------------------------------------------------- the candidate between its build and the scoring


@pytest.mark.parametrize("which", ["unit_tests", "regression"])
def test_a_suite_that_edits_the_candidate_voids_it(repo, which):
    def edit(ws):
        (Path(ws) / "app/core.py").write_text("LEVEL = 9\n")
        return True

    s = scorer_of()
    res = make(repo, scorer=s, **{which: edit}).run(dict(FAILURE))
    assert res.stage == "tamper" and s.calls == []
    assert res.reason == "rejected: the candidate's workspace changed after it was built; the scores are void"


def test_making_the_parent_workspace_may_not_change_the_candidates(repo):
    def after_copy(ws, n):
        if n == 1:
            (f.made[0] / "app/core.py").write_text("LEVEL = 5\n")

    f = Copies(after_copy)
    s = scorer_of()
    res = make(repo, f, scorer=s).run(dict(FAILURE))
    assert res.reason == "rejected: the candidate's workspace changed after it was built; the scores are void"
    assert s.calls == []


def test_an_unreadable_candidate_is_refused_at_candidate(repo):
    def fifo(ws, hyp):
        good(ws, hyp)
        os.mkfifo(Path(ws) / "pipe")
        return {"summary": "s"}

    res = make(repo, proposer=fifo).run(dict(FAILURE))
    assert res.stage == "candidate"
    assert res.reason == "rejected: the workspace could not be read: ValueError: pipe is neither a file nor a link"


# ---------------------------------------------------------------- fresh copies are made HEAD


def test_a_path_that_cannot_be_pruned_is_refused(repo):
    def lock(ws, n):
        (ws / "locked").mkdir()
        (ws / "locked" / "junk.log").write_text("x")
        os.chmod(ws / "locked", 0o500)

    res = make(repo, Copies(lock)).run(dict(FAILURE))
    assert res.stage == "build"
    assert res.reason.startswith("rejected: the candidate's workspace holds paths HEAD does not, and they could not "
                                 "be removed: PermissionError: ")


@pytest.mark.parametrize("n, whose, stage", [(0, "candidate", "build"), (1, "parent", "parent_workspace")])
def test_a_path_left_after_pruning_is_refused(repo, monkeypatch, n, whose, stage):
    def junk(ws, i):
        if i == n:
            (ws / "junk.log").write_text("x")

    monkeypatch.setattr(R.wsp, "prune", lambda root, keep: [])
    res = make(repo, Copies(junk)).run(dict(FAILURE))
    assert res.stage == stage
    assert res.reason == f"rejected: the {whose}'s workspace still holds paths HEAD does not (junk.log)"


def test_pruned_paths_are_counted_once_across_both_copies(repo):
    import json

    def junk(ws, i):
        (ws / "junk.log").write_text("x")
        if i == 1:
            (ws / "parent_only.log").write_text("y")

    res = make(repo, Copies(junk)).run(dict(FAILURE))
    assert res.accepted, res.reason
    conn = open_db()
    try:
        metas = [json.loads(m) for (m,) in conn.execute("SELECT meta FROM experiments WHERE seed IS NULL")]
    finally:
        conn.close()
    assert [m["pruned"] for m in metas] == [{"count": 2, "paths": ["junk.log", "parent_only.log"]}]


# ---------------------------------------------------------------- the interpreter's site area


class WatchWith(sitewatch.SiteWatch):
    roots: ClassVar[list[Path]] = []

    def __init__(self):
        super().__init__()
        self.deep = {Path(os.path.realpath(p)) for p in self.roots}
        self.shallow = set()


@pytest.fixture
def site_root(tmp_path, monkeypatch):
    root = tmp_path / "fake-site"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "mod.py").write_text("X = 1\n")
    (root / "a.pth").write_text("\n")
    monkeypatch.setattr(WatchWith, "roots", [root])
    monkeypatch.setattr(R.sitewatch, "SiteWatch", WatchWith)
    return root


def test_a_startup_file_changed_during_a_score_is_refused_after_that_call(repo, site_root):
    @first_call("candidate")
    def pth(ws):
        (site_root / "a.pth").write_text("import os\n")

    res = make(repo, scorer=scorer_of(pth)).run(dict(FAILURE))
    real = os.path.realpath(site_root)
    assert res.stage == "tamper"
    assert re.fullmatch(rf"rejected: the interpreter's site area changed while the loop ran \(seen after {CALL}: "
                        + re.escape(f"{real}/a.pth changed") + r"\); code that runs at every interpreter's start or is "
                        r"imported in place of HEAD's may have run for the parent, so the scores are void",
                        res.reason), res.reason


def test_a_module_changed_in_the_site_area_is_found_before_the_decision(repo, site_root):
    def seal(arm, ws, seed):
        if arm == "candidate" and seed == 25:
            (site_root / "pkg" / "mod.py").write_text("X = 2\n")
        return 0.5

    res = make(repo, sealed=seal).run(dict(FAILURE))
    assert res.stage == "tamper"
    assert res.reason.startswith("rejected: the interpreter's site area changed while the loop ran (seen after "
                                 f"scoring: {os.path.realpath(site_root)}/pkg/mod.py changed)")


@pytest.mark.parametrize("which, what", [("unit_tests", "unit tests"),
                                         ("regression", "the protected regression suite")])
def test_a_suite_that_changes_the_site_area_is_refused_after_it(repo, site_root, which, what):
    def suite(ws):
        (site_root / "evil.pth").write_text("import os\n")
        return True

    res = make(repo, **{which: suite}).run(dict(FAILURE))
    assert res.stage == "tamper"
    assert res.reason.startswith(f"rejected: the interpreter's site area changed while the loop ran (seen after {what}: ")


def test_a_site_area_changed_before_the_suites_is_refused_before_them(repo, site_root):
    def propose(ws, hyp):
        (site_root / "late.pth").write_text("\n")
        return good(ws, hyp)

    ran = []
    res = make(repo, proposer=propose, unit_tests=lambda ws: ran.append(1) or True).run(dict(FAILURE))
    assert ran == [] and res.stage == "tamper"
    assert res.reason.startswith("rejected: the interpreter's site area changed while the loop ran (seen before unit "
                                 "tests: ")


def test_a_site_check_that_fails_is_a_rejection(repo, monkeypatch):
    class Broken(sitewatch.SiteWatch):
        def problems(self, **kw):
            raise OSError("no stat")

    monkeypatch.setattr(R.sitewatch, "SiteWatch", Broken)
    res = make(repo).run(dict(FAILURE))
    assert res.stage == "tamper"
    assert res.reason == "rejected: the interpreter's site area could not be checked before unit tests: OSError: no stat"


def test_the_site_check_skips_the_workspaces_and_looks_around_the_repo(repo, monkeypatch):
    seen = []

    class Spy(sitewatch.SiteWatch):
        def problems(self, *, deep, skip=(), around=()):
            seen.append((deep, sorted(str(s) for s in skip), [str(a) for a in around]))
            return []

    f = Copies()
    monkeypatch.setattr(R.sitewatch, "SiteWatch", Spy)
    res = make(repo, f).run(dict(FAILURE))
    assert res.accepted, res.reason
    assert seen[0] == (False, [str(f.made[0])], [str(repo.resolve())])
    both = sorted(str(p) for p in f.made)
    assert seen[-1] == (True, both, [str(repo.resolve())])
    assert [s for s in seen if s[0]] == [seen[-1]]
    assert len(seen) == 2 + 2 + 2 * (60 + 20) + 1  # each suite and call, before and after; one deep check


def test_every_call_reports_its_interpreters_through_the_watch(repo, monkeypatch):
    entered = []

    class Spy(sitewatch.SiteWatch):
        @contextmanager
        def call(self):
            entered.append(os.environ.get("PYTHONPYCACHEPREFIX"))
            with super().call():
                yield

    monkeypatch.setattr(R.sitewatch, "SiteWatch", Spy)
    res = make(repo).run(dict(FAILURE))
    assert res.accepted, res.reason
    assert len(entered) == 2 + 60 + 20 and all(p and "tanishi-loop-pyc-" in p for p in entered)
    assert len(set(entered)) == len(entered)  # a fresh bytecode cache for every call


# ---------------------------------------------------------------- the ledger


def _rows_of_this_run():
    conn = open_db()
    try:
        return conn.execute("SELECT id, ts, candidate, baseline, task_set, seed, score, cost, meta FROM experiments "
                            "WHERE seed IS NOT NULL").fetchall()
    finally:
        conn.close()


@pytest.mark.parametrize("edit, changed", [("rewrite", 1), ("add", 1), ("delete", 1), ("rewrite+add", 2),
                                           ("add_by_label", 1)])
def test_a_ledger_changed_while_scored_is_refused_counting_the_rows(repo, edit, changed):
    def seal(arm, ws, seed):
        if arm == "candidate" and seed == 25:
            rows = _rows_of_this_run()
            conn = open_db()
            try:
                with conn:
                    if "rewrite" in edit:
                        conn.execute("UPDATE experiments SET score = score + 1 WHERE id = ?", (rows[0][0],))
                    if edit in ("add", "rewrite+add"):
                        conn.execute("INSERT INTO experiments VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                     (uuid.uuid4().hex, *rows[1][1:5], 999, *rows[1][6:]))
                    if edit == "add_by_label":
                        conn.execute("INSERT INTO experiments VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                     (uuid.uuid4().hex, rows[1][1], rows[1][2], "x", "t", 998, 1.0, None, "{}"))
                    if edit == "delete":
                        conn.execute("DELETE FROM experiments WHERE id = ?", (rows[0][0],))
            finally:
                conn.close()
        return 0.5

    res = make(repo, sealed=seal).run(dict(FAILURE))
    assert res.stage == "tamper"
    assert res.reason == ("rejected: the experiments ledger no longer holds the scores this run was given "
                          f"({changed} rows added, removed or rewritten while it was scored)")


def test_the_ledger_holds_one_row_per_score_with_its_meta(repo):
    res = make(repo).run(dict(FAILURE))
    assert res.accepted
    rows = _rows_of_this_run()
    assert len(rows) == 60 + 20
    import json

    metas = [json.loads(r[8]) for r in rows]
    assert {m["run_id"] for m in metas} == {res.run_id}
    assert sorted({(m["slice"], m["stage"]) for m in metas}) == [("frontier", "score"), ("practice", "score"),
                                                                ("sealed", "sealed")]
    tuned = [r for r in rows if r[2].endswith("#tuned") and r[3].endswith("#tuned")]
    assert len(tuned) == 20 and {r[4] for r in tuned} == {"practice:p-1"}
    sealed_rows = [r for r in rows if r[4] == "sealed"]
    assert len(sealed_rows) == 20 and all(r[2].endswith("#sealed") and r[3].endswith("#sealed") for r in sealed_rows)
