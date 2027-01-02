"""F13 rule 3: `python -m tanishi.missions` (tanishi.missions.__main__) dispatches, exits and prints as its docstring says.

Everything the commands call is a small fake, so none of these touch a database, a runner or the network.
"""
import io
import json
import runpy
import sys
import typing

import pytest

from tanishi.missions import __main__ as cli
from tanishi.missions import heartbeat, owner


class Out(io.StringIO):
    """A stdout that remembers how often it was flushed."""

    def __init__(self) -> None:
        super().__init__()
        self.flushes = 0

    def flush(self) -> None:
        self.flushes += 1
        super().flush()


class Conn:
    closed = 0

    def close(self) -> None:
        self.closed += 1


@pytest.fixture
def io_(monkeypatch):
    """Call it inside the test: pytest re-arms its own capture between setup and call."""
    def install():
        out, err = Out(), Out()
        monkeypatch.setattr(sys, "stdout", out)
        monkeypatch.setattr(sys, "stderr", err)
        conn = Conn()
        monkeypatch.setattr(cli, "connect", lambda: conn)
        return out, err, conn
    return install


def test_main_annotations_are_real_types():
    hints = typing.get_type_hints(cli.main)
    assert hints["argv"] == (list[str] | None)
    assert hints["return"] is int


def test_a_command_is_required_and_the_required_options_are():
    for argv in ([], ["start"], ["fix", "m", "s"], ["message", "m"]):
        with pytest.raises(SystemExit) as e:
            cli.main(argv)
        assert e.value.code == 2


def test_start_prints_the_mission_id_and_flushes(monkeypatch, io_):
    out, _, _ = io_()
    seen = []
    import tanishi.missions.objective as objective

    def fake_start(path, *, origin, personal):
        seen.append((path, origin, personal))
        return "m123"

    monkeypatch.setattr(objective, "start", fake_start)
    assert cli.main(["start", "--objective-file", "o.txt"]) == 0
    assert json.loads(out.getvalue().strip().splitlines()[-1]) == {"mission_id": "m123"}
    assert out.flushes >= 1
    assert cli.main(["start", "--objective-file", "o.txt", "--origin", "x", "--personal"]) == 0
    assert cli.main(["start", "--objective-file", "o.txt", "--not-personal"]) == 0
    assert seen == [("o.txt", "owner", None), ("o.txt", "x", True), ("o.txt", "owner", False)]


@pytest.mark.parametrize("exc", [OSError("no such file"), ValueError("empty objective")])
def test_start_refuses_a_bad_objective_with_exit_two(monkeypatch, io_, exc):
    out, err, _ = io_()
    import tanishi.missions.objective as objective

    def boom(*a, **k):
        raise exc

    monkeypatch.setattr(objective, "start", boom)
    assert cli.main(["start", "--objective-file", "o.txt"]) == 2
    assert out.getvalue() == ""
    assert err.getvalue().startswith("error: cannot start the objective: ") and str(exc) in err.getvalue()


def test_start_lets_an_unexpected_error_through(monkeypatch, io_):
    import tanishi.missions.objective as objective

    def boom(*a, **k):
        raise RuntimeError("bug")

    monkeypatch.setattr(objective, "start", boom)
    with pytest.raises(RuntimeError):
        cli.main(["start", "--objective-file", "o.txt"])


def test_run_hands_over_to_the_one_runner_and_returns_its_code(monkeypatch, io_):
    import tanishi.missions.serve as serve

    calls = []
    monkeypatch.setattr(serve, "main", lambda *, until_idle: calls.append(until_idle) or 7)
    assert cli.main(["run", "--until-idle"]) == 7
    assert cli.main(["run"]) == 7
    assert calls == [True, False]


def test_owner_commands_call_the_owner_and_close_the_connection(monkeypatch, io_):
    out, err, conn = io_()
    calls = []
    monkeypatch.setattr(owner, "message", lambda c, *a: calls.append(("message", c, a)))
    monkeypatch.setattr(owner, "approve", lambda c, *a: calls.append(("approve", c, a)))
    monkeypatch.setattr(owner, "fix", lambda c, *a: calls.append(("fix", c, a)))
    monkeypatch.setattr(owner, "restart", lambda c, *a: calls.append(("restart", c, a)))
    assert cli.main(["message", "m1", "hello there"]) == 0
    assert cli.main(["approve", "m1", "a"]) == 0
    assert cli.main(["fix", "m1", "a", "--input", '{"x": 1}']) == 0
    assert cli.main(["restart", "m1"]) == 0
    assert calls == [("message", conn, ("m1", "hello there")), ("approve", conn, ("m1", "a")),
                     ("fix", conn, ("m1", "a", {"x": 1})), ("restart", conn, ("m1",))]
    assert conn.closed == 4 and out.getvalue() == "" and err.getvalue() == ""


def test_fix_with_input_that_is_not_json_is_refused_before_the_owner_is_called(monkeypatch, io_):
    out, err, conn = io_()
    monkeypatch.setattr(owner, "fix", lambda *a: pytest.fail("must not be called"))
    assert cli.main(["fix", "m1", "a", "--input", "{not json"]) == 2
    assert err.getvalue() == "error: --input is not valid JSON\n" and out.getvalue() == ""
    assert conn.closed == 1


@pytest.mark.parametrize("exc", [owner.OwnerError("refused: nothing to do"), KeyError("unknown mission zz")])
def test_a_refused_owner_command_exits_two_and_says_why(monkeypatch, io_, exc):
    out, err, conn = io_()

    def boom(*a):
        raise exc

    monkeypatch.setattr(owner, "restart", boom)
    assert cli.main(["restart", "m1"]) == 2
    assert err.getvalue().startswith("error: ") and out.getvalue() == ""
    assert conn.closed == 1


def test_an_unexpected_error_is_not_swallowed_but_the_connection_is_closed(monkeypatch, io_):
    _, _, conn = io_()

    def boom(*a):
        raise RuntimeError("bug")

    monkeypatch.setattr(owner, "restart", boom)
    with pytest.raises(RuntimeError):
        cli.main(["restart", "m1"])
    assert conn.closed == 1


def test_report_prints_json_keeping_non_ascii_words(monkeypatch, io_):
    out, _, conn = io_()
    monkeypatch.setattr(cli, "report_json", lambda c, mid: {"mission_id": mid, "why": "café \u2713"})
    assert cli.main(["report", "m9"]) == 0
    assert "café \u2713" in out.getvalue() and "\\u" not in out.getvalue()
    assert json.loads(out.getvalue()) == {"mission_id": "m9", "why": "café \u2713"}
    assert conn.closed == 1


def test_watchdog_once_scans_once_prints_and_does_not_sleep(monkeypatch, io_):
    out, _, conn = io_()
    slept = []
    monkeypatch.setattr(cli.time, "sleep", lambda s: slept.append(s))
    monkeypatch.setattr(heartbeat, "scan", lambda c: [{"step_id": 4}])
    assert cli.main(["watchdog", "--once"]) == 0
    assert json.loads(out.getvalue()) == [{"step_id": 4}] and out.flushes >= 1
    assert slept == [] and conn.closed == 1


class Stop(BaseException):
    pass


def test_watchdog_loops_every_five_seconds_and_prints_only_what_it_finds(monkeypatch, io_):
    out, _, conn = io_()
    results = iter([[], [], [{"step_id": 2}]])
    slept = []

    def sleep(s):
        slept.append(s)
        if len(slept) == 3:
            raise Stop

    monkeypatch.setattr(cli.time, "sleep", sleep)
    monkeypatch.setattr(heartbeat, "scan", lambda c: next(results))
    with pytest.raises(Stop):
        cli.main(["watchdog"])
    assert out.getvalue().splitlines() == ["[]", '[{"step_id": 2}]']
    assert slept == [5.0, 5.0, 5.0]
    assert out.flushes >= 2 and conn.closed == 1


def test_running_the_package_as_a_script_exits_with_the_command_code(monkeypatch, tmp_path):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    monkeypatch.setattr(sys, "argv", ["tanishi.missions", "watchdog", "--once"])
    with pytest.raises(SystemExit) as e:
        runpy.run_module("tanishi.missions.__main__", run_name="__main__")
    assert e.value.code == 0
    # imported under any other name it only defines main()
    ns = runpy.run_module("tanishi.missions.__main__", run_name="not_main")
    assert callable(ns["main"])
