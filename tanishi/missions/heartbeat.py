"""Heartbeats and the watchdog (F13).

While a step is `claimed` or `intent`, a worker thread of the runner keeps `mission_steps.heartbeat_ms` fresh, at
least every `timeout_s / 4` (it beats every `timeout_s / 8`), and keeps the lease alive with it. It writes on its own
connection, guarded by the step's fence, so a fenced or stale runner can never write through it. Heartbeats write no
events (they would flood the chain).

The watchdog is a separate process: `python -m tanishi.missions watchdog --once`. A step is stuck when it is
`claimed` or `intent` and `now - heartbeat_ms > timeout_s + grace`. It is made an unknown outcome (`unknown`, fence
+1, lease void) with one `heartbeat_stuck` event, so the runner that went quiet is fenced if it wakes, and the next
runner looks the step up instead of rerunning it.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from typing import Any

from tanishi.core_state import events, l3
from tanishi.missions import policy
from tanishi.missions.store import connect, event, tx

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_S = 120.0
DEFAULT_GRACE_S = 30.0


def grace_s() -> float:
    try:
        return max(0.0, float(os.environ.get("TANISHI_MISSION_STUCK_GRACE_S", DEFAULT_GRACE_S)))
    except ValueError:
        return DEFAULT_GRACE_S


class HeartbeatWorker(threading.Thread):
    """Beats for one step at a time. `watch()` before its work, `clear()` after; `close()` stops the thread."""

    def __init__(self, db_path: str | None, lease_ms: int) -> None:
        super().__init__(name="mission-heartbeat", daemon=True)
        self.db_path, self.lease_ms = db_path, lease_ms
        self._cond = threading.Condition()
        self._target: tuple[int, int, float, float] | None = None
        self._quit = False
        self._conn: sqlite3.Connection | None = None

    def watch(self, step_id: int, fence: int, timeout_s: float) -> None:
        period = min(10.0, max(0.05, timeout_s / 8))
        with self._cond:
            # a hung act is not kept alive for ever: the beats stop at twice its timeout, so the watchdog can see it
            self._target = (step_id, fence, period, time.monotonic() + 2 * timeout_s + 1.0)
            self._cond.notify_all()
        if not self.is_alive():
            self.start()

    def clear(self) -> None:
        with self._cond:
            self._target = None
            self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            self._quit = True
            self._cond.notify_all()
        if self.is_alive():
            self.join(timeout=5)

    def run(self) -> None:
        try:
            while True:
                with self._cond:
                    while self._target is None and not self._quit:
                        self._cond.wait()
                    if self._quit:
                        return
                    target = self._target
                    self._cond.wait(timeout=target[2])
                    if self._quit:
                        return
                    if self._target != target:
                        continue
                    if time.monotonic() > target[3]:
                        self._cond.wait()  # silent until the next watch()/clear()
                        continue
                self._beat(target[0], target[1])
        finally:
            if self._conn is not None:
                self._conn.close()

    def _beat(self, step_id: int, fence: int) -> None:
        try:
            if self._conn is None:
                self._conn = connect(self.db_path, migrate=False)
            now = l3.wall_ms()
            self._conn.execute(
                "UPDATE mission_steps SET heartbeat_ms = ?, lease_until_ms = ? WHERE id = ? AND fence = ? "
                "AND state IN ('claimed', 'intent') AND lease_until_ms > ?",
                (now, now + self.lease_ms, step_id, fence, now))
        except sqlite3.Error as exc:  # a missed beat is caught by the next one; a stuck step by the watchdog
            logger.warning("heartbeat write failed: %s", type(exc).__name__)


def effective_timeout(registry: Any, name: str, pol: policy.Policy) -> float:
    """The step's timeout: its own, else its capability contract's, else the tool's registry timeout, else 120 s."""
    return explicit_timeout(registry, name, pol) or DEFAULT_TIMEOUT_S


def explicit_timeout(registry: Any, name: str, pol: policy.Policy) -> float | None:
    """The same, but None when nothing names one (then the act is bounded only by the runner's wall clock)."""
    if pol.timeout_s and pol.timeout_s != DEFAULT_TIMEOUT_S:
        return float(pol.timeout_s)
    entry = (getattr(registry, "contracts", None) or {}).get(name)
    t = getattr(getattr(entry, "contract", None), "timeout_s", None)
    if isinstance(t, (int, float)) and t > 0:
        return float(t)
    tool = registry.tools.get(name)
    if tool is not None:
        from tanishi.tools.registry import _registry_timeout_seconds
        t = _registry_timeout_seconds(tool)
        if t:
            return float(t)
    return None


def scan(conn: sqlite3.Connection, *, now_ms: int | None = None) -> list[dict[str, Any]]:
    """Find stuck steps, make each an unknown outcome once, and return them. Safe while a runner is frozen."""
    now = l3.wall_ms() if now_ms is None else now_ms
    grace_ms = int(grace_s() * 1000)
    stuck: list[dict[str, Any]] = []
    rows = conn.execute(
        "SELECT s.id, s.mission_id, s.heartbeat_ms, s.node_id FROM mission_steps s "
        "WHERE s.state IN ('claimed', 'intent') ORDER BY s.id").fetchall()
    for r in rows:
        timeout = policy.load(conn, r["id"], r["node_id"]).timeout_s or DEFAULT_TIMEOUT_S
        if now - r["heartbeat_ms"] <= timeout * 1000 + grace_ms:
            continue
        with tx(conn):
            # the same guard as a heartbeat: only if it is still stuck at this heartbeat, not beaten meanwhile
            n = conn.execute(
                "UPDATE mission_steps SET state='unknown', fence=fence+1, lease_until_ms=0, updated_at=? "
                "WHERE id=? AND state IN ('claimed','intent') AND heartbeat_ms=?",
                (l3.now_iso(), r["id"], r["heartbeat_ms"])).rowcount
            if n != 1:
                continue
            events.append(conn, "heartbeat_stuck", {"step_id": r["id"], "heartbeat_ms": r["heartbeat_ms"],
                                                    "now_ms": now}, "l3.f13", r["mission_id"])
            st = conn.execute("SELECT id, mission_id, seq, capability, idem_key, fence, attempt, brain FROM "
                              "mission_steps WHERE id=?", (r["id"],)).fetchone()
            event(conn, "step_unknown", {"step_id": st["id"], "mission_id": st["mission_id"], "seq": st["seq"],
                                         "capability": st["capability"], "idem_key": st["idem_key"],
                                         "fence": st["fence"], "attempt": st["attempt"], "brain": st["brain"]},
                  st["mission_id"])
        stuck.append({"mission_id": r["mission_id"], "step_id": r["id"], "heartbeat_ms": r["heartbeat_ms"],
                      "now_ms": now})
    return stuck
