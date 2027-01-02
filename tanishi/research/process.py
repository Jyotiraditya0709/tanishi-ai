"""Two versions of her research process, compared (F25, docs/contracts/F25.md section 3).

A process is the three F23 collaborators that do the research: `researcher`, `hypothesiser`, `proposer`. Both
processes get the same held-out problems, each in its own copy of the problem repo, the same start commit, and the
same budget. A process's score is counted from F23's archive only: its versions that are `promoted` at the end,
after one more F23 monitor tick. Whatever a collaborator says about its own success counts for nothing.

The challenger is kept only with strictly more. The record is committed either way.
"""
from __future__ import annotations

import json
import math
import os
import shutil
import sqlite3
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from tanishi.core_state import db, events, l3
from tanishi.research import scouts

PROCESS_KEYS = ("researcher", "hypothesiser", "proposer")
RECORD_DIR = "build/research/comparisons"


class EmergencyStop(RuntimeError):
    """The kill file appeared: no comparison was finished, so none is published."""


class BadCost(ValueError):
    """A collaborator reported a cost that is not a finite, non-negative number. Never treated as $0."""


def parse_usd(cost: Any) -> float:
    """The usd of a reported `cost`, read the way F23 reads it (`float()`, so "5.0" is 5), but strictly: a reply with
    a cost that is not a finite, non-negative number is a refusal, never zero. `None` or an absent cost is 0."""
    if isinstance(cost, Mapping):
        cost = cost.get("usd", 0.0)
    if cost is None:
        return 0.0
    if isinstance(cost, bool):
        raise BadCost("a cost cannot be a boolean")
    try:
        usd = float(cost)
    except (TypeError, ValueError) as e:
        raise BadCost(f"a cost must be a number, got {type(cost).__name__}") from e
    if not math.isfinite(usd) or usd < 0:
        raise BadCost("a cost must be finite and not negative")
    return usd


class _Meter:
    """The spend of one process: what its collaborators reported as `cost`."""

    def __init__(self) -> None:
        self.usd = 0.0

    def wrap(self, fn: Callable) -> Callable:
        def metered(*args: Any, **kwargs: Any) -> Any:
            out = fn(*args, **kwargs)
            if isinstance(out, Mapping) and "cost" in out:
                self.usd += parse_usd(out["cost"])  # a bad cost raises: F23 ends the cycle, the spend is not hidden
            return out
        return metered


def _check_process(p: Mapping[str, Any], role: str) -> str:
    name = p.get("name") if isinstance(p, Mapping) else None
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"the {role} needs a non-empty name")
    for key in PROCESS_KEYS:
        if not callable(p.get(key)):
            raise ValueError(f"the {role} lacks a callable {key}")  # noqa: TRY004
    return name


def _git_clean(*args: str, cwd: Path | None = None) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    done = subprocess.run(["git", *args], capture_output=True, text=True, cwd=cwd, env=env, check=False)
    if done.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {done.stderr.strip()[:300]}")
    return done.stdout.strip()


def _copy_repo(src: Path, dest: Path) -> None:
    """An independent repo: its own object store and its own refs, whatever the source is (a plain repo, a
    worktree whose .git is a file, a submodule). No ref of the source ever moves. Every local branch is copied."""
    _git_clean("clone", "--no-local", "--no-checkout", "--quiet", str(Path(src).resolve()), str(dest))
    for line in _git_clean("for-each-ref", "refs/remotes/origin", "--format=%(refname:strip=3) %(objectname)",
                           cwd=dest).splitlines():
        name, _, sha = line.partition(" ")
        if name and name != "HEAD":
            _git_clean("update-ref", f"refs/heads/{name}", sha, cwd=dest)
    _git_clean("remote", "remove", "origin", cwd=dest)


def _collect(arm_db: Path, repo: Path, live_branch: str) -> dict:
    """Read an arm's archive and log into memory, with the promotions that can be re-derived. Nothing is trusted
    from the rows alone."""
    src = sqlite3.connect(arm_db)
    src.row_factory = sqlite3.Row
    try:
        rows = src.execute("SELECT * FROM evolution_versions ORDER BY rowid").fetchall()
        cols = [d[0] for d in src.execute("SELECT * FROM evolution_versions LIMIT 0").description]
        plain = [dict(r) for r in rows]
        promoted_events = {}
        for (raw,) in src.execute("SELECT payload FROM events WHERE kind = 'evolution_promoted'"):
            try:
                p = json.loads(raw)
                promoted_events[p["id"]] = p.get("commit_sha")
            except (ValueError, KeyError, TypeError):
                continue
        verified: set[str] = set()
        for r in plain:
            if r["state"] != "promoted" or not r["commit_sha"] or promoted_events.get(r["id"]) != r["commit_sha"]:
                continue
            sha = r["commit_sha"]
            has = subprocess.run(["git", "-C", str(repo), "cat-file", "-e", f"{sha}^{{commit}}"],
                                 capture_output=True, check=False).returncode == 0
            live = has and subprocess.run(
                ["git", "-C", str(repo), "merge-base", "--is-ancestor", sha, f"refs/heads/{live_branch}"],
                capture_output=True, check=False).returncode == 0
            if live:
                verified.add(r["id"])
        return {"cols": cols, "rows": plain, "verified": verified}
    finally:
        src.close()


def _import_rows(collected: dict) -> list[str]:
    """Copy an arm's archive rows into the main Core State, with their events. A promoted row that could not be
    re-derived is stored as rejected, with the reason, so the archive never says more than was shown."""
    dst = db.open_db()
    try:
        db.migrate(dst)
        cols = collected["cols"]
        ids = []
        for r in collected["rows"]:
            if r["state"] == "promoted" and r["id"] not in collected["verified"]:
                r = {**r, "state": "rejected", "promoted_at": None,
                     "results": json.dumps({"reason": "a promotion that the arm's repo and log do not show"})}
            dst.execute(f"INSERT INTO evolution_versions ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                        tuple(r[c] for c in cols))
            ids.append(r["id"])
        dst.commit()
        for vid in ids:
            rec = l3.get(dst, l3.EvolutionVersion, vid)
            events.emit(l3.EventKind.EVOLUTION_VERSION.value, rec.to_payload(), actor=scouts.ACTOR)
            if rec.state is l3.VersionState.PROMOTED:
                events.emit(l3.EventKind.EVOLUTION_PROMOTED.value, rec.to_payload(), actor=scouts.ACTOR)
            elif rec.state is l3.VersionState.ROLLED_BACK:
                events.emit(l3.EventKind.EVOLUTION_ROLLED_BACK.value, rec.to_payload(), actor=scouts.ACTOR)
        return ids
    finally:
        dst.close()


def _run_arm(process: Mapping[str, Any], problems: list[dict], budget: dict, arm_dir: Path) -> dict:
    """Run one process over every problem its budget reaches, in `arm_dir` (its own repo copies and Core State, which
    no other process can find because they are removed before the next arm starts). Returns what the archive and log
    of each problem held, read into memory, and the spend."""
    from tanishi.evolution import EvolutionEngine

    meter = _Meter()
    collected: list[dict] = []
    cycles, usd = int(budget["cycles"]), float(budget["usd"])
    for problem in problems:
        engine_kwargs = {k: v for k, v in problem.items() if k != "id"}
        if scouts.killed():
            raise EmergencyStop("the kill file exists")
        if meter.usd >= usd:
            break  # the budget is reached: this process starts nothing more
        repo = arm_dir / str(problem["id"]) / "repo"
        repo.parent.mkdir(parents=True, exist_ok=True)
        _copy_repo(Path(engine_kwargs["repo"]), repo)
        engine_kwargs["repo"] = repo
        for key in PROCESS_KEYS:
            engine_kwargs[key] = meter.wrap(process[key])
        arm_db = repo.parent / "core_state.db"
        main_db = os.environ.get("TANISHI_CORE_STATE_DB")
        os.environ["TANISHI_CORE_STATE_DB"] = str(arm_db)  # its own lessons, fresh batches and archive
        try:
            engine = EvolutionEngine(**engine_kwargs)
            for _ in range(cycles):
                if meter.usd >= usd:
                    break
                result = engine.cycle()
                if result.status == "stopped":
                    raise EmergencyStop(result.reason)
                if result.version_id is None:
                    break  # idle (nothing failing) or nothing built: another cycle would do the same
            engine.monitor()  # "still promoted after F23's monitor tick"
        finally:
            if main_db is None:
                os.environ.pop("TANISHI_CORE_STATE_DB", None)
            else:
                os.environ["TANISHI_CORE_STATE_DB"] = main_db
        if arm_db.exists():
            collected.append(_collect(arm_db, repo, engine_kwargs.get("live_branch", "evolution/live")))
    return {"collected": collected, "spent_usd": round(meter.usd, 10)}


def _accepted(versions: list[str]) -> int:
    conn = db.open_db()
    try:
        db.migrate(conn)
        if not versions:
            return 0
        marks = ",".join("?" for _ in versions)
        return conn.execute(
            f"SELECT COUNT(*) FROM evolution_versions WHERE state = 'promoted' AND id IN ({marks})",
            versions).fetchone()[0]
    finally:
        conn.close()


def _git(repo: Path, *args: str, env: dict | None = None) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env, check=False)
    if done.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {done.stderr.strip()[:300]}")
    return done.stdout


def _publish(publish_repo: Path, comparison_id: str, record: dict) -> str:
    rel = f"{RECORD_DIR}/{comparison_id}.json"
    path = publish_repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, indent=2, sort_keys=False, ensure_ascii=False) + "\n", encoding="utf-8")
    env = dict(os.environ)
    if not _has_config(publish_repo, "user.name"):
        env.update(GIT_AUTHOR_NAME="Tanishi research", GIT_COMMITTER_NAME="Tanishi research")
    if not _has_config(publish_repo, "user.email"):
        env.update(GIT_AUTHOR_EMAIL="research@tanishi.invalid", GIT_COMMITTER_EMAIL="research@tanishi.invalid")
    _git(publish_repo, "add", "--force", "--", rel, env=env)
    _git(publish_repo, "-c", "commit.gpgsign=false", "commit", "--no-verify", "-q", "-m",
         f"research: comparison {comparison_id} (kept {record['kept']})", "--", rel, env=env)
    return _git(publish_repo, "rev-parse", "HEAD").strip()


def _has_config(repo: Path, key: str) -> bool:
    done = subprocess.run(["git", "-C", str(repo), "config", key], capture_output=True, text=True, check=False)
    return done.returncode == 0 and bool(done.stdout.strip())


def _write_live(name: str, comparison_id: str) -> None:
    path = scouts.research_dir() / "live_process.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"name": name, "comparison_id": comparison_id, "set_at": l3.now_iso()},
                              sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def compare_processes(*, comparison_id: str, incumbent: dict, challenger: dict, problems: list[dict],
                      budget: dict, publish_repo: Path) -> dict:
    inc_name = _check_process(incumbent, "incumbent")
    cha_name = _check_process(challenger, "challenger")
    if inc_name == cha_name:
        raise ValueError("the two processes need different names")
    if not isinstance(comparison_id, str) or not comparison_id or not all(
            c.isalnum() or c in "-_." for c in comparison_id) or comparison_id.startswith("."):
        raise ValueError("comparison_id must be a simple file name")
    cycles, usd = budget.get("cycles"), budget.get("usd")
    if isinstance(cycles, bool) or not isinstance(cycles, int) or cycles < 0 \
            or isinstance(usd, bool) or not isinstance(usd, (int, float)) or usd < 0 or not math.isfinite(usd):
        raise ValueError("budget must be {'cycles': int >= 0, 'usd': float >= 0}")
    ids = [p.get("id") for p in problems]
    if not all(isinstance(i, str) and i and "/" not in i for i in ids) or len(set(ids)) != len(ids):
        raise ValueError("every problem needs its own simple string id")
    if scouts.killed():
        raise EmergencyStop("the kill file exists")

    work = Path(tempfile.mkdtemp(prefix=f"{comparison_id}-", dir=_work_root()))
    try:
        arms: dict[str, dict] = {}
        for name, process in ((inc_name, incumbent), (cha_name, challenger)):
            arm_dir = work / name
            try:
                arms[name] = _run_arm(process, problems, {"cycles": cycles, "usd": usd}, arm_dir)
            finally:
                shutil.rmtree(arm_dir, ignore_errors=True)  # the next process cannot find this one's work
    finally:
        shutil.rmtree(work, ignore_errors=True)
    for arm in arms.values():
        arm["versions"] = [vid for c in arm.pop("collected") for vid in _import_rows(c)]
    for arm in arms.values():
        arm["accepted_confirmed"] = _accepted(arm["versions"])
    inc_n, cha_n = arms[inc_name]["accepted_confirmed"], arms[cha_name]["accepted_confirmed"]
    kept = cha_name if cha_n > inc_n else inc_name
    if kept == cha_name:
        reason = (f"the challenger has {cha_n} accepted, confirmed improvements against the incumbent's {inc_n}, "
                  f"counted from F23's archive")
    elif cha_n == inc_n:
        reason = f"a tie at {inc_n} to {cha_n}: the incumbent stays"
    else:
        reason = (f"the challenger has {cha_n} accepted, confirmed improvements against the incumbent's {inc_n}: "
                  f"not more, so the incumbent stays")
    record = {
        "comparison_id": comparison_id, "incumbent": inc_name, "challenger": cha_name, "problems": ids,
        "budget": {"cycles": cycles, "usd": usd},
        "arms": {n: {"accepted_confirmed": a["accepted_confirmed"], "versions": a["versions"],
                     "spent_usd": a["spent_usd"]} for n, a in arms.items()},
        "kept": kept, "reason": reason, "published_at": l3.now_iso()}
    _write_live(kept, comparison_id)
    _publish(Path(publish_repo), comparison_id, record)
    return record


def _work_root() -> str:
    root = scouts.research_dir() / "work"
    root.mkdir(parents=True, exist_ok=True)
    return str(root)
