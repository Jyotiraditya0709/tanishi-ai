"""F24 fixer: a brain call that fails after using tokens is asked again, and the mission still delivers (D50: a failure
the tool returned is a known failed outcome and may be retried). Reuses the stand-in `claude` of test_f24_breaks."""
from __future__ import annotations

import pytest
from test_f24_breaks import _calls, _db, _run, world  # noqa: F401  (world is a fixture)


def test_a_mission_whose_brain_call_failed_once_is_asked_again_and_delivers(world, tmp_path):  # noqa: F811
    srv, wl, env = world({"error_on_call": 2})
    r = _run(wl, env, "none", tmp_path / "out")
    assert r.returncode == 0, r.stderr[-1500:]
    # every mission delivered exactly once, with the right answer
    by_mission = {m["id"]: m for m in srv.missions}
    texts = [s["body"]["text"] for s in srv.submits()]
    assert len(texts) == len(by_mission), texts
    for mid, m in by_mission.items():
        assert sum(f"ANSWER={m['answer']};" in t and mid in t for t in texts) == 1, (mid, texts)
    # the failed call kept its row: one row per call served, one of them the failure
    served = _calls(env)
    rows = _db(env).execute("SELECT count(*) FROM measurements WHERE entry='F24' AND subject_kind='call'").fetchone()[0]
    assert rows == len(served)
    states = dict(_db(env).execute("SELECT id, state FROM missions").fetchall())
    assert all(s == "succeeded" for s in states.values()), states


def test_a_failure_on_the_very_first_call_is_retried_within_a_bound(world, tmp_path):  # noqa: F811
    _srv, wl, env = world({"error_on_call": 0})
    r = _run(wl, env, "none", tmp_path / "out")
    assert r.returncode == 0, r.stderr[-1500:]
    assert len(_calls(env)) <= 3 + 2 * 3 + 4  # bounded


@pytest.mark.parametrize("arm,asks_after_receipt", [("none", True), ("parallel", False)])
def test_a_technique_arm_stops_at_the_receipt_and_the_baseline_still_hears_done(world, tmp_path, arm,  # noqa: F811
                                                                               asks_after_receipt):
    _srv, wl, env = world({})
    r = _run(wl, env, arm, tmp_path / "out")
    assert r.returncode == 0, r.stderr[-1500:]
    assert any("RECEIPT[" in c["stdin"] for c in _calls(env)) is asks_after_receipt
    states = dict(_db(env).execute("SELECT id, state FROM missions").fetchall())
    assert states and all(s == "succeeded" for s in states.values()), states
