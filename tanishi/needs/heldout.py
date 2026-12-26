"""The held-out folder: its hash (the manifest rule), its commitment on the base branch, and the build gate.

The manifest rule. Every regular file under the folder, recursively, by its POSIX path relative to the folder,
sorted by the UTF-8 bytes of that path. One line per file, `<sha256 hex of its bytes>  <path>\\n` (as `sha256sum`
prints), and the folder's hash is the sha256 hex of those lines concatenated. Nothing is skipped; a symlink,
device, socket or pipe anywhere under the folder, or a name holding a newline, makes the folder unhashable.

The commitment is `commitments[<need_id>] = {"source": "heldout-dir", "sha256": ...}` in
build/HELDOUT_COMMITMENTS.json as committed on the base ref (read from git's objects, never from a working tree).
The base ref is the branch itself: a short name means `refs/heads/<name>` exactly, never a tag, a file in the git
dir or an abbreviated object id that `git rev-parse <name>` would also accept, and every read passes
`--no-replace-objects`, so a `git replace` ref cannot swap the content of the base commit or its blobs. All
worktrees share one .git, so any builder could make those refs.

What a hash proves: the folder is byte for byte the one committed. It does not prove a builder never read it.
That needs the folder to be unreadable by the builder's OS user, which is the owner's setup (docs/contracts/F03.md,
part 3). The gate does refuse a folder any worktree of the repo can reach, as a path inside it, and a held-out file
with a second name (a hard link) anywhere, since that name may sit in a builder's checkout.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

COMMITMENTS_PATH = "build/HELDOUT_COMMITMENTS.json"
SOURCE = "heldout-dir"
_HEX64 = re.compile(r"[0-9a-f]{64}")
_CHUNK = 1 << 20


class HeldoutError(ValueError):
    """The folder, the repo or the commitment is not what the gate needs. The message says why."""


class GitError(RuntimeError):
    """A git command the gate ran failed. The message holds the command's name and its stderr, clipped."""


# Variables that would point git at another repository, index or object store than `repo`'s own, or turn replace
# refs back on under another name.
_LOCATING = frozenset({"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR",
                       "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_PREFIX", "GIT_REPLACE_REF_BASE"})


def git(repo: Path, *args: str) -> str:
    """Run one git command in `repo` with replace refs off, and return its stdout, stripped.

    The gate has its own runner (not tanishi.loop.land's), so the code it trusts lives in tanishi/needs/."""
    env = {k: v for k, v in os.environ.items() if k not in _LOCATING}
    env.update(LC_ALL="C", GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1")
    try:
        proc = subprocess.run(["git", "--no-replace-objects", "-C", os.fspath(repo), *args], capture_output=True,
                              env=env, check=False, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise GitError(f"git {args[0]} could not run: {e}") from e
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()[:500]
        raise GitError(f"git {args[0]} failed ({proc.returncode}): {err}")
    return proc.stdout.decode("utf-8", "surrogateescape").strip()


def _file_sha256(path: str, single_link: bool = False) -> str:
    """sha256 of a regular file, opened without following a link, so a file swapped for a link is refused.

    With `single_link`, a file with more than one name (a hard link) is refused: the other name may be inside a
    builder's checkout, where the held-out bytes are readable while this folder is not."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as e:
        raise HeldoutError(f"cannot read {path}: {e.strerror or e}") from e
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise HeldoutError(f"{path} is not a regular file")
        if single_link and st.st_nlink != 1:
            raise HeldoutError(f"{path} has {st.st_nlink} names (hard links); another name for it can sit in a "
                               "builder's checkout, so the held-out set is not sealed")
        h = hashlib.sha256()
        while chunk := os.read(fd, _CHUNK):
            h.update(chunk)
        return h.hexdigest()
    finally:
        os.close(fd)


def manifest(folder: str | os.PathLike, *, single_link: bool = False) -> list[tuple[str, str]]:
    """[(relative POSIX path, sha256 hex)] for every file under `folder`, in manifest order.

    Raises HeldoutError when the folder is missing, is not a directory, or holds anything that is not a regular file
    or a directory (a symlink included, wherever it points), and with `single_link` when a file has a hard link."""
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
    return [(rel, _file_sha256(path, single_link)) for _key, rel, path in files]


def manifest_bytes(entries: list[tuple[str, str]]) -> bytes:
    return b"".join(sha.encode("ascii") + b"  " + os.fsencode(rel) + b"\n" for rel, sha in entries)


def folder_hash(folder: str | os.PathLike) -> str:
    """The folder's hash under the manifest rule (see the module docstring)."""
    return hashlib.sha256(manifest_bytes(manifest(folder))).hexdigest()


# ---------------------------------------------------------------------------------------------------- the repo

def base_refname(base: str) -> str:
    """The full ref name the gate reads for `base`: `refs/heads/<base>` for a branch name, or `base` itself when it
    is already a full name under refs/. Never a tag, a file in the git dir or an object id."""
    if not isinstance(base, str) or not base or base.startswith("-") or base != base.strip():
        raise HeldoutError(f"base ref {base!r} is not a ref name")
    return base if base.startswith("refs/") else f"refs/heads/{base}"


def resolve_base(repo: Path, base: str) -> str:
    """The commit id the branch `base` points at in `repo` (see base_refname). Raises HeldoutError if `repo` is not
    a git repo, `base` is not a valid ref name, or that exact ref does not exist or names no commit."""
    full = base_refname(base)
    try:
        git(repo, "rev-parse", "--git-dir")
    except (GitError, OSError) as e:
        raise HeldoutError(f"{repo} is not a git repository: {e}") from e
    try:
        git(repo, "check-ref-format", full)
    except GitError as e:
        raise HeldoutError(f"base ref {base!r} is not a valid ref name") from e
    try:
        listed = git(repo, "show-ref", "--verify", full).split()
    except GitError as e:
        raise HeldoutError(f"base ref {base!r} does not name a commit in {repo}: there is no ref {full}") from e
    if len(listed) != 2 or listed[1] != full or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", listed[0]):
        raise HeldoutError(f"base ref {base!r} ({full}) does not resolve to one object in {repo}")
    try:
        return git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{listed[0]}^{{commit}}")
    except GitError as e:
        raise HeldoutError(f"base ref {base!r} ({full}) does not name a commit in {repo}") from e


def committed_sha256(repo: Path, need_id: str, base_commit: str) -> str:
    """The held-out sha256 committed for `need_id` in build/HELDOUT_COMMITMENTS.json on `base_commit`."""
    try:  # cat-file: the stored bytes, never a textconv or filter a builder could configure
        text = git(repo, "cat-file", "blob", f"{base_commit}:{COMMITMENTS_PATH}")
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
    entries = manifest(real, single_link=True)
    if not entries:
        raise HeldoutError(f"the held-out folder {real} holds no file")
    sha = hashlib.sha256(manifest_bytes(entries)).hexdigest()
    if sha != committed:
        raise HeldoutError(f"the held-out folder hashes to {sha}, not the {committed} committed on {base} "
                           f"({base_commit[:12]}); it changed after the commitment, or the commitment changed")
    return Opened(real, sha, base_commit, len(entries))
