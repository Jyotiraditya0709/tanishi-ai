"""The loop runner (IL1): one failing Practice task in, one candidate out, accepted only on a real, reproduced gain.

    runner = LoopRunner(repo=..., analyst=..., proposer=..., unit_tests=..., regression=..., scorer=..., sealed=...,
                        practice_tasks=[...], frontier_tasks=[...], seeds=[...], confirm_seeds=[...])
    result = runner.run({"task_id": "p-03", "score": 0.0, "reason": "wrong number"})

Every heavy part is injected (the exam, tests/loop/test_runner.py at a8ec60c, supplies deterministic fakes):

    analyst(failure) -> {"diagnosis", "hypothesis", "predicted_gain", "cost"[, "confidence"]}
    proposer(workspace, hypothesis) -> {"summary", "cost"}         edits files in `workspace`
    unit_tests(workspace) -> bool      regression(workspace) -> bool        only `True` passes
    scorer(arm, slice, task_id, seed, workspace) -> (score, cost) | score    arm "parent" | "candidate"
    sealed(arm, workspace, seed) -> (score, cost) | score
    workspace_factory(repo) -> context manager yielding a copy of the repo without .git
        (None: an untrusted tanishi.sandbox.Sandbox's working copy; SandboxUnavailable is a rejection)
    need: tanishi.needs.gate.HeldoutBinding | None     the need (F03) whose held-out set this build is bound to

One run, in this order; any stage that fails ends the run as a rejection with a reason:

 1. `loop_failure` event. With a `need` bound: the need's build gate (`tanishi.needs.gate.start_build`) must pass
    (the held-out hash committed on the need's base ref, the folder outside every worktree and unchanged) and the
    need must have a held-out query left, or the run is rejected before any model is called.
    The repo must be clean against HEAD (tracked files, and no untracked file git does not ignore); HEAD is the parent.
 2. analyse: the analyst's diagnosis, hypothesis and finite predicted gain (`loop_diagnosis`, `loop_hypothesis`).
    A value prediction `{"gain": predicted_gain}` about `loop:<task>` goes into the CS5 ledger before anything is built.
 3. build: the proposer edits a fresh workspace. What it changed is the diff of the workspace before and after,
    checked against HEAD's tree. Every fresh workspace is made HEAD first: caches and empty directories go, and so does
    every path HEAD does not hold (an ignored file the factory copied); every path it keeps must have HEAD's bytes
    and mode, or the run is rejected. An empty diff, or any touch of a protected, exam or verifier
    path (workspace.forbidden), rejects the whole candidate before any test runs. The workspace digest is
    `candidate_sha` (`loop_candidate`).
 4. unit tests, then the protected regression suite, on the candidate. A red unit test stops the run before any
    score or sealed query is spent.
 5. score: both arms (the parent in its own fresh workspace) on every Practice and Frontier task for every seed and
    confirmation seed, interleaved by `observability.experiments.interleave`, each score a row in the experiments
    ledger. Then the sealed check for both arms on the same seeds. A raising or non-finite score rejects.
    Each call runs with a fresh private bytecode cache (PYTHONPYCACHEPREFIX and sys.pycache_prefix point at a new
    temporary directory), so Python neither reads nor writes `__pycache__` inside either workspace. Before every
    call the arm's workspace must hold exactly its hashed paths and bytes and no cache or empty directory; after every
    call the arm's workspace is tidied and must hash as built, and the other arm's workspace must hold no cache or
    empty directory. So code run for one arm cannot change what the other arm runs (its bytes, an added path, an
    untracked file or a planted `.pyc`): the plant is refused before the other arm runs it, so a plant that puts the
    bytes back while it runs is refused too.
    The interpreter both arms share is checked as well (`loop.sitewatch`): every interpreter started during a call
    reports its site area (site-packages, standard library, PYTHONPATH, prefix), and before and after every call
    (unit tests and regression suite included) no root or startup file there (`*.pth`, `sitecustomize`,
    `usercustomize`) may have changed since the run began, and before the decision no path under them may have.
    Changes are found by inode change time, so one that was undone still counts. The whole run keeps bytecode out
    of the site area.
 6. decide: the workspaces must still hash as built (tamper check); each arm's workspace is also hashed right after
    every scorer and sealed call on it, so every score is a score of that arm's own bytes. With a `need` bound, the
    sealed check of one run is one held-out query: it is charged to the need (gate re-run, cap enforced) before the
    first sealed call, and a refusal rejects the run. The gate is
    `attribution.is_real_gain` on the per-seed means of the scores the collaborators returned (held in memory) over
    the tasks the candidate was not tuned on (the failing task is scored and reported but left out), once on `seeds`
    and once on the disjoint `confirm_seeds`; both must be real. The ledger rows must still equal those scores, row
    for row: candidate code runs while it is scored and the ledger is a file it can reach, so the ledger is checked,
    never trusted. A real drop on the sealed check rejects. Nothing the candidate wrote is read by the decision.
 7. land (accepted only): a commit of exactly the hashed bytes plus `build/loop/<run_id>.json` (the evidence), on a
    new branch `loop/<run_id>`, made with git plumbing; the working tree, index, HEAD and every other branch stay.

Every run, whatever happens, resolves its prediction (`{"gain": measured}`, 0.0 when nothing was measured), emits
`loop_decision`, writes one summary experiments row (meta.decision, reason, human_minutes 0, the change itself on a
rejection; cost = every cost the collaborators reported) and runs inside `events.task_scope(run_id)` and a trace span,
so `trace.load(run_id)` finds it. That includes a run a collaborator ends with SystemExit (a rejection) or that is
interrupted (KeyboardInterrupt and the like: recorded as a rejection, then re-raised). No step asks a human:
human_minutes is always 0.
"""
from __future__ import annotations

import json
import logging
import math
import numbers
import os
import shutil
import statistics
import sys
import tempfile
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tanishi.core_state import events, predictions
from tanishi.core_state.db import migrate, open_db
from tanishi.loop import land as git_land
from tanishi.loop import sitewatch
from tanishi.loop import workspace as wsp
from tanishi.needs import gate as need_gate
from tanishi.needs import records as need_records
from tanishi.observability import experiments, trace
from tanishi.observability.attribution import Verdict, is_real_gain

logger = logging.getLogger(__name__)

ACTOR = "loop.runner"
MIN_SEEDS = 5  # per seed set; E2's floor (decision D5 refuses fewer than five)
EVIDENCE_DIR = "build/loop"
DEFAULT_CONFIDENCE = 0.5
MAX_TEXT = 2000  # diagnosis, hypothesis, summaries and reasons kept in records are clipped to this


@dataclass(frozen=True)
class LoopResult:
    """What one run decided. `branch`, `commit` and `evidence_path` are set only when `accepted`."""

    accepted: bool
    reason: str
    run_id: str
    branch: str | None = None
    commit: str | None = None
    evidence_path: str | None = None
    human_minutes: float = 0.0
    cost: float = 0.0
    candidate_sha: str | None = None
    stage: str = ""
    effect: float | None = None
    confirm_effect: float | None = None


class _Rejected(Exception):
    def __init__(self, stage: str, reason: str) -> None:
        super().__init__(reason)
        self.stage = stage
        self.reason = reason


@dataclass
class _Run:
    run_id: str
    failure: dict
    stage: str = "start"
    cost: float = 0.0
    parent: str | None = None
    analysis: dict | None = None
    prediction_id: str | None = None
    candidate_sha: str | None = None
    changes: list[wsp.Change] | None = None
    summary: str = ""
    effect: float | None = None
    confirm_effect: float | None = None
    branch: str | None = None
    commit: str | None = None
    evidence_path: str | None = None
    labels: tuple[str, str] | None = None
    parent_sha: str | None = None
    heldout_sha256: str | None = None
    heldout_query: int | None = None
    workspaces: dict[str, Path] = field(default_factory=dict)  # {arm: workspace} once both exist
    # The interpreter site area (site-packages, stdlib, PYTHONPATH) of every interpreter seen; set as the run starts.
    site: sitewatch.SiteWatch | None = None
    pruned: list[str] = field(default_factory=list)  # paths HEAD lacks, deleted from a fresh copy
    # {arm: workspace.fingerprint} taken when that workspace last hashed as built with no cache or empty directory.
    verified: dict[str, tuple] = field(default_factory=dict)
    # Every ledger row this run wrote ({row id: score}) and the verdict scores ({arm: {seed: {task: score}}}), kept
    # in memory: the decision is made from these, and the ledger is only checked against them.
    rows: dict[str, float] = field(default_factory=dict)
    verdict_scores: dict[str, dict[int, dict[str, float]]] = field(
        default_factory=lambda: {"parent": {}, "candidate": {}})


def _clip(text: Any) -> str:
    s = text if isinstance(text, str) else repr(text)
    return s if len(s) <= MAX_TEXT else s[:MAX_TEXT] + f"... [{len(s) - MAX_TEXT} more chars]"


def _why(exc: BaseException) -> str:
    return _clip(f"{type(exc).__name__}: {exc}")


def _is_number(x: Any) -> bool:
    return isinstance(x, numbers.Real) and not isinstance(x, bool)


@contextmanager
def _private_bytecode() -> Iterator[None]:
    """Run one collaborator call with its own empty bytecode cache, outside every workspace: Python then never imports
    a `.pyc` from a workspace's `__pycache__` (nor writes one there), in this process or in any child that inherits
    the environment. The directory is new for each call and deleted after it, so code run in one call cannot plant
    bytecode for the next."""
    prefix = tempfile.mkdtemp(prefix="tanishi-loop-pyc-")
    saved_env, saved_sys = os.environ.get("PYTHONPYCACHEPREFIX"), sys.pycache_prefix
    os.environ["PYTHONPYCACHEPREFIX"] = prefix
    sys.pycache_prefix = prefix
    try:
        yield
    finally:
        sys.pycache_prefix = saved_sys
        if saved_env is None:
            os.environ.pop("PYTHONPYCACHEPREFIX", None)
        else:
            os.environ["PYTHONPYCACHEPREFIX"] = saved_env
        shutil.rmtree(prefix, ignore_errors=True)


@contextmanager
def _nothing() -> Iterator[None]:
    yield


def _seed_list(name: str, seeds: Any) -> list[int]:
    if isinstance(seeds, (str, bytes)) or not isinstance(seeds, Sequence):
        raise ValueError(f"{name} must be a list of ints")  # noqa: TRY004 - every bad argument is a ValueError
    out = list(seeds)
    if any(isinstance(s, bool) or not isinstance(s, int) for s in out):
        raise ValueError(f"{name} must hold plain ints")
    if len(set(out)) != len(out):
        raise ValueError(f"{name} must not repeat")
    if len(out) < MIN_SEEDS:
        raise ValueError(f"{name} needs at least {MIN_SEEDS} seeds, got {len(out)}")
    return out


def _task_list(name: str, tasks: Any, *, allow_empty: bool = False) -> list[str]:
    if isinstance(tasks, (str, bytes)) or not isinstance(tasks, Sequence):
        raise ValueError(f"{name} must be a list of task ids")  # noqa: TRY004
    out = list(tasks)
    if any(not isinstance(t, str) or not t.strip() for t in out):
        raise ValueError(f"{name} must hold non-empty str task ids")
    if len(set(out)) != len(out):
        raise ValueError(f"{name} must not repeat")
    if not out and not allow_empty:
        raise ValueError(f"{name} is empty: a gate over no tasks is never a pass")
    return out


class LoopRunner:
    """Runs one improvement attempt per `run()`. See the module docstring."""

    def __init__(self, *, repo: str | Path, analyst: Callable, proposer: Callable, unit_tests: Callable,
                 regression: Callable, scorer: Callable, sealed: Callable, practice_tasks: Sequence[str],
                 frontier_tasks: Sequence[str], seeds: Sequence[int], confirm_seeds: Sequence[int],
                 workspace_factory: Callable | None = None,
                 need: need_gate.HeldoutBinding | None = None) -> None:
        for name, fn in (("analyst", analyst), ("proposer", proposer), ("unit_tests", unit_tests),
                         ("regression", regression), ("scorer", scorer), ("sealed", sealed)):
            if not callable(fn):
                raise TypeError(f"{name} must be callable")
        if workspace_factory is not None and not callable(workspace_factory):
            raise TypeError("workspace_factory must be callable or None")
        if need is not None and not isinstance(need, need_gate.HeldoutBinding):
            raise TypeError("need must be a tanishi.needs.gate.HeldoutBinding or None")
        self.need = need
        self.practice_tasks = _task_list("practice_tasks", practice_tasks)
        self.frontier_tasks = _task_list("frontier_tasks", frontier_tasks)
        self.seeds = _seed_list("seeds", seeds)
        self.confirm_seeds = _seed_list("confirm_seeds", confirm_seeds)
        if set(self.seeds) & set(self.confirm_seeds):
            raise ValueError("seeds and confirm_seeds must be disjoint: a gain is confirmed on seeds it never saw")
        self.repo = Path(repo).resolve()
        try:
            git_land.head(self.repo)
        except (git_land.GitError, OSError) as e:
            raise ValueError(f"repo {self.repo} is not a git repository with a commit: {e}") from e
        self.analyst, self.proposer = analyst, proposer
        self.unit_tests, self.regression = unit_tests, regression
        self.scorer, self.sealed = scorer, sealed
        self.workspace_factory = workspace_factory or wsp.sandbox_workspace

    # ------------------------------------------------------------------ the run

    def run(self, failure: dict) -> LoopResult:
        """One attempt at the failing Practice task `failure` ({"task_id", "score", "reason"}).

        Raises ValueError, writing nothing, when `failure` does not name one of `practice_tasks`. Everything else that
        goes wrong is a rejection with a reason and full records.
        """
        if not isinstance(failure, dict):
            raise ValueError("failure must be a dict with a task_id")  # noqa: TRY004
        task_id = failure.get("task_id")
        if not isinstance(task_id, str) or task_id not in self.practice_tasks:
            raise ValueError(f"failure task_id {task_id!r} is not one of the Practice tasks")
        score = failure.get("score")
        reason = failure.get("reason")
        clean = {"task_id": task_id,
                 "score": float(score) if _is_number(score) and math.isfinite(score) else None,
                 "reason": _clip(reason) if isinstance(reason, str) else None}
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        r = _Run(run_id=f"loop-{stamp}-{uuid.uuid4().hex[:12]}", failure=clean)

        interrupted: BaseException | None = None
        with events.task_scope(r.run_id), trace.span("loop.run", run_id=r.run_id, task=task_id) as root:
            try:
                with _private_bytecode():  # the whole run: nothing it imports writes bytecode into the site area
                    accepted_reason = self._attempt(r)
                accepted, reason, stage = True, accepted_reason, "landed"
            except _Rejected as rej:
                accepted, reason, stage = False, rej.reason, rej.stage
            except SystemExit as e:
                # Code a collaborator runs in-process (the candidate's main(), an argparse error) called sys.exit():
                # that is the candidate failing, and the attempt is still counted.
                logger.warning("loop run %s: SystemExit at %s", r.run_id, r.stage)
                accepted, reason, stage = False, f"rejected: SystemExit at {r.stage}: {_why(e)}", r.stage
            except Exception as e:  # noqa: BLE001 - our own failure must never become an acceptance
                logger.warning("loop run %s failed inside the runner: %s", r.run_id, type(e).__name__)
                accepted, reason, stage = False, f"rejected: the runner failed at {r.stage}: {_why(e)}", r.stage
            except BaseException as e:  # noqa: BLE001 - KeyboardInterrupt and the like: recorded, then re-raised
                interrupted = e
                accepted, reason, stage = False, f"rejected: interrupted at {r.stage}: {_why(e)}", r.stage
            if not accepted:
                r.branch = r.commit = r.evidence_path = None
            r.stage = stage
            self._finish(r, accepted, reason)
            root.set(accepted=accepted, stage=stage, cost=r.cost, candidate_sha=r.candidate_sha)
            if interrupted is not None:
                raise interrupted

        return LoopResult(accepted=accepted, reason=reason, run_id=r.run_id, branch=r.branch, commit=r.commit,
                          evidence_path=r.evidence_path, human_minutes=0.0, cost=r.cost,
                          candidate_sha=r.candidate_sha, stage=stage, effect=r.effect,
                          confirm_effect=r.confirm_effect)

    def _emit(self, r: _Run, kind: str, **payload: Any) -> None:
        events.emit(kind, {"run_id": r.run_id, **payload}, actor=ACTOR)

    def _add_cost(self, r: _Run, who: str, cost: Any) -> None:
        if cost is None:
            return
        if not _is_number(cost) or not math.isfinite(cost) or cost < 0:
            raise _Rejected(r.stage, f"rejected: {who} reported an invalid cost {cost!r}")
        r.cost += float(cost)

    def _attempt(self, r: _Run) -> str:
        """Every stage up to and including landing. Returns the acceptance reason or raises _Rejected."""
        self._emit(r, "loop_failure", **r.failure)
        r.site = sitewatch.SiteWatch()
        if self.need is not None:
            self._need_gate(r)

        r.stage = "parent"
        r.parent = git_land.head(self.repo)
        changed = git_land.dirty(self.repo)
        if changed:
            raise _Rejected(r.stage, "rejected: the repo has uncommitted changes to tracked files "
                                     f"({', '.join(changed[:5])}); a candidate is only ever built on HEAD")
        extra = git_land.untracked(self.repo)
        if extra:
            raise _Rejected(r.stage, f"rejected: the repo has {len(extra)} untracked file(s) "
                                     f"({', '.join(extra[:5])}); a copy of it is not HEAD, and the parent arm is "
                                     "only ever scored on HEAD")
        head_tree = git_land.tree(self.repo, r.parent)
        fmt = git_land.object_format(self.repo)

        analysis = self._analyse(r)
        hypothesis = {"failure": dict(r.failure), "diagnosis": analysis["diagnosis"],
                      "hypothesis": analysis["hypothesis"], "predicted_gain": analysis["predicted_gain"]}

        with ExitStack() as stack:
            r.stage = "build"
            try:
                cand_ws = Path(stack.enter_context(self.workspace_factory(self.repo))).resolve()
            except Exception as e:
                raise _Rejected(r.stage, f"rejected: no workspace to build the candidate in: {_why(e)}") from e
            if cand_ws == self.repo or self.repo in cand_ws.parents:
                raise _Rejected(r.stage, "rejected: the workspace is inside the repo; a candidate is built in a copy")
            start = self._fresh(r, cand_ws, head_tree, fmt, "the candidate's")

            r.stage = "propose"
            try:
                with trace.span("loop.propose"):
                    report = self.proposer(cand_ws, hypothesis)
            except Exception as e:
                raise _Rejected(r.stage, f"rejected: the proposer failed: {_why(e)}") from e
            if not isinstance(report, dict):
                raise _Rejected(r.stage, "rejected: the proposer returned no report")
            self._add_cost(r, "the proposer", report.get("cost"))
            r.summary = _clip(report.get("summary") if isinstance(report.get("summary"), str) else "")

            r.stage = "candidate"
            built = self._read(r, cand_ws)
            changes = wsp.diff(start, built)
            r.changes = changes
            r.candidate_sha = wsp.digest(built)
            self._emit(r, "loop_candidate", candidate_sha=r.candidate_sha, summary=r.summary,
                       changes=[{"path": c.path, "op": c.op} for c in changes])
            if not changes:
                raise _Rejected(r.stage, "rejected: the candidate changed nothing")
            bad = wsp.forbidden(changes, self._graph_protected(r.parent))
            if bad:
                raise _Rejected(r.stage, "rejected: the candidate touches protected or exam paths, so it is never "
                                         "scored: " + "; ".join(bad[:10]))

            r.workspaces["candidate"] = cand_ws
            self._suite(r, "unit_tests", self.unit_tests, cand_ws, "unit tests")
            self._suite(r, "regression", self.regression, cand_ws, "the protected regression suite")
            self._check_unchanged(r, cand_ws, r.candidate_sha, "the candidate")

            r.stage = "parent_workspace"
            try:
                parent_ws = Path(stack.enter_context(self.workspace_factory(self.repo))).resolve()
            except Exception as e:
                raise _Rejected(r.stage, f"rejected: no workspace for the parent arm: {_why(e)}") from e
            parent_entries = self._fresh(r, parent_ws, head_tree, fmt, "the parent's")
            if parent_entries != start:
                raise _Rejected(r.stage, "rejected: the parent's workspace differs from the copy the candidate was "
                                         "built from; the arms would not share a parent")
            parent_sha = r.parent_sha = wsp.digest(parent_entries)
            r.workspaces["parent"] = parent_ws
            self._check_unchanged(r, cand_ws, r.candidate_sha, "the candidate")

            conn = open_db()
            try:
                migrate(conn)
                r.labels = (f"{r.run_id}/parent@{r.parent[:12]}", f"{r.run_id}/candidate@{r.candidate_sha[:16]}")
                tuned_scores = self._score(r, conn, parent_ws, cand_ws)
                sealed_scores = self._seal(r, conn, parent_ws, cand_ws)
                r.stage = "tamper"
                self._check_unchanged(r, cand_ws, r.candidate_sha, "the candidate")
                self._check_unchanged(r, parent_ws, parent_sha, "the parent")
                self._site(r, "after scoring", deep=True)
                r.stage = "gate"
                main_v, confirm_v, sealed_v, tuned = self._decide(r, conn, sealed_scores, tuned_scores)
            finally:
                conn.close()

            # The bytes that land are read once more and must hash as built: the committed bytes are the scored ones.
            r.stage = "land"
            final = self._read(r, cand_ws)
            if wsp.digest(final) != r.candidate_sha:
                raise _Rejected("tamper", "rejected: the candidate changed after it was built")
            landed_changes = wsp.diff(start, final)

        reason = (f"accepted: {main_v.reason} on seeds {self.seeds}; reproduced on {self.confirm_seeds}: "
                  f"{confirm_v.reason}; sealed held ({sealed_v.reason})")
        self._land(r, landed_changes, reason, main_v, confirm_v, sealed_v, tuned)
        return reason

    # ------------------------------------------------------------------ stages

    def _analyse(self, r: _Run) -> dict:
        r.stage = "analyse"
        try:
            with trace.span("loop.analyse"):
                analysis = self.analyst(dict(r.failure))
        except Exception as e:
            raise _Rejected(r.stage, f"rejected: the analyst failed: {_why(e)}") from e
        if not isinstance(analysis, dict):
            raise _Rejected(r.stage, "rejected: the analyst returned no analysis")
        self._add_cost(r, "the analyst", analysis.get("cost"))
        diagnosis, hyp, gain = analysis.get("diagnosis"), analysis.get("hypothesis"), analysis.get("predicted_gain")
        missing = [name for name, ok in (
            ("diagnosis", isinstance(diagnosis, str) and diagnosis.strip()),
            ("hypothesis", isinstance(hyp, str) and hyp.strip()),
            ("a finite predicted_gain", _is_number(gain) and math.isfinite(gain)),
        ) if not ok]
        if missing:
            raise _Rejected(r.stage, f"rejected: the analysis has no {', no '.join(missing)}; nothing was built")
        r.analysis = {"diagnosis": _clip(diagnosis), "hypothesis": _clip(hyp), "predicted_gain": float(gain)}
        self._emit(r, "loop_diagnosis", task_id=r.failure["task_id"], diagnosis=r.analysis["diagnosis"])
        self._emit(r, "loop_hypothesis", hypothesis=r.analysis["hypothesis"], predicted_gain=float(gain))
        confidence = analysis.get("confidence")
        if not (_is_number(confidence) and 0.0 <= confidence <= 1.0):
            confidence = DEFAULT_CONFIDENCE
        r.prediction_id = predictions.predict_value(f"loop:{r.failure['task_id']}", {"gain": float(gain)},
                                                    float(confidence))
        return {"diagnosis": diagnosis, "hypothesis": hyp, "predicted_gain": float(gain)}

    def _need_gate(self, r: _Run) -> None:
        """The bound need's build gate, before anything is built: an unknown need, a commitment missing from (or
        changed on) the base ref, a held-out folder a worktree can reach or that changed, or a need with no held-out
        query left rejects the run."""
        r.stage = "need"
        b = self.need
        need = need_records.get(b.need_id)
        if need is not None:
            used = need_records.queries_used(b.need_id)
            if used >= need.query_cap:
                raise _Rejected(r.stage, f"rejected: need {b.need_id}: held-out query cap reached "
                                         f"({used}/{need.query_cap}); no build without a held-out query left")
        try:
            opened = need_gate.start_build(b.need_id, repo=self.repo, heldout=b.heldout, base=b.base)
        except need_gate.Refused as e:
            raise _Rejected(r.stage, f"rejected: the build gate refused need {b.need_id}: {_clip(e.reason)}") from e
        r.heldout_sha256 = opened.sha256

    def _charge_sealed(self, r: _Run) -> None:
        """One run's sealed check is one held-out query, charged to the bound need before the first sealed call."""
        b = self.need
        try:
            ticket = need_gate.begin_query(b.need_id, repo=self.repo, heldout=b.heldout, base=b.base,
                                           purpose=f"loop:{r.run_id}")
        except need_gate.Refused as e:
            raise _Rejected(r.stage, f"rejected: no held-out query for need {b.need_id}: {_clip(e.reason)}") from e
        r.heldout_query = ticket.number
        if ticket.heldout.sha256 != r.heldout_sha256:
            raise _Rejected(r.stage, "rejected: the held-out set changed between the build gate and the sealed check")

    def _read(self, r: _Run, root: Path) -> dict[str, wsp.Entry]:
        try:
            wsp.tidy(root)
            return wsp.manifest(root)
        except Exception as e:
            raise _Rejected(r.stage, f"rejected: the workspace could not be read: {_why(e)}") from e

    def _fresh(self, r: _Run, ws: Path, head_tree: dict[str, tuple[str, str]], fmt: str,
               whose: str) -> dict[str, wsp.Entry]:
        """A fresh copy, made HEAD: tidied, every path HEAD lacks deleted (the repo has no untracked file git does
        not ignore, so these are ignored files or the factory's own), then checked against HEAD's tree."""
        entries = self._read(r, ws)
        extra = [p for p in entries if p not in head_tree]
        if extra:
            try:
                gone = wsp.prune(ws, head_tree)
            except Exception as e:
                raise _Rejected(r.stage, f"rejected: {whose} workspace holds paths HEAD does not, and they could not "
                                         f"be removed: {_why(e)}") from e
            r.pruned.extend(p for p in gone if p not in r.pruned)
            entries = self._read(r, ws)
            left = [p for p in entries if p not in head_tree]
            if left:
                raise _Rejected(r.stage, f"rejected: {whose} workspace still holds paths HEAD does not "
                                         f"({', '.join(left[:5])})")
        self._check_baseline(r, entries, head_tree, fmt)
        return entries

    def _check_baseline(self, r: _Run, start: dict[str, wsp.Entry], head_tree: dict[str, tuple[str, str]],
                        fmt: str) -> None:
        """The fresh copy must hold HEAD's bytes and mode for every tracked path it holds, so a diff against it is a
        diff against HEAD. Paths the factory leaves out (the sandbox skips vault/, *.db, ...) stay as HEAD has them."""
        for path, (mode, oid) in head_tree.items():
            entry = start.get(path)
            if entry is None:
                continue
            if entry.blob_id(fmt) != oid:
                raise _Rejected(r.stage, f"rejected: the workspace copy of {path} differs from HEAD")
            if mode in (wsp.MODE_FILE, wsp.MODE_EXEC, wsp.MODE_LINK) and entry.mode != mode:
                raise _Rejected(r.stage, f"rejected: the workspace copy of {path} has mode {entry.mode}, "
                                         f"HEAD has {mode}")

    def _graph_protected(self, parent: str) -> list[str]:
        """Protected paths named in the parent's build/graph.yaml (read from git, never from the workspace)."""
        text = git_land.show(self.repo, f"{parent}:build/graph.yaml")
        if not text:
            return []
        try:
            import yaml

            data = yaml.safe_load(text)
        except Exception:  # noqa: BLE001 - the fixed list in workspace.PROTECTED still applies
            return []
        paths = data.get("protected_paths") if isinstance(data, dict) else None
        return [p for p in paths if isinstance(p, str) and p.strip()] if isinstance(paths, list) else []

    def _suite(self, r: _Run, stage: str, fn: Callable, ws: Path, what: str) -> None:
        r.stage = stage
        try:
            self._site(r, f"before {what}")
            with trace.span(f"loop.{stage}"), self._isolated(r):
                ok = fn(ws)
        except _Rejected:
            raise
        except Exception as e:
            raise _Rejected(stage, f"rejected: {what} crashed: {_why(e)}") from e
        self._site(r, f"after {what}")
        if ok is not True:
            raise _Rejected(stage, f"rejected: {what} did not pass")

    def _check_unchanged(self, r: _Run, ws: Path, expected: str | None, who: str) -> None:
        if wsp.digest(self._read(r, ws)) != expected:
            raise _Rejected("tamper", f"rejected: {who}'s workspace changed after it was built; the scores are void")

    def _value(self, r: _Run, got: Any, who: str) -> float:
        """A collaborator's (score, cost) or score, with the cost added to the run. Non-finite scores reject."""
        if isinstance(got, tuple):
            if len(got) != 2:
                raise _Rejected(r.stage, f"rejected: {who} returned {len(got)} values, not (score, cost)")
            score, cost = got
            self._add_cost(r, who, cost)
        else:
            score = got
        if not _is_number(score) or not math.isfinite(score):
            raise _Rejected(r.stage, f"rejected: {who} returned a score that is not a finite number: {score!r}")
        return float(score)

    def _score(self, r: _Run, conn, parent_ws: Path, cand_ws: Path) -> dict[str, dict[int, float]]:
        """Both arms on every Practice and Frontier task for every seed, interleaved; each score is a ledger row.
        The tuned task goes under its own labels, so the verdict rows hold only tasks it was not tuned on."""
        r.stage = "score"
        base, cand = r.labels
        tuned = r.failure["task_id"]
        tasks = [f"practice:{t}" for t in self.practice_tasks] + [f"frontier:{t}" for t in self.frontier_tasks]
        plan = experiments.interleave(base, cand, tasks, [*self.seeds, *self.confirm_seeds])
        tuned_scores: dict[str, dict[int, float]] = {"parent": {}, "candidate": {}}
        with trace.span("loop.score", runs=len(plan)):
            for run in plan:
                arm = "candidate" if run.arm == cand else "parent"
                slice_, task_id = run.task.split(":", 1)
                ws = cand_ws if arm == "candidate" else parent_ws
                self._before(r, arm, ws, f"scoring it on {run.task} seed {run.seed}")
                try:
                    with self._isolated(r):
                        got = self.scorer(arm, slice_, task_id, run.seed, ws)
                except Exception as e:
                    raise _Rejected(r.stage, f"rejected: scoring the {arm} on {run.task} seed {run.seed} "
                                             f"crashed: {_why(e)}") from e
                self._guard(r, arm, ws, f"scoring it on {run.task} seed {run.seed}")
                score = self._value(r, got, f"the scorer ({arm}, {run.task}, seed {run.seed})")
                meta = {"run_id": r.run_id, "slice": slice_, "stage": "score"}
                if slice_ == "practice" and task_id == tuned:
                    tuned_scores[arm][run.seed] = score
                    row = experiments.record_run(conn, experiments.Run(f"{run.arm}#tuned", run.task, run.seed),
                                                 score, baseline=f"{base}#tuned", candidate=f"{cand}#tuned",
                                                 meta=meta)
                else:
                    seed_tasks = r.verdict_scores[arm].setdefault(run.seed, {})
                    if run.task in seed_tasks:
                        raise _Rejected(r.stage, f"rejected: {arm} scored twice on {run.task} seed {run.seed}")
                    seed_tasks[run.task] = score
                    row = experiments.record_run(conn, run, score, baseline=base, candidate=cand, meta=meta)
                r.rows[row] = score
        return tuned_scores

    def _seal(self, r: _Run, conn, parent_ws: Path, cand_ws: Path) -> dict[str, dict[int, float]]:
        """The sealed check for both arms on every seed, after all Practice and Frontier scoring."""
        r.stage = "sealed"
        if self.need is not None:
            self._charge_sealed(r)
        base, cand = r.labels
        out: dict[str, dict[int, float]] = {"parent": {}, "candidate": {}}
        with trace.span("loop.sealed"):
            for seed in [*self.seeds, *self.confirm_seeds]:
                for arm, ws, label in (("parent", parent_ws, base), ("candidate", cand_ws, cand)):
                    self._before(r, arm, ws, f"its sealed check on seed {seed}")
                    try:
                        with self._isolated(r):
                            got = self.sealed(arm, ws, seed)
                    except Exception as e:
                        raise _Rejected(r.stage, f"rejected: the sealed check failed for the {arm}: {_why(e)}") from e
                    self._guard(r, arm, ws, f"its sealed check on seed {seed}")
                    score = self._value(r, got, f"the sealed check ({arm}, seed {seed})")
                    out[arm][seed] = score
                    row = experiments.record_run(conn, experiments.Run(f"{label}#sealed", "sealed", seed), score,
                                                 baseline=f"{base}#sealed", candidate=f"{cand}#sealed",
                                                 meta={"run_id": r.run_id, "slice": "sealed", "stage": "sealed"})
                    r.rows[row] = score
        return out

    def _decide(self, r: _Run, conn, sealed_scores: dict[str, dict[int, float]],
                tuned_scores: dict[str, dict[int, float]]) -> tuple[Verdict, Verdict, Verdict, float | None]:
        """The gate, on the scores the collaborators returned, once the ledger is shown to hold exactly those. Raises
        _Rejected unless the gain is real on both seed sets and the sealed check shows no real drop."""
        self._check_ledger(r, conn)
        by_seed: dict[int, tuple[float, float]] = {}
        p_rows, c_rows = r.verdict_scores["parent"], r.verdict_scores["candidate"]
        for seed in [*self.seeds, *self.confirm_seeds]:
            b, c = p_rows.get(seed), c_rows.get(seed)
            if not b or not c or b.keys() != c.keys():
                raise _Rejected(r.stage, f"rejected: seed {seed} lacks paired scores for both arms")
            by_seed[seed] = (statistics.fmean(b.values()), statistics.fmean(c.values()))

        def verdict(seeds: list[int]) -> Verdict:
            return is_real_gain([by_seed[s][0] for s in seeds], [by_seed[s][1] for s in seeds])

        main_v, confirm_v = verdict(self.seeds), verdict(self.confirm_seeds)
        r.effect, r.confirm_effect = main_v.effect, confirm_v.effect
        all_seeds = [*self.seeds, *self.confirm_seeds]
        # Candidate as the baseline: "real" here means the parent beats the candidate on the sealed tasks.
        sealed_v = is_real_gain([sealed_scores["candidate"][s] for s in all_seeds],
                                [sealed_scores["parent"][s] for s in all_seeds])
        t_p, t_c = tuned_scores["parent"], tuned_scores["candidate"]
        tuned = (sum(t_c.values()) - sum(t_p.values())) / len(t_c) if t_c and len(t_c) == len(t_p) else None
        if not main_v.real:
            raise _Rejected(r.stage, f"rejected: no real gain on the tasks it was not tuned on ({main_v.reason})")
        if not confirm_v.real:
            raise _Rejected(r.stage, "rejected: the gain did not reproduce on the confirmation seeds "
                                     f"({confirm_v.reason})")
        if sealed_v.real:
            raise _Rejected("sealed", f"rejected: the sealed check dropped (parent ahead: {sealed_v.reason})")
        return main_v, confirm_v, sealed_v, tuned

    def _expected(self, r: _Run, arm: str) -> str | None:
        return r.parent_sha if arm == "parent" else r.candidate_sha

    def _untouched(self, r: _Run, arm: str, ws: Path, when: str, *, bytes_too: bool = True) -> None:
        """`ws` holds nothing a manifest skips (a cache or an empty directory) and, with `bytes_too`, exactly its
        arm's hashed bytes. Read without tidying: tidying first would erase what was planted, after it may already
        have been run. When nothing under `ws` has changed by inode (`workspace.fingerprint`) since it last passed
        this full check, it is not read again."""
        try:
            seen = wsp.fingerprint(ws)
            if seen == r.verified.get(arm):
                return
            planted = wsp.foreign(ws)
            entries = wsp.manifest(ws) if bytes_too and not planted else None
        except Exception as e:
            raise _Rejected("tamper", f"rejected: the {arm}'s workspace could not be read {when}: {_why(e)}") from e
        if planted:
            raise _Rejected("tamper", f"rejected: the {arm}'s workspace held {', '.join(planted[:5])} {when}; caches "
                                      "and directories are not part of its hashed bytes yet change what it runs, so "
                                      "it was not scored on its own bytes and the scores are void")
        if entries is not None and wsp.digest(entries) != self._expected(r, arm):
            raise _Rejected("tamper", f"rejected: the {arm}'s workspace did not hash as built {when}; "
                                      "it was not scored on its own bytes, so the scores are void")
        if entries is not None:
            r.verified[arm] = seen

    def _before(self, r: _Run, arm: str, ws: Path, during: str) -> None:
        """Right before a call on `arm`: its workspace holds exactly its hashed paths and bytes and nothing a manifest
        skips, and the interpreter's site area is as it was when the run began. So a plant made by the other arm's
        code is refused before this arm runs it, even one that would put everything back while it runs."""
        self._untouched(r, arm, ws, f"before {during}")
        self._site(r, f"before {during}")

    def _guard(self, r: _Run, arm: str, ws: Path, during: str) -> None:
        """After every scorer and sealed call: the workspace the arm was just scored in, tidied, must still hash as
        built, so every score is a score of that arm's bytes; the other arm's workspace must hold no cache or empty
        directory (its bytes and paths are read right before its own next call, `_before`); and the interpreter's site
        area must be as it was when the run began. The candidate's code runs during its own calls and can reach the
        parent's workspace; a one-time hash at the end misses a change undone before it, a hash after a purge misses
        a planted `.pyc`, and a hash after the parent's call misses a plant that puts the bytes back as it runs."""
        try:
            unchanged = wsp.fingerprint(ws) == r.verified.get(arm)
        except Exception as e:
            raise _Rejected("tamper", f"rejected: the {arm}'s workspace could not be read after {during}: "
                                      f"{_why(e)}") from e
        if not unchanged:
            if wsp.digest(self._read(r, ws)) != self._expected(r, arm):
                raise _Rejected("tamper", f"rejected: the {arm}'s workspace did not hash as built after {during}; "
                                          "it was not scored on its own bytes, so the scores are void")
            r.verified[arm] = wsp.fingerprint(ws)  # tidied and hashed as built: the state the next check compares
        other = "candidate" if arm == "parent" else "parent"
        if other in r.workspaces:
            # Caches and empty directories here; its bytes and paths are read right before its own next call.
            self._untouched(r, other, r.workspaces[other], f"after the {arm} ran ({during})", bytes_too=False)
        self._site(r, f"after {during}")

    @contextmanager
    def _isolated(self, r: _Run) -> Iterator[None]:
        """One collaborator call: a private bytecode cache, and every interpreter it starts reports its site area."""
        with _private_bytecode(), (r.site.call() if r.site is not None else _nothing()):
            yield

    def _site(self, r: _Run, when: str, *, deep: bool = False) -> None:
        """The site area of every interpreter seen so far is unchanged since the run began (sitewatch): no `.pth`,
        `sitecustomize` or module was added, edited or removed there, not even one put back afterwards."""
        if r.site is None:
            return
        skip = list(r.workspaces.values())
        try:
            found = r.site.problems(deep=deep, skip=skip, around=[self.repo])
        except Exception as e:
            raise _Rejected("tamper", f"rejected: the interpreter's site area could not be checked {when}: "
                                      f"{_why(e)}") from e
        if found:
            raise _Rejected("tamper", f"rejected: the interpreter's site area changed while the loop ran (seen {when}: "
                                      f"{'; '.join(found)}); code that runs at every interpreter's start or is "
                                      "imported in place of HEAD's may have run for the parent, so the scores are void")

    def _check_ledger(self, r: _Run, conn) -> None:
        """The ledger rows of this run must be exactly the rows it wrote, with the scores it was given."""
        base, cand = r.labels
        labels = [base, f"{base}#tuned", f"{base}#sealed", cand, f"{cand}#tuned", f"{cand}#sealed"]
        marks = ", ".join("?" * len(labels))
        rows = conn.execute(
            "SELECT id, score FROM experiments WHERE "
            "(CASE WHEN json_valid(meta) THEN json_extract(meta, '$.run_id') END) = ? "
            f"OR baseline IN ({marks}) OR candidate IN ({marks})",
            (r.run_id, *labels, *labels),
        ).fetchall()
        found = {row_id: score for row_id, score in rows}
        if found != r.rows:
            changed = len(set(found) ^ set(r.rows)) + sum(
                1 for k in set(found) & set(r.rows) if found[k] != r.rows[k])
            raise _Rejected("tamper", f"rejected: the experiments ledger no longer holds the scores this run was given "
                                      f"({changed} rows added, removed or rewritten while it was scored)")

    def _land(self, r: _Run, changes: list[wsp.Change], reason: str, main_v: Verdict, confirm_v: Verdict,
              sealed_v: Verdict, tuned: float | None) -> None:
        r.stage = "land"
        branch = f"loop/{r.run_id}"
        evidence_path = f"{EVIDENCE_DIR}/{r.run_id}.json"
        evidence = {
            "run_id": r.run_id, "decision": "accepted", "reason": reason, "candidate_sha": r.candidate_sha,
            "effect": main_v.effect, "noise": main_v.noise, "threshold": main_v.threshold,
            "confirm": {"effect": confirm_v.effect, "noise": confirm_v.noise, "threshold": confirm_v.threshold},
            "sealed": {"effect": -sealed_v.effect, "noise": sealed_v.noise},
            "tuned_task": {"task_id": r.failure["task_id"], "effect": tuned, "in_verdict": False},
            "seeds": self.seeds, "confirm_seeds": self.confirm_seeds,
            "practice_tasks": self.practice_tasks, "frontier_tasks": self.frontier_tasks,
            "parent": r.parent, "failure": r.failure, **(r.analysis or {}), "summary": r.summary,
            "changes": [{"path": c.path, "op": c.op} for c in changes],
            "cost": r.cost, "human_minutes": 0,
        }
        if self.need is not None:
            evidence["need"] = {"need_id": self.need.need_id, "base": self.need.base,
                                "heldout_sha256": r.heldout_sha256, "heldout_query": r.heldout_query}
        data = (json.dumps(events.redact(evidence), indent=2, sort_keys=True, allow_nan=False) + "\n").encode()
        title = (r.summary.splitlines() or [""])[0][:72] or "candidate"
        message = (f"loop: {title}\n\nrun {r.run_id}\nfailure {r.failure['task_id']}\n"
                   f"effect {main_v.effect:+.4g} (noise {main_v.noise:.4g}), confirmed {confirm_v.effect:+.4g}\n"
                   f"evidence {evidence_path}\ncandidate {r.candidate_sha}\n")
        try:
            with trace.span("loop.land"):
                commit = git_land.land(self.repo, r.parent, changes, {evidence_path: data}, branch, message)
        except Exception as e:
            raise _Rejected(r.stage, f"rejected: the accepted candidate could not be committed: {_why(e)}") from e
        r.branch, r.commit, r.evidence_path = branch, commit, evidence_path

    # ------------------------------------------------------------------ records

    def _finish(self, r: _Run, accepted: bool, reason: str) -> None:
        """Resolve the prediction, emit the decision and write the summary row. Runs for every run."""
        if r.prediction_id is not None:
            measured = r.effect is not None
            actual = {"gain": float(r.effect) if measured else 0.0}
            if r.confirm_effect is not None:
                actual["confirm_gain"] = float(r.confirm_effect)
            try:
                predictions.resolve_value(r.prediction_id, actual)
            except Exception as e:  # noqa: BLE001 - the decision stands; the ledger gap is logged
                logger.warning("loop run %s: could not resolve its prediction: %s", r.run_id, type(e).__name__)
        decision = "accepted" if accepted else "rejected"
        self._emit(r, "loop_decision", accepted=accepted, reason=reason, stage=r.stage,
                   candidate_sha=r.candidate_sha, branch=r.branch, commit=r.commit, cost=r.cost,
                   effect=r.effect, confirm_effect=r.confirm_effect, human_minutes=0)
        base, cand = r.labels or (f"{r.run_id}/parent@{(r.parent or 'unknown')[:12]}",
                                  f"{r.run_id}/candidate@{(r.candidate_sha or 'none')[:16]}")
        meta = {
            "run_id": r.run_id, "decision": decision, "reason": reason, "stage": r.stage, "human_minutes": 0,
            "failure": r.failure, "parent": r.parent, "candidate_sha": r.candidate_sha,
            "predicted_gain": (r.analysis or {}).get("predicted_gain"), "effect": r.effect,
            "confirm_effect": r.confirm_effect, "branch": r.branch, "commit": r.commit,
            "evidence_path": r.evidence_path, "summary": r.summary,
            "need_id": self.need.need_id if self.need is not None else None,
            "heldout_sha256": r.heldout_sha256, "heldout_query": r.heldout_query,
            "pruned": {"count": len(r.pruned), "paths": r.pruned[:20]},
            # A rejected change is kept here, not in git: a rejection leaves the repo exactly as it was.
            "changes": wsp.describe(r.changes or []) if not accepted else
            [{"path": c.path, "op": c.op} for c in (r.changes or [])],
        }
        conn = open_db()
        try:
            migrate(conn)
            with conn:
                conn.execute(
                    "INSERT INTO experiments (id, ts, candidate, baseline, task_set, seed, score, cost, meta) "
                    "VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?)",
                    (uuid.uuid4().hex, datetime.now(UTC).isoformat(), cand, base, f"loop:{r.failure['task_id']}",
                     r.effect, r.cost, json.dumps(events.redact(meta), sort_keys=True, allow_nan=False)),
                )
        finally:
            conn.close()
