"""F19 breaker: regression tests for breaks of "She finds her own work" (agent/mind/f19, be02b7a).

Each test fails on the build it was written against. Worlds are planted as plain rows the way F12 and F13 would
leave them (docs/contracts/F19.md). Every process runs on a temp HOME and Core State; no model, no network.
"""
from __future__ import annotations

import json
import os
import plistlib
import signal
import sqlite3
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path

from tanishi.core_state import events
from tanishi.core_state.db import migrate, open_db
from tanishi.initiative.policy import Policy
from tanishi.initiative.propose import run_pass
from tanishi.initiative.timeutil import parse

REPO = Path(__file__).resolve().parents[2]
H = timedelta(hours=1)
D = timedelta(days=1)
POLICY_JSON = {"allowed_capabilities": ["plan", "research", "files.read"],
               "budget": {"window_hours": 168, "usd": 20.0, "tokens": 10_000_000, "seconds": 500_000},
               "deadline_horizon_hours": 48, "lookback_days": 7, "performance_drop": 0.10}
POLICY = Policy(allowed_capabilities=frozenset(POLICY_JSON["allowed_capabilities"]),
                caps={"usd": 20.0, "tokens": 1e7, "seconds": 5e5})


def ts(delta: timedelta = timedelta(0)) -> str:
    return (datetime.now(UTC) + delta).isoformat(timespec="microseconds")


def _db() -> sqlite3.Connection:
    conn = open_db()
    migrate(conn)
    conn.row_factory = sqlite3.Row
    return conn


def _mission(conn: sqlite3.Connection, state: str = "succeeded", deadline: timedelta | None = None,
             pause_code: str | None = None, caps: tuple[str, ...] = ()) -> str:
    mid = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO missions (id, objective, owner, origin, state, pause_code, deadline_at, created_at, updated_at,"
        " finished_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (mid, f"planted {mid[:6]}", "user", "test", state, pause_code,
         ts(deadline) if deadline is not None else None, ts(-2 * D), ts(-2 * D),
         ts(-D) if state in ("succeeded", "failed", "cancelled") else None))
    for i, cap in enumerate(caps):
        _step(conn, mid, i, cap, "paused" if state == "paused" else "ready")
    conn.commit()
    events.emit("mission_created", {"id": mid, "objective": "planted"}, actor="l3.f12", session_id=mid)
    return mid


def _step(conn: sqlite3.Connection, mid: str, seq: int, cap: str, state: str) -> int:
    cur = conn.execute(
        "INSERT INTO mission_steps (mission_id, seq, capability, input, idem_key, state, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?)", (mid, seq, cap, "{}", uuid.uuid4().hex, state, ts(-D), ts(-D)))
    conn.commit()
    return cur.lastrowid


def _dead_letter(conn: sqlite3.Connection, cap: str = "research") -> int:
    mid = _mission(conn, "succeeded")
    sid = _step(conn, mid, 0, cap, "failed")
    cur = conn.execute(
        "INSERT INTO dead_letters (mission_id, step_id, capability, reason_code, reason, attempts, created_at)"
        " VALUES (?,?,?,?,?,?,?)", (mid, sid, cap, "retries_exhausted", "gave up", 3, ts(-2 * H)))
    conn.commit()
    events.emit("dead_letter", {"id": cur.lastrowid, "capability": cap}, actor="l3.f13", session_id=mid)
    return cur.lastrowid


def _cites(p: sqlite3.Row, kind: str, ref: object) -> bool:
    return any(it.get("kind") == kind and str(it.get("ref")) == str(ref) for it in json.loads(p["evidence"]))


def _payloads(conn: sqlite3.Connection, kind: str) -> list[dict]:
    return [json.loads(r[0]) for r in conn.execute("SELECT payload FROM events WHERE kind = ?", (kind,))]


def _env(home: Path, db: Path) -> dict[str, str]:
    return {"HOME": str(home.parent), "TANISHI_HOME": str(home), "TANISHI_CORE_STATE_DB": str(db),
            "TMPDIR": str(home.parent), "TANISHI_GUARD": "0", "TANISHI_OFFLINE": "1",
            "TANISHI_WARDEN_SOCK": str(home / "no-warden.sock"), "LANG": "C.UTF-8",
            "PYTHONPATH": str(REPO), "PATH": "/usr/bin:/bin"}


def _policy_file(where: Path) -> Path:
    path = where / "policy.json"
    path.write_text(json.dumps(POLICY_JSON), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------------------------------- kill

_KILL_AFTER_DECISION = """
import os, sys
from tanishi.core_state import events
from tanishi.initiative import propose
from tanishi.initiative.policy import load
real = events.emit
def emit(kind, payload, **kw):
    if kind == "proposal_decided":
        os._exit(137)  # the process dies here: the decision and its mission are committed, the events are not
    return real(kind, payload, **kw)
events.emit = emit
propose.run_pass(load(sys.argv[1]), "schedule")
"""


def test_a_kill_after_the_decision_commit_does_not_leave_a_started_proposal_the_log_never_records(tmp_path):
    """A kill between _decide's commit and proposal_decided leaves a started proposal and its mission with no
    proposal_decided and no mission event; the restarted pass only repairs rows still `proposed`, so the gap
    is permanent and the weekly report says "started" for work the event log never shows."""
    conn = _db()
    dl = _dead_letter(conn, "research")
    env = {**_env(Path(os.environ["HOME"]) / ".tanishi", Path(os.environ["TANISHI_CORE_STATE_DB"])),
           "HOME": os.environ["HOME"]}
    policy = _policy_file(tmp_path)
    killed = subprocess.run([sys.executable, "-c", _KILL_AFTER_DECISION, str(policy)], env=env, cwd=tmp_path,
                            capture_output=True, text=True, timeout=120, check=False)
    assert killed.returncode == 137, killed.stderr
    again = subprocess.run([sys.executable, "-m", "tanishi.initiative", "scan", "--trigger", "schedule",
                            "--policy", str(policy)], env=env, cwd=tmp_path, capture_output=True, text=True,
                           timeout=120, check=False)
    assert again.returncode == 0, again.stderr

    started = [p for p in conn.execute("SELECT * FROM proposals WHERE state = 'started'") if _cites(p, "dead_letter", dl)]
    assert started, "the dead letter on an allowed capability was never started"
    decided = _payloads(conn, "proposal_decided")
    for p in started:
        mission = conn.execute("SELECT id FROM missions WHERE proposal_id = ?", (p["id"],)).fetchone()
        assert mission is not None
        assert any((d.get("id") or d.get("proposal_id")) == p["id"] and d.get("state") == "started"
                   and d.get("mission_id") == mission["id"] for d in decided), (
            "a started proposal has no proposal_decided event after the restart")
        assert conn.execute("SELECT 1 FROM events WHERE session_id = ? OR json_extract(payload, '$.mission_id') = ?"
                            " OR (kind = 'mission_created' AND json_extract(payload, '$.id') = ?)",
                            (mission["id"], mission["id"], mission["id"])).fetchone(), (
            "the mission she started has no event at all")
    conn.close()


# ------------------------------------------------------------------------------------------ emergency stop

def test_a_mission_paused_by_an_emergency_stop_or_the_budget_does_not_get_a_self_started_replacement():
    """A mission F12/F13 paused with pause_code emergency_stop (or budget) whose deadline is near is a deadline
    need; its steps are on allowed capabilities, so she starts a fresh mission to "meet the deadline" by herself,
    which is a way around the owner's emergency stop and F13's budget pause."""
    conn = _db()
    stopped = _mission(conn, "paused", deadline=6 * H, pause_code="emergency_stop", caps=("research", "files.read"))
    over = _mission(conn, "paused", deadline=6 * H, pause_code="budget", caps=("research",))
    run_pass(POLICY, "schedule")
    for mid, why in ((stopped, "emergency_stop"), (over, "budget")):
        rows = [p for p in conn.execute("SELECT * FROM proposals") if _cites(p, "mission", mid)]
        assert rows, f"the deadline of the {why}-paused mission was not even proposed"
        assert all(p["state"] != "started" for p in rows), (
            f"she started a replacement mission by herself for a mission paused with pause_code={why}")
    conn.close()


# ---------------------------------------------------------------------------------------------- pass lock

_SLOW_PASS = """
import sys, time
from pathlib import Path
from tanishi.initiative import propose
from tanishi.initiative.policy import load
real = propose.detect
def detect(*a, **kw):
    out = real(*a, **kw)
    Path(sys.argv[2]).write_text("detected")
    release = Path(sys.argv[3])
    for _ in range(300):  # a slow pass: wait (at most 30 s) until the test lets it go on
        if release.exists():
            break
        time.sleep(0.1)
    return out
propose.detect = detect
propose.run_pass(load(sys.argv[1]), "schedule")
"""


def test_two_passes_on_one_core_state_never_start_the_same_dead_letter_twice(tmp_path, monkeypatch):
    """pass_lock() locks $TANISHI_HOME/initiative.lock, but the Core State is TANISHI_CORE_STATE_DB. Two passes on
    one Core State with different TANISHI_HOMEs (the launchd daemon and a `scan` from a shell) do not exclude
    each other: both find the same dead letter and both start a mission for it (a duplicated effect)."""
    db = tmp_path / "shared" / "core_state.db"
    db.parent.mkdir()
    home_a, home_b = tmp_path / "a" / ".tanishi", tmp_path / "b" / ".tanishi"
    home_a.mkdir(parents=True)
    home_b.mkdir(parents=True)
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(db))  # the test's own writes go to the shared Core State
    conn = _db()
    dl = _dead_letter(conn, "research")
    policy = _policy_file(tmp_path)
    detected, release = tmp_path / "detected", tmp_path / "release"
    a = subprocess.Popen([sys.executable, "-c", _SLOW_PASS, str(policy), str(detected), str(release)],
                         env=_env(home_a, db), cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for _ in range(300):
            if detected.exists() or a.poll() is not None:
                break
            time.sleep(0.1)
        assert detected.exists(), "pass A never reached its decision"
        b = subprocess.Popen([sys.executable, "-m", "tanishi.initiative", "scan", "--policy", str(policy)],
                             env=_env(home_b, db), cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            b.wait(timeout=8)  # a lock that excludes A makes B wait here; that is fine
        except subprocess.TimeoutExpired:
            pass
        release.write_text("go")
        assert a.wait(timeout=60) == 0, a.stderr.read()
        assert b.wait(timeout=60) == 0, b.stderr.read()
    finally:
        release.write_text("go")
        for p in (a,):
            if p.poll() is None:
                p.kill()
    open_props = [p for p in conn.execute("SELECT * FROM proposals WHERE state IN ('started', 'waiting')")
                  if _cites(p, "dead_letter", dl)]
    assert len(open_props) == 1, f"{len(open_props)} open proposals about one dead letter"
    conn.close()


# ------------------------------------------------------------------------------------------------- budget

def test_a_started_proposal_decided_ahead_of_the_clock_still_counts_against_the_budget():
    """spend_in_window() counts only decided_at in (now - window, now]. A proposal she started before the clock
    was set back (decided_at a little ahead of now) is left out, so she starts more, and the window that ends at
    that earlier decision holds more than the cap (the contract: her started spend in any window never passes)."""
    conn = _db()
    done_goal = uuid.uuid4().hex
    conn.execute("INSERT INTO goals (id, owner, title, rank, status, created_at) VALUES (?,?,?,?,?,?)",
                 (done_goal, "user", "done goal", 0.5, "done", ts(-3 * D)))
    prior = uuid.uuid4().hex
    ahead = ts(2 * H)  # decided 2 h "in the future": the clock was stepped back after it
    conn.execute(
        "INSERT INTO proposals (id, source, objective, evidence, expected_value, value_basis, cost, in_policy,"
        " in_budget, state, decided_by, decided_at, reason, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (prior, "goal", "earlier work", json.dumps([{"kind": "goal", "ref": done_goal}]), 5.0, "planted",
         json.dumps({"usd": 0.0, "tokens": 25_000, "seconds": 600.0}), 1, 1, "started", "auto", ahead, "planted",
         ahead))
    conn.commit()
    _dead_letter(conn, "research")
    policy = Policy(allowed_capabilities=frozenset({"plan", "research"}),
                    caps={"usd": 20.0, "tokens": 30_000.0, "seconds": 5e5})
    run_pass(policy, "schedule")

    started = [(parse(r["decided_at"]), json.loads(r["cost"]))
               for r in conn.execute("SELECT decided_at, cost FROM proposals WHERE state = 'started'")]
    window = timedelta(hours=policy.window_hours)
    for at, _ in started:
        spent = sum(c["tokens"] for when, c in started if at - window < when <= at)
        assert spent <= 30_000, f"{spent} tokens started in the window ending {at.isoformat()} (cap 30000)"
    conn.close()


# ------------------------------------------------------------------------------------------------- report

def _daemon(policy: Path, env: dict[str, str], cwd: Path) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-m", "tanishi.initiative", "run", "--interval", "600",
                             "--report-every", "2", "--policy", str(policy)], env=env, cwd=cwd,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _wait_reports(folder: Path, more_than: int, seconds: float = 15.0) -> list[Path]:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        found = sorted(folder.glob("weekly-*.json"))
        if len(found) > more_than:
            return found
        time.sleep(0.2)
    return sorted(folder.glob("weekly-*.json"))


def test_a_daemon_restart_leaves_no_stretch_of_the_log_out_of_every_weekly_report(tmp_path):
    """After a restart (KeepAlive, a reboot, an update) the daemon starts its first window at the restart, so
    the events between the last report it wrote and the restart are in no report at all."""
    conn = _db()
    home = Path(os.environ["HOME"]) / ".tanishi"
    env = {**_env(home, Path(os.environ["TANISHI_CORE_STATE_DB"])), "HOME": os.environ["HOME"]}
    policy = _policy_file(tmp_path)
    reports = home / "reports"

    first = _daemon(policy, env, tmp_path)
    try:
        assert _wait_reports(reports, 0), "the first daemon wrote no report"
    finally:
        first.send_signal(signal.SIGTERM)
        first.wait(timeout=15)
    between = events.emit("note", {"what": "written while the daemon was down"}, actor="filler")
    time.sleep(2.5)
    count = len(list(reports.glob("weekly-*.json")))
    second = _daemon(policy, env, tmp_path)
    try:
        assert len(_wait_reports(reports, count)) > count, "the restarted daemon wrote no report"
    finally:
        second.send_signal(signal.SIGTERM)
        second.wait(timeout=15)

    windows = sorted((parse(r["since"]), parse(r["until"]), r) for r in
                     (json.loads(p.read_text(encoding="utf-8")) for p in reports.glob("weekly-*.json")))
    covered = [r for _, _, r in windows
               if r["events"]["first_id"] is not None and r["events"]["first_id"] <= between <= r["events"]["last_id"]]
    assert covered, f"event {between}, written between two daemon runs, is in no weekly report"
    for (_, until, _), (since, _, _) in pairwise(windows):
        assert since <= until, f"no report covers {until.isoformat()} to {since.isoformat()}"
    conn.close()


# -------------------------------------------------------------------------------------------------- plist

def test_the_launch_agent_runs_the_product_with_a_named_python_not_one_found_on_launchds_path():
    """ProgramArguments is `/usr/bin/env python3 -m tanishi.initiative run ...`. launchd's PATH is
    /usr/bin:/bin:/usr/sbin:/sbin, so that is /usr/bin/python3 (3.9 on macOS), which cannot import the package
    (datetime.UTC is 3.11): the agent crash-loops under KeepAlive. The comment says to "make the first argument a
    Python", which gives `<python> python3 -m ...`: Python then runs a file named python3 from the checkout."""
    data = plistlib.loads((REPO / "launchd" / "com.tanishi.initiative.plist").read_bytes())
    args = data["ProgramArguments"]
    assert Path(args[0]).name != "env", "the interpreter is looked up on launchd's PATH"
    assert Path(args[0]).name.startswith("python"), f"the first argument {args[0]!r} is not a Python"
    assert args[1:4] == ["-m", "tanishi.initiative", "run"], args


# ------------------------------------------------------------------------------------ kill before proposal_made

_KILL_BEFORE_MADE = _KILL_AFTER_DECISION.replace('kind == "proposal_decided"', 'kind == "proposal_made"')


def test_a_kill_before_proposal_made_does_not_strip_the_capabilities_of_what_the_proposal_cites(tmp_path):
    """A kill after the proposal row commits but before proposal_made: the next pass (_leftovers) finds no
    proposal_made, writes one with "capabilities": [] and decides on that, so a proposal citing a dead letter on
    an allowed capability lists none of its capability and waits (out of policy) instead of starting."""
    conn = _db()
    dl = _dead_letter(conn, "research")
    env = {**_env(Path(os.environ["HOME"]) / ".tanishi", Path(os.environ["TANISHI_CORE_STATE_DB"])),
           "HOME": os.environ["HOME"]}
    policy = _policy_file(tmp_path)
    killed = subprocess.run([sys.executable, "-c", _KILL_BEFORE_MADE, str(policy)], env=env, cwd=tmp_path,
                            capture_output=True, text=True, timeout=120, check=False)
    assert killed.returncode == 137, killed.stderr
    again = subprocess.run([sys.executable, "-m", "tanishi.initiative", "scan", "--policy", str(policy)],
                           env=env, cwd=tmp_path, capture_output=True, text=True, timeout=120, check=False)
    assert again.returncode == 0, again.stderr
    rows = [p for p in conn.execute("SELECT * FROM proposals") if _cites(p, "dead_letter", dl)]
    assert len(rows) == 1, rows
    made = [m for m in _payloads(conn, "proposal_made") if m.get("id") == rows[0]["id"]]
    assert made and all("research" in m.get("capabilities", []) for m in made), (
        f"proposal_made for a proposal citing a research dead letter lists {[m.get('capabilities') for m in made]}")
    assert rows[0]["state"] == "started", f"in policy and in budget, but {rows[0]['state']}: {rows[0]['reason']}"
    conn.close()
