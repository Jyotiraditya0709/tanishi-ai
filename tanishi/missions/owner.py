"""The owner's commands on a running or stopped mission (F13): message, approve, fix, restart.

Each does its act and, in the same transaction, writes one `interventions` row and one `intervention` event, so
there is no way to act without it being counted. Nothing else writes interventions: creating a mission, a runner
start (also after `kill -9` or at login), retries, dead letters, cap refusals and the watchdog are not the owner.
The owner's words are never stored in an event or a `detail`: a message goes to a private inbox file.
"""
from __future__ import annotations

import json
import os
import sqlite3
from typing import Any

from tanishi.core_state import db, events, l3
from tanishi.missions import policy
from tanishi.missions.store import dumps, event, tx

ACTOR = "l3.f13"


class OwnerError(Exception):
    """The command is refused, and nothing was written."""


def _mission(conn: sqlite3.Connection, mission_id: str) -> sqlite3.Row:
    m = conn.execute("SELECT id, state FROM missions WHERE id=?", (mission_id,)).fetchone()
    if m is None:
        raise OwnerError(f"unknown mission {mission_id}")
    return m


def _step(conn: sqlite3.Connection, mission_id: str, name: str) -> sqlite3.Row:
    rows = conn.execute(
        "SELECT s.id, s.seq, s.state, s.node_id, s.error, s.attempt, s.capability, n.commitment, g.title FROM "
        "mission_steps s LEFT JOIN plan_nodes n ON n.goal_id = s.node_id LEFT JOIN goals g ON g.id = s.node_id "
        "WHERE s.mission_id = ?", (mission_id,)).fetchall()
    for r in rows:
        if (r["title"] or f"step{r['seq']}") == name:
            return r
    raise OwnerError(f"mission {mission_id} has no step named {name!r}")


def _record(conn: sqlite3.Connection, mission_id: str | None, kind: str, detail: str, channel: str = "cli") -> None:
    """The intervention event and its row, inside the caller's transaction."""
    rec = l3.Intervention(ts=l3.now_iso(), kind=l3.InterventionKind(kind), channel=channel, mission_id=mission_id,
                          detail=detail)
    event_id = events.append(conn, "intervention", rec.to_payload(), ACTOR, mission_id)
    conn.execute("INSERT INTO interventions(ts, mission_id, kind, channel, detail, event_id) VALUES (?,?,?,?,?,?)",
                 (rec.ts, mission_id, kind, channel, detail, event_id))


def _set_mission(conn: sqlite3.Connection, mission_id: str, frm: str, to: str, reason: str) -> None:
    ts = l3.now_iso()
    conn.execute("UPDATE missions SET state=?, pause_code=NULL, pause_reason=NULL, finished_at=NULL, report=NULL, "
                 "updated_at=? WHERE id=?", (to, ts, mission_id))
    event(conn, "mission_state", {"mission_id": mission_id, "from": frm, "to": to, "pause_code": None,
                                  "reason": reason}, mission_id)


def _save_policy(conn: sqlite3.Connection, row: sqlite3.Row, pol: policy.Policy) -> None:
    if row["node_id"]:
        conn.execute("UPDATE plan_nodes SET commitment=?, updated_at=? WHERE goal_id=?",
                     (pol.dump(), l3.now_iso(), row["node_id"]))


def message(conn: sqlite3.Connection, mission_id: str, text: str, *, channel: str = "cli") -> None:
    """Hand the owner's words to the mission (a private inbox file, 0600) and count the intervention."""
    _mission(conn, mission_id)
    if not text.strip():
        raise OwnerError("an empty message")
    inbox = db.tanishi_home() / "inbox"
    inbox.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(inbox / f"{mission_id}.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": l3.now_iso(), "text": text}, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    with tx(conn):
        _record(conn, mission_id, "message", "the owner sent a message to the mission", channel)


def approve(conn: sqlite3.Connection, mission_id: str, step_name: str, *, channel: str = "cli") -> None:
    """Approve a step: it runs on the next runner pass. Only a step not yet finished can be approved."""
    with tx(conn):
        m = _mission(conn, mission_id)
        s = _step(conn, mission_id, step_name)
        err = json.loads(s["error"]) if s["error"] else {}
        if s["state"] in ("done", "failed", "dropped") or (s["state"] == "paused" and err.get("kind") != "needs_approval"):
            raise OwnerError(f"step {step_name!r} is {s['state']} and is not waiting for an approval")
        pol = policy.parse(s["commitment"])
        pol.approved = True
        _save_policy(conn, s, pol)
        if s["state"] == "paused":
            conn.execute("UPDATE mission_steps SET state='ready', error=NULL, updated_at=? WHERE id=? AND state='paused'",
                         (l3.now_iso(), s["id"]))
            if m["state"] == "paused":
                _set_mission(conn, mission_id, "paused", "running", "the owner approved a step")
        _record(conn, mission_id, "approval", f"the owner approved step {step_name}", channel)


def _reopen(conn: sqlite3.Connection, mission_id: str, only: int | None = None) -> None:
    """Make failed steps (or just `only`) ready with fresh retries, and the steps dropped because of them too."""
    ts = l3.now_iso()
    failed = conn.execute("SELECT id, node_id, attempt, state FROM mission_steps WHERE mission_id=? AND state='failed'"
                          + ("" if only is None else f" AND id={int(only)}"), (mission_id,)).fetchall()
    for s in failed:
        row = conn.execute("SELECT commitment FROM plan_nodes WHERE goal_id=?", (s["node_id"],)).fetchone() \
            if s["node_id"] else None
        if row is not None:
            pol = policy.parse(row["commitment"])
            pol.base = s["attempt"]
            conn.execute("UPDATE plan_nodes SET commitment=?, state='planned', updated_at=? WHERE goal_id=?",
                         (pol.dump(), ts, s["node_id"]))
        conn.execute("UPDATE mission_steps SET state='ready', error=NULL, finished_at=NULL, lease_owner=NULL, "
                     "lease_until_ms=0, updated_at=? WHERE id=? AND state='failed'", (ts, s["id"]))
    # steps dropped only because a step they needed had failed get their turn again
    conn.execute("UPDATE plan_nodes SET state='planned', drop_reason=NULL, updated_at=? WHERE mission_id=? "
                 "AND state='dropped'", (ts, mission_id))
    conn.execute("UPDATE mission_steps SET state='ready', error=NULL, finished_at=NULL, updated_at=? "
                 "WHERE mission_id=? AND state='dropped' AND (error LIKE '%\"blocked\"%' OR error LIKE '%\"budget\"%')",
                 (ts, mission_id))


def fix(conn: sqlite3.Connection, mission_id: str, step_name: str, new_input: Any, *, channel: str = "cli") -> None:
    """Replace a failed step's input, resolve its dead letter as owner_fixed and make the step runnable again."""
    if not isinstance(new_input, dict):
        raise OwnerError("the new input must be a JSON object")
    with tx(conn):
        m = _mission(conn, mission_id)
        s = _step(conn, mission_id, step_name)
        if s["state"] != "failed":
            raise OwnerError(f"step {step_name!r} is {s['state']}, not failed")
        ts = l3.now_iso()
        conn.execute("UPDATE mission_steps SET input=? WHERE id=?", (dumps(new_input), s["id"]))
        conn.execute("UPDATE dead_letters SET resolved_at=?, resolution='owner_fixed' WHERE step_id=? "
                     "AND resolution IS NULL", (ts, s["id"]))
        _reopen(conn, mission_id, only=s["id"])
        if m["state"] in ("failed", "paused", "cancelled"):
            _set_mission(conn, mission_id, m["state"], "running", "the owner fixed a step")
        _record(conn, mission_id, "fix", f"the owner replaced the input of step {step_name}", channel)


def restart(conn: sqlite3.Connection, mission_id: str, *, channel: str = "cli") -> None:
    """A stopped mission runs again: open dead letters are resolved as retried, their steps get fresh retries."""
    with tx(conn):
        m = _mission(conn, mission_id)
        if m["state"] in ("succeeded", "pending"):
            raise OwnerError(f"mission {mission_id} is {m['state']}: there is nothing to restart")
        ts = l3.now_iso()
        conn.execute("UPDATE dead_letters SET resolved_at=?, resolution='retried' WHERE mission_id=? "
                     "AND resolution IS NULL", (ts, mission_id))
        _reopen(conn, mission_id)
        if m["state"] in ("failed", "paused", "cancelled"):
            _set_mission(conn, mission_id, m["state"], "running", "the owner restarted the mission")
        _record(conn, mission_id, "restart", "the owner restarted the mission", channel)


__all__ = ["OwnerError", "message", "approve", "fix", "restart"]
