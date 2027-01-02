"""Direct tests of tanishi.plans.store (part 2): replans, drops, inherited keys, refusals, reading the plan back."""
import json
import sqlite3

import f16_r3_support as s
import pytest

from tanishi.core_state import l3
from tanishi.missions.safety import sqlite_is_fixed
from tanishi.missions.store import tx
from tanishi.plans import store

pytestmark = pytest.mark.skipif(not sqlite_is_fixed(tuple(sqlite3.sqlite_version_info[:3])),
                                reason="SQLite can corrupt WAL: the runner refuses to start")


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    monkeypatch.setenv("TANISHI_GUARD", "0")


WHY = {"type": "task_failed", "task": "a", "error": "boom"}


def replan(conn, mid, nodes, rep, projects=None, why=WHY, ref="task:1", brain="ollama:x", model="x"):
    return store.apply_replan(conn, mid, rep, keys=dict(nodes), projects=dict(projects or {}), brain=brain, why=why, ref=ref, model=model)


def rep(tasks=(), drop=None, projects=None):
    r = {"tasks": list(tasks)}
    if drop is not None:
        r["drop"] = drop
    if projects is not None:
        r["projects"] = projects
    return r


def chain():
    return s.planned([s.T("a", title="Task A"), s.T("b", deps=["a"]), s.T("c", deps=["b"])])


def version(conn, mid):
    return conn.execute("SELECT plan_version FROM missions WHERE id=?", (mid,)).fetchone()[0]


def test_new_task_is_added_and_recorded():
    conn, mid, nodes, _ = s.planned([s.T("a")])
    out = replan(conn, mid, nodes, rep([s.T("n", args={"z": 1}, deps=["a"])]), why={"type": "information", "text": "private words"})
    assert out["applied"] is True and list(out["nodes"]) == ["n"] and out["projects"] == {} and out["dropped"] == []
    assert version(conn, mid) == 2
    ev = s.events_of(conn, "plan_replanned", mid=mid)
    assert len(ev) == 1 and ev[0][2] == store.ACTOR
    assert ev[0][4] == {"mission_id": mid, "from_version": 1, "to_version": 2, "why": {"type": "information", "chars": 13},
                        "brain": "ollama:x", "nodes": out["nodes"], "keymap": store.keymap(out["nodes"]), "projmap": [],
                        "projects": {}, "dropped": []}
    h = s.events_of(conn, "replan_handled", mid=mid)
    assert len(h) == 1 and h[0][4] == {"mission_id": mid, "ref": "task:1", "applied": True}
    n = out["nodes"]["n"]
    pn = conn.execute("SELECT * FROM plan_nodes WHERE goal_id=?", (n,)).fetchone()
    assert pn["plan_version"] == 2 and pn["state"] == "planned"
    st = conn.execute("SELECT * FROM mission_steps WHERE node_id=?", (n,)).fetchone()
    assert (st["seq"], st["brain"], st["model"], json.loads(st["input"])) == (1, "ollama:x", "x", {"z": 1})
    assert (n, nodes["a"]) in {(r[0], r[1]) for r in s.q(conn, "SELECT node_id, depends_on FROM plan_deps")}
    assert "private words" not in json.dumps(ev[0][4])
    out2 = replan(conn, mid, {**nodes, **out["nodes"]}, rep([s.T("m")]), ref="info:3")
    assert version(conn, mid) == 3 and s.events_of(conn, "plan_replanned", mid=mid)[-1][4]["from_version"] == 2
    assert s.q(conn, "SELECT seq FROM mission_steps WHERE node_id=?", out2["nodes"]["m"])[0][0] == 2


def test_an_unchanged_task_changes_nothing():
    conn, mid, nodes, _ = s.planned([s.T("a", args={"x": 1}, title="Task A"), s.T("b", deps=["a"])])
    same = rep([s.T("a", args={"x": 1}, title="Task A"), s.T("b", deps=["a"])])
    out = replan(conn, mid, nodes, same)
    assert out == {"applied": False, "nodes": {}, "projects": {}, "dropped": []}
    assert version(conn, mid) == 1 and s.events_of(conn, "plan_replanned", mid=mid) == []
    assert s.events_of(conn, "replan_handled", mid=mid)[0][4] == {"mission_id": mid, "ref": "task:1", "applied": False}
    assert len(s.q(conn, "SELECT 1 FROM mission_steps")) == 2
    assert replan(conn, mid, nodes, rep())["applied"] is False and replan(conn, mid, nodes, {})["applied"] is False


@pytest.mark.parametrize("change", [
    {"cap": "other"}, {"args": {"x": 2}}, {"check_": s.check(different=1)}, {"title": "Other title"}, {"deps": ["z"]},
    {"args": {}},
])
def test_a_changed_task_replaces_the_old_one(change):
    conn, mid, nodes, _ = s.planned([s.T("z"), s.T("a", args={"x": 1}, title="a", deps=[])])
    base = {"cap": "act", "args": {"x": 1}, "check_": s.check(done=True), "title": "a", "deps": []}
    new = s.T("a", **{**base, **change})
    out = replan(conn, mid, nodes, rep([new]))
    assert out["applied"] is True and list(out["nodes"]) == ["a"] and out["nodes"]["a"] != nodes["a"]
    old = conn.execute("SELECT state, drop_reason FROM plan_nodes WHERE goal_id=?", (nodes["a"],)).fetchone()
    assert (old["state"], old["drop_reason"]) == ("dropped", "replaced by the plan of version 2")
    assert out["dropped"] == [nodes["a"]]
    assert conn.execute("SELECT state FROM mission_steps WHERE node_id=?", (nodes["a"],)).fetchone()[0] == "dropped"
    ev = s.events_of(conn, "plan_replanned", mid=mid)[0][4]
    assert ev["dropped"] == [nodes["a"]] and ev["nodes"] == out["nodes"]


def test_title_defaults_to_key_when_comparing():
    conn, mid, nodes, _ = s.planned([s.T("a")])
    assert replan(conn, mid, nodes, rep([s.T("a")]))["applied"] is False
    assert replan(conn, mid, nodes, rep([s.T("a", title="a")]))["applied"] is False
    assert replan(conn, mid, nodes, rep([s.T("a", title="different")]))["applied"] is True


@pytest.mark.parametrize("state", ["done", "running", "dropped"])
def test_a_task_that_is_done_running_or_dropped_is_left_alone(state):
    conn, mid, nodes, _ = s.planned([s.T("a", args={"x": 1}), s.T("b")])
    if state == "done":
        s.set_step(conn, nodes["a"], "done", {"ok": 1})
    s.set_node(conn, nodes["a"], state, "r" if state == "dropped" else None)
    out = replan(conn, mid, nodes, rep([s.T("a", args={"x": 99}, cap="other"), s.T("new")]))
    assert list(out["nodes"]) == ["new"] and out["applied"] is True
    assert s.node_state(conn, nodes["a"]) == state


def test_a_failed_task_is_replaced_and_stays_failed_as_history():
    conn, mid, nodes, _ = s.planned([s.T("a", args={"x": 1})])
    s.set_node(conn, nodes["a"], "failed")
    out = replan(conn, mid, nodes, rep([s.T("a", args={"x": 1})]))  # identical, but the old one failed: try again
    assert out["applied"] is True and out["nodes"]["a"] != nodes["a"] and out["dropped"] == []
    assert s.node_state(conn, nodes["a"]) == "failed" and s.node_state(conn, out["nodes"]["a"]) == "planned"


def test_dependents_wait_for_the_replacement():
    conn, mid, nodes, _ = s.planned([s.T("a", args={"x": 1}), s.T("b", deps=["a"]), s.T("c", deps=["a"])])
    s.set_step(conn, nodes["c"], "done", {"ok": 1})
    s.set_node(conn, nodes["c"], "done")
    out = replan(conn, mid, nodes, rep([s.T("a", args={"x": 2})]))
    new = out["nodes"]["a"]
    deps = {(r[0], r[1]) for r in s.q(conn, "SELECT node_id, depends_on FROM plan_deps")}
    assert deps == {(nodes["b"], new), (nodes["c"], nodes["a"])}
    assert s.node_state(conn, nodes["b"]) == "planned"


def test_a_call_the_warden_refused_is_not_sent_again():
    conn, mid, nodes, _ = s.planned([s.T("a", args={"x": 1}, title="A1")])
    store.note_denied(conn, mid, "act", {"x": 2})
    out = replan(conn, mid, nodes, rep([s.T("a", args={"x": 2}), s.T("fresh", args={"x": 2})]))
    assert out == {"applied": False, "nodes": {}, "projects": {}, "dropped": []}
    assert s.node_state(conn, nodes["a"]) == "planned"  # the replaced entry was not dropped either
    out = replan(conn, mid, nodes, rep([s.T("a", args={"x": 3}), s.T("fresh", args={"x": 2}, cap="other"), s.T("f2", args={"x": 2})]))
    assert set(out["nodes"]) == {"a", "fresh"} and out["applied"] is True  # same args but another capability: fine; f2 is the denied one


def test_a_new_project_and_a_task_under_it():
    conn, mid, nodes, pnodes = s.planned([s.T("a")], projects=[{"key": "p", "title": "P"}])
    out = replan(conn, mid, nodes, rep([s.T("n", project="p"), s.T("m", project="q")],
                                       projects=[{"key": "p", "title": "again"}, {"key": "q", "title": "Q", "deadline": "2030-01-01T00:00:00+00:00"},
                                                 {"key": "q"}]), projects=pnodes)
    assert list(out["projects"]) == ["q"] and out["applied"] is True
    parent = lambda node: conn.execute("SELECT parent_id FROM goals WHERE id=?", (node,)).fetchone()[0]  # noqa: E731
    assert parent(out["nodes"]["n"]) == pnodes["p"] and parent(out["nodes"]["m"]) == out["projects"]["q"]
    assert conn.execute("SELECT plan_version, deadline_at FROM plan_nodes WHERE goal_id=?", (out["projects"]["q"],)).fetchone()[:] == (2, "2030-01-01T00:00:00+00:00")
    ev = s.events_of(conn, "plan_replanned", mid=mid)[0][4]
    assert ev["projects"] == out["projects"] and ev["projmap"] == store.keymap(out["projects"])
    only_project = replan(conn, mid, {**nodes, **out["nodes"]}, rep(projects=[{"key": "r"}]), projects={**pnodes, **out["projects"]})
    assert only_project["applied"] is True and list(only_project["projects"]) == ["r"] and only_project["nodes"] == {}


def test_drops_cascade_to_what_waits():
    conn, mid, nodes, _ = chain()
    out = replan(conn, mid, nodes, rep(drop=[{"key": "a", "reason": "not needed"}, {"key": "a", "reason": "again"},
                                              {"key": "nosuch", "reason": "x"}]))
    assert out["applied"] is True and out["nodes"] == {} and out["dropped"] == [nodes["a"], nodes["b"], nodes["c"]]
    rows = {r["goal_id"]: r for r in s.q(conn, "SELECT goal_id, state, drop_reason FROM plan_nodes WHERE kind='task'")}
    assert rows[nodes["a"]]["drop_reason"] == "not needed"
    assert rows[nodes["b"]]["drop_reason"] == "its dependency 'Task A' was dropped"
    assert rows[nodes["c"]]["drop_reason"] == "its dependency 'b' was dropped"
    assert {r["state"] for r in rows.values()} == {"dropped"}
    assert {r[0] for r in s.q(conn, "SELECT state FROM mission_steps")} == {"dropped"}
    assert all(r[0] is not None for r in s.q(conn, "SELECT finished_at FROM mission_steps"))
    td = s.events_of(conn, "task_dropped", mid=mid)
    assert [e[4]["node_id"] for e in td] == [nodes["a"], nodes["b"], nodes["c"]]
    assert td[0][4] == {"mission_id": mid, "node_id": nodes["a"], "reason": "not needed"}
    sd = s.events_of(conn, "step_dropped", mid=mid)
    assert len(sd) == 3 and set(sd[0][4]) == {"step_id", "mission_id", "seq", "capability", "reason"}
    assert (sd[0][4]["seq"], sd[0][4]["capability"], sd[0][4]["reason"], sd[0][4]["mission_id"]) == (0, "act", "not needed", mid)
    ev = s.events_of(conn, "plan_replanned", mid=mid)[0][4]
    assert ev["dropped"] == out["dropped"] and ev["nodes"] == {}


def test_drop_of_a_failed_task_and_of_a_running_task():
    conn, mid, nodes, _ = s.planned([s.T("a"), s.T("b"), s.T("c"), s.T("d")])
    s.set_node(conn, nodes["a"], "failed")
    s.set_node(conn, nodes["b"], "running")
    s.set_node(conn, nodes["c"], "done")
    out = replan(conn, mid, nodes, rep(drop=[{"key": "a", "reason": "ra"}, {"key": "b", "reason": "rb"}, {"key": "b", "reason": "rb2"},
                                              {"key": "c", "reason": "rc"}]))
    assert out["applied"] is True and out["dropped"] == [nodes["a"]]
    assert s.node_state(conn, nodes["a"]) == "dropped" and s.node_state(conn, nodes["b"]) == "running"
    assert s.node_state(conn, nodes["c"]) == "done" and s.node_state(conn, nodes["d"]) == "planned"
    req = s.events_of(conn, "task_drop_requested", mid=mid)
    assert len(req) == 1 and req[0][4] == {"mission_id": mid, "node_id": nodes["b"], "reason": "rb"}
    assert store.pending_drops(conn, mid) == {nodes["b"]: "rb"}
    assert s.events_of(conn, "plan_replanned", mid=mid)[0][4]["dropped"] == [nodes["a"]]
    only = replan(conn, mid, nodes, rep(drop=[{"key": "b", "reason": "again"}]))
    assert only["applied"] is True and only["dropped"] == []  # a request alone is a change


def test_drop_and_replace_the_same_key_drops_once():
    conn, mid, nodes, _ = s.planned([s.T("a", args={"x": 1}), s.T("b")])
    out = replan(conn, mid, nodes, rep([s.T("a", args={"x": 2})], drop=[{"key": "a", "reason": "gone"}]))
    assert out["dropped"] == [nodes["a"]]
    assert conn.execute("SELECT drop_reason FROM plan_nodes WHERE goal_id=?", (nodes["a"],)).fetchone()[0] == "gone"
    assert len(s.events_of(conn, "task_dropped", mid=mid)) == 1


def test_drop_now_and_pending_drops():
    conn, mid, nodes, _ = chain()
    s.set_node(conn, nodes["a"], "running")
    assert store.drop_now(conn, mid, nodes["a"], "r") == [] and s.node_state(conn, nodes["a"]) == "running"
    assert s.events_of(conn, "task_dropped", mid=mid) == []
    s.set_node(conn, nodes["a"], "dropped", "earlier")
    assert store.drop_now(conn, mid, nodes["a"], "r") == []
    assert s.events_of(conn, "task_dropped", mid=mid) == []
    conn2, mid2, n2, _ = chain()
    assert store.drop_now(conn2, mid2, n2["b"], "why") == [n2["b"], n2["c"]]
    assert s.node_state(conn2, n2["a"]) == "planned" and s.node_state(conn2, n2["b"]) == "dropped"
    assert conn2.execute("SELECT drop_reason FROM plan_nodes WHERE goal_id=?", (n2["c"],)).fetchone()[0] == "its dependency 'b' was dropped"
    conn3, mid3, n3, _ = s.planned([s.T("a"), s.T("b")])
    with tx(conn3):
        store.ev(conn3, "task_drop_requested", {"mission_id": mid3, "node_id": n3["a"], "reason": "ra"}, mid3)
        store.ev(conn3, "task_drop_requested", {"mission_id": mid3, "node_id": n3["b"], "reason": "rb"}, mid3)
    assert store.pending_drops(conn3, mid3) == {n3["a"]: "ra", n3["b"]: "rb"}
    assert store.drop_now(conn3, mid3, n3["a"], "ra") == [n3["a"]]
    assert store.pending_drops(conn3, mid3) == {n3["b"]: "rb"}


def test_cascade_only_touches_planned_tasks_that_wait_on_a_dropped_one():
    conn, mid, nodes, _ = s.planned([s.T("a"), s.T("b", deps=["a"]), s.T("c", deps=["a"]), s.T("d")])
    s.set_node(conn, nodes["c"], "running")
    dropped = []
    with tx(conn):
        s.set_node(conn, nodes["a"], "dropped", "x")
        store._cascade(conn, mid, l3.now_iso(), dropped)
    assert dropped == [nodes["b"]] and s.node_state(conn, nodes["c"]) == "running" and s.node_state(conn, nodes["d"]) == "planned"


# ---------------------------------------------------------------- inherited keys

def _send(args, **kw):
    return s.T("s", cap="send", args=args, **kw)


def test_a_repeated_effect_inherits_the_first_key(monkeypatch):
    s.patch_contracts(monkeypatch, {"send": s.contract(personal=False, idem=l3.Idempotency.KEYED), "read": s.contract(idem=l3.Idempotency.PURE)})
    conn, mid, nodes, _ = s.planned([_send({"to": "x", "submit": 1})])
    first = s.set_step(conn, nodes["s"], "done", {"ok": 1})
    key1 = conn.execute("SELECT idem_key FROM mission_steps WHERE id=?", (first,)).fetchone()[0]
    out = replan(conn, mid, nodes, rep([s.T("s2", cap="send", args={"to": "x", "submit": 2, "lookup_query": "q"}),
                                        s.T("other", cap="send", args={"to": "y"}), s.T("r", cap="read", args={"to": "x"})]))
    ev = s.events_of(conn, "step_key_inherited", mid=mid)
    s2 = conn.execute("SELECT id, idem_key FROM mission_steps WHERE node_id=?", (out["nodes"]["s2"],)).fetchone()
    assert len(ev) == 1 and ev[0][4] == {"mission_id": mid, "step_key": s2["idem_key"], "inherits": key1, "from_step": first}
    assert store.effective_key(conn, s2["idem_key"]) == key1 and store.inherits(conn, s2["idem_key"]) is True
    assert store.inherits(conn, key1) is False and store.effective_key(conn, key1) == key1
    # a third identical step inherits the key of the first, not of the second, and only one event is written for it
    out3 = replan(conn, mid, {**nodes, **out["nodes"]}, rep([s.T("s3", cap="send", args={"to": "x"})]), ref="r2")
    s3 = conn.execute("SELECT idem_key FROM mission_steps WHERE node_id=?", (out3["nodes"]["s3"],)).fetchone()[0]
    ev3 = [e for e in s.events_of(conn, "step_key_inherited", mid=mid) if e[4]["step_key"] == s3]
    assert len(ev3) == 1 and ev3[0][4]["inherits"] == key1 and store.effective_key(conn, s3) == key1


def test_the_first_matching_step_wins_and_a_step_that_never_ran_does_not_count(monkeypatch):
    s.patch_contracts(monkeypatch, {"send": s.contract(personal=False, idem=l3.Idempotency.KEYED)})
    conn, mid, nodes, _ = s.planned([_send({"to": "x"}, ), s.T("t", cap="send", args={"to": "x"}), s.T("u", cap="send", args={"to": "x"})])
    never = s.step_id(conn, nodes["s"])
    second = s.set_step(conn, nodes["t"], "unknown")
    third = s.set_step(conn, nodes["u"], "done", {"ok": 1})
    k = {sid: conn.execute("SELECT idem_key FROM mission_steps WHERE id=?", (sid,)).fetchone()[0] for sid in (never, second, third)}
    out = replan(conn, mid, nodes, rep([s.T("n", cap="send", args={"to": "x"})]))
    ev = s.events_of(conn, "step_key_inherited", mid=mid)
    assert len(ev) == 1 and ev[0][4]["from_step"] == second and ev[0][4]["inherits"] == k[second]
    assert out["applied"] is True


@pytest.mark.parametrize("state,attempt,error,want", [
    ("ready", 0, None, False), ("dropped", 3, None, False), ("done", 0, None, True), ("claimed", 0, None, True),
    ("intent", 0, None, True), ("unknown", 0, None, True), ("paused", 0, None, True),
    ("failed", 0, None, False), ("failed", 1, None, True), ("failed", 2, '{"kind": "retries_exhausted"}', True),
    ("failed", 5, '{"kind": "warden_denied"}', False), ("failed", 0, '{"kind": "warden_denied"}', False),
    ("failed", 1, "not json", True), ("failed", None, None, False), ("failed", 1, '{"message": "no kind"}', True),
])
def test_may_have_acted(state, attempt, error, want):
    assert store._may_have_acted({"state": state, "attempt": attempt, "error": error}) is want


def test_same_effect_ignores_only_the_lookup_and_submit_keys():
    assert store._same_effect({"a": 1}, {"a": 1}) and store._same_effect({}, {}) and store._same_effect(None, {})
    assert store._same_effect({"a": 1, "lookup_query": 1, "match": 2, "listing_url": 3, "submit": 4}, {"a": 1})
    assert store._same_effect({"a": 1}, None) is False
    assert not store._same_effect({"a": 1}, {"a": 2}) and not store._same_effect({"a": 1}, {"b": 1})
    assert not store._same_effect({"a": 1, "other": 1}, {"a": 1}) and not store._same_effect({"a": 1}, {"a": 1, "other": 1})
    assert store._same_effect(None, None)


def test_corrupt_stored_input_is_skipped_not_fatal(monkeypatch):
    s.patch_contracts(monkeypatch, {"send": s.contract(personal=False, idem=l3.Idempotency.KEYED)})
    conn, mid, nodes, _ = s.planned([s.T("a", cap="send", args={"to": "x"}), s.T("b", cap="send", args={"to": "x"})])
    conn.execute("PRAGMA ignore_check_constraints=ON")
    bad = s.set_step(conn, nodes["a"], "done", {"ok": 1})
    conn.execute("UPDATE mission_steps SET input='not json' WHERE id=?", (bad,))
    good = s.set_step(conn, nodes["b"], "done", {"ok": 1})
    out = replan(conn, mid, nodes, rep([s.T("n", cap="send", args={"to": "x"})]))
    ev = s.events_of(conn, "step_key_inherited", mid=mid)
    assert len(ev) == 1 and ev[0][4]["from_step"] == good and out["applied"] is True


def test_no_inheritance_without_a_contract_or_for_a_pure_one(monkeypatch):
    s.patch_contracts(monkeypatch, {"read": s.contract(idem=l3.Idempotency.PURE)})
    conn, mid, nodes, _ = s.planned([s.T("a", cap="read", args={"q": 1}), s.T("b", cap="ghost", args={"q": 1})])
    s.set_step(conn, nodes["a"], "done", {"ok": 1})
    s.set_step(conn, nodes["b"], "done", {"ok": 1})
    replan(conn, mid, nodes, rep([s.T("n1", cap="read", args={"q": 1}), s.T("n2", cap="ghost", args={"q": 1})]))
    assert s.events_of(conn, "step_key_inherited", mid=mid) == []


def test_inherit_keys_directly_skips_a_task_with_no_step(monkeypatch):
    s.patch_contracts(monkeypatch, {"send": s.contract(personal=False, idem=l3.Idempotency.KEYED)})
    conn, mid, nodes, _ = s.planned([s.T("a", cap="send", args={"to": "x"})])
    s.set_step(conn, nodes["a"], "done", {"ok": 1})
    with tx(conn):
        store._inherit_keys(conn, mid, [s.T("ghost", cap="send", args={"to": "x"}), s.T("a", cap="send", args={"to": "x"})],
                            {"a": nodes["a"]})
    assert s.events_of(conn, "step_key_inherited", mid=mid) == []  # "a" is compared with itself only


# ---------------------------------------------------------------- refusals

def test_denials_are_remembered_per_mission():
    conn, mid, nodes, _ = s.planned([s.T("a", args={"x": 1})])
    assert store.was_denied(conn, mid, "act", {"x": 1}) is False and store.denied_checks(conn, mid) == set()
    store.note_denied(conn, mid, "r", {"b": 2, "a": 1})
    assert store.was_denied(conn, mid, "r", {"a": 1, "b": 2}) is True
    assert store.was_denied(conn, mid, "r", {"a": 1}) is False and store.was_denied(conn, mid, "other", {"a": 1, "b": 2}) is False
    assert store.was_denied(conn, "other-mission", "r", {"a": 1, "b": 2}) is False
    assert store.denied_checks(conn, mid) == {("r", '{"a":1,"b":2}')} and store.denied_checks(conn, "nobody") == set()
    ev = s.events_of(conn, "call_denied", mid=mid)
    assert ev[0][4] == {"mission_id": mid, "capability": "r", "args": '{"a":1,"b":2}'} and ev[0][2] == store.ACTOR
    assert store._was_denied is store.was_denied


def test_a_step_the_warden_refused_counts_as_denied():
    conn, mid, nodes, _ = s.planned([s.T("a", args={"y": 1, "x": 2}), s.T("b", args={"y": 1, "x": 2}), s.T("c", cap="other", args={"x": 2, "y": 1})])
    s.set_step(conn, nodes["a"], "failed", error={"kind": "warden_denied"}, attempt=1)
    s.set_step(conn, nodes["b"], "failed", error={"kind": "retries_exhausted"}, attempt=1)
    s.set_step(conn, nodes["c"], "done", {"ok": 1})
    assert store.was_denied(conn, mid, "act", {"x": 2, "y": 1}) is True
    assert store.was_denied(conn, mid, "act", {"x": 3, "y": 1}) is False
    assert store.was_denied(conn, mid, "other", {"x": 2, "y": 1}) is False
    assert store.was_denied(conn, mid, "act", {}) is False


def test_a_step_with_a_corrupt_record_is_skipped_and_the_next_still_read():
    conn, mid, nodes, _ = s.planned([s.T("a", args={"x": 1}), s.T("b", args={"x": 1})])
    conn.execute("PRAGMA ignore_check_constraints=ON")
    bad = s.set_step(conn, nodes["a"], "failed", error={"kind": "warden_denied"}, attempt=1)
    conn.execute("UPDATE mission_steps SET error='{broken' WHERE id=?", (bad,))
    s.set_step(conn, nodes["b"], "failed", error={"kind": "warden_denied"}, attempt=1)
    assert store.was_denied(conn, mid, "act", {"x": 1}) is True
    conn.execute("UPDATE mission_steps SET input='{broken' WHERE id=?", (bad,))
    assert store.was_denied(conn, mid, "act", {"x": 1}) is True


def test_a_denied_event_needs_both_the_capability_and_the_arguments():
    conn, mid, nodes, _ = s.planned([s.T("a")])
    store.note_denied(conn, mid, "r", {"a": 1})
    assert store.was_denied(conn, mid, "r", {"a": 2}) is False and store.was_denied(conn, mid, "q", {"a": 1}) is False
    assert store.was_denied(conn, mid, "q", {"a": 2}) is False and store.was_denied(conn, mid, "r", {"a": 1}) is True


# ---------------------------------------------------------------- reading the plan back

def test_known_deps():
    conn, mid, nodes, _ = chain()
    assert store.known_deps(conn, nodes) == {"a": [], "b": ["a"], "c": ["b"]}
    assert store.known_deps(conn, {"b": nodes["b"], "c": nodes["c"]}) == {"b": [], "c": ["b"]}  # a is not a key of this plan
    assert store.known_deps(conn, {}) == {}
    both = s.planned([s.T("x"), s.T("y"), s.T("z", deps=["x", "y"])])
    assert sorted(store.known_deps(both[0], both[2])["z"]) == ["x", "y"]


def test_snapshot():
    conn, mid, nodes, _ = s.planned([s.T("a", args={"p": 1}, title="Task A"), s.T("b", deps=["a"]), s.T("c"), s.T("d"), s.T("e")],
                                    oc={"capability": "r", "args": {}, "expect": {"all": "ok"}})
    s.set_step(conn, nodes["a"], "done", {"found": "x"})
    s.set_node(conn, nodes["a"], "done")
    s.set_step(conn, nodes["c"], "failed", error={"kind": "boom", "message": "it broke"}, attempt=1)
    s.set_node(conn, nodes["c"], "failed")
    s.set_node(conn, nodes["d"], "dropped", "not wanted")
    s.set_node(conn, nodes["e"], "running")
    snap = store.snapshot(conn, mid, nodes)
    assert snap["objective_check"] == {"capability": "r", "args": {}, "expect": {"all": "ok"}}
    by = {t["key"]: t for t in snap["tasks"]}
    assert [t["key"] for t in snap["tasks"]] == ["a", "b", "c", "d", "e"]
    assert by["a"] == {"key": "a", "title": "Task A", "status": "done", "capability": "act", "args": {"p": 1}, "done_check": s.check(done=True),
                       "depends_on": [], "result": {"found": "x"}}
    assert by["b"] == {"key": "b", "title": "b", "status": "pending", "capability": "act", "args": {}, "done_check": s.check(done=True),
                       "depends_on": ["a"]}
    assert by["c"]["status"] == "failed" and by["c"]["error"] == "it broke" and "result" not in by["c"] and "drop_reason" not in by["c"]
    assert by["d"]["status"] == "dropped" and by["d"]["drop_reason"] == "not wanted" and "error" not in by["d"]
    assert by["e"]["status"] == "running" and set(by["e"]) == {"key", "title", "status", "capability", "args", "done_check", "depends_on"}
    s.set_step(conn, nodes["b"], "done")  # output NULL: no result key
    s.set_node(conn, nodes["b"], "done")
    assert "result" not in {t["key"]: t for t in store.snapshot(conn, mid, nodes)["tasks"]}["b"]


def test_snapshot_without_a_mission_or_a_plan():
    conn, mid = s.fresh()
    assert store.snapshot(conn, mid, {}) == {"objective_check": None, "tasks": []}
    assert store.snapshot(conn, "nosuch", {}) == {"objective_check": None, "tasks": []}


def test_facts_reads_the_latest_step_and_sorted_deps():
    conn, mid, nodes, _ = s.planned([s.T("a"), s.T("b"), s.T("c", deps=["b", "a"], args={"q": 1}, deadline="2030-01-01T00:00:00+00:00")])
    rev = {v: k for k, v in nodes.items()}
    f = store._facts(conn, nodes["c"], rev)
    assert f["depends_on"] == sorted(["a", "b"]) and f["args"] == {"q": 1} and f["deadline"] == "2030-01-01T00:00:00+00:00"
    assert (f["state"], f["capability"], f["title"], f["done_check"]) == ("planned", "act", "c", s.check(done=True))
    assert store._facts(conn, nodes["c"], {nodes["a"]: "a"})["depends_on"] == ["a"]  # a dependency outside the map is left out
    conn.execute("INSERT INTO mission_steps(mission_id, seq, node_id, capability, input, idem_key, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                 (mid, 9, nodes["c"], "act", '{"q": 2}', "k-later", l3.now_iso(), l3.now_iso()))
    assert store._facts(conn, nodes["c"], rev)["args"] == {"q": 2}
    assert store._facts(conn, nodes["a"], rev)["args"] == {}


def test_facts_without_a_done_check_or_a_step():
    conn, mid = s.fresh()
    now = l3.now_iso()
    root = conn.execute("SELECT goal_id FROM missions WHERE id=?", (mid,)).fetchone()[0]
    with tx(conn):
        conn.execute("INSERT INTO goals(id, parent_id, owner, title, rank, status, created_at) VALUES ('p1', ?, 'user', 'Proj', 0.5, 'plan', ?)", (root, now))
        conn.execute("INSERT INTO plan_nodes(goal_id, mission_id, kind, state, created_at, updated_at) VALUES ('p1', ?, 'project', 'planned', ?, ?)", (mid, now, now))
    f = store._facts(conn, "p1", {})
    assert f["done_check"] is None and f["args"] == {} and f["capability"] is None and f["depends_on"] == []


class Rows:
    def __init__(self, rows):
        self.rows = rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class FakeConn:
    def __init__(self, row):
        self.row = row

    def execute(self, sql, params=()):
        return Rows([self.row] if self.row is not None else [])


def test_task_result_reads_the_last_done_output():
    conn, mid, nodes, _ = s.planned([s.T("a"), s.T("b"), s.T("c")])
    assert store.task_result(conn, nodes["a"]) is None  # no done step
    s.set_step(conn, nodes["a"], "done", None)
    assert store.task_result(conn, nodes["a"]) is None  # no output
    s.set_step(conn, nodes["b"], "done", {"k": [1, 2]})
    assert store.task_result(conn, nodes["b"]) == {"k": [1, 2]}
    s.set_step(conn, nodes["c"], "failed", {"k": 1})
    assert store.task_result(conn, nodes["c"]) is None
    assert store.task_result(FakeConn(None), "n") is None and store.task_result(FakeConn((None,)), "n") is None
    assert store.task_result(FakeConn(('{"a": 1}',)), "n") == {"a": 1}
    assert store.task_result(FakeConn(("not json",)), "n") is None
    assert store.task_result(FakeConn(("null",)), "n") is None


def test_task_result_is_clipped_after_4000_characters():
    def out(n):
        return json.dumps({"k": "é" * n}, ensure_ascii=False)

    exact = out(3991)
    assert len(exact) == 4000
    assert store.task_result(FakeConn((exact,)), "n") == {"k": "é" * 3991}
    over = out(3992)
    got = store.task_result(FakeConn((over,)), "n")
    assert got == {"clipped": over[:4000]} and len(got["clipped"]) == 4000
    wide = json.dumps({"b": "x" * 4100, "a": 1})  # stored key order is b, a; the clipped text is sorted and not ascii-escaped
    got = store.task_result(FakeConn((wide,)), "n")
    assert got["clipped"].startswith('{"a": 1, "b": "xxx') and len(got["clipped"]) == 4000
    assert store.task_result(FakeConn((json.dumps({"k": "é" * 3500}),)), "n") == {"k": "é" * 3500}  # not escaped when measured


def test_failure_text():
    conn, mid, nodes, _ = s.planned([s.T("a"), s.T("b"), s.T("c")])
    assert store.failure_text(conn, nodes["a"]) == ""
    s.set_step(conn, nodes["a"], "failed", error={"kind": "x", "message": "the reason"}, attempt=1)
    assert store.failure_text(conn, nodes["a"]) == "the reason"
    s.set_step(conn, nodes["b"], "failed", error={"kind": "x"}, attempt=1)
    assert store.failure_text(conn, nodes["b"]) == ""
    assert store.failure_text(conn, nodes["c"]) == ""
    assert store.failure_text(FakeConn(("{broken",)), "n") == ""
    assert store.failure_text(FakeConn(('{"message": 5}',)), "n") == "5"
