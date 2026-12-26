"""Turn a verdict into a receipt: score both arms through the gate, write the receipt, commit it alone.

``publish`` is the product path. It reads the manifest from the base ref, runs ``run_fn`` once per arm per seed
through ``tanishi.observability.causal.verify_gain``, checks that the base ref's gate gives the same verdict on the
recorded scores (so the receipt will verify), and commits the receipt as one new commit on top of the candidate.
A rejection gets a receipt exactly as an acceptance does.
"""
from __future__ import annotations

import math
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tanishi.observability.causal import verify_gain
from tanishi.publisher import receipt as fmt
from tanishi.publisher._git import (
    GitError,
    ObjectStore,
    git,
    hidden_tracked_files,
    merge_base,
    resolve_base,
    resolve_commit,
    toplevel,
)
from tanishi.publisher.receipt import ReceiptError
from tanishi.publisher.verify import DEFAULT_BASE


class PublishError(RuntimeError):
    """``publish`` refused. Nothing was written and nothing was committed."""


def publish(
    *,
    repo: str | Path,
    entry: str,
    model: dict[str, str],
    run_fn: Callable[[str, int], float],
    base: str = DEFAULT_BASE,
) -> Path:
    """Judge ``HEAD`` of ``repo`` against ``base`` on the manifest's seeds and commit the receipt.

    ``run_fn(arm, seed)`` scores the arm (a full commit sha) on one seed; it is called exactly once per arm per
    seed. ``model`` is the model the executor really used and is recorded as given. Returns the absolute path of
    the receipt, which is committed as the only file of one new commit whose parent is the candidate.
    """
    if not callable(run_fn):
        raise PublishError("run_fn must be callable")
    try:
        root = toplevel(Path(repo))
    except GitError as exc:
        raise PublishError(f"{repo} is not a git working tree: {exc}") from None
    try:
        model = fmt.check_model(model)
        entry = fmt.check_entry_name(entry)
    except ReceiptError as exc:
        raise PublishError(str(exc)) from None
    _require_clean(root)

    try:
        store = ObjectStore(root)
        candidate = resolve_commit(root, "HEAD")
        _base_name, baseline = resolve_base(root, base)
        manifest = fmt.load_manifest(store, baseline, entry)
    except (GitError, ReceiptError) as exc:
        raise PublishError(str(exc)) from None
    if candidate == baseline:
        raise PublishError(f"HEAD is {base} itself; there is no candidate to judge")
    if model != manifest.model:
        raise PublishError(
            f"the executor used {model!r}, but the manifest for {entry} names {manifest.model!r}; "
            "a receipt for another model would not verify"
        )

    try:
        fmt.prefetch(store, [candidate, baseline])
        hashes = {
            "candidate": fmt.tree_hash(store, candidate),
            "baseline": fmt.tree_hash(store, baseline),
            "exam": fmt.file_set_hash(store, baseline, manifest.exam),
            "task_set": fmt.file_set_hash(store, baseline, manifest.task_set),
            "gate": fmt.file_set_hash(store, baseline, list(fmt.GATE_PATHS)),
        }
        attempt, previous = _next_attempt(store, candidate, baseline, entry)
    except (GitError, ReceiptError) as exc:
        raise PublishError(str(exc)) from None

    scores = _Recorder(run_fn, (baseline, candidate), manifest.seeds)
    verdict = fmt.verdict_dict(verify_gain(scores, baseline, candidate, manifest.seeds))
    base_scores = [scores.get(baseline, s) for s in manifest.seeds]
    cand_scores = [scores.get(candidate, s) for s in manifest.seeds]
    try:
        expected = fmt.judge(store, baseline, base_scores, cand_scores)
    except ReceiptError as exc:
        raise PublishError(str(exc)) from None
    if verdict != expected:
        raise PublishError(
            f"the checked-out gate gave {verdict!r} but the base ref's gate gives {expected!r} on the same scores; "
            "the receipt would not verify"
        )

    # run_fn may have touched the checkout; the scored code must still be the committed candidate.
    _require_clean(root)
    if resolve_commit(root, "HEAD") != candidate:
        raise PublishError("HEAD moved while the arms were scored; nothing was committed")

    receipt: dict[str, Any] = {
        "schema": fmt.SCHEMA,
        "entry": entry,
        "attempt": attempt,
        "previous": previous,
        "candidate": {"commit": candidate, "sha256": hashes["candidate"]},
        "baseline": {"commit": baseline, "sha256": hashes["baseline"]},
        "exam": {"paths": list(manifest.exam), "sha256": hashes["exam"]},
        "task_set": {"paths": list(manifest.task_set), "sha256": hashes["task_set"]},
        "gate": {"paths": list(fmt.GATE_PATHS), "sha256": hashes["gate"]},
        "model": dict(model),
        "seeds": list(manifest.seeds),
        "per_seed": [
            {"seed": s, "baseline": b, "candidate": c} for s, b, c in zip(manifest.seeds, base_scores, cand_scores)
        ],
        "verdict": verdict,
        "decision": "accepted" if verdict["real"] else "rejected",
        "created": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    return _commit(root, entry, attempt, candidate, receipt)


class _Recorder:
    """Wraps ``run_fn`` so the per-seed scores ``verify_gain`` does not return are kept, and refuses repeats."""

    def __init__(self, run_fn: Callable[[str, int], float], arms: tuple[str, str], seeds: list[int]) -> None:
        self._run_fn = run_fn
        self._arms = arms
        self._seeds = set(seeds)
        self._scores: dict[tuple[str, int], Any] = {}

    def __call__(self, arm: str, seed: int) -> float:
        if arm not in self._arms or seed not in self._seeds:
            raise PublishError(f"the gate asked for an arm or seed outside the manifest: {arm!r}, {seed!r}")
        if (arm, seed) in self._scores:
            raise PublishError(f"the gate asked for {arm[:12]} seed {seed} twice")
        value = self._run_fn(arm, seed)
        self._scores[(arm, seed)] = value
        return value

    def get(self, arm: str, seed: int) -> int | float:
        value = self._scores[(arm, seed)]
        # verify_gain has accepted it as a finite real number; keep ints and floats exactly as returned.
        if type(value) is int or type(value) is float:
            return value
        f = float(value)
        if not math.isfinite(f):
            raise PublishError(f"score for {arm[:12]} seed {seed} is not finite")
        return f


def _require_clean(root: Path) -> None:
    # git status skips files flagged assume-unchanged or skip-worktree, so a change to one would be scored but not
    # committed. A checkout with such flags cannot show that its files are the committed ones: refuse it.
    hidden = hidden_tracked_files(root)
    if hidden:
        raise PublishError(
            f"tracked files are hidden from git status by --assume-unchanged or --skip-worktree "
            f"({', '.join(hidden[:5])}); the scored code might not be the committed code. "
            "Clear the flags (git update-index --no-assume-unchanged / --no-skip-worktree) and publish again"
        )
    # An fsmonitor may report a file as unchanged without git looking at it; ask git to look.
    status = git(root, "-c", "core.fsmonitor=false", "status", "--porcelain=v1", "-z", "--untracked-files=no").stdout
    if status.strip(b"\0"):
        changed = [e[3:].decode("utf-8", "replace") for e in status.split(b"\0") if len(e) > 3]
        raise PublishError(
            f"the working tree has uncommitted changes to tracked files ({', '.join(changed[:5])}); "
            "the scored code would not be the committed code"
        )


def _next_attempt(store: ObjectStore, head: str, base: str, entry: str) -> tuple[int, str | None]:
    """The next attempt number for ``entry`` and the sha256 of the latest receipt.

    The history is the receipts at ``head`` together with those at the base ref, which a branch may not drop or
    change (verify refuses that), so the count continues from the base ref's attempts.
    """
    fork = merge_base(store.repo, head, base)
    history = fmt.entry_history(
        fmt.receipt_blobs(store, head),
        fmt.receipt_blobs(store, base),
        entry,
        fork=fmt.receipt_blobs(store, fork) if fork else None,
    )
    by_attempt = fmt.check_history(history, entry)
    if not by_attempt:
        return 1, None
    last = max(by_attempt)
    return last + 1, fmt.sha256_bytes(by_attempt[last][1])


def _commit(root: Path, entry: str, attempt: int, candidate: str, receipt: dict[str, Any]) -> Path:
    rel = f"{fmt.RECEIPTS_DIR}/{entry}/{entry}-attempt-{attempt}-{candidate[:12]}.json"
    path = root / rel
    if path.exists() or path.is_symlink():
        raise PublishError(f"{rel} already exists; nothing was committed")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(fmt.dumps(receipt))
    message = f"{entry}: receipt for attempt {attempt} ({receipt['decision']})\n\nCandidate {candidate}.\n"
    try:
        git(root, "add", "-f", "--", rel)
        # Hooks are skipped on purpose: the receipt commit must add this one file and nothing else.
        git(root, "commit", "-q", "--no-verify", "-m", message, "--", rel)
    except GitError as exc:
        git(root, "reset", "-q", "--", rel, check=False)
        path.unlink(missing_ok=True)
        raise PublishError(f"could not commit the receipt: {exc}") from None
    head = resolve_commit(root, "HEAD")
    parent = git(root, "rev-parse", f"{head}^").stdout.decode().strip()
    added = git(root, "diff-tree", "-r", "--no-commit-id", "--name-status", "-z", head).stdout.split(b"\0")
    if parent != candidate or [a for a in added if a] != [b"A", rel.encode()]:
        raise PublishError(f"the receipt commit {head[:12]} is not exactly one added file on the candidate")
    return path
