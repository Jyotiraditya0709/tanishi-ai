"""Writing capability contracts and calls to the Core State (tables `capability_contracts`, `capability_calls`)."""
from __future__ import annotations

import dataclasses
import logging
import sqlite3
import threading
from collections.abc import Iterable

from tanishi.core_state import db, l3

logger = logging.getLogger(__name__)

_migrated: set[str] = set()
_lock = threading.Lock()


def connect() -> sqlite3.Connection:
    """A connection to the Core State, migrated the first time this process opens that file."""
    path = db.resolve_path()
    conn = db.open_db()
    with _lock:
        needs = path not in _migrated
    if needs:
        try:
            db.migrate(conn)
        except BaseException:
            conn.close()
            raise
        with _lock:
            _migrated.add(path)
    return conn


def _same(a: l3.CapabilityContract, b: l3.CapabilityContract) -> bool:
    skip = {"version", "updated_at"}
    ra, rb = a.to_row(), b.to_row()
    return all(ra[k] == rb[k] for k in ra if k not in skip)


def persist_contracts(contracts: Iterable[l3.CapabilityContract]) -> list[l3.CapabilityContract]:
    """Write each contract as a new version unless its latest row already says the same. Returns the contracts as
    stored (with the version that is now the latest)."""
    out: list[l3.CapabilityContract] = []
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for c in contracts:
                row = conn.execute("SELECT MAX(version) FROM capability_contracts WHERE name = ?",
                                   (c.name,)).fetchone()
                latest_v = row[0] if row else None
                if latest_v is None:
                    stored = dataclasses.replace(c, updated_at=l3.now_iso())
                    l3.insert(conn, stored)
                else:
                    latest = l3.get(conn, l3.CapabilityContract, c.name, latest_v)
                    if latest is not None and _same(latest, c):
                        stored = latest
                    else:
                        stored = dataclasses.replace(c, version=latest_v + 1, updated_at=l3.now_iso())
                        l3.insert(conn, stored)
                out.append(stored)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    return out


def set_adapter(name: str, version: int, adapter: str) -> str:
    """Change the adapter named in the contract row (in place: a swap is not a new contract version)."""
    at = l3.now_iso()
    conn = connect()
    try:
        conn.execute("UPDATE capability_contracts SET adapter = ?, updated_at = ? WHERE name = ? AND version = ?",
                     (adapter, at, name, version))
        conn.commit()
    finally:
        conn.close()
    return at


def record_call(result: l3.CallResult) -> None:
    """Insert one capability_calls row."""
    conn = connect()
    try:
        l3.insert(conn, result)
        conn.commit()
    finally:
        conn.close()


def set_event_id(call_id: str, event_id: int) -> None:
    conn = connect()
    try:
        conn.execute("UPDATE capability_calls SET event_id = ? WHERE id = ?", (event_id, call_id))
        conn.commit()
    finally:
        conn.close()
