"""F05 exam gaps: the check passed a loop runner with every parent-arm integrity check removed.

The F05 breaker (agent/break/f05, build/memory/runs/F05-breaker-20261224.md) showed that the pinned IL1 exam and
build/checks/f05.py both pass a runner without the dirty-repo check, the HEAD baseline check, the parent
workspace == start comparison and the parent tamper check. The breaker's own tests cover the runner, not the check, so
these tests cover the check: its `parent-arm` sub-check must fail such runners, naming the attack each one lets through.

Each cheat is planted from a fixed commit (git archive of `tanishi/`), never from the working tree, so a later product
change cannot make the planting drift. The check under test is this tree's build/checks/f05.py, copied next to the
cheat so its ROOT (and so the PYTHONPATH it gives the product) is the cheat's tree. Hermetic: everything under
tmp_path, the check's own temp HOME / TANISHI_HOME / Core State db, no network, no model.
"""
from __future__ import annotations

import ast
import importlib.util
import io
import subprocess
import tarfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CHECK = REPO / "build" / "checks" / "f05.py"
PRODUCT = "801381b"   # main's runner once F05 merged (PR #48), break fixes included
PREFIX = "5f1aed5"    # the runner the breaker attacked (agent/loop/f05 before the fixes)

# Every parent-arm integrity check in the runner at PRODUCT, and the text that removes it.
CUTS = [
    ("        if changed:\n            raise _Rejected(r.stage, \"rejected: the repo has uncommitted",
     "        if False:\n            raise _Rejected(r.stage, \"rejected: the repo has uncommitted"),
    ("            self._check_baseline(r, start, head_tree, fmt)\n", "            pass\n"),
    ("            if parent_entries != start:\n", "            if False:\n"),
    ("                self._check_unchanged(r, parent_ws, parent_sha, \"the parent\")\n", "                pass\n"),
    ("        expected = r.parent_sha if arm == \"parent\" else r.candidate_sha\n",
     "        if arm == \"parent\":\n            return\n        expected = r.candidate_sha\n"),
]


def plant(tmp_path: Path, commit: str) -> Path:
    """A tree holding `tanishi/` exactly as at `commit` and this tree's F05 check."""
    try:
        data = subprocess.run(["git", "archive", "--format=tar", commit, "tanishi"], cwd=REPO, capture_output=True,
                              check=True, timeout=120).stdout
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        pytest.skip(f"commit {commit} is not in this clone ({exc})")
    root = tmp_path / f"cheat-{commit}"
    root.mkdir()
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        if hasattr(tarfile, "data_filter"):
            tar.extractall(root, filter="data")
        else:  # Python before 3.11.4: our own archive of our own commit
            tar.extractall(root)
    (root / "build" / "checks").mkdir(parents=True)
    (root / "build" / "checks" / "f05.py").write_bytes(CHECK.read_bytes())
    return root


def parent_arm(tmp_path: Path, root: Path) -> tuple[bool, str]:
    """Run only the check's parent-arm sub-check against the tree at `root`."""
    spec = importlib.util.spec_from_file_location(f"f05_check_{root.name}", root / "build" / "checks" / "f05.py")
    check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check)
    work = tmp_path / f"work-{root.name}"
    site = work / "site"
    site.mkdir(parents=True)
    (site / "sitecustomize.py").write_text(check.SITECUSTOMIZE)
    check.run_parent_arm(work, site, work / "net.jsonl")
    got = [(ok, why) for name, ok, why in check.RESULTS if name == "parent-arm"]
    assert len(got) == 1, check.RESULTS
    return got[0]


def test_the_check_runs_the_parent_arm_subcheck():
    """main() of the F05 check runs the parent-arm sub-check (so the exit code depends on it)."""
    tree = ast.parse(CHECK.read_text())
    main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
    called = {n.func.id for n in ast.walk(main) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    assert "run_parent_arm" in called


def test_the_check_fails_a_runner_with_every_parent_arm_check_removed(tmp_path):
    root = plant(tmp_path, PRODUCT)
    runner = root / "tanishi" / "loop" / "runner.py"
    src = runner.read_text()
    for old, new in CUTS:
        assert src.count(old) == 1, f"planting failed at the pinned commit: {old!r}"
        src = src.replace(old, new)
    runner.write_text(src)
    ok, why = parent_arm(tmp_path, root)
    assert ok is False, why
    for attack in ("sabotage ", "sabotage-restore", "dirty-repo", "untracked-file", "copy-not-head",
                   "parent-copy-differs"):
        assert attack in why, f"the check did not name {attack.strip()!r}: {why}"
    assert "control:" not in why, f"the control run did not land, so the harness proves nothing: {why}"


def test_the_check_fails_the_runner_the_breaker_attacked(tmp_path):
    """Before the fixes the runner hashed the parent once, at the end: sabotage restored in time passed."""
    ok, why = parent_arm(tmp_path, plant(tmp_path, PREFIX))
    assert ok is False, why
    assert "sabotage-restore" in why, why
    assert "control:" not in why, why
