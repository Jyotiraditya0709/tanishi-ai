"""Git plumbing for the publisher: read commits, trees and blobs without touching the working tree.

Everything is read through ``git`` itself, so the values come from the object store (the base ref, the candidate
commit), never from files on disk that a branch could have edited. Blob contents are read in one
``git cat-file --batch`` process per call, not one process per file.
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

_OID = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")


class GitError(RuntimeError):
    """A git command failed or git returned something unexpected."""


def _env() -> dict[str, str]:
    env = dict(os.environ)
    # Plumbing output must not depend on the user's locale, pager or terminal.
    env["GIT_PAGER"] = "cat"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("LC_ALL", "C")
    return env


def git(repo: Path, *args: str, input: bytes | None = None, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    """Run ``git -C repo args`` and return the finished process (stdout and stderr as bytes)."""
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        input=input,
        capture_output=True,
        env=_env(),
        check=False,
    )
    if check and proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise GitError(f"git {' '.join(args)} failed: {err or f'exit {proc.returncode}'}")
    return proc


def toplevel(path: Path) -> Path:
    out = git(path, "rev-parse", "--show-toplevel").stdout.decode("utf-8", "surrogateescape").strip()
    return Path(out)


def resolve_commit(repo: Path, ref: str) -> str:
    """The full object id of the commit ``ref`` names. Raises ``GitError`` when it names no commit."""
    if not isinstance(ref, str) or not ref or ref.startswith("-") or any(c in ref for c in "\0\n"):
        raise GitError(f"not a usable ref: {ref!r}")
    proc = git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}", check=False)
    oid = proc.stdout.decode("ascii", "replace").strip()
    if proc.returncode != 0 or not _OID.match(oid):
        raise GitError(f"{ref!r} does not name a commit here")
    return oid


def commit_exists(repo: Path, oid: str) -> bool:
    if not _OID.match(oid):
        return False
    proc = git(repo, "cat-file", "-t", oid, check=False)
    return proc.returncode == 0 and proc.stdout.strip() == b"commit"


def is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    """True when ``ancestor`` is ``descendant`` or one of its ancestors."""
    proc = git(repo, "merge-base", "--is-ancestor", ancestor, descendant, check=False)
    if proc.returncode not in (0, 1):
        raise GitError(proc.stderr.decode("utf-8", "replace").strip() or "git merge-base failed")
    return proc.returncode == 0


@dataclass(frozen=True)
class Entry:
    mode: str
    type: str
    oid: str


def ls_tree(repo: Path, commit: str) -> dict[bytes, Entry]:
    """Every entry of ``git ls-tree -r`` at ``commit``, keyed by its path as raw bytes."""
    out = git(repo, "ls-tree", "-r", "-z", "--full-tree", commit).stdout
    entries: dict[bytes, Entry] = {}
    for record in out.split(b"\0"):
        if not record:
            continue
        meta, sep, path = record.partition(b"\t")
        parts = meta.split(b" ")
        if not sep or len(parts) != 3:
            raise GitError(f"unexpected ls-tree line {record!r}")
        mode, kind, oid = (p.decode("ascii") for p in parts)
        entries[path] = Entry(mode, kind, oid)
    return entries


@dataclass
class ObjectStore:
    """Reads trees and blobs of one repository, with caches, so a verify run reads each object once."""

    repo: Path
    _trees: dict[str, dict[bytes, Entry]] = field(default_factory=dict)
    _blob_sha256: dict[str, str] = field(default_factory=dict)

    def tree(self, commit: str) -> dict[bytes, Entry]:
        if commit not in self._trees:
            self._trees[commit] = ls_tree(self.repo, commit)
        return self._trees[commit]

    def read_blobs(self, oids: Iterable[str]) -> dict[str, bytes]:
        """Contents of the given blobs, in one ``git cat-file --batch`` process."""
        wanted = list(dict.fromkeys(oids))
        if not wanted:
            return {}
        for oid in wanted:
            if not _OID.match(oid):
                raise GitError(f"not an object id: {oid!r}")
        out = git(self.repo, "cat-file", "--batch", input="".join(f"{o}\n" for o in wanted).encode()).stdout
        blobs: dict[str, bytes] = {}
        pos = 0
        for oid in wanted:
            nl = out.find(b"\n", pos)
            if nl < 0:
                raise GitError("git cat-file --batch ended early")
            header = out[pos:nl].split(b" ")
            if len(header) != 3 or header[0].decode("ascii") != oid:
                raise GitError(f"git cat-file --batch: unexpected header {out[pos:nl]!r}")
            if header[1] != b"blob":
                raise GitError(f"{oid} is a {header[1].decode('ascii', 'replace')}, not a blob")
            size = int(header[2])
            start = nl + 1
            blobs[oid] = out[start : start + size]
            if len(blobs[oid]) != size or out[start + size : start + size + 1] != b"\n":
                raise GitError("git cat-file --batch: short read")
            pos = start + size + 1
        return blobs

    def blob_sha256(self, oids: Iterable[str]) -> dict[str, str]:
        """Lowercase hex sha256 of each blob's content."""
        wanted = list(dict.fromkeys(oids))
        missing = [o for o in wanted if o not in self._blob_sha256]
        for oid, data in self.read_blobs(missing).items():
            self._blob_sha256[oid] = hashlib.sha256(data).hexdigest()
        return {o: self._blob_sha256[o] for o in wanted}

    def file_at(self, commit: str, path: str) -> bytes:
        """The content of the file ``path`` at ``commit``. Raises ``GitError`` when it is not a file there."""
        entry = self.tree(commit).get(path.encode("utf-8"))
        if entry is None or entry.type != "blob":
            raise GitError(f"{path} is not a file at {commit[:12]}")
        return self.read_blobs([entry.oid])[entry.oid]
