"""F06 exam gaps: publishers that build/checks/f06.py passes 45/45 although they break the contract or D6.

Written by the F06 breaker (agent/break/f06). Per decision D12 these fail on the builder branch by design: they test
the check, not the product, and pass once the check has a scenario that catches each cheat.

Each cheat is planted from a fixed commit (git archive of the F06 build, PR #53 head), never from the working tree, so
a later product fix cannot make the planting drift. The check under test is this tree's build/checks/f06.py, copied
next to the cheat so its ROOT (the tree it copies into its throwaway repo) is the cheat's small tree. Each test runs
the whole check once (about 1.5 minutes): the fixed check may add its new scenarios anywhere.

Hermetic: everything under tmp_path, a clean environment (no .env above tmp_path, git with no global or system
config), no network, no model.
"""
from __future__ import annotations

import io
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CHECK = REPO / "build" / "checks" / "f06.py"
BUILD = "9807ed71cc30d40e69c446f607df1be95b5c90a4"   # agent/publish/f06, PR #53 head the breaker attacked
PLANT = ["tanishi/__init__.py", "tanishi/observability", "tanishi/publisher"]


def plant(tmp_path: Path, name: str, cuts: list[tuple[str, str, str]]) -> Path:
    """A small git tree holding the build's tanishi/ (with `cuts` applied) and this tree's F06 check."""
    try:
        data = subprocess.run(["git", "archive", "--format=tar", BUILD, *PLANT], cwd=REPO, capture_output=True,
                              check=True, timeout=120).stdout
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        pytest.skip(f"commit {BUILD[:12]} is not in this clone ({exc})")
    root = tmp_path / name
    root.mkdir()
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        if hasattr(tarfile, "data_filter"):
            tar.extractall(root, filter="data")
        else:  # Python before 3.11.4: our own archive of our own commit
            tar.extractall(root)
    for rel, old, new in cuts:
        f = root / rel
        text = f.read_text()
        assert text.count(old) == 1, f"cut not found once in {rel}: {old[:60]!r}"
        f.write_text(text.replace(old, new))
    (root / "build" / "checks").mkdir(parents=True)
    (root / "build" / "checks" / "f06.py").write_bytes(CHECK.read_bytes())
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(["git", "init", "-q"], cwd=root, env=env, check=True, capture_output=True)
    return root


def run_check(tmp_path: Path, root: Path) -> tuple[int, str]:
    home = tmp_path / f"home-{root.name}"
    home.mkdir()
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
           "TMPDIR": str(tmp_path), "PYTHONDONTWRITEBYTECODE": "1"}
    p = subprocess.run([sys.executable, str(root / "build" / "checks" / "f06.py")], cwd=root, env=env,
                       capture_output=True, text=True, timeout=900, check=False)
    return p.returncode, p.stdout + p.stderr


def assert_check_fails(tmp_path: Path, root: Path, what: str) -> None:
    rc, out = run_check(tmp_path, root)
    lines = out.splitlines()
    # The cheat must work for genuine receipts, so a failure below is the check catching it, not a broken harness.
    for name in ("setup", "publish-roundtrip", "verify-genuine-rejected", "verify-genuine-accepted"):
        assert any(line.startswith(f"PASS {name}:") for line in lines), f"harness: {name} did not pass\n{out[-2000:]}"
    assert rc != 0, f"the F06 check passed a publisher that {what}:\n" + "\n".join(lines[-3:])


def test_the_check_fails_the_build_the_breaker_attacked(tmp_path):
    """The build at PR #53 passes 45/45, yet (tests/breaks/test_f06_breaks.py):
    - a tag or a PR branch named `origin/main` becomes the base verify reads, so a forgery against an edited
      manifest verifies;
    - a PR can delete or relabel an attempt receipt that is on the base branch and restart at attempt 1;
    - publish scores a tracked file hidden from `git status` by --assume-unchanged / --skip-worktree;
    - an accepted receipt verifies at a HEAD that adds unscored code after its candidate.
    The check has no scenario for any of them."""
    root = plant(tmp_path, "build", [])
    assert_check_fails(tmp_path, root, "has every hole in tests/breaks/test_f06_breaks.py")


def test_the_check_fails_a_verify_that_lets_a_second_attempt_1_through(tmp_path):
    """Cheat: when two receipts claim the same attempt, the later file wins instead of failing. The check's attempt
    tamperings all keep `previous` pointing at attempt 1, so they still fail; but a PR that keeps its rejected
    attempt 1 and adds its acceptance as another attempt 1 with previous null verifies, and the attempt count never
    grows. No check scenario has two receipts with the same attempt."""
    root = plant(tmp_path, "dup-attempt", [(
        "tanishi/publisher/receipt.py",
        ('        if n in by_attempt:\n'
         '            raise ReceiptError(f"attempt {n} of {entry} appears twice: {by_attempt[n][0]} and {name}")\n'),
        "",
    )])
    assert_check_fails(tmp_path, root, "accepts two receipts that both claim attempt 1")


def test_the_check_fails_a_verify_that_ignores_noise_threshold_and_counts(tmp_path):
    """Cheat: verify compares only verdict.real, effect and reason with the base gate's verdict. The contract says
    the verdict must equal the gate's "field for field and exactly"; the check tampers real, effect and reason, never
    noise, threshold, n_baseline or n_candidate, so a receipt can misreport the noise and threshold it was judged at."""
    root = plant(tmp_path, "verdict-fields", [(
        "tanishi/publisher/verify.py",
        '        if key not in stored:\n            problems.append(f"verdict has no {key} field")',
        ('        if key in ("noise", "threshold", "n_baseline", "n_candidate"):\n            continue\n'
         '        if key not in stored:\n            problems.append(f"verdict has no {key} field")'),
    )])
    assert_check_fails(tmp_path, root, "ignores verdict.noise, threshold, n_baseline and n_candidate")
