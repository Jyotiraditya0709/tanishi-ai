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


class _Meter:
    """The spend of one process: what its collaborators reported as `cost`, never less than zero."""

    def __init__(self) -> None:
        self.usd = 0.0

    def add(self, cost: Any) -> None:
        if isinstance(cost, Mapping):
            cost = cost.get("usd", 0.0)
        if isinstance(cost, bool) or not isinstance(cost, (int, float)) or not math.isfinite(cost) or cost < 0:
            return
        self.usd += float(cost)

    def wrap(self, fn: Callable) -> Callable:
        def metered(*args: Any, **kwargs: Any) -> Any:
            out = fn(*args, **kwargs)
            if isinstance(out, Mapping):
                self.add(out.get("cost"))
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


def _copy_repo(src: Path, dest: Path) -> None:
    shutil.copytree(src, dest, symlinks=True)


def _run_arm(process: Mapping[str, Any], problems: list[dict], budget: dict, work: Path, label: str) -> dict:
    """Run one process over every problem its budget reaches. Returns `{versions, spent_usd, order}`."""
    from tanishi.evolution import EvolutionEngine

    meter = _Meter()
    produced: list[str] = []
    cycles, usd = int(budget["cycles"]), float(budget["usd"])
    for problem in problems:
        engine_kwargs = {k: v for k, v in problem.items() if k != "id"}
        if scouts.killed():
            raise EmergencyStop("the kill file exists")
        if meter.usd >= usd:
            break  # the budget is reached: this process starts nothing more
        repo = work / label / str(problem["id"]) / "repo"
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
            produced.extend(_import_archive(arm_db))
    return {"versions": produced, "spent_usd": round(meter.usd, 10)}


def _import_archive(arm_db: Path) -> list[str]:
    """Copy an arm's archive rows into the main Core State database, with their events. Returns the version ids."""
    src = sqlite3.connect(arm_db)
    src.row_factory = sqlite3.Row
    dst = db.open_db()
    try:
        db.migrate(dst)
        rows = src.execute("SELECT * FROM evolution_versions ORDER BY rowid").fetchall()
        cols = [d[0] for d in src.execute("SELECT * FROM evolution_versions LIMIT 0").description]
        for r in rows:
            dst.execute(f"INSERT INTO evolution_versions ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                        tuple(r))
        dst.commit()
        for r in rows:
            rec = l3.get(dst, l3.EvolutionVersion, r["id"])
            events.emit(l3.EventKind.EVOLUTION_VERSION.value, rec.to_payload(), actor=scouts.ACTOR)
            if rec.state is l3.VersionState.PROMOTED:
                events.emit(l3.EventKind.EVOLUTION_PROMOTED.value, rec.to_payload(), actor=scouts.ACTOR)
            elif rec.state is l3.VersionState.ROLLED_BACK:
                events.emit(l3.EventKind.EVOLUTION_ROLLED_BACK.value, rec.to_payload(), actor=scouts.ACTOR)
        return [r["id"] for r in rows]
    finally:
        src.close()
        dst.close()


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
            arms[name] = _run_arm(process, problems, {"cycles": cycles, "usd": usd}, work, name)
    finally:
        shutil.rmtree(work, ignore_errors=True)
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
