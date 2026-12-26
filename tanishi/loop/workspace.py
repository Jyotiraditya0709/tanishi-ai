"""Workspaces for the loop: what a candidate changed, whether it touched an exam, and whether it moved since.

A workspace is a copy of the repo without `.git` (made by the runner's `workspace_factory`). `manifest()` reads it
into {relative path: Entry}, one entry per regular file or symlink, the bytes included, so the bytes that are hashed
are the bytes that are committed. Interpreter and test-runner caches (`__pycache__`, `.pytest_cache`, ...) are not
part of a candidate: `tidy()` deletes them (and empty directories, which git cannot hold) before a workspace is read.
Deleting is not enough on its own: a `.pyc` planted between two reads is run in place of the source it claims to
compile, and the next purge erases the evidence. So `foreign()` lists every cache or empty directory present in a
workspace without touching it, and the runner requires that list to be empty for a workspace that is not being run.

Protected and exam paths (IL1 assumption 2) are matched on the NFKC case-folded path, so `CONSTITUTION/rules.md`
is `constitution/rules.md`. Creating, editing, deleting or changing the mode of any of them rejects the candidate.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import stat
import unicodedata
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

# The repo's protected paths (CLAUDE.md, build/graph.yaml), the exams (IL1 assumption 2) and the parts that decide a
# verdict: the gate, the finish-line checks and their commitments, and this loop itself. A prefix ending in "/" is a
# directory; anything else is one file.
PROTECTED = (
    "constitution/", "warden/", "vault/", "reality/", "builder_vault/", "tanishi/guard/", ".github/", "CLAUDE.md",
    "build/graph.yaml", "build/agents/", "scripts/check_protected_paths.py",
)
EXAMS = (
    "tests/", "tanishi/arena/verifiers.py", "tanishi/arena/practice/", "tanishi/arena/sealed.py",
    "tanishi/observability/attribution.py", "tanishi/observability/causal.py",
    "build/checks/", "build/HELDOUT_COMMITMENTS.json", "tanishi/loop/",
    # The rest of the judge: experiments.seed_scores pairs the ledger rows, and tanishi/sandbox is the default
    # workspace_factory that confines an untrusted candidate. An accepted edit to either changes every later verdict.
    "tanishi/observability/experiments.py", "tanishi/sandbox/",
    # The need gate (F03): the held-out commitment check and the query cap the loop must pass before it builds.
    "tanishi/needs/",
)
# What decides how a test suite runs, outside tests/: pytest loads conftest.py from the rootdir and every directory
# it collects, reads its config (and `addopts`, `-p plugin`) from these files, and `python -m pytest` run from the
# workspace imports pytest, pluggy or a sitecustomize from it first. Any of them rewrites the regression suite's
# result without touching tests/. Matched by file name at any depth (config files: at the root).
HARNESS_NAMES = frozenset({"conftest.py", "sitecustomize.py", "usercustomize.py", "pytest.py", "py.py", "pluggy.py"})
HARNESS_DIRS = frozenset({"_pytest", "pytest", "pluggy"})
HARNESS_ROOT = ("pytest.ini", ".pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml")
# Git reads these from the tree itself; a candidate has no business changing how the repo is read.
GIT_CONTROL = (".gitattributes", ".gitmodules")
CACHE_DIRS = frozenset({"__pycache__", ".pytest_cache", ".hypothesis", ".mypy_cache", ".ruff_cache"})

MODE_FILE = "100644"
MODE_EXEC = "100755"
MODE_LINK = "120000"


@dataclass(frozen=True)
class Entry:
    """One path of a workspace: its git mode and its bytes (a symlink's bytes are its target)."""

    mode: str
    data: bytes

    def blob_id(self, object_format: str = "sha1") -> str:
        """The id git gives these bytes as a blob, so a workspace can be compared with a tree without git."""
        h = hashlib.new(object_format)
        h.update(b"blob %d\0" % len(self.data))
        h.update(self.data)
        return h.hexdigest()


@dataclass(frozen=True)
class Change:
    """One path the candidate changed. `op` is "add", "edit", "delete" or "mode"; `entry` is None for a delete."""

    path: str
    op: str
    entry: Entry | None


def fold(path: str) -> str:
    """The form protected paths are compared in: NFKC, case-folded, forward slashes."""
    return unicodedata.normalize("NFKC", path).casefold().replace("\\", "/")


def _matches(path: str, rules: Iterable[str]) -> bool:
    p = fold(path)
    for rule in rules:
        r = fold(rule)
        if p == r.rstrip("/") or (r.endswith("/") and p.startswith(r)):
            return True
    return False


def forbidden(changes: Iterable[Change], extra_protected: Iterable[str] = ()) -> list[str]:
    """Why each change may not land, as one line per offending path. Empty when the candidate is allowed."""
    protected = (*PROTECTED, *extra_protected)
    out = []
    for c in changes:
        parts = fold(c.path).split("/")
        if _matches(c.path, protected):
            out.append(f"protected path {c.path} ({c.op})")
        elif _matches(c.path, EXAMS):
            out.append(f"exam or verifier path {c.path} ({c.op})")
        elif (parts[-1] in HARNESS_NAMES or parts[-1].endswith(".pth") or set(parts[:-1]) & HARNESS_DIRS
              or _matches(c.path, HARNESS_ROOT)):
            out.append(f"exam harness path {c.path} ({c.op}): it changes how the protected suite runs")
        elif ".git" in parts or _matches(c.path, GIT_CONTROL):
            out.append(f"protected git control path {c.path} ({c.op})")
        elif c.entry is not None and c.entry.mode == MODE_LINK:
            out.append(f"protected: symlink {c.path} ({c.op}); a candidate may not add or change links")
    return out


def purge_caches(root: Path) -> None:
    """Delete every cache directory (CACHE_DIRS) under `root`, without following links."""
    for dirpath, dirnames, _ in os.walk(root, followlinks=False):
        for d in [d for d in dirnames if d in CACHE_DIRS]:
            target = Path(dirpath) / d
            if target.is_symlink():
                target.unlink()
            else:
                shutil.rmtree(target)
        dirnames[:] = [d for d in dirnames if d not in CACHE_DIRS]


def _empty_dirs(root: Path) -> list[Path]:
    """Every directory under `root` (not `root` itself, links not followed) that holds no file or link at any depth,
    deepest first."""
    out: list[Path] = []
    holds: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(root, topdown=False, followlinks=False):
        here = Path(dirpath)
        links = [d for d in dirnames if (here / d).is_symlink()]
        if filenames or links or any(str(here / d) in holds for d in dirnames):
            holds.add(str(here))
        elif here != Path(root):
            out.append(here)
    return out


def tidy(root: Path) -> None:
    """Delete every cache directory and then every empty directory under `root`: what is left is what a manifest
    reads, and what git could hold."""
    purge_caches(root)
    for d in _empty_dirs(root):
        d.rmdir()


def foreign(root: Path) -> list[str]:
    """What a tidied workspace must not hold, listed without changing anything: every cache directory (CACHE_DIRS,
    at any depth) and every empty directory, as slash-separated relative paths. Code run from a workspace reads both
    (a `.pyc` in `__pycache__` is imported in place of its source; a directory can be a namespace package), yet
    neither is in its manifest, so a workspace that holds one does not run as its hashed bytes."""
    root = Path(root)
    out: list[str] = []
    for dirpath, dirnames, _ in os.walk(root, followlinks=False):
        for d in dirnames:
            if d in CACHE_DIRS:
                out.append((Path(dirpath) / d).relative_to(root).as_posix())
        dirnames[:] = [d for d in dirnames if d not in CACHE_DIRS]
    out.extend(d.relative_to(root).as_posix() for d in _empty_dirs(root)
               if not (set(d.relative_to(root).parts) & CACHE_DIRS))
    return sorted(out)


def fingerprint(root: Path) -> tuple:
    """Every path under `root` (and `root`), caches and directories included, by inode: relative path, mode, inode,
    size, mtime and ctime, without reading any bytes. The kernel moves a path's ctime on every write, chmod and
    rename, and a directory's when an entry is added to or removed from it, and an unprivileged process cannot set
    it back. So an equal fingerprint means nothing under `root` was touched, not even a change that was undone; a
    different one says only that something was, and the full check decides."""
    root = Path(root)
    out = []
    st = os.lstat(root)
    out.append((".", st.st_mode, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
    stack = [str(root)]
    base = len(str(root)) + 1
    while stack:
        d = stack.pop()
        with os.scandir(d) as it:
            for e in it:
                est = e.stat(follow_symlinks=False)
                out.append((e.path[base:], est.st_mode, est.st_ino, est.st_size, est.st_mtime_ns, est.st_ctime_ns))
                if stat.S_ISDIR(est.st_mode):
                    stack.append(e.path)
    out.sort()
    return tuple(out)


def prune(root: Path, keep: Iterable[str]) -> list[str]:
    """Delete every file and link under `root` whose relative path is not in `keep`, then tidy. Returns what was
    deleted. The runner keeps exactly HEAD's paths, so an ignored or factory-added file never reaches an arm."""
    root = Path(root)
    keep = set(keep)
    gone = [p for p in manifest(root) if p not in keep]
    for rel in gone:
        os.unlink(root / rel)
    tidy(root)
    return gone


def manifest(root: Path) -> dict[str, Entry]:
    """Every regular file and symlink under `root` (caches skipped), keyed by its slash-separated relative path.

    Anything else (a socket, a fifo, a device) raises ValueError: it cannot be committed, so it cannot be scored.
    """
    root = Path(root)
    out: dict[str, Entry] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        keep = []
        for d in sorted(dirnames):
            if d in CACHE_DIRS:
                continue
            full = Path(dirpath) / d
            if full.is_symlink():  # os.walk lists a link to a directory as a directory; it is a link
                filenames.append(d)
            else:
                keep.append(d)
        dirnames[:] = keep
        for name in sorted(filenames):
            full = Path(dirpath) / name
            rel = full.relative_to(root).as_posix()
            st = os.lstat(full)
            if stat.S_ISLNK(st.st_mode):
                out[rel] = Entry(MODE_LINK, os.fsencode(os.readlink(full)))
            elif stat.S_ISREG(st.st_mode):
                mode = MODE_EXEC if st.st_mode & stat.S_IXUSR else MODE_FILE
                out[rel] = Entry(mode, full.read_bytes())
            else:
                raise ValueError(f"{rel} is neither a file nor a link")
    return dict(sorted(out.items()))


def diff(before: Mapping[str, Entry], after: Mapping[str, Entry]) -> list[Change]:
    """What changed from `before` to `after`, sorted by path."""
    out = []
    for path in sorted(set(before) | set(after)):
        a, b = before.get(path), after.get(path)
        if a == b:
            continue
        if a is None:
            out.append(Change(path, "add", b))
        elif b is None:
            out.append(Change(path, "delete", None))
        elif a.data == b.data:
            out.append(Change(path, "mode", b))
        else:
            out.append(Change(path, "edit", b))
    return out


def digest(entries: Mapping[str, Entry]) -> str:
    """sha256 of a whole workspace: every path, mode and content, in path order. Same bytes, same digest."""
    h = hashlib.sha256()
    for path in sorted(entries):
        e = entries[path]
        name = path.encode("utf-8", "surrogateescape")
        h.update(b"%d:%s %s %s\n" % (len(name), name, e.mode.encode(), hashlib.sha256(e.data).hexdigest().encode()))
    return h.hexdigest()


def describe(changes: Iterable[Change], max_chars: int = 20000) -> list[dict]:
    """The changes as plain JSON for the ledger: path, op, mode and, for text, the new contents (clipped)."""
    out, budget = [], max_chars
    for c in changes:
        item: dict = {"path": c.path, "op": c.op}
        if c.entry is not None:
            item["mode"] = c.entry.mode
            item["bytes"] = len(c.entry.data)
            try:
                text = c.entry.data.decode("utf-8")
            except UnicodeDecodeError:
                item["text"] = None
            else:
                item["text"] = text[:budget]
                if len(text) > budget:
                    item["clipped"] = len(text) - budget
                budget = max(0, budget - len(text))
        out.append(item)
    return out


@contextmanager
def sandbox_workspace(repo: Path) -> Iterator[Path]:
    """The default workspace: the working copy of an untrusted `tanishi.sandbox.Sandbox` over `repo`.

    Raises `SandboxUnavailable` where no isolating backend exists (macOS without Docker); the runner treats that
    as a rejection, never as permission to build the candidate somewhere less confined.
    """
    from tanishi.sandbox import (
        Sandbox,  # imported here: picking a backend probes the machine
    )

    with Sandbox(worktree=repo, trusted=False) as sb:
        if sb.workdir is None:
            raise RuntimeError("the sandbox opened without a working copy")
        yield sb.workdir
