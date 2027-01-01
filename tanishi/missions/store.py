"""The runner's connection and transaction helpers (F12).

Every connection a mission writer opens gets journal_mode=WAL, synchronous=FULL, fullfsync=ON and
checkpoint_fullfsync=ON before its first write, and is read back. Transactions are explicit
(`isolation_level=None`): BEGIN IMMEDIATE takes the one write lock now, so nothing reads stale state and then fails.
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
from collections.abc import Iterator
from typing import Any

from tanishi.core_state import db, events

ACTOR = "l3.f12"


def connect(path: str | None = None, *, migrate: bool = True) -> sqlite3.Connection:
    """Open the Core State for a writer: durable, WAL, foreign keys, explicit transactions, Row results."""
    db.set_durable(True)
    conn = db.open_db(path)  # applies the durability pragmas before anything is written
    try:
        if migrate:
            db.migrate(conn)
        conn.isolation_level = None
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        got = (conn.execute("PRAGMA journal_mode").fetchone()[0].lower(),
               conn.execute("PRAGMA synchronous").fetchone()[0], conn.execute("PRAGMA fullfsync").fetchone()[0])
        if path != ":memory:" and (got[0] != "wal" or got[1] < 2 or got[2] != 1):
            raise RuntimeError(f"durability settings not applied: {got}")
    except BaseException:
        conn.close()
        raise
    return conn


@contextlib.contextmanager
def tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE ... COMMIT. Listeners of events appended inside fire after the commit."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    events.flush(conn)


def event(conn: sqlite3.Connection, kind: str, payload: dict[str, Any], mission_id: str | None = None) -> int:
    """Append an F12 event inside the open transaction of `conn`."""
    return events.append(conn, kind, payload, ACTOR, mission_id)


def dumps(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
