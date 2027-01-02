"""F24 rule 3: direct tests for tanishi.speed.cli (the parser, the run summary, the files `run` writes, its exit codes) and
tanishi.speed.__main__. The Runner is replaced by a fake that hands back prepared mission runs, so no brain, no tool
server and no subprocess is involved; the Core State is a temporary database."""
from __future__ import annotations

import argparse
import inspect
import json
import os
import types
import typing

import pytest

from tanishi.brains import claude_plan as cp
from tanishi.capabilities import store
from tanishi.speed import cli  # tanishi.speed.cli
from tanishi.speed.brain import BrainCall, Usage
from tanishi.speed.prompts import Config
from tanishi.speed.runner import MissionRun, ToolRec
from tanishi.speed.workload import Mission

ARGV = ["run", "--workload", "W", "--techniques", "none", "--seed", "0", "--brain", "plan", "--label", "test",
        "--out", "O"]


def _argv(**changes):
    """ARGV with some option values changed; a value of None drops the option."""
    out = list(ARGV)
    for opt, val in changes.items():
        i = out.index("--" + opt)
        if val is None:
            del out[i:i + 2]
        else:
            out[i + 1] = val
    return out


# ------------------------------------------------------------------ the parser


def test_parser_reads_every_option():
    p = cli._parser()
    a = p.parse_args(["run", "--workload", "W", "--techniques", "caching,parallel", "--seed", "7",
                      "--concurrency", "3", "--brain", "plan", "--label", "heldout", "--out", "OUT"])
    assert (a.command, a.workload, a.techniques, a.seed, a.concurrency, a.brain, a.label, a.out) == (
        "run", "W", "caching,parallel", 7, 3, "plan", "heldout", "OUT")
    assert isinstance(a.seed, int) and isinstance(a.concurrency, int)
    assert p.prog == "python -m tanishi.speed"


def test_parser_concurrency_defaults_to_one():
    assert cli._parser().parse_args(ARGV).concurrency == 1


@pytest.mark.parametrize("opt", ["workload", "techniques", "seed", "brain", "label", "out"])
def test_parser_each_of_these_options_is_required(opt, capsys):
    with pytest.raises(SystemExit) as ei:
        cli._parser().parse_args(_argv(**{opt: None}))
    assert ei.value.code == 2
    assert f"--{opt}" in capsys.readouterr().err


def test_parser_a_subcommand_is_required():
    with pytest.raises(SystemExit) as ei:
        cli._parser().parse_args([])
    assert ei.value.code == 2


def test_parser_only_the_plan_brain_and_the_five_labels():
    for label in ("real", "heldout", "rehearsal", "pilot", "test"):
        assert cli._parser().parse_args(_argv(label=label)).label == label
    for bad in (("brain", "api"), ("label", "prod"), ("seed", "x")):
        with pytest.raises(SystemExit):
            cli._parser().parse_args(_argv(**dict([bad])))


def test_parser_help_names_every_option_and_the_techniques(capsys):
    with pytest.raises(SystemExit) as ei:
        cli._parser().parse_args(["run", "--help"])
    assert ei.value.code == 0
    text = capsys.readouterr().out
    for opt in ("--workload", "--techniques", "--seed", "--concurrency", "--brain", "--label", "--out"):
        assert opt in text
    assert "caching,parallel,clearing,routing" in text and "F24: fast and cheap" not in text  # run's own description
    assert "Run every mission of a workload on the plan brain" in text


def test_cli_annotations_evaluate():
    # `from __future__ import annotations`: a broken annotation only shows when it is evaluated
    assert typing.get_type_hints(cli.main)["argv"] == typing.Optional[list[str]]  # noqa: UP045
    assert typing.get_type_hints(cli.cmd_run)["return"] is int


# ------------------------------------------------------------------ main


def test_main_returns_2_for_a_command_it_does_not_know(monkeypatch):
    monkeypatch.setattr(cli, "_parser", lambda: types.SimpleNamespace(
        parse_args=lambda argv: argparse.Namespace(command="other")))
    assert cli.main(["other"]) == 2


def test_main_hands_run_to_cmd_run(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "cmd_run", lambda args: seen.append(args) or 17)
    assert cli.main(ARGV) == 17
    assert seen[0].command == "run" and seen[0].workload == "W"


def test_main_reads_sys_argv_when_given_nothing(monkeypatch):
    monkeypatch.setattr(cli.sys, "argv", ["prog", *ARGV])
    monkeypatch.setattr(cli, "cmd_run", lambda args: 5)
    assert cli.main() == 5


def test_dash_m_entry_point_calls_main_and_exits_with_its_code(monkeypatch):
    import runpy
    monkeypatch.setattr(cli, "main", lambda argv=None: 9)
    with pytest.raises(SystemExit) as ei:
        runpy.run_module("tanishi.speed.__main__", run_name="__main__")  # tanishi.speed.__main__
    assert ei.value.code == 9


# ------------------------------------------------------------------ _summary


def _run(mid, *, calls=(), tools=(), ok=False, attempted=False, error=None):
    r = MissionRun(Mission(mid, f"o {mid}", ("look", "sub")))
    r.calls.extend(calls)
    r.tools.extend(tools)
    r.effect_ok, r.effect_attempted, r.error = ok, attempted, error
    return r


def _bc(mid, t0, t1, model="sonnet", usage=None, cost=0.0):
    return BrainCall(mid, model, t0, t1, usage or Usage(), {}, cost)


def _tr(t0, t1, *, read_only, ok=True):
    return ToolRec("look" if read_only else "sub", {}, t0, t1, ok, read_only, "sonnet")


def _args(**kw):
    base = {"seed": 5, "concurrency": 2, "label": "test", "techniques": "caching"}
    base.update(kw)
    return argparse.Namespace(**base)


def test_summary_describes_each_mission_and_the_run():
    a = _run("A", calls=[_bc("A", 0.0, 1.0, "sonnet", Usage(1, 2, 3, 4), 0.5), _bc("A", 1.0, 2.0, "haiku", Usage(10, 0, 0, 1), 0.25)],
             tools=[_tr(0.5, 0.75, read_only=True), _tr(1.0, 3.0, read_only=False)], ok=True, attempted=True)
    b = _run("B", calls=[_bc("B", 0.0, 1.0)], error="brain error: x", attempted=True)
    s = cli._summary([a, b], Config(caching=True), _args(), 12.5)
    assert {k: v for k, v in s.items() if k != "missions"} == {
        "schema": "tanishi.f24.run/v1", "techniques": "caching", "seed": 5, "concurrency": 2, "label": "test",
        "wall_s": 12.5, "median_latency_ms": 3000.0}
    assert s["missions"][0] == {"mission_id": "A", "brain_calls": 2, "tool_calls": 2, "effect_attempted": True,
                                "effect_ok": True, "error": None, "latency_ms": 3000.0, "cost_usd": 0.75,
                                "prompt_tokens": 6 + 10, "models": ["haiku", "sonnet"]}
    assert s["missions"][1] == {"mission_id": "B", "brain_calls": 1, "tool_calls": 0, "effect_attempted": True,
                                "effect_ok": False, "error": "brain error: x", "latency_ms": 1000.0, "cost_usd": 0.0,
                                "prompt_tokens": 0, "models": ["sonnet"]}
    json.dumps(s)  # it is written out as JSON


def test_summary_the_label_is_the_configs_not_the_typed_text():
    assert cli._summary([], Config(routing=True, caching=True), _args(techniques="routing,caching"), 0.0)[
        "techniques"] == "caching,routing"


def test_summary_median_counts_only_delivered_missions_with_a_latency():
    def delivered(mid, t1):
        return _run(mid, calls=[_bc(mid, 0.0, t1)], ok=True, attempted=True)

    failed_fast = _run("F", calls=[_bc("F", 0.0, 0.001)], attempted=True)  # not delivered: left out of the median
    none_at_all = _run("N", ok=True, attempted=True)  # delivered but never used anything: no latency, left out
    s = cli._summary([delivered("A", 1.0), delivered("B", 2.0), delivered("C", 10.0), failed_fast, none_at_all],
                     Config(), _args(), 1.0)
    assert s["median_latency_ms"] == 2000.0
    assert s["missions"][4]["latency_ms"] is None
    s = cli._summary([delivered("A", 1.0), delivered("B", 3.0)], Config(), _args(), 1.0)
    assert s["median_latency_ms"] == 2000.0  # the mean of the middle two
    assert cli._summary([failed_fast], Config(), _args(), 1.0)["median_latency_ms"] is None
    assert cli._summary([], Config(), _args(), 1.0) == {
        "schema": "tanishi.f24.run/v1", "techniques": "none", "seed": 5, "concurrency": 2, "label": "test",
        "wall_s": 1.0, "median_latency_ms": None, "missions": []}


# ------------------------------------------------------------------ cmd_run, with a fake Runner


def _workload_dir(tmp_path, n=2):
    d = tmp_path / "wl"
    d.mkdir()
    tools = [{"name": "look", "description": "d", "read_only": True, "url": "http://127.0.0.1:1/look"},
             {"name": "sub", "description": "d", "read_only": False, "url": "http://127.0.0.1:1/sub"}]
    missions = [{"id": f"M-{i}", "objective": f"obj {i}", "tools": ["look", "sub"]} for i in range(n)]
    (d / "workload.json").write_text(json.dumps({"schema": "tanishi.f24.workload/v1", "workload": "wl-x",
                                                 "tools": tools, "missions": missions}), encoding="utf-8")
    return d


class FakeRunner:
    """Takes the place of Runner: hands back prepared runs, and calls on_done for each as the real one does."""

    instances: typing.ClassVar[list] = []
    runs: typing.ClassVar[list] = []

    def __init__(self, workload, cfg, *, on_done=None):
        self.workload, self.cfg, self.on_done = workload, cfg, on_done
        self.asked = None
        FakeRunner.instances.append(self)

    async def run_all(self, concurrency, seed):
        self.asked = (concurrency, seed)
        for r in FakeRunner.runs:
            if self.on_done is not None:
                self.on_done(r)
        return list(FakeRunner.runs)


@pytest.fixture()
def fake_runner(monkeypatch):
    FakeRunner.instances, FakeRunner.runs = [], []
    monkeypatch.setattr(cli, "Runner", FakeRunner)
    monkeypatch.setenv(cp.ENV_SWITCH, "0")  # restored afterwards, whatever cmd_run sets
    return FakeRunner


def _ns(tmp_path, **kw):
    base = {"command": "run", "workload": str(_workload_dir(tmp_path)), "techniques": "none", "seed": 0, "concurrency": 1,
                "brain": "plan", "label": "test", "out": str(tmp_path / "out")}
    base.update(kw)
    return argparse.Namespace(**base)


def _good_runs():
    a = _run("M-0", calls=[_bc("M-0", 1.0, 2.0, usage=Usage(5, 0, 0, 1), cost=0.25)],
             tools=[_tr(1.0, 1.5, read_only=True), _tr(2.0, 3.0, read_only=False)], ok=True, attempted=True)
    b = _run("M-1", calls=[_bc("M-1", 1.0, 2.0, cost=0.5)], attempted=True, error="brain refused: nope")
    return [a, b]


def test_cmd_run_refuses_an_unknown_technique_with_exit_2(tmp_path, fake_runner, capsys):
    assert cli.cmd_run(_ns(tmp_path, techniques="turbo")) == 2
    out = capsys.readouterr()
    assert out.err.startswith("error: unknown technique 'turbo'") and out.out == ""
    assert fake_runner.instances == []
    assert not (tmp_path / "out").exists()


def test_cmd_run_refuses_a_workload_it_cannot_read_with_exit_2(tmp_path, fake_runner, capsys):
    assert cli.cmd_run(_ns(tmp_path, workload=str(tmp_path / "nowhere"))) == 2
    assert capsys.readouterr().err.startswith("error: cannot read")
    assert fake_runner.instances == []


@pytest.mark.parametrize("n", [0, -1])
def test_cmd_run_refuses_a_concurrency_below_one(tmp_path, fake_runner, capsys, n):
    assert cli.cmd_run(_ns(tmp_path, concurrency=n)) == 2
    assert capsys.readouterr().err == "error: --concurrency must be at least 1\n"
    assert fake_runner.instances == []
    assert os.environ[cp.ENV_SWITCH] == "0"  # refused before it switched the plan brain on


def test_cmd_run_accepts_concurrency_one(tmp_path, fake_runner):
    assert cli.cmd_run(_ns(tmp_path, concurrency=1)) == 0


def test_cmd_run_switches_the_plan_brain_on_and_passes_the_run_to_the_runner(tmp_path, fake_runner):
    FakeRunner.runs = _good_runs()
    assert cli.cmd_run(_ns(tmp_path, techniques="routing,caching", seed=11, concurrency=4)) == 0
    assert os.environ[cp.ENV_SWITCH] == "1"
    (r,) = fake_runner.instances
    assert r.asked == (4, 11) and r.cfg == Config(caching=True, routing=True)
    assert r.workload.name == "wl-x" and [m.id for m in r.workload.missions] == ["M-0", "M-1"]
    assert r.on_done is not None


def test_cmd_run_prints_one_line_and_the_errors(tmp_path, fake_runner, capsys, monkeypatch):
    FakeRunner.runs = _good_runs()
    ticks = iter([100.0, 102.5])
    monkeypatch.setattr(cli, "time", types.SimpleNamespace(perf_counter=lambda: next(ticks)))
    assert cli.cmd_run(_ns(tmp_path, techniques="caching,clearing")) == 0
    out = capsys.readouterr()
    # 2 missions attempted, 1 delivered; 3 + 3 rows: (call, mission latency, cost) for M-0, (call, latency, cost) for M-1
    assert out.out == "caching,clearing: 2 missions attempted, 1 delivered, 2.5s, 6 rows\n"
    assert out.err == "mission M-1: brain refused: nope\n"


def test_cmd_run_writes_the_summary_and_the_trace_files(tmp_path, fake_runner, monkeypatch):
    runs = _good_runs()
    runs[0].trace.append({"model": "sonnet", "prompt": "p"})
    FakeRunner.runs = runs
    ticks = iter([10.0, 14.0])
    monkeypatch.setattr(cli, "time", types.SimpleNamespace(perf_counter=lambda: next(ticks)))
    out = tmp_path / "deep" / "er" / "out"  # parents are made
    assert cli.cmd_run(_ns(tmp_path, techniques="routing,caching", seed=3, concurrency=2, out=str(out))) == 0
    assert sorted(p.name for p in out.iterdir()) == ["run-caching+routing-s3-c2.json", "trace-caching+routing-s3-c2.jsonl"]
    s = json.loads((out / "run-caching+routing-s3-c2.json").read_text(encoding="utf-8"))
    assert s["schema"] == "tanishi.f24.run/v1" and s["techniques"] == "caching,routing" and s["seed"] == 3
    assert s["concurrency"] == 2 and s["label"] == "test" and s["wall_s"] == 4.0 and s["rows"] == 6
    assert s["median_latency_ms"] == 2000.0 and [m["mission_id"] for m in s["missions"]] == ["M-0", "M-1"]
    assert (out / "run-caching+routing-s3-c2.json").read_text(encoding="utf-8").startswith('{\n "schema"')  # indent=1
    lines = (out / "trace-caching+routing-s3-c2.jsonl").read_text(encoding="utf-8")
    assert lines.endswith("\n") and not lines.endswith("\n\n")
    parsed = [json.loads(x) for x in lines.splitlines()]
    assert parsed == [{"mission_id": "M-0", "error": None, "trace": [{"model": "sonnet", "prompt": "p"}]},
                      {"mission_id": "M-1", "error": "brain refused: nope", "trace": []}]


def test_cmd_run_the_none_arm_names_its_files_none(tmp_path, fake_runner):
    assert cli.cmd_run(_ns(tmp_path, techniques="none", seed=0, concurrency=1)) == 0
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == ["run-none-s0-c1.json", "trace-none-s0-c1.jsonl"]


def test_cmd_run_can_write_into_a_directory_that_already_exists(tmp_path, fake_runner):
    (tmp_path / "out").mkdir()
    ns = _ns(tmp_path)
    assert cli.cmd_run(ns) == 0
    assert cli.cmd_run(ns) == 0  # and again


def test_cmd_run_records_each_mission_as_it_ends(tmp_path, fake_runner):
    FakeRunner.runs = _good_runs()
    assert cli.cmd_run(_ns(tmp_path, techniques="parallel", seed=8, label="rehearsal")) == 0
    conn = store.connect()
    try:
        rows = conn.execute("SELECT subject_kind, metric, arm, seed, label, workload FROM measurements").fetchall()
        missions = conn.execute("SELECT id, state, origin FROM missions ORDER BY id").fetchall()
    finally:
        conn.close()
    assert len(rows) == 6 and all(r[2:] == ("parallel", 8, "rehearsal", "wl-x") for r in rows)
    # every mission has a row and a final state: the delivered one succeeded, the other failed
    assert missions == [("M-0", "succeeded", "rehearsal"), ("M-1", "failed", "rehearsal")]


def test_cmd_run_a_run_without_any_missions_still_writes_its_files(tmp_path, fake_runner, capsys):
    assert cli.cmd_run(_ns(tmp_path)) == 0
    out = capsys.readouterr()
    assert out.out.startswith("none: 0 missions attempted, 0 delivered, ") and out.out.endswith(", 0 rows\n")
    assert out.err == ""
    s = json.loads((tmp_path / "out" / "run-none-s0-c1.json").read_text(encoding="utf-8"))
    assert s["missions"] == [] and s["rows"] == 0
    assert (tmp_path / "out" / "trace-none-s0-c1.jsonl").read_text(encoding="utf-8") == "\n"


def test_cmd_run_signature():
    assert list(inspect.signature(cli.cmd_run).parameters) == ["args"]
