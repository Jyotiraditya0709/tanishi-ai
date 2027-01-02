"""Caps, reservations and their events (F13).

A call reserves what it expects to use before it runs, with one guarded UPDATE per resource inside
`BEGIN IMMEDIATE`, so parallel callers (threads or processes) can never share the same remaining budget:

    UPDATE budgets SET reserved = reserved + :amount
     WHERE mission_id = :m AND resource = :r AND spent + reserved + :amount <= cap

It is all or nothing across resources. After the call, `settle` charges what was used; `release` gives a hold back.
Every step writes one `budget` event per resource (L3-shared, section 3 and 12).
"""
from __future__ import annotations

import math
import sqlite3
import time
from typing import Any

from tanishi.core_state import events, l3
from tanishi.missions.store import connect

ACTOR = "l3.f13"
RESOURCES = ("tokens", "usd", "seconds", "attempts", "brain_calls")
EPS = 1e-9  # money and seconds are floats: three $0.10 holds must fit a $0.30 cap


class BudgetExceeded(Exception):
    """A reservation did not fit. `resource` is the one that did not."""

    def __init__(self, resource: str, message: str = "") -> None:
        super().__init__(message or f"the {resource} cap would be exceeded")
        self.resource = resource


def _amounts(**kw: Any) -> dict[str, float]:
    out: dict[str, float] = {}
    for res in RESOURCES:
        v = kw.get(res, 0)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
            raise ValueError(f"{res} must be a finite number, not negative")
        if v > 0:
            out[res] = float(v)
    return out


def _emit(conn: sqlite3.Connection, mission_id: str, resource: str, action: str, amount: float,
          step_id: int | None, reservation_id: int | None) -> None:
    row = conn.execute("SELECT cap, reserved, spent FROM budgets WHERE mission_id=? AND resource=?",
                       (mission_id, resource)).fetchone()
    cap, reserved, spent = (row["cap"], row["reserved"], row["spent"]) if row else (0.0, 0.0, 0.0)
    payload = l3.BudgetEvent(mission_id=mission_id, resource=l3.Resource(resource), action=action, amount=amount,
                             cap=cap, reserved=reserved, spent=spent, step_id=step_id,
                             reservation_id=reservation_id).to_payload()
    events.append(conn, "budget", payload, ACTOR, mission_id)


def _transaction(conn: sqlite3.Connection | None, work):
    """Run work(conn) in one write transaction, retrying when SQLite says busy. Inside the caller's open
    transaction it runs under a savepoint instead and the caller commits."""
    own = conn is None
    c = connect() if own else conn
    try:
        if c.in_transaction:
            c.execute("SAVEPOINT f13_budget")
            try:
                out = work(c)
            except BaseException:
                c.execute("ROLLBACK TO f13_budget")
                c.execute("RELEASE f13_budget")
                raise
            c.execute("RELEASE f13_budget")
            return out
        delay = 0.01
        for attempt in range(8):
            try:
                c.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                if attempt == 7 or not _busy(exc):
                    raise
                time.sleep(delay)
                delay = min(delay * 2, 0.5)
                continue
            try:
                out = work(c)
                c.execute("COMMIT")
            except BaseException:
                if c.in_transaction:
                    c.execute("ROLLBACK")
                raise
            events.flush(c)
            return out
    finally:
        if own:
            c.close()


def _busy(exc: sqlite3.OperationalError) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def reserve(mission_id: str, *, tokens: int = 0, usd: float = 0.0, seconds: float = 0.0, attempts: int = 0,
            brain_calls: int = 0, step_id: int | None = None, conn: sqlite3.Connection | None = None
            ) -> dict[str, int]:
    """Hold these amounts for a call. Returns {resource: reservation id}; raises BudgetExceeded and holds nothing
    when any resource does not fit (one `refused` event is written). An unknown mission raises KeyError."""
    want = _amounts(tokens=tokens, usd=usd, seconds=seconds, attempts=attempts, brain_calls=brain_calls)
    refusal: list[BudgetExceeded] = []

    def work(c: sqlite3.Connection) -> dict[str, int]:
        if c.execute("SELECT 1 FROM missions WHERE id=?", (mission_id,)).fetchone() is None:
            raise KeyError(f"unknown mission {mission_id}")
        hold: dict[str, int] = {}
        now = l3.now_iso()
        c.execute("SAVEPOINT f13_hold")
        failed: str | None = None
        for res, amount in want.items():
            has_row = c.execute("SELECT 1 FROM budgets WHERE mission_id=? AND resource=?",
                                (mission_id, res)).fetchone()
            if not has_row and res == "brain_calls":
                continue  # no cap was set on the plan's brain: nothing to hold
            n = c.execute("UPDATE budgets SET reserved = reserved + :a, updated_at = :now WHERE mission_id = :m "
                          "AND resource = :r AND spent + reserved + :a <= cap + :eps",
                          {"a": amount, "now": now, "m": mission_id, "r": res, "eps": EPS}).rowcount
            if n != 1:
                failed = res
                break
            cur = c.execute("INSERT INTO budget_reservations(mission_id, resource, step_id, amount, state, created_at)"
                            " VALUES (?,?,?,?, 'held', ?)", (mission_id, res, step_id, amount, now))
            hold[res] = cur.lastrowid
        if failed is not None:
            c.execute("ROLLBACK TO f13_hold")
            c.execute("RELEASE f13_hold")
            _emit(c, mission_id, failed, "refused", want[failed], step_id, None)
            row = c.execute("SELECT cap, reserved, spent FROM budgets WHERE mission_id=? AND resource=?",
                            (mission_id, failed)).fetchone()
            detail = (f"spent {row['spent']:g} + reserved {row['reserved']:g} + needed {want[failed]:g} "
                      f"is above the cap {row['cap']:g}") if row else "no cap was set"
            refusal.append(BudgetExceeded(failed, f"the {failed} cap would be exceeded: {detail}"))
            return {}
        c.execute("RELEASE f13_hold")
        for res, rid in hold.items():
            _emit(c, mission_id, res, "reserve", want[res], step_id, rid)
        return hold

    hold = _transaction(conn, work)
    if refusal:
        raise refusal[0]
    return hold


def _load(c: sqlite3.Connection, hold: dict[str, int]) -> list[sqlite3.Row]:
    rows = []
    for res, rid in hold.items():
        row = c.execute("SELECT id, mission_id, resource, step_id, amount, state FROM budget_reservations WHERE id=?",
                        (rid,)).fetchone()
        if row is None or row["resource"] != res:
            raise KeyError(f"unknown reservation {rid} for {res}")
        rows.append(row)
    return rows


def _close(c: sqlite3.Connection, row: sqlite3.Row, state: str, actual: float) -> None:
    now = l3.now_iso()
    before = c.execute("SELECT cap, reserved, spent FROM budgets WHERE mission_id=? AND resource=?",
                       (row["mission_id"], row["resource"])).fetchone()
    n = c.execute("UPDATE budget_reservations SET state=?, actual=?, settled_at=? WHERE id=? AND state='held'",
                  (state, actual if state == "settled" else None, now, row["id"])).rowcount
    if n != 1:
        raise ValueError(f"reservation {row['id']} is not held")
    c.execute("UPDATE budgets SET reserved = MAX(0, reserved - :a), spent = spent + :s, updated_at = :now "
              "WHERE mission_id = :m AND resource = :r",
              {"a": row["amount"], "s": actual if state == "settled" else 0.0, "now": now,
               "m": row["mission_id"], "r": row["resource"]})
    _emit(c, row["mission_id"], row["resource"], "settle" if state == "settled" else "release",
          actual if state == "settled" else row["amount"], row["step_id"], row["id"])
    if state == "settled" and before and before["spent"] < before["cap"] - EPS:
        after = c.execute("SELECT spent, cap FROM budgets WHERE mission_id=? AND resource=?",
                          (row["mission_id"], row["resource"])).fetchone()
        if after["spent"] >= after["cap"] - EPS:
            _emit(c, row["mission_id"], row["resource"], "exhausted", 0.0, row["step_id"], None)


def settle(hold: dict[str, int], *, tokens: int = 0, usd: float = 0.0, seconds: float = 0.0,
           attempts: int | None = None, brain_calls: int = 0, conn: sqlite3.Connection | None = None) -> None:
    """Charge the actual amounts of a hold and free the rest. `attempts=None` charges what was reserved.
    Raises ValueError, changing nothing, when a reservation of the hold is no longer held."""
    actual = {"tokens": tokens, "usd": usd, "seconds": seconds, "brain_calls": brain_calls}
    if attempts is not None:
        actual["attempts"] = attempts
    for res, v in actual.items():
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
            raise ValueError(f"{res} must be a finite number, not negative")

    def work(c: sqlite3.Connection) -> None:
        rows = _load(c, hold)
        if any(r["state"] != "held" for r in rows):
            raise ValueError("a reservation of this hold is already settled or released")
        for r in rows:
            amount = r["amount"] if r["resource"] == "attempts" and attempts is None else actual.get(r["resource"], 0)
            _close(c, r, "settled", float(amount))

    _transaction(conn, work)


def charge(mission_id: str, resource: str, amount: float, *, step_id: int | None = None,
           conn: sqlite3.Connection | None = None) -> None:
    """Spend something that was never reserved (time that really passed, usage past the estimate). It is recorded
    honestly even when it passes the cap; the next reservation is then refused. No budgets row means no cap: nothing."""
    if not math.isfinite(amount) or amount <= 0:
        return

    def work(c: sqlite3.Connection) -> None:
        n = c.execute("UPDATE budgets SET spent = spent + ?, updated_at = ? WHERE mission_id = ? AND resource = ?",
                      (amount, l3.now_iso(), mission_id, resource)).rowcount
        if n == 1:
            _emit(c, mission_id, resource, "settle", amount, step_id, None)

    _transaction(conn, work)


def release(hold: dict[str, int], *, conn: sqlite3.Connection | None = None) -> None:
    """Give a whole hold back without charging anything. Reservations already closed are left alone."""
    def work(c: sqlite3.Connection) -> None:
        for r in _load(c, hold):
            if r["state"] == "held":
                _close(c, r, "released", 0.0)

    _transaction(conn, work)


def release_stale(conn: sqlite3.Connection) -> int:
    """At runner start-up, close the holds of a runner that is gone: those whose step lease has expired (the same rule
    as F12's recovery), and those whose step is no longer in flight. A step that was in `intent` or `unknown` may
    have acted, so its attempt is charged in full; any other hold is released. A live runner's holds (its step's
    lease still runs) are never touched, whatever TANISHI_HOME says. Holds made without a step are left alone."""
    def work(c: sqlite3.Connection) -> int:
        now = l3.wall_ms()
        rows = c.execute(
            "SELECT r.id, r.mission_id, r.resource, r.step_id, r.amount, r.state, s.state AS step_state "
            "FROM budget_reservations r JOIN mission_steps s ON s.id = r.step_id WHERE r.state='held' "
            "AND (s.state NOT IN ('claimed', 'intent', 'unknown') OR s.lease_until_ms <= ?) ORDER BY r.id", (now,)
        ).fetchall()
        for r in rows:
            if r["step_state"] in ("intent", "unknown"):
                _close(c, r, "settled", r["amount"])
            else:
                _close(c, r, "released", 0.0)
        return len(rows)

    return _transaction(conn, work)


def refuse_if_over(conn: sqlite3.Connection, mission_id: str, step_id: int | None = None) -> None:
    """Raise BudgetExceeded when a resource is already spent past its cap, even for a step that reserves none of it
    (a zero estimate does not make a step free once the cap is gone). Writes the `refused` event."""
    hit: list[BudgetExceeded] = []

    def work(c: sqlite3.Connection) -> None:
        row = c.execute("SELECT resource, cap, spent, reserved FROM budgets WHERE mission_id=? AND "
                        "spent + reserved > cap + ? ORDER BY resource LIMIT 1", (mission_id, EPS)).fetchone()
        if row is not None:
            _emit(c, mission_id, row["resource"], "refused", 0.0, step_id, None)
            hit.append(BudgetExceeded(row["resource"], f"the {row['resource']} cap is already used up: spent "
                                      f"{row['spent']:g} + reserved {row['reserved']:g} is above the cap {row['cap']:g}"))

    _transaction(conn, work)
    if hit:
        raise hit[0]
