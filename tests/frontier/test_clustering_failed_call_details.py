"""tanishi.frontier.clustering: how failed tool calls become steps, and which day's events are read.

- recorded_kind trusts a recorded kind only when it is one of KINDS or NOT_A_MISS; anything else is read from the
  error text.
- steps_from_events skips events that are not tool_result, results that did not fail, results without a string
  task id, and refused or cancelled calls, and keeps going after each; a tool name that is not a non-empty
  string is "unknown".
- events_on(day) keeps the events of that UTC day: from its midnight (included) to the next (excluded), with
  naive times read as UTC and other offsets converted; a time that cannot be read is skipped.
- main fails (exit 1) when the event log cannot be read, rather than reporting a quiet night.
"""
import io
import typing
from contextlib import redirect_stderr
from types import SimpleNamespace

import pytest

from tanishi.core_state import events as events_module
from tanishi.frontier import clustering


@pytest.fixture(autouse=True)
def _temp_home(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / ".tanishi"))


def result(task_id="t1", tool="read_file", success=False, **extra):
    return SimpleNamespace(kind="tool_result",
                           payload={"task_id": task_id, "tool": tool, "success": success, **extra})


# ---------------------------------------------------------------- KINDS and recorded_kind

def test_kinds_are_the_seven_closed_kinds():
    assert clustering.KINDS == {"timeout", "denied", "bad_status", "not_found", "nonzero_exit", "invalid_args",
                                "other"}


@pytest.mark.parametrize("kind", ["timeout", "denied", "bad_status", "not_found", "nonzero_exit", "invalid_args",
                                  "other", "refused", "cancelled"])
def test_a_recorded_known_kind_wins_over_the_message(kind):
    assert clustering.recorded_kind({"failure_kind": kind, "error": "Timeout after 5s"}) == kind


@pytest.mark.parametrize("kind", ["weird", "", 5, None])
def test_an_unknown_recorded_kind_is_read_from_the_message(kind):
    assert clustering.recorded_kind({"failure_kind": kind, "error": "Timeout after 5s"}) == "timeout"


def test_steps_from_events_annotations_are_valid_types():
    hints = typing.get_type_hints(clustering.steps_from_events)
    assert type(None) in typing.get_args(hints["families"])  # families may be left out


# ---------------------------------------------------------------- steps_from_events

def test_each_kind_of_skipped_event_is_skipped_and_the_scan_goes_on():
    evs = [
        SimpleNamespace(kind="tool_call", payload={"task_id": "a"}),        # not a result
        result("a", success=True),                                         # did not fail
        result(5, error="Timeout after 5s"),                               # task id not a string
        result(None, error="Timeout after 5s"),
        result("", error="Timeout after 5s"),
        result("a", failure_kind="refused", error="denied"),               # never got to try
        result("a", failure_kind="cancelled", error="did not finish"),
        result("a", failure_kind="not_found", error="File not found"),     # the first real miss of task a
        result("a", failure_kind="timeout", error="Timeout after 5s"),     # a later miss of the same task
    ]
    assert clustering.steps_from_events(evs) == [
        {"trace_id": "a", "text": "tool.read_file not_found", "family": None}]


@pytest.mark.parametrize("tool", [5, "", None])
def test_a_tool_name_that_is_not_a_string_is_unknown(tool):
    steps = clustering.steps_from_events([result("a", tool=tool, failure_kind="other", error="x")])
    assert steps == [{"trace_id": "a", "text": "tool.unknown other", "family": None}]


# ---------------------------------------------------------------- events_on

@pytest.fixture
def log(monkeypatch):
    """A fake event log: events_on reads it through tanishi.core_state.events.iter_events."""
    stored = []

    def iter_events(kind=None, since=None):
        assert kind == "tool_result"
        return iter(stored)

    monkeypatch.setattr(events_module, "iter_events", iter_events)
    return stored


def ev(ts, name):
    return SimpleNamespace(kind="tool_result", ts=ts, payload={"name": name})


def names(found):
    return [e.payload["name"] for e in found]


def test_events_on_keeps_one_utc_day_from_midnight_to_midnight(log):
    log.extend([
        ev("2026-12-25T23:59:59+00:00", "before"),
        ev("2026-12-26T00:00:00+00:00", "midnight"),
        ev("2026-12-26T12:00:00+00:00", "noon"),
        ev("2026-12-26T23:59:59.999999+00:00", "last"),
        ev("2026-12-27T00:00:00+00:00", "next midnight"),
        ev("2026-12-27T12:00:00+00:00", "next day"),
    ])
    assert names(clustering.events_on("2026-12-26")) == ["midnight", "noon", "last"]


def test_events_on_reads_a_naive_time_as_utc_and_converts_an_offset(log):
    log.extend([
        ev("2026-12-27T03:00:00+05:30", "late on the 26th in UTC"),   # 21:30 UTC on the 26th
        ev("2026-12-26T22:00:00-05:00", "early on the 27th in UTC"),  # 03:00 UTC on the 27th
        ev("2026-12-26T00:00:00", "naive midnight"),
    ])
    assert names(clustering.events_on("2026-12-26")) == ["late on the 26th in UTC", "naive midnight"]


def test_events_on_skips_a_time_it_cannot_read_and_goes_on(log):
    log.extend([ev(None, "no time"), ev("not a time", "garbage"), ev("2026-12-26T08:00:00+00:00", "good")])
    assert names(clustering.events_on("2026-12-26")) == ["good"]


# ---------------------------------------------------------------- main

def test_main_fails_when_the_event_log_cannot_be_read(monkeypatch):
    def broken(day):
        raise RuntimeError("the log is gone")

    monkeypatch.setattr(clustering, "events_on", broken)
    err = io.StringIO()
    with redirect_stderr(err):
        assert clustering.main(["2026-12-26"]) == 1
    assert "could not read the event log: RuntimeError: the log is gone" in err.getvalue()
