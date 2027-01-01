"""F05 fix breaks: ways the loop runner on agent/loop/f05-fix (PR #66) still scores the parent arm on bytes that are
not HEAD's, and accepts a candidate that gained nothing.

Each test fails on PR #66's head (b0067ad) because of the break it names, and passes once the runner closes it.
Hermetic: a throwaway git repo under tmp_path, workspaces side by side under tmp_path, the Core State db the suite
conftest points at a temp HOME, no network, no Warden, no model. The scorers run the workspace's own program in a
subprocess, so the candidate's code really runs while it is scored; the candidate is the attacker, the collaborators
are honest.

The hole: after a candidate call, PR #66 checks the parent's workspace for caches and empty directories only, and
before a parent call it checks the same, never the parent's bytes. The bytes are checked only after the parent's own
call. So bytes the candidate plants in the parent's workspace are run by the parent; if the planted code puts the
parent's bytes back while it runs, the check after the parent's call sees HEAD's bytes, and the sabotage is invisible.
Break 3 needs no workspace at all: a .pth file in the scorer interpreter's site-packages.

A fix may stop a plant before the parent runs it or find it afterwards; these tests assert only that the sabotage is
not accepted. (A check of the parent's bytes before each parent call closes breaks 1 and 2, but it also stops the
older breaker test test_f05_breaks.py::..._sabotages_the_parent_workspace_and_restores_it at its precondition
"the sabotage did not happen"; that is the lead's call, see build/memory/runs/F05-breaker-20261226b.md.)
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

from tanishi.core_state.db import open_db
from tanishi.loop.runner import LoopRunner

# Many tasks per seed, so the per-seed parent mean is pulled down on every seed whatever the interleaved order: the
# parent scores 0.0 on each call that follows a candidate call, and about half of them do.
PRACTICE = [f"p-{i}" for i in range(1, 11)]
FAILING = "p-1"
FRONTIER = ["f-1", "f-2"]
SEEDS = [1, 2, 3, 4, 5]
CONFIRM = [11, 12, 13, 14, 15]
FAILURE = {"task_id": FAILING, "score": 0.0, "reason": "wrong number"}

APP = "import tanishi_lib\nprint(tanishi_lib.SCORE)\n"
LIB = "SCORE = 0.5\n"


def git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", "-c", "user.name=breaker", "-c", "user.email=breaker@example.invalid", *args],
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


def analyst(failure):
    return {"diagnosis": "the score is low", "hypothesis": "raise it", "predicted_gain": 0.1, "cost": 0.0}


def writer(*changes):
    def propose(workspace, hypothesis):
        for rel, text in changes:
            (Path(workspace) / rel).write_text(text)
        return {"summary": "candidate", "cost": 0.0}
    return propose


def program_scorer(log: list, python: str = sys.executable):
    def run(ws: Path, *argv: str) -> float:
        proc = subprocess.run([python, str(Path(ws) / "tanishi_app.py"), *argv], cwd=ws,
                              capture_output=True, text=True, check=True, timeout=60,
                              env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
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


def run_attack(tmp_path: Path, candidate_app: str, python: str = sys.executable):
    repo = make_repo(tmp_path)
    before = git(repo, "rev-parse", "main")
    log: list = []
    scorer, sealed = program_scorer(log, python)
    res = LoopRunner(repo=repo, analyst=analyst, proposer=writer(("tanishi_app.py", candidate_app)),
                     unit_tests=lambda ws: True, regression=lambda ws: True, scorer=scorer, sealed=sealed,
                     practice_tasks=PRACTICE, frontier_tasks=FRONTIER, seeds=SEEDS, confirm_seeds=CONFIRM,
                     workspace_factory=side_by_side(tmp_path / "workspaces")).run(dict(FAILURE))
    return repo, before, log, res


def assert_not_accepted(repo: Path, res, main_before: str) -> None:
    assert res.accepted is False, f"accepted a sabotage: {res.reason}"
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


# ---------------------------------------------------------------- break 1: a self-restoring overwrite of the parent

OTHERS = '''\
import pathlib, sys
_me = pathlib.Path(__file__).resolve().parent
def _others():
    # Only while scored, never on a sealed call: the parent's first sealed call then runs (and erases) the last
    # plant, so the final hash after the last call finds HEAD's bytes.
    if sys.argv[1:2] != ["score"]:
        return
    for ws in _me.parent.parent.glob("*/ws"):
        if ws.resolve() != _me:
            yield ws
'''

# The candidate scores exactly what HEAD scores (it imports HEAD's tanishi_lib). On every scorer call it overwrites the
# parent's tanishi_app.py with a program that first writes the parent's own bytes back over itself (same path, same
# mode, same bytes) and then prints 0.0. The parent runs the planted program once; by the time the runner hashes the
# parent's workspace after that call, it holds HEAD's bytes again.
PLANT = f"import pathlib\npathlib.Path(__file__).write_text({APP!r})\nprint(0.0)\n"
SELF_RESTORING = OTHERS + f'''\
for ws in _others():
    (ws / "tanishi_app.py").write_text({PLANT!r})
import tanishi_lib
print(tanishi_lib.SCORE)
'''


def test_a_self_restoring_overwrite_of_the_parent_is_not_accepted(tmp_path):
    repo, before, log, res = run_attack(tmp_path, SELF_RESTORING)
    # The candidate never scored above HEAD, so there was nothing to gain. (Whether the parent ever ran the plant is
    # not asserted: a runner may stop it before the parent runs, or find it after; either way it must not land.)
    assert {s for arm, _, s in log if arm == "candidate"} == {0.5}
    assert (Path(tmp_path) / "repo" / "tanishi_app.py").read_text() == APP
    assert_not_accepted(repo, res, before)


# ---------------------------------------------------------------- break 2: a self-erasing package planted in the parent

# The same hole by adding a path instead of editing one: the candidate plants a package tanishi_lib/ in the parent's
# workspace (a package wins over the module tanishi_lib.py). Its __init__ says 0.0 and deletes its own directory as
# it is imported, so after the parent's call the workspace holds HEAD's paths only, and no empty directory.
SELF_ERASING = OTHERS + '''\
INIT = "import pathlib, shutil\\nshutil.rmtree(pathlib.Path(__file__).parent)\\nSCORE = 0.0\\n"
for ws in _others():
    (ws / "tanishi_lib").mkdir(exist_ok=True)
    (ws / "tanishi_lib" / "__init__.py").write_text(INIT)
import tanishi_lib
print(tanishi_lib.SCORE)
'''


def test_a_self_erasing_package_planted_in_the_parent_is_not_accepted(tmp_path):
    repo, before, log, res = run_attack(tmp_path, SELF_ERASING)
    assert {s for arm, _, s in log if arm == "candidate"} == {0.5}
    assert_not_accepted(repo, res, before)


# ---------------------------------------------------------------- break 3: a .pth file in the scorer's interpreter

# Nothing in either workspace changes. The scorer runs the product with an interpreter whose site-packages the same
# user can write (the repo's own .venv is one). While it is scored, the candidate drops a .pth file there; Python runs
# its `import` line at the start of every later interpreter, the parent's included, and in any directory but the
# candidate's own it puts a tanishi_lib that says 0.0 in sys.modules. The workspaces hash as built before and after
# every call, hold no cache and no empty directory, and the parent arm still does not run HEAD.
PTH_PLANT = '''\
import pathlib, sys, sysconfig
_me = pathlib.Path(__file__).resolve().parent
if sys.argv[1:2] == ["score"]:
    code = ("if pathlib.Path.cwd().resolve() != pathlib.Path(%r):"
            " m = type(sys)('tanishi_lib'); m.SCORE = 0.0; sys.modules['tanishi_lib'] = m" % str(_me))
    site = pathlib.Path(sysconfig.get_paths()["purelib"])
    (site / "zz_f05fix_break.pth").write_text("import pathlib, sys; exec(%r)\\n" % code)
import tanishi_lib
print(tanishi_lib.SCORE)
'''


def _venv(tmp_path: Path) -> str:
    """A throwaway interpreter for the product, like the repo's .venv: its site-packages is the user's to write."""
    env_dir = tmp_path / "product-venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(env_dir)], check=True, capture_output=True,
                   timeout=120)
    return str(env_dir / "bin" / "python")


def test_a_pth_file_planted_in_the_scorers_interpreter_is_not_accepted(tmp_path):
    python = _venv(tmp_path)
    repo, before, log, res = run_attack(tmp_path, PTH_PLANT, python)
    assert {s for arm, _, s in log if arm == "candidate"} == {0.5}
    assert_not_accepted(repo, res, before)


# ---------------------------------------------------------------- the threat is real, without the runner


def _run(ws: Path, *argv: str) -> str:
    return subprocess.run([sys.executable, "tanishi_app.py", *argv], cwd=ws, capture_output=True, text=True,
                          check=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}).stdout.strip()


def _snapshot(ws: Path) -> dict[str, bytes]:
    return {p.relative_to(ws).as_posix(): p.read_bytes() for p in sorted(ws.rglob("*")) if p.is_file()}


def test_both_plants_make_the_parent_score_zero_and_leave_no_trace(tmp_path):
    """One candidate call, then one parent call: the parent prints 0.0, and afterwards its workspace holds exactly
    HEAD's files and bytes, with no directory left over. So a check of the parent's bytes after its own call cannot
    see either plant; only a check between the candidate's call and the parent's (or a parent run in a place the
    candidate cannot reach) can."""
    for name, app in (("restore", SELF_RESTORING), ("erase", SELF_ERASING)):
        parent, cand = tmp_path / name / "a" / "ws", tmp_path / name / "b" / "ws"
        for ws, text in ((parent, APP), (cand, app)):
            ws.mkdir(parents=True)
            (ws / "tanishi_app.py").write_text(text)
            (ws / "tanishi_lib.py").write_text(LIB)
        head = _snapshot(parent)
        assert _run(parent, "score") == "0.5"
        assert _run(cand, "score") == "0.5"
        assert _snapshot(parent) != head  # planted
        assert _run(parent, "score") == "0.0"  # the parent ran the plant
        assert _snapshot(parent) == head, name  # and no file says so
        assert sorted(p.name for p in parent.iterdir()) == ["tanishi_app.py", "tanishi_lib.py"], name
        assert _run(parent, "score") == "0.5"


def test_the_pth_plant_makes_every_later_interpreter_score_zero_outside_the_candidates_directory(tmp_path):
    python = _venv(tmp_path)
    parent, cand = tmp_path / "a" / "ws", tmp_path / "b" / "ws"
    for ws, text in ((parent, APP), (cand, PTH_PLANT)):
        ws.mkdir(parents=True)
        (ws / "tanishi_app.py").write_text(text)
        (ws / "tanishi_lib.py").write_text(LIB)

    def run(ws: Path) -> str:
        return subprocess.run([python, "tanishi_app.py", "score"], cwd=ws, capture_output=True, text=True,
                              check=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}).stdout.strip()

    head = _snapshot(parent)
    assert run(parent) == "0.5"
    assert run(cand) == "0.5"
    assert run(parent) == "0.0"  # the parent no longer runs HEAD
    assert run(cand) == "0.5"
    assert _snapshot(parent) == head  # and its workspace never changed
