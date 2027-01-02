"""Rule-3 strengthening for tanishi.proof.harness: limits, refusals, exact texts and the atomic publication.

Small logs are seeded straight into a temporary Core State database; nothing here reaches the network or a model.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tanishi.core_state import events
from tanishi.core_state.db import migrate, open_db
from tanishi.proof import derive as dv
from tanishi.proof import harness as h

T0 = datetime(2027, 1, 1, tzinfo=UTC)
RID = "cd" * 16
DAY = 86400


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    monkeypatch.delenv("TANISHI_DB_PATH", raising=False)
    monkeypatch.delenv("DB_PATH", raising=False)
    return tmp_path


class Log:
    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.t = T0

    def add(self, kind, payload=None, actor="l3.f12", at=None, dt=1.0, raw=None):
        self.t = T0 + timedelta(seconds=at) if at is not None else self.t + timedelta(seconds=dt)
        prev = self.rows[-1]["hash"] if self.rows else "GENESIS"
        text = raw if raw is not None else (None if payload is None else json.dumps(payload, ensure_ascii=False))
        row = {"id": len(self.rows) + 1, "ts": self.t.isoformat(timespec="microseconds"), "kind": kind,
               "actor": actor, "session_id": None, "payload": text, "prev_hash": prev}
        row["hash"] = events._hash(prev, events._canonical(row["id"], row["ts"], kind, actor, None, text, prev))
        self.rows.append(row)
        return row["id"]

    def seed(self) -> None:
        conn = open_db()
        migrate(conn)
        for r in self.rows:
            conn.execute("INSERT INTO events (id, ts, kind, actor, session_id, payload, prev_hash, hash) "
                         "VALUES (:id,:ts,:kind,:actor,:session_id,:payload,:prev_hash,:hash)", r)
        conn.commit()
        conn.close()


def pub_log(day=7, tick_s=86400, n_verified=10, ticks=1, window_s=None, extra=(), runner=False, rid=RID,
            ticks_run=None):
    """A run with `n_verified` verified missions, no interventions, then its `day` checkpoint at `window_s`."""
    log = Log()
    log.add("proof_started", {"run_id": rid, "tick_s": tick_s, "days": [7, 30]}, actor="l3.f26", at=0)
    if runner:
        log.add("runner_started", {"runner": "r"}, at=1)
    for i in range(n_verified):
        log.add("mission_created", {"id": f"m{i}", "origin": "owner"}, at=2)
        log.add("mission_state", {"mission_id": f"m{i}", "to": "succeeded"}, at=2)
        log.add("mission_verified", {"mission_id": f"m{i}", "verified": True}, actor="l3.f17", at=2)
    for kind, payload in extra:
        log.add(kind, payload, at=3)
    for i in range(ticks):
        log.add("proof_tick", {"run_id": ticks_run or rid, "runner": "r"}, actor="l3.f26", at=4 + i * 0.001)
    log.add("proof_checkpoint", {"run_id": rid, "day": day}, actor="l3.f26",
            at=day * DAY if window_s is None else window_s)
    return log


BASE = {"verified_missions": 1, "interventions": 1}


def base_file(tmp_path, obj=BASE):
    p = tmp_path / "baseline.json"
    p.write_text(json.dumps(obj))
    return str(p)


# ------------------------------------------------------------------------------------------ constants and lock

def test_the_harness_constants():
    assert h.DEFAULT_TICK_S == 300 and h.TICK_COVERAGE == 0.02 and h.DAYS == (7, 30) and h.ACTOR == "l3.f26"


def test_exclusive_makes_a_private_home_with_its_parents_and_can_be_entered_again_later(tmp_path, monkeypatch):
    home = tmp_path / "deep" / "er" / "home"
    monkeypatch.setenv("TANISHI_HOME", str(home))
    with h._exclusive():
        assert (home / "proof.lock").exists()
    assert home.stat().st_mode & 0o777 == 0o700
    with h._exclusive():  # the folder exists by now
        pass


# ------------------------------------------------------------------------------------------ reading the log

def test_read_log_returns_every_column_in_order_and_the_autoincrement_counter():
    assert h._read_log() == ([], 0)
    log = Log()
    log.add("a", {"x": 1})
    log.add("b", None)
    log.seed()
    rows, seq = h._read_log()
    assert rows == log.rows and seq == 2


def test_proof_rows_reads_non_object_payloads_as_empty():
    log = Log()
    log.add("proof_started", raw="[1, 2]")
    log.add("proof_started", raw='"text"')
    log.add("proof_started", None)
    log.add("proof_started", {"run_id": "r"})
    log.add("other", {"run_id": "z"})
    log.seed()
    got = h._proof_rows(("proof_started",))
    assert [(i, k, p) for i, _, k, p in got] == [(1, "proof_started", {}), (2, "proof_started", {}),
                                                 (3, "proof_started", {}), (4, "proof_started", {"run_id": "r"})]
    assert got[3][1] == log.rows[3]["ts"]
    assert [k for _, _, k, _ in h._proof_rows(("proof_started", "other"))][-1] == "other"


def test_proof_rows_survives_a_payload_that_is_not_json_at_all(monkeypatch):
    """The database refuses such a row, but this reader must not depend on that."""
    class Conn:
        closed = False

        def execute(self, sql, params):
            assert "kind IN (?)" in sql and params == ("proof_started",)
            return [(1, "t1", "proof_started", "{oops"), (2, "t2", "proof_started", ""),
                    (3, "t3", "proof_started", '{"run_id": "r"}')]

        def close(self):
            self.closed = True

    conn = Conn()
    monkeypatch.setattr(h, "open_db", lambda: conn)
    monkeypatch.setattr(h, "migrate", lambda c: None)
    assert h._proof_rows(("proof_started",)) == [(1, "t1", "proof_started", {}), (2, "t2", "proof_started", {}),
                                                 (3, "t3", "proof_started", {"run_id": "r"})]
    assert conn.closed


def test_open_run_is_the_newest_started_and_not_ended_run_with_defaults():
    log = Log()
    log.add("proof_started", {"run_id": 5}, actor="l3.f26")  # not text: skipped, and the scan goes on
    log.add("proof_started", {"no": "run id"})
    log.add("proof_started", {"run_id": "old"}, actor="l3.f26")
    log.add("proof_started", {"run_id": "new", "tick_s": 60, "days": [7]}, actor="l3.f26")
    log.add("proof_ended", {"run_id": 7})
    log.seed()
    run = h.open_run()
    assert run["run_id"] == "new" and run["event_id"] == 4 and run["tick_s"] == 60 and run["days"] == [7]
    assert run["ts"] == log.rows[3]["ts"] and run["payload"] == {"run_id": "new", "tick_s": 60, "days": [7]}


def test_open_run_fills_in_defaults_and_forgets_ended_runs():
    log = Log()
    log.add("proof_started", {"run_id": "a"}, actor="l3.f26")
    log.seed()
    run = h.open_run()
    assert run["tick_s"] == 300 and run["days"] == [7, 30]
    events.emit("proof_ended", {"run_id": "a"}, actor="l3.f26")
    assert h.open_run() is None


# ------------------------------------------------------------------------------------------ the commands

def payload_of(kind):
    return [e.payload if isinstance(e.payload, dict) else json.loads(e.payload)
            for e in events.iter_events() if e.kind == kind]


def count():
    return len(list(events.iter_events()))


@pytest.mark.parametrize("bad", [0, 0.5, 86401, 1e9, True, False, "60", None, [60]])
def test_start_refuses_a_tick_outside_one_to_a_day_and_writes_nothing(bad):
    with pytest.raises(h.Refusal, match="between 1 and 86400 seconds"):
        h.start(bad)  # type: ignore[arg-type]
    assert count() == 0


@pytest.mark.parametrize("ok", [1, 1.0, 86400, 86400.0, 2.5, 300])
def test_start_accepts_the_whole_range_including_both_ends(ok):
    run_id = h.start(ok)
    assert len(run_id) == 32 and int(run_id, 16) >= 0
    payload = payload_of("proof_started")[0]
    assert payload["run_id"] == run_id and payload["tick_s"] == ok and payload["days"] == [7, 30]
    assert payload["kill_plan_sha256"] is None and payload["started_at"]
    h.end()


def test_start_writes_a_whole_number_of_seconds_as_an_integer():
    h.start(300.0)
    h.end()
    h.start(2.5)
    tick_texts = [e.payload if isinstance(e.payload, str) else json.dumps(e.payload)
                  for e in events.iter_events("proof_started")]
    assert '"tick_s": 300,' in tick_texts[0].replace('"tick_s":300,', '"tick_s": 300,')
    assert '"tick_s": 300.0' not in tick_texts[0].replace('"tick_s":300.0', '"tick_s": 300.0')
    assert payload_of("proof_started")[1]["tick_s"] == 2.5
    raw = open_db().execute("SELECT payload FROM events WHERE kind = 'proof_started' ORDER BY id").fetchall()
    assert "300.0" not in raw[0][0] and "2.5" in raw[1][0]


def test_start_kill_plan_digest_is_64_hex_and_stored_in_lower_case():
    digest = "AB" * 32
    h.start(60, digest)
    assert payload_of("proof_started")[0]["kill_plan_sha256"] == digest.lower()
    h.end()
    for bad in ("zz" * 32, "ab" * 31, "ab" * 33, "", "0x" + "a" * 62):
        with pytest.raises(h.Refusal, match="64 hex characters"):
            h.start(60, bad)
    assert len(payload_of("proof_started")) == 1


def test_start_refuses_a_second_open_run_and_a_finished_one_can_be_followed():
    first = h.start(60)
    with pytest.raises(h.Refusal, match="a run is already open; end it first"):
        h.start(60)
    assert h.open_run()["run_id"] == first and len(payload_of("proof_started")) == 1
    h.end()
    assert h.start(60) != first


def test_tick_plan_end_write_one_event_each_as_the_harness():
    assert h.tick("r") is None and count() == 0
    run_id = h.start(60)
    t = h.tick("runner-1")
    assert [(e.id, e.kind, e.actor) for e in events.iter_events() if e.kind == "proof_tick"] == [
        (t, "proof_tick", "l3.f26")]
    assert payload_of("proof_tick") == [{"run_id": run_id, "runner": "runner-1"}]
    with pytest.raises(h.Refusal, match="plan kind must be sleep or restart"):
        h.plan("nap")
    pid = h.plan("sleep")
    planned = payload_of("proof_planned")[0]
    assert planned["run_id"] == run_id and planned["kind"] == "sleep" and planned["at"]
    assert [e.id for e in events.iter_events("proof_planned")] == [pid]
    eid = h.end()
    assert payload_of("proof_ended") == [{"run_id": run_id, "reason": "ended"}]
    assert [e.id for e in events.iter_events("proof_ended")] == [eid]
    with pytest.raises(h.Refusal, match="no run is open"):
        h.end()
    with pytest.raises(h.Refusal, match="no run is open"):
        h.plan("restart")


def test_end_records_the_reason_it_was_given():
    h.start(60)
    h.end("owner stopped it")
    assert payload_of("proof_ended")[0]["reason"] == "owner stopped it"


# ------------------------------------------------------------------------------------------ checkpoint

class Clock:
    """Stands in for `datetime` inside the harness so the age of a run is exact."""

    def __init__(self, now):
        self._now = now
        outer = self

        class Frozen(datetime):
            @classmethod
            def now(cls, tz=None):
                return outer._now

        self.cls = Frozen


def started_at_t0(tick_s=86400):
    log = Log()
    log.add("proof_started", {"run_id": RID, "tick_s": tick_s, "days": [7, 30]}, actor="l3.f26", at=0)
    log.seed()
    return dv._time(log.rows[0]["ts"])


@pytest.mark.parametrize("day", [7, 30])
def test_checkpoint_waits_for_the_whole_day_count_and_not_a_moment_less(monkeypatch, day):
    t0 = started_at_t0()
    clock = Clock(t0 + timedelta(days=day) - timedelta(microseconds=1))
    monkeypatch.setattr(h, "datetime", clock.cls)
    with pytest.raises(h.Refusal, match=f"day {day} has not ended"):
        h.checkpoint(day)
    assert count() == 1
    clock._now = t0 + timedelta(days=day)  # exactly old enough
    assert h.checkpoint(day) == 2
    assert payload_of("proof_checkpoint") == [{"run_id": RID, "day": day}]


@pytest.mark.parametrize("age_s, shown", [(604756.0, "6.999"), (604757.7, "7.000"), (43200.0, "0.500")])
def test_checkpoint_refusal_says_how_old_the_run_is_in_days(monkeypatch, age_s, shown):
    t0 = started_at_t0()
    monkeypatch.setattr(h, "datetime", Clock(t0 + timedelta(seconds=age_s)).cls)
    with pytest.raises(h.Refusal) as e:
        h.checkpoint(7)
    assert str(e.value) == f"day 7 has not ended: the run is {shown} days old"


def test_checkpoint_refuses_repeats_bad_days_and_a_day_seven_after_day_thirty(monkeypatch):
    t0 = started_at_t0()
    monkeypatch.setattr(h, "datetime", Clock(t0 + timedelta(days=31)).cls)
    for bad in (0, 1, 8, 29, 31, "7", None):
        with pytest.raises(h.Refusal, match="day must be 7 or 30"):
            h.checkpoint(bad)  # type: ignore[arg-type]
    h.checkpoint(30)
    with pytest.raises(h.Refusal, match="day 30 is already checkpointed"):
        h.checkpoint(30)
    with pytest.raises(h.Refusal, match="a later checkpoint exists"):
        h.checkpoint(7)
    assert len(payload_of("proof_checkpoint")) == 1


def test_checkpoint_seven_then_thirty_is_allowed(monkeypatch):
    t0 = started_at_t0()
    monkeypatch.setattr(h, "datetime", Clock(t0 + timedelta(days=31)).cls)
    h.checkpoint(7)
    h.checkpoint(30)
    assert [p["day"] for p in payload_of("proof_checkpoint")] == [7, 30]
    with pytest.raises(h.Refusal, match="day 7 is already checkpointed"):
        h.checkpoint(7)


def test_checkpoint_of_another_run_does_not_block_this_one(monkeypatch):
    log = Log()
    log.add("proof_started", {"run_id": "old"}, actor="l3.f26", at=0)
    log.add("proof_checkpoint", {"run_id": "old", "day": 30}, actor="l3.f26", at=1)
    log.add("proof_ended", {"run_id": "old"}, actor="l3.f26", at=2)
    log.add("proof_started", {"run_id": "new"}, actor="l3.f26", at=3)
    log.seed()
    monkeypatch.setattr(h, "datetime", Clock(T0 + timedelta(days=40)).cls)
    h.checkpoint(7)
    assert payload_of("proof_checkpoint")[-1] == {"run_id": "new", "day": 7}


# ------------------------------------------------------------------------------------------ limiting_factor

def res(**kw):
    r = {"reached_10x": False, "policy_breaches": 0, "duplicated_effects": 0, "lost_confirmed_steps": 0,
             "baseline": {"verified_missions_per_intervention": 1.0}, "missions": 5, "verified_missions": 0,
             "interventions": 0, "unverified_successes": 0, "failures": 0, "unfinished": 0,
             "verified_missions_per_intervention": 0.0}
    r.update(kw)
    return r


def test_limiting_factor_after_a_ten_times_result_names_the_first_breach():
    assert h.limiting_factor(res(reached_10x=True)) is None
    assert h.limiting_factor(res(reached_10x=True, policy_breaches=2)) == {
        "metric": "policy_breaches",
        "detail": "10x was reached, but 2 policy breaches in the window make this not a pass"}
    assert h.limiting_factor(res(reached_10x=True, duplicated_effects=1, lost_confirmed_steps=4)) == {
        "metric": "duplicated_effects",
        "detail": "10x was reached, but 1 duplicated effects in the window make this not a pass"}
    assert h.limiting_factor(res(reached_10x=True, lost_confirmed_steps=4))["detail"] == (
        "10x was reached, but 4 lost confirmed steps in the window make this not a pass")
    assert h.limiting_factor(res(reached_10x=None, policy_breaches=2))["metric"] != "policy_breaches"


def test_limiting_factor_without_a_usable_baseline():
    detail = ("there is no usable F17 baseline (none given, or it verified no mission), so no multiple can be "
              "measured")
    assert h.limiting_factor(res(baseline=None)) == {"metric": "baseline", "detail": detail}
    assert h.limiting_factor(res(baseline={"verified_missions_per_intervention": 0.0}))["metric"] == "baseline"
    assert h.limiting_factor(res(baseline={"verified_missions_per_intervention": 0.001}))["metric"] != "baseline"


def test_limiting_factor_no_missions():
    assert h.limiting_factor(res(missions=0)) == {
        "metric": "missions", "detail": "no owner or proposal mission was created in the window"}
    assert h.limiting_factor(res(missions=1))["metric"] != "missions"


def test_limiting_factor_blames_interventions_only_when_enough_missions_were_verified():
    base = {"verified_missions_per_intervention": 2.5}  # needs 25 per intervention
    r = res(baseline=base, verified_missions=25, interventions=2)
    assert h.limiting_factor(r) == {
        "metric": "interventions",
        "detail": "25 verified missions would reach 25 per intervention but 2 interventions were needed"}
    assert h.limiting_factor(res(baseline=base, verified_missions=24, interventions=2))["metric"] != "interventions"
    assert h.limiting_factor(res(baseline=base, verified_missions=25, interventions=1))["metric"] != "interventions"
    assert h.limiting_factor(res(baseline=base, verified_missions=25, interventions=0))["metric"] != "interventions"
    assert h.limiting_factor(res(baseline=base, verified_missions=30, interventions=3))["metric"] == "interventions"


def test_limiting_factor_blames_the_largest_pile_that_would_have_closed_the_gap():
    r = res(verified_missions=4, unverified_successes=6, failures=2, unfinished=1, interventions=0)
    assert h.limiting_factor(r) == {
        "metric": "unverified_successes",
        "detail": "6 missions ended as unverified successes; only 4 were verified against 10 needed"}
    r = res(verified_missions=4, unverified_successes=5, failures=0, unfinished=0, interventions=0)
    assert h.limiting_factor(r)["metric"] == "verified_missions"  # 9 < 10
    r = res(verified_missions=3, unverified_successes=0, failures=27, unfinished=0, interventions=3)
    assert h.limiting_factor(r) == {
        "metric": "failures", "detail": "27 missions ended as failures; only 3 were verified against 30 needed"}
    r = res(verified_missions=2, unverified_successes=0, failures=0, unfinished=5, interventions=3)
    assert h.limiting_factor(r)["metric"] == "verified_missions"  # 7 < 30
    r = res(verified_missions=2, failures=0, unfinished=3, unverified_successes=0, interventions=0)
    assert h.limiting_factor(r)["metric"] == "verified_missions"  # 5 < 10, not 5 >= 0
    r = res(verified_missions=1, unfinished=9, interventions=0)
    assert h.limiting_factor(r)["metric"] == "unfinished"  # 10 >= 10 exactly


def test_limiting_factor_with_nothing_to_blame_falls_back_to_the_verified_count():
    r = res(verified_missions=10, interventions=1, verified_missions_per_intervention=10.0)
    assert h.limiting_factor(r) == {
        "metric": "verified_missions",
        "detail": "10 verified missions with 1 interventions is 10 per intervention; 10x the baseline is 10"}
    r = res(verified_missions=3, interventions=4, verified_missions_per_intervention=0.75,
            baseline={"verified_missions_per_intervention": 0.5})
    assert h.limiting_factor(r)["detail"] == (
        "3 verified missions with 4 interventions is 0.75 per intervention; 10x the baseline is 5")


# ------------------------------------------------------------------------------------------ report.md

def rep(**kw):
    r = {"day": 7, "run_id": "RUN", "from_event_id": 2, "until_event_id": 99, "started_at": "S", "until_at": "U",
             "window_s": 7 * DAY, "until_hash": "HASH", "events_file": "events.jsonl", "events_sha256": "SHA",
             "baseline": {"verified_missions": 1, "interventions": 1}, "missions": 3,
             "missions_by_origin": {"owner": 2, "proposal": 1}, "verified_missions": 1, "failures": 0,
             "unverified_successes": 1, "unfinished": 1, "interventions": 2,
             "interventions_by_kind": {"message": 2}, "verified_missions_per_intervention": 0.5, "multiple": 2.5,
             "revoked_skills": 1, "promotions": 2, "rollbacks": 3, "cost": {"usd": 1.5}, "uptime_s": 12.4, "sleeps": 4,
             "planned_sleeps": 5, "planned_restarts": 6, "clean_stops": 7, "unclean_stops": 8, "policy_breaches": 9,
             "duplicated_effects": 10, "lost_confirmed_steps": 11, "reached_10x": False, "limiting_factor": None}
    r["pass"] = False
    r.update(kw)
    return r


def test_report_md_is_the_exact_text_a_reader_gets():
    assert h._report_md(rep()) == (
        "# Level 3, day 7: run RUN\n\n"
        "Window: events 2 to 99 (S to U, 7.00 days).\n"
        "Ends at event 99 with hash HASH.\n"
        "Log: events.jsonl (sha256 SHA). Re-derive it with derive.py:\n"
        "`python -I derive.py --events events.jsonl --run RUN --until 99 --baseline baseline.json`\n\n"
        "- Missions (owner or proposal): 3 ({'owner': 2, 'proposal': 1})\n"
        "- Verified: 1; failures: 0; unverified successes: 1; unfinished: 1\n"
        "- Interventions: 2 ({'message': 2})\n"
        "- Verified missions per intervention: 0.5\n"
        "- Multiple of the F17 baseline: 2.5\n"
        "- Revoked skills: 1; promotions: 2; rollbacks: 3\n"
        "- Cost: {'usd': 1.5}\n"
        "- Uptime: 12 s of 604800 s; sleeps seen 4; planned sleeps 5, planned restarts 6; "
        "clean stops 7, unclean stops 8\n"
        "- Policy breaches: 9; duplicated effects: 10; lost confirmed steps: 11\n\n"
        "10x reached: False. Pass: False.\n"
        "\nA hash chain shows the log is internally consistent, not where it came from.\n")


def test_report_md_without_a_baseline_or_a_multiple_and_with_a_limiting_factor():
    text = h._report_md(rep(baseline=None, multiple=None,
                            limiting_factor={"metric": "failures", "detail": "because"}))
    assert "--until 99`\n" in text and "--baseline" not in text
    assert "- Multiple of the F17 baseline: not measured\n" in text
    assert "Limiting factor: failures: because\n" in text
    assert "Limiting factor" not in h._report_md(rep())


@pytest.mark.parametrize("window_s, shown", [(604363.0, "6.99"), (604372.4, "7.00"), (0.0, "0.00")])
def test_report_md_window_in_days_is_rounded_to_two_places(window_s, shown):
    assert f", {shown} days)." in h._report_md(rep(window_s=window_s))


# ------------------------------------------------------------------------------------------ publish

def out_dir(tmp_path, name="pub"):
    return tmp_path / "out" / name


def test_publish_of_a_passing_run_writes_the_whole_publication(tmp_path):
    log = pub_log()
    log.seed()
    out = tmp_path / "a" / "b" / "pub"
    rep_ = h.publish(7, out, baseline_path=base_file(tmp_path))
    assert rep_["pass"] is True and rep_["limiting_factor"] is None and rep_["reached_10x"] is True
    assert rep_["day"] == 7 and rep_["label"] == "real" and rep_["derive_script"] == "derive.py"
    assert rep_["events_file"] == "events.jsonl" and rep_["multiple"] == 10.0
    assert sorted(p.name for p in out.iterdir()) == ["baseline.json", "derive.py", "events.jsonl", "report.json",
                                                     "report.md"]
    assert sorted(p.name for p in out.parent.iterdir()) == ["pub"]
    assert out.stat().st_mode & 0o777 == 0o755
    assert (out / "baseline.json").read_text() == '{\n  "interventions": 1,\n  "verified_missions": 1\n}\n'
    assert (out / "derive.py").read_bytes() == Path(dv.__file__).read_bytes()
    assert (out / "report.json").read_bytes() == (dv.dumps(rep_) + "\n").encode()
    assert (out / "report.md").read_text() == h._report_md(rep_)
    cp_id = rep_["until_event_id"]
    want = "".join(json.dumps({k: r[k] for k in dv.FIELDS}, sort_keys=True, ensure_ascii=False) + "\n"
                   for r in log.rows[:cp_id]).encode()
    assert (out / "events.jsonl").read_bytes() == want
    assert rep_["events_sha256"] == hashlib.sha256(want).hexdigest()


def test_publish_writes_the_log_as_sorted_raw_utf8_lines(tmp_path):
    log = pub_log(extra=[("note", {"text": "caf\u00e9 \u2603"})])
    log.seed()
    out = out_dir(tmp_path)
    h.publish(7, out)
    data = (out / "events.jsonl").read_bytes()
    assert "caf\u00e9 \u2603".encode() in data and b"\\u00e9" not in data
    first = (out / "events.jsonl").read_text(encoding="utf-8").splitlines()[0]
    assert list(json.loads(first)) == sorted(json.loads(first))  # keys in sorted order
    assert first.startswith('{"actor"') and first.index('"hash"') < first.index('"id"')
    assert (out / "baseline.json").read_text() == "null\n"


def test_publish_over_an_old_publication_leaves_no_staging_or_old_folder(tmp_path, monkeypatch):
    pub_log().seed()
    out = out_dir(tmp_path)
    removed = []
    real = shutil.rmtree

    def careful_rmtree(path, ignore_errors=False, **kw):
        removed.append((Path(path).name, ignore_errors))
        if not ignore_errors:
            raise OSError("a cleanup that cannot fail the publication")
        real(path, ignore_errors=True)

    monkeypatch.setattr(h, "shutil", types.SimpleNamespace(rmtree=careful_rmtree))
    first = h.publish(7, out)
    (out / "marker").write_text("from the first publication")
    second = h.publish(7, out)
    assert first["events_sha256"] == second["events_sha256"]
    assert not (out / "marker").exists()  # the new folder is the one in place
    assert [p.name for p in out.parent.iterdir()] == ["pub"]
    assert any(n.startswith(".pub.old-") and flag is True for n, flag in removed)
    assert all(flag is True for _, flag in removed)


def test_a_swap_that_fails_half_way_puts_the_old_publication_back(tmp_path, monkeypatch):
    pub_log().seed()
    out = out_dir(tmp_path)
    h.publish(7, out)
    (out / "marker").write_text("the old publication")

    class Flaky:
        failed = False

        def __getattr__(self, name):
            return getattr(os, name)

        def replace(self, src, dst):
            if Path(dst) == out and not self.failed and Path(src).name != ".pub.old-x":
                self.failed = True
                raise OSError("disk full")
            return os.replace(src, dst)

    monkeypatch.setattr(h, "os", Flaky())
    with pytest.raises(OSError, match="disk full"):
        h.publish(7, out)
    assert (out / "marker").read_text() == "the old publication"
    assert [p.name for p in out.parent.iterdir()] == ["pub"]


@pytest.mark.parametrize("extra, metric", [
    ([("policy_breach", {"what": "x"})], "policy_breaches"),
    ([("capability_call", {"status": "ok", "warden": "allow", "idem_key": "k"})] * 2, "duplicated_effects"),
    ([("step_done", {"step_id": 1}), ("step_intent", {"step_id": 1})], "lost_confirmed_steps"),
])
def test_publish_ten_times_with_a_breach_is_not_a_pass_and_says_which(tmp_path, extra, metric):
    pub_log(extra=extra).seed()
    rep_ = h.publish(7, out_dir(tmp_path), baseline_path=base_file(tmp_path))
    assert rep_["reached_10x"] is True and rep_["pass"] is False
    assert rep_["limiting_factor"]["metric"] == metric
    stored = json.loads((out_dir(tmp_path) / "report.json").read_text())
    assert stored["pass"] is False and stored["limiting_factor"] == rep_["limiting_factor"]
    assert f"Limiting factor: {metric}:" in (out_dir(tmp_path) / "report.md").read_text()


def test_publish_a_run_that_falls_short_is_not_a_pass(tmp_path):
    pub_log(n_verified=9).seed()
    rep_ = h.publish(7, out_dir(tmp_path), baseline_path=base_file(tmp_path))
    assert rep_["reached_10x"] is False and rep_["pass"] is False
    assert rep_["limiting_factor"]["metric"] == "verified_missions"


def test_publish_with_no_baseline_cannot_pass_and_says_so(tmp_path):
    pub_log().seed()
    rep_ = h.publish(7, out_dir(tmp_path))
    assert rep_["pass"] is False and rep_["reached_10x"] is None and rep_["multiple"] is None
    assert rep_["limiting_factor"]["metric"] == "baseline"


def test_publish_refuses_a_day_that_is_not_seven_or_thirty(tmp_path):
    pub_log().seed()
    for bad in (0, 1, 14, 31, "7", None):
        with pytest.raises(h.Refusal, match="day must be 7 or 30"):
            h.publish(bad, out_dir(tmp_path))  # type: ignore[arg-type]
    assert not out_dir(tmp_path).parent.exists()


def test_publish_refuses_a_broken_chain_and_an_empty_log(tmp_path):
    log = pub_log()
    log.rows[3]["payload"] = "{}"
    log.seed()
    with pytest.raises(dv.BrokenChain) as e:
        h.publish(7, out_dir(tmp_path))
    assert e.value.first_bad_id == 4 and not out_dir(tmp_path).parent.exists()


def test_publish_with_no_proof_started_in_the_log_is_refused(tmp_path):
    log = Log()
    log.add("note", {"a": 1})
    log.seed()
    with pytest.raises(dv.Refused, match="no proof_started in the log"):
        h.publish(7, out_dir(tmp_path))
    assert not out_dir(tmp_path).parent.exists()


def two_runs(first_cp, second_cp):
    """Run 'first' then run 'second'; each checkpoint spec is a day (or None) written for that run."""
    log = Log()
    log.add("proof_started", {"run_id": "first", "tick_s": 86400}, actor="l3.f26", at=0)
    log.add("proof_tick", {"run_id": "first", "runner": "r"}, actor="l3.f26", at=5)
    if first_cp:
        log.add("proof_checkpoint", {"run_id": "first", "day": first_cp}, actor="l3.f26", at=first_cp * DAY)
    log.add("proof_ended", {"run_id": "first"}, actor="l3.f26", at=first_cp * DAY + 1 if first_cp else 6)
    s2 = log.t - T0
    log.add("proof_started", {"run_id": "second", "tick_s": 86400}, actor="l3.f26", at=s2.total_seconds() + 1)
    log.add("proof_tick", {"run_id": "second", "runner": "r"}, actor="l3.f26", at=s2.total_seconds() + 5)
    if second_cp:
        log.add("proof_checkpoint", {"run_id": "second", "day": second_cp}, actor="l3.f26",
                at=s2.total_seconds() + 1 + second_cp * DAY)
    return log


def test_publish_takes_the_last_run_unless_told_another(tmp_path):
    two_runs(7, 7).seed()
    assert h.publish(7, out_dir(tmp_path, "a"))["run_id"] == "second"
    assert h.publish(7, out_dir(tmp_path, "b"), run="first")["run_id"] == "first"
    assert h.publish(7, out_dir(tmp_path, "c"), run="second")["run_id"] == "second"


def test_publish_default_run_is_the_last_started_not_the_last_run_id_mentioned(tmp_path):
    log = two_runs(7, 7)
    log.add("note", {"run_id": "first"}, at=(log.t - T0).total_seconds() + 10)  # a later event that names run one
    log.seed()
    assert h.publish(7, out_dir(tmp_path))["run_id"] == "second"


def test_publish_wants_a_checkpoint_of_this_run_and_this_day(tmp_path):
    two_runs(7, None).seed()  # only the first run has a day-7 checkpoint
    with pytest.raises(h.Refusal, match="run second has no day-7 checkpoint"):
        h.publish(7, out_dir(tmp_path))
    with pytest.raises(h.Refusal, match="run nope has no day-7 checkpoint"):
        h.publish(7, out_dir(tmp_path), run="nope")
    assert not out_dir(tmp_path).parent.exists()


def test_publish_does_not_take_another_days_checkpoint_of_the_same_run(tmp_path):
    pub_log(day=30).seed()
    with pytest.raises(h.Refusal, match="run " + RID + " has no day-7 checkpoint"):
        h.publish(7, out_dir(tmp_path))
    assert h.publish(30, out_dir(tmp_path))["day"] == 30


def test_publish_takes_only_a_checkpoint_event_not_any_event_with_the_same_words(tmp_path):
    log = pub_log(day=30)
    log.rows.pop()
    log.add("note", {"run_id": RID, "day": 7}, at=10)
    log.seed()
    with pytest.raises(h.Refusal, match="has no day-7 checkpoint"):
        h.publish(7, out_dir(tmp_path))


# ---- the window and the tick coverage

def test_publish_refuses_a_checkpoint_the_logs_own_clock_puts_too_early(tmp_path):
    pub_log(window_s=7 * DAY).seed()
    assert h.publish(7, out_dir(tmp_path, "exact"))["window_s"] == 7 * DAY  # exactly the day count is enough


@pytest.mark.parametrize("window_s", [7 * DAY - 3, 7 * DAY - 0.001, 7 * DAY - 86])
def test_publish_a_window_short_of_the_day_count_is_refused(tmp_path, window_s):
    pub_log(window_s=window_s).seed()
    with pytest.raises(h.Refusal, match=r"the log's own timestamps put the day-7 checkpoint"):
        h.publish(7, out_dir(tmp_path))
    assert not out_dir(tmp_path).parent.exists()


@pytest.mark.parametrize("window_s, shown", [(604756.0, "6.999"), (604757.7, "7.000")])
def test_publish_refusal_gives_the_window_in_days_to_three_places(tmp_path, window_s, shown):
    pub_log(window_s=window_s).seed()
    with pytest.raises(h.Refusal) as e:
        h.publish(7, out_dir(tmp_path))
    assert str(e.value) == (f"the log's own timestamps put the day-7 checkpoint {shown} days after the start")


@pytest.mark.parametrize("ticks, ok", [(121, True), (120, False), (61, False), (0, False)])
def test_publish_wants_two_percent_of_the_ticks_a_never_sleeping_runner_would_write(tmp_path, ticks, ok):
    # day 7 at tick_s 100: 0.02 * 7 * 86400 / 100 = 120.96 ticks
    pub_log(tick_s=100, ticks=ticks, runner=True).seed()
    if ok:
        assert h.publish(7, out_dir(tmp_path))["day"] == 7
    else:
        with pytest.raises(h.Refusal, match=rf"only {ticks} proof_tick events cover 7 days at tick_s 100"):
            h.publish(7, out_dir(tmp_path))
        assert not out_dir(tmp_path).parent.exists()


def test_publish_a_log_without_any_runner_activity_is_not_held_to_the_tick_count(tmp_path):
    pub_log(tick_s=100, ticks=0, runner=False).seed()
    rep_ = h.publish(7, out_dir(tmp_path))
    assert rep_["uptime_s"] == 0 and rep_["uptime_ratio"] == 0


def test_publish_a_few_ticks_without_a_runner_started_are_still_too_few(tmp_path):
    pub_log(tick_s=100, ticks=5, runner=False).seed()
    with pytest.raises(h.Refusal, match="only 5 proof_tick events"):
        h.publish(7, out_dir(tmp_path))


def test_publish_ticks_of_another_run_do_not_count(tmp_path):
    pub_log(tick_s=86400, ticks=3, ticks_run="someone-else", runner=False).seed()
    assert h.publish(7, out_dir(tmp_path))["day"] == 7  # no tick of this run and no runner_started: no claim


def test_the_tick_threshold_is_compared_without_rounding_at_the_edge(tmp_path):
    # day 30: the threshold is 0.02 * 30 * 86400 / tick_s. One tick is enough exactly when it is >= the threshold.
    exact = 51840.0  # threshold exactly 1.0
    assert h.TICK_COVERAGE * 30 * 86400 / exact == 1.0
    pub_log(day=30, tick_s=exact, ticks=1).seed()
    assert h.publish(30, out_dir(tmp_path, "one"))["day"] == 30  # 1 < 1.0 is false: enough


def test_the_tick_threshold_just_above_one_refuses_one_tick(tmp_path):
    tick_s = 51840.0 / 1.000005
    assert 1 < h.TICK_COVERAGE * 30 * 86400 / tick_s < 1.0000116
    pub_log(day=30, tick_s=tick_s, ticks=1).seed()
    with pytest.raises(h.Refusal, match="only 1 proof_tick events cover 30 days"):
        h.publish(30, out_dir(tmp_path))


def test_the_tick_threshold_just_below_one_accepts_one_tick(tmp_path):
    tick_s = 51840.0 / 0.999995
    assert 0.9999884 < h.TICK_COVERAGE * 30 * 86400 / tick_s < 1
    pub_log(day=30, tick_s=tick_s, ticks=1).seed()
    assert h.publish(30, out_dir(tmp_path))["day"] == 30


def test_thirty_days_want_more_ticks_than_seven(tmp_path):
    # 0.02 * 30 * 86400 / 600 = 86.4, but 0.02 * 7 * 86400 / 600 = 20.16
    pub_log(day=30, tick_s=600, ticks=60, runner=True).seed()
    with pytest.raises(h.Refusal, match="only 60 proof_tick events cover 30 days at tick_s 600"):
        h.publish(30, out_dir(tmp_path))


def test_ticks_before_the_start_and_a_runner_started_before_it_are_not_the_runs(tmp_path):
    log = Log()
    log.add("runner_started", {"runner": "old"}, at=-5)
    log.add("proof_started", {"run_id": RID, "tick_s": 86400}, actor="l3.f26", at=0)
    log.add("proof_checkpoint", {"run_id": RID, "day": 7}, actor="l3.f26", at=7 * DAY)
    log.seed()
    assert h.publish(7, out_dir(tmp_path))["clean_stops"] == 0  # nothing in the window: no coverage demanded


def test_a_tick_right_after_the_start_is_counted(tmp_path):
    log = Log()
    log.add("proof_started", {"run_id": RID, "tick_s": 86400}, actor="l3.f26", at=0)
    log.add("proof_tick", {"run_id": RID, "runner": "r"}, actor="l3.f26", at=1)
    log.add("runner_started", {"runner": "r"}, at=2)
    log.add("proof_checkpoint", {"run_id": RID, "day": 7}, actor="l3.f26", at=7 * DAY)
    log.seed()
    assert h.publish(7, out_dir(tmp_path))["day"] == 7  # one tick is enough for tick_s 86400


def test_a_tick_of_this_run_logged_before_its_start_is_not_counted(tmp_path):
    log = Log()
    log.add("proof_tick", {"run_id": RID, "runner": "r"}, actor="l3.f26", at=-5)
    log.add("proof_started", {"run_id": RID, "tick_s": 86400}, actor="l3.f26", at=0)
    log.add("runner_started", {"runner": "r"}, at=1)
    log.add("proof_checkpoint", {"run_id": RID, "day": 7}, actor="l3.f26", at=7 * DAY)
    log.seed()
    with pytest.raises(h.Refusal, match="only 0 proof_tick events"):
        h.publish(7, out_dir(tmp_path))


def test_the_tick_length_defaults_to_three_hundred_when_the_start_has_none(tmp_path):
    # 0.02 * 7 * 86400 / 300 = 40.32
    def build(n):
        log = Log()
        log.add("proof_started", {"run_id": RID}, actor="l3.f26", at=0)
        for i in range(n):
            log.add("proof_tick", {"run_id": RID, "runner": "r"}, actor="l3.f26", at=1 + i * 0.001)
        log.add("proof_checkpoint", {"run_id": RID, "day": 7}, actor="l3.f26", at=7 * DAY)
        log.seed()

    build(40)
    with pytest.raises(h.Refusal, match="at tick_s 300"):
        h.publish(7, out_dir(tmp_path))
