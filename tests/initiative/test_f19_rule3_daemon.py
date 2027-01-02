"""F19 rule 3: tanishi/initiative/daemon.py, driven with a scripted clock so no test sleeps.

The loop reads time.monotonic() for passes and datetime.now(UTC) for reports. Both are replaced here, and
`stop.wait(POLL_S)` is the only place the script advances them, so each test says exactly when things happen.
Fakes: run_pass (never touches the Core State), reports.build and reports.write (where a test is about timing).
"""
from __future__ import annotations

import json
import logging
import signal
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from tanishi.core_state import events
from tanishi.core_state.db import migrate, open_db, tanishi_home
from tanishi.initiative import daemon, report
from tanishi.initiative.daemon import (
    DEBOUNCE_S,
    POLL_S,
    REPORT_DELAY_S,
    TRIGGER_KINDS,
    _last_event_id,
    _last_report_end,
    _new_trigger,
)
from tanishi.initiative.policy import Policy
from tanishi.initiative.propose import ACTOR, PassResult
from tanishi.initiative.timeutil import iso

W0 = datetime(2027, 3, 1, 12, 0, 0, tzinfo=UTC)


class Clock:
    def __init__(self, mono: float, wall: datetime) -> None:
        self.mono, self.wall = mono, wall


class FakeStop:
    """wait() is one tick: run the next scripted step, which moves the clocks and may add events or stop."""

    def __init__(self, clock: Clock, steps: list[Any]) -> None:
        self.clock, self.steps, self.waits, self.flag = clock, list(steps), [], False

    def is_set(self) -> bool:
        return self.flag

    def set(self) -> None:
        self.flag = True

    def wait(self, timeout: float) -> bool:
        self.waits.append(timeout)
        if not self.steps:
            self.flag = True
            return True
        step = self.steps.pop(0)
        if callable(step):
            step(self.clock)
        else:
            if "mono" in step:
                self.clock.mono = step["mono"]
            if "wall" in step:
                self.clock.wall = step["wall"]
            for kind, actor in step.get("emit", []):
                events.emit(kind, {"x": 1}, actor=actor)
            if step.get("stop"):
                self.flag = True
        return self.flag


class Harness:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, mono: float = 0.5, wall: datetime = W0) -> None:
        self.clock = Clock(mono, wall)
        self.passes: list[tuple[str, float]] = []
        self.builds: list[tuple[datetime, datetime]] = []
        self.written: list[tuple[dict, Any]] = []
        self.pass_raises: list[Exception] = []
        self.build_raises = False

        class FakeDT(datetime):
            @classmethod
            def now(cls, tz=None):  # type: ignore[override]
                return self.clock.wall

        monkeypatch.setattr(daemon, "time", SimpleNamespace(monotonic=lambda: self.clock.mono))
        monkeypatch.setattr(daemon, "datetime", FakeDT)
        monkeypatch.setattr(daemon, "run_pass", self._run_pass)
        monkeypatch.setattr(report, "build", self._build)
        monkeypatch.setattr(report, "write", lambda data, path: self.written.append((data, path)))

    def _run_pass(self, policy: Policy, trigger: str) -> PassResult:
        self.passes.append((trigger, self.clock.mono))
        if self.pass_raises:
            raise self.pass_raises.pop(0)
        return PassResult(made=["a", "b"], started=["a"], waiting=["b"])

    def _build(self, since: datetime, until: datetime, *rest: Any) -> dict:
        self.builds.append((since, until))
        if self.build_raises:
            raise RuntimeError("boom")
        return {"since": since.isoformat(), "until": until.isoformat()}

    def run(self, steps: list[Any], interval: float = 1000.0, report_every: float = 10**7) -> tuple[int, FakeStop]:
        stop = FakeStop(self.clock, steps)
        return daemon.run(Policy(), interval, report_every, stop), stop


@pytest.fixture
def db() -> sqlite3.Connection:
    c = open_db()
    migrate(c)
    yield c
    c.close()


@pytest.fixture
def h(monkeypatch: pytest.MonkeyPatch, db: sqlite3.Connection) -> Harness:
    return Harness(monkeypatch)


def test_constants() -> None:
    assert (POLL_S, DEBOUNCE_S, REPORT_DELAY_S) == (0.4, 0.3, 0.5)
    assert TRIGGER_KINDS == ("dead_letter", "step_failed", "mission_state", "mission_created", "measurement")


# ---------------------------------------------------------------- the pass schedule


def test_scheduled_passes_fire_on_the_interval_and_at_the_start(h: Harness) -> None:
    code, stop = h.run([{"mono": 100.4}, {"mono": 0.5 + 100}, {"mono": 150.0}, {"mono": 200.4}, {"mono": 0.5 + 100 + 100}], interval=100.0)
    assert code == 0
    assert h.passes == [("schedule", 0.5), ("schedule", 100.5), ("schedule", 200.5)]
    assert stop.waits and set(stop.waits) == {POLL_S}


def test_first_pass_is_at_once_even_early_on_the_clock(h: Harness) -> None:
    h.clock.mono = 0.25
    h.run([{"mono": 0.3}])
    assert h.passes == [("schedule", 0.25)]


def test_a_quiet_run_makes_only_scheduled_passes(h: Harness) -> None:
    steps = [{"mono": 0.5 + 0.2 * i} for i in range(1, 30)]
    h.run(steps, interval=1000.0)
    assert h.passes == [("schedule", 0.5)]


def test_an_event_pass_waits_out_the_debounce_and_is_labelled_event(h: Harness) -> None:
    t = 10.1
    h.clock.mono = 10.0
    steps = [
        {"mono": t, "emit": [("step_failed", "l3.f12")]},
        {"mono": 10.3},
        {"mono": 10.3, "emit": [("dead_letter", "l3.f13")]},   # a second event must not push the pass back
        {"mono": t + DEBOUNCE_S},                              # exactly when the pass is due
        {"mono": 10.5},
        {"mono": 10.9},
    ]
    h.run(steps)
    assert h.passes == [("schedule", 10.0), ("event", t + DEBOUNCE_S)]


def test_a_pass_due_exactly_now_is_a_schedule_pass(h: Harness) -> None:
    h.clock.mono = 10.0
    h.run([{"mono": 10.0 + 50}, {"mono": 10.0 + 50 + 1}], interval=50.0)
    assert h.passes == [("schedule", 10.0), ("schedule", 60.0)]


def test_an_event_due_at_the_same_time_as_a_scheduled_pass_runs_once_as_schedule(h: Harness) -> None:
    h.clock.mono = 10.0
    steps = [{"mono": 10.0, "emit": [("measurement", "l3.f24")]}, {"mono": 10.0 + DEBOUNCE_S}]
    h.run(steps, interval=DEBOUNCE_S)          # next_pass = 10.0 + 0.3 as well
    assert h.passes[0] == ("schedule", 10.0)
    assert h.passes[1] == ("schedule", 10.0 + DEBOUNCE_S) and len(h.passes) == 2


@pytest.mark.parametrize("kind", TRIGGER_KINDS)
def test_each_trigger_kind_from_someone_else_starts_an_event_pass(h: Harness, kind: str) -> None:
    h.run([{"mono": 0.6, "emit": [(kind, "l3.f99")]}, {"mono": 0.7}, {"mono": 1.2}, {"mono": 1.3}])
    assert [p[0] for p in h.passes] == ["schedule", "event"]


def test_her_own_events_and_other_kinds_start_nothing(h: Harness) -> None:
    steps = [{"mono": 1.0 + i, "emit": [("step_failed", ACTOR), ("proposal_made", "l3.f12"), ("tool_call", "x")]}
             for i in range(5)]
    h.run(steps)
    assert h.passes == [("schedule", 0.5)]


def test_events_from_before_the_start_are_not_new(h: Harness) -> None:
    events.emit("dead_letter", {}, actor="l3.f13")
    h.run([{"mono": 1.0}, {"mono": 2.0}, {"mono": 3.0}])
    assert h.passes == [("schedule", 0.5)]


def test_a_failed_event_poll_is_logged_and_is_not_a_trigger(h: Harness, monkeypatch: pytest.MonkeyPatch,
                                                            caplog: pytest.LogCaptureFixture) -> None:
    real = daemon._new_trigger
    calls = {"n": 0}

    def flaky(conn: sqlite3.Connection, after: int) -> tuple[bool, int]:
        calls["n"] += 1
        if calls["n"] == 2:
            raise sqlite3.OperationalError("database is locked")
        return real(conn, after)

    monkeypatch.setattr(daemon, "_new_trigger", flaky)
    with caplog.at_level(logging.WARNING, logger="tanishi.initiative"):
        code, _ = h.run([{"mono": 1.0}, {"mono": 2.0}, {"mono": 3.0}, {"mono": 4.0}])
    assert code == 0 and calls["n"] >= 4
    assert any("event poll failed: database is locked" in r.getMessage() for r in caplog.records)
    assert h.passes == [("schedule", 0.5)]


def test_a_failing_pass_is_logged_and_tried_again_on_the_interval(h: Harness, caplog: pytest.LogCaptureFixture) -> None:
    h.pass_raises = [RuntimeError("model down")]
    with caplog.at_level(logging.INFO, logger="tanishi.initiative"):
        code, _ = h.run([{"mono": 5.0}, {"mono": 0.5 + 10}, {"mono": 11.0}], interval=10.0)
    assert code == 0
    assert h.passes == [("schedule", 0.5), ("schedule", 10.5)]
    msgs = [r.getMessage() for r in caplog.records]
    assert any("pass failed; will try again" in m for m in msgs)
    assert "pass made 2 proposals (1 started)" in msgs


def test_a_pass_that_made_nothing_logs_nothing(h: Harness, monkeypatch: pytest.MonkeyPatch,
                                               caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(daemon, "run_pass", lambda policy, trigger: PassResult([], [], []))
    with caplog.at_level(logging.INFO, logger="tanishi.initiative"):
        h.run([{"mono": 1.0}])
    assert [r for r in caplog.records if "pass made" in r.getMessage()] == []


def test_sigterm_and_sigint_handlers_stop_the_loop(h: Harness) -> None:
    saved = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            stop = FakeStop(h.clock, [])
            stop.steps = [lambda c, s=sig: signal.getsignal(s)(s, None)]
            # the handler only sets the stop flag; the loop then ends without another pass
            assert daemon.run(Policy(), 1000.0, 10**7, stop) == 0
            assert stop.flag is True
            assert not callable(saved[sig]) or signal.getsignal(sig) is not saved[sig]
    finally:
        for s, old in saved.items():
            signal.signal(s, old)


def test_handlers_are_not_installed_off_the_main_thread(h: Harness) -> None:
    before = signal.getsignal(signal.SIGTERM)
    out: list[int] = []
    t = threading.Thread(target=lambda: out.append(daemon.run(Policy(), 1000.0, 10**7, FakeStop(h.clock, []))))
    t.start()
    t.join(20)
    assert out == [0] and signal.getsignal(signal.SIGTERM) is before


# ---------------------------------------------------------------- weekly reports


def published(h: Harness, db: sqlite3.Connection) -> list[dict]:
    return [e.payload for e in events.iter_events("weekly_report")]


def test_a_report_is_written_a_moment_after_its_boundary_then_the_next_window_starts(h: Harness,
                                                                                    db: sqlite3.Connection) -> None:
    due1 = W0 + timedelta(seconds=3600)
    due2 = W0 + timedelta(seconds=7200)
    delay = timedelta(seconds=REPORT_DELAY_S)
    h.run([
        {"wall": due1 - timedelta(seconds=0.4)},      # before the boundary
        {"wall": due1 + delay - timedelta(microseconds=1)},
        {"wall": due1 + delay},                       # exactly the boundary plus the delay
        {"wall": due1 + timedelta(seconds=1800)},
        {"wall": due2 + delay - timedelta(microseconds=1)},
        {"wall": due2 + delay},
        {"wall": due2 + timedelta(seconds=100)},
    ], report_every=3600.0)
    assert h.builds == [(W0, due1), (due1, due2)]
    assert [p for _, p in h.written] == [tanishi_home() / "reports" / "weekly-20270301T130000Z.json",
                                         tanishi_home() / "reports" / "weekly-20270301T140000Z.json"]
    assert h.written[0][0] == {"since": W0.isoformat(), "until": due1.isoformat()}
    assert published(h, db) == [
        {"since": iso(W0), "until": iso(due1), "file": "weekly-20270301T130000Z.json"},
        {"since": iso(due1), "until": iso(due2), "file": "weekly-20270301T140000Z.json"}]
    assert {e.actor for e in events.iter_events("weekly_report")} == {ACTOR}


def test_no_report_before_the_boundary(h: Harness, db: sqlite3.Connection) -> None:
    h.run([{"wall": W0 + timedelta(seconds=100)}, {"wall": W0 + timedelta(seconds=3599)},
           {"wall": W0 + timedelta(seconds=3600)}], report_every=3600.0)
    assert h.builds == [] and published(h, db) == []


def test_a_failed_report_is_logged_and_the_window_still_moves_on(h: Harness, db: sqlite3.Connection,
                                                                 caplog: pytest.LogCaptureFixture) -> None:
    h.build_raises = True
    due1 = W0 + timedelta(seconds=60)
    due2 = W0 + timedelta(seconds=120)
    delay = timedelta(seconds=REPORT_DELAY_S)
    with caplog.at_level(logging.ERROR, logger="tanishi.initiative"):
        code, _ = h.run([{"wall": due1 + delay}, {"wall": due2 + delay}], report_every=60.0)
    assert code == 0
    assert h.builds == [(W0, due1), (due1, due2)]
    assert published(h, db) == [] and h.written == []
    assert sum("report failed" in r.getMessage() for r in caplog.records) == 2


def test_a_restart_continues_from_where_the_last_report_ended(h: Harness, db: sqlite3.Connection) -> None:
    last_end = W0 - timedelta(days=2)
    events.emit("weekly_report", {"since": iso(last_end - timedelta(days=7)), "until": iso(last_end), "file": "x"},
                actor=ACTOR)
    events.emit("weekly_report", {"until": iso(W0 + timedelta(days=30))}, actor="someone.else")
    due = last_end + timedelta(seconds=3600)
    h.run([{"wall": W0 + timedelta(seconds=10)}], report_every=3600.0)
    assert h.builds[0] == (last_end, due)     # the old boundary is long past, so it is written at once
    assert h.builds[1][0] == due              # and the next window starts where this one ended


def test_the_first_report_window_starts_now_without_a_history(h: Harness) -> None:
    h.clock.wall = W0 + timedelta(hours=5)
    h.run([{"wall": W0 + timedelta(hours=7)}], report_every=3600.0)
    assert h.builds[0][0] == W0 + timedelta(hours=5)


# ---------------------------------------------------------------- the helpers


class Row:
    def __init__(self, row: Any) -> None:
        self.row = row

    def execute(self, *a: Any) -> Row:
        return self

    def fetchone(self) -> Any:
        return self.row


def test_last_report_end_reads_the_newest_of_her_own(db: sqlite3.Connection) -> None:
    assert _last_report_end(db) is None
    events.emit("weekly_report", {"until": "2027-01-01T00:00:00Z"}, actor=ACTOR)
    events.emit("weekly_report", {"until": "2027-02-01T00:00:00+00:00"}, actor=ACTOR)
    events.emit("weekly_report", {"until": "2029-01-01T00:00:00Z"}, actor="other")
    events.emit("other_kind", {"until": "2030-01-01T00:00:00Z"}, actor=ACTOR)
    assert _last_report_end(db) == datetime(2027, 2, 1, tzinfo=UTC)


@pytest.mark.parametrize("payload", ["{not json", "[1, 2]", "null", '"text"', "3", "{}", '{"until": 5}',
                                     '{"until": "no"}', None])
def test_last_report_end_is_none_when_the_payload_is_unusable(payload: str | None) -> None:
    assert _last_report_end(Row((payload,))) is None


def test_last_report_end_reads_the_first_column() -> None:
    assert _last_report_end(Row((json.dumps({"until": "2027-01-01T00:00:00Z"}),))) == datetime(2027, 1, 1, tzinfo=UTC)
    assert _last_report_end(Row(None)) is None


def test_last_event_id(db: sqlite3.Connection) -> None:
    base = _last_event_id(db)
    assert base == db.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]
    eid = events.emit("k", {}, actor="t")
    assert _last_event_id(db) == eid > base


def test_new_trigger_finds_only_someone_elses_trigger_kinds_after_the_mark(db: sqlite3.Connection) -> None:
    start = _last_event_id(db)
    assert _new_trigger(db, start) == (False, start)                       # nothing new: the mark is returned
    a = events.emit("step_failed", {}, actor=ACTOR)                        # hers
    b = events.emit("tool_call", {}, actor="l3.f12")                       # not a trigger kind
    assert _new_trigger(db, start) == (False, b) and a < b
    c = events.emit("dead_letter", {}, actor="l3.f13")
    d = events.emit("log_note", {}, actor="l3.f13")
    e = events.emit("log_note", {}, actor="l3.f13")
    assert _new_trigger(db, start) == (True, e) and c < d < e              # the newest id, not the first or second
    assert _new_trigger(db, c) == (False, e)                               # the trigger is at or before the mark
    assert _new_trigger(db, e) == (False, e)


def test_new_trigger_actor_must_differ_exactly(db: sqlite3.Connection) -> None:
    start = _last_event_id(db)
    events.emit("measurement", {}, actor=ACTOR + "x")
    assert _new_trigger(db, start)[0] is True
