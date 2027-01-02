"""F04 strengthener tests for tanishi.arena.runner: the seed list and the loopback grant, without a sandbox.

`_isolated_attempt` is replaced by a recorder, so these check what `run` passes on and records, in milliseconds.
"""
from __future__ import annotations

import pytest
from judge_fakes import ScriptedExecutor, write_tasks

from tanishi.arena import runner
from tanishi.arena.task import load_task


@pytest.fixture
def tasks(tmp_path):
    return [load_task(p) for p in sorted(write_tasks(tmp_path / "tasks", n=2).glob("*.yaml"))]


@pytest.fixture
def attempts(monkeypatch):
    seen = []

    def fake(task, candidate, seed, executor, passthrough, loopback_ports=()):
        seen.append((task.id, seed, loopback_ports))
        if seed == 13:
            raise OverflowError("timer")
        return {"score": 1.0, "cost": 0.0, "reason": "ok", "failure_kind": None, "error": None}

    monkeypatch.setattr(runner, "_isolated_attempt", fake)
    return seen


@pytest.mark.parametrize("seeds,want", [
    (1, (0,)), (3, (0, 1, 2)), ([5], (5,)), ((9, 0, 4), (9, 0, 4)), (range(2, 4), (2, 3)), ([-1, 0], (-1, 0)),
    (iter([7, 8]), (7, 8)),
])
def test_seed_list_rules(seeds, want):
    assert runner._seed_list(seeds) == want


@pytest.mark.parametrize("seeds,error,word", [
    (0, ValueError, "at least 1"), (-2, ValueError, "at least 1"), (True, TypeError, "int or a list"),
    (False, TypeError, "int or a list"), ("1,2", TypeError, "int or a list"), (b"12", TypeError, "int or a list"),
    ({1: 1}, TypeError, "int or a list"), (None, TypeError, "int or a list"), (1.0, TypeError, "int or a list"),
    ([1, None], TypeError, "plain int"), ([False], TypeError, "plain int"), ([], ValueError, "at least one"),
    ([3, 4, 3], ValueError, "not repeat"),
])
def test_seed_list_refusals(seeds, error, word):
    with pytest.raises(error, match=word):
        runner._seed_list(seeds)


def test_run_uses_the_given_seeds_in_order_and_passes_the_ports(tasks, attempts, outer_db):
    res = runner.run(tasks, "config:x", [14, 12], executor=ScriptedExecutor("right"), loopback_ports=[4242, 80])
    assert attempts == [(t.id, s, (4242, 80)) for t in tasks for s in (14, 12)]
    assert res.seeds == 2 and res.seed_values == (14, 12)
    assert [r.seed for r in res.results] == [14, 12, 14, 12]
    assert all(r.error is None and r.failure_kind is None for r in res.results)


def test_a_count_gives_range_and_no_ports_by_default(tasks, attempts, outer_db):
    res = runner.run(tasks[:1], "config:x", 2, executor=ScriptedExecutor("right"))
    assert attempts == [(tasks[0].id, 0, ()), (tasks[0].id, 1, ())]
    assert res.seed_values == (0, 1) and res.seeds == 2


def test_the_error_class_of_a_failed_attempt_is_on_the_result(tasks, attempts, outer_db):
    res = runner.run(tasks[:1], "config:x", [12, 13], executor=ScriptedExecutor("right"))
    by_seed = {r.seed: r for r in res.results}
    assert by_seed[12].error is None and by_seed[12].score == 1.0
    assert by_seed[13].error == "OverflowError" and by_seed[13].failure_kind == "infra" and by_seed[13].score == 0.0


def test_an_empty_task_set_keeps_its_seeds(attempts, outer_db):
    res = runner.run([], "config:x", [3, 4, 5], executor=ScriptedExecutor("right"))
    assert res.results == () and res.seeds == 3 and res.seed_values == (3, 4, 5)
    assert attempts == []


def test_bad_ports_are_refused_before_any_attempt(tasks, attempts, outer_db):
    for ports in ([65536], [True], "80"):
        with pytest.raises((TypeError, ValueError)):
            runner.run(tasks, "config:x", 1, executor=ScriptedExecutor("right"), loopback_ports=ports)
    assert attempts == []


def test_seed_result_and_run_result_defaults():
    r = runner.SeedResult("t", 1, 1.0, 0.0, "ok", "id")
    assert r.failure_kind is None and r.error is None
    assert runner.RunResult("r", "c", "s", 0, ()).seed_values == ()
