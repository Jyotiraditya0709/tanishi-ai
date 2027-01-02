"""F12 rule-3 strengthening: the run loop of tanishi.missions.runner, driven with a fake clock and stubbed steps.

Names: tanishi.missions.runner. Nothing sleeps: the runner module's `time` is replaced by a clock the test moves, and
each step method the loop calls is replaced by one that writes a line in a log.
"""
# ruff: noqa: F811, RUF059, PLC3002
import json
import types

import pytest
from f12_rule3_kit import FakeBeat, FakeTime, world  # noqa: F401

from tanishi.missions import runner


def _step(n=1, mission="m1"):
    return runner.Step(id=n, mission_id=mission, seq=n, node_id=None, capability="c", input={}, idem_key=f"k{n}",
                       fence=1, attempt=1, brain=None)


class Rig:
    """A Runner whose every collaborator is a logging stub."""

    def __init__(self, world, monkeypatch, *, claims=(), foreign=(), recover=(), execute=None, **options):
        self.log, self.clock = [], FakeTime()
        monkeypatch.setattr(runner, "time", self.clock)
        self.r = r = world.runner(**options)
        self.claims, self.foreign, self.recover_values = list(claims), list(foreign), list(recover)
        self.execute_fn = execute

        def start():
            self.log.append("start")
            r.conn = types.SimpleNamespace(close=lambda: None)

        def claim():
            self.log.append("claim")
            return self.claims.pop(0) if self.claims else None

        def execute(step):
            self.log.append(("execute", step.id))
            if self.execute_fn:
                self.execute_fn(step)

        def foreign_live():
            self.log.append("foreign")
            return self.foreign.pop(0) if self.foreign else False

        def recover():
            self.log.append("recover")
            return self.recover_values.pop(0) if self.recover_values else 0

        for name, fn in {
            "start": start, "_claim": claim, "_execute": execute, "_foreign_live": foreign_live,
            "_recover": recover,
            "_settle_all": lambda: self.log.append("settle_all"),
            "_settle": lambda mid: self.log.append(("settle", mid)),
            "_quarantine": lambda step, exc: self.log.append(("quarantine", step.id, type(exc).__name__)),
            "_refused": lambda step: self.log.append(("refused", step.id)),
            "_stopped": lambda: self.log.append("stopped"),
            "close": lambda: self.log.append("close"),
        }.items():
            monkeypatch.setattr(r, name, fn)

    def count(self, what):
        return sum(1 for x in self.log if x == what)


def test_run_returns_locked_without_doing_anything_else(world, monkeypatch):
    rig = Rig(world, monkeypatch)

    def locked():
        raise runner.RunnerLocked("x")

    monkeypatch.setattr(rig.r, "start", locked)
    assert rig.r.run() == runner.EXIT_LOCKED == 4
    assert rig.log == []


def test_run_fenced_at_start_writes_the_refusal_and_closes(world, monkeypatch):
    rig = Rig(world, monkeypatch)

    def fenced():
        raise runner.Fenced(_step(7))

    monkeypatch.setattr(rig.r, "start", fenced)
    assert rig.r.run() == runner.EXIT_FENCED == 75
    assert rig.log == [("refused", 7), "close"]
    rig.log.clear()
    monkeypatch.setattr(rig.r, "_refused", lambda step: (_ for _ in ()).throw(RuntimeError("write failed")))
    with pytest.raises(RuntimeError, match="write failed"):
        rig.r.run()
    assert rig.log == ["close"]  # closed even so


def test_run_works_through_the_steps_then_stops_cleanly(world, monkeypatch):
    rig = Rig(world, monkeypatch, claims=[_step(1, "mA"), _step(2, "mB")])
    beat = rig.r._beat = FakeBeat(None, 1)
    assert rig.r.run() == runner.EXIT_OK == 0
    assert rig.log == ["start", "settle_all", "claim", ("execute", 1), ("settle", "mA"), "claim", ("execute", 2),
                       ("settle", "mB"), "claim", "foreign", "recover", "stopped", "close"]
    assert beat.cleared == 2
    assert rig.r._deadline is None


def test_run_does_not_need_a_heartbeat_worker(world, monkeypatch):
    rig = Rig(world, monkeypatch, claims=[_step(1)])
    assert rig.r._beat is None
    assert rig.r.run() == 0 and ("execute", 1) in rig.log


def test_run_stops_when_asked_before_it_starts_and_when_asked_in_the_middle(world, monkeypatch):
    rig = Rig(world, monkeypatch, claims=[_step(1), _step(2)])
    rig.r.stop()
    assert rig.r.run() == 0
    assert rig.log == ["start", "settle_all", "stopped", "close"]
    rig = Rig(world, monkeypatch, claims=[_step(1), _step(2)])
    rig.execute_fn = lambda step: rig.r.stop()
    assert rig.r.run() == 0
    assert rig.log == ["start", "settle_all", "claim", ("execute", 1), ("settle", "m1"), "stopped", "close"]


def test_run_keeps_to_its_wall_clock(world, monkeypatch):
    rig = Rig(world, monkeypatch, claims=[_step(i) for i in range(1, 9)], max_wall_s=5.0)
    rig.execute_fn = lambda step: setattr(rig.clock, "now", rig.clock.now + 2.0)
    assert rig.r.run() == 0
    assert rig.r._deadline == 1005.0
    assert [x for x in rig.log if isinstance(x, tuple) and x[0] == "execute"] == [("execute", 1), ("execute", 2),
                                                                                    ("execute", 3)]
    assert rig.log[-2:] == ["stopped", "close"]


def test_run_stops_at_the_deadline_exactly(world, monkeypatch):
    rig = Rig(world, monkeypatch, claims=[_step(1), _step(2)], max_wall_s=5.0)
    rig.execute_fn = lambda step: setattr(rig.clock, "now", rig.clock.now + 5.0)  # now == deadline
    rig.r.run()
    assert rig.count("claim") == 1 and rig.log.count(("execute", 1)) == 1 and ("execute", 2) not in rig.log


def test_a_step_that_is_fenced_ends_the_run_with_the_refusal(world, monkeypatch):
    rig = Rig(world, monkeypatch, claims=[_step(1), _step(2)])
    rig.r._beat = beat = FakeBeat(None, 1)

    def fenced(step):
        raise runner.Fenced(_step(9))

    rig.execute_fn = fenced
    assert rig.r.run() == 75
    assert rig.log == ["start", "settle_all", "claim", ("execute", 1), ("refused", 9), "close"]
    assert beat.cleared == 1


def test_a_step_that_breaks_is_quarantined_and_the_run_goes_on(world, monkeypatch):
    rig = Rig(world, monkeypatch, claims=[_step(1), _step(2)])
    seen = []

    def sometimes(step):
        seen.append(step.id)
        if step.id == 1:
            raise ValueError("bad step")

    rig.execute_fn = sometimes
    rig.r._beat = beat = FakeBeat(None, 1)
    assert rig.r.run() == 0
    assert rig.log == ["start", "settle_all", "claim", ("execute", 1), ("quarantine", 1, "ValueError"),
                       ("settle", "m1"), "claim", ("execute", 2), ("settle", "m1"), "claim", "foreign", "recover",
                       "stopped", "close"]
    assert beat.cleared == 2


def test_an_interrupt_is_not_swallowed_and_still_closes(world, monkeypatch):
    rig = Rig(world, monkeypatch, claims=[_step(1)])
    rig.execute_fn = lambda step: (_ for _ in ()).throw(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        rig.r.run()
    assert rig.log[-1] == "close" and "stopped" not in rig.log and not any(
        isinstance(x, tuple) and x[0] == "quarantine" for x in rig.log)


# ---------------------------------------------------------------- idle: wait for a foreign lease


def test_until_idle_waits_for_a_live_foreign_lease_then_gives_up(world, monkeypatch):
    monkeypatch.setattr(runner, "MAX_LEASE_WAIT_S", 1.0)
    rig = Rig(world, monkeypatch, foreign=[True] * 1000)
    assert rig.r.run() == 0
    sleeps = rig.clock.sleeps
    assert set(sleeps) == {0.1} and 10 <= len(sleeps) <= 11
    assert rig.count("claim") == len(sleeps) + 1 and rig.log[-2:] == ["stopped", "close"]


def test_until_idle_gives_up_the_moment_the_wait_is_over(world, monkeypatch):
    monkeypatch.setattr(runner, "MAX_LEASE_WAIT_S", 0.0)
    rig = Rig(world, monkeypatch, foreign=[True] * 1000)
    assert rig.r.run() == 0
    assert rig.clock.sleeps == [] and rig.count("claim") == 1


def test_until_idle_does_not_wait_when_nothing_foreign_is_live(world, monkeypatch):
    rig = Rig(world, monkeypatch, foreign=[False])
    assert rig.r.run() == 0
    assert rig.clock.sleeps == [] and rig.log == ["start", "settle_all", "claim", "foreign", "recover", "stopped",
                                                    "close"]


def test_until_idle_keeps_waiting_until_the_lease_is_gone(world, monkeypatch):
    rig = Rig(world, monkeypatch, foreign=[True, True, False])
    assert rig.r.run() == 0
    assert rig.clock.sleeps == [0.1, 0.1] and rig.count("claim") == 3 and rig.count("foreign") == 3


def test_until_idle_recovers_a_lease_that_ran_out_and_looks_again(world, monkeypatch):
    rig = Rig(world, monkeypatch, foreign=[True, False], recover=[1, 0])
    assert rig.r.run() == 0
    assert rig.log == ["start", "settle_all", "claim", "foreign", "recover", "settle_all", "claim", "foreign",
                       "recover", "stopped", "close"]
    assert rig.clock.sleeps == []


def test_the_wait_is_measured_from_the_first_idle_look_not_each_time(world, monkeypatch):
    monkeypatch.setattr(runner, "MAX_LEASE_WAIT_S", 0.35)
    rig = Rig(world, monkeypatch, foreign=[True] * 1000)
    rig.clock.on_sleep = lambda n: None
    rig.r.run()
    assert 3 <= len(rig.clock.sleeps) <= 4  # about 0.35 s of waiting in 0.1 s steps, however many looks that takes


def test_a_daemon_runner_sleeps_a_second_then_recovers_and_settles(world, monkeypatch):
    rig = Rig(world, monkeypatch, until_idle=False)
    rig.clock.on_sleep = lambda n: rig.r.stop() if n == 2 else None
    assert rig.r.run() == 0
    assert rig.clock.sleeps == [1.0, 1.0]
    assert rig.log == ["start", "settle_all", "claim", "recover", "settle_all", "claim", "recover", "settle_all",
                       "stopped", "close"]
    assert "foreign" not in rig.log


# ---------------------------------------------------------------- _stopped and _refused on a real connection


def test_stopped_and_refused_write_their_events(world):
    r = world.open()
    r._stopped()
    r._refused(_step(5, "mM"))
    rows = {x["kind"]: x for x in world.q("SELECT kind, payload, session_id, actor FROM events "
                                          "WHERE kind IN ('runner_stopped', 'lease_refused')")}
    assert json.loads(rows["runner_stopped"]["payload"]) == {"runner": r.owner, "pid": __import__("os").getpid()}
    assert json.loads(rows["lease_refused"]["payload"]) == {"step_id": 5, "fence": 1, "owner": r.owner}
    assert rows["lease_refused"]["session_id"] == "mM" and rows["lease_refused"]["actor"] == "l3.f12"
    assert rows["runner_stopped"]["session_id"] is None
    r.conn.close()
    r._stopped()  # a closed connection is not a reason to fail the exit
    r.conn = None
