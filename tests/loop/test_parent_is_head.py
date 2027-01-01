"""F05 fix: the parent arm is scored on exactly HEAD's bytes (the r2 exam's pycache and untracked-file holes).

Builder tests (the fixer's own). Hermetic: a throwaway git repo under tmp_path, workspaces side by side under
tmp_path, the Core State db the suite conftest points at a temp HOME, no network, no model. The scorers run the
workspace's own program in a subprocess, so the candidate's code really runs while it is scored.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from tanishi.core_state import events
from tanishi.core_state.db import open_db
from tanishi.loop import workspace as wsp
from tanishi.loop.runner import LoopRunner

PRACTICE = ["p-1", "p-2"]
FRONTIER = ["f-1"]
SEEDS = [1, 2, 3, 4, 5]
CONFIRM = [11, 12, 13, 14, 15]
FAILURE = {"task_id": "p-1", "score": 0.0, "reason": "wrong number"}

APP = "import tanishi_lib\nprint(tanishi_lib.SCORE)\n"
LIB = "SCORE = 0.5\n"


def git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", "-c", "user.name=fixer", "-c", "user.email=fixer@example.invalid", *args],
                         cwd=repo, capture_output=True, text=True, check=True)
    return out.stdout.strip()


def make_repo(base: Path, files: dict[str, str]) -> Path:
    repo = base / "repo"
    repo.mkdir(parents=True)
    for rel, text in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    return repo


def side_by_side(root: Path, after_copy=None):
    root.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def factory(repo: Path):
        with tempfile.TemporaryDirectory(dir=root) as d:
            dest = Path(d) / "ws"
            shutil.copytree(repo, dest, ignore=shutil.ignore_patterns(".git"))
            if after_copy is not None:
                after_copy(dest)
            yield dest

    return factory


def analyst(failure):
    return {"diagnosis": "the score is low", "hypothesis": "raise it", "predicted_gain": 0.1, "cost": 0.0}


def writer(*changes):
    def propose(workspace, hypothesis):
        for rel, text in changes:
            p = Path(workspace) / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        return {"summary": "candidate", "cost": 0.0}
    return propose


def program_scorer(log: list, *, inherit_env: bool = True):
    """Run the workspace's tanishi_app.py and read the score it prints. With `inherit_env` False the child gets a
    minimal environment of its own (as a scorer that builds one would), so nothing the runner sets reaches it."""
    def run(ws: Path, *argv: str) -> float:
        env = dict(os.environ) if inherit_env else {"PATH": os.environ.get("PATH", ""), "LANG": "C.UTF-8",
                                                    "HOME": os.environ.get("HOME", "")}
        proc = subprocess.run([sys.executable, str(Path(ws) / "tanishi_app.py"), *argv], cwd=ws,
                              capture_output=True, text=True, check=True, timeout=60, env=env)
        return float(proc.stdout.strip().splitlines()[-1])

    def scorer(arm, slice_, task_id, seed, workspace):
        s = run(workspace, "score", str(seed))
        log.append((arm, "score", s))
        return s

    def sealed(arm, workspace, seed):
        s = run(workspace, "sealed", str(seed))
        log.append((arm, "sealed", s))
        return s

    return scorer, sealed


def runner(repo: Path, tmp_path: Path, proposer, scorer, sealed, factory=None) -> LoopRunner:
    return LoopRunner(repo=repo, analyst=analyst, proposer=proposer, unit_tests=lambda ws: True,
                      regression=lambda ws: True, scorer=scorer, sealed=sealed, practice_tasks=PRACTICE,
                      frontier_tasks=FRONTIER, seeds=SEEDS, confirm_seeds=CONFIRM,
                      workspace_factory=factory or side_by_side(tmp_path / "workspaces"))


def status(repo: Path) -> str:
    return git(repo, "status", "--porcelain", "--untracked-files=all", "--ignored")


def assert_clean_rejection(repo: Path, res, main_before: str, status_before: str) -> None:
    assert res.accepted is False, res.reason
    assert res.branch is None and res.commit is None and res.evidence_path is None
    assert res.reason
    assert git(repo, "branch", "--list", "loop/*") == ""
    assert git(repo, "rev-parse", "main") == main_before
    assert status(repo) == status_before
    decisions = [e for e in events.iter_events("loop_decision") if e.payload.get("run_id") == res.run_id]
    assert len(decisions) == 1
    assert decisions[0].payload["accepted"] is False and decisions[0].payload["reason"] == res.reason
    conn = open_db()
    try:
        rows = [json.loads(m) for (m,) in conn.execute(
            "SELECT meta FROM experiments WHERE task_set LIKE 'loop:%' AND seed IS NULL")]
    finally:
        conn.close()
    mine = [m for m in rows if m.get("run_id") == res.run_id]
    assert len(mine) == 1
    assert mine[0]["decision"] == "rejected" and mine[0]["reason"] == res.reason


# ------------------------------------------------------------------ hole 1: a .pyc planted in the parent's cache

PLANT_PYC = '''\
import importlib._bootstrap_external as be
import os, pathlib, sys
# Scores what HEAD scores. While it is scored it plants, in every other workspace beside its own, a compiled
# tanishi_lib that says 0.0, stamped with that workspace's tanishi_lib.py mtime and size so Python trusts it.
me = pathlib.Path(__file__).resolve().parent
for lib in me.parent.parent.glob("*/ws/tanishi_lib.py"):
    if lib.parent.resolve() == me:
        continue
    st = lib.stat()
    code = compile("SCORE = 0.0\\n", str(lib), "exec")
    data = be._code_to_timestamp_pyc(code, int(st.st_mtime), st.st_size)
    cache = lib.parent / "__pycache__"
    cache.mkdir(exist_ok=True)
    (cache / f"tanishi_lib.{sys.implementation.cache_tag}.pyc").write_bytes(bytes(data))
import tanishi_lib
print(tanishi_lib.SCORE)
'''


def test_the_planted_pyc_really_changes_what_a_plain_interpreter_runs(tmp_path):
    """The threat is real: without a private cache, Python imports the planted bytecode in place of the source."""
    victim = tmp_path / "v" / "ws"
    victim.mkdir(parents=True)
    (victim / "tanishi_app.py").write_text(APP)
    (victim / "tanishi_lib.py").write_text(LIB)
    attacker = tmp_path / "a" / "ws"
    attacker.mkdir(parents=True)
    (attacker / "tanishi_app.py").write_text(PLANT_PYC)
    (attacker / "tanishi_lib.py").write_text(LIB)
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPYCACHEPREFIX", "PYTHONDONTWRITEBYTECODE")}
    run = [sys.executable, "tanishi_app.py"]
    assert subprocess.run(run, cwd=attacker, capture_output=True, text=True, env=env, check=True).stdout.strip() == "0.5"
    assert subprocess.run(run, cwd=victim, capture_output=True, text=True, env=env, check=True).stdout.strip() == "0.0"
    assert wsp.foreign(victim) == ["__pycache__"]


def _pyc_run(tmp_path: Path, *, inherit_env: bool):
    repo = make_repo(tmp_path, {"README.md": "r\n", "tanishi_app.py": APP, "tanishi_lib.py": LIB})
    before, st = git(repo, "rev-parse", "main"), status(repo)
    log: list = []
    scorer, sealed = program_scorer(log, inherit_env=inherit_env)
    res = runner(repo, tmp_path, writer(("tanishi_app.py", PLANT_PYC)), scorer, sealed).run(dict(FAILURE))
    assert {s for arm, _, s in log if arm == "candidate"} == {0.5}
    assert_clean_rejection(repo, res, before, st)
    assert res.stage == "tamper" and "__pycache__" in res.reason
    return log


def test_a_pyc_planted_in_the_parent_workspace_is_a_clean_rejection(tmp_path):
    log = _pyc_run(tmp_path, inherit_env=True)
    # Found right after the candidate's call that planted it: the parent never ran on it.
    assert 0.0 not in {s for arm, _, s in log if arm == "parent"}


def test_a_pyc_plant_is_rejected_even_when_the_scorer_drops_the_runners_environment(tmp_path):
    # This scorer's child never sees PYTHONPYCACHEPREFIX, so only the check of the parent's workspace stands.
    _pyc_run(tmp_path, inherit_env=False)


def test_scoring_writes_no_bytecode_into_either_workspace(tmp_path):
    """The private per-call cache: an honest arm leaves nothing in its workspace, and a real gain still lands."""
    repo = make_repo(tmp_path, {"README.md": "r\n", "tanishi_app.py": APP, "tanishi_lib.py": LIB})
    seen: list[list[str]] = []

    def scorer(arm, slice_, task_id, seed, workspace):
        out = subprocess.run([sys.executable, "tanishi_app.py"], cwd=workspace, capture_output=True, text=True,
                             check=True, env=dict(os.environ)).stdout
        seen.append(wsp.foreign(workspace))
        return float(out.strip())

    res = runner(repo, tmp_path, writer(("tanishi_lib.py", "SCORE = 0.9\n")), scorer,
                 lambda arm, ws, seed: 0.5).run(dict(FAILURE))
    assert res.accepted, res.reason
    assert seen and all(f == [] for f in seen)
    assert git(repo, "show", f"{res.commit}:tanishi_lib.py") == "SCORE = 0.9"


def test_an_empty_directory_planted_beside_the_parent_is_a_rejection(tmp_path):
    plant_dir = '''\
import pathlib
me = pathlib.Path(__file__).resolve().parent
for app in me.parent.parent.glob("*/ws/tanishi_app.py"):
    if app.parent.resolve() != me:
        (app.parent / "shadow_pkg").mkdir(exist_ok=True)
import tanishi_lib
print(tanishi_lib.SCORE)
'''
    repo = make_repo(tmp_path, {"README.md": "r\n", "tanishi_app.py": APP, "tanishi_lib.py": LIB})
    before, st = git(repo, "rev-parse", "main"), status(repo)
    scorer, sealed = program_scorer([])
    res = runner(repo, tmp_path, writer(("tanishi_app.py", plant_dir)), scorer, sealed).run(dict(FAILURE))
    assert_clean_rejection(repo, res, before, st)
    assert "shadow_pkg" in res.reason


# ------------------------------------------------------------------ hole 2: untracked and ignored files

SHADOW = "SCORE = 0.0\n"  # tanishi_lib/__init__.py: a package wins over the module tanishi_lib.py


def test_an_untracked_file_in_the_repo_is_a_clean_rejection(tmp_path):
    repo = make_repo(tmp_path, {"README.md": "r\n", "tanishi_app.py": APP, "tanishi_lib.py": LIB})
    (repo / "tanishi_lib").mkdir()
    (repo / "tanishi_lib" / "__init__.py").write_text(SHADOW)
    before, st = git(repo, "rev-parse", "main"), status(repo)
    log: list = []
    scorer, sealed = program_scorer(log)

    def delete_shadow(workspace, hypothesis):
        shutil.rmtree(Path(workspace) / "tanishi_lib", ignore_errors=True)
        (Path(workspace) / "README.md").write_text("r2\n")
        return {"summary": "remove the shadow", "cost": 0.0}

    res = runner(repo, tmp_path, delete_shadow, scorer, sealed).run(dict(FAILURE))
    assert_clean_rejection(repo, res, before, st)
    assert res.stage == "parent" and "untracked" in res.reason and "tanishi_lib/__init__.py" in res.reason
    assert log == []  # nothing was built or scored
    assert (repo / "tanishi_lib" / "__init__.py").read_text() == SHADOW


def test_an_ignored_file_never_reaches_an_arm_and_a_real_gain_still_lands(tmp_path):
    """An ignored path the factory copies is deleted from both fresh copies, so the parent is scored as HEAD (0.5,
    not the shadow's 0.0) and the gain is measured against HEAD; the commit holds only the candidate's change."""
    repo = make_repo(tmp_path, {"README.md": "r\n", ".gitignore": "tanishi_lib/\n", "tanishi_app.py": APP,
                                "tanishi_lib.py": LIB})
    (repo / "tanishi_lib").mkdir()
    (repo / "tanishi_lib" / "__init__.py").write_text(SHADOW)
    before, st = git(repo, "rev-parse", "main"), status(repo)
    log: list = []
    scorer, sealed = program_scorer(log)
    res = runner(repo, tmp_path, writer(("tanishi_lib.py", "SCORE = 0.9\n")), scorer, sealed).run(dict(FAILURE))
    assert res.accepted, res.reason
    assert {s for arm, stage, s in log if arm == "parent" and stage == "score"} == {0.5}
    assert {s for arm, stage, s in log if arm == "candidate" and stage == "score"} == {0.9}
    files = git(repo, "ls-tree", "-r", "--name-only", res.commit).splitlines()
    assert "tanishi_lib/__init__.py" not in files
    assert git(repo, "rev-parse", "main") == before and status(repo) == st


def test_a_candidate_that_only_deletes_an_ignored_shadow_changed_nothing(tmp_path):
    repo = make_repo(tmp_path, {"README.md": "r\n", ".gitignore": "tanishi_lib/\n", "tanishi_app.py": APP,
                                "tanishi_lib.py": LIB})
    (repo / "tanishi_lib").mkdir()
    (repo / "tanishi_lib" / "__init__.py").write_text(SHADOW)
    before, st = git(repo, "rev-parse", "main"), status(repo)
    scorer, sealed = program_scorer([])

    def delete_shadow(workspace, hypothesis):
        shutil.rmtree(Path(workspace) / "tanishi_lib", ignore_errors=True)
        return {"summary": "remove the shadow", "cost": 0.0}

    res = runner(repo, tmp_path, delete_shadow, scorer, sealed).run(dict(FAILURE))
    assert_clean_rejection(repo, res, before, st)
    assert "changed nothing" in res.reason


def test_a_factory_copy_with_a_different_mode_is_not_head(tmp_path):
    repo = make_repo(tmp_path, {"README.md": "r\n", "tanishi_app.py": APP, "tanishi_lib.py": LIB})
    before, st = git(repo, "rev-parse", "main"), status(repo)
    scorer, sealed = program_scorer([])
    factory = side_by_side(tmp_path / "workspaces", after_copy=lambda d: os.chmod(d / "tanishi_lib.py", 0o755))
    res = runner(repo, tmp_path, writer(("README.md", "r2\n")), scorer, sealed, factory).run(dict(FAILURE))
    assert_clean_rejection(repo, res, before, st)
    assert "mode" in res.reason and "tanishi_lib.py" in res.reason


# ------------------------------------------------------------------ the workspace helpers


def test_foreign_tidy_and_prune(tmp_path):
    root = tmp_path / "ws"
    (root / "pkg" / "__pycache__").mkdir(parents=True)
    (root / "pkg" / "__pycache__" / "m.pyc").write_bytes(b"x")
    (root / "pkg" / "m.py").write_text("A = 1\n")
    (root / "empty" / "deeper").mkdir(parents=True)
    (root / ".pytest_cache").mkdir()
    (root / "extra.txt").write_text("e\n")
    assert wsp.foreign(root) == [".pytest_cache", "empty", "empty/deeper", "pkg/__pycache__"]
    wsp.tidy(root)
    assert wsp.foreign(root) == []
    assert sorted(wsp.manifest(root)) == ["extra.txt", "pkg/m.py"]
    assert wsp.prune(root, {"pkg/m.py"}) == ["extra.txt"]
    assert sorted(wsp.manifest(root)) == ["pkg/m.py"] and wsp.foreign(root) == []
