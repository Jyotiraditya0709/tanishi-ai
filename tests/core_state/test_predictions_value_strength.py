"""F05 strengthener: CS5 value predictions (tanishi.core_state.predictions), pinned to their docstrings exactly.

predict_value() and resolve_value() were added for the loop runner (F05). These tests pin the error types and
messages, what is stored and emitted, the per-field error that resolve_value() returns, the refusal of the wrong
kind in both directions, and that the resolve hooks run for value predictions too. Temp Core State db only.
"""
from __future__ import annotations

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


def _raw(expected_text, about="loop:raw"):
    P.calibration("")  # migrate
    conn = open_db()
    try:
        with conn:
            conn.execute("INSERT INTO predictions (id, ts, about, expected, confidence) VALUES (?, ?, ?, ?, ?)",
                         ("pred_raw", "2026-12-27T00:00:00+00:00", about, expected_text, 0.5))
    finally:
        conn.close()
    return "pred_raw"


# ---------------------------------------------------------------- _check_values and _is_value_prediction


def test_check_values_returns_floats_for_every_field():
    out = P._check_values("expected", {"gain": 1, "cost": -0.5})
    assert out == {"gain": 1.0, "cost": -0.5} and all(type(v) is float for v in out.values())


@pytest.mark.parametrize("value, error, words", [
    ([1], TypeError, "expected must be a dict, got list"),
    ({}, ValueError, "expected must hold at least one field"),
    ({"success": True, "gain": 1}, ValueError, "expected holds 'success': that is a success prediction"),
    ({1: 0.5}, TypeError, "expected keys must be str"),
    ({"gain": True}, TypeError, "expected['gain'] must be a number"),
    ({"gain": None}, TypeError, "expected['gain'] must be a number"),
    ({"gain": math.nan}, ValueError, "expected['gain'] must be finite"),
    ({"gain": -math.inf}, ValueError, "expected['gain'] must be finite"),
])
def test_check_values_refusals(value, error, words):
    with pytest.raises(error) as info:
        P._check_values("expected", value)
    assert words in str(info.value) and type(info.value) is error


@pytest.mark.parametrize("expected, is_value", [({"gain": 0.1}, True), ({"success": True}, False),
                                                ({"success": True, "gain": 1}, False), ({}, False)])
def test_is_value_prediction(expected, is_value):
    assert P._is_value_prediction(expected) is is_value


# ---------------------------------------------------------------- predict_value


def test_predict_value_stores_redacted_about_and_emits_the_prediction():
    with events.task_scope("task-77"):
        pid = P.predict_value("loop:p-1", {"gain": 0.25}, 1)
    assert pid.startswith("pred_") and len(pid) == len("pred_") + 32
    about, expected, confidence, actual, resolved_at, score = _row(pid)
    assert about == "loop:p-1" and json.loads(expected) == {"gain": 0.25} and confidence == 1.0
    assert actual is None and resolved_at is None and score is None
    made = [e for e in events.iter_events(P.PREDICT_EVENT) if e.payload.get("id") == pid]
    assert len(made) == 1
    assert made[0].payload == {"id": pid, "about": "loop:p-1", "expected": {"gain": 0.25}, "confidence": 1.0,
                               "task_id": "task-77"}
    assert made[0].actor == P.ACTOR


@pytest.mark.parametrize("about, confidence, error, words", [
    (5, 0.5, TypeError, "about must be a str"),
    ("  ", 0.5, ValueError, "about must not be blank"),
    ("loop:x", True, TypeError, "confidence must be a number"),
    ("loop:x", "0.5", TypeError, "confidence must be a number"),
    ("loop:x", -0.001, ValueError, "confidence must be in [0, 1]"),
    ("loop:x", 1.001, ValueError, "confidence must be in [0, 1]"),
    ("loop:x", math.nan, ValueError, "confidence must be in [0, 1]"),
])
def test_predict_value_refusals_write_nothing(about, confidence, error, words):
    with pytest.raises(error) as info:
        P.predict_value(about, {"gain": 0.1}, confidence)
    assert str(info.value) == words
    P.calibration("")
    conn = open_db()
    try:
        assert conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0] == 0
    finally:
        conn.close()


@pytest.mark.parametrize("confidence", [0, 0.0, 1, 1.0])
def test_predict_value_accepts_the_ends_of_the_confidence_range(confidence):
    pid = P.predict_value("loop:x", {"gain": 0.1}, confidence)
    assert _row(pid)[2] == float(confidence)


# ---------------------------------------------------------------- resolve_value


def test_resolve_value_returns_errors_for_shared_fields_and_stores_actual():
    pid = P.predict_value("loop:x", {"gain": 0.5, "other": 2})
    err = P.resolve_value(pid, {"gain": 0.25, "extra": 9})
    assert err == {"gain": -0.25}
    _, _, _, actual, resolved_at, score = _row(pid)
    assert json.loads(actual) == {"gain": 0.25, "extra": 9} and resolved_at and score is None


def test_resolve_value_skips_stored_fields_that_are_not_numbers():
    pid = _raw(json.dumps({"gain": 0.5, "label": "x", "flag": True, "n": 2}))
    assert P.resolve_value(pid, {"gain": 1, "label": 3, "flag": 1, "n": 5}) == {"gain": 0.5, "n": 3.0}


def test_resolve_value_on_a_row_whose_expected_is_not_an_object_refuses_as_success():
    pid = _raw("[1, 2]")
    with pytest.raises(ValueError, match="predicts success, not values: use resolve"):
        P.resolve_value(pid, {"gain": 0.1})
    assert _row(pid)[4] is None


def test_resolve_value_refusals():
    with pytest.raises(TypeError, match="prediction_id must be a str"):
        P.resolve_value(5, {"gain": 0.1})
    with pytest.raises(LookupError, match="no prediction with id 'pred_none'"):
        P.resolve_value("pred_none", {"gain": 0.1})
    pid = P.predict_value("loop:x", {"gain": 0.5})
    with pytest.raises(TypeError, match=r"actual\['gain'\] must be a number"):
        P.resolve_value(pid, {"gain": "1"})
    P.resolve_value(pid, {"gain": 0.5})
    with pytest.raises(P.AlreadyResolvedError, match="was already resolved at"):
        P.resolve_value(pid, {"gain": 0.5})


def test_the_wrong_kind_is_refused_by_name_in_both_directions():
    value = P.predict_value("loop:x", {"gain": 0.5})
    success = P.predict("tool:x", {"success": True}, 0.9)
    with pytest.raises(ValueError) as info:
        P.resolve(value, {"success": True})
    assert str(info.value) == f"prediction {value!r} predicts values, not success: use resolve_value()"
    with pytest.raises(ValueError) as info:
        P.resolve_value(success, {"gain": 0.5})
    assert str(info.value) == f"prediction {success!r} predicts success, not values: use resolve()"
    assert _row(value)[4] is None and _row(success)[4] is None


def test_resolve_still_scores_a_success_prediction_with_brier():
    pid = P.predict("tool:x", {"success": False}, 0.8)
    assert P.resolve(pid, {"success": False}) == pytest.approx((0.8 - 1.0) ** 2)
    assert _row(pid)[5] == pytest.approx(0.04)


def test_resolve_value_emits_the_resolution_and_runs_the_hooks(monkeypatch):
    seen = []
    monkeypatch.setattr(P, "_resolve_hooks", [])
    P.on_resolve(lambda pid, expected: seen.append((pid, expected)))
    P.on_resolve(lambda pid, expected: 1 / 0)  # a failing hook does not undo the resolution
    with events.task_scope("task-9"):
        pid = P.predict_value("loop:x", {"gain": 0.5})
        assert P.resolve_value(pid, {"gain": 0.75}) == {"gain": 0.25}
    assert seen == [(pid, {"gain": 0.5})]
    done = [e for e in events.iter_events(P.RESOLVE_EVENT) if e.payload.get("id") == pid]
    assert len(done) == 1
    assert done[0].payload == {"id": pid, "about": "loop:x", "actual": {"gain": 0.75}, "score": None,
                               "task_id": "task-9"}
