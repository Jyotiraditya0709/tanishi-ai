"""F12 rule-3 strengthening: fast, direct tests of the small F12 modules.

Names: tanishi.missions.safety, tanishi.missions.store, tanishi.missions.create, tanishi.core_state.db,
tanishi.core_state.events, tanishi.capabilities, tanishi.capabilities.core, tanishi.missions.

No process, no sleep: a temp Core State file, a connection that lies about its PRAGMAs, and plain calls.
"""
# ruff: noqa: UP045, F811  (the annotations under test are written Optional[...] here to compare with the source)
import importlib
import importlib.util
import inspect
import json
import math
import sqlite3
import typing

import pytest
from f12_rule3_kit import Pragmas, fresh, resolve_all  # noqa: F401

from tanishi.core_state import db, events, l3

safety = importlib.import_module("tanishi.missions.safety")
store = importlib.import_module("tanishi.missions.store")
create = importlib.import_module("tanishi.missions.create")
caps_core = importlib.import_module("tanishi.capabilities.core")
missions_pkg = importlib.import_module("tanishi.missions")
_create, _store, _events, _caps_core, _db = create, store, events, caps_core, db


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    monkeypatch.setattr(db, "_durable", db._durable)  # connect() turns it on: put it back after
    events._pending_notify.clear()


def _rows(sql, *a):
    c = sqlite3.connect(db.resolve_path())
    c.row_factory = sqlite3.Row
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


# ================================================================ annotations and signatures


@pytest.mark.parametrize("module", [safety, store, create, db, events, caps_core, missions_pkg])
def test_every_annotation_in_the_module_resolves(module, fresh):
    hints = resolve_all(fresh(module))
    assert hints["<module>"] is not None


def test_a_few_annotations_are_the_unions_written(fresh):
    create, store, events, caps_core = (fresh(m) for m in (_create, _store, _events, _caps_core))
    assert typing.get_type_hints(create.create_mission)["conn"] == typing.Optional[sqlite3.Connection]
    assert typing.get_type_hints(create.create_mission)["deadline_at"] == typing.Optional[str]
    assert typing.get_type_hints(create.create_mission)["done_check"] == typing.Optional[l3.DoneCheck]
    assert typing.get_type_hints(create.create_mission)["proposal_id"] == typing.Optional[str]
    assert typing.get_type_hints(create.create_mission)["caps"] == typing.Optional[dict[str, typing.Any]]
    assert typing.get_type_hints(store.connect)["path"] == typing.Optional[str]
    assert typing.get_type_hints(store.event)["mission_id"] == typing.Optional[str]
    assert typing.get_type_hints(events.emit)["session_id"] == typing.Optional[str]
    assert typing.get_type_hints(events.append)["session_id"] == typing.Optional[str]
    hook = typing.get_type_hints(caps_core)["_before_verify"]
    assert type(None) in typing.get_args(typing.get_args(hook)[0])


def test_keyword_only_markers_and_defaults_are_kept(fresh):
    create, store, db = (fresh(m) for m in (_create, _store, _db))
    p = inspect.signature(create.create_mission).parameters
    assert [n for n, v in p.items() if v.kind is inspect.Parameter.KEYWORD_ONLY] == [
        "caps", "origin", "owner", "done_check", "proposal_id", "deadline_at", "conn"]
    assert [p[n].kind for n in ("objective", "steps")] == [inspect.Parameter.POSITIONAL_OR_KEYWORD] * 2
    assert (p["origin"].default, p["owner"].default, p["caps"].default) == ("test", "user", None)
    c = inspect.signature(store.connect).parameters
    assert c["path"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    assert c["migrate"].kind is inspect.Parameter.KEYWORD_ONLY and c["migrate"].default is True
    assert inspect.signature(db.set_durable).parameters["on"].default is True


# ================================================================ safety


@pytest.mark.parametrize("version,fixed", [
    ((3, 51, 3), True), ((3, 51, 4), True), ((3, 52, 0), True), ((4, 0, 0), True), ((3, 99, 0), True),
    ((3, 51, 2), False), ((3, 51, 0), False), ((3, 51, 1), False), ((3, 50, 6), False), ((3, 50, 8), False),
    ((3, 50, 7), True), ((3, 44, 6), True), ((3, 44, 5), False), ((3, 44, 7), False), ((3, 45, 0), False),
    ((3, 49, 9), False), ((3, 43, 6), False), ((3, 40, 7), False), ((2, 99, 99), False), ((3, 0, 0), False),
    ((3, 7, 0), False), ((3, 45, 3), False), ((3, 50, 0), False),
    ((3, 44, 6, 1), True), ((3, 50, 7, 9), True), ((3, 51, 3, 0), True), ((3, 51, 2, 9), False),
    ((3, 44, 5, 6), False)])
def test_which_sqlite_is_fixed(version, fixed):
    assert safety.sqlite_is_fixed(version) is fixed


def test_the_constants_are_exactly_the_published_ones(fresh):
    copy = fresh(safety)
    assert copy.MIN_FIXED == (3, 51, 3)
    assert copy.BACKPORTED == frozenset({(3, 44, 6), (3, 50, 7)})
    assert copy.sqlite_is_fixed((3, 51, 3)) and not copy.sqlite_is_fixed((3, 51, 2)) and copy.sqlite_is_fixed((3, 50, 7))


def test_version_tuple_uses_the_first_three_of_the_module_info(monkeypatch):
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 44, 6, 9))
    monkeypatch.setattr(sqlite3, "sqlite_version", "1.2.3")
    assert safety._version_tuple() == (3, 44, 6)


def test_version_tuple_falls_back_to_the_version_string(monkeypatch):
    monkeypatch.setattr(sqlite3, "sqlite_version_info", ())
    monkeypatch.setattr(sqlite3, "sqlite_version", "3.50.7.2")
    assert safety._version_tuple() == (3, 50, 7)
    monkeypatch.setattr(sqlite3, "sqlite_version_info", None)
    assert safety._version_tuple() == (3, 50, 7)


def test_sqlite_version_reads_the_module_now(monkeypatch):
    monkeypatch.setattr(sqlite3, "sqlite_version", "9.8.7")
    assert safety.sqlite_version() == "9.8.7"


def test_require_safe_returns_the_version_or_refuses(monkeypatch):
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 51, 3))
    monkeypatch.setattr(sqlite3, "sqlite_version", "3.51.3")
    assert safety.require_safe_sqlite() == "3.51.3"
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 51, 2))
    monkeypatch.setattr(sqlite3, "sqlite_version", "3.51.2")
    with pytest.raises(safety.UnsafeSQLite) as err:
        safety.require_safe_sqlite()
    lines = str(err.value).splitlines()
    assert lines[-1] == "SQLite 3.51.2 is not safe"
    assert "3.51.3" in lines[0] and "3.50.7" in lines[0] and "3.44.6" in lines[0]
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 50, 7))
    monkeypatch.setattr(sqlite3, "sqlite_version", "3.50.7")
    assert safety.require_safe_sqlite() == "3.50.7"


# ================================================================ store


def _proxied_open(monkeypatch, tmp_path, **answers):
    made = []

    def fake_open(path=None):
        p = Pragmas(sqlite3.connect(str(tmp_path / "p.db")), answers)
        made.append(p)
        return p

    monkeypatch.setattr(store.db, "open_db", fake_open)
    return made


@pytest.mark.parametrize("answers,ok", [
    ({"journal_mode": "wal", "synchronous": 2, "fullfsync": 1}, True),
    ({"journal_mode": "WAL", "synchronous": 2, "fullfsync": 1}, True),
    ({"journal_mode": "wal", "synchronous": 3, "fullfsync": 1}, True),
    ({"journal_mode": "delete", "synchronous": 2, "fullfsync": 1}, False),
    ({"journal_mode": "memory", "synchronous": 2, "fullfsync": 1}, False),
    ({"journal_mode": "wal", "synchronous": 1, "fullfsync": 1}, False),
    ({"journal_mode": "wal", "synchronous": 0, "fullfsync": 1}, False),
    ({"journal_mode": "wal", "synchronous": 2, "fullfsync": 0}, False),
    ({"journal_mode": "wal", "synchronous": 2, "fullfsync": 2}, False),
    ({"journal_mode": "delete", "synchronous": 0, "fullfsync": 0}, False)])
def test_connect_reads_the_durability_settings_back(monkeypatch, tmp_path, answers, ok):
    made = _proxied_open(monkeypatch, tmp_path, **answers)
    if ok:
        conn = store.connect(str(tmp_path / "x.db"), migrate=False)
        assert conn is made[0] and not made[0].closed
        conn.close()
    else:
        with pytest.raises(RuntimeError, match="durability settings not applied"):
            store.connect(str(tmp_path / "x.db"), migrate=False)
        assert made[0].closed  # a refused connection is closed, not leaked


@pytest.mark.parametrize("answers", [
    {"journal_mode": "memory", "synchronous": 0, "fullfsync": 0},
    {"journal_mode": "delete", "synchronous": 2, "fullfsync": 1},
    {"journal_mode": "wal", "synchronous": 0, "fullfsync": 0}])
def test_connect_skips_the_check_for_an_in_memory_database(monkeypatch, tmp_path, answers):
    _proxied_open(monkeypatch, tmp_path, **answers)
    store.connect(":memory:", migrate=False).close()


def test_connect_closes_the_connection_on_any_failure_including_interrupts(monkeypatch, tmp_path):
    made = _proxied_open(monkeypatch, tmp_path, journal_mode="wal", synchronous=2, fullfsync=1)

    def boom(conn):
        raise KeyboardInterrupt

    monkeypatch.setattr(store.db, "migrate", boom)
    with pytest.raises(KeyboardInterrupt):
        store.connect(str(tmp_path / "x.db"))
    assert made[0].closed


def test_connect_really_sets_everything_on_a_real_file(tmp_path):
    conn = store.connect(str(tmp_path / "real.db"))
    try:
        assert conn.isolation_level is None and conn.row_factory is sqlite3.Row
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] >= 2
        assert conn.execute("PRAGMA fullfsync").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 10000
        assert conn.execute("SELECT count(*) FROM sqlite_master WHERE name='events'").fetchone()[0] == 1
        assert db._durable is True
    finally:
        conn.close()


def test_connect_without_migrate_leaves_the_schema_alone(tmp_path):
    conn = store.connect(str(tmp_path / "bare.db"), migrate=False)
    try:
        assert conn.execute("SELECT count(*) FROM sqlite_master WHERE name='events'").fetchone()[0] == 0
    finally:
        conn.close()


def test_connect_in_memory_and_default_path(tmp_path):
    mem = store.connect(":memory:")
    try:
        assert mem.execute("SELECT 1").fetchone()[0] == 1
    finally:
        mem.close()
    default = store.connect()
    try:
        assert rows_of(default, "PRAGMA database_list")[0][2].endswith("cs.db")
    finally:
        default.close()


def rows_of(conn, sql):
    return conn.execute(sql).fetchall()


def test_tx_commits_and_rolls_back(tmp_path):
    conn = store.connect(str(tmp_path / "tx.db"))
    try:
        conn.execute("CREATE TABLE t(x)")
        with store.tx(conn):
            assert conn.in_transaction
            conn.execute("INSERT INTO t VALUES (1)")
        assert not conn.in_transaction
        with pytest.raises(ValueError), store.tx(conn):
            conn.execute("INSERT INTO t VALUES (2)")
            raise ValueError("no")
        assert not conn.in_transaction
        assert [r[0] for r in conn.execute("SELECT x FROM t")] == [1]
        # the body rolled back itself: that error comes out, not "no transaction is active"
        with pytest.raises(KeyError), store.tx(conn):
            conn.execute("ROLLBACK")
            raise KeyError("x")
        with pytest.raises(KeyboardInterrupt), store.tx(conn):
            conn.execute("INSERT INTO t VALUES (3)")
            raise KeyboardInterrupt
        assert not conn.in_transaction
        assert [r[0] for r in conn.execute("SELECT x FROM t")] == [1]
    finally:
        conn.close()


def test_tx_begins_immediate_and_fires_listeners_after_the_commit(tmp_path):
    conn = store.connect(str(tmp_path / "tx2.db"))
    seen = []

    def listener(i, kind, payload):
        seen.append((kind, conn.in_transaction))

    events.add_listener(listener)
    try:
        with store.tx(conn):
            store.event(conn, "r3_a", {"n": 1}, "m1")
            assert seen == []
        assert seen == [("r3_a", False)]
        row = conn.execute("SELECT actor, session_id, kind FROM events WHERE kind='r3_a'").fetchone()
        assert tuple(row) == (store.ACTOR, "m1", "r3_a")
        assert store.ACTOR == "l3.f12"
        other = store.connect(str(tmp_path / "tx2.db"))
        try:
            conn.execute("BEGIN IMMEDIATE")
            with pytest.raises(sqlite3.OperationalError):
                other.execute("PRAGMA busy_timeout=1")
                other.execute("BEGIN IMMEDIATE")  # the write lock is taken at BEGIN
            conn.execute("ROLLBACK")
        finally:
            other.close()
    finally:
        events.remove_listener(listener)
        conn.close()


def test_dumps_is_canonical_and_strict():
    assert store.dumps({"b": 1, "a": "é", "c": [1, 2]}) == '{"a":"é","b":1,"c":[1,2]}'
    for bad in (math.nan, math.inf, {"x": -math.inf}):
        with pytest.raises(ValueError):
            store.dumps(bad)


# ================================================================ db


def test_set_durable_default_true_and_coerces():
    db.set_durable(False)
    assert db._durable is False
    db.set_durable()
    assert db._durable is True
    db.set_durable(0)
    assert db._durable is False
    db.set_durable(1)
    assert db._durable is True


def test_durable_starts_off_in_a_fresh_copy_of_the_module(fresh):
    copy = fresh(db)
    if copy is not db:  # the imported module's flag is whatever earlier tests left; a new copy starts clean
        assert copy._durable is False
    assert copy.DURABLE_PRAGMAS == ("synchronous=FULL", "fullfsync=ON", "checkpoint_fullfsync=ON")


def test_apply_durable_sets_and_reads_back(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "d.db"))
    try:
        conn.execute("PRAGMA synchronous=OFF")
        db.apply_durable(conn)
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2
        assert conn.execute("PRAGMA fullfsync").fetchone()[0] == 1
        assert conn.execute("PRAGMA checkpoint_fullfsync").fetchone()[0] == 1
    finally:
        conn.close()


@pytest.mark.parametrize("sync,full,ok", [(2, 1, True), (3, 1, True), (1, 1, False), (0, 1, False),
                                          (2, 0, False), (2, 2, False), (0, 0, False), (1, 0, False)])
def test_apply_durable_refuses_when_it_did_not_take(sync, full, ok):
    conn = Pragmas(sqlite3.connect(":memory:"), {"synchronous": sync, "fullfsync": full})
    if ok:
        db.apply_durable(conn)
    else:
        with pytest.raises(sqlite3.OperationalError, match=rf"synchronous={sync}, fullfsync={full}"):
            db.apply_durable(conn)


def test_open_db_applies_the_pragmas_only_when_durable(tmp_path):
    db.set_durable(True)
    c = db.open_db(str(tmp_path / "on.db"))
    try:
        assert c.execute("PRAGMA fullfsync").fetchone()[0] == 1
    finally:
        c.close()
    db.set_durable(False)
    c = db.open_db(str(tmp_path / "off.db"))
    try:
        assert c.execute("PRAGMA fullfsync").fetchone()[0] == 0
    finally:
        c.close()


# ================================================================ events.append / flush


@pytest.fixture
def conn(tmp_path):
    c = db.open_db()
    db.migrate(c)
    c.isolation_level = None
    c.row_factory = sqlite3.Row
    yield c
    c.close()


def _begin(c):
    c.execute("BEGIN IMMEDIATE")


def test_append_checks_its_header_and_writes_nothing(conn):
    _begin(conn)
    for args, exc in [(("", {}, "a"), TypeError), ((5, {}, "a"), TypeError), (("k", {}, 5), TypeError),
                      (("k", {}, None), TypeError), (("k", {}, "a", 7), TypeError)]:
        with pytest.raises(exc):
            events.append(conn, *args)
    assert events.append(conn, "k", {}, "a", None) == 1  # a str actor and no session are fine
    assert events.append(conn, "k", {}, "", "s") == 2  # an empty actor and a str session too
    conn.execute("COMMIT")
    with pytest.raises(ValueError, match="BEGIN IMMEDIATE"):
        events.append(conn, "k", {}, "a")
    assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == 2


def test_append_ids_chain_and_session(conn):
    _begin(conn)
    a = events.append(conn, "r3_a", {"n": 1}, "act", "sess")
    b = events.append(conn, "r3_b", {"n": 2}, "act")
    conn.execute("COMMIT")
    assert (a, b) == (1, 2)
    first, second = (conn.execute("SELECT * FROM events WHERE id=?", (i,)).fetchone() for i in (a, b))
    assert first["session_id"] == "sess" and second["session_id"] is None
    assert first["prev_hash"] == events.GENESIS and second["prev_hash"] == first["hash"]
    assert events.verify_chain(conn) == (True, None)


def test_append_continues_after_the_sequence_even_if_it_is_ahead(conn):
    _begin(conn)
    events.append(conn, "r3_a", {}, "act")
    conn.execute("COMMIT")
    conn.execute("UPDATE sqlite_sequence SET seq=100 WHERE name='events'")
    _begin(conn)
    assert events.append(conn, "r3_b", {}, "act") == 101
    conn.execute("COMMIT")
    _begin(conn)
    assert events.append(conn, "r3_c", {}, "act") == 102
    conn.execute("COMMIT")


def test_append_stores_text_as_utf8_and_refuses_nan(conn):
    _begin(conn)
    i = events.append(conn, "r3_u", {"word": "é☃"}, "act")
    with pytest.raises(ValueError):
        events.append(conn, "r3_nan", {"x": float("nan")}, "act")
    conn.execute("COMMIT")
    text = conn.execute("SELECT payload FROM events WHERE id=?", (i,)).fetchone()[0]
    assert "é☃" in text and "\\u" not in text
    assert conn.execute("SELECT count(*) FROM events WHERE kind='r3_nan'").fetchone()[0] == 0


def _nest(levels):
    value: object = {}
    for _ in range(levels - 1):
        value = {"k": value}
    return value


def test_append_nesting_is_cut_exactly_past_max_depth(conn):
    _begin(conn)
    fits = events.append(conn, "r3_fit", _nest(events.MAX_DEPTH), "act")
    cut = events.append(conn, "r3_cut", _nest(events.MAX_DEPTH + 1), "act")
    conn.execute("COMMIT")
    text_fit = conn.execute("SELECT payload FROM events WHERE id=?", (fits,)).fetchone()[0]
    text_cut = conn.execute("SELECT payload FROM events WHERE id=?", (cut,)).fetchone()[0]
    assert events._TOO_DEEP not in text_fit and json.loads(text_fit) == _nest(events.MAX_DEPTH)
    assert events._TOO_DEEP in text_cut and text_cut.count("{") == events.MAX_DEPTH


def test_flush_fires_only_committed_events_and_counts_them(conn):
    seen = []

    def listener(i, kind, payload):
        seen.append(kind)

    events.add_listener(listener)
    try:
        assert events.flush(conn) == 0
        _begin(conn)
        events.append(conn, "r3_a", {}, "act")
        events.append(conn, "r3_b", {}, "act")
        assert events.flush(conn) == 0 and seen == []
        conn.execute("COMMIT")
        assert events.flush(conn) == 2 and seen == ["r3_a", "r3_b"]
        assert events.flush(conn) == 0
    finally:
        events.remove_listener(listener)


def test_flush_forgets_a_rolled_back_event_and_is_not_fooled_by_a_reused_id(conn):
    seen = []

    def listener(i, kind, payload):
        seen.append((i, kind))

    events.add_listener(listener)
    try:
        _begin(conn)
        events.append(conn, "r3_gone", {}, "act")
        conn.execute("ROLLBACK")
        assert events.flush(conn) == 0 and seen == []
        _begin(conn)
        events.append(conn, "r3_gone2", {}, "act")  # the same id, in a transaction that rolls back ...
        conn.execute("ROLLBACK")
        _begin(conn)  # ... then another row takes it, while the first is still pending
        events.append(conn, "r3_kept", {}, "act")
        conn.execute("COMMIT")
        assert events.flush(conn) == 1
        assert seen == [(1, "r3_kept")]
    finally:
        events.remove_listener(listener)


# ================================================================ create


CAPS = {"seconds": 60, "tokens": 1000, "usd": 1, "attempts": 10}


def test_check_caps_accepts_numbers_and_returns_floats():
    out = create._check_caps({**CAPS, "brain_calls": 0})
    assert out == {"seconds": 60.0, "tokens": 1000.0, "usd": 1.0, "attempts": 10.0, "brain_calls": 0.0}
    assert all(type(v) is float for v in out.values())
    assert create._check_caps({**CAPS, "usd": 0.5})["usd"] == 0.5
    assert create._check_caps({**CAPS, "usd": 0})["usd"] == 0.0


@pytest.mark.parametrize("bad,exc", [
    ([], TypeError), ("caps", TypeError), (None, TypeError),
    ({**CAPS, "bogus": 1}, ValueError), ({"seconds": 1, "tokens": 1, "usd": 1}, KeyError),
    ({**CAPS, "usd": True}, TypeError), ({**CAPS, "usd": "1"}, TypeError), ({**CAPS, "usd": None}, TypeError),
    ({**CAPS, "usd": math.nan}, ValueError), ({**CAPS, "usd": math.inf}, ValueError),
    ({**CAPS, "usd": -math.inf}, ValueError), ({**CAPS, "usd": -0.5}, ValueError),
    ({**CAPS, "usd": -1}, ValueError), ({**CAPS, "tokens": -1e-9}, ValueError)])
def test_check_caps_refuses(bad, exc):
    with pytest.raises(exc):
        create._check_caps(bad)


def test_normalise_shapes_and_names():
    plan, graph = create._normalise([{"capability": "a", "input": {"x": 1}}, {"capability": "b"}])
    assert graph is False
    assert [(s["name"], s["capability"], s["input"], s["after"]) for s in plan] == [
        ("step0", "a", {"x": 1}, []), ("step1", "b", {}, [])]
    for extra in ({"tool": "a"}, {"capability": "a", "after": []}, {"capability": "a", "name": "n"}):
        assert create._normalise([extra])[1] is True
    plan, graph = create._normalise([{"tool": "t", "name": "one"}, {"tool": "u", "name": "two", "after": ["one"]}])
    assert graph and plan[1]["after"] == ["one"] and plan[0]["capability"] == "t"
    assert create._normalise([{"tool": "t", "capability": "c"}])[0][0]["capability"] == "t"
    assert plan[0]["policy"] == {"approved": False, "base": 0}


@pytest.mark.parametrize("steps,exc", [
    ([], ValueError), ("x", ValueError), (None, ValueError), (({"capability": "a"},), ValueError),
    (["x"], TypeError), ([5], TypeError), ([{}], ValueError), ([{"capability": ""}], ValueError),
    ([{"capability": 5}], ValueError), ([{"tool": None}], ValueError),
    ([{"capability": "a", "input": []}], TypeError), ([{"capability": "a", "input": "x"}], TypeError),
    ([{"capability": "a", "name": 5}], ValueError), ([{"capability": "a", "name": ""}], ValueError),
    ([{"capability": "a", "name": "n"}, {"capability": "b", "name": "n"}], ValueError),
    ([{"capability": "a", "after": "ab"}], TypeError), ([{"capability": "a", "after": [1]}], TypeError),
    ([{"capability": "a", "after": ("x",)}], TypeError),
    ([{"capability": "a", "after": ["nope"]}], ValueError),
    ([{"capability": "a", "name": "n", "after": ["n"]}], ValueError),
    ([{"capability": "a", "name": "n", "after": ["m"]}, {"capability": "b", "name": "m", "after": ["n"]}], ValueError),
    ([{"capability": "a", "name": "n", "after": ["z"]}, {"capability": "b", "name": "m", "after": ["n"]},
      {"capability": "c", "name": "z", "after": ["m"]}], ValueError)])
def test_normalise_refuses(steps, exc):
    with pytest.raises(exc):
        create._normalise(steps)


@pytest.mark.parametrize("steps", [
    [{"capability": "a", "after": ["nope"]}],
    [{"capability": "a", "name": "n", "after": ["n"]}],
    [{"capability": "a", "name": "n", "after": ["m", "n"]}, {"capability": "a", "name": "m"}]])
def test_an_unknown_or_own_dependency_is_named_before_any_cycle_check(steps):
    with pytest.raises(ValueError, match="waits for unknown or its own step"):
        create._normalise(steps)


def test_acyclic_check_passes_a_dag_and_names_the_circle():
    create._assert_acyclic([{"name": "a", "after": []}, {"name": "b", "after": ["a"]},
                            {"name": "c", "after": ["a", "b"]}])
    create._assert_acyclic([{"name": "c", "after": ["b"]}, {"name": "b", "after": ["a"]}, {"name": "a", "after": []}])
    with pytest.raises(ValueError, match="circle"):
        create._assert_acyclic([{"name": "a", "after": ["b"]}, {"name": "b", "after": ["a"]}])


def _mission_row(mid):
    return _rows("SELECT * FROM missions WHERE id=?", mid)[0]


def test_create_a_plain_mission_writes_everything():
    mid = create.create_mission("do it", [{"capability": "a", "input": {"n": 1}}, {"capability": "b"}], caps=CAPS)
    m = _mission_row(mid)
    assert (m["objective"], m["state"], m["owner"], m["origin"], m["goal_id"]) == ("do it", "pending", "user", "test", None)
    steps = _rows("SELECT * FROM mission_steps WHERE mission_id=? ORDER BY seq", mid)
    assert [(s["seq"], s["capability"], s["state"], s["node_id"], s["personal"]) for s in steps] == [
        (0, "a", "ready", None, 1), (1, "b", "ready", None, 1)]
    assert json.loads(steps[0]["input"]) == {"n": 1} and len({s["idem_key"] for s in steps}) == 2
    assert all(len(s["idem_key"]) == 32 for s in steps)
    budgets = {r["resource"]: r["cap"] for r in _rows("SELECT * FROM budgets WHERE mission_id=?", mid)}
    assert budgets == {"seconds": 60.0, "tokens": 1000.0, "usd": 1.0, "attempts": 10.0}
    assert _rows("SELECT count(*) AS n FROM goals")[0]["n"] == 0
    ev = _rows("SELECT * FROM events WHERE kind='mission_created'")
    assert len(ev) == 1 and ev[0]["session_id"] == mid and ev[0]["actor"] == store.ACTOR


def test_create_uses_the_default_caps_when_none_are_given():
    mid = create.create_mission("do it", [{"capability": "a"}])
    budgets = {r["resource"]: r["cap"] for r in _rows("SELECT * FROM budgets WHERE mission_id=?", mid)}
    assert budgets == {"seconds": 3600.0, "tokens": 200000.0, "usd": 1.0, "attempts": 100.0}
    mid = create.create_mission("do it", [{"capability": "a"}], caps={**CAPS, "brain_calls": 7})
    assert {r["resource"]: r["cap"] for r in _rows("SELECT * FROM budgets WHERE mission_id=?", mid)}[
        "brain_calls"] == 7.0


def test_create_passes_the_optional_fields_through():
    mid = create.create_mission("o", [{"capability": "a", "personal": False, "brain": "claude-plan", "model": "m1"}],
                                origin="owner", owner="tanishi", proposal_id=None, deadline_at="2030-01-01T00:00:00Z")
    m = _mission_row(mid)
    assert (m["origin"], m["owner"], m["deadline_at"]) == ("owner", "tanishi", "2030-01-01T00:00:00Z")
    s = _rows("SELECT * FROM mission_steps WHERE mission_id=?", mid)[0]
    assert (s["personal"], s["brain"], s["model"]) == (0, "claude-plan", "m1")
    with pytest.raises(ValueError):
        create.create_mission("o", [{"capability": "a"}], origin="nobody")
    with pytest.raises(ValueError):
        create.create_mission("o", [{"capability": "a"}], owner="nobody")


@pytest.mark.parametrize("objective", ["", "   ", None, 5])
def test_create_refuses_a_bad_objective_and_stores_nothing(objective):
    with pytest.raises(ValueError):
        create.create_mission(objective, [{"capability": "a"}])
    assert not db.resolve_path() or _safe_count("missions") == 0


def _safe_count(table):
    try:
        return _rows(f"SELECT count(*) AS n FROM {table}")[0]["n"]
    except sqlite3.OperationalError:
        return 0


def test_a_bad_step_or_cap_stores_nothing():
    for kwargs, steps in [({"caps": {"seconds": 1}}, [{"capability": "a"}]), ({}, [{"capability": ""}])]:
        with pytest.raises((ValueError, KeyError, TypeError)):
            create.create_mission("o", steps, **kwargs)
    assert _safe_count("missions") == 0 and _safe_count("mission_steps") == 0


def test_create_in_the_callers_connection_leaves_it_open(tmp_path):
    conn = store.connect()
    try:
        mid = create.create_mission("o", [{"capability": "a"}], conn=conn)
        assert conn.execute("SELECT count(*) FROM missions WHERE id=?", (mid,)).fetchone()[0] == 1
        assert not conn.in_transaction
    finally:
        conn.close()


def test_create_closes_the_connection_it_opened(monkeypatch):
    opened = []
    real = store.connect

    def spy(*a, **kw):
        c = real(*a, **kw)
        opened.append(c)
        return c

    monkeypatch.setattr(create, "connect", spy)
    create.create_mission("o", [{"capability": "a"}])
    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].execute("SELECT 1")


def test_a_graph_mission_gets_a_goal_nodes_and_deps():
    long = "x" * 250
    mid = create.create_mission(long, [{"tool": "t", "name": "n" * 250, "input": {"a": 1}, "estimate": {"tokens": 5}},
                                       {"tool": "u", "name": "two", "after": ["n" * 250]}], caps=CAPS)
    m = _mission_row(mid)
    assert len(m["goal_id"]) == 32
    goal = _rows("SELECT * FROM goals WHERE id=?", m["goal_id"])[0]
    assert (goal["title"], goal["rank"], goal["status"], goal["owner"], goal["parent_id"]) == (
        "x" * 200, 0.5, "plan", "user", None)
    kids = _rows("SELECT * FROM goals WHERE parent_id=? ORDER BY created_at, id", m["goal_id"])
    assert len(kids) == 2 and all(k["rank"] == 0.5 and k["status"] == "plan" and k["owner"] == "user" for k in kids)
    assert sorted(len(k["title"]) for k in kids) == [3, 200]
    nodes = _rows("SELECT * FROM plan_nodes WHERE mission_id=?", mid)
    assert len(nodes) == 2
    for n in nodes:
        assert (n["kind"], n["state"], n["plan_version"]) == ("task", "planned", 1)
        assert json.loads(n["done_check"])["kind"] == "step_verified"
    by_cap = {n["capability"]: n for n in nodes}
    assert json.loads(by_cap["t"]["commitment"])["estimate"] == {"tokens": 5.0}
    steps = _rows("SELECT * FROM mission_steps WHERE mission_id=? ORDER BY seq", mid)
    assert [s["node_id"] for s in steps] == [by_cap["t"]["goal_id"], by_cap["u"]["goal_id"]]
    deps = _rows("SELECT * FROM plan_deps")
    assert [(d["node_id"], d["depends_on"]) for d in deps] == [(by_cap["u"]["goal_id"], by_cap["t"]["goal_id"])]


def test_the_package_exports_create_mission():
    assert missions_pkg.create_mission is create.create_mission
    assert missions_pkg.__all__ == ["create_mission"]
    assert create.CAP_RESOURCES == ("seconds", "tokens", "usd", "attempts") and create.OPTIONAL_CAPS == ("brain_calls",)


# ================================================================ capabilities.core before_verify hook


def test_before_verify_sets_the_hook_inside_the_block_only():
    assert caps_core._before_verify.get() is None

    def hook():
        return None

    with caps_core.before_verify(hook) as got:
        assert got is None
        assert caps_core._before_verify.get() is hook

        def inner():
            return None

        with caps_core.before_verify(inner):
            assert caps_core._before_verify.get() is inner
        assert caps_core._before_verify.get() is hook
    assert caps_core._before_verify.get() is None


def test_before_verify_resets_and_does_not_swallow_an_exception():
    def hook():
        return None

    with pytest.raises(RuntimeError, match="kept"), caps_core.before_verify(hook):
        raise RuntimeError("kept")
    assert caps_core._before_verify.get() is None
    assert caps_core._before_verify.name == "tanishi_before_verify"
    assert inspect.isgeneratorfunction(inspect.unwrap(caps_core.before_verify))
    assert hasattr(caps_core.before_verify(hook), "__enter__")


def test_a_fresh_copy_of_the_hook_module_behaves_like_the_original(fresh):
    core = fresh(caps_core)
    assert core._before_verify.get() is None and core._before_verify.name == "tanishi_before_verify"

    def hook():
        return None

    with core.before_verify(hook):
        assert core._before_verify.get() is hook
    assert core._before_verify.get() is None
    assert hasattr(core.before_verify(hook), "__enter__") and hasattr(core.mission_scope("m"), "__enter__")


def test_a_fresh_copy_of_the_store_and_create_modules(fresh, tmp_path):
    fresh_store = fresh(store)
    assert fresh_store.ACTOR == "l3.f12"
    conn = fresh_store.connect(str(tmp_path / "f.db"))
    try:
        assert conn.isolation_level is None and conn.execute("PRAGMA fullfsync").fetchone()[0] == 1
    finally:
        conn.close()
    fresh_create = fresh(create)
    assert fresh_create.CAP_RESOURCES == ("seconds", "tokens", "usd", "attempts")
    assert fresh_create.OPTIONAL_CAPS == ("brain_calls",)
    assert fresh_create._check_caps(CAPS)["usd"] == 1.0


def test_durable_is_off_when_a_new_process_imports_the_module():
    import subprocess
    import sys
    from pathlib import Path

    root = Path(db.__file__).resolve().parents[2]
    out = subprocess.run([sys.executable, "-c", "from tanishi.core_state import db; print(db._durable)"], cwd=root,
                         capture_output=True, text=True, check=True, env={**__import__("os").environ, "PYTHONPATH": str(root)})
    assert out.stdout.strip() == "False"
