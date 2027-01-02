"""F14 rule 3: fast tests of tanishi.capabilities.store against a temporary Core State."""
import dataclasses
import sqlite3

import pytest

from tanishi.capabilities import store
from tanishi.core_state import db, events, l3


def _c(name="r3_store", **kw):
    base = {
        "name": name, "version": 1, "tool_name": name, "adapter": "fake", "description": "d",
        "args_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        "timeout_s": 2, "permission": l3.Permission.ALONE, "cost": l3.CostEstimate(), "retry": l3.RetryPolicy(),
        "idempotency": l3.Idempotency.PURE, "has_lookup": False, "verify": "v",
        "migrated": l3.MigrationStatus.CONTRACT, "updated_at": "2000-01-01T00:00:00.000000+00:00",
        "personal": False}
    base.update(kw)
    return l3.CapabilityContract(**base)


def _rows(sql, *a):
    c = sqlite3.connect(db.resolve_path())
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


def test_connect_migrates_once_per_file(monkeypatch):
    seen = []
    real = db.migrate
    monkeypatch.setattr(db, "migrate", lambda conn: (seen.append(1), real(conn))[1])
    monkeypatch.setattr(store, "_migrated", set())
    a = store.connect()
    b = store.connect()
    try:
        assert len(seen) == 1 and db.resolve_path() in store._migrated
        assert a.execute("SELECT COUNT(*) FROM capability_contracts").fetchone() == (0,)
    finally:
        a.close()
        b.close()


@pytest.mark.parametrize("exc", [RuntimeError, KeyboardInterrupt])
def test_failed_migration_closes_the_connection_and_is_not_remembered(monkeypatch, exc):
    closed = []

    class Conn:
        def close(self):
            closed.append(1)

    monkeypatch.setattr(db, "open_db", lambda: Conn())
    monkeypatch.setattr(db, "migrate", lambda conn: (_ for _ in ()).throw(exc("boom")))
    monkeypatch.setattr(store, "_migrated", set())
    with pytest.raises(exc):
        store.connect()
    assert closed == [1] and not store._migrated


def test_same_ignores_version_and_time_only():
    a = _c()
    assert store._same(a, dataclasses.replace(a, version=9, updated_at="2030-01-01T00:00:00.000000+00:00"))
    assert not store._same(a, dataclasses.replace(a, adapter="other"))
    assert not store._same(a, dataclasses.replace(a, description="e"))
    assert not store._same(a, dataclasses.replace(a, timeout_s=3))


def test_persist_writes_versions_only_when_something_changed():
    (first,) = store.persist_contracts([_c()])
    assert first.version == 1 and first.updated_at != "2000-01-01T00:00:00.000000+00:00"
    (again,) = store.persist_contracts([_c(updated_at="2001-01-01T00:00:00.000000+00:00")])
    assert again.version == 1 and again.updated_at == first.updated_at
    assert _rows("SELECT version FROM capability_contracts WHERE name='r3_store'") == [(1,)]
    (second,) = store.persist_contracts([_c(description="changed")])
    assert second.version == 2 and second.description == "changed"
    (third,) = store.persist_contracts([_c(description="changed again")])
    assert third.version == 3
    (same3,) = store.persist_contracts([_c(description="changed again", version=1)])
    assert same3.version == 3
    assert _rows("SELECT version, description FROM capability_contracts WHERE name='r3_store' ORDER BY version") == [
        (1, "d"), (2, "changed"), (3, "changed again")]


def test_persist_many_keeps_order_and_is_all_or_nothing():
    out = store.persist_contracts([_c("r3_a"), _c("r3_b")])
    assert [c.name for c in out] == ["r3_a", "r3_b"]

    class Bad:
        pass

    bad = _c("r3_bad", args_schema={"type": "object", "x": Bad()})
    with pytest.raises(TypeError):
        store.persist_contracts([_c("r3_never"), bad])
    assert _rows("SELECT name FROM capability_contracts WHERE name IN ('r3_never', 'r3_bad')") == []
    # the failed batch left no open transaction behind
    assert store.persist_contracts([_c("r3_after")])[0].version == 1


def test_persist_rolls_back_on_interrupt(monkeypatch):
    real = l3.insert

    def insert(conn, rec):
        real(conn, rec)
        raise KeyboardInterrupt

    monkeypatch.setattr(l3, "insert", insert)
    with pytest.raises(KeyboardInterrupt):
        store.persist_contracts([_c("r3_int")])
    monkeypatch.setattr(l3, "insert", real)
    assert _rows("SELECT name FROM capability_contracts WHERE name='r3_int'") == []


def test_set_adapter_changes_one_version_in_place():
    store.persist_contracts([_c("r3_sw")])
    store.persist_contracts([_c("r3_sw", description="v2")])
    at = store.set_adapter("r3_sw", 2, "alt")
    rows = _rows("SELECT version, adapter, updated_at FROM capability_contracts WHERE name='r3_sw' ORDER BY version")
    assert rows[0][1] == "fake" and rows[1][1] == "alt" and rows[1][2] == at
    assert at > "2020"
    assert store.set_adapter("r3_sw", 7, "none") > "2020"  # no such version: nothing changes
    assert _rows("SELECT COUNT(*) FROM capability_contracts WHERE adapter='none'") == [(0,)]


def test_record_call_and_event_id():
    c = db.open_db()
    db.migrate(c)
    now = l3.now_iso()
    r = l3.CallResult(id="a" * 32, capability="x", status=l3.CallStatus.OK, warden=l3.WardenDecision.OFF,
                      cost=l3.CostActual(), duration_ms=1.5, started_at=now, finished_at=now, output="o")
    r2 = dataclasses.replace(r, id="b" * 32)
    store.record_call(r)
    store.record_call(r2)
    eid = events.emit("capability_call", {"id": "a"}, actor="t")
    store.set_event_id("a" * 32, eid)
    assert _rows("SELECT id, event_id, output, duration_ms FROM capability_calls ORDER BY id") == [
        ("a" * 32, eid, '"o"', 1.5), ("b" * 32, None, '"o"', 1.5)]
    c.close()
