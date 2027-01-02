"""Direct tests of tanishi.plans.store (part 1): private text, key encoding, the objective, the first plan."""
import json
import os
import sqlite3
import stat
import typing

import f16_r3_support as s
import pytest

from tanishi.core_state import db, l3
from tanishi.missions.safety import sqlite_is_fixed
from tanishi.missions.store import connect, tx
from tanishi.plans import store

pytestmark = pytest.mark.skipif(not sqlite_is_fixed(tuple(sqlite3.sqlite_version_info[:3])),
                                reason="SQLite can corrupt WAL: the runner refuses to start")


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    monkeypatch.setenv("TANISHI_GUARD", "0")


def test_constants_and_annotations():
    assert store.ACTOR == "l3.f16" and store.ORIGINS == ("owner", "test", "heldout", "rehearsal")
    assert store.RESULT_CLIP == 4000
    for fn in (store.load_objective, store._add, store.write_plan, store.apply_replan, store.mark_handled):
        assert typing.get_type_hints(fn)


def test_signatures_keyword_only():
    conn, mid, _t, _p = s.planned([s.T("a")])
    with pytest.raises(TypeError):
        store.mark_handled(conn, mid, "r", True)
    with pytest.raises(TypeError):
        store.apply_replan(conn, mid, {}, {}, {}, None, {}, "r")
    store.mark_handled(conn, mid, "r", applied=True)


def test_enc_dec_key():
    assert store.enc_key("") == "-" and store.dec_key("-") == ""
    assert store.enc_key("a") == "61"
    assert store.enc_key("abcdef") == "616263646566"  # six bytes: one chunk of twelve hex digits
    assert store.enc_key("abcdefg") == "616263646566.67"
    assert store.enc_key("abcdefghijkl") == "616263646566.6768696a6b6c"
    assert store.enc_key("abcdefghijklm") == "616263646566.6768696a6b6c.6d"
    for k in ("", "x", "rotate-token", "né ☃", "a" * 50):
        assert store.dec_key(store.enc_key(k)) == k
    assert store.dec_key("61.62") == "ab"
    assert store.keymap({"a": "n1", "b": "n2"}) == [["61", "n1"], ["62", "n2"]]
    assert store.keymap({}) == []


def test_private_dir_and_information(tmp_path):
    d = store.private_dir("m1")
    assert d == tmp_path / "home" / "plans" / "m1" and d.is_dir()
    assert stat.S_IMODE(d.stat().st_mode) == 0o700
    assert store.private_dir("m1") == d  # a second call is fine
    assert (tmp_path / "home" / "plans").is_dir()
    r1 = store.save_information("m1", "first ☃ text")
    r2 = store.save_information("m1", "second")
    assert r1 != r2 and len(r1) == 32 and int(r1, 16) >= 0
    f = d / "information.jsonl"
    assert stat.S_IMODE(os.stat(f).st_mode) == 0o600
    raw = f.read_text(encoding="utf-8")
    assert "☃" in raw and "\\u2603" not in raw  # not ascii-escaped
    recs = [json.loads(x) for x in raw.splitlines()]
    assert [(r["ref"], r["text"]) for r in recs] == [(r1, "first ☃ text"), (r2, "second")]
    assert l3.now_iso()[:4] == recs[0]["at"][:4] and set(recs[0]) == {"ref", "at", "text"}
    assert store._information_texts("m1") == {r1: "first ☃ text", r2: "second"}
    assert store._information_texts("nothing") == {}
    f.write_text('garbage\n{"ref": "only"}\n{"text": "t"}\n' + json.dumps({"ref": "good", "text": "ok"}) + "\n")
    assert store._information_texts("m1") == {"good": "ok"}  # bad lines are skipped, later ones still read


def test_information_pairs_events_with_texts():
    conn, mid = s.fresh()
    ref = store.save_information(mid, "say this")
    with tx(conn):
        store.ev(conn, "plan_information", {"mission_id": mid, "ref": ref, "chars": 8}, mid)
        store.ev(conn, "plan_information", {"mission_id": mid, "ref": "lost", "chars": 1}, mid)
        store.ev(conn, "plan_information", {"mission_id": mid}, mid)
    got = store.information(conn, mid)
    ids = [e[0] for e in s.events_of(conn, "plan_information")]
    assert got == [(ids[0], "say this"), (ids[1], ""), (ids[2], "")]
    assert store.information(conn, "other") == []


def test_create_objective_rows():
    conn = connect()
    with tx(conn):
        conn.execute("INSERT INTO goals(id, parent_id, owner, title, rank, status, created_at) VALUES ('g0', NULL, 'user', 'parent', 0.5, 'active', ?)", (l3.now_iso(),))
    spec = {"title": "Tidy ☃ up", "detail": "the detail", "commitment": "to me", "deadline": "2030-01-01T00:00:00+00:00",
            "parent_goal_id": "g0", "origin": "test", "personal": False}
    mid = store.create_objective(conn, spec)
    g = conn.execute("SELECT * FROM goals WHERE id=(SELECT goal_id FROM missions WHERE id=?)", (mid,)).fetchone()
    assert (g["parent_id"], g["owner"], g["title"], g["rank"], g["status"]) == ("g0", "user", "Tidy ☃ up", 0.5, "plan")
    m = conn.execute("SELECT * FROM missions WHERE id=?", (mid,)).fetchone()
    assert (m["objective"], m["owner"], m["origin"], m["state"], m["deadline_at"], m["goal_id"]) == (
        "Tidy ☃ up", "user", "test", "pending", "2030-01-01T00:00:00+00:00", g["id"])
    assert len(mid) == 32 and m["created_at"] == m["updated_at"] == g["created_at"]
    kinds = [(e[1], e[2], e[3]) for e in s.events_of(conn, "mission_created", "objective_set", mid=mid)]
    assert kinds == [("mission_created", store.ACTOR, mid), ("objective_set", store.ACTOR, mid)]
    assert s.events_of(conn, "objective_set", mid=mid)[0][4] == {"mission_id": mid, "deadline": "2030-01-01T00:00:00+00:00", "personal": False}
    assert s.events_of(conn, "mission_created", mid=mid)[0][4]["id"] == mid
    priv = (db.tanishi_home() / "plans" / mid / "objective.jsonl").read_text(encoding="utf-8")
    assert json.loads(priv) == {"title": "Tidy ☃ up", "detail": "the detail", "commitment": "to me"} and "\\u" not in priv
    m2 = store.create_objective(conn, {"title": "Plain"})
    row = conn.execute("SELECT origin, deadline_at FROM missions WHERE id=?", (m2,)).fetchone()
    assert (row["origin"], row["deadline_at"]) == ("owner", None)
    assert s.events_of(conn, "objective_set", mid=m2)[0][4] == {"mission_id": m2, "deadline": None, "personal": True}
    assert conn.execute("SELECT parent_id FROM goals WHERE id=(SELECT goal_id FROM missions WHERE id=?)", (m2,)).fetchone()[0] is None
    m3 = store.create_objective(conn, {"title": "Blank origin", "origin": None})
    assert conn.execute("SELECT origin FROM missions WHERE id=?", (m3,)).fetchone()[0] == "owner"


def test_personal_default():
    assert store.personal_default({}) is True
    assert store.personal_default({"personal": False}) is False
    assert store.personal_default({"personal": 0}) is False
    assert store.personal_default({"personal": 1}) is True
    assert store.personal_default({"personal": None}) is False


def test_load_objective():
    conn, mid = s.fresh({"title": "T", "detail": "D", "commitment": "C", "deadline": "2030-01-01T00:00:00+00:00", "personal": False})
    assert store.load_objective(conn, "nosuch") is None
    o = store.load_objective(conn, mid)
    goal = conn.execute("SELECT goal_id FROM missions WHERE id=?", (mid,)).fetchone()[0]
    assert o == {"id": mid, "title": "T", "detail": "D", "deadline": "2030-01-01T00:00:00+00:00", "commitment": "C",
                 "personal": False, "goal_id": goal, "state": "pending", "pause_code": None, "plan_version": 0}
    conn.execute("UPDATE missions SET state='paused', pause_code='plan_limit', plan_version=4 WHERE id=?", (mid,))
    o = store.load_objective(conn, mid)
    assert (o["state"], o["pause_code"], o["plan_version"]) == ("paused", "plan_limit", 4)
    # only the first line of the private file and the first objective_set count
    path = db.tanishi_home() / "plans" / mid / "objective.jsonl"
    with open(path, "a") as f:
        f.write(json.dumps({"title": "SECOND", "detail": "x", "commitment": "y"}) + "\n")
    with tx(conn):
        store.ev(conn, "objective_set", {"mission_id": mid, "deadline": "2031-01-01T00:00:00+00:00", "personal": True}, mid)
    o = store.load_objective(conn, mid)
    assert (o["title"], o["deadline"], o["personal"]) == ("T", "2030-01-01T00:00:00+00:00", False)
    # no private file: the mission's own title; no objective_set: its own deadline and personal by default
    path.unlink()
    o = store.load_objective(conn, mid)
    assert (o["title"], o["detail"], o["commitment"]) == ("T", None, None)


def test_load_objective_without_marker_event():
    conn = connect()
    now = l3.now_iso()
    with tx(conn):
        conn.execute("INSERT INTO goals(id, parent_id, owner, title, rank, status, created_at) VALUES ('g', NULL, 'user', 't', 0.5, 'plan', ?)", (now,))
        l3.insert(conn, l3.Mission(id="m9", objective="Bare", owner=l3.Owner.USER, origin=l3.MissionOrigin("owner"), created_at=now,
                                   updated_at=now, goal_id="g", deadline_at="2032-02-02T00:00:00+00:00"))
    o = store.load_objective(conn, "m9")
    assert o["title"] == "Bare" and o["deadline"] == "2032-02-02T00:00:00+00:00" and o["personal"] is True
    assert o["detail"] is None and o["commitment"] is None


def test_events_keys_and_handled():
    conn, mid = s.fresh()
    with tx(conn):
        a = store.ev(conn, "plan_written", {"keymap": store.keymap({"a": "n1"}), "projmap": store.keymap({"p": "g1"})}, mid)
        store.ev(conn, "other", {"x": 1}, mid)
        b = store.ev(conn, "plan_replanned", {"keymap": store.keymap({"a": "n2", "b": "n3"})}, mid)
        store.ev(conn, "plan_replanned", {}, mid)
        store.ev(conn, "plan_written", {"keymap": store.keymap({"z": "zz"})}, "other-mission")
    got = store._events(conn, mid, ("plan_written", "plan_replanned"))
    assert [(g[0], g[1]) for g in got] == [(a, "plan_written"), (b, "plan_replanned"), (b + 1, "plan_replanned")]
    assert got[0][2] == {"keymap": [["61", "n1"]], "projmap": [["70", "g1"]]}
    assert store._events(conn, mid, ("plan_replanned",))[0][0] == b and len(store._events(conn, mid, ("other",))) == 1
    assert store.load_keys(conn, mid) == ({"a": "n2", "b": "n3"}, {"p": "g1"})
    assert store.load_keys(conn, "nobody") == ({}, {})
    with tx(conn):
        store.ev(conn, "replan_handled", {"ref": "r1", "applied": True}, mid)
        store.ev(conn, "replan_handled", {"ref": "r2", "applied": False}, mid)
        store.ev(conn, "replan_handled", {"ref": "r3"}, mid)
    assert store.handled_refs(conn, mid) == {"r1": True, "r2": False, "r3": False}
    assert store.handled_refs(conn, "nobody") == {}
    store.mark_handled(conn, mid, "r4")
    store.mark_handled(conn, mid, "r5", applied=True, error="x")
    ev = s.events_of(conn, "replan_handled", mid=mid)[-2:]
    assert ev[0][4] == {"mission_id": mid, "ref": "r4", "applied": False, "error": None}
    assert ev[1][4] == {"mission_id": mid, "ref": "r5", "applied": True, "error": "x"} and ev[1][2] == store.ACTOR


def test_public_why():
    assert store.public_why({"type": "information", "text": "hello there"}) == {"type": "information", "chars": 11}
    assert store.public_why({"type": "information"}) == {"type": "information", "chars": 0}
    w = {"type": "task_failed", "task": "a", "error": "e", "text": "keep"}
    assert store.public_why(w) == w
    assert store.public_why({}) == {}


def test_check_dict():
    assert store._check_dict({"capability": "r", "args": {"a": 1}, "expect": {"d": True}}) == {
        "capability": "r", "args": {"a": 1}, "expect": {"d": True}}
    assert store._check_dict({"capability": "r"}) == {"capability": "r", "args": {}, "expect": {}}
    assert store._check_dict({"capability": "r", "args": None, "expect": None}) == {"capability": "r", "args": {}, "expect": {}}
    assert store._check_dict({}) == {"capability": None, "args": {}, "expect": {}}


def test_write_plan_rows_and_event(monkeypatch):
    s.patch_contracts(monkeypatch, {"act": s.contract(personal=False, version=7), "pers": s.contract(personal=True, version=2)})
    tasks = [s.T("a", args={"x": 1}, title="Task A", project="p", deadline="2030-01-01T00:00:00+00:00"),
             s.T("b", deps=["a"]),
             s.T("c", cap="pers", deps=["a", "b"], args={"y": 2}, check_=s.check(ok="yes")),
             s.T("d", cap="nocontract")]
    projects = [{"key": "p", "title": "Proj", "deadline": "2030-02-02T00:00:00+00:00", "commitment": "pc"}, {"key": "q"},
                {"key": "p", "title": "dup"}]
    oc = {"capability": "r", "args": {"o": 1}, "expect": {"all": "ok"}}
    conn, mid = s.fresh()
    root = conn.execute("SELECT goal_id FROM missions WHERE id=?", (mid,)).fetchone()[0]
    nodes, pnodes = store.write_plan(conn, mid, s.reply(tasks, projects, oc=oc), "ollama:m", "m")
    assert list(nodes) == ["a", "b", "c", "d"] and list(pnodes) == ["p", "q"]
    # goals
    g = {r["id"]: r for r in s.q(conn, "SELECT * FROM goals")}
    assert g[pnodes["p"]]["title"] == "Proj" and g[pnodes["q"]]["title"] == "q" and g[pnodes["p"]]["parent_id"] == root
    assert g[nodes["a"]]["parent_id"] == pnodes["p"] and g[nodes["a"]]["title"] == "Task A"
    assert g[nodes["b"]]["parent_id"] == root and g[nodes["b"]]["title"] == "b"
    assert all(g[n]["rank"] == 0.5 and g[n]["status"] == "plan" and g[n]["owner"] == "user" for n in [*nodes.values(), *pnodes.values()])
    # plan nodes
    pn = {r["goal_id"]: r for r in s.q(conn, "SELECT * FROM plan_nodes")}
    p = pn[pnodes["p"]]
    assert (p["kind"], p["state"], p["deadline_at"], p["commitment"], p["plan_version"], p["capability"], p["done_check"], p["mission_id"]) == (
        "project", "planned", "2030-02-02T00:00:00+00:00", "pc", 1, None, None, mid)
    assert (pn[pnodes["q"]]["deadline_at"], pn[pnodes["q"]]["commitment"]) == (None, None)
    a = pn[nodes["a"]]
    assert (a["kind"], a["state"], a["capability"], a["deadline_at"], a["plan_version"], a["commitment"]) == (
        "task", "planned", "act", "2030-01-01T00:00:00+00:00", 1, None)
    dc = json.loads(a["done_check"])
    assert dc["kind"] == "capability" and dc["spec"] == s.check(done=True) and dc["written_at"] == a["created_at"] == a["updated_at"]
    assert json.loads(pn[nodes["c"]]["done_check"])["spec"] == s.check(ok="yes")
    assert len(pn) == 6
    # steps
    st = s.q(conn, "SELECT * FROM mission_steps ORDER BY seq")
    assert [x["seq"] for x in st] == [0, 1, 2, 3] and [x["node_id"] for x in st] == [nodes[k] for k in "abcd"]
    assert [json.loads(x["input"]) for x in st] == [{"x": 1}, {}, {"y": 2}, {}]
    assert [x["capability"] for x in st] == ["act", "act", "pers", "nocontract"]
    assert [x["contract_version"] for x in st] == [7, 7, 2, None] and [x["personal"] for x in st] == [0, 0, 1, 1]
    assert {x["brain"] for x in st} == {"ollama:m"} and {x["model"] for x in st} == {"m"} and {x["state"] for x in st} == {"ready"}
    assert len({x["idem_key"] for x in st}) == 4 and all(len(x["idem_key"]) == 32 for x in st)
    assert {x["mission_id"] for x in st} == {mid}
    # deps
    deps = {(r[0], r[1]) for r in s.q(conn, "SELECT node_id, depends_on FROM plan_deps")}
    assert deps == {(nodes["b"], nodes["a"]), (nodes["c"], nodes["a"]), (nodes["c"], nodes["b"])}
    # mission
    m = conn.execute("SELECT * FROM missions WHERE id=?", (mid,)).fetchone()
    mdc = json.loads(m["done_check"])
    assert mdc["kind"] == "capability" and mdc["spec"] == oc and m["plan_version"] == 1 and m["updated_at"] == mdc["written_at"]
    # event
    ev = s.events_of(conn, "plan_written", mid=mid)
    assert len(ev) == 1 and ev[0][2] == store.ACTOR
    assert ev[0][4] == {"mission_id": mid, "plan_version": 1, "brain": "ollama:m", "nodes": nodes, "keymap": store.keymap(nodes),
                        "projmap": store.keymap(pnodes), "projects": pnodes,
                        "objective_check": {"capability": "r", "args": {"o": 1}, "expect": {"all": "ok"}}}
    assert store.load_keys(conn, mid) == (nodes, pnodes)


def test_claude_plan_brain_is_never_named_on_a_personal_step(monkeypatch):
    s.patch_contracts(monkeypatch, {"open": s.contract(personal=False), "priv": s.contract(personal=True)})
    conn, mid, nodes, _ = s.planned([s.T("a", cap="open"), s.T("b", cap="priv"), s.T("c", cap="unknown")],
                                    brain=l3.CLAUDE_PLAN, model="sonnet")
    rows = {r["capability"]: r for r in s.q(conn, "SELECT * FROM mission_steps")}
    assert (rows["open"]["brain"], rows["open"]["model"], rows["open"]["personal"]) == ("claude-plan", "sonnet", 0)
    assert (rows["priv"]["brain"], rows["priv"]["model"], rows["priv"]["personal"]) == (None, None, 1)
    assert (rows["unknown"]["brain"], rows["unknown"]["model"], rows["unknown"]["personal"]) == (None, None, 1)
    conn, mid, nodes, _ = s.planned([s.T("a", cap="priv")], brain="ollama:gemma", model="gemma")
    r = s.q(conn, "SELECT * FROM mission_steps WHERE mission_id=?", mid)[0]
    assert (r["brain"], r["model"], r["personal"]) == ("ollama:gemma", "gemma", 1)
    conn, mid, nodes, _ = s.planned([s.T("a", cap="open")], brain=None, model="ignored")
    r = s.q(conn, "SELECT * FROM mission_steps WHERE mission_id=?", mid)[0]
    assert (r["brain"], r["model"]) == (None, None)


def test_self_and_unknown_dependencies_are_not_stored():
    conn, mid, nodes, _ = s.planned([s.T("a", deps=["a", "zz"]), s.T("b", deps=["a", "a"])])
    assert {(r[0], r[1]) for r in s.q(conn, "SELECT node_id, depends_on FROM plan_deps")} == {(nodes["b"], nodes["a"])}


def test_link_uses_known_keys_for_a_replan():
    conn, mid, nodes, _ = s.planned([s.T("a")])
    with tx(conn):
        new = {"n": "newnode"}
        conn.execute("INSERT INTO goals(id, parent_id, owner, title, rank, status, created_at) VALUES ('newnode', NULL, 'user', 'n', 0.5, 'plan', ?)", (l3.now_iso(),))
        conn.execute("INSERT INTO plan_nodes(goal_id, mission_id, kind, capability, done_check, created_at, updated_at) VALUES ('newnode', ?, 'task', 'act', '{}', ?, ?)", (mid, l3.now_iso(), l3.now_iso()))
        store._link(conn, [s.T("n", deps=["a", "n"])], new, dict(nodes))
    assert {(r[0], r[1]) for r in s.q(conn, "SELECT node_id, depends_on FROM plan_deps")} == {("newnode", nodes["a"])}
