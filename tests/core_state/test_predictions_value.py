"""Builder tests for CS5 value predictions (predict_value / resolve_value), added for F05.

The loop runner predicts a gain, {"gain": 0.05}, not a success. These pin that such a row is stored exactly as given,
resolves once with the error per field, stays out of the Brier score, and cannot be resolved the wrong way.
"""
import json
import math

import pytest

from tanishi.core_state import events
from tanishi.core_state import predictions as P
from tanishi.core_state.db import open_db


def _row(pid):
    conn = open_db()
    try:
        return conn.execute("SELECT about, expected, confidence, actual, resolved_at, score FROM predictions "
                            "WHERE id = ?", (pid,)).fetchone()
    finally:
        conn.close()


def test_value_prediction_is_stored_exactly_and_unresolved():
    pid = P.predict_value("loop:p-03", {"gain": 0.05})
    about, expected, confidence, actual, resolved_at, score = _row(pid)
    assert about == "loop:p-03"
    assert json.loads(expected) == {"gain": 0.05}
    assert confidence == 0.5
    assert actual is None and resolved_at is None and score is None


def test_resolve_value_returns_the_error_and_stores_actual_as_given():
    pid = P.predict_value("loop:p-03", {"gain": 0.05}, 0.8)
    err = P.resolve_value(pid, {"gain": 0.2, "confirm_gain": 0.19})
    assert err == {"gain": pytest.approx(0.15)}
    _, _, confidence, actual, resolved_at, score = _row(pid)
    assert confidence == 0.8
    assert json.loads(actual) == {"gain": 0.2, "confirm_gain": 0.19}
    assert resolved_at is not None
    assert score is None  # no Brier score: there is no success field to score


def test_value_predictions_stay_out_of_calibration_and_the_tool_forecaster():
    before = P.calibration("")
    pid = P.predict_value("loop:p-01", {"gain": 0.3})
    P.resolve_value(pid, {"gain": -0.1})
    assert P.calibration("") == before
    assert P.calibration("loop:")["n"] == 0


def test_resolving_twice_raises_and_changes_nothing():
    pid = P.predict_value("loop:p-01", {"gain": 0.3})
    P.resolve_value(pid, {"gain": 0.1})
    first = _row(pid)
    with pytest.raises(P.AlreadyResolvedError):
        P.resolve_value(pid, {"gain": 0.9})
    assert _row(pid) == first


def test_the_two_kinds_cannot_be_resolved_the_wrong_way():
    value = P.predict_value("loop:p-01", {"gain": 0.3})
    success = P.predict("tool:x", {"success": True}, 0.9)
    with pytest.raises(ValueError):
        P.resolve(value, {"success": True})
    with pytest.raises(ValueError):
        P.resolve_value(success, {"gain": 0.1})
    assert _row(value)[4] is None and _row(success)[4] is None  # both still open
    assert P.resolve(success, {"success": True}) == pytest.approx(0.01)
    assert P.resolve_value(value, {"gain": 0.3}) == {"gain": pytest.approx(0.0)}


@pytest.mark.parametrize("expected, error", [
    ({}, ValueError),
    ({"success": True}, ValueError),
    ({"gain": float("nan")}, ValueError),
    ({"gain": math.inf}, ValueError),
    ({"gain": True}, TypeError),
    ({"gain": "0.1"}, TypeError),
    ([0.1], TypeError),
])
def test_bad_expected_values_are_refused_and_nothing_is_written(expected, error):
    conn = open_db()
    try:
        P.calibration("")  # migrate
        n = conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0]
    finally:
        conn.close()
    with pytest.raises(error):
        P.predict_value("loop:x", expected)
    conn = open_db()
    try:
        assert conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0] == n
    finally:
        conn.close()


@pytest.mark.parametrize("confidence", [-0.1, 1.5, float("nan")])
def test_bad_confidence_is_refused(confidence):
    with pytest.raises(ValueError):
        P.predict_value("loop:x", {"gain": 0.1}, confidence)


def test_bad_actual_is_refused_and_the_prediction_stays_open():
    pid = P.predict_value("loop:x", {"gain": 0.1})
    for bad in ({"gain": float("nan")}, {}, {"success": False}, "0.1"):
        with pytest.raises((TypeError, ValueError)):
            P.resolve_value(pid, bad)
    assert _row(pid)[4] is None
    with pytest.raises(LookupError):
        P.resolve_value("pred_missing", {"gain": 0.1})


def test_value_predictions_write_events_and_the_chain_verifies():
    with events.task_scope("run-1"):
        pid = P.predict_value("loop:p-03", {"gain": 0.05})
        P.resolve_value(pid, {"gain": 0.04})
    made = [e for e in events.iter_events("prediction") if e.payload.get("id") == pid]
    done = [e for e in events.iter_events("prediction_resolved") if e.payload.get("id") == pid]
    assert made and made[0].payload["expected"] == {"gain": 0.05} and made[0].payload["task_id"] == "run-1"
    assert done and done[0].payload["actual"] == {"gain": 0.04} and done[0].payload["score"] is None
    ok, bad = events.verify_chain(open_db())
    assert ok and bad is None
