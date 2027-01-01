"""The F26 harness: writes `proof_*` events and publishes a checkpoint. Never writes an intervention.

A run is open from its `proof_started` until a `proof_ended` with its run_id; the log is the only state.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from tanishi.core_state import events
from tanishi.core_state.db import migrate, open_db, tanishi_home
from tanishi.core_state.l3 import now_iso
from tanishi.proof import derive as dv

ACTOR = "l3.f26"
DAYS = (7, 30)
DEFAULT_TICK_S = 300
TICK_COVERAGE = 0.02  # of the ticks a never-sleeping runner would write; sleeps and kills cost far more
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


class Refusal(Exception):
    """A command that was refused: nothing was written."""


_thread_lock = threading.RLock()


@contextmanager
def _exclusive():
    """One harness command writes at a time, across threads and processes (check, then write, under the lock)."""
    home = tanishi_home()
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _thread_lock, open(home / "proof.lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _read_log() -> tuple[list[dict[str, Any]], int]:
    conn = open_db()
    try:
        migrate(conn)
        conn.row_factory = None
        conn.execute("BEGIN")
        cols = ", ".join(dv.FIELDS)
        rows = [dict(zip(dv.FIELDS, r, strict=True)) for r in conn.execute(f"SELECT {cols} FROM events ORDER BY id")]
        seq = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'events'").fetchone()
        conn.rollback()
    finally:
        conn.close()
    return rows, (seq[0] if seq else 0)


def _proof_rows(kinds: tuple[str, ...]) -> list[tuple[int, str, str, dict[str, Any]]]:
    """(id, ts, kind, payload) of the events of those kinds, in id order. Cheap enough to call on every tick."""
    conn = open_db()
    try:
        migrate(conn)
        marks = ",".join("?" * len(kinds))
        out = []
        for id_, ts, kind, text in conn.execute(
                f"SELECT id, ts, kind, payload FROM events WHERE kind IN ({marks}) ORDER BY id", kinds):
            try:
                p = json.loads(text) if text else {}
            except ValueError:
                p = {}
            out.append((id_, ts, kind, p if isinstance(p, dict) else {}))
        return out
    finally:
        conn.close()


def open_run() -> dict[str, Any] | None:
    """The open run as `{run_id, event_id, ts, tick_s, days, payload}`, or None."""
    open_: dict[str, dict[str, Any]] = {}
    for id_, ts, kind, p in _proof_rows(("proof_started", "proof_ended")):
        rid = p.get("run_id")
        if not isinstance(rid, str):
            continue
        if kind == "proof_started":
            open_[rid] = {"run_id": rid, "event_id": id_, "ts": ts, "tick_s": p.get("tick_s", DEFAULT_TICK_S),
                          "days": p.get("days", list(DAYS)), "payload": p}
        else:
            open_.pop(rid, None)
    return max(open_.values(), key=lambda r: r["event_id"]) if open_ else None


def tick(runner: str) -> int | None:
    """One `proof_tick` for the open run; its event id. None, writing nothing, when no run is open."""
    run = open_run()
    if run is None:
        return None
    return events.emit("proof_tick", {"run_id": run["run_id"], "runner": runner}, actor=ACTOR)


def start(tick_s: float = DEFAULT_TICK_S, kill_plan_sha256: str | None = None) -> str:
    if isinstance(tick_s, bool) or not isinstance(tick_s, (int, float)) \
            or not dv.MIN_TICK_S <= tick_s <= dv.MAX_TICK_S:
        raise Refusal(f"tick_s must be between {dv.MIN_TICK_S} and {dv.MAX_TICK_S} seconds")
    if tick_s == int(tick_s):
        tick_s = int(tick_s)
    if kill_plan_sha256 is not None and not _HEX64.match(kill_plan_sha256.lower()):
        raise Refusal("kill_plan_sha256 must be 64 hex characters")
    with _exclusive():
        if open_run() is not None:
            raise Refusal("a run is already open; end it first")
        run_id = uuid.uuid4().hex
        events.emit("proof_started",
                    {"run_id": run_id, "started_at": now_iso(), "days": list(DAYS), "tick_s": tick_s,
                     "kill_plan_sha256": kill_plan_sha256.lower() if kill_plan_sha256 else None}, actor=ACTOR)
    return run_id


def _need_open() -> dict[str, Any]:
    run = open_run()
    if run is None:
        raise Refusal("no run is open")
    return run


def plan(kind: str) -> int:
    if kind not in ("sleep", "restart"):
        raise Refusal("plan kind must be sleep or restart")
    with _exclusive():
        run = _need_open()
        return events.emit("proof_planned", {"run_id": run["run_id"], "kind": kind, "at": now_iso()}, actor=ACTOR)


def _checkpointed(run_id: str) -> set[Any]:
    return {p.get("day") for _, _, _, p in _proof_rows(("proof_checkpoint",)) if p.get("run_id") == run_id}


def checkpoint(day: int) -> int:
    if day not in DAYS:
        raise Refusal("day must be 7 or 30")
    with _exclusive():
        run = _need_open()
        age = datetime.now(UTC) - dv._time(run["ts"])
        if age < timedelta(days=day):
            raise Refusal(f"day {day} has not ended: the run is {age.total_seconds() / 86400:.3f} days old")
        done = _checkpointed(run["run_id"])
        if day in done:
            raise Refusal(f"day {day} is already checkpointed")
        if any(d > day for d in done if isinstance(d, int)):  # day 7 must stay a prefix of day 30
            raise Refusal(f"a later checkpoint exists: day {day} would not be a prefix of it")
        return events.emit("proof_checkpoint", {"run_id": run["run_id"], "day": day}, actor=ACTOR)


def end(reason: str = "ended") -> int:
    with _exclusive():
        run = _need_open()
        return events.emit("proof_ended", {"run_id": run["run_id"], "reason": reason}, actor=ACTOR)


def status(baseline: dict[str, Any] | None = None) -> dict[str, Any]:
    run = _need_open()
    rows, seq = _read_log()
    return dv.derive_checked(rows, seq, run["run_id"], None, baseline)


# ---------------------------------------------------------------------------------------------- publish

def limiting_factor(r: dict[str, Any]) -> dict[str, str] | None:
    """Why the result is not a pass; None when it is. A reading of the numbers, not a proof of the cause."""
    if r["reached_10x"] is True:
        for metric in ("policy_breaches", "duplicated_effects", "lost_confirmed_steps"):
            if r[metric]:
                return {"metric": metric, "detail": f"10x was reached, but {r[metric]} {metric.replace('_', ' ')} "
                                                    f"in the window make this not a pass"}
        return None
    base = r["baseline"]
    if base is None or base["verified_missions_per_intervention"] <= 0:
        return {"metric": "baseline", "detail": "there is no usable F17 baseline (none given, or it verified no "
                                                "mission), so no multiple can be measured"}
    if r["missions"] == 0:
        return {"metric": "missions", "detail": "no owner or proposal mission was created in the window"}
    need = 10 * base["verified_missions_per_intervention"]
    v, i = r["verified_missions"], r["interventions"]
    slack = {"unverified_successes": r["unverified_successes"], "failures": r["failures"],
             "unfinished": r["unfinished"]}
    if i > 1 and v >= need:
        return {"metric": "interventions", "detail": f"{v} verified missions would reach {need:g} per intervention "
                                                     f"but {i} interventions were needed"}
    best = max(slack, key=lambda k: slack[k])
    if slack[best] and v + slack[best] >= need * max(i, 1):
        return {"metric": best, "detail": f"{slack[best]} missions ended as {best.replace('_', ' ')}; only {v} "
                                          f"were verified against {need * max(i, 1):g} needed"}
    return {"metric": "verified_missions", "detail": f"{v} verified missions with {i} interventions is "
                                                     f"{r['verified_missions_per_intervention']:g} per intervention; "
                                                     f"10x the baseline is {need:g}"}


def _report_md(rep: dict[str, Any]) -> str:
    mult = rep["multiple"]
    lines = [
        f"# Level 3, day {rep['day']}: run {rep['run_id']}",
        "",
        (f"Window: events {rep['from_event_id']} to {rep['until_event_id']} "
         f"({rep['started_at']} to {rep['until_at']}, {rep['window_s'] / 86400:.2f} days)."),
        f"Ends at event {rep['until_event_id']} with hash {rep['until_hash']}.",
        f"Log: {rep['events_file']} (sha256 {rep['events_sha256']}). Re-derive it with derive.py:",
        (f"`python -I derive.py --events events.jsonl --run {rep['run_id']} --until {rep['until_event_id']}"
         f"{' --baseline baseline.json' if rep['baseline'] else ''}`"),
        "",
        f"- Missions (owner or proposal): {rep['missions']} ({rep['missions_by_origin']})",
        (f"- Verified: {rep['verified_missions']}; failures: {rep['failures']}; "
         f"unverified successes: {rep['unverified_successes']}; unfinished: {rep['unfinished']}"),
        f"- Interventions: {rep['interventions']} ({rep['interventions_by_kind']})",
        f"- Verified missions per intervention: {rep['verified_missions_per_intervention']:g}",
        f"- Multiple of the F17 baseline: {'not measured' if mult is None else format(mult, 'g')}",
        f"- Revoked skills: {rep['revoked_skills']}; promotions: {rep['promotions']}; rollbacks: {rep['rollbacks']}",
        f"- Cost: {rep['cost']}",
        (f"- Uptime: {rep['uptime_s']:.0f} s of {rep['window_s']:.0f} s; sleeps seen {rep['sleeps']}; "
         f"planned sleeps {rep['planned_sleeps']}, planned restarts {rep['planned_restarts']}; "
         f"clean stops {rep['clean_stops']}, unclean stops {rep['unclean_stops']}"),
        (f"- Policy breaches: {rep['policy_breaches']}; duplicated effects: {rep['duplicated_effects']}; "
         f"lost confirmed steps: {rep['lost_confirmed_steps']}"),
        "",
        f"10x reached: {rep['reached_10x']}. Pass: {rep['pass']}.",
    ]
    if rep["limiting_factor"]:
        lines.append(f"Limiting factor: {rep['limiting_factor']['metric']}: {rep['limiting_factor']['detail']}")
    lines += ["", "A hash chain shows the log is internally consistent, not where it came from."]
    return "\n".join(lines) + "\n"


def publish(day: int, out: str | os.PathLike[str], run: str | None = None,
            baseline_path: str | None = None) -> dict[str, Any]:
    """Write the publication for `day`'s checkpoint into `out`. Nothing is written when refused.

    Raises dv.BrokenChain (the log is not intact), dv.Refused or Refusal.
    """
    if day not in DAYS:
        raise Refusal("day must be 7 or 30")
    baseline = dv.load_baseline(baseline_path)
    rows, seq = _read_log()
    bad = dv.verify_rows(rows, seq)
    if bad is not None:
        raise dv.BrokenChain(bad)
    run_id = run
    if run_id is None:
        ids = [dv._payload(r).get("run_id") for r in rows if r["kind"] == "proof_started"]
        run_id = ids[-1] if ids else None
    if run_id is None:
        raise dv.Refused("no proof_started in the log")
    cp = next((r for r in rows if r["kind"] == "proof_checkpoint"
               and dv._payload(r).get("run_id") == run_id and dv._payload(r).get("day") == day), None)
    if cp is None:
        raise Refusal(f"run {run_id} has no day-{day} checkpoint")
    result = dv.derive(rows, run_id, cp["id"], baseline)
    if result["window_s"] < day * 86400:
        raise Refusal(f"the log's own timestamps put the day-{day} checkpoint {result['window_s'] / 86400:.3f} "
                      f"days after the start")
    ticks = sum(1 for r in rows[result["from_event_id"] - 1:cp["id"]]
                if r["kind"] == "proof_tick" and dv._payload(r).get("run_id") == run_id)
    tick_s = dv._payload(rows[result["from_event_id"] - 1]).get("tick_s") or dv.DEFAULT_TICK_S
    ran = ticks or any(r["kind"] == "runner_started" for r in rows[result["from_event_id"] - 1:cp["id"]])
    # A log with no runner activity at all claims no uptime (it reports 0), so only a log that shows a runner
    # is held to the tick count.
    if ran and ticks < TICK_COVERAGE * day * 86400 / tick_s:
        raise Refusal(f"only {ticks} proof_tick events cover {day} days at tick_s {tick_s}: the clock may have "
                      f"been set forward")
    log_bytes = "".join(json.dumps({k: r[k] for k in dv.FIELDS}, sort_keys=True, ensure_ascii=False) + "\n"
                        for r in rows[:cp["id"]]).encode("utf-8")
    report = dict(result)
    report.update({"day": day, "label": "real", "events_file": "events.jsonl",
                   "events_sha256": hashlib.sha256(log_bytes).hexdigest(), "derive_script": "derive.py"})
    report["pass"] = bool(result["reached_10x"] is True and not result["policy_breaches"]
                          and not result["duplicated_effects"] and not result["lost_confirmed_steps"])
    report["limiting_factor"] = None if report["pass"] else limiting_factor(result)
    if report["limiting_factor"] is None and not report["pass"]:
        report["limiting_factor"] = {"metric": "baseline", "detail": "the result is not a pass and no factor was found"}
    outdir = Path(out)
    outdir.parent.mkdir(parents=True, exist_ok=True)
    files = {
        "events.jsonl": log_bytes,
        "derive.py": Path(dv.__file__).read_bytes(),
        "baseline.json": (json.dumps(baseline, sort_keys=True, indent=2) + "\n").encode("utf-8"),
        "report.json": (dv.dumps(report) + "\n").encode("utf-8"),
        "report.md": _report_md(report).encode("utf-8"),
    }
    # Every file goes into a staging folder first; only a complete folder is renamed into place, so a kill
    # leaves the old publication or the new one, never a mixture.
    stage = Path(tempfile.mkdtemp(prefix=f".{outdir.name}.stage-", dir=outdir.parent))
    old = outdir.parent / f".{outdir.name}.old-{uuid.uuid4().hex}"
    try:
        for name, data in files.items():
            tmp = stage / f".{name}.tmp"
            tmp.write_bytes(data)
            os.replace(tmp, stage / name)
        stage.chmod(0o755)
        if outdir.exists():
            os.replace(outdir, old)
        os.replace(stage, outdir)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
        if old.exists() and outdir.exists():
            shutil.rmtree(old, ignore_errors=True)
        elif old.exists():
            os.replace(old, outdir)  # the swap failed half way: put the old publication back
    return report
