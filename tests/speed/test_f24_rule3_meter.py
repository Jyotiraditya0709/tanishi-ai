"""F24 rule 3: direct tests for tanishi.speed.meter (latency and cost rows, mission rows and final state), on a temporary
Core State database. No brain, no tool server."""
from __future__ import annotations

import inspect
import json
import typing

import pytest

from tanishi.capabilities import store
from tanishi.core_state import l3
from tanishi.speed import meter  # tanishi.speed.meter
from tanishi.speed.brain import BrainCall, Usage
from tanishi.speed.runner import MissionRun, ToolRec
from tanishi.speed.workload import Mission


def _mission(mid="M-1"):
    return Mission(mid, f"objective of {mid}", ("look", "sub"))


def _call(mid, t0, t1, model="sonnet", usage=None, cost=0.0):
    return BrainCall(mid, model, t0, t1, usage or Usage(), {"a": 1}, cost)


def _tool(t0, t1, *, read_only, ok=True, name=None):
    return ToolRec(name or ("look" if read_only else "sub"), {}, t0, t1, ok, read_only, "sonnet")


def _db_rows(sql, *args):
    conn = store.connect()
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


# ------------------------------------------------------------------ mission_latency_ms


def test_latency_is_none_for_a_mission_that_did_nothing():
    assert meter.mission_latency_ms(MissionRun(_mission())) is None


def test_latency_of_a_mission_that_only_asked_the_brain_runs_to_the_last_call():
    run = MissionRun(_mission())
    run.calls += [_call("M-1", 1.0, 1.25), _call("M-1", 1.5, 2.0)]
    assert run.tools == []
    assert meter.mission_latency_ms(run) == 1000.0  # no submit: from the first request to the last thing that ended


def test_latency_of_a_mission_that_only_used_tools_counts_too():
    run = MissionRun(_mission())
    run.tools.append(_tool(10.0, 10.5, read_only=True))
    assert meter.mission_latency_ms(run) == 500.0


def test_latency_ends_at_the_end_of_the_submit_not_the_last_event():
    run = MissionRun(_mission())
    run.calls += [_call("M-1", 1.0, 1.1), _call("M-1", 1.4, 9.0)]
    run.tools += [_tool(1.1, 1.3, read_only=True), _tool(1.5, 1.75, read_only=False)]
    # the submit ended at 1.75; the last brain call (a "done" answer) ended later and does not count
    assert meter.mission_latency_ms(run) == pytest.approx(750.0)
    assert meter.mission_latency_ms(run) == (1.75 - 1.0) * 1000.0


def test_latency_begins_at_the_earliest_request_of_any_kind():
    run = MissionRun(_mission())
    run.calls.append(_call("M-1", 5.0, 5.5))
    run.tools += [_tool(4.0, 4.5, read_only=True), _tool(6.0, 7.0, read_only=False)]
    assert meter.mission_latency_ms(run) == 3000.0


def test_latency_never_goes_negative():
    run = MissionRun(_mission())
    run.calls.append(_call("M-1", 5.0, 2.0))  # an end before the start: clamped, exactly 0.0
    out = meter.mission_latency_ms(run)
    assert out == 0.0 and isinstance(out, float)


def test_latency_is_in_milliseconds():
    run = MissionRun(_mission())
    run.calls.append(_call("M-1", 0.0, 0.001))
    assert meter.mission_latency_ms(run) == pytest.approx(1.0)
    run2 = MissionRun(_mission())
    run2.tools.append(_tool(2.0, 2.0, read_only=False))
    assert meter.mission_latency_ms(run2) == 0.0


# ------------------------------------------------------------------ _rows


def _rows_for(runs, **kw):
    args = {"arm": "caching", "seed": 3, "label": "test", "workload": "wl"}
    args.update(kw)
    return meter._rows(runs, **args)


def test_rows_one_latency_row_per_call_with_the_token_counts_as_returned():
    run = MissionRun(_mission())
    run.calls.append(_call("M-1", 1.0, 1.5, model="haiku", usage=Usage(1, 2, 3, 4), cost=0.5))
    run.tools.append(_tool(1.5, 2.0, read_only=False))
    rows = _rows_for([run])
    calls = [r for r in rows if r.subject_kind == "call"]
    assert len(calls) == 1
    c = calls[0]
    assert (c.entry, c.metric, c.unit, c.brain) == ("F24", "latency_ms", "ms", l3.CLAUDE_PLAN)
    assert c.value == 500.0
    assert c.meta == {"mission_id": "M-1", "model": "haiku", "input_tokens": 1, "cache_creation_input_tokens": 2,
                      "cache_read_input_tokens": 3, "output_tokens": 4}
    assert (c.workload, c.arm, c.seed, c.label) == ("wl", "caching", 3, l3.MeasurementLabel.TEST)
    assert len(c.subject_id) == 32 and c.ts


def test_rows_call_rows_have_distinct_subject_ids():
    run = MissionRun(_mission())
    run.calls += [_call("M-1", 0.0, 1.0), _call("M-1", 1.0, 2.0)]
    ids = [r.subject_id for r in _rows_for([run]) if r.subject_kind == "call"]
    assert len(ids) == 2 and ids[0] != ids[1]


def test_rows_a_mission_has_a_latency_row_and_a_cost_row():
    run = MissionRun(_mission("M-7"))
    run.calls += [_call("M-7", 1.0, 2.0, cost=0.25), _call("M-7", 2.0, 3.0, cost=0.5)]
    run.tools += [_tool(1.0, 1.5, read_only=True), _tool(2.0, 4.0, read_only=False)]
    rows = _rows_for([run], arm="none", seed=9, label="heldout", workload="w2")
    lat = [r for r in rows if r.subject_kind == "mission" and r.metric == "latency_ms"]
    cost = [r for r in rows if r.subject_kind == "mission" and r.metric == "cost_usd"]
    assert len(lat) == 1 and len(cost) == 1 and len(rows) == 4
    assert lat[0].subject_id == "M-7" and lat[0].value == 3000.0 and lat[0].unit == "ms"
    assert lat[0].meta == {"brain_calls": 2, "tool_calls": 2}
    assert cost[0].subject_id == "M-7" and cost[0].value == 0.75 and cost[0].unit == "usd"
    assert cost[0].meta is None and cost[0].brain is None
    for r in (lat[0], cost[0]):
        assert (r.entry, r.workload, r.arm, r.seed, r.label) == ("F24", "w2", "none", 9, l3.MeasurementLabel.HELDOUT)
        assert r.brain is None


def test_rows_a_mission_that_never_reached_the_brain_still_has_a_cost_row_of_zero():
    run = MissionRun(_mission("M-0"))
    rows = _rows_for([run])
    assert len(rows) == 1
    r = rows[0]
    assert (r.metric, r.subject_kind, r.subject_id, r.value, r.unit) == ("cost_usd", "mission", "M-0", 0.0, "usd")
    assert _rows_for([]) == []


def test_rows_two_missions_keep_their_own_rows_in_order():
    a, b = MissionRun(_mission("A")), MissionRun(_mission("B"))
    a.calls.append(_call("A", 0.0, 1.0))
    b.calls.append(_call("B", 0.0, 2.0))
    rows = _rows_for([a, b])
    assert [(r.subject_kind, r.metric) for r in rows] == [
        ("call", "latency_ms"), ("mission", "latency_ms"), ("mission", "cost_usd"),
        ("call", "latency_ms"), ("mission", "latency_ms"), ("mission", "cost_usd")]
    assert [r.meta["mission_id"] for r in rows if r.subject_kind == "call"] == ["A", "B"]


def test_rows_rejects_a_label_that_is_not_one_of_the_five():
    with pytest.raises(ValueError):
        _rows_for([MissionRun(_mission())], label="nonsense")


# ------------------------------------------------------------------ write


def test_write_emits_each_rows_event_first_and_stores_the_event_id():
    run = MissionRun(_mission("M-9"))
    run.calls.append(_call("M-9", 1.0, 2.0, usage=Usage(5, 0, 0, 1), cost=0.1))
    run.tools.append(_tool(1.0, 1.5, read_only=False))
    meter.ensure_missions([run.mission], label="test")
    n = meter.write([run], arm="parallel", seed=4, label="test", workload="wl")
    assert n == 3
    rows = _db_rows("SELECT subject_kind, metric, value, unit, arm, seed, label, brain, workload, event_id, entry "
                    "FROM measurements ORDER BY id")
    assert [(r[0], r[1]) for r in rows] == [("call", "latency_ms"), ("mission", "latency_ms"), ("mission", "cost_usd")]
    assert all(r[4] == "parallel" and r[5] == 4 and r[6] == "test" and r[8] == "wl" and r[10] == "F24" for r in rows)
    assert rows[0][7] == "claude-plan" and rows[1][7] is None
    ev = _db_rows("SELECT id, kind, actor, session_id, payload FROM events WHERE kind = 'measurement' ORDER BY id")
    assert len(ev) == 3
    assert [r[9] for r in rows] == [e[0] for e in ev]  # each row points at its own event, in order
    assert all(e[2] == "l3.f24" for e in ev)
    assert [e[3] for e in ev] == ["M-9", "M-9", "M-9"]  # the call row's session is its mission, not the call's uuid
    payload = json.loads(ev[2][4])
    assert payload["metric"] == "cost_usd" and payload["subject_id"] == "M-9" and payload["value"] == 0.1
    assert json.loads(ev[0][4])["meta"]["output_tokens"] == 1


def test_write_of_nothing_writes_nothing():
    assert meter.write([], arm="none", seed=0, label="test", workload="w") == 0
    assert _db_rows("SELECT COUNT(*) FROM measurements")[0][0] == 0


def test_write_keyword_only_signatures():
    for fn in (meter.write, meter._rows, meter.ensure_missions):
        kinds = {n: p.kind for n, p in inspect.signature(fn).parameters.items()}
        assert kinds[next(iter(kinds))] is not inspect.Parameter.KEYWORD_ONLY
        assert all(k is inspect.Parameter.KEYWORD_ONLY for n, k in kinds.items() if n not in ("runs", "missions"))
    with pytest.raises(TypeError):
        meter.write([], "none", 0, "test", "w")  # type: ignore[misc]
    with pytest.raises(TypeError):
        meter.ensure_missions([], "test")  # type: ignore[misc]


def test_meter_annotations_evaluate():
    # `from __future__ import annotations`: a broken annotation only shows when it is evaluated
    assert typing.get_type_hints(meter.mission_latency_ms)["return"] == typing.Optional[float]  # noqa: UP045
    assert typing.get_type_hints(meter._rows)["return"] == list[l3.Measurement]
    assert typing.get_type_hints(meter.write)["return"] is int
    assert typing.get_type_hints(meter._with_event)["event_id"] is int
    assert typing.get_type_hints(meter.finish_mission)["return"] is type(None)
    assert meter.ENTRY == "F24" and meter.ACTOR == "l3.f24"


def test_with_event_returns_a_copy_carrying_the_event_id():
    r = l3.Measurement(ts="t", entry="F24", metric="m", value=1.0, unit="u", label=l3.MeasurementLabel.TEST)
    r2 = meter._with_event(r, 42)
    assert r2.event_id == 42 and r.event_id is None and r2.metric == "m"


# ------------------------------------------------------------------ ensure_missions


def test_ensure_missions_adds_a_running_row_per_mission_once():
    ms = [_mission("A"), _mission("B")]
    meter.ensure_missions(ms, label="heldout")
    conn = store.connect()
    try:
        a = l3.get(conn, l3.Mission, "A")
        b = l3.get(conn, l3.Mission, "B")
    finally:
        conn.close()
    assert a.objective == "objective of A" and b.objective == "objective of B"
    assert a.owner == l3.Owner.TANISHI and a.origin == l3.MissionOrigin.HELDOUT
    assert a.state == l3.MissionState.RUNNING and a.started_at == a.created_at == a.updated_at
    # a second call leaves an existing row alone
    meter.ensure_missions([Mission("A", "changed", ("look",))], label="test")
    conn = store.connect()
    try:
        again = l3.get(conn, l3.Mission, "A")
        n = conn.execute("SELECT COUNT(*) FROM missions").fetchone()[0]
    finally:
        conn.close()
    assert again.objective == "objective of A" and again.origin == l3.MissionOrigin.HELDOUT and n == 2


@pytest.mark.parametrize("label,origin", [("heldout", "heldout"), ("rehearsal", "rehearsal"), ("test", "test"),
                                          ("real", "test"), ("pilot", "test")])
def test_ensure_missions_origin_follows_the_label(label, origin):
    meter.ensure_missions([_mission("O")], label=label)
    assert _db_rows("SELECT origin FROM missions WHERE id = 'O'") == [(origin,)]


# ------------------------------------------------------------------ finish_mission


def _state_of(mid):
    return _db_rows("SELECT state, report, finished_at, updated_at FROM missions WHERE id = ?", mid)[0]


def _state_events(mid):
    return [json.loads(r[0]) for r in _db_rows(
        "SELECT payload FROM events WHERE kind = 'mission_state' AND session_id = ? ORDER BY id", mid)]


def test_finish_a_delivered_mission_is_succeeded_without_a_report():
    run = MissionRun(_mission("S1"))
    run.effect_attempted = run.effect_ok = True
    run.tools.append(_tool(0.0, 1.0, read_only=False))
    meter.ensure_missions([run.mission], label="test")
    meter.finish_mission(run)
    state, report, finished, updated = _state_of("S1")
    assert state == "succeeded" and report is None and finished == updated and finished
    assert _state_events("S1") == [{"mission_id": "S1", "from": "running", "to": "succeeded", "pause_code": None,
                                    "reason": "delivered and verified"}]
    actor = _db_rows("SELECT actor FROM events WHERE kind = 'mission_state'")
    assert actor == [("l3.f24",)]


def test_finish_a_mission_that_made_no_delivery_fails_and_says_why():
    run = MissionRun(_mission("F1"))
    run.tools.append(_tool(0.0, 1.0, read_only=True, name="look"))
    run.tools.append(_tool(1.0, 2.0, read_only=True, name="look2"))
    meter.ensure_missions([run.mission], label="test")
    meter.finish_mission(run)
    state, report, finished, _ = _state_of("F1")
    assert state == "failed" and finished
    assert json.loads(report) == {"did": ["look", "look2"], "not_done": ["deliver"], "why": "no delivery was made"}
    ev = _state_events("F1")
    assert ev[0]["to"] == "failed" and ev[0]["reason"] == "no delivery was made" and ev[0]["from"] == "running"


def test_finish_a_delivery_that_was_not_confirmed_says_so():
    run = MissionRun(_mission("F2"))
    run.effect_attempted = True
    meter.ensure_missions([run.mission], label="test")
    meter.finish_mission(run)
    assert json.loads(_state_of("F2")[1]) == {"did": [], "not_done": ["deliver"],
                                              "why": "the delivery was not confirmed"}
    assert _state_events("F2")[0]["reason"] == "the delivery was not confirmed"


def test_finish_an_error_is_the_reason_over_the_default_words():
    run = MissionRun(_mission("F3"))
    run.effect_attempted = True
    run.error = "brain error: boom"
    meter.ensure_missions([run.mission], label="test")
    meter.finish_mission(run)
    assert json.loads(_state_of("F3")[1])["why"] == "brain error: boom"
    assert _state_events("F3")[0]["reason"] == "brain error: boom"


def test_finish_clips_the_event_reason_to_300_characters_but_not_the_report():
    run = MissionRun(_mission("F4"))
    run.error = "x" * 450
    meter.ensure_missions([run.mission], label="test")
    meter.finish_mission(run)
    assert _state_events("F4")[0]["reason"] == "x" * 300
    assert json.loads(_state_of("F4")[1])["why"] == "x" * 450


def test_finish_only_touches_its_own_mission():
    a, b = MissionRun(_mission("A")), MissionRun(_mission("B"))
    meter.ensure_missions([a.mission, b.mission], label="test")
    meter.finish_mission(a)
    assert _state_of("A")[0] == "failed"
    assert _db_rows("SELECT state, finished_at FROM missions WHERE id = 'B'") == [("running", None)]
