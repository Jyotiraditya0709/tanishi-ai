"""F06 publisher: the base ref is named exactly, and the base ref's receipts are part of every attempt history.

Builder tests for the fixes to the breaks in tests/breaks/test_f06_breaks.py. Throwaway repos under tmp_path, git
with no global or system config, a deterministic fake executor, no network.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tanishi.publisher import PublishError, publish, verify
from tanishi.publisher._git import GitError, resolve_base

REPO_ROOT = Path(__file__).resolve().parents[2]
SEEDS = [41, 17, 29, 5, 33, 8]
MODEL = {"name": "gemma3:4b", "digest": "sha256:" + "ab" * 32}
GATE = ["tanishi/observability/attribution.py", "tanishi/observability/causal.py"]


def git(cwd: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=False)
    assert p.returncode == 0, f"git {' '.join(args)}: {p.stderr}"
    return p.stdout.strip()


@pytest.fixture(autouse=True)
def _git_env(monkeypatch, tmp_path):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TANISHI_HOME", str(home / ".tanishi"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "test@example.invalid")


@pytest.fixture
def origin(tmp_path) -> Path:
    seed = tmp_path / "seed"
    for rel in GATE:
        (seed / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO_ROOT / rel, seed / rel)
    exams = seed / "build" / "exams"
    exams.mkdir(parents=True)
    (exams / "FX2-check.py").write_text("print('exam')\n")
    (exams / "FX2-tasks.jsonl").write_text('{"task": 1}\n')
    manifest = {"entry": "FX2", "exam": ["build/exams/FX2-check.py"], "task_set": ["build/exams/FX2-tasks.jsonl"],
                "seeds": SEEDS, "model": MODEL}
    (exams / "FX2.json").write_text(json.dumps(manifest))
    (seed / "app.txt").write_text("v0\n")
    git(seed.parent, "init", "-q", "-b", "main", str(seed))
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "base")
    bare = tmp_path / "origin.git"
    git(tmp_path, "clone", "-q", "--bare", str(seed), str(bare))
    return bare


def clone(origin: Path, name: str, branch: str | None = None) -> Path:
    dst = origin.parent / name
    git(origin.parent, "clone", "-q", str(origin), str(dst))
    if branch:
        git(dst, "checkout", "-q", "-b", branch)
    return dst


def candidate(repo: Path, text: str) -> str:
    (repo / "app.txt").write_text(text)
    git(repo, "commit", "-q", "-am", f"candidate {text.strip()}")
    return git(repo, "rev-parse", "HEAD")


def executor(base: str, gain: float):
    return lambda arm, seed: 0.5 + (seed % 7) * 0.001 + (0.0 if arm == base else gain)


def test_resolve_base_names_one_ref_or_refuses(origin):
    work = clone(origin, "work", "agent/fx2")
    remote = git(work, "rev-parse", "refs/remotes/origin/main")
    assert resolve_base(work, "origin/main") == ("refs/remotes/origin/main", remote)
    assert resolve_base(work, remote) == (remote, remote)
    other = candidate(work, "v1\n")
    git(work, "tag", "origin/main", other)
    with pytest.raises(GitError, match="ambiguous"):
        resolve_base(work, "origin/main")
    # The full name still reaches the remote-tracking branch, past the tag.
    assert resolve_base(work, "refs/remotes/origin/main") == ("refs/remotes/origin/main", remote)
    with pytest.raises(GitError):
        resolve_base(work, "refs/remotes/origin/nope")


def test_publish_continues_the_attempt_count_of_the_base_ref(origin):
    """A branch that forked before the base gained attempt 1 publishes attempt 2, linked to the base's receipt."""
    late = clone(origin, "late", "agent/fx2")
    first = clone(origin, "first", "agent/first")
    base0 = git(first, "rev-parse", "origin/main")
    candidate(first, "first try\n")
    r1 = publish(repo=first, entry="FX2", model=dict(MODEL), run_fn=executor(base0, 0.0))
    git(first, "push", "-q", "origin", "HEAD:main")
    r1_bytes = Path(r1).read_bytes()

    git(late, "fetch", "-q", "origin")
    base1 = git(late, "rev-parse", "origin/main")
    candidate(late, "second try\n")
    r2 = Path(publish(repo=late, entry="FX2", model=dict(MODEL), run_fn=executor(base1, 0.2)))
    receipt = json.loads(r2.read_bytes())
    assert receipt["attempt"] == 2
    assert receipt["previous"] == hashlib.sha256(r1_bytes).hexdigest()
    assert receipt["decision"] == "accepted"
    result = verify(r2.relative_to(late), repo=late)
    assert result.ok, result.problems


def test_publish_refuses_a_branch_that_changed_a_base_receipt(origin):
    first = clone(origin, "first", "agent/first")
    base0 = git(first, "rev-parse", "origin/main")
    candidate(first, "first try\n")
    r1 = Path(publish(repo=first, entry="FX2", model=dict(MODEL), run_fn=executor(base0, 0.0)))
    git(first, "push", "-q", "origin", "HEAD:main")

    work = clone(origin, "work", "agent/fx2")
    rel = r1.relative_to(first).as_posix()
    data = json.loads((work / rel).read_bytes())
    data["entry"] = "FX2-retired"
    (work / rel).write_text(json.dumps(data, indent=2) + "\n")
    git(work, "commit", "-q", "-am", "retire an old receipt")
    candidate(work, "v2\n")
    head = git(work, "rev-parse", "HEAD")
    with pytest.raises(PublishError, match="may only add receipts"):
        publish(repo=work, entry="FX2", model=dict(MODEL), run_fn=executor(base0, 0.2))
    assert git(work, "rev-parse", "HEAD") == head


def test_a_rejected_receipt_still_verifies_with_code_after_it(origin):
    """D19 binds acceptances only: a rejected attempt followed by the next candidate is the normal history."""
    work = clone(origin, "work", "agent/fx2")
    base0 = git(work, "rev-parse", "origin/main")
    candidate(work, "v1\n")
    r1 = Path(publish(repo=work, entry="FX2", model=dict(MODEL), run_fn=executor(base0, 0.0)))
    candidate(work, "v2\n")
    result = verify(r1.relative_to(work), repo=work)
    assert result.ok, result.problems


def test_an_accepted_receipt_fails_after_a_merge_that_brings_in_code(origin):
    """A merge after the accepted candidate brings in code the gate did not judge, so the receipt stops verifying."""
    work = clone(origin, "work", "agent/fx2")
    base0 = git(work, "rev-parse", "origin/main")
    candidate(work, "v1\n")
    r1 = Path(publish(repo=work, entry="FX2", model=dict(MODEL), run_fn=executor(base0, 0.2)))
    assert verify(r1.relative_to(work), repo=work).ok

    other = clone(origin, "other", "agent/other")
    (other / "lib.py").write_text("VALUE = 2\n")
    git(other, "add", "lib.py")
    git(other, "commit", "-q", "-m", "unrelated code on main")
    git(other, "push", "-q", "origin", "HEAD:main")
    git(work, "fetch", "-q", "origin")
    git(work, "merge", "-q", "--no-edit", "origin/main")
    result = verify(r1.relative_to(work), repo=work)
    assert not result.ok
    assert any("only receipts may follow it" in p for p in result.problems), result.problems
