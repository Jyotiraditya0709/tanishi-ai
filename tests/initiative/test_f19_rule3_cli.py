"""F19 rule 3: tanishi/initiative/cli.py, argument handling, exit codes and the LaunchAgent text (never loaded)."""
from __future__ import annotations

import json
import plistlib
import sys
from pathlib import Path

import pytest

from tanishi.initiative import cli
from tanishi.initiative.cli import DAY, main, make_plist
from tanishi.initiative.policy import Policy, PolicyError
from tanishi.initiative.propose import PassResult


def policy_file(tmp_path: Path) -> str:
    f = tmp_path / "policy.json"
    f.write_text(json.dumps({"allowed_capabilities": ["plan"], "budget": {"usd": 3}}), encoding="utf-8")
    return str(f)


def test_day_and_parser_defaults() -> None:
    assert DAY == 86400.0
    ns = cli._parser().parse_args(["run", "--policy", "p.json"])
    assert ns.interval == 3600.0 and ns.report_every == 7 * 86400.0 and ns.policy == "p.json"
    assert cli._parser().parse_args(["scan", "--policy", "p"]).trigger == "schedule"
    assert cli._parser().parse_args(["plist"]).python is None


@pytest.mark.parametrize("argv", [
    [], ["scan"], ["run"], ["report"],
    ["report", "--until", "2027-01-02", "--out", "x"],
    ["report", "--since", "2027-01-01", "--out", "x"],
    ["report", "--since", "2027-01-01", "--until", "2027-01-02"],
    ["scan", "--policy", "p", "--trigger", "bogus"], ["nosuch"]])
def test_required_arguments_are_required(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as e:
        cli._parser().parse_args(argv)
    assert e.value.code == 2


def test_plist_is_exactly_the_agent_we_document(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["plist", "--python", "/opt/py/bin/python3", "--home", "/Users/owner"]) == 0
    out = capsys.readouterr().out
    assert plistlib.loads(out.encode()) == {
        "Label": "com.tanishi.initiative",
        "ProgramArguments": ["/opt/py/bin/python3", "-m", "tanishi.initiative", "run", "--policy",
                             "/Users/owner/.tanishi/initiative_policy.json"],
        "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 30,
        "StandardOutPath": "/Users/owner/.tanishi/logs/initiative.out.log",
        "StandardErrorPath": "/Users/owner/.tanishi/logs/initiative.err.log"}


def test_plist_explicit_policy_and_defaults_from_this_process(capsys: pytest.CaptureFixture[str],
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "executable", "/opt/this/python")
    assert main(["plist", "--policy", "/etc/p.json"]) == 0
    data = plistlib.loads(capsys.readouterr().out.encode())
    assert data["ProgramArguments"][0] == "/opt/this/python"
    assert data["ProgramArguments"][-1] == "/etc/p.json"
    assert data["StandardOutPath"] == f"{Path.home()}/.tanishi/logs/initiative.out.log"
    assert data["StandardErrorPath"] == f"{Path.home()}/.tanishi/logs/initiative.err.log"
    assert make_plist("/opt/py", "/h", None).count("/h/.tanishi/initiative_policy.json") == 1
    assert "/h/.tanishi/initiative_policy.json" in make_plist("/opt/py", "/h", "")


def test_plist_python_only_or_home_only_falls_back_for_the_other(capsys: pytest.CaptureFixture[str],
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "executable", "/opt/this/python")
    assert main(["plist", "--python", "/opt/other/python", "--home", "/h"]) == 0
    assert plistlib.loads(capsys.readouterr().out.encode())["ProgramArguments"][0] == "/opt/other/python"
    assert main(["plist", "--home", "/h"]) == 0
    assert plistlib.loads(capsys.readouterr().out.encode())["ProgramArguments"][0] == "/opt/this/python"
    assert main(["plist", "--python", "/opt/other/python"]) == 0
    assert plistlib.loads(capsys.readouterr().out.encode())["StandardOutPath"].startswith(str(Path.home()))


@pytest.mark.parametrize("python", ["python3", "bin/python", "./python", "", "/usr/bin/env", "/bin/env"])
def test_plist_refuses_a_relative_python_or_env(python: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(PolicyError, match="absolute path"):
        make_plist(python, "/h")
    capsys.readouterr()
    if python:
        assert main(["plist", "--python", python, "--home", "/h"]) == 2
        captured = capsys.readouterr()
        assert captured.out == "" and captured.err.startswith("error: ")


def test_plist_accepts_an_absolute_python_that_is_not_env() -> None:
    assert plistlib.loads(make_plist("/usr/bin/python3", "/h").encode())["ProgramArguments"][0] == "/usr/bin/python3"
    assert plistlib.loads(make_plist("/usr/local/envs/python", "/h").encode())["Label"] == "com.tanishi.initiative"


def test_report_writes_the_file_with_the_texts_as_given(tmp_path: Path) -> None:
    out = tmp_path / "sub" / "r.json"
    assert main(["report", "--since", "2027-01-01T00:00:00Z", "--until", "2027-01-08T00:00:00Z",
                 "--out", str(out)]) == 0
    data = json.loads(out.read_text())
    assert data["since"] == "2027-01-01T00:00:00Z" and data["until"] == "2027-01-08T00:00:00Z"
    assert data["schema"] == "tanishi.weekly_report/v1"


def test_report_empty_window_is_allowed(tmp_path: Path) -> None:
    out = tmp_path / "r.json"
    assert main(["report", "--since", "2027-01-01T00:00:00Z", "--until", "2027-01-01T00:00:00Z",
                 "--out", str(out)]) == 0
    assert out.exists()


@pytest.mark.parametrize("since,until", [
    ("2027-01-02T00:00:00Z", "2027-01-01T00:00:00Z"),   # until before since
    ("garbage", "2027-01-01T00:00:00Z"),
    ("2027-01-01T00:00:00Z", "garbage"),
    ("garbage", "garbage"),
    ("", "2027-01-01T00:00:00Z")])
def test_report_refuses_bad_windows_and_writes_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str],
                                                       since: str, until: str) -> None:
    out = tmp_path / "r.json"
    assert main(["report", "--since", since, "--until", until, "--out", str(out)]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "since" in captured.err and "until" in captured.err
    assert not out.exists() and not any(tmp_path.iterdir())


def test_scan_runs_one_pass_and_prints_the_counts(tmp_path: Path, capsys: pytest.CaptureFixture[str],
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Policy, str]] = []

    def fake(policy: Policy, trigger: str) -> PassResult:
        calls.append((policy, trigger))
        return PassResult(made=["a", "b", "c"], started=["a"], waiting=["b", "c"])

    monkeypatch.setattr("tanishi.initiative.propose.run_pass", fake)
    assert main(["scan", "--policy", policy_file(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out) == {"made": 3, "started": ["a"], "waiting": ["b", "c"]}
    assert main(["scan", "--policy", policy_file(tmp_path), "--trigger", "event"]) == 0
    capsys.readouterr()
    assert [c[1] for c in calls] == ["schedule", "event"]
    assert calls[0][0].allowed_capabilities == {"plan"} and calls[0][0].caps == {"usd": 3.0}


def test_scan_on_an_empty_state_really_runs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["scan", "--policy", policy_file(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out) == {"made": 0, "started": [], "waiting": []}


@pytest.mark.parametrize("cmd", [["scan"], ["run"]])
def test_unusable_policy_is_exit_2_for_scan_and_run(tmp_path: Path, capsys: pytest.CaptureFixture[str],
                                                   cmd: list[str]) -> None:
    assert main([*cmd, "--policy", str(tmp_path / "nope.json")]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.startswith("error: cannot read policy")


def test_run_passes_the_defaults_to_the_daemon_and_returns_its_code(tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple] = []

    def fake_run(policy: Policy, interval: float, report_every: float) -> int:
        seen.append((policy.caps, interval, report_every))
        return 7

    monkeypatch.setattr("tanishi.initiative.daemon.run", fake_run)
    assert main(["run", "--policy", policy_file(tmp_path)]) == 7
    assert seen == [({"usd": 3.0}, 3600.0, 7 * 86400.0)]
    assert main(["run", "--policy", policy_file(tmp_path), "--interval", "0.5", "--report-every", "0.25"]) == 7
    assert seen[-1][1:] == (0.5, 0.25)
    assert main(["run", "--policy", policy_file(tmp_path), "--interval", "1", "--report-every", "1"]) == 7
    assert seen[-1][1:] == (1.0, 1.0)


@pytest.mark.parametrize("extra", [
    ["--interval", "0"], ["--interval", "-1"], ["--report-every", "0"], ["--report-every", "-5"],
    ["--interval", "0", "--report-every", "0"], ["--interval", "5", "--report-every", "-1"],
    ["--interval", "-1", "--report-every", "5"]])
def test_run_refuses_non_positive_times_before_starting(tmp_path: Path, capsys: pytest.CaptureFixture[str],
                                                        monkeypatch: pytest.MonkeyPatch, extra: list[str]) -> None:
    def boom(*a: object) -> int:
        raise AssertionError("the daemon must not start")

    monkeypatch.setattr("tanishi.initiative.daemon.run", boom)
    assert main(["run", "--policy", policy_file(tmp_path), *extra]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "must be positive" in captured.err
