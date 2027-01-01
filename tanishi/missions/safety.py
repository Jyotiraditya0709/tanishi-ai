"""Refuse to run missions on a SQLite that can corrupt a WAL database (F12).

SQLite 3.7.0 to 3.51.2 can corrupt a WAL database when two connections write or checkpoint at the same
instant. It is fixed in 3.51.3 and backported to exactly 3.44.6 and 3.50.7. The check belongs in the runner's
startup, never at import, because CI's SQLite is probably old too and importing must keep working.
There is no switch to skip it.
"""
from __future__ import annotations

import sqlite3

MIN_FIXED = (3, 51, 3)
BACKPORTED = frozenset({(3, 44, 6), (3, 50, 7)})


class UnsafeSQLite(RuntimeError):
    """This Python's SQLite can corrupt a WAL database. The message's last line names SQLite and its version."""


def sqlite_is_fixed(version: tuple[int, ...]) -> bool:
    v = tuple(int(x) for x in version[:3])
    return v >= MIN_FIXED or v in BACKPORTED


def sqlite_version() -> str:
    """The version the stdlib `sqlite3` module reports now (read at call time, so it can be faked)."""
    return str(sqlite3.sqlite_version)


def _version_tuple() -> tuple[int, ...]:
    info = getattr(sqlite3, "sqlite_version_info", None)
    if info:
        return tuple(int(x) for x in info[:3])
    return tuple(int(x) for x in sqlite_version().split(".")[:3])


def require_safe_sqlite() -> str:
    """Return the SQLite version when it is safe, else raise UnsafeSQLite."""
    version = _version_tuple()
    if sqlite_is_fixed(version):
        return sqlite_version()
    raise UnsafeSQLite(
        "refusing to run missions: this SQLite can corrupt a WAL database (fixed in 3.51.3, 3.50.7 and 3.44.6).\n"
        f"SQLite {sqlite_version()} is not safe"
    )
