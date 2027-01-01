"""The receipt format (``tanishi.receipt/v1``), its hashes, the exam manifest, and the base ref's gate.

The format is public (docs/contracts/F06.md). Everything a receipt is checked against comes from the base ref:
the manifest ``build/exams/<entry>.json``, the exam and task-set files, and the gate code that judges the stored
scores. Nothing here trusts the working tree.
"""
from __future__ import annotations

import builtins
import dataclasses
import hashlib
import json
import math
import re
import sys
import types
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from tanishi.publisher._git import GitError, ObjectStore

SCHEMA = "tanishi.receipt/v1"
GATE_PATHS = ("tanishi/observability/attribution.py", "tanishi/observability/causal.py")
RECEIPTS_DIR = "receipts"
REHEARSAL_DIR = "rehearsal"  # rehearsal turns: rehearsal/<turn_id>/receipts/*.json (F10)
MANIFEST_DIR = "build/exams"
# The gate's own minimum; the manifest must name at least this many distinct seeds.
MIN_SEEDS = 5

_ENTRY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")


class ReceiptError(ValueError):
    """A receipt or manifest does not hold. The message says which rule broke."""


# ---------------------------------------------------------------------------------------------------------------
# Hashes


def file_set_line(path: bytes, content_sha256: str) -> bytes:
    return path + b"\0" + content_sha256.encode("ascii") + b"\n"


def file_set_hash_of(digests: dict[bytes, str]) -> str:
    """sha256 over ``path NUL sha256(content) LF`` for each path, paths sorted by their bytes."""
    h = hashlib.sha256()
    for path in sorted(digests):
        h.update(file_set_line(path, digests[path]))
    return h.hexdigest()


def file_set_hash(store: ObjectStore, commit: str, paths: Sequence[str]) -> str:
    """The file-set hash of ``paths`` at ``commit``. Every path must be a file there."""
    tree = store.tree(commit)
    oids: dict[bytes, str] = {}
    for p in paths:
        key = p.encode("utf-8")
        entry = tree.get(key)
        if entry is None or entry.type != "blob":
            raise ReceiptError(f"{p} is not a file at {commit[:12]}")
        oids[key] = entry.oid
    sha = store.blob_sha256(oids.values())
    return file_set_hash_of({k: sha[o] for k, o in oids.items()})


def tree_hash(store: ObjectStore, commit: str) -> str:
    """The file-set hash of every blob path of ``commit`` (symlinks included, submodules not)."""
    blobs = {path: e.oid for path, e in store.tree(commit).items() if e.type == "blob"}
    sha = store.blob_sha256(blobs.values())
    return file_set_hash_of({path: sha[oid] for path, oid in blobs.items()})


def prefetch(store: ObjectStore, commits: Iterable[str]) -> None:
    """Hash the blobs of several commits in one batch, so later hashing reads from the cache."""
    oids = [e.oid for c in commits for e in store.tree(c).values() if e.type == "blob"]
    store.blob_sha256(oids)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------------------------------------------
# Type checks


def is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def is_score(v: Any) -> bool:
    return (isinstance(v, (int, float)) and not isinstance(v, bool)) and math.isfinite(v)


def check_entry_name(entry: Any) -> str:
    if not isinstance(entry, str) or not _ENTRY.match(entry):
        raise ReceiptError(f"entry must be a short name such as F06, got {entry!r}")
    return entry


def check_model(model: Any, what: str = "model") -> dict[str, str]:
    if not isinstance(model, dict):
        raise ReceiptError(f"{what} must be an object with name and digest")
    name, digest = model.get("name"), model.get("digest")
    if not isinstance(name, str) or not name.strip():
        raise ReceiptError(f"{what}.name must be a non-blank string")
    if not isinstance(digest, str) or not digest.strip():
        raise ReceiptError(f"{what}.digest must be a non-blank string")
    return {"name": name, "digest": digest}


def check_seeds(seeds: Any, what: str = "seeds") -> list[int]:
    if not isinstance(seeds, list) or not all(is_int(s) for s in seeds):
        raise ReceiptError(f"{what} must be a list of plain ints")
    if len(set(seeds)) != len(seeds):
        raise ReceiptError(f"{what} repeat a seed")
    if len(seeds) < MIN_SEEDS:
        raise ReceiptError(f"{what} has {len(seeds)} seeds, the gate needs at least {MIN_SEEDS}")
    return list(seeds)


def check_paths(paths: Any, what: str) -> list[str]:
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p for p in paths):
        raise ReceiptError(f"{what} must be a non-empty list of repo paths")
    if len(set(paths)) != len(paths):
        raise ReceiptError(f"{what} lists a path twice")
    return list(paths)


def parse_created(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ReceiptError("created must be an ISO-8601 UTC time")
    text = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        raise ReceiptError(f"created is not an ISO-8601 time: {value!r}") from None
    if when.utcoffset() != timedelta(0):
        raise ReceiptError(f"created must be in UTC: {value!r}")
    return when


# ---------------------------------------------------------------------------------------------------------------
# JSON


def _no_constants(name: str) -> Any:
    raise ReceiptError(f"receipt holds the non-finite number {name}")


def loads(data: bytes, what: str = "receipt") -> Any:
    """Parse JSON strictly: UTF-8, no NaN or Infinity, no duplicate keys."""

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in items:
            if k in out:
                raise ReceiptError(f"{what} repeats the key {k!r}")
            out[k] = v
        return out

    try:
        text = data.decode("utf-8")
        value = json.loads(text, parse_constant=_no_constants, object_pairs_hook=pairs)
    except ReceiptError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ReceiptError(f"{what} is not valid JSON: {exc}") from None
    _check_finite(value, what)
    return value


def _check_finite(value: Any, what: str) -> None:
    stack = [value]
    while stack:
        v = stack.pop()
        if isinstance(v, float) and not math.isfinite(v):
            raise ReceiptError(f"{what} holds a non-finite number")
        if isinstance(v, dict):
            stack.extend(v.values())
        elif isinstance(v, list):
            stack.extend(v)


def dumps(receipt: dict[str, Any]) -> bytes:
    return (json.dumps(receipt, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")


# ---------------------------------------------------------------------------------------------------------------
# The manifest


@dataclass(frozen=True)
class Manifest:
    entry: str
    exam: list[str]
    task_set: list[str]
    seeds: list[int]
    model: dict[str, str]


def manifest_path(entry: str) -> str:
    return f"{MANIFEST_DIR}/{check_entry_name(entry)}.json"


def load_manifest(store: ObjectStore, base_commit: str, entry: str) -> Manifest:
    """The manifest for ``entry`` as it is at ``base_commit``."""
    path = manifest_path(entry)
    try:
        raw = store.file_at(base_commit, path)
    except GitError:
        raise ReceiptError(f"no manifest {path} at the base ref") from None
    m = loads(raw, f"manifest {path}")
    if not isinstance(m, dict):
        raise ReceiptError(f"manifest {path} is not an object")
    if m.get("entry") != entry:
        raise ReceiptError(f"manifest {path} names entry {m.get('entry')!r}, not {entry!r}")
    return Manifest(
        entry=entry,
        exam=check_paths(m.get("exam"), f"manifest {path} exam"),
        task_set=check_paths(m.get("task_set"), f"manifest {path} task_set"),
        seeds=check_seeds(m.get("seeds"), f"manifest {path} seeds"),
        model=check_model(m.get("model"), f"manifest {path} model"),
    )


# ---------------------------------------------------------------------------------------------------------------
# The base ref's gate

_GATE_MODULES: dict[str, types.ModuleType] = {}


def _guarded_import(name: str, globals: Any = None, locals: Any = None, fromlist: Any = (), level: int = 0) -> Any:
    # The base gate must not pull in code from this checkout: that code is what a PR can change.
    if level != 0 or name == "tanishi" or name.startswith("tanishi."):
        raise ImportError(f"the base ref's gate may not import {name!r} from the checkout")
    return builtins.__import__(name, globals, locals, fromlist, level)


def base_gate(store: ObjectStore, base_commit: str) -> types.ModuleType:
    """The base ref's ``attribution`` module, loaded from the object store under a private name.

    Its ``is_real_gain`` is the gate's verdict on two score lists. The module never comes from the working tree,
    so a branch that edits the gate cannot change how its own receipt is judged.
    """
    source = store.file_at(base_commit, GATE_PATHS[0])
    key = sha256_bytes(source)
    if key in _GATE_MODULES:
        return _GATE_MODULES[key]
    name = f"_tanishi_publisher_base_gate_{key[:16]}"
    module = types.ModuleType(name)
    module.__file__ = f"<{base_commit[:12]}:{GATE_PATHS[0]}>"
    module.__dict__["__builtins__"] = {**builtins.__dict__, "__import__": _guarded_import}
    sys.modules[name] = module  # dataclasses looks the module up while it builds Verdict
    try:
        exec(compile(source, module.__file__, "exec"), module.__dict__)  # noqa: S102 - code from the base ref
    except BaseException:
        sys.modules.pop(name, None)
        raise
    if not callable(getattr(module, "is_real_gain", None)):
        sys.modules.pop(name, None)
        raise ReceiptError("the base ref's gate has no is_real_gain")
    _GATE_MODULES[key] = module
    return module


def verdict_dict(verdict: Any) -> dict[str, Any]:
    """``dataclasses.asdict`` of a gate verdict, with effect, noise and threshold as floats."""
    d = dataclasses.asdict(verdict)
    for k in ("effect", "noise", "threshold"):
        d[k] = float(d[k])
    return d


def judge(store: ObjectStore, base_commit: str, baseline: list[Any], candidate: list[Any]) -> dict[str, Any]:
    """The base ref's gate verdict on the stored scores: ``is_real_gain(baseline, candidate)``, no min_effect."""
    gate = base_gate(store, base_commit)
    try:
        verdict = gate.is_real_gain(list(baseline), list(candidate))
    except (ValueError, OverflowError) as exc:
        raise ReceiptError(f"the base ref's gate refuses these scores: {exc}") from None
    d = verdict_dict(verdict)
    if not all(math.isfinite(d[k]) for k in ("effect", "noise", "threshold")):
        raise ReceiptError("the scores overflow a float")
    return d


# ---------------------------------------------------------------------------------------------------------------
# The attempt history


def rehearsal_receipts_dir(path: str) -> str | None:
    """``rehearsal/<turn_id>/receipts`` when ``path`` (repo-relative, ``/``-separated) is a ``.json`` file in that
    folder or below it, else None. A rehearsal's receipts chain with their siblings there (docs/contracts/F10.md)."""
    parts = path.split("/")
    if (len(parts) >= 4 and parts[0] == REHEARSAL_DIR and parts[2] == RECEIPTS_DIR and path.endswith(".json")
            and all(part not in ("", ".", "..") for part in parts)):
        return "/".join(parts[:3])
    return None


def receipt_files(root: Path, extra_dir: str | None = None) -> list[Path]:
    """Every ``.json`` file under ``root/receipts``, at any depth, and under ``root/<extra_dir>`` when given."""
    found: set[Path] = set()
    for folder in (RECEIPTS_DIR, extra_dir):
        if folder is None:
            continue
        top = root / folder
        if top.is_dir():
            found.update(p for p in top.rglob("*.json") if p.is_file())
    return sorted(found)


def is_receipt_path(path: bytes | str, extra_dir: str | None = None) -> bool:
    """A ``.json`` file under ``receipts/`` (or under ``extra_dir``), at any depth (repo-relative, ``/``-separated)."""
    p = path.decode("utf-8", "surrogateescape") if isinstance(path, bytes) else path
    if not p.endswith(".json"):
        return False
    return p.startswith(RECEIPTS_DIR + "/") or (extra_dir is not None and p.startswith(extra_dir + "/"))


def receipt_blobs(store: ObjectStore, commit: str, extra_dir: str | None = None) -> dict[str, bytes]:
    """The bytes of every receipt blob in the tree of ``commit``, by repo path (``extra_dir`` as in receipt_files).

    A symlink counts too, with its target as content: it is not JSON, so the history it sits in is refused rather
    than read past.
    """
    files = {
        path.decode("utf-8", "surrogateescape"): e.oid
        for path, e in store.tree(commit).items()
        if e.type == "blob" and is_receipt_path(path, extra_dir)
    }
    blobs = store.read_blobs(files.values())
    return {path: blobs[oid] for path, oid in files.items()}


def entry_history(
    branch: dict[str, bytes],
    base: dict[str, bytes],
    entry: str,
    *,
    fork: dict[str, bytes] | None = None,
) -> list[tuple[str, bytes, Any]]:
    """The receipts of ``entry``: the base ref's, which are expected values, plus the ones the branch adds.

    ``branch`` and ``base`` map receipt paths to their bytes on the branch and at the base ref; ``fork`` is the same
    at the commit where the branch left the base (their merge base), when there is one. A branch may only add
    receipts: one that changes a receipt the base ref holds, or deletes a receipt it had when it forked, is refused,
    so a branch cannot drop or relabel an earlier attempt and start its count again. A base receipt the branch does
    not have still counts, so the attempt history is never shorter than the base ref's.
    """
    for path, data in sorted(base.items()):
        if path in branch and branch[path] != data:
            raise ReceiptError(f"the branch changes {path}, a receipt on the base ref; a branch may only add receipts")
        if path not in branch and fork is not None and fork.get(path) == data:
            raise ReceiptError(f"the branch deletes {path}, a receipt on the base ref; a branch may only add receipts")
    history: list[tuple[str, bytes, Any]] = []
    for path, data in sorted({**branch, **base}.items()):
        try:
            parsed = loads(data, path)
        except ReceiptError as exc:
            # A receipt that cannot be read could hide an attempt, so the history cannot be checked.
            raise ReceiptError(f"cannot read {path}, so the attempt history is unknown: {exc}") from None
        if isinstance(parsed, dict) and parsed.get("entry") == entry:
            history.append((path, data, parsed))
    return history


def attempt_of(receipt: Any) -> int:
    attempt = receipt.get("attempt") if isinstance(receipt, dict) else None
    if not is_int(attempt) or attempt < 1:
        raise ReceiptError("attempt must be an int >= 1")
    return attempt


def check_history(history: list[tuple[str, bytes, Any]], entry: str) -> dict[int, tuple[str, bytes, Any]]:
    """Check that the receipts of ``entry`` carry the attempts 1..N once each and that ``previous`` links them.

    ``history`` holds ``(name, bytes, parsed)`` for the entry's receipts. Returns them by attempt.
    """
    by_attempt: dict[int, tuple[str, bytes, Any]] = {}
    for name, raw, parsed in history:
        n = attempt_of(parsed)
        if n in by_attempt:
            raise ReceiptError(f"attempt {n} of {entry} appears twice: {by_attempt[n][0]} and {name}")
        by_attempt[n] = (name, raw, parsed)
    if sorted(by_attempt) != list(range(1, len(by_attempt) + 1)):
        raise ReceiptError(f"the attempts of {entry} are {sorted(by_attempt)}, not 1..{len(by_attempt)}")
    for n, (name, _raw, parsed) in by_attempt.items():
        if "previous" not in parsed:
            raise ReceiptError(f"{name} has no previous field")
        want = None if n == 1 else sha256_bytes(by_attempt[n - 1][1])
        if parsed["previous"] != want:
            raise ReceiptError(
                f"{name} (attempt {n}) has previous {parsed['previous']!r}, expected {want!r}"
                + (" (null for attempt 1)" if n == 1 else f" (sha256 of {by_attempt[n - 1][0]})")
            )
    return by_attempt


def check_hex64(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _HEX64.match(value):
        raise ReceiptError(f"{what} must be a lowercase hex sha256")
    return value


def check_commit_id(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _COMMIT.match(value):
        raise ReceiptError(f"{what} must be a full 40-hex commit id")
    return value
