"""Breaker regression tests for F26 (the proof harness and derive). Each fails on agent/measure/f26 at bbd166b.

Synthetic hash-chained logs only, in a temporary TANISHI_HOME and Core State. No model, no network.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tanishi.core_state import events
from tanishi.core_state.db import migrate, open_db
from tanishi.proof import derive as dv
from tanishi.proof import harness as h

RID = "cd" * 16


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    monkeypatch.setenv("TANISHI_GUARD", "0")
    monkeypatch.setenv("TANISHI_OFFLINE", "1")
    monkeypatch.delenv("TANISHI_DB_PATH", raising=False)
    monkeypatch.delenv("DB_PATH", raising=False)
    return tmp_path


class Log:
    """A hash-chained log with chosen timestamps, hashed by the product's own rule."""

    def __init__(self, t0: datetime) -> None:
        self.t = t0
        self.rows: list[dict] = []

    def add(self, kind, payload=None, actor="l3.f12", dt=1.0, text=None):
        self.t += timedelta(seconds=dt)
        prev = self.rows[-1]["hash"] if self.rows else "GENESIS"
        if text is None and payload is not None:
            text = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        row = {"id": len(self.rows) + 1, "ts": self.t.isoformat(timespec="microseconds"), "kind": kind,
               "actor": actor, "session_id": None, "payload": text, "prev_hash": prev}
        row["hash"] = events._hash(prev, events._canonical(row["id"], row["ts"], kind, actor, None, text, prev))
        self.rows.append(row)
        return row["id"]

    def set_ts(self, i, ts):
        """Rewrite row i's ts and re-chain everything from it (a log whose clock did this, honestly hashed)."""
        self.rows[i - 1]["ts"] = ts
        prev = self.rows[i - 2]["hash"] if i > 1 else "GENESIS"
        for r in self.rows[i - 1:]:
            r["prev_hash"] = prev
            r["hash"] = events._hash(prev, events._canonical(r["id"], r["ts"], r["kind"], r["actor"],
                                                             r["session_id"], r["payload"], prev))
            prev = r["hash"]

    def to_db(self):
        conn = open_db()
        migrate(conn)
        for r in self.rows:
            conn.execute("INSERT INTO events (id, ts, kind, actor, session_id, payload, prev_hash, hash) "
                         "VALUES (:id,:ts,:kind,:actor,:session_id,:payload,:prev_hash,:hash)", r)
        conn.commit()
        conn.close()

    def to_jsonl(self, path):
        Path(path).write_text("".join(json.dumps(r) + "\n" for r in self.rows), encoding="utf-8")


def _started(log: Log, tick_s=300):
    return log.add("proof_started", {"run_id": RID, "started_at": "x", "days": [7, 30], "tick_s": tick_s,
                                     "kill_plan_sha256": None}, actor="l3.f26")


def _run_derive(path, *extra):
    env = {k: v for k, v in os.environ.items() if k not in ("DB_PATH", "TANISHI_DB_PATH")}
    return subprocess.run([sys.executable, "-I", dv.__file__, "--events", str(path), *extra],
                          capture_output=True, text=True, env=env, timeout=60, check=False)


# ------------------------------------------------------------------------------------ overcounting the log

def test_a_replayed_mission_created_does_not_bring_a_pre_start_mission_into_scope():
    """Contract: missions created before the start are out of scope. A second (replayed or re-emitted)
    mission_created of the same id inside the window must not make that old mission count."""
    log = Log(datetime.now(UTC) - timedelta(days=2))
    log.add("mission_created", {"id": "old", "origin": "owner"})
    log.add("mission_state", {"mission_id": "old", "from": "pending", "to": "running"})
    _started(log)
    log.add("mission_created", {"id": "old", "origin": "owner"})  # the same mission, created again
    log.add("mission_state", {"mission_id": "old", "from": "running", "to": "succeeded"})
    log.add("mission_verified", {"mission_id": "old", "verified": True, "verified_by": "f17",
                                 "verified_at": "x"}, actor="l3.f17")
    out = dv.derive(log.rows, RID)
    assert out["missions"] == 0
    assert out["verified_missions"] == 0


def test_exactly_ten_times_the_baseline_reaches_10x():
    """30 verified with 13 interventions against a 3-per-13 baseline is exactly 10x, but the float
    division gives 9.999999999999998, so reached_10x and pass come out false."""
    log = Log(datetime.now(UTC) - timedelta(days=2))
    _started(log)
    for i in range(30):
        log.add("mission_created", {"id": f"m{i}", "origin": "owner"})
        log.add("mission_state", {"mission_id": f"m{i}", "from": "running", "to": "succeeded"})
        log.add("mission_verified", {"mission_id": f"m{i}", "verified": True, "verified_by": "f17",
                                     "verified_at": "x"}, actor="l3.f17")
    for _ in range(13):
        log.add("intervention", {"kind": "message", "mission_id": None, "channel": "cli"}, actor="l3.f13")
    out = dv.derive(log.rows, RID, None, {"verified_missions": 3, "interventions": 13})
    assert out["verified_missions"] == 30 and out["interventions"] == 13
    assert out["reached_10x"] is True


# ------------------------------------------------------------------------------------ the harness

def test_two_concurrent_starts_open_only_one_run(monkeypatch):
    """start checks for an open run, then emits, in two transactions: two starts that interleave both write
    proof_started, so two runs are open at once and ticks go to only one of them."""
    real = h.open_run

    def slow_open_run():
        r = real()
        time.sleep(0.4)  # the window between the check and the emit, widened
        return r

    monkeypatch.setattr(h, "open_run", slow_open_run)
    results: list[object] = []

    def go():
        try:
            results.append(h.start(300))
        except h.Refusal as exc:
            results.append(exc)

    threads = [threading.Thread(target=go) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    conn = open_db()
    n = conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'proof_started'").fetchone()[0]
    conn.close()
    assert n == 1, f"{n} proof_started events from two concurrent starts: {results}"


def test_a_day7_checkpoint_after_day30_cannot_break_the_prefix_rule(tmp_path):
    """The day-7 export must be a prefix of the day-30 one. After `checkpoint --day 30`, `checkpoint --day 7`
    is still accepted, so the day-7 log is longer than the day-30 log, for ever (the log is append-only)."""
    log = Log(datetime.now(UTC) - timedelta(days=31))
    _started(log)
    log.add("mission_created", {"id": "m1", "origin": "owner"})
    log.to_db()
    h.checkpoint(30)
    try:
        h.checkpoint(7)
    except h.Refusal:
        return  # refused: the prefix rule holds
    h.publish(7, tmp_path / "d7")
    h.publish(30, tmp_path / "d30")
    d7 = (tmp_path / "d7" / "events.jsonl").read_bytes()
    d30 = (tmp_path / "d30" / "events.jsonl").read_bytes()
    assert d30.startswith(d7), "day-7 export is not a prefix of the day-30 export"


def test_start_refuses_a_tick_that_makes_every_derive_crash():
    """start accepts any finite tick_s; 1e14 makes timedelta overflow in derive, so status (and publish, and
    the stranger's derive.py) crash with a traceback for the whole run."""
    try:
        h.start(1e14)
    except h.Refusal:
        return
    h.tick("r1")
    out = h.status()
    assert out["chain_ok"] is True


@pytest.mark.parametrize("case", ["huge_tick", "bad_ts", "nan_spent"])
def test_derive_never_crashes_on_a_chain_valid_log(tmp_path, case):
    """A stranger's derive.py must print numbers (0) or refuse (2), never die with a traceback (1), on a log
    whose chain verifies. Hostile but honestly hashed values: tick_s 1e300, a ts that is not ISO 8601,
    a NaN spent (json.loads accepts it)."""
    log = Log(datetime.now(UTC) - timedelta(days=2))
    _started(log, tick_s=1e300 if case == "huge_tick" else 300)
    log.add("mission_created", {"id": "m1", "origin": "owner"})
    log.add("runner_started", {"runner": "r1", "sqlite_version": "3.51.3", "pid": 1})
    log.add("proof_tick", {"run_id": RID, "runner": "r1"}, actor="l3.f26")
    if case == "bad_ts":
        log.set_ts(len(log.rows), "yesterday")
    if case == "nan_spent":
        log.add("budget", None, actor="l3.f13",
                text='{"mission_id":"m1","resource":"usd","action":"settle","spent":NaN}')
    p = tmp_path / "events.jsonl"
    log.to_jsonl(p)
    assert dv.verify_rows(log.rows) is None
    r = _run_derive(p)
    assert r.returncode in (0, 2), f"exit {r.returncode}: {r.stderr[-300:]}"


# ------------------------------------------------------------------------------------ publish

def test_publish_refuses_a_day7_checkpoint_that_is_not_seven_days_after_the_start(tmp_path):
    """publish trusts any proof_checkpoint in the log: one written a minute after the start (not through
    `checkpoint`) is published as day 7, label real, over a one-minute window."""
    log = Log(datetime.now(UTC) - timedelta(days=2))
    _started(log)
    log.add("proof_checkpoint", {"run_id": RID, "day": 7}, actor="l3.f26", dt=60)
    log.to_db()
    try:
        rep = h.publish(7, tmp_path / "d7")
    except (h.Refusal, dv.Refused):
        return
    assert rep["window_s"] >= 7 * 86400, f"day 7 published over {rep['window_s']} s"


def test_a_kill_mid_publish_leaves_no_mixed_publication(tmp_path, monkeypatch):
    """publish replaces its five files one by one. Killed after baseline.json and before report.json, a
    republish leaves the new baseline next to the old report: what a stranger re-derives differs from the
    published numbers."""
    log = Log(datetime.now(UTC) - timedelta(days=8))
    _started(log)
    log.add("mission_created", {"id": "m1", "origin": "owner"})
    log.add("mission_state", {"mission_id": "m1", "from": "running", "to": "succeeded"})
    log.add("mission_verified", {"mission_id": "m1", "verified": True, "verified_by": "f17",
                                 "verified_at": "x"}, actor="l3.f17")
    log.add("proof_checkpoint", {"run_id": RID, "day": 7}, actor="l3.f26", dt=8 * 86400 - 10)
    log.to_db()
    out = tmp_path / "day7"
    h.publish(7, out)  # first publication: no baseline yet
    base = tmp_path / "baseline.json"
    base.write_text(json.dumps({"verified_missions": 1, "interventions": 10}))
    real_replace = os.replace

    def killed(src, dst):
        if Path(dst).name == "report.json":
            raise KeyboardInterrupt("killed")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", killed)
    with pytest.raises(KeyboardInterrupt):
        h.publish(7, out, None, str(base))
    monkeypatch.setattr(os, "replace", real_replace)
    published = json.loads((out / "report.json").read_text())
    on_disk = json.loads((out / "baseline.json").read_text())
    r = subprocess.run([sys.executable, "-I", str(out / "derive.py"), "--events", str(out / "events.jsonl"),
                        "--run", RID, "--until", str(published["until_event_id"]),
                        "--baseline", str(out / "baseline.json")], capture_output=True, text=True, timeout=60, check=False)
    stranger = json.loads(r.stdout)
    assert published["baseline"] == (None if on_disk is None else stranger["baseline"]), \
        "report.json and baseline.json in the same folder come from two different publishes"


def test_derive_db_reads_a_database_whose_path_has_a_hash_sign(tmp_path, monkeypatch):
    """load_db builds `file:{path}?mode=ro` without quoting: a '#' in the folder name ends the path there, so
    derive drops mode=ro, creates an empty database file beside the folder and refuses a healthy log."""
    folder = tmp_path / "run#1"
    folder.mkdir()
    db = folder / "cs.db"
    log = Log(datetime.now(UTC) - timedelta(days=1))
    _started(log)
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(db))
    log.to_db()
    before = set(tmp_path.iterdir())
    r = subprocess.run([sys.executable, "-I", dv.__file__, "--db", str(db)], capture_output=True, text=True,
                       timeout=60, check=False)
    created = set(tmp_path.iterdir()) - before
    assert not created, f"derive --db created {sorted(p.name for p in created)}"
    assert r.returncode == 0, r.stderr


def test_a_duplicated_runner_started_is_not_an_unclean_stop():
    """Contract: an unclean stop is a runner_started while *another* runner is live. A runner_started repeated
    for the runner that is already live (a replayed or doubled event, same lease_owner uuid) counts as a kill,
    so a duplicate can stand in for an unannounced kill."""
    log = Log(datetime.now(UTC) - timedelta(days=1))
    _started(log)
    log.add("runner_started", {"runner": "r1", "sqlite_version": "3.51.3", "pid": 7})
    log.add("proof_tick", {"run_id": RID, "runner": "r1"}, actor="l3.f26", dt=300)
    log.add("runner_started", {"runner": "r1", "sqlite_version": "3.51.3", "pid": 7})
    out = dv.derive(log.rows, RID)
    assert out["unclean_stops"] == 0
