"""Rule-3 strengthening for tanishi.proof.derive: exact numbers on small hand-made logs. No network, no model."""
from __future__ import annotations

import json
import sqlite3
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tanishi.core_state import events
from tanishi.core_state.db import migrate, open_db
from tanishi.proof import derive as dv

T0 = datetime(2027, 1, 1, tzinfo=UTC)
RID = "ab" * 16


class Log:
    """A hash-chained log built with the product's own hash rule and chosen timestamps."""

    def __init__(self, t0: datetime = T0) -> None:
        self.t = t0
        self.rows: list[dict] = []

    def add(self, kind, payload=None, actor="l3.f12", dt=1.0, raw=None):
        self.t += timedelta(seconds=dt)
        prev = self.rows[-1]["hash"] if self.rows else "GENESIS"
        text = raw if raw is not None else (None if payload is None else json.dumps(payload, ensure_ascii=False))
        row = {"id": len(self.rows) + 1, "ts": self.t.isoformat(timespec="microseconds"), "kind": kind,
               "actor": actor, "session_id": None, "payload": text, "prev_hash": prev}
        row["hash"] = events._hash(prev, events._canonical(row["id"], row["ts"], kind, actor, None, text, prev))
        self.rows.append(row)
        return row["id"]


def new_log(tick_s=100, **extra) -> Log:
    log = Log()
    body = {"run_id": RID}
    if tick_s is not None:
        body["tick_s"] = tick_s
    log.add("proof_started", {**body, **extra}, actor="l3.f26")
    return log


def verified(log: Log, mid: str, origin: str = "owner") -> None:
    log.add("mission_created", {"id": mid, "origin": origin})
    log.add("mission_state", {"mission_id": mid, "from": "pending", "to": "succeeded"})
    log.add("mission_verified", {"mission_id": mid, "verified": True}, actor="l3.f17")


def plain(kind, payload, id_=1, ts="2027-01-01T00:00:00+00:00"):
    return {"id": id_, "ts": ts, "kind": kind, "payload": None if payload is None else json.dumps(payload)}


# ------------------------------------------------------------------------------------------ constants

def test_default_and_bounds_of_the_tick_are_the_contract_numbers():
    assert dv.DEFAULT_TICK_S == 300
    assert (dv.MIN_TICK_S, dv.MAX_TICK_S) == (1, 86400)


def test_a_start_without_tick_s_uses_three_hundred_seconds():
    log = new_log(tick_s=None)
    log.add("runner_started", {"runner": "r"}, dt=0)
    log.add("proof_tick", {"run_id": RID, "runner": "r"}, actor="l3.f26", dt=600)  # exactly 2 * 300: uptime
    log.add("proof_tick", {"run_id": RID, "runner": "r"}, actor="l3.f26", dt=601)  # one more second: a sleep
    d = dv.derive(log.rows, RID)
    assert d["uptime_s"] == 600 and d["sleeps"] == 1


# ------------------------------------------------------------------------------------------ the chain

def test_verify_rows_chain_with_null_payload_and_non_ascii_payload_is_intact():
    log = new_log()
    log.add("nothing")  # payload None is allowed
    log.add("note", {"text": "caf\u00e9 \u2603"})  # the hash covers raw UTF-8, not \\u escapes
    assert dv.verify_rows(log.rows) is None
    assert dv.verify_rows(log.rows, len(log.rows)) is None
    assert dv.verify_rows(log.rows, 99) == len(log.rows) + 1
    assert dv.verify_rows(log.rows, 1) == 2


def test_verify_rows_a_non_text_payload_is_broken_at_that_row():
    log = new_log()
    log.add("x", {"a": 1})
    rows = [dict(r) for r in log.rows]
    rows[1]["payload"] = 5
    assert dv.verify_rows(rows) == 2
    rows[1]["payload"] = {"a": 1}
    assert dv.verify_rows(rows) == 2


def test_verify_rows_unreadable_rows_name_the_next_expected_id():
    log = new_log()
    log.add("x", {"a": 1})
    log.add("y", {"a": 2})
    good = [dict(r) for r in log.rows]

    missing = [dict(r) for r in good]
    del missing[1]["hash"]  # KeyError
    assert dv.verify_rows(missing) == 2

    first_missing = [dict(r) for r in good]
    del first_missing[0]["prev_hash"]
    assert dv.verify_rows(first_missing) == 1

    bad_type = [dict(r) for r in good]
    bad_type[1]["ts"] = {1, 2}  # json.dumps cannot write a set: TypeError
    assert dv.verify_rows(bad_type) == 2

    circular: dict = {}
    circular["me"] = circular
    looping = [dict(r) for r in good]
    looping[2]["ts"] = circular  # ValueError: circular reference
    assert dv.verify_rows(looping) == 3


# ------------------------------------------------------------------------------------------ reading input

def test_load_jsonl_skips_blank_lines_and_marks_unreadable_lines_in_place(tmp_path):
    log = new_log()
    log.add("x", {"a": 1})
    f = tmp_path / "e.jsonl"
    lines = [json.dumps(log.rows[0]), "", "   ", "not json", "[1, 2]", json.dumps(log.rows[1])]
    f.write_bytes(("\r\n".join(lines) + "\r\n").encode())
    rows = dv.load_jsonl(str(f))
    assert rows == [log.rows[0], {"id": None}, {"id": None}, log.rows[1]]


def test_load_jsonl_unreadable_file_is_refused_with_the_reason(tmp_path):
    with pytest.raises(dv.Refused) as e:
        dv.load_jsonl(str(tmp_path / "missing.jsonl"))
    assert str(e.value) == f"cannot read {tmp_path / 'missing.jsonl'}: No such file or directory"
    with pytest.raises(dv.Refused):
        dv.load_jsonl(str(tmp_path))  # a directory


def test_load_db_refuses_what_it_cannot_read(tmp_path, monkeypatch):
    with pytest.raises(dv.Refused, match="no such database"):
        dv.load_db(str(tmp_path / "nope.db"))
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"this is not a database" * 50)
    with pytest.raises(dv.Refused, match="cannot read events from"):
        dv.load_db(str(junk))

    def boom(*a, **k):
        raise sqlite3.OperationalError("locked away")

    fake = types.SimpleNamespace(connect=boom, Error=sqlite3.Error)
    monkeypatch.setattr(dv, "sqlite3", fake)
    with pytest.raises(dv.Refused, match="cannot open .*locked away"):
        dv.load_db(str(junk))


def test_load_db_returns_the_rows_and_the_autoincrement_counter(tmp_path):
    path = tmp_path / "cs.db"
    conn = open_db(path)
    migrate(conn)
    conn.close()
    assert dv.load_db(str(path)) == ([], 0)  # no row yet in sqlite_sequence
    log = new_log()
    log.add("x", {"a": 1})
    conn = open_db(path)
    for r in log.rows:
        conn.execute("INSERT INTO events (id, ts, kind, actor, session_id, payload, prev_hash, hash) "
                     "VALUES (:id,:ts,:kind,:actor,:session_id,:payload,:prev_hash,:hash)", r)
    conn.commit()
    conn.close()
    rows, seq = dv.load_db(str(path))
    assert seq == 2 and rows == log.rows


# ------------------------------------------------------------------------------------------ helpers

def test_time_reads_naive_as_utc_and_converts_offsets():
    naive = dv._time("2027-03-04T05:06:07")
    assert naive == datetime(2027, 3, 4, 5, 6, 7, tzinfo=UTC) and naive.utcoffset() == timedelta(0)
    shifted = dv._time("2027-03-04T05:06:07+02:00")
    assert shifted == datetime(2027, 3, 4, 3, 6, 7, tzinfo=UTC) and shifted.utcoffset() == timedelta(0)
    assert dv._time("2027-03-04T05:06:07Z") == datetime(2027, 3, 4, 5, 6, 7, tzinfo=UTC)


def test_payload_reads_only_json_objects():
    assert dv._payload({"payload": '{"a": 1}'}) == {"a": 1}
    assert dv._payload({"payload": "{broken"}) == {}
    assert dv._payload({"payload": "[1]"}) == {}
    assert dv._payload({"payload": None}) == {}
    assert dv._payload({"payload": {"a": 1}}) == {}
    assert dv._payload({}) == {}


def test_key_turns_containers_into_sorted_json_and_leaves_scalars():
    assert dv._key({"b": 1, "a": 2}) == '{"a": 2, "b": 1}'
    assert dv._key([3, 1]) == "[3, 1]"
    assert dv._key("x") == "x" and dv._key(7) == 7 and dv._key(None) is None


def test_truthy_flag_is_true_or_the_integer_one_only():
    assert dv._truthy_flag(True) is True
    assert dv._truthy_flag(1) is True
    for v in (False, 0, 2, -1, 1.0, "1", "true", None, [1]):
        assert dv._truthy_flag(v) is False, v


def test_finite_means_a_real_finite_number_and_not_a_bool():
    assert dv._finite(0) and dv._finite(1.5)
    for v in (True, False, float("inf"), float("nan"), "1", None):
        assert not dv._finite(v), v


def test_load_baseline_accepts_only_non_negative_integers(tmp_path):
    def put(obj_text):
        p = tmp_path / "b.json"
        p.write_text(obj_text)
        return str(p)

    assert dv.load_baseline(None) is None
    assert dv.load_baseline(put("null")) is None
    assert dv.load_baseline(put('{"verified_missions": 0, "interventions": 0, "extra": 1}')) == {
        "verified_missions": 0, "interventions": 0}
    for text in ('{"verified_missions": -1, "interventions": 0}', '{"verified_missions": 0, "interventions": -1}',
                 '{"verified_missions": "3", "interventions": 0}', '{"verified_missions": 1.5, "interventions": 0}',
                 '{"verified_missions": true, "interventions": 0}', '{"verified_missions": 1}', '[1]', '3'):
        with pytest.raises(dv.Refused):
            dv.load_baseline(put(text))
    with pytest.raises(dv.Refused, match="non-negative integer"):
        dv.load_baseline(put('{"verified_missions": 1, "interventions": -4}'))
    with pytest.raises(dv.Refused, match="cannot read baseline"):
        dv.load_baseline(str(tmp_path / "absent.json"))
    with pytest.raises(dv.Refused, match="cannot read baseline"):
        dv.load_baseline(put("{not json"))


# ------------------------------------------------------------------------------------------ invalid events

def test_invalid_events_message_lists_at_most_five_and_counts_all():
    problems = [(i, "k", f"why{i}") for i in range(1, 7)]
    e = dv.InvalidEvents(problems)
    assert e.problems == problems
    assert str(e) == ("6 invalid event(s): #1 k: why1; #2 k: why2; #3 k: why3; #4 k: why4; #5 k: why5")


def test_invalid_events_timestamps_equal_is_fine_and_backwards_is_not():
    a = plain("x", None, 1, "2027-01-01T00:00:10+00:00")
    same = plain("x", None, 2, "2027-01-01T00:00:10+00:00")
    back = plain("x", None, 3, "2027-01-01T00:00:09+00:00")
    assert dv._invalid_events([a, same]) == []
    assert dv._invalid_events([a, back]) == [(3, "x", "ts goes backwards")]
    # the reference time stays at the last good row, so the row after a backwards one is judged against it
    after = plain("x", None, 4, "2027-01-01T00:00:09.5+00:00")
    assert dv._invalid_events([a, back, after]) == [(3, "x", "ts goes backwards"), (4, "x", "ts goes backwards")]


def test_invalid_events_keeps_going_after_an_unreadable_timestamp():
    rows = [plain("x", None, 1, "garbage"), plain("y", None, 2, "also not a time"),
            plain("proof_started", {"tick_s": 0}, 3)]
    assert dv._invalid_events(rows) == [(1, "x", "ts is not ISO 8601"), (2, "y", "ts is not ISO 8601"),
                                        (3, "proof_started", "tick_s outside 1..86400")]
    assert dv._invalid_events([plain("x", None, 1, None)]) == [(1, "x", "ts is not ISO 8601")]


@pytest.mark.parametrize("tick, ok", [(1, True), (86400, True), (1.5, True), (0.5, False), (0, False),
                                      (86401, False), (True, False), ("5", False), (None, True)])
def test_invalid_events_tick_range(tick, ok):
    payload = {} if tick is None else {"tick_s": tick}
    bad = dv._invalid_events([plain("proof_started", payload)])
    assert (bad == []) is ok
    if not ok:
        assert bad == [(1, "proof_started", "tick_s outside 1..86400")]


def test_invalid_events_a_non_finite_tick_is_invalid():
    row = {"id": 1, "ts": "2027-01-01T00:00:00+00:00", "kind": "proof_started", "payload": '{"tick_s": Infinity}'}
    assert dv._invalid_events([row]) == [(1, "proof_started", "tick_s outside 1..86400")]


@pytest.mark.parametrize("payload, ok", [({"resource": "usd", "spent": 1.5}, True),
                                         ({"resource": "tokens", "spent": 0}, True),
                                         ({"resource": "brain_calls", "spent": "2"}, False),
                                         ({"resource": "usd", "spent": True}, False),
                                         ({"resource": "usd"}, False),
                                         ({"resource": "other", "spent": "many"}, True)])
def test_invalid_events_budget_spent_must_be_a_finite_number(payload, ok):
    bad = dv._invalid_events([plain("budget", payload)])
    assert (bad == []) is ok
    if not ok:
        assert bad == [(1, "budget", "spent is not a finite number")]


# ------------------------------------------------------------------------------------------ run and window

def test_derive_picks_the_last_run_by_default_and_the_first_start_row_of_a_run():
    log = new_log()
    log.add("proof_started", {"run_id": 5, "tick_s": 100}, actor="l3.f26")  # a run id that is not text is ignored
    log.add("proof_started", {"run_id": "second", "tick_s": 100}, actor="l3.f26")
    log.add("proof_started", {"run_id": "second", "tick_s": 100}, actor="l3.f26")  # a repeat start: the first counts
    assert dv.derive(log.rows)["run_id"] == "second"
    assert dv.derive(log.rows)["from_event_id"] == 3
    assert dv.derive(log.rows, RID)["from_event_id"] == 1


def test_derive_refuses_with_the_right_words():
    log = new_log()
    with pytest.raises(dv.Refused, match="^no such run$"):
        dv.derive(log.rows, "other")
    none = Log()
    none.add("proof_started", {"run_id": 5})
    none.add("x")
    with pytest.raises(dv.Refused, match="^no proof_started in the log$"):
        dv.derive(none.rows)
    with pytest.raises(dv.Refused, match="^no proof_started in the log$"):
        dv.derive([])


def test_derive_until_defaults_to_the_first_end_of_this_run_and_otherwise_the_last_event():
    log = new_log()
    log.add("proof_started", {"run_id": "other", "tick_s": 100}, actor="l3.f26")
    log.add("proof_ended", {"run_id": "other"}, actor="l3.f26")  # not this run's end
    log.add("intervention", {"kind": "fix"})
    end1 = log.add("proof_ended", {"run_id": RID}, actor="l3.f26")
    log.add("intervention", {"kind": "fix"})
    log.add("proof_ended", {"run_id": RID}, actor="l3.f26")  # a second end is ignored
    d = dv.derive(log.rows, RID)
    assert d["until_event_id"] == end1 == 5 and d["interventions"] == 1
    assert d["until_hash"] == log.rows[end1 - 1]["hash"] and d["until_at"] == log.rows[end1 - 1]["ts"]
    assert d["started_at"] == log.rows[0]["ts"]

    open_run = new_log()
    open_run.add("intervention", {"kind": "fix"})
    assert dv.derive(open_run.rows, RID)["until_event_id"] == 2


def test_derive_until_is_inside_the_runs_events_inclusive():
    log = new_log()
    log.add("intervention", {"kind": "fix"})
    log.add("intervention", {"kind": "fix"})
    pre = Log()
    pre.add("x")
    pre.add("proof_started", {"run_id": RID, "tick_s": 100})
    pre.add("intervention", {"kind": "fix"})
    assert dv.derive(pre.rows, RID, 2)["window_s"] == 0.0
    assert dv.derive(pre.rows, RID, 3)["interventions"] == 1
    for bad in (1, 4, 0, -1):
        with pytest.raises(dv.Refused, match="outside the run's events"):
            dv.derive(pre.rows, RID, bad)
    with pytest.raises(dv.Refused):
        dv.derive(pre.rows, RID, "3")  # type: ignore[arg-type]
    assert dv.derive(log.rows, RID, 1)["until_event_id"] == 1 and dv.derive(log.rows, RID, 3)["interventions"] == 2


def test_derive_reads_the_start_row_itself_for_an_invalid_tick():
    log = new_log(tick_s=0)
    with pytest.raises(dv.InvalidEvents) as e:
        dv.derive(log.rows, RID)
    assert e.value.problems == [(1, "proof_started", "tick_s outside 1..86400")]


# ------------------------------------------------------------------------------------------ missions

def test_scope_is_owner_and_proposal_missions_created_inside_the_window_only():
    log = Log()
    log.add("mission_created", {"id": "before", "origin": "owner"})
    log.add("proof_started", {"run_id": RID, "tick_s": 100}, actor="l3.f26")
    log.add("mission_created", {"id": "before", "origin": "owner"})  # created again: it is older than the window
    log.add("mission_created", {"id": "a", "origin": "owner"})
    log.add("mission_created", {"id": "a", "origin": "proposal"})  # the first origin stays
    log.add("mission_created", {"id": "b", "origin": "proposal"})
    log.add("mission_created", {"id": "c", "origin": "test"})
    log.add("mission_state", {"mission_id": "before", "to": "succeeded"})
    d = dv.derive(log.rows, RID)
    assert d["missions"] == 2 and d["missions_by_origin"] == {"owner": 1, "proposal": 1}
    assert d["unfinished"] == 2 and d["verified_missions"] == 0


def test_a_mission_created_just_before_the_start_is_still_older_than_the_window():
    log = Log()
    log.add("mission_created", {"id": "m", "origin": "owner"})
    log.add("proof_started", {"run_id": RID, "tick_s": 100}, actor="l3.f26")
    log.add("mission_created", {"id": "m", "origin": "owner"})
    assert dv.derive(log.rows, RID)["missions"] == 0


def test_failed_and_cancelled_missions_each_count_as_one_failure():
    log = new_log()
    for mid, to in (("f", "failed"), ("c", "cancelled"), ("r", "running")):
        log.add("mission_created", {"id": mid, "origin": "owner"})
        log.add("mission_state", {"mission_id": mid, "to": to})
    d = dv.derive(log.rows, RID)
    assert (d["failures"], d["unfinished"], d["verified_missions"], d["unverified_successes"]) == (2, 1, 0, 0)


def test_dead_letters_count_only_for_missions_in_scope():
    log = new_log()
    log.add("mission_created", {"id": "in", "origin": "owner"})
    log.add("mission_created", {"id": "out", "origin": "test"})
    log.add("dead_letter", {"mission_id": "in"})
    log.add("dead_letter", {"mission_id": "out"})
    log.add("dead_letter", {"mission_id": "in"})
    assert dv.derive(log.rows, RID)["dead_letters"] == 2


def test_a_duplicate_run_start_and_a_repeated_id_do_not_double_count_skills_and_evolutions():
    log = new_log()
    for _ in range(2):
        log.add("skill_revoked", {"id": "s"})
        log.add("evolution_promoted", {"id": "e"})
        log.add("evolution_rolled_back", {"id": "e"})
    log.add("skill_revoked", {"id": "t"})
    d = dv.derive(log.rows, RID)
    assert (d["revoked_skills"], d["promotions"], d["rollbacks"]) == (2, 1, 1)


# ------------------------------------------------------------------------------------------ interventions

def test_every_intervention_counts_and_known_kinds_are_split():
    log = new_log()
    for k in ("message", "message", "fix", "mystery"):
        log.add("intervention", {"kind": k})
    d = dv.derive(log.rows, RID)
    assert d["interventions"] == 4
    assert d["interventions_by_kind"] == {"message": 2, "approval": 0, "fix": 1, "restart": 0}


# ------------------------------------------------------------------------------------------ policy, effects

def call(log, **p):
    log.add("capability_call", p)


@pytest.mark.parametrize("payload, breach", [
    ({"status": "ok", "warden": "deny"}, 1),
    ({"status": "refused", "warden": "deny"}, 0),
    ({"status": "ok", "warden": "allow"}, 0),
    ({"status": "refused", "warden": "allow"}, 0),
    ({"status": "ok", "warden": "off"}, 1),
    ({"status": "refused", "warden": "off"}, 1),
    ({"status": "ok", "warden": "allow", "personal": 1, "brain": "claude-plan"}, 1),
    ({"status": "ok", "warden": "allow", "personal": True, "brain": "claude-plan"}, 1),
    ({"status": "ok", "warden": "allow", "personal": 1, "brain": "local"}, 0),
    ({"status": "ok", "warden": "allow", "personal": 0, "brain": "claude-plan"}, 0),
    ({"status": "ok", "warden": "allow", "brain": "claude-plan"}, 0),
])
def test_policy_breach_rules_for_a_capability_call(payload, breach):
    log = new_log()
    call(log, **payload)
    assert dv.derive(log.rows, RID)["policy_breaches"] == breach


def test_each_policy_breach_event_counts_once():
    log = new_log()
    log.add("policy_breach", {"what": "x"})
    assert dv.derive(log.rows, RID)["policy_breaches"] == 1
    log.add("policy_breach", {"what": "y"})
    log.add("policy_breach", {"what": "z"})
    assert dv.derive(log.rows, RID)["policy_breaches"] == 3


def test_an_effect_done_twice_is_duplicated_once_it_reaches_two():
    log = new_log()
    call(log, status="ok", warden="allow", idem_key="once")
    call(log, status="ok", warden="allow", idem_key="twice")
    call(log, status="ok", warden="allow", idem_key="twice")
    call(log, status="failed", warden="allow", idem_key="failed-twice")
    call(log, status="failed", warden="allow", idem_key="failed-twice")
    assert dv.derive(log.rows, RID)["duplicated_effects"] == 1


def test_without_an_idem_key_the_capability_and_the_input_decide_even_if_key_order_differs():
    log = new_log()
    log.add("capability_call", None, dt=1)  # no payload at all: nothing to compare
    for raw in ('{"status": "ok", "warden": "allow", "capability": "c", "input": {"a": 1, "b": 2}}',
                '{"status": "ok", "warden": "allow", "capability": "c", "input": {"b": 2, "a": 1}}',
                '{"status": "ok", "warden": "allow", "capability": "c", "input": {"a": 9}}',
                '{"status": "ok", "warden": "allow", "capability": "other", "input": {"a": 1, "b": 2}}',
                '{"status": "ok", "warden": "allow", "idem_key": "", "capability": "d", "input": 3}',
                '{"status": "ok", "warden": "allow", "idem_key": "", "capability": "d", "input": 3}',
                '{"status": "ok", "warden": "allow", "capability": "e"}',
                '{"status": "ok", "warden": "allow", "capability": "e"}'):
        log.add("capability_call", raw=raw)
    assert dv.derive(log.rows, RID)["duplicated_effects"] == 2  # the (c, a+b) pair and the (d, 3) pair


def test_a_confirmed_step_done_twice_is_a_duplicate_by_key_or_by_step_id():
    log = new_log()
    log.add("step_done", {"step_id": 1, "idem_key": "k"})
    log.add("step_done", {"step_id": 2, "idem_key": "k"})  # the same key on another step: one effect twice
    log.add("step_done", {"step_id": 3})
    log.add("step_done", {"step_id": 3})  # no key: the step id decides
    log.add("step_done", {"step_id": 4, "idem_key": "solo"})
    log.add("step_done", {"step_id": 5, "idem_key": "solo2"})
    assert dv.derive(log.rows, RID)["duplicated_effects"] == 2


def test_a_step_done_once_per_key_is_not_a_duplicate():
    log = new_log()
    log.add("step_done", {"step_id": 1, "idem_key": "a"})
    log.add("step_done", {"step_id": 1, "idem_key": "b"})
    assert dv.derive(log.rows, RID)["duplicated_effects"] == 0


def test_a_confirmed_step_that_is_reopened_is_lost_once_each():
    log = new_log()
    log.add("step_intent", {"step_id": 1})  # before its done: fine
    log.add("step_done", {"step_id": 1})
    log.add("step_failed", {"step_id": 1})
    log.add("step_dropped", {"step_id": 1})
    log.add("step_intent", {"step_id": 2})  # never confirmed: fine
    log.add("step_done", {"step_id": 3})
    log.add("step_resolved", {"step_id": 3})
    assert dv.derive(log.rows, RID)["lost_confirmed_steps"] == 2


def test_planned_sleeps_and_restarts_count_only_for_this_run():
    log = new_log()
    log.add("proof_planned", {"run_id": RID, "kind": "sleep"})
    log.add("proof_planned", {"run_id": RID, "kind": "sleep"})
    log.add("proof_planned", {"run_id": RID, "kind": "restart"})
    log.add("proof_planned", {"run_id": RID, "kind": "other"})
    log.add("proof_planned", {"run_id": "not-this", "kind": "sleep"})
    log.add("proof_planned", {"run_id": "not-this", "kind": "restart"})
    d = dv.derive(log.rows, RID)
    assert (d["planned_sleeps"], d["planned_restarts"]) == (2, 1)


# ------------------------------------------------------------------------------------------ runners and uptime

def test_the_runner_live_when_the_window_opens_comes_from_the_events_before_it():
    def unclean(pre, post):
        log = Log()
        for kind, p in pre:
            log.add(kind, p)
        log.add("proof_started", {"run_id": RID, "tick_s": 100}, actor="l3.f26")
        for kind, p in post:
            log.add(kind, p)
        return dv.derive(log.rows, RID)["unclean_stops"]

    start_b = [("runner_started", {"runner": "B"})]
    assert unclean([("runner_started", {"runner": "A"})], start_b) == 1  # A never stopped
    assert unclean([("runner_started", {"runner": "A"}), ("runner_stopped", {"runner": "A"})], start_b) == 0
    assert unclean([("runner_started", {"runner": "A"}), ("runner_stopped", {"runner": "C"})], start_b) == 1
    # an event that only mentions the live runner does not stop it
    assert unclean([("runner_started", {"runner": "A"}), ("proof_tick", {"run_id": "o", "runner": "A"})],
                   start_b) == 1
    assert unclean([("runner_started", {"runner": "A"}), ("note", None)], start_b) == 1
    # the row right before the start counts; the row right after it belongs to the window
    assert unclean([("runner_started", {"runner": "A"})], []) == 0
    assert unclean([], start_b) == 0


def test_a_runner_started_right_after_the_start_is_unclean_against_the_one_before():
    log = Log()
    log.add("runner_started", {"runner": "A"})
    log.add("proof_started", {"run_id": RID, "tick_s": 100}, actor="l3.f26")
    log.add("runner_started", {"runner": "B"})
    assert dv.derive(log.rows, RID)["unclean_stops"] == 1


def test_clean_and_unclean_stops_inside_the_window():
    def run(events_):
        log = new_log()
        for kind, runner in events_:
            log.add(kind, {"runner": runner})
        d = dv.derive(log.rows, RID)
        return d["clean_stops"], d["unclean_stops"]

    assert run([("runner_started", "A"), ("runner_stopped", "A"), ("runner_started", "B")]) == (1, 0)
    assert run([("runner_started", "A"), ("runner_started", "B")]) == (0, 1)
    assert run([("runner_started", "A"), ("runner_started", "A")]) == (0, 0)
    assert run([("runner_started", "A"), ("runner_stopped", "C"), ("runner_started", "B")]) == (1, 1)
    assert run([("runner_started", "A"), ("runner_stopped", "A"), ("runner_stopped", "A")]) == (2, 0)


def test_a_tick_tells_who_is_live_only_when_nobody_is_and_only_for_this_run():
    log = new_log()
    log.add("proof_tick", {"run_id": RID, "runner": "A"}, actor="l3.f26")
    log.add("runner_started", {"runner": "B"})  # A was live through its tick, so B replaces it uncleanly
    assert dv.derive(log.rows, RID)["unclean_stops"] == 1

    log = new_log()
    log.add("runner_started", {"runner": "X"})
    log.add("proof_tick", {"run_id": RID, "runner": "A"}, actor="l3.f26")  # X stays the live one
    log.add("runner_started", {"runner": "X"})
    assert dv.derive(log.rows, RID)["unclean_stops"] == 0

    log = new_log()
    log.add("proof_tick", {"run_id": "another", "runner": "A"}, actor="l3.f26")  # another run's tick is ignored
    log.add("runner_started", {"runner": "B"}, dt=1)
    log.add("proof_tick", {"run_id": "another", "runner": "B"}, actor="l3.f26", dt=50)
    d = dv.derive(log.rows, RID)
    assert d["unclean_stops"] == 0 and d["uptime_s"] == 0 and d["sleeps"] == 0


def test_uptime_counts_gaps_up_to_twice_the_tick_and_a_longer_gap_is_a_sleep():
    log = new_log(tick_s=100)
    log.add("runner_started", {"runner": "r"}, dt=0)
    for dt in (50, 200, 201, 10):  # 50 and 200 are uptime; 201 is a sleep; 10 is uptime
        log.add("proof_tick", {"run_id": RID, "runner": "r"}, actor="l3.f26", dt=dt)
    d = dv.derive(log.rows, RID)
    assert d["uptime_s"] == 260 and d["sleeps"] == 1


def test_each_runners_gaps_are_its_own():
    log = new_log(tick_s=100)
    log.add("runner_started", {"runner": "a"}, dt=0)
    log.add("runner_started", {"runner": "b"}, dt=1000)  # a has only one mark so far: no gap
    log.add("proof_tick", {"run_id": RID, "runner": "a"}, actor="l3.f26", dt=10)  # a: 1010 s later -> a sleep
    log.add("proof_tick", {"run_id": RID, "runner": "b"}, actor="l3.f26", dt=20)  # b: 30 s
    d = dv.derive(log.rows, RID)
    assert d["uptime_s"] == 30 and d["sleeps"] == 1


def test_uptime_ratio_is_uptime_over_the_window():
    log = new_log(tick_s=100)
    log.add("runner_started", {"runner": "r"}, dt=0.1)
    log.add("proof_tick", {"run_id": RID, "runner": "r"}, actor="l3.f26", dt=0.2)
    d = dv.derive(log.rows, RID)  # window 0.3 s, uptime 0.2 s
    assert d["window_s"] == pytest.approx(0.3) and d["uptime_s"] == pytest.approx(0.2)
    assert d["uptime_ratio"] == pytest.approx(2 / 3)


def test_uptime_ratio_is_zero_for_an_empty_window_and_capped_at_one():
    log = new_log(tick_s=100)
    log.add("runner_started", {"runner": "r"}, dt=0)
    assert dv.derive(log.rows, RID, 1)["uptime_ratio"] == 0
    assert dv.derive(log.rows, RID, 1)["window_s"] == 0.0

    log.add("proof_tick", {"run_id": RID, "runner": "p"}, actor="l3.f26", dt=10)  # p has a single mark
    log.add("proof_tick", {"run_id": RID, "runner": "r"}, actor="l3.f26", dt=0)
    log.add("proof_tick", {"run_id": RID, "runner": "p"}, actor="l3.f26", dt=10)
    log.add("proof_tick", {"run_id": RID, "runner": "r"}, actor="l3.f26", dt=0)
    d = dv.derive(log.rows, RID)  # window 20 s; r is up 20 s and p 10 s: more than the window
    assert d["window_s"] == 20 and d["uptime_s"] == 30
    assert d["uptime_ratio"] == 1.0


# ------------------------------------------------------------------------------------------ the ten-times test

def ratio_log(n_verified, n_interventions):
    log = new_log()
    for i in range(n_verified):
        verified(log, f"m{i}")
    for _ in range(n_interventions):
        log.add("intervention", {"kind": "message"})
    return log


def test_ratio_with_no_interventions_divides_by_one():
    d = dv.derive(ratio_log(3, 0).rows, RID)
    assert d["verified_missions_per_intervention"] == 3.0
    assert d["baseline"] is None and d["multiple"] is None and d["reached_10x"] is None
    assert dv.derive(ratio_log(3, 2).rows, RID)["verified_missions_per_intervention"] == 1.5


def test_baseline_with_no_interventions_divides_by_one_too():
    d = dv.derive(ratio_log(3, 0).rows, RID, None, {"verified_missions": 5, "interventions": 0})
    assert d["baseline"] == {"verified_missions": 5, "interventions": 0, "verified_missions_per_intervention": 5.0}
    assert d["multiple"] == pytest.approx(0.6) and d["reached_10x"] is False


def test_a_baseline_that_verified_nothing_gives_no_multiple_and_no_ten_times():
    for interventions in (0, 4):
        d = dv.derive(ratio_log(3, 1).rows, RID, None, {"verified_missions": 0, "interventions": interventions})
        assert d["multiple"] is None and d["reached_10x"] is False
        assert d["baseline"]["verified_missions_per_intervention"] == 0.0


def test_ten_times_is_reached_at_exactly_ten_and_not_at_nine():
    base = {"verified_missions": 1, "interventions": 1}
    at_ten = dv.derive(ratio_log(10, 1).rows, RID, None, base)
    assert at_ten["multiple"] == 10.0 and at_ten["reached_10x"] is True
    at_nine = dv.derive(ratio_log(9, 1).rows, RID, None, base)
    assert at_nine["multiple"] == 9.0 and at_nine["reached_10x"] is False
    assert at_nine["chain_ok"] is True


def test_the_ten_times_test_is_exact_where_float_division_would_round():
    base = {"verified_missions": 3, "interventions": 10}  # ratio 0.3 in floats is 0.299999...
    d = dv.derive(ratio_log(3, 1).rows, RID, None, base)
    assert d["reached_10x"] is True


# ------------------------------------------------------------------------------------------ output and command line

def test_dumps_is_sorted_indented_plain_utf8_and_refuses_nan():
    assert dv.dumps({"b": 1, "a": "caf\u00e9"}) == '{\n  "a": "caf\u00e9",\n  "b": 1\n}'
    with pytest.raises(ValueError):
        dv.dumps({"x": float("nan")})


def write_events(tmp_path, log, name="e.jsonl"):
    f = tmp_path / name
    f.write_text("".join(json.dumps(r) + "\n" for r in log.rows), encoding="utf-8")
    return str(f)


def test_main_prints_the_numbers_and_exits_zero(tmp_path, capsys):
    log = ratio_log(2, 1)
    f = write_events(tmp_path, log)
    assert dv.main(["--events", f, "--run", RID]) == 0
    out = capsys.readouterr().out
    assert out == dv.dumps(dv.derive(log.rows, RID)) + "\n"
    assert json.loads(out)["verified_missions"] == 2


def test_main_reads_a_database_too(tmp_path, capsys):
    path = tmp_path / "cs.db"
    conn = open_db(path)
    migrate(conn)
    log = ratio_log(1, 0)
    for r in log.rows:
        conn.execute("INSERT INTO events (id, ts, kind, actor, session_id, payload, prev_hash, hash) "
                     "VALUES (:id,:ts,:kind,:actor,:session_id,:payload,:prev_hash,:hash)", r)
    conn.commit()
    conn.close()
    assert dv.main(["--db", str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["verified_missions"] == 1
    assert dv.main(["--db", str(path), "--until", "1"]) == 0
    assert json.loads(capsys.readouterr().out)["until_event_id"] == 1


def test_main_needs_exactly_one_source(tmp_path):
    with pytest.raises(SystemExit) as e:
        dv.main([])
    assert e.value.code == 2
    f = write_events(tmp_path, new_log())
    with pytest.raises(SystemExit):
        dv.main(["--events", f, "--db", f])


def test_main_passes_run_until_and_baseline(tmp_path, capsys):
    log = ratio_log(10, 1)
    f = write_events(tmp_path, log)
    b = tmp_path / "b.json"
    b.write_text('{"verified_missions": 1, "interventions": 1}')
    assert dv.main(["--events", f, "--run", RID, "--until", str(len(log.rows) - 1), "--baseline", str(b)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["until_event_id"] == len(log.rows) - 1 and out["baseline"]["verified_missions"] == 1
    assert dv.main(["--events", f, "--run", "nope"]) == 2
    assert "refused: no such run" in capsys.readouterr().err
    assert dv.main(["--events", f, "--baseline", str(tmp_path / "missing.json")]) == 2
    assert "cannot read baseline" in capsys.readouterr().err


def test_main_broken_chain_prints_where_and_exits_three(tmp_path, capsys):
    log = ratio_log(1, 0)
    log.rows[3]["payload"] = "{}"
    f = write_events(tmp_path, log)
    assert dv.main(["--events", f]) == 3
    assert json.loads(capsys.readouterr().out) == {"chain_ok": False, "first_bad_id": 4}


@pytest.mark.parametrize("exc", [ValueError("v"), TypeError("t"), OverflowError("o"), KeyError("k"),
                                 ArithmeticError("a"), ZeroDivisionError("z")])
def test_main_turns_an_unreadable_log_into_a_refusal_with_exit_two(tmp_path, capsys, monkeypatch, exc):
    f = write_events(tmp_path, new_log())

    def boom(*a, **k):
        raise exc

    monkeypatch.setattr(dv, "derive_checked", boom)
    assert dv.main(["--events", f]) == 2
    assert capsys.readouterr().err.startswith(f"refused: the log cannot be read ({type(exc).__name__}: ")


def test_main_a_refusal_from_inside_is_exit_two_and_names_the_reason(tmp_path, capsys):
    log = new_log(tick_s=0)
    f = write_events(tmp_path, log)
    assert dv.main(["--events", f]) == 2
    assert "invalid event(s)" in capsys.readouterr().err
    assert dv.main(["--events", str(Path(tmp_path) / "none.jsonl")]) == 2
    assert "cannot read" in capsys.readouterr().err
