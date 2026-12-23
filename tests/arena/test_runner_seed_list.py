"""F04 builder tests: runner.run with the gate's own seeds (audit GATE-7) and the loopback grant."""
import json

import pytest
from judge_fakes import ScriptedExecutor, write_tasks

from tanishi.arena.runner import run
from tanishi.arena.task import load_task


def _tasks(tmp_path):
    return [load_task(p) for p in sorted(write_tasks(tmp_path / "tasks").glob("*.yaml"))]


def test_explicit_seeds_reach_the_executor_and_the_rows(tmp_path, outer_db):
    tasks = _tasks(tmp_path)
    res = run(tasks, "config:x", [12, 11, 40], executor=ScriptedExecutor("half"))
    assert res.seeds == 3 and res.seed_values == (12, 11, 40)
    assert sorted({r.seed for r in res.results}) == [11, 12, 40]
    # "half" answers only on even seeds, so the score shows which seed the executor saw.
    assert {(r.seed, r.score) for r in res.results} == {(12, 1.0), (11, 0.0), (40, 1.0)}
    rows = outer_db.execute("SELECT seed, meta FROM experiments").fetchall()
    assert sorted(seed for seed, _ in rows) == sorted([11, 12, 40] * 3)
    assert {json.loads(meta)["run_id"] for _, meta in rows} == {res.run_id}


def test_a_count_still_means_range(tmp_path, outer_db):
    res = run(_tasks(tmp_path)[:1], "config:x", 2, executor=ScriptedExecutor("right"))
    assert res.seed_values == (0, 1) and [r.seed for r in res.results] == [0, 1]


@pytest.mark.parametrize("seeds,error", [
    ([], ValueError), ([1, 1], ValueError), ([1.0], TypeError), ([True], TypeError), ("12", TypeError),
    (0, ValueError), (2.0, TypeError),
])
def test_bad_seeds_are_refused_before_anything_runs(tmp_path, outer_db, seeds, error):
    with pytest.raises(error):
        run(_tasks(tmp_path), "config:x", seeds, executor=ScriptedExecutor("right"))
    assert outer_db.execute("SELECT COUNT(*) FROM experiments").fetchone()[0] == 0


@pytest.mark.parametrize("ports", [(0,), (1, 1), ("80",)])
def test_bad_loopback_ports_are_refused(tmp_path, ports):
    with pytest.raises((TypeError, ValueError)):
        run(_tasks(tmp_path), "config:x", 1, executor=ScriptedExecutor("right"), loopback_ports=ports)
