"""F06 one-command verify, the command line (tanishi.publisher.__main__): arguments, exit codes and what it prints.

The in-process tests replace ``verify``, ``rerun`` and ``ollama_digest`` inside ``tanishi.publisher.__main__`` with
fakes, so they test the command line alone. One test runs ``python -m tanishi.publisher`` for real on a broken
receipt. No network, no model.
"""
from __future__ import annotations

import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

from tanishi.publisher import __main__ as cli
from tanishi.publisher.rerun import DEFAULT_TOLERANCE, RerunResult
from tanishi.publisher.verify import DEFAULT_BASE, Result

REPO_ROOT = Path(__file__).resolve().parents[2]
RECEIPT = {"entry": "FX1", "attempt": 2, "decision": "accepted", "model": {"name": "gemma3:4b", "digest": "sha256:aa"}}


class Calls:
    def __init__(self) -> None:
        self.verify: list[tuple] = []
        self.rerun: list[tuple] = []
        self.digest: list[str] = []


@pytest.fixture
def fakes(monkeypatch):
    calls = Calls()
    state = types.SimpleNamespace(problems=[], raise_exc=None, rerun_problems=[], local="sha256:aa", decision="accepted")

    def verify(receipt, *, base):
        calls.verify.append((receipt, base))
        if state.raise_exc:
            raise state.raise_exc
        return Result(receipt, list(state.problems), dict(RECEIPT))

    def rerun(receipt, *, run_fn, base, tolerance):
        calls.rerun.append((receipt, run_fn, base, tolerance))
        return RerunResult(tolerance, list(state.rerun_problems), [], state.decision)

    def ollama_digest(name):
        calls.digest.append(name)
        return state.local

    monkeypatch.setattr(cli, "verify", verify)
    monkeypatch.setattr(cli, "rerun", rerun)
    monkeypatch.setattr(cli, "ollama_digest", ollama_digest)
    state.calls = calls
    return state


def executor(arm, seed):  # used as --rerun tests.publisher...:executor through a fake module
    return 0.5


@pytest.fixture
def exec_module(monkeypatch):
    mod = types.ModuleType("_f06_cli_exec_mod")
    mod.score = executor
    mod.ns = types.SimpleNamespace(inner=executor)
    mod.not_callable = 3
    monkeypatch.setitem(sys.modules, "_f06_cli_exec_mod", mod)
    return mod


def test_usage_errors_exit_2(fakes, capsys):
    for argv in ([], ["verify"], ["nope", "x.json"], ["verify", "x.json", "--tolerance", "abc"]):
        with pytest.raises(SystemExit) as exc:
            cli.main(argv)
        assert exc.value.code == 2
    assert fakes.calls.verify == []


def test_parser_defaults():
    args = cli._parser().parse_args(["verify", "r.json"])
    assert (args.command, args.receipt, args.base, args.rerun) == ("verify", "r.json", DEFAULT_BASE, None)
    assert args.tolerance == DEFAULT_TOLERANCE and args.no_model_check is False
    args = cli._parser().parse_args(["verify", "r.json", "--base", "refs/heads/x", "--rerun", "m:f",
                                     "--tolerance", "0.25", "--no-model-check"])
    assert (args.base, args.rerun, args.tolerance, args.no_model_check) == ("refs/heads/x", "m:f", 0.25, True)
    assert cli._parser().prog == "python -m tanishi.publisher"
    assert cli._parser().description == (
        "``python -m tanishi.publisher verify <receipt-path> [--base <ref>] [--rerun MODULE:CALLABLE]``."
    )


def test_a_receipt_that_verifies_exits_0(fakes, capsys):
    assert cli.main(["verify", "receipts/a.json"]) == 0
    assert fakes.calls.verify == [("receipts/a.json", DEFAULT_BASE)]
    out = capsys.readouterr().out
    assert out.startswith("OK receipts/a.json: FX1 attempt 2 accepted; ")
    assert f"against {DEFAULT_BASE}" in out
    assert fakes.calls.rerun == [] and fakes.calls.digest == []


def test_the_base_is_passed_through(fakes, capsys):
    assert cli.main(["verify", "r.json", "--base", "refs/remotes/up/main"]) == 0
    assert fakes.calls.verify == [("r.json", "refs/remotes/up/main")]
    assert "against refs/remotes/up/main" in capsys.readouterr().out


def test_a_receipt_with_problems_exits_1_and_lists_them(fakes, capsys):
    fakes.problems = ["first thing", "second thing"]
    assert cli.main(["verify", "r.json"]) == 1
    assert capsys.readouterr().out == "FAIL r.json: 2 problem(s)\n  - first thing\n  - second thing\n"


def test_an_exception_in_verify_is_a_clean_exit_1(fakes, capsys):
    fakes.raise_exc = KeyError("boom")
    assert cli.main(["verify", "r.json"]) == 1
    assert capsys.readouterr().out == "FAIL r.json: KeyError: 'boom'\n"


def test_rerun_checks_the_local_model_then_reruns(fakes, exec_module, capsys):
    assert cli.main(["verify", "r.json", "--rerun", "_f06_cli_exec_mod:score", "--tolerance", "0.2"]) == 0
    assert fakes.calls.digest == ["gemma3:4b"]
    ((receipt, run_fn, base, tol),) = fakes.calls.rerun
    assert (receipt, run_fn, base, tol) == ("r.json", executor, DEFAULT_BASE, 0.2)
    out = capsys.readouterr().out.splitlines()
    assert out[-1] == "OK rerun: every score within 0.2 of the stored one, decision accepted"


def test_rerun_refuses_another_local_model_digest(fakes, exec_module, capsys):
    fakes.local = "sha256:bb"
    assert cli.main(["verify", "r.json", "--rerun", "_f06_cli_exec_mod:score"]) == 1
    assert fakes.calls.rerun == []
    assert capsys.readouterr().out.splitlines()[-1] == (
        "FAIL rerun: local Ollama has gemma3:4b at sha256:bb, the receipt was scored with sha256:aa"
    )


def test_rerun_without_the_model_check(fakes, exec_module, capsys):
    fakes.local = None
    assert cli.main(["verify", "r.json", "--rerun", "_f06_cli_exec_mod:ns.inner", "--no-model-check"]) == 0
    assert fakes.calls.digest == [] and fakes.calls.rerun[0][1] is executor


def test_a_failed_rerun_exits_1_and_lists_the_problems(fakes, exec_module, capsys):
    fakes.rerun_problems = ["seed 1 off", "decision flipped"]
    assert cli.main(["verify", "r.json", "--rerun", "_f06_cli_exec_mod:score", "--no-model-check"]) == 1
    out = capsys.readouterr().out.splitlines()
    assert out[-3:] == [f"FAIL rerun (tolerance {DEFAULT_TOLERANCE:g}): 2 problem(s)", "  - seed 1 off",
                        "  - decision flipped"]


def test_no_rerun_when_the_receipt_does_not_verify(fakes, exec_module):
    fakes.problems = ["bad"]
    assert cli.main(["verify", "r.json", "--rerun", "_f06_cli_exec_mod:score"]) == 1
    assert fakes.calls.rerun == [] and fakes.calls.digest == []


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ("_f06_cli_exec_mod", "FAIL rerun: ValueError: --rerun wants MODULE:CALLABLE, got '_f06_cli_exec_mod'"),
        (":score", "FAIL rerun: ValueError: --rerun wants MODULE:CALLABLE, got ':score'"),
        ("_f06_cli_exec_mod:", "FAIL rerun: ValueError: --rerun wants MODULE:CALLABLE, got '_f06_cli_exec_mod:'"),
        ("_f06_cli_exec_mod:not_callable", "FAIL rerun: TypeError: _f06_cli_exec_mod:not_callable is not callable"),
        ("_f06_cli_exec_mod:missing", "FAIL rerun: AttributeError: "),
    ],
)
def test_a_bad_executor_is_a_clean_exit_1(fakes, exec_module, capsys, spec, message):
    assert cli.main(["verify", "r.json", "--rerun", spec, "--no-model-check"]) == 1
    assert capsys.readouterr().out.splitlines()[-1].startswith(message)
    assert fakes.calls.rerun == []


def test_load_executor_walks_dotted_attributes(exec_module):
    assert cli._load_executor("_f06_cli_exec_mod:score") is executor
    assert cli._load_executor("_f06_cli_exec_mod:ns.inner") is executor
    import os.path

    assert cli._load_executor("os.path:join") is os.path.join


def test_the_module_runs_main_as_a_script(tmp_path):
    """``python -m tanishi.publisher verify`` on a broken receipt: exit 1 and a FAIL line, no traceback."""
    repo = tmp_path / "r"
    repo.mkdir()
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT), HOME=str(tmp_path / "home"), GIT_CONFIG_GLOBAL=os.devnull,
               GIT_CONFIG_NOSYSTEM="1")
    subprocess.run(["git", "init", "-q", str(repo)], check=True, env=env, capture_output=True)
    (repo / "bad.json").write_text("{not json")
    p = subprocess.run([sys.executable, "-m", "tanishi.publisher", "verify", "bad.json"], cwd=repo, env=env,
                       capture_output=True, text=True, timeout=60, check=False)
    assert p.returncode == 1, p.stdout + p.stderr
    assert p.stdout.startswith("FAIL bad.json: ") and "Traceback" not in p.stderr
    p = subprocess.run([sys.executable, "-m", "tanishi.publisher"], cwd=repo, env=env, capture_output=True,
                       text=True, timeout=60, check=False)
    assert p.returncode == 2
