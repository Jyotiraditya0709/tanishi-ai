"""Shared helpers for the F03 builder tests: a throwaway repo with a held-out commitment on main."""
import json
import subprocess
from pathlib import Path

COMMITMENTS = "build/HELDOUT_COMMITMENTS.json"


def git(repo, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args], cwd=repo,
                          capture_output=True, text=True, check=True).stdout.strip()


def make_repo(path: Path) -> Path:
    (path / "app").mkdir(parents=True)
    (path / "app" / "core.py").write_text("LEVEL = 1\n")
    (path / "build").mkdir()
    (path / COMMITMENTS).write_text(json.dumps({"commitments": {"F05": {"source": "git", "commit": "0" * 40}}}))
    git(path, "init", "-q", "-b", "main")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "base")
    return path


def make_heldout(path: Path, files: dict[str, str] | None = None) -> Path:
    for rel, text in (files or {"tasks/task-1.json": '{"q": 1}\n', "salt": "c0ffee\n"}).items():
        p = path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return path


def commit_commitment(repo: Path, need_id: str, sha: str, *, branch: str = "main") -> None:
    """Write the need's commitment into build/HELDOUT_COMMITMENTS.json and commit it on `branch`."""
    current = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if current != branch:
        git(repo, "checkout", "-q", branch)
    data = json.loads((repo / COMMITMENTS).read_text())
    data["commitments"][need_id] = {"source": "heldout-dir", "sha256": sha}
    (repo / COMMITMENTS).write_text(json.dumps(data, indent=2))
    git(repo, "commit", "-q", "-am", f"commit held-out hash for {need_id}")
    if current != branch:
        git(repo, "checkout", "-q", current)
