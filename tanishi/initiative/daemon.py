"""The daemon: a pass on a schedule, a pass soon after an event that can change what is needed, a report per period."""
from __future__ import annotations

import logging
import signal
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tanishi.core_state.db import tanishi_home
from tanishi.initiative import report as reports
from tanishi.initiative.policy import Policy
from tanishi.initiative.propose import ACTOR, connect, run_pass
from tanishi.initiative.timeutil import compact

log = logging.getLogger("tanishi.initiative")

TRIGGER_KINDS = ("dead_letter", "step_failed", "mission_state", "mission_created", "measurement")
POLL_S = 0.4
DEBOUNCE_S = 0.3
REPORT_DELAY_S = 0.5  # write a report a moment after its boundary so every event before it is committed


def _last_event_id(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]


def _new_trigger(conn: sqlite3.Connection, after: int) -> tuple[bool, int]:
    """(whether an event by someone else that can change what is needed arrived after id `after`, newest id seen)."""
    rows = conn.execute("SELECT id, kind, actor FROM events WHERE id > ? ORDER BY id", (after,)).fetchall()
    hit = any(r[1] in TRIGGER_KINDS and r[2] != ACTOR for r in rows)
    return hit, rows[-1][0] if rows else after


def run(policy: Policy, interval: float, report_every: float, stop: threading.Event | None = None) -> int:
    stop = stop or threading.Event()
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop.set())
    watch = connect()
    seen = _last_event_id(watch)
    window_start = datetime.now(UTC)
    report_due = window_start + timedelta(seconds=report_every)
    next_pass = 0.0  # a pass at once
    pending_event_at: float | None = None
    out_dir = Path(tanishi_home()) / "reports"
    try:
        while not stop.is_set():
            now_m = time.monotonic()
            try:
                hit, seen = _new_trigger(watch, seen)
            except sqlite3.Error as exc:
                log.warning("event poll failed: %s", exc)
                hit = False
            if hit and pending_event_at is None:
                pending_event_at = now_m + DEBOUNCE_S
            due_event = pending_event_at is not None and now_m >= pending_event_at
            if now_m >= next_pass or due_event:
                pending_event_at = None
                try:
                    res = run_pass(policy, "schedule" if now_m >= next_pass else "event")
                    if res.made:
                        log.info("pass made %d proposals (%d started)", len(res.made), len(res.started))
                except Exception:
                    log.exception("pass failed; will try again")
                next_pass = time.monotonic() + interval
            if datetime.now(UTC) >= report_due + timedelta(seconds=REPORT_DELAY_S):
                try:
                    data = reports.build(window_start, report_due)
                    reports.write(data, out_dir / f"weekly-{compact(report_due)}.json")
                except Exception:
                    log.exception("report failed")
                window_start = report_due
                report_due = report_due + timedelta(seconds=report_every)
            stop.wait(POLL_S)
    finally:
        watch.close()
    return 0
