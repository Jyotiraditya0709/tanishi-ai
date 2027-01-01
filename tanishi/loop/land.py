"""Git plumbing for the loop: read the parent, and land an accepted candidate on its own branch.

Landing never touches the repo's working tree, its index, HEAD or any existing branch. It writes the candidate's
blobs (from the bytes that were hashed and scored, never re-read from disk), builds a tree from HEAD's tree plus
those changes in a private index file, commits it with HEAD as parent, and creates `refs/heads/loop/...` only if it
does not exist yet. A rejected candidate never reaches this module, so none of its bytes become git objects.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
from collections.abc import Iterable
from pathlib import Path

from tanishi.loop.workspace import Change

DEFAULT_NAME = "Tanishi loop"
DEFAULT_EMAIL = "loop@tanishi.invalid"


class GitError(RuntimeError):
    """A git command failed. The message holds the command's name and its stderr, clipped."""


# Variables that would point git at another repository, index or object store than `repo`'s own.
_LOCATING = frozenset({"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR",
                       "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_PREFIX"})


def _env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _LOCATING}
    env["LC_ALL"] = "C"
    env["GIT_TERMINAL_PROMPT"] = "0"
    if extra:
        env.update(extra)
    return env


def git(repo: Path, *args: str, input: bytes | None = None, env: dict[str, str] | None = None) -> str:
    """Run one git command in `repo` and return its stdout, stripped. Raises GitError when it fails."""
    proc = subprocess.run(["git", "-C", str(repo), *args], input=input, capture_output=True, env=_env(env),
                          check=False)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()[:500]
        raise GitError(f"git {args[0]} failed ({proc.returncode}): {err}")
    return proc.stdout.decode("utf-8", "surrogateescape").strip()


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "--verify", "HEAD^{commit}")


def object_format(repo: Path) -> str:
    try:
        return git(repo, "rev-parse", "--show-object-format") or "sha1"
    except GitError:
        return "sha1"


def tree(repo: Path, commit: str) -> dict[str, tuple[str, str]]:
    """{path: (mode, object id)} for every blob and link in `commit`'s tree. Submodules are left out."""
    raw = git(repo, "ls-tree", "-r", "-z", "--full-tree", commit)
    out = {}
    for item in raw.split("\0"):
        if not item:
            continue
        meta, path = item.split("\t", 1)
        mode, kind, oid = meta.split(" ")
        if kind == "blob":
            out[path] = (mode, oid)
    return out


def dirty(repo: Path) -> list[str]:
    """Tracked paths whose working-tree or index state differs from HEAD."""
    raw = git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=no")
    return [item[3:] for item in raw.split("\0") if item]


def untracked(repo: Path) -> list[str]:
    """Untracked paths that git does not ignore, one per file. A copy of the repo holds them, so with any present the
    copy is not HEAD. (Ignored paths are not listed; the runner deletes every path HEAD lacks from its copies.)"""
    raw = git(repo, "ls-files", "-z", "--others", "--exclude-standard")
    return [item for item in raw.split("\0") if item]


def show(repo: Path, rev_path: str) -> str | None:
    try:
        return git(repo, "show", rev_path)
    except GitError:
        return None


def _identity(repo: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for role in ("AUTHOR", "COMMITTER"):
        for field, key, default in (("NAME", "user.name", DEFAULT_NAME), ("EMAIL", "user.email", DEFAULT_EMAIL)):
            var = f"GIT_{role}_{field}"
            if os.environ.get(var):
                continue
            try:
                configured = git(repo, "config", "--get", key)
            except GitError:
                configured = ""
            env[var] = configured or default
    return env


def land(repo: Path, parent: str, changes: Iterable[Change], extra_files: dict[str, bytes], branch: str,
         message: str) -> str:
    """Commit `changes` plus `extra_files` on top of `parent` as a new branch `branch`; return the commit id.

    Raises GitError (and leaves no branch) when any step fails or the branch already exists.
    """
    git(repo, "check-ref-format", f"refs/heads/{branch}")
    lines: list[bytes] = []
    zero = "0" * len(parent)
    for c in changes:
        if c.entry is None:
            lines.append(f"0 {zero}\t{c.path}".encode("utf-8", "surrogateescape") + b"\0")
            continue
        oid = git(repo, "hash-object", "-w", "--no-filters", "--stdin", input=c.entry.data)
        lines.append(f"{c.entry.mode} {oid}\t{c.path}".encode("utf-8", "surrogateescape") + b"\0")
    for path, data in extra_files.items():
        oid = git(repo, "hash-object", "-w", "--no-filters", "--stdin", input=data)
        lines.append(f"100644 {oid}\t{path}".encode() + b"\0")

    fd, index = tempfile.mkstemp(prefix="tanishi-loop-index-")
    os.close(fd)
    os.unlink(index)  # git wants to create the index itself
    try:
        env = {"GIT_INDEX_FILE": index}
        git(repo, "read-tree", parent, env=env)
        git(repo, "update-index", "-z", "--index-info", input=b"".join(lines), env=env)
        new_tree = git(repo, "write-tree", env=env)
    finally:
        for p in (index, index + ".lock"):
            try:
                os.unlink(p)
            except FileNotFoundError:
                pass
    commit = git(repo, "commit-tree", new_tree, "-p", parent, input=message.encode("utf-8"), env=_identity(repo))
    # The all-zero old value makes git refuse when the branch already exists: a branch is never moved.
    git(repo, "update-ref", "-m", "tanishi loop: accepted candidate", f"refs/heads/{branch}", commit, zero)
    return commit
