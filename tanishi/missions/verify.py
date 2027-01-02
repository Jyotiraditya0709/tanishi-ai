"""The independent verifier's one write (L3-shared section 1, D39): `missions.verified`, `verified_by`, `verified_at`
and the `mission_verified` event, in one transaction.

Only a checker that did not run the mission may call it: F17's check (`build/checks/f17.py`, which sets the columns
itself), F26's run, or the owner for his real objective. It refuses an actor that wrote any of the mission's
`mission_created` or `mission_state` events, so the runner can never verify its own work. Nothing in the runner calls
it: a mission that reached `succeeded` passed only her own done-check.
"""
from __future__ import annotations

import sqlite3

from tanishi.core_state import events, l3
from tanishi.missions.store import connect, tx

RUNNER_ACTORS = ("l3.f12", "l3.f13", "l3.f16", "l3.f17")


class NotIndependent(Exception):
    """The verifier also ran the mission, or the mission does not exist. Nothing was written."""


def record(mission_id: str, verified: bool, verified_by: str, *, actor: str,
           conn: sqlite3.Connection | None = None) -> int:
    """Set the three columns and write `mission_verified` as `actor`. Returns the event id."""
    if not isinstance(verified_by, str) or not verified_by.strip():
        raise ValueError("verified_by names who checked the deliverable")
    if not isinstance(actor, str) or not actor.strip() or actor in RUNNER_ACTORS:
        raise NotIndependent(f"{actor!r} runs missions and cannot verify one")
    own = conn is None
    c = connect() if own else conn
    try:
        with tx(c):
            if c.execute("SELECT 1 FROM missions WHERE id=?", (mission_id,)).fetchone() is None:
                raise NotIndependent(f"no mission {mission_id}")
            wrote = c.execute("SELECT 1 FROM events WHERE session_id=? AND actor=? AND kind IN "
                              "('mission_created','mission_state') LIMIT 1", (mission_id, actor)).fetchone()
            if wrote:
                raise NotIndependent(f"{actor} wrote this mission's own state events")
            at = l3.now_iso()
            c.execute("UPDATE missions SET verified=?, verified_by=?, verified_at=?, updated_at=? WHERE id=?",
                      (int(bool(verified)), verified_by, at, at, mission_id))
            return events.append(c, "mission_verified", {"mission_id": mission_id, "verified": bool(verified),
                                                         "verified_by": verified_by, "verified_at": at},
                                 actor, mission_id)
    finally:
        if own:
            c.close()


__all__ = ["NotIndependent", "record"]
