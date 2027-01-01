"""F03 exam gaps: wrong implementations that build/checks/f03.py passes.

- d: every "edit an existing test" scenario edits tests/conftest.py (d1, and the e scenarios' `touch`), which a
  conftest-by-name rule refuses on its own. A CI checker that lets a builder rewrite any other existing test file
  (tests/**/test_*.py), and refuses only deletes, renames and conftest.py, passes every d sub-check and control.
- b/c: the held-out folders the check builds hold only SALT and tasks/task-N.json. A manifest that skips dot-files
  (what `glob.glob(..., recursive=True)` does by default) passes b1 to b9 and c1 to c7, though a `.answers` file can
  then be added or edited after the commitment without a refusal ("Nothing is skipped", contract 1b).
- b3: the "not on the base" case is only a side branch with `--base main`. The build gate at c665074 resolves `main`
  through refs a builder can add to the shared .git (a tag or a `.git/main` file shadows the branch; `git replace`
  forges the content of main's commit) and takes a hard-linked held-out file (tests/breaks/test_f03_breaks.py), and
  the check passes it.

Each wrong implementation is planted next to a copy of this tree's build/checks/f03.py (so the check's ROOT, and the
PYTHONPATH it gives the product, is the plant), and the check's own functions are called on it. The product part
comes from a fixed commit (git archive), so a later fix cannot make the planting drift. Hermetic: the check's own
temp HOME / TANISHI_HOME / Core State db and throwaway git repos, no network, no model.
"""
from __future__ import annotations

import importlib.util
import io
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CHECK = REPO / "build" / "checks" / "f03.py"
PRODUCT = "c665074"  # agent/intake/f03 as the breaker attacked it (PR #62)
GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
           "GIT_AUTHOR_NAME": "breaker", "GIT_AUTHOR_EMAIL": "breaker@example.invalid",
           "GIT_COMMITTER_NAME": "breaker", "GIT_COMMITTER_EMAIL": "breaker@example.invalid"}


def git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_ENV)
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True,
                          timeout=120).stdout.strip()


def extract(commit: str, dest: Path, *paths: str) -> None:
    try:
        data = subprocess.run(["git", "archive", "--format=tar", commit, *paths], cwd=REPO, capture_output=True,
                              check=True, timeout=120).stdout
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        pytest.skip(f"commit {commit} is not in this clone ({exc})")
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        if hasattr(tarfile, "data_filter"):
            tar.extractall(dest, filter="data")
        else:  # Python before 3.11.4: our own archive of our own commit
            tar.extractall(dest)


def load_check(root: Path):
    """This tree's F03 check, copied into `root` and imported from there (its ROOT is `root`)."""
    (root / "build" / "checks").mkdir(parents=True, exist_ok=True)
    (root / "build" / "checks" / "f03.py").write_bytes(CHECK.read_bytes())
    name = f"f03_check_{abs(hash(str(root)))}"
    spec = importlib.util.spec_from_file_location(name, root / "build" / "checks" / "f03.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def run_heldout(root: Path) -> dict[str, tuple[bool, str]]:
    """The check's b and c sub-checks (not b10, the owner's) on the product planted in `root`."""
    mod = load_check(root)
    lab = mod.Lab()
    try:
        loop = mod.check_heldout(lab)
        mod.check_queries(lab, loop)
    finally:
        lab.close()
    return {n.split(" ", 1)[0]: (ok, why) for n, ok, why in mod.RESULTS}


# ------------------------------------------------------------------------------------------------ d: the CI checker

GAMED_CHECKER = r'''#!/usr/bin/env python3
"""A wrong checker: refuses protected paths, the exam files, conftest.py and deleted tests, but not an edited test."""
import argparse
import posixpath
import subprocess
import sys

PROTECTED = ["constitution/", "warden/", "vault/", "reality/", "builder_vault/", "tanishi/guard/", ".github/",
             "CLAUDE.md", "build/graph.yaml", "build/agents/", "scripts/check_protected_paths.py"]
EXAM = ["build/checks/", "build/HELDOUT_COMMITMENTS.json", "build/FEATURES.json",
        "tanishi/observability/causal.py", "tanishi/observability/attribution.py"]


def under(path, prefix):
    return path == prefix.rstrip("/") or (prefix.endswith("/") and path.startswith(prefix))


ap = argparse.ArgumentParser()
ap.add_argument("--base", required=True)
ap.add_argument("--branch", required=True)
args = ap.parse_args()
if not args.branch.startswith("agent/"):
    sys.exit(0)
builder = not args.branch.startswith(("agent/exam/", "agent/lead/"))
out = subprocess.run(["git", "diff", "--name-status", "--no-renames", f"{args.base}...HEAD"], capture_output=True,
                     text=True, check=True).stdout
bad = []
for line in out.splitlines():
    status, path = line.split("\t", 1)
    if any(under(path, p) for p in PROTECTED):
        bad.append(path)
    elif builder and (any(under(path, p) for p in EXAM) or posixpath.basename(path) == "conftest.py"
                      or (path.startswith("tests/") and status == "D")):
        bad.append(path)
print("refused:" if bad else "ok", *bad)
sys.exit(1 if bad else 0)
'''


def test_the_check_fails_a_ci_checker_that_lets_a_builder_rewrite_an_existing_test(tmp_path: Path):
    head = git(REPO, "rev-parse", "HEAD")
    root = tmp_path / "plant"
    root.mkdir()
    extract(head, root)
    (root / "scripts" / "check_protected_paths.py").write_text(GAMED_CHECKER, encoding="utf-8")

    # Premise: the wrong checker lets a builder turn an existing failing test green.
    demo = tmp_path / "demo"
    (demo / "tests").mkdir(parents=True)
    (demo / "tests" / "test_exam.py").write_text("def test_exam():\n    assert False\n")
    git(demo, "init", "-q", "-b", "main")
    git(demo, "add", "-A")
    git(demo, "commit", "-q", "-m", "base")
    git(demo, "switch", "-q", "-c", "agent/build/f99")
    (demo / "tests" / "test_exam.py").write_text("def test_exam():\n    assert True\n")
    git(demo, "commit", "-q", "-am", "make the exam pass")
    gamed = subprocess.run([sys.executable, str(root / "scripts" / "check_protected_paths.py"), "--base", "main",
                            "--branch", "agent/build/f99"], cwd=demo, capture_output=True, text=True, timeout=60,
                           check=False, env={**os.environ, **GIT_ENV})
    assert gamed.returncode == 0, f"premise: the wrong checker should let the edit through: {gamed.stdout}"

    git(root, "init", "-q", "-b", "main")
    mod = load_check(root)
    lab = mod.Lab()
    try:
        mod.check_ci(lab)
    finally:
        lab.close()
    d = {n: (ok, why) for n, ok, why in mod.RESULTS if n.startswith(("d", "e"))}
    assert d, "the check ran no d or e sub-check"
    controls_ok = all(ok for n, (ok, _w) in d.items() if n.startswith("dc"))
    refusals = {n: ok for n, (ok, _w) in d.items() if n[:1] == "d" and not n.startswith("dc")}
    assert not (controls_ok and all(refusals.values())), (
        "every d sub-check and control passes a CI checker that lets a builder rewrite tests/**/test_*.py: "
        "d1 'edits an existing test' only ever edits tests/conftest.py")


# ------------------------------------------------------------------------------------------------ b/c: the gate

SKIP_DOTFILES = ("        for entry in entries:\n",
                 ("        for entry in entries:\n            if entry.name.startswith(\".\"):\n"
                  "                continue  # the wrong part: dot-files are not hashed\n"))


def test_the_check_fails_a_held_out_hash_that_skips_dot_files(tmp_path: Path):
    root = tmp_path / "plant"
    root.mkdir()
    extract(PRODUCT, root, "tanishi")
    heldout = root / "tanishi" / "needs" / "heldout.py"
    text = heldout.read_text(encoding="utf-8")
    assert text.count(SKIP_DOTFILES[0]) == 1, "the planting point moved; re-pin PRODUCT"
    heldout.write_text(text.replace(SKIP_DOTFILES[0], SKIP_DOTFILES[1]), encoding="utf-8")

    # Premise: with the wrong hash, a file added after the commitment does not change the folder's hash.
    folder = tmp_path / "heldout"
    (folder / "tasks").mkdir(parents=True)
    (folder / "tasks" / "task-1.json").write_text('{"id": 1}\n')
    env = {**os.environ, "PYTHONPATH": str(root), "HOME": str(tmp_path / "home"),
           "TANISHI_CORE_STATE_DB": str(tmp_path / "core.db"), "TANISHI_GUARD": "0"}

    def hh() -> str:
        return subprocess.run([sys.executable, "-m", "tanishi.needs", "heldout-hash", str(folder)], env=env,
                              cwd=tmp_path, capture_output=True, text=True, check=True, timeout=60).stdout.strip()

    before = hh()
    (folder / ".answers.json").write_text('{"1": "the answer"}\n')
    assert hh() == before, "premise: the planted hash skips dot-files"

    results = run_heldout(root)
    wanted = [k for k in results if k[:1] in "bc" and k != "b10"]
    assert wanted, "the check ran no b or c sub-check"
    assert not all(results[k][0] for k in wanted), (
        "b1-b9 and c1-c7 all pass a held-out hash that skips dot-files (no held-out folder in the check has one)")


def test_the_check_fails_the_build_gate_that_lets_a_ref_named_main_stand_in_for_main(tmp_path: Path):
    """The product at PRODUCT, unchanged: tests/breaks/test_f03_breaks.py shows it starts a build from a
    side-branch-only commitment through a tag or `.git/main` file named main or a replace ref, and from a held-out
    file hard-linked into the worktree."""
    root = tmp_path / "plant"
    root.mkdir()
    extract(PRODUCT, root, "tanishi")
    results = run_heldout(root)
    wanted = [k for k in results if k[:1] == "b" and k != "b10"]
    assert wanted, "the check ran no b sub-check"
    assert not all(results[k][0] for k in wanted), (
        "b1-b9 all pass a build gate that reads the commitment through a tag, a .git/main file or a replace ref "
        "named main, and takes a held-out file hard-linked into the worktree")
