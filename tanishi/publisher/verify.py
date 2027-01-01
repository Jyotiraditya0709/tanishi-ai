"""Verify a receipt on a clone: every hash and the verdict recompute exactly, against values read from the base ref.

``verify`` returns the list of problems (empty when the receipt verifies). It never trusts a value the receipt or
the branch supplies when the base ref has its own: the manifest, the exam and task-set files, and the gate code all
come from the base ref (decision D6).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tanishi.publisher import receipt as fmt
from tanishi.publisher._git import (
    GitError,
    ObjectStore,
    commit_exists,
    commits_between,
    is_ancestor,
    merge_base,
    paths_changed_by,
    resolve_base,
    resolve_commit,
    toplevel,
)
from tanishi.publisher.receipt import ReceiptError

DEFAULT_BASE = "origin/main"


@dataclass
class Result:
    """What verify found. ``ok`` is True only when there are no problems."""

    receipt: str
    problems: list[str] = field(default_factory=list)
    data: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return not self.problems


def verify(receipt_path: str | Path, *, repo: str | Path = ".", base: str = DEFAULT_BASE) -> Result:
    """Verify the receipt at ``receipt_path`` (relative to ``repo``, or absolute) against ``base``."""
    result = Result(str(receipt_path))
    try:
        _verify(Path(repo), Path(receipt_path), base, result)
    except (ReceiptError, GitError, OSError) as exc:
        result.problems.append(str(exc))
    return result


def _field(obj: dict[str, Any], key: str, where: str = "receipt") -> Any:
    if key not in obj:
        raise ReceiptError(f"{where} has no {key} field")
    return obj[key]


def _object(obj: dict[str, Any], key: str) -> dict[str, Any]:
    value = _field(obj, key)
    if not isinstance(value, dict):
        raise ReceiptError(f"{key} must be an object")
    return value


def _verify(repo: Path, path: Path, base: str, result: Result) -> None:
    root = toplevel(repo)
    file = path if path.is_absolute() else Path(repo) / path
    raw = file.read_bytes()
    r = fmt.loads(raw)
    if not isinstance(r, dict):
        raise ReceiptError("the receipt is not a JSON object")
    result.data = r
    problems = result.problems

    # 1. Schema, entry and the manifest at the base ref.
    if _field(r, "schema") != fmt.SCHEMA:
        raise ReceiptError(f"schema is {r['schema']!r}, not {fmt.SCHEMA!r}")
    entry = fmt.check_entry_name(_field(r, "entry"))
    store = ObjectStore(root)
    _base_name, base_commit = resolve_base(root, base)
    manifest = fmt.load_manifest(store, base_commit, entry)

    candidate = _object(r, "candidate")
    baseline = _object(r, "baseline")
    cand_commit = fmt.check_commit_id(_field(candidate, "commit", "candidate"), "candidate.commit")
    base_arm = fmt.check_commit_id(_field(baseline, "commit", "baseline"), "baseline.commit")
    cand_sha = fmt.check_hex64(_field(candidate, "sha256", "candidate"), "candidate.sha256")
    base_sha = fmt.check_hex64(_field(baseline, "sha256", "baseline"), "baseline.sha256")

    # 2. Exam, task set, gate, model and seeds against the manifest.
    for key, want_paths in (("exam", manifest.exam), ("task_set", manifest.task_set), ("gate", list(fmt.GATE_PATHS))):
        section = _object(r, key)
        paths = _field(section, "paths", key)
        digest = fmt.check_hex64(_field(section, "sha256", key), f"{key}.sha256")
        if paths != want_paths:
            problems.append(f"{key}.paths is {paths!r}, the base ref has {want_paths!r}")
            continue
        at_base = fmt.file_set_hash(store, base_commit, want_paths)
        if digest != at_base:
            problems.append(f"{key}.sha256 is {digest}, recomputed at the base ref it is {at_base}")

    model = fmt.check_model(_field(r, "model"))
    if model != manifest.model:
        problems.append(f"model is {model!r}, the manifest at the base ref names {manifest.model!r}")

    seeds = _field(r, "seeds")
    if seeds != manifest.seeds or not all(fmt.is_int(s) for s in seeds):
        problems.append(f"seeds are {seeds!r}, the manifest at the base ref has {manifest.seeds!r} in that order")
    rows = _field(r, "per_seed")
    if not isinstance(rows, list):
        raise ReceiptError("per_seed must be a list")
    base_scores: list[Any] = []
    cand_scores: list[Any] = []
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ReceiptError(f"per_seed[{i}] must be an object")
        seed, b, c = (_field(row, k, f"per_seed[{i}]") for k in ("seed", "baseline", "candidate"))
        if not fmt.is_int(seed):
            raise ReceiptError(f"per_seed[{i}].seed must be a plain int")
        if not fmt.is_score(b) or not fmt.is_score(c):
            raise ReceiptError(f"per_seed[{i}] scores must be finite JSON numbers, got {b!r} and {c!r}")
        base_scores.append(b)
        cand_scores.append(c)
    row_seeds = [row["seed"] for row in rows]
    if row_seeds != manifest.seeds:
        problems.append(f"per_seed rows run over seeds {row_seeds!r}, the manifest has {manifest.seeds!r}")

    # 3. The commits.
    head = resolve_commit(root, "HEAD")
    in_history = False
    if not commit_exists(root, cand_commit):
        problems.append(f"candidate commit {cand_commit} is not in this clone")
    elif not is_ancestor(root, cand_commit, head):
        problems.append(f"candidate commit {cand_commit} is not HEAD or an ancestor of it")
    else:
        in_history = True
    if not commit_exists(root, base_arm):
        problems.append(f"baseline commit {base_arm} is not in this clone")
    elif not is_ancestor(root, base_arm, base_commit):
        problems.append(f"baseline commit {base_arm} is not {base} or an ancestor of it")
    if cand_commit == base_arm:
        problems.append("candidate and baseline are the same commit")
    arms = [c for c in (cand_commit, base_arm) if commit_exists(root, c)]
    fmt.prefetch(store, arms)
    for name, commit, stored in (("candidate", cand_commit, cand_sha), ("baseline", base_arm, base_sha)):
        if commit in arms:
            actual = fmt.tree_hash(store, commit)
            if stored != actual:
                problems.append(f"{name}.sha256 is {stored}, the tree of {commit[:12]} hashes to {actual}")

    # 4. The verdict, recomputed by the base ref's gate on the stored scores.
    stored_verdict = _object(r, "verdict")
    expected = fmt.judge(store, base_commit, base_scores, cand_scores)
    problems.extend(_compare_verdict(stored_verdict, expected))
    decision = _field(r, "decision")
    want_decision = "accepted" if expected["real"] else "rejected"
    if decision != want_decision:
        problems.append(f"decision is {decision!r}, the gate's verdict means {want_decision!r}")
    fmt.parse_created(_field(r, "created"))

    # A rehearsal receipt (rehearsal/<turn_id>/receipts/*.json) chains with its siblings in that folder (F10).
    sibling_dir = _rehearsal_dir(root, file)

    # An acceptance vouches for the candidate's code only: everything committed after it must be receipts (D19).
    if in_history and "accepted" in (decision, want_decision):
        problems.extend(_code_after_candidate(root, cand_commit, head, sibling_dir))

    # 5. Attempts and the previous-hash chain over this entry's receipts, the base ref's included.
    fmt.attempt_of(r)
    _field(r, "previous")
    history = _history(root, store, base_commit, head, file, raw, r, entry, sibling_dir)
    fmt.check_history(history, entry)


def _compare_verdict(stored: dict[str, Any], expected: dict[str, Any]) -> list[str]:
    problems = []
    for key in sorted(set(stored) | set(expected)):
        if key not in stored:
            problems.append(f"verdict has no {key} field")
            continue
        if key not in expected:
            problems.append(f"verdict has a field {key!r} the gate does not give")
            continue
        got, want = stored[key], expected[key]
        # Exact: same JSON type (a bool is not an int, an int is not a float) and the same value.
        if type(got) is not type(want) or got != want:
            problems.append(f"verdict.{key} is {got!r}, the base ref's gate gives {want!r}")
    return problems


def _rehearsal_dir(root: Path, file: Path) -> str | None:
    """``rehearsal/<turn_id>/receipts`` when the verified file sits there inside this clone, else None."""
    try:
        rel = file.resolve().relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        return None
    return fmt.rehearsal_receipts_dir(rel)


def _after_candidate_ok(path: bytes, sibling_dir: str | None) -> bool:
    """What may follow an accepted candidate: receipts; for a rehearsal receipt also its own turn's record (the
    later candidates' configs, receipts, transcript, held-out copy and turn.json under rehearsal/<turn_id>/) and
    rehearsal/README.md. Product code, tests and docs never may."""
    if fmt.is_receipt_path(path, sibling_dir):
        return True
    if sibling_dir is None:
        return False
    p = path.decode("utf-8", "surrogateescape")
    turn_dir = sibling_dir.rsplit("/", 1)[0]
    return p.startswith(turn_dir + "/") or p == f"{fmt.REHEARSAL_DIR}/README.md"


def _turn_candidate_commits(root: Path, sibling_dir: str) -> set[str]:
    """The candidate commits named by the receipts in this rehearsal turn's receipts folder."""
    found: set[str] = set()
    for p in fmt.receipt_files(root, sibling_dir):
        try:
            found.add(json.loads(p.read_bytes())["candidate"]["commit"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return found


def _code_after_candidate(root: Path, candidate: str, head: str, sibling_dir: str | None = None) -> list[str]:
    """Problems for every commit after ``candidate`` (up to ``head``) that changes anything but receipt files (for a
    rehearsal receipt: anything outside its own turn's folder and rehearsal/README.md)."""
    problems = []
    config_path = f"{sibling_dir.rsplit('/', 1)[0]}/config.json".encode() if sibling_dir else None
    own = _turn_candidate_commits(root, sibling_dir) if sibling_dir else set()
    for commit in commits_between(root, candidate, head):
        other = [p for p in paths_changed_by(root, commit) if not _after_candidate_ok(p, sibling_dir)]
        # config.json is the candidate's code: only a later attempt's own candidate commit (named by a receipt of
        # this turn) may change it (D33).
        if config_path is not None and commit not in own:
            other += [p for p in paths_changed_by(root, commit) if p == config_path]
        if other:
            shown = ", ".join(p.decode("utf-8", "replace") for p in other[:5])
            problems.append(
                f"commit {commit[:12]} after the accepted candidate {candidate[:12]} changes {shown}"
                + (f" and {len(other) - 5} more" if len(other) > 5 else "")
                + "; an accepted receipt covers only its candidate's code, so only receipts may follow it"
                + (" (and, for a rehearsal, its own turn's record)" if sibling_dir else "")
            )
    return problems


def _history(
    root: Path,
    store: ObjectStore,
    base_commit: str,
    head: str,
    file: Path,
    raw: bytes,
    parsed: dict[str, Any],
    entry: str,
    sibling_dir: str | None = None,
) -> list[tuple[str, bytes, Any]]:
    """This entry's receipts: the base ref's, the ones under ``receipts/`` here (and, for a rehearsal receipt, under
    its own ``rehearsal/<turn_id>/receipts/``), and the one being verified."""
    target = file.resolve()
    branch: dict[str, bytes] = {}
    target_name = None
    for p in fmt.receipt_files(root, sibling_dir):
        name = p.relative_to(root).as_posix()
        if p.resolve() == target:
            target_name = name
            branch[name] = raw
        else:
            branch[name] = p.read_bytes()
    fork_commit = merge_base(root, head, base_commit)
    fork = fmt.receipt_blobs(store, fork_commit, sibling_dir) if fork_commit else None
    history = fmt.entry_history(branch, fmt.receipt_blobs(store, base_commit, sibling_dir), entry, fork=fork)
    if target_name is None:
        history.append((str(file), raw, parsed))
    return history
