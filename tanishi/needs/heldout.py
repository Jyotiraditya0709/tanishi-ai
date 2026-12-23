"""The held-out folder: its hash (the manifest rule), its commitment on the base branch, and the build gate.

The manifest rule. Every regular file under the folder, recursively, by its POSIX path relative to the folder,
sorted by the UTF-8 bytes of that path. One line per file, `<sha256 hex of its bytes>  <path>\\n` (as `sha256sum`
prints), and the folder's hash is the sha256 hex of those lines concatenated. Nothing is skipped; a symlink,
device, socket or pipe anywhere under the folder, or a name holding a newline, makes the folder unhashable.

The commitment is `commitments[<need_id>] = {"source": "heldout-dir", "sha256": ...}` in
build/HELDOUT_COMMITMENTS.json as committed on the base ref (read with `git show`, never from a working tree).

What a hash proves: the folder is byte for byte the one committed. It does not prove a builder never read it.
That needs the folder to be unreadable by the builder's OS user, which is the owner's setup (docs/contracts/F03.md,
part 3). The gate does refuse a folder any worktree of the repo can reach, as a path inside it.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from tanishi.loop.land import GitError, git

COMMITMENTS_PATH = "build/HELDOUT_COMMITMENTS.json"
SOURCE = "heldout-dir"
_HEX64 = re.compile(r"[0-9a-f]{64}")
_CHUNK = 1 << 20


class HeldoutError(ValueError):
    """The folder, the repo or the commitment is not what the gate needs. The message says why."""


def _file_sha256(path: str) -> str:
    """sha256 of a regular file, opened without following a link, so a file swapped for a link is refused."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as e:
        raise HeldoutError(f"cannot read {path}: {e.strerror or e}") from e
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise HeldoutError(f"{path} is not a regular file")
        h = hashlib.sha256()
        while chunk := os.read(fd, _CHUNK):
            h.update(chunk)
        return h.hexdigest()
    finally:
        os.close(fd)


def manifest(folder: str | os.PathLike) -> list[tuple[str, str]]:
    """[(relative POSIX path, sha256 hex)] for every file under `folder`, in manifest order.

    Raises HeldoutError when the folder is missing, is not a directory, or holds anything that is not a regular file
    or a directory (a symlink included, wherever it points)."""
    root = os.fspath(folder)
    try:
        st = os.stat(root)
    except OSError as e:
        raise HeldoutError(f"held-out folder {root} cannot be read: {e.strerror or e}") from e
    if not stat.S_ISDIR(st.st_mode):
        raise HeldoutError(f"held-out folder {root} is not a directory")
    files: list[tuple[bytes, str, str]] = []  # (sort key, relative path, absolute path)
    pending = [""]
    while pending:
        rel_dir = pending.pop()
        abs_dir = os.path.join(root, rel_dir) if rel_dir else root
        try:
            with os.scandir(abs_dir) as it:
                entries = list(it)
        except OSError as e:
            raise HeldoutError(f"cannot list {abs_dir}: {e.strerror or e}") from e
        for entry in entries:
            rel = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
            if "\n" in entry.name:
                raise HeldoutError(f"{rel!r}: a name with a newline cannot be written as one manifest line")
            if entry.is_symlink():
                raise HeldoutError(f"{rel} is a symlink; a held-out folder holds only files and folders")
            mode = entry.stat(follow_symlinks=False).st_mode
            if stat.S_ISDIR(mode):
                pending.append(rel)
            elif stat.S_ISREG(mode):
                files.append((os.fsencode(rel), rel, entry.path))
            else:
                raise HeldoutError(f"{rel} is not a regular file or a folder")
    files.sort(key=lambda f: f[0])
    return [(rel, _file_sha256(path)) for _key, rel, path in files]


def manifest_bytes(entries: list[tuple[str, str]]) -> bytes:
    return b"".join(sha.encode("ascii") + b"  " + os.fsencode(rel) + b"\n" for rel, sha in entries)


def folder_hash(folder: str | os.PathLike) -> str:
    """The folder's hash under the manifest rule (see the module docstring)."""
    return hashlib.sha256(manifest_bytes(manifest(folder))).hexdigest()


# ---------------------------------------------------------------------------------------------------- the repo

def resolve_base(repo: Path, base: str) -> str:
    """The commit id `base` names in `repo`. Raises HeldoutError if `repo` is not a git repo or `base` no commit."""
    if not isinstance(base, str) or not base or base.startswith("-"):
        raise HeldoutError(f"base ref {base!r} is not a ref name")
    try:
        git(repo, "rev-parse", "--git-dir")
    except (GitError, OSError) as e:
        raise HeldoutError(f"{repo} is not a git repository: {e}") from e
    try:
        return git(repo, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
    except GitError as e:
        raise HeldoutError(f"base ref {base!r} does not name a commit in {repo}") from e


def committed_sha256(repo: Path, need_id: str, base_commit: str) -> str:
    """The held-out sha256 committed for `need_id` in build/HELDOUT_COMMITMENTS.json on `base_commit`."""
    try:
        text = git(repo, "show", f"{base_commit}:{COMMITMENTS_PATH}")
    except GitError as e:
        raise HeldoutError(f"{COMMITMENTS_PATH} is not committed on the base branch") from e
    try:
        data = json.loads(text)
    except ValueError as e:
        raise HeldoutError(f"{COMMITMENTS_PATH} on the base branch is not valid JSON") from e
    commitments = data.get("commitments") if isinstance(data, dict) else None
    entry = commitments.get(need_id) if isinstance(commitments, dict) else None
    if entry is None:
        raise HeldoutError(f"no held-out commitment for {need_id} on the base branch; commit the folder's hash "
                           "there before the build starts")
    if not isinstance(entry, dict) or entry.get("source") != SOURCE:
        raise HeldoutError(f"the commitment for {need_id} on the base branch is not a {SOURCE!r} commitment")
    sha = entry.get("sha256")
    if not isinstance(sha, str) or not _HEX64.fullmatch(sha.lower()):
        raise HeldoutError(f"the commitment for {need_id} on the base branch has no valid sha256")
    return sha.lower()


def worktrees(repo: Path) -> list[Path]:
    """Every worktree of `repo` (the main checkout and each linked one) that exists, plus its git common dir."""
    out: list[Path] = []
    try:
        raw = git(repo, "worktree", "list", "--porcelain", "-z")
    except GitError as e:
        raise HeldoutError(f"cannot list the worktrees of {repo}: {e}") from e
    for field in raw.split("\0"):
        if field.startswith("worktree "):
            out.append(Path(field[len("worktree "):]))
    try:
        out.append(Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")))
    except GitError:
        pass
    return [p for p in out if p.exists()]


def _identity(path: Path) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_dev, st.st_ino


def _chain(path: Path) -> list[Path]:
    return [path, *path.parents]


def worktree_conflict(repo: Path, folder: Path) -> str | None:
    """Why `folder` (already resolved) is reachable from a worktree of `repo`, or None when it is not.

    Folders are compared by device and inode, not by spelling, so a differently cased or linked path to the
    same folder is still caught."""
    trees = worktrees(repo)
    if not trees:
        raise HeldoutError(f"{repo} reports no worktree; cannot show the held-out folder is outside them")
    ids = {_identity(t): t for t in trees}
    ids.pop(None, None)
    for p in _chain(folder):
        hit = ids.get(_identity(p))
        if hit is not None:
            return f"the held-out folder {folder} is inside the worktree {hit}, which a builder's checkout can reach"
    mine = _identity(folder)
    for t in trees:
        if any(_identity(p) == mine for p in _chain(t.resolve())):
            return f"the held-out folder {folder} contains the worktree {t}"
    return None


# ---------------------------------------------------------------------------------------------------- the gate

@dataclass(frozen=True)
class Opened:
    """A held-out folder that passed the gate: where it really is, its hash, and the base commit it matched."""

    folder: Path
    sha256: str
    base_commit: str
    files: int


def open_heldout(repo: str | os.PathLike, need_id: str, folder: str | os.PathLike, base: str = "main") -> Opened:
    """Checks 2 to 4 of the build gate (docs/contracts/F03.md 1b) for a need already known to be recorded.

    Raises HeldoutError with the reason when the commitment is not on `base`, the folder sits in or holds a
    worktree of `repo`, is empty, holds a symlink, or does not hash to the committed sha256."""
    repo_p = Path(repo)
    base_commit = resolve_base(repo_p, base)
    committed = committed_sha256(repo_p, need_id, base_commit)
    try:
        real = Path(os.path.realpath(os.fspath(folder), strict=True))
    except OSError as e:
        raise HeldoutError(f"held-out folder {folder} does not exist") from e
    clash = worktree_conflict(repo_p, real)
    if clash:
        raise HeldoutError(clash)
    entries = manifest(real)
    if not entries:
        raise HeldoutError(f"the held-out folder {real} holds no file")
    sha = hashlib.sha256(manifest_bytes(entries)).hexdigest()
    if sha != committed:
        raise HeldoutError(f"the held-out folder hashes to {sha}, not the {committed} committed on {base} "
                           f"({base_commit[:12]}); it changed after the commitment, or the commitment changed")
    return Opened(real, sha, base_commit, len(entries))
