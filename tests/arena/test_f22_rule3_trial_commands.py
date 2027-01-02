"""F22 rule 3: fast direct unit tests of tanishi.arena.notes_trial: the run and analyze commands, the parser, main,
and the command-line scrub. The experiment, the analysis and the model server are faked."""
# ruff: noqa: RUF059
from __future__ import annotations

import argparse
import json
import os
import runpy
import sys
from pathlib import Path

import pytest

import tanishi.arena.notes_trial  # noqa: F401 - the module under test, by its full name
from tanishi.arena import notes_trial as nt
from tanishi.arena import ollama as arena_ollama
from tests.arena.test_notes_trial import build_world


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(nt, "_COPIES", [])
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "meta_path", list(sys.meta_path))
    monkeypatch.setattr(sys, "modules", dict(sys.modules))
    monkeypatch.setattr(sys, "dont_write_bytecode", sys.dont_write_bytecode)
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "th-env"))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    for v in ("OLLAMA_BASE_URL", "OLLAMA_HOST"):
        monkeypatch.delenv(v, raising=False)
    yield
    nt._forget_copies()


class Rec:
    """What the fakes saw, in order."""

    def __init__(self):
        self.log = []
        self.experiments = []


@pytest.fixture
def fakes(monkeypatch):
    r = Rec()

    class FakeExperiment:
        def __init__(self, s, out, learner, learner_name, endpoint):
            self.args = (s, out, learner, learner_name, endpoint)
            r.experiments.append(self)
            r.log.append("experiment")

        def execute(self, skip):
            self.skip = skip
            r.log.append("execute")

    def fake_load(name, forbidden):
        r.log.append("load_learner")
        r.load = (name, forbidden)
        return "the-learner"

    def fake_probe(endpoint, *a, **k):
        r.log.append("probe")
        r.probed = endpoint

    monkeypatch.setattr(nt, "Experiment", FakeExperiment)
    monkeypatch.setattr(nt, "_load_learner", fake_load)
    monkeypatch.setattr(arena_ollama, "probe", fake_probe)
    monkeypatch.setattr(nt, "_resume", lambda s, pdir: r.log.append("resume") or r.__dict__.setdefault("resumed", (s, pdir))
                        and frozenset({1}))
    monkeypatch.setattr(nt, "write_analysis", lambda s, pdir: r.log.append("analysis") or
                        r.__dict__.setdefault("analysed", (s, pdir)) and {"verdict": "shown", "n": 1})
    monkeypatch.setattr(nt, "write_measurements", lambda s, result: r.log.append("measure") or
                        r.__dict__.setdefault("measured", (s, result)))
    return r


def world(tmp_path):
    root = tmp_path / "root"
    prereg = build_world(root, pilot=2, full=2, n=2)
    return root, prereg


def ns(prereg, root, out, phase="pilot", learner=None, cmd="run"):
    return argparse.Namespace(cmd=cmd, prereg=str(prereg), tasks=str(root), out=str(out), phase=phase, learner=learner)


# ------------------------------------------------------------------ cmd_run

def test_run_drives_the_phase_in_order(tmp_path, fakes, capsys):
    root, prereg = world(tmp_path)
    out = tmp_path / "out"
    code = nt.cmd_run(ns(prereg, root, tmp_path / "x" / ".." / "out", learner="my.learner"))
    assert code == 0 and nt.EXIT_OK == 0
    assert capsys.readouterr().out == json.dumps({"phase": "pilot", "verdict": "shown"}) + "\n"
    assert fakes.log == ["load_learner", "probe", "resume", "experiment", "execute", "analysis", "measure"]
    s, out_arg, learner, name, endpoint = fakes.experiments[0].args
    assert out_arg == out.resolve() and learner == "the-learner" and name == "my.learner"
    assert endpoint == arena_ollama.Endpoint("127.0.0.1", 11434) and fakes.probed == endpoint
    assert fakes.experiments[0].skip == frozenset({1})
    assert s.phase == "pilot" and s.orig_root == root.resolve() and s.root != root
    assert fakes.resumed == (s, out.resolve() / "pilot") and fakes.analysed == (s, out.resolve() / "pilot")
    assert fakes.measured == (s, {"verdict": "shown", "n": 1})
    name_, forbidden = fakes.load
    assert name_ == "my.learner"
    assert forbidden == [s.orig_root, s.root, out.resolve(), prereg.resolve(), str(tmp_path / "th-env")]
    assert sys.path[0] == str(s.root) and isinstance(sys.meta_path[0], nt._TreeFinder)  # the private copy is active


def test_run_default_learner_is_named_f21_and_no_home_is_forbidden_when_unset(tmp_path, fakes, monkeypatch):
    monkeypatch.delenv("TANISHI_HOME")
    root, prereg = world(tmp_path)
    nt.cmd_run(ns(prereg, root, tmp_path / "out"))
    s, out_arg, learner, name, endpoint = fakes.experiments[0].args
    assert name == "f21" and fakes.load[0] is None
    assert fakes.load[1] == [s.orig_root, s.root, out_arg, prereg.resolve()]
    monkeypatch.setenv("TANISHI_HOME", "")
    nt.cmd_run(ns(prereg, root, tmp_path / "out2"))
    assert len(fakes.load[1]) == 4


def test_run_checks_the_preregistration_hashes_before_anything_else(tmp_path, fakes):
    root, prereg = world(tmp_path)
    p = json.loads(prereg.read_text())
    p["tree_sha256"] = "0" * 64
    prereg.write_text(json.dumps(p))
    with pytest.raises(nt.Refusal, match="the task tree is not the preregistered tree"):
        nt.cmd_run(ns(prereg, root, tmp_path / "out"))
    assert fakes.log == []


def test_run_refuses_a_phase_that_has_its_result(tmp_path, fakes):
    root, prereg = world(tmp_path)
    out = tmp_path / "out"
    (out / "pilot").mkdir(parents=True)
    (out / "pilot" / "result.json").write_text("{}")
    with pytest.raises(nt.Refusal, match="^this phase already has its result: a new attempt needs a new preregistration"):
        nt.cmd_run(ns(prereg, root, out))
    assert "probe" not in fakes.log and "experiment" not in fakes.log


def test_run_of_the_phase_without_a_result_yet_goes_on(tmp_path, fakes):
    root, prereg = world(tmp_path)
    out = tmp_path / "out"
    (out / "pilot").mkdir(parents=True)
    (out / "pilot" / "runs.jsonl").write_text("")
    assert nt.cmd_run(ns(prereg, root, out)) == 0


def pilot_result(out, content):
    (out / "pilot").mkdir(parents=True)
    (out / "pilot" / "result.json").write_text(content)


def test_the_full_phase_needs_a_finished_pilot_of_the_same_preregistration(tmp_path, fakes, capsys):
    root, prereg = world(tmp_path)
    out = tmp_path / "out"
    with pytest.raises(nt.Refusal, match="^the full phase needs a finished pilot of the same preregistration in OUT/pilot$"):
        nt.cmd_run(ns(prereg, root, out, phase="full"))  # no pilot result at all
    for bad in ("{not json", "[1]", '"text"', "{}", '{"prereg_sha256": "other"}', '{"prereg_sha256": null}'):
        (out / "pilot").mkdir(parents=True, exist_ok=True)
        (out / "pilot" / "result.json").write_text(bad)
        with pytest.raises(nt.Refusal, match="the full phase needs a finished pilot"):
            nt.cmd_run(ns(prereg, root, out, phase="full"))
    assert fakes.log == ["load_learner"] * 7
    sha = nt.sha(prereg.read_bytes())
    (out / "pilot" / "result.json").write_text(json.dumps({"prereg_sha256": sha, "verdict": "shown"}))
    assert nt.cmd_run(ns(prereg, root, out, phase="full")) == 0
    assert json.loads(capsys.readouterr().out.strip())["phase"] == "full"
    assert fakes.experiments[0].args[0].phase == "full"


def test_the_pilot_phase_does_not_need_a_pilot_result(tmp_path, fakes):
    root, prereg = world(tmp_path)
    assert nt.cmd_run(ns(prereg, root, tmp_path / "out", phase="pilot")) == 0


def test_run_finds_the_model_server_from_the_environment(tmp_path, fakes, monkeypatch):
    root, prereg = world(tmp_path)
    monkeypatch.setenv("OLLAMA_HOST", "127.0.0.1:12345")
    nt.cmd_run(ns(prereg, root, tmp_path / "o1"))
    assert fakes.probed == arena_ollama.Endpoint("127.0.0.1", 12345)
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:23456")
    nt.cmd_run(ns(prereg, root, tmp_path / "o2"))
    assert fakes.probed == arena_ollama.Endpoint("127.0.0.1", 23456)
    monkeypatch.setenv("OLLAMA_BASE_URL", "")
    nt.cmd_run(ns(prereg, root, tmp_path / "o3"))
    assert fakes.probed == arena_ollama.Endpoint("127.0.0.1", 12345)
    assert fakes.experiments[-1].args[4] == fakes.probed


def test_run_refuses_a_bad_or_absent_model_server_before_resuming(tmp_path, fakes, monkeypatch):
    root, prereg = world(tmp_path)
    out = tmp_path / "out"
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://example.com:1")
    with pytest.raises(nt.Refusal, match=r"^no local model server: OLLAMA_BASE_URL must name the loopback address"):
        nt.cmd_run(ns(prereg, root, out))
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:5")

    def down(endpoint, *a, **k):
        raise arena_ollama.ModelUnreachable("nothing answers")

    monkeypatch.setattr(arena_ollama, "probe", down)
    with pytest.raises(nt.Refusal, match=r"^no local model server: nothing answers$"):
        nt.cmd_run(ns(prereg, root, out))
    assert "resume" not in fakes.log and "experiment" not in fakes.log and not (out / "pilot").exists()


def test_run_other_errors_are_not_refusals(tmp_path, fakes, monkeypatch):
    root, prereg = world(tmp_path)

    def broken(endpoint, *a, **k):
        raise RuntimeError("something else")

    monkeypatch.setattr(arena_ollama, "probe", broken)
    with pytest.raises(RuntimeError):
        nt.cmd_run(ns(prereg, root, tmp_path / "out"))


# ------------------------------------------------------------------ cmd_analyze

def test_analyze_recomputes_the_phase_result(tmp_path, fakes, capsys):
    root, prereg = world(tmp_path)
    out = tmp_path / "out"
    assert nt.cmd_analyze(ns(prereg, root, out, phase="full", cmd="analyze")) == 0
    assert capsys.readouterr().out == json.dumps({"phase": "full", "verdict": "shown"}) + "\n"
    s, pdir = fakes.analysed
    assert s.phase == "full" and pdir == out.resolve() / "full" and fakes.log == ["analysis"]


def test_analyze_checks_both_hashes(tmp_path, fakes):
    root, prereg = world(tmp_path)
    p = json.loads(prereg.read_text())
    p["baseline_sha256"] = "1" * 64
    prereg.write_text(json.dumps(p))
    with pytest.raises(nt.Refusal, match="baseline.json is not the preregistered baseline"):
        nt.cmd_analyze(ns(prereg, root, tmp_path / "out", cmd="analyze"))
    assert fakes.log == []


# ------------------------------------------------------------------ the parser

def parse(*argv):
    return nt._parser().parse_args(list(argv))


FULL = ["--prereg", "p.json", "--tasks", "root", "--out", "out", "--phase", "pilot"]


def test_parser_reads_both_commands():
    a = parse("run", *FULL)
    assert (a.cmd, a.prereg, a.tasks, a.out, a.phase, a.learner) == ("run", "p.json", "root", "out", "pilot", None)
    assert parse("run", *FULL, "--learner", "m.x").learner == "m.x"
    b = parse("analyze", *FULL[:-1], "full")
    assert (b.cmd, b.phase) == ("analyze", "full") and not hasattr(b, "learner")
    assert nt._parser().prog == "python -m tanishi.arena.notes_trial"


@pytest.mark.parametrize("argv", [[], ["explode"], ["run"], ["analyze"], ["run", "--prereg", "p"],
                                  ["run", "--tasks", "r", "--out", "o", "--phase", "pilot"],
                                  ["run", "--prereg", "p", "--out", "o", "--phase", "pilot"],
                                  ["run", "--prereg", "p", "--tasks", "r", "--phase", "pilot"],
                                  ["run", "--prereg", "p", "--tasks", "r", "--out", "o"],
                                  ["run", *FULL[:-1], "middle"],
                                  ["analyze", "--tasks", "r", "--out", "o", "--phase", "pilot"],
                                  ["analyze", "--prereg", "p", "--out", "o", "--phase", "pilot"],
                                  ["analyze", "--prereg", "p", "--tasks", "r", "--phase", "pilot"],
                                  ["analyze", "--prereg", "p", "--tasks", "r", "--out", "o"],
                                  ["analyze", *FULL, "--learner", "m"]])
def test_parser_refuses_missing_or_wrong_arguments(argv, capsys):
    with pytest.raises(SystemExit) as e:
        nt._parser().parse_args(argv)
    assert e.value.code == 2


def test_parser_help_names_both_commands(capsys):
    with pytest.raises(SystemExit) as e:
        parse("--help")
    assert e.value.code == 0
    text = " ".join(capsys.readouterr().out.split())
    assert "run one phase, then analyze it" in text and "recompute a phase's result.json" in text
    assert "Exit 0 done, 3 refused, 1 error." in text


# ------------------------------------------------------------------ main

def test_main_sets_the_bytecode_switches_and_dispatches(monkeypatch):
    seen = []
    monkeypatch.setattr(nt, "cmd_run", lambda a: seen.append(("run", a.cmd)) or 10)
    monkeypatch.setattr(nt, "cmd_analyze", lambda a: seen.append(("analyze", a.cmd)) or 20)
    sys.dont_write_bytecode = False
    assert nt.main(["run", *FULL]) == 10
    assert sys.dont_write_bytecode is True and os.environ["PYTHONDONTWRITEBYTECODE"] == "1"
    assert nt.main(["analyze", *FULL]) == 20
    assert seen == [("run", "run"), ("analyze", "analyze")]


def test_main_prints_a_refusal_and_returns_three(monkeypatch, capsys):
    def refuse(a):
        raise nt.Refusal("not today \u00e9")
    monkeypatch.setattr(nt, "cmd_run", refuse)
    assert nt.main(["run", *FULL]) == 3 == nt.EXIT_REFUSED
    cap = capsys.readouterr()
    assert json.loads(cap.out) == {"refused": "not today \u00e9"} and cap.err == ""


def test_main_reports_any_other_error_on_stderr_and_returns_one(monkeypatch, capsys):
    def boom(a):
        raise ValueError("it broke")
    monkeypatch.setattr(nt, "cmd_analyze", boom)
    assert nt.main(["analyze", *FULL]) == 1 == nt.EXIT_ERROR
    cap = capsys.readouterr()
    assert cap.out == "" and cap.err == "notes_trial: error (ValueError: it broke)\n"


def test_main_reads_sys_argv_when_given_none(monkeypatch):
    monkeypatch.setattr(nt, "cmd_run", lambda a: 7)
    monkeypatch.setattr(sys, "argv", ["prog", "run", *FULL])
    assert nt.main() == 7


def test_main_lets_argparse_exit(capsys):
    with pytest.raises(SystemExit) as e:
        nt.main(["run"])
    assert e.value.code == 2


# ------------------------------------------------------------------ the scrub and the script entry

class Exec(Exception):
    pass


@pytest.fixture
def execs(monkeypatch):
    calls = []

    def fake_execve(path, argv, env):
        calls.append((path, argv, env))
        raise Exec

    monkeypatch.setattr(nt.os, "execve", fake_execve)
    return calls


@pytest.mark.parametrize("argv", [["prog"], [], ["prog", "analyze", "--x"], ["prog", "RUN"], ["prog", ""]])
def test_scrub_leaves_other_commands_alone(monkeypatch, execs, argv):
    monkeypatch.setattr(sys, "argv", argv)
    assert nt._scrub_and_exec() is None
    assert execs == []


def test_scrub_moves_everything_to_a_private_file_and_restarts_bare(monkeypatch, execs, tmp_path):
    monkeypatch.setattr(sys, "argv", ["prog", "run", "--prereg", "P", "--learner", "x"])
    monkeypatch.setenv("PATH", "/bin:/usr/bin")
    monkeypatch.setenv("LANG", "C.UTF-8")
    monkeypatch.setenv("SECRET_HELD_OUT", "s3cret")
    monkeypatch.setattr(sys, "path", ["", "/entry/a", "/entry/b"])
    monkeypatch.chdir(tmp_path)
    chdirs = []
    monkeypatch.setattr(nt.os, "chdir", lambda p: chdirs.append(p))
    with pytest.raises(Exec):
        nt._scrub_and_exec()
    path, argv, env = execs[0]
    assert path == sys.executable and argv[:4] == [sys.executable, "-I", "-c", nt._BOOT] and len(argv) == 5
    assert env == {"PATH": "/bin:/usr/bin", "LANG": "C.UTF-8"}
    assert chdirs == [os.getcwd()]
    private = Path(argv[4])
    assert private.name.startswith("f22-args-") and private.is_file()
    try:
        data = json.loads(private.read_text(encoding="utf-8"))
        assert data["argv"] == ["run", "--prereg", "P", "--learner", "x"]
        assert data["env"]["SECRET_HELD_OUT"] == "s3cret" and data["env"]["PATH"] == "/bin:/usr/bin"
        assert data["sys_path"] == [os.path.realpath(tmp_path), os.path.realpath("/entry/a"), os.path.realpath("/entry/b")]
        assert oct(private.stat().st_mode & 0o777) == "0o600"
    finally:
        private.unlink()


def test_scrub_passes_only_the_variables_that_are_set(monkeypatch, execs):
    monkeypatch.setattr(sys, "argv", ["prog", "run"])
    monkeypatch.delenv("PATH", raising=False)
    monkeypatch.setenv("LANG", "")
    with pytest.raises(Exec):
        nt._scrub_and_exec()
    _, argv, env = execs[0]
    assert env == {}
    Path(argv[4]).unlink()
    monkeypatch.setenv("LANG", "de_DE.UTF-8")
    with pytest.raises(Exec):
        nt._scrub_and_exec()
    _, argv, env = execs[1]
    assert env == {"LANG": "de_DE.UTF-8"}
    Path(argv[4]).unlink()


def test_boot_program_reads_deletes_and_calls_main():
    assert "sys.path[:] = d['sys_path']" in nt._BOOT and "os.unlink(sys.argv[1])" in nt._BOOT
    assert "os.environ.clear(); os.environ.update(d['env'])" in nt._BOOT
    assert "from tanishi.arena.notes_trial import main; sys.exit(main(d['argv']))" in nt._BOOT
    compile(nt._BOOT, "<boot>", "exec")


def test_running_the_file_as_a_script_calls_main_and_exits(monkeypatch, capsys, execs):
    monkeypatch.setattr(sys, "argv", ["notes_trial.py", "analyze", "--help"])
    with pytest.raises(SystemExit) as e:
        runpy.run_path(nt.__file__, run_name="__main__")
    assert e.value.code == 0
    assert "python -m tanishi.arena.notes_trial" in capsys.readouterr().out and execs == []


def test_running_the_file_as_a_script_with_run_restarts_through_the_scrub(monkeypatch, execs):
    monkeypatch.setattr(sys, "argv", ["notes_trial.py", "run", *FULL])
    with pytest.raises(Exec):
        runpy.run_path(nt.__file__, run_name="__main__")
    assert len(execs) == 1
    Path(execs[0][1][4]).unlink()


def test_importing_the_file_does_nothing(monkeypatch, execs):
    monkeypatch.setattr(sys, "argv", ["x", "run"])
    ns_ = runpy.run_path(nt.__file__, run_name="f22_not_main")
    assert callable(ns_["main"]) and execs == []
