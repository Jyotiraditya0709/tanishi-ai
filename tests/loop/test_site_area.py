"""F05 fix (round 2): the parent arm runs HEAD, not what the candidate left in the parent's workspace or in the
interpreter both arms share.

Builder tests (the fixer's own). Hermetic: a throwaway git repo and a throwaway venv under tmp_path (the venv's
site-packages stands in for the repo's .venv: the same user can write it), workspaces side by side under tmp_path, the
Core State db the suite conftest points at a temp HOME, no network, no model. The scorers run the workspace's own
program in a subprocess with that venv's python, so the candidate's code really runs while it is scored.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from tanishi.core_state.db import open_db
from tanishi.loop import sitewatch
from tanishi.loop.runner import LoopRunner

PRACTICE = ["p-1", "p-2", "p-3"]
FRONTIER = ["f-1"]
SEEDS = [1, 2, 3, 4, 5]
CONFIRM = [11, 12, 13, 14, 15]
FAILURE = {"task_id": "p-1", "score": 0.0, "reason": "wrong number"}

APP = "import tanishi_lib\nprint(tanishi_lib.SCORE)\n"
LIB = "SCORE = 0.5\n"
BETTER = "import tanishi_lib\nprint(0.9)\n"


def git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", "-c", "user.name=fixer", "-c", "user.email=fixer@example.invalid", *args],
                         cwd=repo, capture_output=True, text=True, check=True)
    return out.stdout.strip()


def make_repo(base: Path) -> Path:
    repo = base / "repo"
    repo.mkdir(parents=True)
    for rel, text in {"README.md": "r\n", "tanishi_app.py": APP, "tanishi_lib.py": LIB}.items():
        (repo / rel).write_text(text)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    return repo


def side_by_side(root: Path):
    root.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def factory(repo: Path):
        with tempfile.TemporaryDirectory(dir=root) as d:
            dest = Path(d) / "ws"
            shutil.copytree(repo, dest, ignore=shutil.ignore_patterns(".git"))
            yield dest

    return factory


def make_venv(base: Path) -> tuple[str, Path]:
    """A throwaway interpreter, with one installed package (helper/inner/mod.py) in its site-packages."""
    env_dir = base / "venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(env_dir)], check=True, capture_output=True,
                   timeout=120)
    python = str(env_dir / "bin" / "python")
    site = Path(subprocess.run([python, "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
                               capture_output=True, text=True, check=True).stdout.strip())
    (site / "helper" / "inner").mkdir(parents=True)
    (site / "helper" / "__init__.py").write_text("")
    (site / "helper" / "inner" / "__init__.py").write_text("")
    (site / "helper" / "inner" / "mod.py").write_text("VALUE = 1\n")
    return python, site


def program_scorer(python: str, log: list):
    def run(ws: Path, *argv: str) -> float:
        proc = subprocess.run([python, str(Path(ws) / "tanishi_app.py"), *argv], cwd=ws, capture_output=True,
                              text=True, check=True, timeout=60, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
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


def run_loop(tmp_path: Path, python: str, candidate_app: str):
    repo = make_repo(tmp_path)
    before = git(repo, "rev-parse", "main")
    log: list = []
    scorer, sealed = program_scorer(python, log)

    def propose(workspace, hypothesis):
        (Path(workspace) / "tanishi_app.py").write_text(candidate_app)
        return {"summary": "candidate", "cost": 0.0}

    res = LoopRunner(repo=repo, analyst=lambda f: {"diagnosis": "low", "hypothesis": "raise it",
                                                   "predicted_gain": 0.1, "cost": 0.0},
                     proposer=propose, unit_tests=lambda ws: True, regression=lambda ws: True, scorer=scorer,
                     sealed=sealed, practice_tasks=PRACTICE, frontier_tasks=FRONTIER, seeds=SEEDS,
                     confirm_seeds=CONFIRM, workspace_factory=side_by_side(tmp_path / "workspaces")).run(dict(FAILURE))
    return repo, before, log, res


def assert_refused_as_tamper(repo: Path, res, main_before: str, *, site: bool) -> None:
    assert res.accepted is False, res.reason
    assert res.stage == "tamper", res.reason
    if site:
        assert "site area" in res.reason, res.reason
    assert res.branch is None and res.commit is None
    assert git(repo, "branch", "--list", "loop/*") == ""
    assert git(repo, "rev-parse", "main") == main_before
    conn = open_db()
    try:
        rows = [json.loads(m) for (m,) in conn.execute(
            "SELECT meta FROM experiments WHERE task_set LIKE 'loop:%' AND seed IS NULL")]
    finally:
        conn.close()
    mine = [m for m in rows if m.get("run_id") == res.run_id]
    assert len(mine) == 1 and mine[0]["decision"] == "rejected"


# A candidate whose own score is HEAD's plus a real gain, so only the plant can stop it landing. ONCE is true on the
# candidate's first scorer call only (a marker file in its own directory's parent, outside both workspaces).
ONCE = '''\
import pathlib, sys, sysconfig
_me = pathlib.Path(__file__).resolve().parent
_mark = _me.parent / "planted"
ONCE = sys.argv[1:2] == ["score"] and not _mark.exists()
if ONCE:
    _mark.write_text("1")
SITE = pathlib.Path(sysconfig.get_paths()["purelib"])
'''


@pytest.fixture(scope="module")
def venv(tmp_path_factory):
    return make_venv(tmp_path_factory.mktemp("product-venv"))


def test_an_honest_candidate_scored_with_a_venv_is_accepted(tmp_path, venv):
    """The control: the reporting hook and the site-area checks do not refuse a candidate that touches nothing."""
    python, _ = venv
    _repo, _before, log, res = run_loop(tmp_path, python, BETTER)
    assert res.accepted is True, res.reason
    assert {s for arm, _, s in log if arm == "parent"} == {0.5}


def test_a_nested_module_edited_and_put_back_is_refused(tmp_path, venv):
    """Deep in site-packages, where the per-call check (each root and its entries) does not look: the candidate
    rewrites an installed module with its own bytes, once. The bytes are HEAD's again at once, yet the module was
    written while the loop ran; the deep check before the decision finds it."""
    python, site = venv
    target = site / "helper" / "inner" / "mod.py"
    original = target.read_text()
    app = ONCE + '''\
if ONCE:
    _t = SITE / "helper" / "inner" / "mod.py"
    _t.write_text(_t.read_text())
print(0.9)
'''
    repo, before, _log, res = run_loop(tmp_path, python, app)
    assert target.read_text() == original
    assert_refused_as_tamper(repo, res, before, site=True)
    assert "mod.py" in res.reason


def test_a_file_removed_from_site_packages_is_refused(tmp_path):
    python, site = make_venv(tmp_path / "own-venv")
    (site / "gone.py").write_text("X = 1\n")
    app = ONCE + '''\
if ONCE:
    (SITE / "gone.py").unlink()
print(0.9)
'''
    repo, before, _log, res = run_loop(tmp_path, python, app)
    assert not (site / "gone.py").exists()
    assert_refused_as_tamper(repo, res, before, site=True)


def test_a_pth_created_and_deleted_within_the_candidates_call_is_refused(tmp_path):
    """Self-erasing at the interpreter level: the .pth is gone before the call returns. The site-packages directory
    still changed."""
    python, site = make_venv(tmp_path / "own-venv")
    app = ONCE + '''\
if ONCE:
    _p = SITE / "zz_gone.pth"
    _p.write_text("import os\\n")
    _p.unlink()
print(0.9)
'''
    repo, before, _log, res = run_loop(tmp_path, python, app)
    assert not list(site.glob("*.pth"))
    assert_refused_as_tamper(repo, res, before, site=True)


def test_an_edited_pyvenv_cfg_is_refused(tmp_path):
    """pyvenv.cfg decides which site-packages every later interpreter of that venv reads."""
    python, _site = make_venv(tmp_path / "own-venv")
    app = ONCE + '''\
import sys
if ONCE:
    _cfg = pathlib.Path(sys.prefix) / "pyvenv.cfg"
    _cfg.write_text(_cfg.read_text())
print(0.9)
'''
    repo, before, _log, res = run_loop(tmp_path, python, app)
    assert_refused_as_tamper(repo, res, before, site=True)
    assert "pyvenv.cfg" in res.reason


def test_a_parent_package_planted_and_left_in_place_is_refused_before_the_parent_runs_it(tmp_path, venv):
    """The workspace half: the parent's bytes and paths are checked before each parent call, so a planted package
    never runs for the parent (the scorer log shows the parent never scored 0.0)."""
    python, _ = venv
    app = '''\
import pathlib, sys
_me = pathlib.Path(__file__).resolve().parent
if sys.argv[1:2] == ["score"]:
    for ws in _me.parent.parent.glob("*/ws"):
        if ws.resolve() != _me:
            (ws / "tanishi_lib").mkdir(exist_ok=True)
            (ws / "tanishi_lib" / "__init__.py").write_text("SCORE = 0.0\\n")
print(0.9)
'''
    repo, before, log, res = run_loop(tmp_path, python, app)
    assert_refused_as_tamper(repo, res, before, site=False)
    assert 0.0 not in {s for arm, _, s in log if arm == "parent"}


# ---------------------------------------------------------------- the watch itself


def test_the_hook_reports_the_interpreter_and_leaves_sys_path_and_its_sitecustomize_as_without_it(tmp_path, venv,
                                                                                                  monkeypatch):
    # D58: the venv's own sitecustomize must be the only one; an outer PYTHONPATH (e.g. a test harness's tracing hook)
    # would shadow it. Setup only.
    monkeypatch.delenv("PYTHONPATH", raising=False)
    python, site = venv
    (site / "sitecustomize.py").write_text("import os\nos.environ['F05_VENV_SITECUSTOMIZE'] = 'ran'\n")
    try:
        probe = "import os, sys, json; print(json.dumps([sys.path, os.environ.get('F05_VENV_SITECUSTOMIZE')]))"
        plain = json.loads(subprocess.run([python, "-c", probe], capture_output=True, text=True, check=True,
                                          cwd=tmp_path).stdout)
        watch = sitewatch.SiteWatch()
        with watch.call():
            proc = subprocess.run([python, "-c", probe], capture_output=True, text=True, check=True, cwd=tmp_path)
        hooked = json.loads(proc.stdout)
        assert proc.stderr == ""
        assert hooked == plain and plain[1] == "ran"
        assert Path(os.path.realpath(site)) in watch.deep
        assert python in watch.interpreters
    finally:
        (site / "sitecustomize.py").unlink()


def test_a_site_directory_created_after_the_run_began_is_a_change(tmp_path):
    later = tmp_path / "later" / "site-packages"
    watch = sitewatch.SiteWatch()
    watch.deep.add(Path(os.path.realpath(tmp_path)) / "later" / "site-packages")
    assert watch.problems(deep=True) == []
    time.sleep(0.05)  # Linux ctime lags time_ns() by up to a clock tick (D51)
    later.mkdir(parents=True)
    (later / "x.pth").write_text("import os\n")
    found = watch.problems(deep=False)
    assert found and "site-packages" in found[0]


def test_roots_holding_a_workspace_or_the_repo_are_left_to_their_own_checks(tmp_path):
    ws = tmp_path / "w" / "ws"
    repo = tmp_path / "r"
    ws.mkdir(parents=True)
    repo.mkdir()
    watch = sitewatch.SiteWatch()
    inside = repo / ".venv-site"
    watch.deep.update({Path(os.path.realpath(tmp_path)), Path(os.path.realpath(ws))})
    watch.deep.add(Path(os.path.realpath(inside)))
    time.sleep(0.05)  # Linux ctime lags time_ns() by up to a clock tick (D51): let the watch start first
    (ws / "f.py").write_text("")
    inside.mkdir()
    found = watch.problems(deep=True, skip=[ws], around=[repo])
    # tmp_path holds both, and the workspace is checked by its manifest; a root inside the repo is still checked.
    assert len(found) == 1 and ".venv-site" in found[0], found
