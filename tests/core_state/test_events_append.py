"""events.append(conn, ...): an event inside the caller's own transaction (decision D36)."""
import sqlite3

import pytest

from tanishi.core_state import db, events


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    c = db.open_db()
    db.migrate(c)
    c.isolation_level = None
    yield c
    c.close()


def test_commits_with_the_callers_row_and_chains(conn):
    conn.execute("BEGIN IMMEDIATE")
    a = events.append(conn, "t_a", {"n": 1}, "test", "s1")
    b = events.append(conn, "t_b", {"n": 2}, "test", None)
    conn.execute("COMMIT")
    assert b == a + 1
    assert events.verify_chain(conn) == (True, None)
    emitted = events.emit("t_c", {"n": 3}, actor="test")  # emit() continues the same chain
    assert emitted == b + 1
    assert events.verify_chain(conn) == (True, None)


def test_rollback_removes_the_event_and_the_chain_stays_intact(conn):
    conn.execute("BEGIN IMMEDIATE")
    events.append(conn, "t_gone", {"n": 1}, "test", None)
    conn.execute("ROLLBACK")
    assert conn.execute("SELECT count(*) FROM events WHERE kind='t_gone'").fetchone()[0] == 0
    conn.execute("BEGIN IMMEDIATE")
    events.append(conn, "t_kept", {"n": 1}, "test", None)
    conn.execute("COMMIT")
    assert events.verify_chain(conn) == (True, None)


def test_redacts_like_emit(conn):
    conn.execute("BEGIN IMMEDIATE")
    i = events.append(conn, "t_secret", {"api_key": "abc", "note": "sk-ant-" + "a" * 30}, "test", None)
    conn.execute("COMMIT")
    text = conn.execute("SELECT payload FROM events WHERE id=?", (i,)).fetchone()[0]
    assert "abc" not in text and "sk-ant-a" not in text and "[REDACTED" in text


def test_listeners_fire_after_commit_not_before(conn):
    seen = []
    def listener(i, k, p):
        seen.append((i, k))

    events.add_listener(listener)
    try:
        conn.execute("BEGIN IMMEDIATE")
        i = events.append(conn, "t_l", {}, "test", None)
        assert events.flush(conn) == 0 and seen == []
        conn.execute("COMMIT")
        assert events.flush(conn) == 1
        assert seen[-1] == (i, "t_l")
        conn.execute("BEGIN IMMEDIATE")
        events.append(conn, "t_l2", {}, "test", None)
        conn.execute("ROLLBACK")
        assert events.flush(conn) == 0
        assert ("t_l2" not in [k for _, k in seen])
    finally:
        events.remove_listener(listener)  # only ours: clearing the list also removed the trace listener for later tests


def test_needs_an_open_transaction_and_a_plain_payload(conn):
    with pytest.raises(ValueError):
        events.append(conn, "t", {}, "test", None)
    conn.execute("BEGIN IMMEDIATE")
    with pytest.raises(ValueError):
        events.append(conn, "t", {"x": float("nan")}, "test", None)
    with pytest.raises(TypeError):
        events.append(conn, "", {}, "test", None)
    conn.execute("ROLLBACK")
    assert isinstance(conn, sqlite3.Connection)
