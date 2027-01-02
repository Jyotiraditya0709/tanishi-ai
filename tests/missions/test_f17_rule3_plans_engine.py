"""F17 rule 3: tanishi.plans.engine (PlanRunner): the unmet-objective rounds, starting claimed tasks, looking an effect up
before acting, the done-check's memory of a refusal and the writing down of refusals. The runner's own machinery is
replaced by recorders where a test is about the decision, and the Core State is real where it is about what is written."""
import asyncio
import json
import types

import f17r3_kit as kit
import pytest

from tanishi import capabilities
from tanishi.missions.store import connect, dumps
from tanishi.plans import engine
from tanishi.plans import store as plan_store
from tanishi.tools.registry import ToolRegistry


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    kit.fresh_db(tmp_path, monkeypatch)
    c = connect()
    yield c
    c.close()


@pytest.fixture
def runner():
    r = engine.PlanRunner(ToolRegistry())
    yield r
    r._brain_pool.shutdown(wait=False)


# ---------------------------------------------------------------- the rounds after "every task is done"


def _drive_env(runner, monkeypatch, met=False, replies=(True,)):
    log = {"replan": [], "finish": []}
    script = list(replies)

    def replan(mid, why, ref):
        log["replan"].append((mid, why, ref))
        return script.pop(0) if len(script) > 1 else script[0]

    runner._stop = False
    monkeypatch.setattr(runner, "_pump", lambda: None)
    monkeypatch.setattr(runner, "_apply_pending_drops", lambda mid: None)
    monkeypatch.setattr(runner, "_next_trigger", lambda mid: None)
    monkeypatch.setattr(runner, "_reset_running", lambda mid: None)
    monkeypatch.setattr(runner, "_awaiting_lease", lambda mid: False)
    monkeypatch.setattr(runner, "_start_ready", lambda mid: None)
    monkeypatch.setattr(runner, "_recheck_pending", lambda mid: False)
    monkeypatch.setattr(runner, "_ready", lambda mid: [])
    monkeypatch.setattr(runner, "_current", lambda mid: [])
    monkeypatch.setattr(runner, "_objective_met", lambda mid: met)
    monkeypatch.setattr(runner, "_replan", replan)
    monkeypatch.setattr(runner, "_finish", lambda mid, state, reason=None, why="", **kw: log["finish"].append((state, reason, why)) or 99)
    return log


def test_a_met_objective_ends_the_mission_without_asking_the_brain(runner, monkeypatch):
    log = _drive_env(runner, monkeypatch, met=True)
    assert runner._drive("m1") == 99
    assert log == {"replan": [], "finish": [("succeeded", None, "")]}


def test_an_unmet_objective_is_put_to_the_brain_until_the_rounds_run_out(runner, monkeypatch):
    log = _drive_env(runner, monkeypatch, met=False, replies=(True,))
    runner.max_unmet = 2
    assert runner._drive("m1") == 99
    assert [(m, ref) for m, _w, ref in log["replan"]] == [("m1", "unmet:1"), ("m1", "unmet:2")]
    assert all(w == {"type": "objective_unmet", "missing": "the objective's done-check does not pass"} for _m, w, _r in log["replan"])
    assert log["finish"] == [("failed", "the objective's done-check does not pass",
                              "every task is done or dropped and the objective is not met")]


def test_a_brain_that_changes_nothing_ends_the_rounds_at_once(runner, monkeypatch):
    log = _drive_env(runner, monkeypatch, met=False, replies=(False,))
    runner.max_unmet = 5
    assert runner._drive("m1") == 99
    assert [ref for _m, _w, ref in log["replan"]] == ["unmet:1"]
    assert log["finish"][0][0] == "failed"


def test_an_objective_met_after_a_round_ends_the_mission(runner, monkeypatch):
    log = _drive_env(runner, monkeypatch, met=False, replies=(True,))
    answers = iter([False, False, True])
    monkeypatch.setattr(runner, "_objective_met", lambda mid: next(answers))
    runner.max_unmet = 8
    assert runner._drive("m1") == 99
    assert [ref for _m, _w, ref in log["replan"]] == ["unmet:1", "unmet:2"] and log["finish"] == [("succeeded", None, "")]


def test_the_default_rounds_are_three_and_the_replan_cap_twenty():
    assert engine.MAX_UNMET_ROUNDS == 3 and engine.MAX_REPLANS == 20 and engine.MAX_ASKS == 5 and engine.MAX_CLAIMS == 3
    assert (engine.EXIT_OK, engine.EXIT_FAILED, engine.EXIT_USAGE, engine.EXIT_PAUSED) == (0, 1, 2, 5)
    assert engine.PlanRunner(ToolRegistry()).max_unmet == 3


# ---------------------------------------------------------------- starting the claimed tasks


class Steps:
    @staticmethod
    def make(ids, attempts=None, node_prefix="node"):
        attempts = attempts or [1] * len(ids)
        return [types.SimpleNamespace(id=i, node_id=f"{node_prefix}{i}", attempt=a, mission_id="m1", idem_key=f"k{i}")
                for i, a in zip(ids, attempts, strict=True)]


def _start_env(runner, conn, monkeypatch, claimed, carries=()):
    log = {"guard": [], "events": [], "fail": [], "look": [], "claim": [], "run": []}
    runner.conn = conn
    monkeypatch.setattr(runner, "_ready", lambda mid: [10, 20, 30, 40])
    monkeypatch.setattr(runner, "_claim_steps", lambda sids: log["claim"].append(list(sids)) or list(claimed))
    monkeypatch.setattr(runner, "_fail", lambda step, states, code, reason: log["fail"].append((step.id, states, code, reason)))
    monkeypatch.setattr(runner, "_guard", lambda step, sql, states, **kw: log["guard"].append((step.id, sql, states)))
    monkeypatch.setattr(runner, "_f12_event", lambda kind, payload, mid: log["events"].append((kind, payload, mid)))
    monkeypatch.setattr(runner, "_payload", lambda step, **kw: {"step": step.id})
    monkeypatch.setattr(runner, "_carries_effect", lambda step: step.id in carries)
    monkeypatch.setattr(runner, "_look_before_acting", lambda step: log["look"].append(step.id))
    monkeypatch.setattr(runner, "_node_check", lambda node: {"spec": node})

    def run(coro):
        coro.close()
        return f"future-{len(log['run'])}"

    monkeypatch.setattr(runner, "_run", lambda coro: log["run"].append(1) or run(coro))
    return log


def test_start_ready_claims_only_what_fits_in_parallel(runner, conn, monkeypatch):
    log = _start_env(runner, conn, monkeypatch, [])
    runner.max_parallel = 3
    runner.inflight = {"a": object()}
    runner._start_ready("m1")
    assert log["claim"] == [[10, 20]]
    runner.inflight = {"a": object(), "b": object(), "c": object()}
    log["claim"].clear()
    runner._start_ready("m1")
    assert log["claim"] == []  # no room: nothing is even looked at
    runner.inflight = {"a": object(), "b": object(), "c": object(), "d": object()}
    runner._start_ready("m1")
    assert log["claim"] == []
    assert log["events"] == [] and log["guard"] == []


def test_start_ready_writes_an_intent_for_each_claimed_task_and_starts_it(runner, conn, monkeypatch):
    claimed = Steps.make([10, 20])
    log = _start_env(runner, conn, monkeypatch, claimed)
    runner.max_parallel = 4
    runner._start_ready("m1")
    assert log["guard"] == [(s.id, "state='intent', heartbeat_ms=:now, lease_until_ms=:now + :ttl", ("claimed",)) for s in claimed]
    assert log["events"] == [("step_intent", {"step": s.id}, "m1") for s in claimed]
    assert set(runner.inflight) == {"node10", "node20"} and log["fail"] == [] and log["look"] == []
    fl = runner.inflight["node10"]
    assert fl.node == "node10" and fl.step is claimed[0] and fl.kind == "act" and fl.future == "future-1"


def test_a_task_claimed_more_than_three_times_fails_and_the_others_still_start(runner, conn, monkeypatch):
    claimed = Steps.make([10, 20, 30, 40], attempts=[3, 4, 1, 9])
    log = _start_env(runner, conn, monkeypatch, claimed)
    runner.max_parallel = 4
    runner._start_ready("m1")
    assert log["fail"] == [(20, ("claimed",), "retries_exhausted", "the outcome stayed unknown after several acts"),
                           (40, ("claimed",), "retries_exhausted", "the outcome stayed unknown after several acts")]
    assert [g[0] for g in log["guard"]] == [10, 30] and set(runner.inflight) == {"node10", "node30"}


def test_a_task_whose_effect_may_already_be_done_is_looked_up_and_the_others_still_start(runner, conn, monkeypatch):
    claimed = Steps.make([10, 20, 30])
    log = _start_env(runner, conn, monkeypatch, claimed, carries=(10,))
    runner.max_parallel = 4
    runner._start_ready("m1")
    assert log["look"] == [10] and set(runner.inflight) == {"node20", "node30"}
    assert [g[0] for g in log["guard"]] == [10, 20, 30]  # every one has its intent written first


def test_nothing_claimed_writes_nothing(runner, conn, monkeypatch):
    log = _start_env(runner, conn, monkeypatch, [])
    runner.max_parallel = 4
    runner._start_ready("m1")
    assert log["claim"] == [[10, 20, 30, 40]] and log["events"] == [] and runner.inflight == {}


# ---------------------------------------------------------------- looking before acting


def _one_task(conn, monkeypatch, cap="eff.do"):
    from tanishi.capabilities import core as capcore
    from tanishi.core_state import l3

    monkeypatch.setitem(capcore._contracts, cap, l3.CapabilityContract(
        name=cap, version=1, tool_name=cap.replace(".", "_"), adapter="fake", description="d", args_schema={"type": "object"},
        timeout_s=5, permission=l3.Permission.ALONE, cost=l3.CostEstimate(), retry=l3.RetryPolicy(max_attempts=1),
        idempotency=l3.Idempotency.LOOKUP, has_lookup=True, verify="v", personal=False, migrated=l3.MigrationStatus.CONTRACT,
        updated_at=l3.now_iso()))
    mid = kit.new_mission(conn, personal=False)
    reply = {"tasks": [{"key": "t1", "title": "t1", "capability": cap, "args": {"a": 1},
                        "done_check": {"capability": "chk.do", "args": {}, "expect": {"ok": True}}}],
             "projects": [], "objective_check": {"capability": "chk.do", "args": {}, "expect": {"ok": True}}}
    tasks, _ = plan_store.write_plan(conn, mid, reply, "claude-plan", "m")
    row = conn.execute("SELECT * FROM mission_steps WHERE mission_id=?", (mid,)).fetchone()
    step = types.SimpleNamespace(id=row["id"], node_id=tasks["t1"], idem_key=row["idem_key"], mission_id=mid)
    return mid, step


def test_a_step_is_checked_for_a_carried_effect_only_once_per_run(runner, conn, monkeypatch):
    runner.conn = conn
    mid, step = _one_task(conn, monkeypatch)
    kit.add_event(conn, mid, "step_key_inherited", {"mission_id": mid, "step_key": step.idem_key, "inherits": "first", "from_step": 1})
    assert runner._carries_effect(step) is True
    runner._prechecked.add(step.id)
    assert runner._carries_effect(step) is False
    other = types.SimpleNamespace(id=step.id + 1, idem_key="unrelated")
    assert runner._carries_effect(other) is False


def test_looking_before_acting_marks_the_step_and_resolves_the_unknown(runner, monkeypatch):
    seen = []
    monkeypatch.setattr(runner, "_after_unknown", lambda step: seen.append(step.id))
    runner._look_before_acting(types.SimpleNamespace(id=7))
    assert runner._prechecked == {7} and seen == [7]


@pytest.mark.parametrize("after,node_state,paused", [
    ("ready", "planned", False), ("paused", "running", True), ("done", "running", False), ("unknown", "running", False),
    ("failed", "running", False)])
def test_after_an_unknown_outcome_the_step_is_looked_up_and_its_task_follows(runner, conn, monkeypatch, after, node_state, paused):
    runner.conn = conn
    _mid, step = _one_task(conn, monkeypatch)
    conn.execute("UPDATE plan_nodes SET state='running' WHERE goal_id=?", (step.node_id,))
    order = []
    monkeypatch.setattr(runner, "_to_unknown", lambda s: order.append("unknown"))

    def resolve(s):
        order.append("resolve")
        if after == "done":
            conn.execute("UPDATE mission_steps SET state='done', verification='{\"ok\": true}' WHERE id=?", (s.id,))
        elif after == "failed":
            conn.execute("UPDATE mission_steps SET state='failed' WHERE id=?", (s.id,))
        else:
            conn.execute("UPDATE mission_steps SET state=? WHERE id=?", (after, s.id))

    monkeypatch.setattr(runner, "_resolve", resolve)
    runner._after_unknown(step)
    assert order == ["unknown", "resolve"] and runner._paused is paused
    assert conn.execute("SELECT state FROM plan_nodes WHERE goal_id=?", (step.node_id,)).fetchone()[0] == node_state


# ---------------------------------------------------------------- the done-check and the Warden's refusals


class Res:
    def __init__(self, status="ok", kind=None, output=None, verification=None):
        self.status, self.failure_kind, self.output, self.verification = status, kind, output, verification


@pytest.fixture
def calls(monkeypatch):
    log = []
    box = {"results": [Res(output='{"ok": true}')]}

    async def fake_call(registry, name, args, **kw):
        log.append((registry, name, args, kw))
        r = box["results"]
        return r.pop(0) if len(r) > 1 else r[0]

    monkeypatch.setattr(capabilities, "call", fake_call)
    return log, box


def check(runner, spec, mid="m1", step_id=5):
    return asyncio.run(runner._check(spec, mid, step_id))


def test_a_check_passes_when_every_expected_key_matches(runner, calls):
    log, box = calls
    spec = {"capability": "chk.do", "args": {"a": 1, "b": [2]}, "expect": {"ok": True}}
    box["results"] = [Res(output='{"ok": true, "more": 1}')]
    assert check(runner, spec) == (True, {"status": "ok"})
    [(registry, name, args, kw)] = log
    assert registry is runner.registry and name == "chk.do" and args == {"a": 1, "b": [2]} and args is not spec["args"]
    assert kw == {"mission_id": "m1", "step_id": 5}


def test_a_check_sends_no_arguments_when_the_spec_names_none(runner, calls):
    log, _box = calls
    assert check(runner, {"capability": "chk.do", "expect": {"ok": True}}) == (True, {"status": "ok"})
    assert check(runner, {"capability": "chk.do", "args": None, "expect": {"ok": True}}) == (True, {"status": "ok"})
    assert [c[2] for c in log] == [{}, {}]


def test_a_check_says_what_was_wrong_or_missing(runner, calls):
    _log, box = calls
    spec = {"capability": "chk.do", "args": {}, "expect": {"ok": True, "n": 2, "gone": 1}}
    box["results"] = [Res(output='{"ok": false, "n": 2}')]
    assert check(runner, spec) == (False, {"status": "ok", "unexpected": {"ok": False, "gone": "<missing>"}})


def test_a_check_that_expects_nothing_never_passes(runner, calls):
    _log, _box = calls
    assert check(runner, {"capability": "chk.do", "args": {}, "expect": {}}) == (
        False, {"status": "ok", "unexpected": "the done-check expects nothing"})
    assert check(runner, {"capability": "chk.do", "args": {}}) == (False, {"status": "ok", "unexpected": "the done-check expects nothing"})


def test_a_check_whose_call_did_not_succeed_fails_with_the_reason(runner, calls):
    _log, box = calls
    box["results"] = [Res("failed", "bad_status")]
    assert check(runner, {"capability": "chk.do", "args": {}, "expect": {"ok": True}}) == (
        False, {"status": "failed", "failure_kind": "bad_status"})
    assert runner._denied_calls == set() and runner._denied_new == []


def test_a_check_the_warden_refused_is_remembered_and_never_sent_again(runner, calls):
    log, box = calls
    box["results"] = [Res("refused", "denied")]
    spec = {"capability": "chk.do", "args": {"b": 2, "a": 1}, "expect": {"ok": True}}
    assert check(runner, spec) == (False, {"status": "refused", "failure_kind": "denied"})
    assert runner._denied_calls == {("chk.do", dumps({"a": 1, "b": 2}))}
    assert runner._denied_new == [("chk.do", {"b": 2, "a": 1})]
    again = check(runner, {"capability": "chk.do", "args": {"a": 1, "b": 2}, "expect": {"ok": True}})
    assert again == (False, {"status": "refused", "failure_kind": "denied", "note": "the Warden refused this check before"})
    assert len(log) == 1  # the second one never reached the Warden
    assert len(runner._denied_new) == 1


def test_only_the_same_capability_with_the_same_arguments_is_the_same_refusal(runner, calls):
    log, box = calls
    box["results"] = [Res("refused", "denied"), Res(output='{"ok": true}')]
    assert check(runner, {"capability": "chk.do", "args": {"a": 1}, "expect": {"ok": True}})[0] is False
    assert check(runner, {"capability": "chk.do", "args": {"a": 2}, "expect": {"ok": True}})[0] is True
    assert check(runner, {"capability": "chk.other", "args": {"a": 1}, "expect": {"ok": True}})[0] is True
    assert len(log) == 3


def test_a_refusal_for_bad_arguments_is_not_a_refusal_by_the_warden(runner, calls):
    log, box = calls
    box["results"] = [Res("refused", "invalid_args")]
    spec = {"capability": "chk.do", "args": {"a": 1}, "expect": {"ok": True}}
    assert check(runner, spec) == (False, {"status": "refused", "failure_kind": "invalid_args"})
    assert runner._denied_calls == set() and runner._denied_new == []
    check(runner, spec)
    assert len(log) == 2  # asked again


def test_a_refusal_that_the_warden_made_is_known_from_before_the_run(runner, calls):
    log, _box = calls
    runner._denied_calls = {("chk.do", dumps({"a": 1}))}
    assert check(runner, {"capability": "chk.do", "args": {"a": 1}, "expect": {"ok": True}})[1]["note"] == \
        "the Warden refused this check before"
    assert log == []


# ---------------------------------------------------------------- writing the refusals down


def test_refusals_are_written_down_in_the_order_they_were_made(runner, conn):
    runner.conn = conn
    mid = kit.new_mission(conn)
    runner.obj = {"id": mid}
    runner._denied_new = [("chk.a", {"x": 1}), ("chk.b", {"y": 2}), ("chk.c", {})]
    runner._write_down_denials()
    assert runner._denied_new == []
    rows = [json.loads(r[0]) for r in conn.execute("SELECT payload FROM events WHERE session_id=? AND kind='call_denied' ORDER BY id", (mid,))]
    assert [r["capability"] for r in rows] == ["chk.a", "chk.b", "chk.c"]
    assert rows[0]["args"] == dumps({"x": 1})


def test_refusals_are_kept_until_there_is_an_objective_to_note_them_on(runner, conn):
    runner.conn = conn
    runner._denied_new = [("chk.a", {})]
    runner._write_down_denials()  # no objective yet
    assert runner._denied_new == [("chk.a", {})]
    runner.obj = {}
    runner._write_down_denials()
    assert runner._denied_new == [("chk.a", {})]
    runner.obj = {"id": ""}
    runner._write_down_denials()
    assert runner._denied_new == [("chk.a", {})]


def test_a_refusal_that_cannot_be_noted_does_not_stop_the_others(runner, conn, monkeypatch):
    runner.conn = conn
    runner.obj = {"id": "m9"}
    seen = []

    def note(c, mid, cap, args):
        seen.append(cap)
        if cap == "chk.a":
            raise RuntimeError("log is down")

    monkeypatch.setattr(plan_store, "note_denied", note)
    runner._denied_new = [("chk.a", {}), ("chk.b", {})]
    runner._write_down_denials()
    assert seen == ["chk.a", "chk.b"] and runner._denied_new == []


def test_pumping_writes_the_refusals_down_first(runner, conn):
    runner.conn = conn
    mid = kit.new_mission(conn)
    runner.obj = {"id": mid}
    runner._denied_new = [("chk.a", {})]
    runner._pump()
    assert runner._denied_new == [] and conn.execute(
        "SELECT count(*) FROM events WHERE kind='call_denied' AND session_id=?", (mid,)).fetchone()[0] == 1
