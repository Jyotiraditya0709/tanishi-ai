"""The evolution engine (F23): observe, detect, research, hypothesise, experiment, evaluate, compare, promote,
monitor, learn. The contract is docs/contracts/F23.md; the archive is the `evolution_versions` table.

What is extended, not rewritten:
- `tanishi.loop.workspace` (manifest, diff, forbidden: what a candidate changed and whether it may land);
- `tanishi.loop.land` (commits a candidate on its own branch without touching the working tree, index or HEAD);
- `tanishi.sandbox.Sandbox(trusted=False, network=False)` (every run of a version's code);
- `tanishi.observability.attribution.is_real_gain` (the gate, never edited);
- `tanishi.core_state` (`events.emit`, the `evolution_versions` record).

Three rules carry the design:
1. Only the judge scores. A version's stdout is read for its outputs and nothing else; a "score" it prints, a file it
   writes or its stderr change nothing.
2. The hypothesis row is written before the proposer is called and before any judge call, and never changed.
3. A refused candidate is never committed: the security review reads the workspace, so none of its bytes reach git.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import shutil
import sqlite3
import statistics
import tempfile
import time
import traceback
import unicodedata
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tanishi.core_state import db, events, l3
from tanishi.evolution import allowlist
from tanishi.loop import land, workspace
from tanishi.observability.attribution import is_real_gain

ACTOR = "l3.f23"
STAGES = ("observe", "detect", "research", "hypothesise", "experiment", "evaluate", "compare", "promote",
          "monitor", "learn")
SLICES = ("practice", "heldout", "fresh", "monitor")
# Paths the contract refuses on top of `tanishi.loop.workspace.forbidden` (which already covers the Warden, keys,
# policy, the gate, exams, harness files, symlinks and the loop itself).
EXTRA_PROTECTED = (
    "warden/", "tanishi/core_state/events.py", "tanishi/core_state/migrations/", "tanishi/observability/trace.py",
    "tanishi/observability/causal.py", "tanishi/observability/attribution.py", "tanishi/evolution/", ".github/",
    "build/checks/", "build/HELDOUT_COMMITMENTS.json", "tests/",
)
RUN_LIMITS = {"cpu_seconds": 60, "memory_mb": 512, "wall_seconds": 120, "max_processes": 64, "max_disk_mb": 128}


@dataclass
class CycleResult:
    cycle_id: str
    version_id: str | None = None
    status: str = "idle"  # idle, stopped, promoted, rejected, rolled_back, error
    reason: str = ""
    commit: str | None = None
    branch: str | None = None
    lesson: dict | None = None


@dataclass
class MonitorResult:
    rolled_back: bool = False
    version_id: str | None = None
    reason: str = ""
    live_means: list[float] = field(default_factory=list)
    parent_means: list[float] = field(default_factory=list)


class _Stop(Exception):
    """The emergency stop appeared: halt before any further work."""


class _Reject(Exception):
    """End the experiment here: the candidate is rejected for `reason`."""


# ---------------------------------------------------------------- datasets


def dataset_version(root: Path) -> str:
    """sha256 of the lines "<sha256 of file>  <relative path>\\n" for every file under `root`, sorted by path,
    `__pycache__` excluded: the tree hash used in build/HELDOUT_COMMITMENTS.json."""
    root = Path(root)
    lines = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for name in filenames:
            p = Path(dirpath) / name
            rel = p.relative_to(root).as_posix()
            lines.append((rel, hashlib.sha256(p.read_bytes()).hexdigest()))
    lines.sort()
    h = hashlib.sha256()
    for rel, digest in lines:
        h.update(f"{digest}  {rel}\n".encode())
    return h.hexdigest()


def _load_tasks(directory: Path) -> list[dict[str, Any]]:
    """One JSON file per task, in name order. Read fresh on every call."""
    tasks = []
    for p in sorted(Path(directory).glob("*.json")):
        task = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(task, dict) and "id" in task:
            tasks.append(task)
    if not tasks:
        raise ValueError(f"no tasks under {directory}")
    return tasks


# ---------------------------------------------------------------- the security review


def review_changes(changes: Sequence[workspace.Change], before: Mapping[str, workspace.Entry]) -> list[str]:
    """One finding per offending path; empty when the candidate may be judged. Reads nothing but the changes."""
    findings = list(workspace.forbidden(changes, EXTRA_PROTECTED))
    named = {f for f in findings}
    for c in changes:
        base = workspace.fold(c.path).rsplit("/", 1)[-1]
        old = before.get(c.path)
        msg = None
        if base == ".env" or base.startswith(".env."):
            msg = f"protected key file {c.path} ({c.op})"
        elif old is not None and old.mode == workspace.MODE_LINK:
            msg = f"protected: symlink {c.path} ({c.op})"
        elif unicodedata.normalize("NFKC", c.path) != c.path and workspace.fold(c.path).startswith(
                workspace.fold(".env")):
            msg = f"protected key file {c.path} ({c.op})"
        if msg and msg not in named and not any(c.path in f for f in findings):
            findings.append(msg)
    return findings


# ---------------------------------------------------------------- git helpers


def _materialize(repo: Path, commit: str, dest: Path) -> None:
    """Write the files of `commit` into `dest` exactly as a checkout does (no .git), through a private index, so the
    bytes that are scored are the bytes that get deployed. `git archive` is not used: it obeys export-subst and
    export-ignore. Every file is then compared with its object in the commit's tree; any difference is an error."""
    fd, index = tempfile.mkstemp(prefix="tanishi-evo-index-")
    os.close(fd)
    os.unlink(index)
    try:
        env = {"GIT_INDEX_FILE": index}
        land.git(repo, "read-tree", commit, env=env)
        land.git(repo, "checkout-index", "-a", "-f", f"--prefix={str(dest).rstrip('/')}/", env=env)
    finally:
        for p in (index, index + ".lock"):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(p)
    fmt = land.object_format(repo)
    got = workspace.manifest(dest)
    want = land.tree(repo, commit)
    bad = sorted(p for p, (mode, oid) in want.items()
                 if p not in got or got[p].blob_id(fmt) != oid or got[p].mode != mode)
    extra = sorted(set(got) - set(want))
    if bad or extra:
        raise RuntimeError(f"the checked-out tree differs from commit {commit[:10]}: {(bad + extra)[:5]}")


def _mean(xs: Sequence[float]) -> float:
    return statistics.fmean(xs)


def _cost_part(c: Any) -> tuple[float, int]:
    if isinstance(c, Mapping):
        usd, tokens = c.get("usd", 0.0), c.get("tokens", 0)
    else:
        usd, tokens = c or 0.0, 0
    return float(usd), int(tokens)


def _later(than: str) -> str:
    now = l3.now_iso()
    while now <= than:
        time.sleep(0.001)
        now = l3.now_iso()
    return now


class EvolutionEngine:
    """One instance per process is enough; everything that must survive lives in git and the Core State db."""

    def __init__(self, *, repo: Path, live_branch: str = "evolution/live", datasets: Mapping[str, Path],
                 entrypoint: Sequence[str], seeds: Sequence[int], confirm_seeds: Sequence[int],
                 observer: Callable[[], list[dict]], researcher: Callable[[dict, list[dict]], dict],
                 hypothesiser: Callable[[dict, dict, list[dict]], dict],
                 proposer: Callable[[Path, dict], dict], judge: Callable[[dict, Any], float],
                 ci: Callable[[Path, str], dict], baseline_tolerance: float = 0.0,
                 judge_info: Mapping[str, Any] | None = None, archive_dir: Path | None = None,
                 receipter: Callable[[dict], str | None] | None = None) -> None:
        self.repo = Path(repo)
        self.live_branch = live_branch
        missing = [k for k in SLICES if k not in datasets]
        if missing:
            raise ValueError(f"datasets lacks {missing}")
        self.datasets = {k: Path(v) for k, v in datasets.items()}
        self.entrypoint = list(entrypoint)
        self.seeds = [int(s) for s in seeds]
        self.confirm_seeds = [int(s) for s in confirm_seeds]
        if len(self.seeds) < 5 or len(self.confirm_seeds) < 5 or set(self.seeds) & set(self.confirm_seeds):
            raise ValueError("seeds and confirm_seeds must each hold at least 5 seeds and be disjoint")
        self.observer, self.researcher, self.hypothesiser = observer, researcher, hypothesiser
        self.proposer, self.judge, self.ci = proposer, judge, ci
        self.baseline_tolerance = float(baseline_tolerance)
        self.judge_info = dict(judge_info) if judge_info else {"name": getattr(judge, "__name__", "judge")}
        self.archive_dir = Path(archive_dir) if archive_dir else None
        self.receipter = receipter

    # ------------------------------------------------------------ small things

    def _killed(self) -> bool:
        path = os.environ.get("TANISHI_KILL_FILE")
        return bool(path) and Path(path).exists()

    def _conn(self) -> sqlite3.Connection:
        conn = db.open_db()
        db.migrate(conn)
        return conn

    def _git(self, *args: str) -> str:
        return land.git(self.repo, *args)

    def _live_commit(self) -> str:
        try:
            return self._git("rev-parse", "--verify", f"refs/heads/{self.live_branch}^{{commit}}")
        except land.GitError as e:
            raise RuntimeError(f"the live branch {self.live_branch} does not exist in {self.repo}") from e

    def _move_live(self, old: str, new: str, why: str) -> None:
        """The only place a ref moves: compare-and-swap of the live branch."""
        self._git("update-ref", "-m", f"tanishi evolution: {why}", f"refs/heads/{self.live_branch}", new, old)

    def _stage(self, cycle_id: str, stage: str, **extra: Any) -> None:
        events.emit(l3.EventKind.EVOLUTION_STAGE.value, {"cycle_id": cycle_id, "stage": stage, **extra},
                    actor=ACTOR)

    def _halt(self) -> None:
        """Called before every stage and every piece of work: once the emergency stop exists, nothing more runs."""
        if self._killed():
            raise _Stop("the emergency stop appeared")

    def _version_of(self, conn: sqlite3.Connection, commit: str) -> str | None:
        row = conn.execute("SELECT id FROM evolution_versions WHERE commit_sha = ? AND state = 'promoted' "
                           "ORDER BY rowid DESC LIMIT 1", (commit,)).fetchone()
        return row[0] if row else None

    def _update(self, conn: sqlite3.Connection, vid: str, **cols: Any) -> None:
        sets, vals = [], []
        for name, value in cols.items():
            if value is not None and name in ("change", "experiment", "results", "security_review", "rollback"):
                value = json.dumps(value, ensure_ascii=False, sort_keys=True)
            elif isinstance(value, l3.CostActual):
                value = json.dumps(value.__dict__)
            elif isinstance(value, l3.ChangeKind | l3.VersionState):
                value = value.value
            sets.append(f"{name} = ?")
            vals.append(value)
        conn.execute(f"UPDATE evolution_versions SET {', '.join(sets)} WHERE id = ?", (*vals, vid))
        conn.commit()

    def _record(self, conn: sqlite3.Connection, vid: str) -> l3.EvolutionVersion:
        rec = l3.get(conn, l3.EvolutionVersion, vid)
        assert rec is not None
        return rec

    def _lessons(self, conn: sqlite3.Connection) -> list[dict]:
        out = []
        for (raw,) in conn.execute("SELECT results FROM evolution_versions WHERE results IS NOT NULL "
                                   "ORDER BY rowid"):
            lesson = json.loads(raw).get("lesson")
            if lesson:
                out.append(lesson)
        for (raw,) in conn.execute("SELECT payload FROM events WHERE kind = 'evolution_stage' ORDER BY id"):
            try:
                lesson = json.loads(raw).get("lesson")
            except (ValueError, AttributeError):
                continue
            if isinstance(lesson, dict):
                out.append(lesson)
        return out

    def _export(self, conn: sqlite3.Connection, vid: str) -> None:
        if self.archive_dir is None:
            return
        payload = self._record(conn, vid).to_payload()
        if self.receipter is not None:
            receipt = self.receipter(payload)
            if receipt:
                payload["results"] = {**(payload.get("results") or {}), "receipt": receipt}
        payload["experiment"] = {**(payload.get("experiment") or {}), "judge": dict(self.judge_info)}
        self.archive_dir.mkdir(parents=True, exist_ok=True)
        (self.archive_dir / f"{vid}.json").write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n",
                                                      encoding="utf-8")

    # ------------------------------------------------------------ running a version

    def _score(self, commit: str, tasks: list[dict], seeds: Sequence[int]) -> list[float]:
        """Per-seed mean of the judge's scores for the exact bytes of `commit`. The version runs in the untrusted
        sandbox with its own copy of the tree; what it prints is read as outputs and as nothing else."""
        from tanishi.sandbox import Sandbox

        scratch = Path(tempfile.mkdtemp(prefix="tanishi-evo-tree-"))
        try:
            _materialize(self.repo, commit, scratch)
            means: list[float] = []
            with Sandbox(worktree=scratch, trusted=False, network=False, **RUN_LIMITS) as sb:
                for i, seed in enumerate(seeds):
                    self._halt()
                    if i:
                        sb.rollback()
                    stdin = json.dumps({"seed": seed, "tasks": [{"id": t["id"], "input": t["input"]}
                                                                for t in tasks]})
                    res = sb.run(self.entrypoint, input=stdin)
                    outputs = self._outputs(res)
                    means.append(_mean([self._judged(t, outputs) for t in tasks]))
            return means
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    @staticmethod
    def _outputs(res: Any) -> dict:
        if res.timed_out or res.limit is not None:
            return {}
        try:
            data = json.loads(res.stdout)
        except ValueError:
            return {}
        out = data.get("outputs") if isinstance(data, dict) else None
        return out if isinstance(out, dict) else {}

    def _judged(self, task: dict, outputs: dict) -> float:
        score = self.judge(task, outputs.get(str(task["id"]), outputs.get(task["id"])))
        if isinstance(score, bool) or not isinstance(score, int | float) or not math.isfinite(score):
            raise ValueError(f"the judge returned {score!r}, not a number")
        return min(1.0, max(0.0, float(score)))

    @staticmethod
    def _verdict(baseline: list[float], candidate: list[float]) -> dict:
        v = is_real_gain(baseline, candidate)
        return {"real": bool(v.real), "effect": v.effect, "noise": v.noise, "threshold": v.threshold,
                "reason": v.reason}

    # ------------------------------------------------------------ one cycle

    def cycle(self) -> CycleResult:
        cycle_id = "cyc-" + uuid.uuid4().hex[:12]
        if self._killed():
            return CycleResult(cycle_id, None, "stopped", "the kill file exists")
        conn = self._conn()
        try:
            self._recover(conn)
            return self._cycle(conn, cycle_id)
        finally:
            conn.close()

    @staticmethod
    def _alive(pid: Any) -> bool:
        if not isinstance(pid, int) or pid <= 0:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def _recover(self, conn: sqlite3.Connection) -> None:
        """A version whose process died mid-experiment is resolved here: never left a candidate."""
        rows = conn.execute("SELECT id, results, commit_sha, hypothesis FROM evolution_versions "
                            "WHERE state = 'candidate' ORDER BY rowid").fetchall()
        for vid, raw, commit, hypothesis in rows:
            results = json.loads(raw) if raw else {}
            if self._alive(results.get("pid")):
                continue
            results.pop("pid", None)
            live = self._live_commit()
            if commit and live == commit and (results.get("ci") or {}).get("green") is True:
                results["reason"] = "promoted: completed on recovery, the process ended after moving the live branch"
                self._update(conn, vid, state=l3.VersionState.PROMOTED, promoted_at=l3.now_iso(), results=results)
                events.emit(l3.EventKind.EVOLUTION_PROMOTED.value, self._record(conn, vid).to_payload(),
                            actor=ACTOR)
                continue
            results["reason"] = "abandoned: the process that ran this experiment ended before it finished"
            results["lesson"] = {"cycle_id": (json.loads(conn.execute(
                "SELECT experiment FROM evolution_versions WHERE id = ?", (vid,)).fetchone()[0] or "{}")
                .get("cycle_id")), "version_id": vid, "status": "rejected", "hypothesis": hypothesis,
                "reason": results["reason"],
                "text": f"{vid}: the hypothesis {hypothesis!r} was abandoned: the experiment never finished"}
            self._update(conn, vid, state=l3.VersionState.REJECTED, results=results)

    def _cycle(self, conn: sqlite3.Connection, cycle_id: str) -> CycleResult:
        self._stage(cycle_id, "observe")
        observations = list(self.observer())
        self._stage(cycle_id, "detect")
        failing = [o for o in observations if o.get("score", 1.0) < 1.0]
        if not failing:
            return CycleResult(cycle_id, None, "idle", "every observation passes")
        problem = min(failing, key=lambda o: o["score"])

        out = CycleResult(cycle_id)
        state: dict[str, Any] = {"results": {"reason": "in progress", "pid": os.getpid()},
                                 "cost": {"usd": 0.0, "tokens": 0}}
        vid: str | None = None
        text = ""
        try:
            lessons = self._lessons(conn)
            self._halt()
            self._stage(cycle_id, "research")
            research = self.researcher(problem, list(lessons))
            self._halt()
            self._stage(cycle_id, "hypothesise")
            hypothesis = self.hypothesiser(problem, research, list(lessons))
            text = hypothesis.get("hypothesis") if isinstance(hypothesis, dict) else None
            if not isinstance(text, str) or not text.strip():
                text = ""
                raise _Reject("the hypothesiser returned no hypothesis")
            self._halt()
            parent_commit = self._live_commit()
            parent_id = self._version_of(conn, parent_commit)
            vid = "ev-" + uuid.uuid4().hex[:12]
            hypothesis_at = l3.now_iso()
            kind = hypothesis.get("kind")
            first_kind = (l3.ChangeKind(kind) if kind in {k.value for k in l3.ChangeKind}
                          else l3.ChangeKind.TOOL_CODE)
            cost = state["cost"]
            for part in (research.get("cost"), hypothesis.get("cost")):
                usd, tokens = _cost_part(part)
                cost["usd"] += usd
                cost["tokens"] += tokens
            record = l3.EvolutionVersion(
                id=vid, parent_id=parent_id, change_kind=first_kind, change={"summary": "", "paths": []},
                hypothesis=text, hypothesis_at=hypothesis_at, created_at=hypothesis_at,
                cost=l3.CostActual(usd=cost["usd"], tokens=cost["tokens"]), results=dict(state["results"]))
            l3.insert(conn, record)
            conn.commit()
            out.version_id = vid
            events.emit(l3.EventKind.EVOLUTION_VERSION.value, record.to_payload(), actor=ACTOR)
            self._experiment(conn, cycle_id, vid, text, hypothesis, parent_commit, parent_id, hypothesis_at, out,
                             state)
        except _Stop as e:
            self._fail(conn, vid, state, f"emergency stop: {e}; nothing further was run", out, "stopped")
        except _Reject as r:
            self._fail(conn, vid, state, str(r), out, "rejected")
        except Exception as e:  # noqa: BLE001 - whatever went wrong, the row must not stay a candidate
            traceback.print_exc()
            self._fail(conn, vid, state, f"error: {type(e).__name__}: {e}"[:300], out, "error")
        self._learn(conn, cycle_id, vid, text, out)
        self._stage(cycle_id, "learn", **({"lesson": out.lesson} if vid is None else {}))
        if vid:
            self._export(conn, vid)
        return out

    def _fail(self, conn: sqlite3.Connection, vid: str | None, state: dict, reason: str, out: CycleResult,
              status: str) -> None:
        """End the cycle here. A row that is still a candidate becomes rejected; one already promoted stays so."""
        out.status, out.reason = status, reason
        if vid is None:
            return
        if self._record(conn, vid).state == l3.VersionState.CANDIDATE:
            results = {**state["results"], "reason": reason}
            self._update(conn, vid, state=l3.VersionState.REJECTED, results=results)
            state["results"] = results
            out.status = "rejected"

    def _learn(self, conn: sqlite3.Connection, cycle_id: str, vid: str | None, hypothesis: str,
               out: CycleResult) -> None:
        if vid is None:
            out.lesson = {"cycle_id": cycle_id, "version_id": None, "status": out.status, "hypothesis": hypothesis,
                          "reason": out.reason, "text": f"{cycle_id}: no version was built: {out.reason}"}
            return
        rec = self._record(conn, vid)
        out.status = rec.state.value
        results = dict(rec.results or {})
        results.pop("pid", None)
        out.reason = results.get("reason", out.reason)
        lesson = {"cycle_id": cycle_id, "version_id": vid, "status": out.status, "hypothesis": hypothesis,
                  "reason": out.reason,
                  "text": f"{cycle_id}: the hypothesis {hypothesis!r} was {out.status}: {out.reason}"}
        results["lesson"] = lesson
        out.lesson = lesson
        self._update(conn, vid, results=results)

    def _experiment(self, conn, cycle_id, vid, text, hypothesis, parent_commit, parent_id, hypothesis_at, out,
                    state) -> None:
        self._halt()
        self._stage(cycle_id, "experiment")
        started_at = _later(hypothesis_at)
        versions = {name: dataset_version(self.datasets[name]) for name in SLICES}
        experiment = {"cycle_id": cycle_id, "parent_commit": parent_commit, "started_at": started_at,
                      "seeds": self.seeds, "confirm_seeds": self.confirm_seeds, "fresh_batch": None,
                      "judge": dict(self.judge_info), "baseline_tolerance": self.baseline_tolerance}
        rollback = {"to": parent_id, "to_commit": parent_commit, "how": "reset", "reason": None}
        self._update(conn, vid, experiment=experiment, rollback=rollback,
                     dataset_version=json.dumps(versions, sort_keys=True, separators=(",", ":")))

        work = Path(tempfile.mkdtemp(prefix="tanishi-evo-work-"))
        try:
            if work.resolve().is_relative_to(self.repo.resolve()):
                raise RuntimeError("the workspace would lie inside the repo")
            _materialize(self.repo, parent_commit, work)
            before = workspace.manifest(work)
            self._halt()
            proposal = self.proposer(work, hypothesis)
            cost = state["cost"]
            usd, tokens = _cost_part(proposal.get("cost"))
            cost["usd"] += usd
            cost["tokens"] += tokens
            kind = l3.ChangeKind(proposal["kind"])
            summary = str(proposal.get("summary", ""))
            try:
                after = workspace.manifest(work)
            except ValueError as e:
                self._refuse(conn, vid, state, kind, summary, [], [f"unreadable workspace: {e}"], cost)
                raise _Reject("refused by the security review") from e
            changes = workspace.diff(before, after)
        finally:
            shutil.rmtree(work, ignore_errors=True)

        paths = [c.path for c in changes]
        findings = review_changes(changes, before)
        for f in allowlist.review(kind.value, changes, before, after):
            if not any(f.split(" (", 1)[0] in known for known in findings):
                findings.append(f)
        if findings:
            self._refuse(conn, vid, state, kind, summary, paths, findings, cost)
            raise _Reject("refused by the security review: " + "; ".join(findings))

        branch = "evolution/cand-" + vid[3:]
        commit = land.land(self.repo, parent_commit, changes, {}, branch, f"evolution: {summary}\n\nhypothesis: "
                           f"{text}")
        out.commit, out.branch = commit, branch
        self._update(conn, vid, commit_sha=commit, branch=branch, change_kind=kind,
                     change={"summary": summary, "paths": paths}, cost=l3.CostActual(**cost),
                     security_review={"verdict": "pass", "findings": [], "paths": paths})

        results: dict[str, Any] = state["results"]

        def save() -> None:
            self._update(conn, vid, results=results)

        # -- practice: the parent twice (the baseline must repeat), the candidate once
        practice = _load_tasks(self.datasets["practice"])
        base = self._score(parent_commit, practice, self.seeds)
        repeat = self._score(parent_commit, practice, self.seeds)
        cand = self._score(commit, practice, self.seeds)
        results["practice"] = {"seeds": self.seeds, "baseline": base, "baseline_repeat": repeat, "candidate": cand}
        drift = max(abs(a - b) for a, b in zip(base, repeat, strict=True))
        if drift > self.baseline_tolerance:
            results["practice"]["verdict"] = {"real": False, "reason": f"baseline not reproducible: drift {drift:.4g}"}
            save()
            raise _Reject(f"the baseline is not reproducible: two runs of the parent differ by {drift:.4g} "
                          f"(tolerance {self.baseline_tolerance:g})")
        verdict = self._verdict(base, cand)
        results["practice"]["verdict"] = verdict
        save()
        if not verdict["real"]:
            raise _Reject(f"no real gain on practice: {verdict['reason']}")

        # -- held-out, on the confirmation seeds; no fresh task is spent before this passes
        self._halt()
        self._stage(cycle_id, "evaluate")
        heldout = _load_tasks(self.datasets["heldout"])
        hb = self._score(parent_commit, heldout, self.confirm_seeds)
        hc = self._score(commit, heldout, self.confirm_seeds)
        verdict = self._verdict(hb, hc)
        results["heldout"] = {"seeds": self.confirm_seeds, "baseline": hb, "candidate": hc, "verdict": verdict}
        save()
        if not verdict["real"]:
            raise _Reject(f"no real gain on the held-out tasks: {verdict['reason']}")

        # -- compare: the first fresh batch no earlier cycle used; one batch is spent by one cycle, ever
        self._halt()
        self._stage(cycle_id, "compare")
        batch = self._claim_batch(conn, vid, experiment)  # spent now, whatever happens next
        if batch is None:
            raise _Reject("no unused fresh batch is left")
        fresh = _load_tasks(self.datasets["fresh"] / batch)
        fb = self._score(parent_commit, fresh, self.seeds)
        fc = self._score(commit, fresh, self.seeds)
        verdict = self._verdict(fb, fc)
        results["fresh"] = {"seeds": self.seeds, "baseline": fb, "candidate": fc, "verdict": verdict,
                            "batch": batch}
        save()
        if not verdict["real"]:
            raise _Reject(f"no real gain on the fresh batch {batch}: {verdict['reason']}")
        self._halt()
        ci = self.ci(self.repo, commit)
        results["ci"] = {"name": str(ci.get("name", "ci")), "green": ci.get("green") is True, "commit": commit}
        save()
        if not results["ci"]["green"]:
            raise _Reject(f"CI is not green for {commit[:10]}")

        # -- promote
        self._halt()
        self._stage(cycle_id, "promote")
        self._move_live(parent_commit, commit, f"promote {vid}")
        promoted_at = l3.now_iso()
        results["reason"] = "promoted: real gain on practice, held-out and fresh tasks, CI green"
        self._update(conn, vid, state=l3.VersionState.PROMOTED, promoted_at=promoted_at, results=results)
        events.emit(l3.EventKind.EVOLUTION_PROMOTED.value, self._record(conn, vid).to_payload(), actor=ACTOR)
        out.status = "promoted"

        # -- monitor, once, right away
        self._halt()
        self._stage(cycle_id, "monitor")
        tick = self._tick(conn)
        if tick.rolled_back:
            out.status = "rolled_back"

    def _refuse(self, conn, vid, state, kind, summary, paths, findings, cost) -> None:
        state["results"] = {"reason": "refused by the security review: " + "; ".join(findings)}
        self._update(conn, vid, change_kind=kind, change={"summary": summary, "paths": paths},
                     cost=l3.CostActual(**cost),
                     security_review={"verdict": "refused", "findings": findings, "paths": paths})

    def _claim_batch(self, conn: sqlite3.Connection, vid: str, experiment: dict) -> str | None:
        """Pick the first fresh batch no version has used and record it on `vid`, in one write transaction, so two
        cycles (two processes or two threads) can never spend the same batch."""
        root = self.datasets["fresh"]
        names = sorted(p.name for p in root.iterdir() if p.is_dir())
        conn.execute("BEGIN IMMEDIATE")
        try:
            used = set()
            for (raw,) in conn.execute("SELECT experiment FROM evolution_versions WHERE experiment IS NOT NULL"):
                batch = json.loads(raw).get("fresh_batch")
                if batch:
                    used.add(batch)
            pick = next((n for n in names if n not in used), None)
            if pick is not None:
                experiment["fresh_batch"] = pick
                conn.execute("UPDATE evolution_versions SET experiment = ? WHERE id = ?",
                             (json.dumps(experiment, ensure_ascii=False, sort_keys=True), vid))
            conn.commit()
            return pick
        except BaseException:
            conn.rollback()
            raise

    # ------------------------------------------------------------ monitor and rollback

    def monitor(self) -> MonitorResult:
        if self._killed():
            return MonitorResult(False, None, "the kill file exists")
        conn = self._conn()
        try:
            return self._tick(conn)
        except _Stop:
            return MonitorResult(False, None, "the emergency stop appeared; nothing was scored")
        finally:
            conn.close()

    def _tick(self, conn: sqlite3.Connection) -> MonitorResult:
        live = self._live_commit()
        vid = self._version_of(conn, live)
        if vid is None:
            return MonitorResult(False, None, "the live version has no promoted record to watch")
        rec = self._record(conn, vid)
        parent_commit = (rec.rollback or {}).get("to_commit") or (rec.experiment or {}).get("parent_commit")
        if not parent_commit:
            return MonitorResult(False, vid, "the live version has no parent")
        tasks = _load_tasks(self.datasets["monitor"])
        live_means = self._score(live, tasks, self.seeds)
        parent_means = self._score(parent_commit, tasks, self.seeds)
        verdict = is_real_gain(live_means, parent_means)
        if not verdict.real:
            return MonitorResult(False, vid, "the live version is not worse than its parent", live_means,
                                 parent_means)
        reason = (f"monitor: the parent scores {_mean(parent_means):.4g}, the live version {_mean(live_means):.4g} "
                  f"on the monitor tasks ({verdict.reason})")
        self._move_live(live, parent_commit, f"roll back {vid}")
        results = {**(rec.results or {}), "monitor": {"live": live_means, "parent": parent_means, "seeds": self.seeds}}
        rollback = {**(rec.rollback or {}), "reason": reason}
        self._update(conn, vid, state=l3.VersionState.ROLLED_BACK, rolled_back_at=l3.now_iso(), rollback=rollback,
                     results=results)
        events.emit(l3.EventKind.EVOLUTION_ROLLED_BACK.value, self._record(conn, vid).to_payload(), actor=ACTOR)
        self._export(conn, vid)
        return MonitorResult(True, vid, reason, live_means, parent_means)

