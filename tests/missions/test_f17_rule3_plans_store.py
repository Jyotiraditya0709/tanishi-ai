"""F17 rule 3: tanishi.plans.store (what the plan layer writes and reads back): the step's brain and model, effect identity
and key inheritance, refusal memory, replans, the snapshot the brain sees and the stored result of a done task."""
import json
import typing

import f17r3_kit as kit
import pytest

from tanishi.capabilities import core as capcore
from tanishi.core_state import l3
from tanishi.missions import hands
from tanishi.missions.store import connect, dumps, tx
from tanishi.plans import store

OBJ_CHECK = {"capability": "chk.do", "args": {}, "expect": {"ok": True}}


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    kit.fresh_db(tmp_path, monkeypatch)
    c = connect()
    yield c
    c.close()


def contract(name, idem=l3.Idempotency.LOOKUP, personal=False, version=3):
    return l3.CapabilityContract(
        name=name, version=version, tool_name=name.replace(".", "_"), adapter="fake", description="d", args_schema={"type": "object"},
        timeout_s=5, permission=l3.Permission.ALONE, cost=l3.CostEstimate(), retry=l3.RetryPolicy(max_attempts=1),
        idempotency=idem, has_lookup=True, verify="v", personal=personal, migrated=l3.MigrationStatus.CONTRACT,
        updated_at=l3.now_iso())


@pytest.fixture
def contracts(monkeypatch):
    monkeypatch.setitem(capcore._contracts, "eff.do", contract("eff.do"))
    monkeypatch.setitem(capcore._contracts, "eff.other", contract("eff.other"))
    monkeypatch.setitem(capcore._contracts, "read.it", contract("read.it", l3.Idempotency.PURE))
    monkeypatch.setitem(capcore._contracts, "priv.do", contract("priv.do", personal=True))


def task(key, cap="eff.do", args=None, **kw):
    return {"key": key, "title": kw.pop("title", key), "capability": cap, "args": {"a": 1} if args is None else args,
            "done_check": {"capability": "chk.do", "args": {}, "expect": {"ok": True}}, **kw}


def plan(conn, mid, tasks, brain="claude-plan", model="m1", projects=()):
    reply = {"tasks": tasks, "projects": list(projects), "objective_check": OBJ_CHECK}
    return store.write_plan(conn, mid, reply, brain, model)


def replan(conn, mid, tasks, keys, projects=None, brain="claude-plan", model="m1", why=None, ref="r1", drop=()):
    return store.apply_replan(conn, mid, {"tasks": tasks, "drop": list(drop)}, keys=keys, projects=projects or {}, brain=brain,
                              why=why or {"type": "task_failed"}, ref=ref, model=model)


def mission(conn):
    return kit.new_mission(conn, personal=False)


def steps(conn, mid):
    return conn.execute("SELECT * FROM mission_steps WHERE mission_id=? ORDER BY seq", (mid,)).fetchall()


def set_step(conn, step_id, state, error=None, attempt=None, output=None):
    cols, vals = ["state=?"], [state]
    if state == "done":
        cols.append("verification=?")
        vals.append('{"ok": true}')
    if error is not None:
        cols.append("error=?")
        vals.append(json.dumps(error))
    if attempt is not None:
        cols.append("attempt=?")
        vals.append(attempt)
    if output is not None:
        cols.append("output=?")
        vals.append(output if isinstance(output, str) else json.dumps(output))
    conn.execute(f"UPDATE mission_steps SET {', '.join(cols)} WHERE id=?", (*vals, step_id))


def inherited(conn, mid):
    return [json.loads(r[0]) for r in conn.execute(
        "SELECT payload FROM events WHERE session_id=? AND kind='step_key_inherited' ORDER BY id", (mid,))]


# ---------------------------------------------------------------- the first plan and what each step records


def test_write_plan_stores_version_one_and_the_check_before_any_act(conn, contracts):
    mid = mission(conn)
    tasks, projects = plan(conn, mid, [task("t1"), task("t2", depends_on=["t1"])])
    assert set(tasks) == {"t1", "t2"} and projects == {}
    assert [r["plan_version"] for r in conn.execute("SELECT plan_version FROM plan_nodes WHERE mission_id=?", (mid,))] == [1, 1]
    m = conn.execute("SELECT plan_version, done_check FROM missions WHERE id=?", (mid,)).fetchone()
    assert m["plan_version"] == 1 and json.loads(m["done_check"])["spec"] == OBJ_CHECK
    [ev] = conn.execute("SELECT payload FROM events WHERE session_id=? AND kind='plan_written'", (mid,)).fetchall()
    p = json.loads(ev[0])
    assert p["plan_version"] == 1 and p["brain"] == "claude-plan" and p["nodes"] == tasks
    assert p["objective_check"] == {"capability": "chk.do", "args": {}, "expect": {"ok": True}}
    deps = conn.execute("SELECT node_id, depends_on FROM plan_deps").fetchall()
    assert [(d[0], d[1]) for d in deps] == [(tasks["t2"], tasks["t1"])]
    assert store.load_keys(conn, mid) == (tasks, {})


def test_a_step_on_a_non_personal_contract_records_the_plan_brain_and_model(conn, contracts):
    mid = mission(conn)
    plan(conn, mid, [task("t1")], brain=l3.CLAUDE_PLAN, model="opus-x")
    [s] = steps(conn, mid)
    assert (s["brain"], s["model"], s["personal"], s["contract_version"]) == ("claude-plan", "opus-x", 0, 3)
    assert json.loads(s["input"]) == {"a": 1} and s["state"] == "ready" and s["seq"] == 0


def test_a_step_on_a_personal_contract_never_names_the_plan_brain(conn, contracts):
    mid = mission(conn)
    plan(conn, mid, [task("t1", cap="priv.do")], brain=l3.CLAUDE_PLAN, model="opus-x")
    [s] = steps(conn, mid)
    assert (s["brain"], s["model"], s["personal"], s["contract_version"]) == (None, None, 1, 3)


def test_a_step_on_a_local_brain_keeps_it_even_when_personal(conn, contracts):
    mid = mission(conn)
    plan(conn, mid, [task("t1", cap="priv.do"), task("t2")], brain="ollama:gemma3:4b", model="g4")
    a, b = steps(conn, mid)
    assert (a["brain"], a["model"], a["personal"]) == ("ollama:gemma3:4b", "g4", 1)
    assert (b["brain"], b["model"], b["personal"]) == ("ollama:gemma3:4b", "g4", 0)


def test_a_capability_without_a_contract_is_personal_and_has_no_contract_version(conn):
    mid = mission(conn)
    plan(conn, mid, [task("t1", cap="nobody.knows")], brain="ollama:x", model="m")
    [s] = steps(conn, mid)
    assert (s["personal"], s["contract_version"], s["brain"], s["model"]) == (1, None, "ollama:x", "m")
    mid2 = mission(conn)
    plan(conn, mid2, [task("t1", cap="nobody.knows")], brain=l3.CLAUDE_PLAN)
    [s2] = steps(conn, mid2)
    assert (s2["brain"], s2["model"], s2["personal"]) == (None, None, 1)


def test_a_plan_with_no_brain_has_no_model_on_its_steps(conn, contracts):
    mid = mission(conn)
    plan(conn, mid, [task("t1")], brain=None, model="ignored")
    [s] = steps(conn, mid)
    assert (s["brain"], s["model"]) == (None, None)


def test_tasks_of_a_project_hang_under_it_and_sequence_numbers_follow_on(conn, contracts):
    mid = mission(conn)
    tasks, projects = plan(conn, mid, [task("t1", project="p1"), task("t2"), task("t3", project="nope")],
                           projects=[{"key": "p1", "title": "Phase one", "deadline": "2030-01-01", "commitment": "c"}])
    assert [s["seq"] for s in steps(conn, mid)] == [0, 1, 2]
    root = conn.execute("SELECT goal_id FROM missions WHERE id=?", (mid,)).fetchone()[0]
    parents = {k: conn.execute("SELECT parent_id FROM goals WHERE id=?", (v,)).fetchone()[0] for k, v in tasks.items()}
    assert parents == {"t1": projects["p1"], "t2": root, "t3": root}
    pn = conn.execute("SELECT deadline_at, commitment, kind, state FROM plan_nodes WHERE goal_id=?", (projects["p1"],)).fetchone()
    assert tuple(pn) == ("2030-01-01", "c", "project", "planned")
    assert conn.execute("SELECT title FROM goals WHERE id=?", (projects["p1"],)).fetchone()[0] == "Phase one"


def test_the_signatures_of_the_store_evaluate():
    for fn in (store._add, store.write_plan, store.apply_replan, store.mark_handled, store.snapshot, store.task_result):
        typing.get_type_hints(fn, vars(store))
    assert store.RESULT_CLIP == 4000 and store.ACTOR == "l3.f16"


# ---------------------------------------------------------------- effect identity


def test_effective_key_is_the_key_itself_unless_an_event_says_it_inherits(conn):
    mid = mission(conn)
    assert store.effective_key(conn, "k2") == "k2" and store.inherits(conn, "k2") is False
    kit.add_event(conn, mid, "step_key_inherited", {"mission_id": mid, "step_key": "k2", "inherits": "k1", "from_step": 1})
    assert store.effective_key(conn, "k2") == "k1" and store.inherits(conn, "k2") is True
    assert store.effective_key(conn, "k1") == "k1" and store.inherits(conn, "k1") is False
    kit.add_event(conn, mid, "step_key_inherited", {"mission_id": mid, "step_key": "k2", "inherits": "k0", "from_step": 1})
    assert store.effective_key(conn, "k2") == "k0"  # the newest


def test_the_same_effect_ignores_how_it_is_looked_up_but_not_what_it_is():
    same = store._same_effect
    assert same({"url": "u", "json": {"a": 1}}, {"url": "u", "json": {"a": 1}, "lookup_query": {"r": 1}, "match": ["x"],
                                                  "listing_url": "l", "submit": "Go"}) is True
    assert same({"url": "u", "json": {"a": 1}}, {"url": "u", "json": {"a": 2}}) is False
    assert same({"url": "u"}, {"url": "v"}) is False
    assert same(None, {}) is True and same({}, None) is True
    assert same({"a": 1}, {"a": 1, "b": 2}) is False
    assert store._NOT_THE_EFFECT == ("lookup_query", "match", "listing_url", "submit")


@pytest.mark.parametrize("row,want", [
    ({"state": "ready", "error": None, "attempt": 0}, False),
    ({"state": "dropped", "error": None, "attempt": 5}, False),
    ({"state": "done", "error": None, "attempt": 0}, True),
    ({"state": "unknown", "error": None, "attempt": 0}, True),
    ({"state": "claimed", "error": None, "attempt": 0}, True),
    ({"state": "intent", "error": None, "attempt": 0}, True),
    ({"state": "paused", "error": None, "attempt": 0}, True),
    ({"state": "failed", "error": None, "attempt": 1}, True),
    ({"state": "failed", "error": None, "attempt": 0}, False),
    ({"state": "failed", "error": None, "attempt": None}, False),
    ({"state": "failed", "error": '{"kind": "warden_denied"}', "attempt": 2}, False),
    ({"state": "failed", "error": '{"kind": "retries_exhausted"}', "attempt": 2}, True),
    ({"state": "failed", "error": '{"kind": "verify_failed"}', "attempt": 0}, False),
    ({"state": "failed", "error": "{}", "attempt": 3}, True),
    ({"state": "failed", "error": "", "attempt": 3}, True),
    ({"state": "failed", "error": "{not json", "attempt": 1}, True),
    ({"state": "failed", "error": "{not json", "attempt": 0}, False),
])
def test_may_have_acted(row, want):
    assert store._may_have_acted(row) is want


def _first_step_done(conn, mid, state="done", **kw):
    [s] = steps(conn, mid)
    set_step(conn, s["id"], state, **kw)
    return s


def test_a_replacement_of_an_effect_that_may_have_happened_carries_the_first_key(conn, contracts):
    mid = mission(conn)
    tasks, _ = plan(conn, mid, [task("t1", args={"url": "u", "json": {"a": 1}})])
    first = _first_step_done(conn, mid, "unknown")
    done = replan(conn, mid, [task("t2", args={"url": "u", "json": {"a": 1}, "lookup_query": {"r": "x"}, "submit": "go"})],
                  tasks)
    assert set(done["nodes"]) == {"t2"}
    [ev] = inherited(conn, mid)
    second = steps(conn, mid)[1]
    assert ev == {"mission_id": mid, "step_key": second["idem_key"], "inherits": first["idem_key"], "from_step": first["id"]}
    assert store.effective_key(conn, second["idem_key"]) == first["idem_key"]


@pytest.mark.parametrize("state,kw,carries", [
    ("done", {}, True), ("unknown", {}, True), ("claimed", {}, True), ("intent", {}, True), ("paused", {}, True),
    ("failed", {"error": {"kind": "retries_exhausted"}, "attempt": 1}, True),
    ("failed", {"error": {"kind": "warden_denied"}, "attempt": 1}, False),
    ("failed", {"attempt": 0}, False),
    ("ready", {}, False), ("dropped", {}, False),
])
def test_only_an_earlier_step_that_may_have_acted_passes_its_key_on(conn, contracts, state, kw, carries):
    mid = mission(conn)
    tasks, _ = plan(conn, mid, [task("t1")])
    _first_step_done(conn, mid, state, **kw)
    replan(conn, mid, [task("t2")], tasks)
    assert len(inherited(conn, mid)) == (1 if carries else 0)


def test_a_different_effect_or_capability_does_not_inherit(conn, contracts):
    mid = mission(conn)
    tasks, _ = plan(conn, mid, [task("t1", args={"a": 1})])
    _first_step_done(conn, mid, "done")
    replan(conn, mid, [task("t2", args={"a": 2}), task("t3", cap="eff.other", args={"a": 1})], tasks)
    assert inherited(conn, mid) == []


def test_a_read_only_capability_never_inherits(conn, contracts):
    mid = mission(conn)
    tasks, _ = plan(conn, mid, [task("t1", cap="read.it")])
    _first_step_done(conn, mid, "done")
    replan(conn, mid, [task("t2", cap="read.it")], tasks)
    assert inherited(conn, mid) == []


def test_a_capability_with_no_contract_never_inherits_and_does_not_stop_the_others(conn, contracts):
    mid = mission(conn)
    tasks, _ = plan(conn, mid, [task("t1", cap="nobody.knows"), task("t2", cap="eff.do")])
    for s in steps(conn, mid):
        set_step(conn, s["id"], "done")
    replan(conn, mid, [task("t3", cap="nobody.knows"), task("t4", cap="read.it"), task("t5", cap="eff.do")], tasks)
    ev = inherited(conn, mid)
    assert len(ev) == 1  # only the effect task: the one with no contract and the read-only one are passed over
    fifth = [s for s in steps(conn, mid) if s["capability"] == "eff.do"][-1]
    assert ev[0]["step_key"] == fifth["idem_key"]


def test_the_first_matching_step_is_the_one_inherited_from_and_only_once(conn, contracts):
    mid = mission(conn)
    tasks, _ = plan(conn, mid, [task("t1"), task("t2", title="t2b")])
    a, b = steps(conn, mid)
    set_step(conn, a["id"], "done")
    set_step(conn, b["id"], "done")
    replan(conn, mid, [task("t3", title="third")], tasks)
    [ev] = inherited(conn, mid)
    assert ev["from_step"] == a["id"] and ev["inherits"] == a["idem_key"]


def test_a_step_that_did_not_match_does_not_stop_the_search_for_one_that_did(conn, contracts):
    mid = mission(conn)
    tasks, _ = plan(conn, mid, [task("t1", args={"a": 9}), task("t2", args={"a": 1})])
    a, b = steps(conn, mid)
    set_step(conn, a["id"], "done")
    set_step(conn, b["id"], "done")
    replan(conn, mid, [task("t3", args={"a": 1})], tasks)
    [ev] = inherited(conn, mid)
    assert ev["from_step"] == b["id"]


def test_a_step_that_never_acted_does_not_stop_the_search_for_one_that_did(conn, contracts):
    mid = mission(conn)
    tasks, _ = plan(conn, mid, [task("t1", title="x"), task("t2", title="y")])
    a, b = steps(conn, mid)
    set_step(conn, a["id"], "ready")
    set_step(conn, b["id"], "done")
    replan(conn, mid, [task("t3", title="z")], tasks)
    [ev] = inherited(conn, mid)
    assert ev["from_step"] == b["id"]


def test_a_chain_of_replacements_keeps_the_very_first_key(conn, contracts):
    mid = mission(conn)
    tasks, _ = plan(conn, mid, [task("t1")])
    first = _first_step_done(conn, mid, "unknown")
    done = replan(conn, mid, [task("t2", title="second")], tasks, ref="r1")
    second = steps(conn, mid)[1]
    set_step(conn, second["id"], "unknown")
    keys = {**tasks, **done["nodes"]}
    replan(conn, mid, [task("t3", title="third")], keys, ref="r2")
    third = steps(conn, mid)[2]
    assert store.effective_key(conn, third["idem_key"]) == first["idem_key"]


def test_inherit_keys_directly_skips_a_task_without_a_step(conn, contracts):
    mid = mission(conn)
    plan(conn, mid, [task("t1")])
    _first_step_done(conn, mid, "done")
    with tx(conn):
        store._inherit_keys(conn, mid, [task("ghost")], {})
        store._inherit_keys(conn, mid, [task("ghost")], {"ghost": "no-such-node"})
    assert inherited(conn, mid) == []


# ---------------------------------------------------------------- refusal memory


def test_a_call_the_warden_refused_is_remembered_from_the_failed_step(conn, contracts):
    mid = mission(conn)
    plan(conn, mid, [task("t1", args={"x": 1, "y": 2})])
    [s] = steps(conn, mid)
    assert store.was_denied(conn, mid, "eff.do", {"x": 1, "y": 2}) is False
    set_step(conn, s["id"], "failed", error={"kind": "warden_denied", "message": "no"})
    assert store.was_denied(conn, mid, "eff.do", {"x": 1, "y": 2}) is True
    assert store.was_denied(conn, mid, "eff.do", {"y": 2, "x": 1}) is True  # the order of keys is not a difference
    assert store.was_denied(conn, mid, "eff.do", {"x": 1}) is False
    assert store.was_denied(conn, mid, "eff.other", {"x": 1, "y": 2}) is False
    assert store.was_denied(conn, "another-mission", "eff.do", {"x": 1, "y": 2}) is False
    assert store._was_denied is store.was_denied


def test_a_failed_step_that_was_not_a_refusal_is_not_a_memory_of_one(conn, contracts):
    mid = mission(conn)
    plan(conn, mid, [task("t1", args={"x": 1}), task("t2", args={"x": 2}), task("t3", args={"x": 3})])
    a, b, c = steps(conn, mid)
    set_step(conn, a["id"], "failed", error={"kind": "verify_failed"})
    set_step(conn, b["id"], "done")
    conn.execute("UPDATE mission_steps SET state='failed', error=NULL WHERE id=?", (c["id"],))
    for x in (1, 2, 3):
        assert store.was_denied(conn, mid, "eff.do", {"x": x}) is False


def test_a_refused_step_of_the_same_kind_but_other_arguments_is_no_memory(conn, contracts):
    mid = mission(conn)
    plan(conn, mid, [task("t1", args={"x": 1}), task("t2", args={"x": 2})])
    a, b = steps(conn, mid)
    set_step(conn, a["id"], "failed", error={"kind": "warden_denied"})
    set_step(conn, b["id"], "failed", error={"kind": "verify_failed"})
    assert store.was_denied(conn, mid, "eff.do", {"x": 1}) is True
    assert store.was_denied(conn, mid, "eff.do", {"x": 2}) is False


def test_a_refused_check_is_written_down_and_read_back(conn):
    mid = mission(conn)
    assert store.denied_checks(conn, mid) == set()
    store.note_denied(conn, mid, "chk.do", {"b": 2, "a": 1})
    store.note_denied(conn, mid, "other.chk", {})
    assert store.denied_checks(conn, mid) == {("chk.do", dumps({"a": 1, "b": 2})), ("other.chk", "{}")}
    assert store.was_denied(conn, mid, "chk.do", {"a": 1, "b": 2}) is True
    assert store.was_denied(conn, mid, "chk.do", {"a": 1}) is False
    assert store.was_denied(conn, mid, "other.chk", {"z": 1}) is False
    assert store.was_denied(conn, mid, "third.chk", {}) is False
    assert store.was_denied(conn, "elsewhere", "chk.do", {"a": 1, "b": 2}) is False
    [ev] = [json.loads(r[0]) for r in conn.execute("SELECT payload FROM events WHERE kind='call_denied' AND session_id=? "
                                                  "ORDER BY id LIMIT 1", (mid,))]
    assert ev == {"mission_id": mid, "capability": "chk.do", "args": dumps({"b": 2, "a": 1})}


def test_a_refused_check_of_another_capability_with_the_same_arguments_is_not_a_match(conn):
    mid = mission(conn)
    store.note_denied(conn, mid, "chk.do", {"a": 1})
    assert store.was_denied(conn, mid, "chk.other", {"a": 1}) is False
    assert store.was_denied(conn, mid, "chk.do", {"a": 2}) is False


# ---------------------------------------------------------------- replans


def test_a_replanned_task_the_warden_already_refused_is_not_sent_again_and_the_rest_are(conn, contracts):
    mid = mission(conn)
    tasks, _ = plan(conn, mid, [task("t1", args={"x": 1})])
    [s] = steps(conn, mid)
    set_step(conn, s["id"], "failed", error={"kind": "warden_denied"})
    done = replan(conn, mid, [task("t2", args={"x": 1}), task("t3", args={"x": 3}, title="third")], tasks)
    assert set(done["nodes"]) == {"t3"}  # the refused call is skipped, and the one after it still goes in
    assert [json.loads(x["input"]) for x in steps(conn, mid)] == [{"x": 1}, {"x": 3}]


def test_a_refused_replacement_does_not_drop_the_task_it_would_have_replaced(conn, contracts):
    mid = mission(conn)
    tasks, _ = plan(conn, mid, [task("t1", args={"x": 1}), task("t2", args={"x": 2})])
    a, _b = steps(conn, mid)
    store.note_denied(conn, mid, "eff.do", {"x": 5})
    done = replan(conn, mid, [task("t1", args={"x": 5})], tasks)
    assert done["applied"] is False and done["nodes"] == {}
    states = {r[0]: r[1] for r in conn.execute("SELECT goal_id, state FROM plan_nodes WHERE mission_id=?", (mid,))}
    assert states[tasks["t1"]] == "planned" and a["state"] == "ready"


def test_apply_replan_reports_what_it_did_and_marks_the_trigger_handled(conn, contracts):
    mid = mission(conn)
    tasks, _ = plan(conn, mid, [task("t1")])
    done = replan(conn, mid, [task("t2", title="second")], tasks, ref="info:7", why={"type": "information", "text": "secret words"})
    assert done["applied"] is True and set(done["nodes"]) == {"t2"} and done["dropped"] == []
    assert store.handled_refs(conn, mid) == {"info:7": True}
    [ev] = conn.execute("SELECT payload FROM events WHERE session_id=? AND kind='plan_replanned'", (mid,)).fetchall()
    p = json.loads(ev[0])
    assert p["from_version"] == 1 and p["to_version"] == 2 and p["why"] == {"type": "information", "chars": 12}
    assert conn.execute("SELECT plan_version FROM missions WHERE id=?", (mid,)).fetchone()[0] == 2
    none = replan(conn, mid, [], {**tasks, **done["nodes"]}, ref="info:8")
    assert none["applied"] is False and store.handled_refs(conn, mid)["info:8"] is False
    assert conn.execute("SELECT plan_version FROM missions WHERE id=?", (mid,)).fetchone()[0] == 2


def test_public_why_names_information_by_its_length_only():
    assert store.public_why({"type": "information", "text": "abc"}) == {"type": "information", "chars": 3}
    assert store.public_why({"type": "information"}) == {"type": "information", "chars": 0}
    why = {"type": "task_failed", "task": "t1", "error": "boom"}
    assert store.public_why(why) is why


# ---------------------------------------------------------------- the snapshot and a done task's result


def test_the_snapshot_shows_each_task_with_its_state_its_error_its_reason_and_its_result(conn, contracts):
    mid = mission(conn)
    tasks, _ = plan(conn, mid, [task("done1"), task("done2"), task("bad"), task("gone"), task("wait")])
    a, b, c, d, e = steps(conn, mid)
    set_step(conn, a["id"], "done", output={"tea": "Sencha"})
    set_step(conn, b["id"], "done")  # done, but no stored output
    set_step(conn, c["id"], "failed", error={"kind": "bad_status", "message": "HTTP 500"})
    conn.execute("UPDATE plan_nodes SET state='done' WHERE goal_id IN (?,?)", (tasks["done1"], tasks["done2"]))
    conn.execute("UPDATE plan_nodes SET state='failed' WHERE goal_id=?", (tasks["bad"],))
    conn.execute("UPDATE plan_nodes SET state='dropped', drop_reason='not needed' WHERE goal_id=?", (tasks["gone"],))
    snap = store.snapshot(conn, mid, tasks)
    assert snap["objective_check"] == OBJ_CHECK
    by = {t["key"]: t for t in snap["tasks"]}
    assert by["done1"]["status"] == "done" and by["done1"]["result"] == {"tea": "Sencha"}
    assert by["done2"]["status"] == "done" and "result" not in by["done2"]
    assert by["bad"]["status"] == "failed" and by["bad"]["error"] == "HTTP 500" and "result" not in by["bad"]
    assert by["gone"]["status"] == "dropped" and by["gone"]["drop_reason"] == "not needed" and "error" not in by["gone"]
    assert by["wait"]["status"] == "pending" and not ({"result", "error", "drop_reason"} & set(by["wait"]))
    assert by["wait"]["capability"] == "eff.do" and by["wait"]["args"] == {"a": 1} and by["wait"]["depends_on"] == []
    assert by["wait"]["done_check"] == {"capability": "chk.do", "args": {}, "expect": {"ok": True}} and by["wait"]["title"] == "wait"
    assert d and e


def test_a_running_task_is_running_in_the_snapshot_and_carries_no_result(conn, contracts):
    mid = mission(conn)
    tasks, _ = plan(conn, mid, [task("t1")])
    [s] = steps(conn, mid)
    set_step(conn, s["id"], "unknown", output={"x": 1})
    conn.execute("UPDATE plan_nodes SET state='running' WHERE goal_id=?", (tasks["t1"],))
    [t] = store.snapshot(conn, mid, tasks)["tasks"]
    assert t["status"] == "running" and "result" not in t


def test_the_snapshot_of_a_mission_without_a_check_has_none(conn):
    mid = mission(conn)
    assert store.snapshot(conn, mid, {}) == {"objective_check": None, "tasks": []}
    assert store.snapshot(conn, "nope", {}) == {"objective_check": None, "tasks": []}


def _done_task(conn, state="done", output=None, **kw):
    mid = mission(conn)
    tasks, _ = plan(conn, mid, [task("t1")])
    [s] = steps(conn, mid)
    set_step(conn, s["id"], state, output=output, **kw)
    return mid, tasks["t1"], s


def test_task_result_is_the_stored_output_of_the_done_step(conn, contracts):
    _mid, node, _s = _done_task(conn, "done", {"b": 1, "a": "é"})
    assert store.task_result(conn, node) == {"b": 1, "a": "é"}
    assert store.task_result(conn, "nope") is None


def test_task_result_is_none_without_a_done_step_or_without_an_output(conn, contracts):
    _mid, node, _s = _done_task(conn, "unknown", {"x": 1})
    assert store.task_result(conn, node) is None  # an output that was never committed is not a result
    _mid, node, _s = _done_task(conn, "done", None)
    assert store.task_result(conn, node) is None  # done, with no output at all
    mid = mission(conn)
    tasks, _ = plan(conn, mid, [task("t1")])
    assert store.task_result(conn, tasks["t1"]) is None


def test_task_result_of_a_task_with_two_steps_is_the_newest_done_one(conn, contracts):
    mid = mission(conn)
    tasks, _ = plan(conn, mid, [task("t1")])
    [first] = steps(conn, mid)
    set_step(conn, first["id"], "done", output={"n": 1})
    conn.execute("INSERT INTO mission_steps(mission_id, seq, node_id, capability, input, output, verification, idem_key, state, "
                 "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                 (mid, 9, tasks["t1"], "eff.do", "{}", '{"n": 2}', '{"ok": true}', "later-key", "done", "2027-01-01", "2027-01-01"))
    assert store.task_result(conn, tasks["t1"]) == {"n": 2}


def _result_of_size(conn, target):
    """A done task whose stored output is `target` characters long as sorted, not ASCII-escaped, JSON."""
    overhead = len(json.dumps({"k": ""}, ensure_ascii=False, sort_keys=True))
    out = {"k": "é" * (target - overhead)}
    assert len(json.dumps(out, ensure_ascii=False, sort_keys=True)) == target
    _mid, node, _s = _done_task(conn, "done", out)
    return node, out


def test_task_result_is_clipped_only_past_4000_characters(conn, contracts):
    for size in (3999, 4000):
        node, out = _result_of_size(conn, size)
        assert store.task_result(conn, node) == out
    node, out = _result_of_size(conn, 4001)
    got = store.task_result(conn, node)
    assert set(got) == {"clipped"} and got["clipped"] == json.dumps(out, ensure_ascii=False, sort_keys=True)[:4000]
    assert len(got["clipped"]) == 4000 and "é" in got["clipped"]


def test_a_clipped_result_is_cut_from_the_sorted_text(conn, contracts):
    _mid, node, _s = _done_task(conn, "done", {"b": "x", "a": "y" * 5000})
    got = store.task_result(conn, node)
    assert got["clipped"].startswith('{"a": "yyyy') and len(got["clipped"]) == 4000


def test_failure_text_is_the_message_of_the_latest_error(conn, contracts):
    mid = mission(conn)
    tasks, _ = plan(conn, mid, [task("t1")])
    [s] = steps(conn, mid)
    assert store.failure_text(conn, tasks["t1"]) == ""
    set_step(conn, s["id"], "failed", error={"kind": "x", "message": "first"})
    assert store.failure_text(conn, tasks["t1"]) == "first"
    set_step(conn, s["id"], "failed", error={"kind": "x"})
    assert store.failure_text(conn, tasks["t1"]) == ""


def test_the_brain_keys_survive_a_round_trip_through_the_log(conn, contracts):
    mid = mission(conn)
    tasks, _ = plan(conn, mid, [task("rotate-token"), task("t-é")])
    assert store.load_keys(conn, mid)[0] == tasks
    assert store.dec_key(store.enc_key("rotate-token")) == "rotate-token" and store.dec_key("-") == "" and store.enc_key("") == "-"
    assert hands is not None


class FlakyJson:
    """The json module, except that reading one given text raises ValueError (a column that the schema should keep clean)."""

    def __init__(self, bad):
        self.bad = bad

    def loads(self, text, *a, **k):
        if text == self.bad:
            raise ValueError("Expecting value")
        return json.loads(text, *a, **k)

    def __getattr__(self, name):
        return getattr(json, name)


def test_an_earlier_step_whose_arguments_cannot_be_read_is_passed_over(conn, contracts, monkeypatch):
    mid = mission(conn)
    tasks, _ = plan(conn, mid, [task("t1", args={"a": 7}), task("t2", args={"a": 1}, title="second")])
    a, b = steps(conn, mid)
    set_step(conn, a["id"], "done")
    set_step(conn, b["id"], "done")
    monkeypatch.setattr(store, "json", FlakyJson(a["input"]))
    replan(conn, mid, [task("t3", args={"a": 1}, title="third")], tasks)
    [ev] = inherited(conn, mid)
    assert ev["from_step"] == b["id"]  # the unreadable one was skipped, and the search went on to the next


def test_a_failed_step_whose_error_cannot_be_read_is_passed_over_by_the_refusal_memory(conn, contracts, monkeypatch):
    mid = mission(conn)
    plan(conn, mid, [task("t1", args={"x": 1}), task("t2", args={"x": 1}, title="second")])
    a, b = steps(conn, mid)
    set_step(conn, a["id"], "failed", error={"kind": "other", "message": "unreadable"})
    set_step(conn, b["id"], "failed", error={"kind": "warden_denied"})
    unreadable = conn.execute("SELECT error FROM mission_steps WHERE id=?", (a["id"],)).fetchone()[0]
    monkeypatch.setattr(store, "json", FlakyJson(unreadable))
    assert store.was_denied(conn, mid, "eff.do", {"x": 1}) is True  # the second step still counts


def test_a_stored_output_that_cannot_be_read_is_no_result(conn, contracts, monkeypatch):
    _mid, node, s = _done_task(conn, "done", {"tea": "Sencha"})
    assert store.task_result(conn, node) == {"tea": "Sencha"}
    monkeypatch.setattr(store, "json", FlakyJson(conn.execute("SELECT output FROM mission_steps WHERE id=?", (s["id"],)).fetchone()[0]))
    assert store.task_result(conn, node) is None
