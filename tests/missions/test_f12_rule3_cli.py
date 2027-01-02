"""F12 rule-3 strengthening: the launchd plist and the command line, called directly, never installed for real.

Names: tanishi.runner, tanishi.runner.plist, tanishi.runner.__main__.
Every path written is under tmp_path; HOME and TANISHI_HOME point there; no process is started but one `python -c`.
"""
# ruff: noqa: F811
import importlib
import io
import json
import os
import runpy
import stat
import subprocess
import sys
import types
from pathlib import Path

import pytest
from f12_rule3_kit import fresh, resolve_all  # noqa: F401

from tanishi.core_state import db

plist = importlib.import_module("tanishi.runner.plist")
cli = importlib.import_module("tanishi.runner.__main__")
runner_pkg = importlib.import_module("tanishi.runner")


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "th"))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    for var in ("TANISHI_RUNNER_PYTHON", "TANISHI_MISSION_CAPABILITIES"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(db, "_durable", db._durable)


@pytest.mark.parametrize("module", [plist, cli, runner_pkg])
def test_annotations_resolve(module, fresh):
    resolve_all(fresh(module))


# ================================================================ plist


def test_repo_root_is_the_directory_holding_the_package():
    root = plist.repo_root()
    assert (root / "tanishi" / "runner" / "plist.py").samefile(Path(plist.__file__))
    assert root == Path(plist.__file__).resolve().parent.parent.parent


class Done:
    def __init__(self, rc):
        self.returncode = rc


def test_fixed_runs_the_probe_with_a_timeout_and_reads_the_exit_code(monkeypatch):
    calls = []

    def fake_run(argv, **kw):
        calls.append((argv, kw))
        return Done(rc)

    monkeypatch.setattr(plist.subprocess, "run", fake_run)
    for rc, want in ((0, True), (1, False), (-1, False), (2, False)):
        calls.clear()
        assert plist._fixed("/x/python") is want
        argv, kw = calls[0]
        assert argv == ["/x/python", "-c", plist._PROBE]
        assert kw == {"capture_output": True, "timeout": 20, "check": False}


def test_fixed_is_false_when_the_python_cannot_run(monkeypatch):
    def raises(exc):
        def fake(argv, **kw):
            raise exc
        return fake

    monkeypatch.setattr(plist.subprocess, "run", raises(FileNotFoundError("x")))
    assert plist._fixed("/nope") is False
    monkeypatch.setattr(plist.subprocess, "run", raises(subprocess.TimeoutExpired("x", 20)))
    assert plist._fixed("/slow") is False
    monkeypatch.setattr(plist.subprocess, "run", raises(PermissionError("x")))
    assert plist._fixed("/noexec") is False
    monkeypatch.setattr(plist.subprocess, "run", raises(ValueError("not caught")))
    with pytest.raises(ValueError):
        plist._fixed("/weird")


def test_the_probe_agrees_with_the_real_check_for_this_python():
    import sqlite3

    from tanishi.missions.safety import sqlite_is_fixed
    assert plist._fixed(sys.executable) is sqlite_is_fixed(tuple(sqlite3.sqlite_version_info[:3]))


def test_the_probe_accepts_exactly_the_fixed_versions(tmp_path):
    for version, want in (("(3,51,3)", 0), ("(3,44,6)", 0), ("(3,50,7)", 0), ("(3,51,2)", 1), ("(3,44,5)", 1)):
        src = plist._PROBE.replace("sqlite3.sqlite_version_info[:3]", version)
        assert subprocess.run([sys.executable, "-c", src], check=False).returncode == want


def test_runner_python_prefers_the_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("TANISHI_RUNNER_PYTHON", "rel/python")
    assert plist.runner_python() == str(Path("rel/python").absolute())
    monkeypatch.setenv("TANISHI_RUNNER_PYTHON", str(tmp_path / "abs" / "python"))
    monkeypatch.setattr(plist, "_fixed", lambda p: pytest.fail("the environment's choice is not probed"))
    assert plist.runner_python() == str(tmp_path / "abs" / "python")


def _exe(tmp_path, name):
    p = tmp_path / name
    p.write_text("#!/bin/sh\n")
    return str(p)


def test_runner_python_takes_this_python_when_fixed(monkeypatch, tmp_path):
    me = _exe(tmp_path, "me")
    monkeypatch.setattr(plist.sys, "executable", me)
    monkeypatch.setattr(plist, "CANDIDATES", (_exe(tmp_path, "other"),))
    monkeypatch.setattr(plist, "_fixed", lambda p: True)
    assert plist.runner_python() == me


def test_runner_python_walks_the_candidates_for_one_that_exists_and_is_fixed(monkeypatch, tmp_path):
    me, bad, good = _exe(tmp_path, "me"), _exe(tmp_path, "bad"), _exe(tmp_path, "good")
    ghost = str(tmp_path / "ghost-good")  # does not exist, though the probe would call it fixed
    monkeypatch.setattr(plist.sys, "executable", me)
    monkeypatch.setattr(plist, "CANDIDATES", (bad, ghost, good, _exe(tmp_path, "good2")))
    probed = []

    def fixed(p):
        probed.append(p)
        return "good" in p

    monkeypatch.setattr(plist, "_fixed", fixed)
    assert plist.runner_python() == good
    assert probed == [me, bad, good]  # a missing file is not even probed


def test_runner_python_falls_back_to_this_python_when_none_is_safe(monkeypatch, tmp_path):
    me = _exe(tmp_path, "me")
    monkeypatch.setattr(plist.sys, "executable", me)
    monkeypatch.setattr(plist, "CANDIDATES", (_exe(tmp_path, "c"),))
    monkeypatch.setattr(plist, "_fixed", lambda p: False)
    assert plist.runner_python() == me
    monkeypatch.setattr(plist.sys, "executable", "")  # an empty executable is skipped, not probed
    monkeypatch.setattr(plist, "CANDIDATES", ())
    monkeypatch.setattr(plist, "_fixed", lambda p: pytest.fail("nothing to probe"))
    assert plist.runner_python() == str(Path("").absolute())


def test_s_escapes_markup_but_leaves_quotes():
    assert plist._s('a<b>&"c\'') == "<string>a&lt;b&gt;&amp;\"c'</string>"


def _fixed_python(monkeypatch, tmp_path):
    py = _exe(tmp_path, "fixedpy")
    monkeypatch.setenv("TANISHI_RUNNER_PYTHON", py)
    return py


def test_plist_xml_names_everything_launchd_needs(monkeypatch, tmp_path):
    py = _fixed_python(monkeypatch, tmp_path)
    monkeypatch.delenv("TANISHI_CORE_STATE_DB")
    th = tmp_path / "th"
    text = plist.plist_xml()
    assert text.startswith('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE plist')
    assert text.endswith("</plist>\n")
    assert f"<key>Label</key><string>{plist.LABEL}</string>" in text and plist.LABEL == "com.tanishi.runner"
    args = [py, "-m", "tanishi.runner", "run"]
    assert "<array>" + "".join(f"\n    <string>{a}</string>" for a in args) + "\n  </array>" in text
    assert f"<key>WorkingDirectory</key><string>{plist.repo_root()}</string>" in text
    assert f"<key>TANISHI_HOME</key><string>{th}</string>" in text
    assert f"<key>StandardOutPath</key><string>{th / 'logs' / 'runner.log'}</string>" in text
    assert f"<key>StandardErrorPath</key><string>{th / 'logs' / 'runner.err'}</string>" in text
    assert "<key>RunAtLoad</key>\n  <true/>" in text
    assert "<key>KeepAlive</key>\n  <dict>\n    <key>SuccessfulExit</key>\n    <false/>" in text
    assert "<key>ThrottleInterval</key>\n  <integer>30</integer>" in text
    assert "TANISHI_CORE_STATE_DB" not in text.split("<key>EnvironmentVariables</key>")[1].split("<key>RunAtLoad")[0]
    assert "TANISHI_MISSION_CAPABILITIES" not in text


def test_plist_xml_passes_on_the_two_optional_variables_only_when_set(monkeypatch, tmp_path):
    _fixed_python(monkeypatch, tmp_path)
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", "/db/with <odd> & name.db")
    text = plist.plist_xml()
    assert "<key>TANISHI_CORE_STATE_DB</key><string>/db/with &lt;odd&gt; &amp; name.db</string>" in text
    assert "TANISHI_MISSION_CAPABILITIES" not in text
    monkeypatch.setenv("TANISHI_MISSION_CAPABILITIES", "a.b,c")
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", "")
    text = plist.plist_xml()
    assert "<key>TANISHI_MISSION_CAPABILITIES</key><string>a.b,c</string>" in text
    assert "TANISHI_CORE_STATE_DB" not in text


def test_plist_xml_defaults_its_home_to_dot_tanishi_under_home(monkeypatch, tmp_path):
    _fixed_python(monkeypatch, tmp_path)
    monkeypatch.delenv("TANISHI_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "h2"))
    home = tmp_path / "h2" / ".tanishi"
    text = plist.plist_xml()
    assert f"<key>TANISHI_HOME</key><string>{home}</string>" in text
    assert f"<string>{home / 'logs' / 'runner.log'}</string>" in text
    monkeypatch.setenv("TANISHI_HOME", "~/viatilde")
    assert f"<key>TANISHI_HOME</key><string>{tmp_path / 'h2' / 'viatilde'}</string>" in plist.plist_xml()
    monkeypatch.setenv("TANISHI_HOME", "relative/th")
    assert f"<key>TANISHI_HOME</key><string>{Path('relative/th').absolute()}</string>" in plist.plist_xml()


# ================================================================ __main__: main() routing


def test_main_without_a_known_command_prints_usage_and_exits_two(capsys):
    for argv in ([], ["bogus"], ["RUN"], [""]):
        assert cli.main(argv) == 2
        err = capsys.readouterr().err
        assert err == "usage: python -m tanishi.runner submit | run [--until-idle] | plist | install [path]\n"


def test_main_reads_sys_argv_when_not_given_a_list(monkeypatch, capsys):
    monkeypatch.setattr(cli, "cmd_plist", lambda: 7)
    monkeypatch.setattr(sys, "argv", ["prog", "plist"])
    assert cli.main() == 7
    monkeypatch.setattr(sys, "argv", ["prog"])
    assert cli.main() == 2
    monkeypatch.setattr(sys, "argv", ["prog", "install", "/where"])
    monkeypatch.setattr(cli, "cmd_install", lambda d: d)
    assert cli.main() == "/where"


def test_main_dispatches_each_command_with_its_arguments(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "cmd_submit", lambda: seen.append("submit") or 11)
    monkeypatch.setattr(cli, "cmd_run", lambda until_idle: seen.append(("run", until_idle)) or 12)
    monkeypatch.setattr(cli, "cmd_plist", lambda: seen.append("plist") or 13)
    monkeypatch.setattr(cli, "cmd_install", lambda dest: seen.append(("install", dest)) or 14)
    assert cli.main(["submit"]) == 11
    assert cli.main(["run"]) == 12 and cli.main(["run", "--until-idle"]) == 12 and cli.main(["run", "x", "--until-idle"]) == 12
    assert cli.main(["plist"]) == 13
    assert cli.main(["install"]) == 14 and cli.main(["install", "/p"]) == 14 and cli.main(["install", "/p", "q"]) == 14
    assert cli.main(["submit", "run"]) == 11
    assert seen == ["submit", ("run", False), ("run", True), ("run", True), "plist", ("install", None),
                    ("install", "/p"), ("install", "/p"), "submit"]
    seen.clear()
    assert cli.main(["--until-idle"]) == 2 and cli.main(["x", "run"]) == 2 and cli.main(["x", "install"]) == 2
    assert seen == []


def test_running_the_module_as_a_script_exits_with_the_command_code(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("TANISHI_RUNNER_PYTHON", str(tmp_path / "py"))
    monkeypatch.setattr(sys, "argv", ["tanishi.runner", "plist"])
    with pytest.raises(SystemExit) as err:
        runpy.run_module("tanishi.runner.__main__", run_name="__main__")
    assert err.value.code == 0
    assert capsys.readouterr().out.startswith('<?xml version="1.0"')
    monkeypatch.setattr(sys, "argv", ["tanishi.runner"])
    with pytest.raises(SystemExit) as err:
        runpy.run_module("tanishi.runner.__main__", run_name="__main__")
    assert err.value.code == 2
    monkeypatch.setattr(sys, "argv", ["tanishi.runner", "plist"])
    assert runpy.run_module("tanishi.runner.__main__", run_name="not_main")["__name__"] == "not_main"
    assert capsys.readouterr().out == ""  # imported, not run


# ================================================================ __main__: the commands


def test_cmd_plist_prints_the_plist_and_returns_zero(monkeypatch, capsys):
    monkeypatch.setattr(plist, "plist_xml", lambda: "<plist/>\n")
    assert cli.cmd_plist() == 0
    assert capsys.readouterr().out == "<plist/>\n"


def test_cmd_submit_creates_the_mission_from_stdin(monkeypatch, capsys):
    from tanishi.missions import create

    got = []
    monkeypatch.setattr(create, "create_mission", lambda objective, steps, **kw: got.append((objective, steps, kw)) or "M1")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"objective": "o", "steps": [1]})))
    assert cli.cmd_submit() == 0
    assert json.loads(capsys.readouterr().out) == {"mission_id": "M1"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(
        {"objective": "o2", "steps": [2], "origin": "owner", "owner": "tanishi"})))
    assert cli.cmd_submit() == 0
    assert got == [("o", [1], {"origin": "test", "owner": "user"}),
                   ("o2", [2], {"origin": "owner", "owner": "tanishi"})]


def test_cmd_submit_for_real_writes_a_pending_mission(monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(
        {"objective": "real one", "steps": [{"capability": "c", "input": {"k": 1}}]})))
    assert cli.cmd_submit() == 0
    mid = json.loads(capsys.readouterr().out)["mission_id"]
    import sqlite3
    c = sqlite3.connect(db.resolve_path())
    try:
        assert c.execute("SELECT state, objective FROM missions WHERE id=?", (mid,)).fetchone() == ("pending", "real one")
    finally:
        c.close()


def test_cmd_install_writes_the_plist_where_asked_and_never_loads_it(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(plist, "plist_xml", lambda: "<plist>x</plist>\n")
    dest = tmp_path / "a" / "b" / "my.plist"  # two directories that do not exist yet
    th = tmp_path / "t1" / "t2"
    monkeypatch.setenv("TANISHI_HOME", str(th))
    assert cli.cmd_install(str(dest)) == 0
    assert dest.read_text() == "<plist>x</plist>\n"
    assert stat.S_IMODE(dest.stat().st_mode) == 0o644
    assert (th / "logs").is_dir()
    assert capsys.readouterr().out == (f"wrote {dest}\nto load it, run:\n  launchctl bootstrap gui/$(id -u) {dest}\n")
    assert cli.cmd_install(str(dest)) == 0  # again: the directories exist, nothing breaks
    assert not (tmp_path / "home" / ".tanishi").exists()


def test_cmd_install_default_destination_and_home(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(plist, "plist_xml", lambda: "<plist>y</plist>\n")
    monkeypatch.delenv("TANISHI_HOME")
    home = tmp_path / "home"
    assert cli.cmd_install(None) == 0
    path = home / "Library" / "LaunchAgents" / "com.tanishi.runner.plist"
    assert path.read_text() == "<plist>y</plist>\n"
    assert (home / ".tanishi" / "logs").is_dir()
    assert f"wrote {path}\n" in capsys.readouterr().out
    assert cli.cmd_install(None) == 0
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "other"))
    assert cli.cmd_install(None) == 0
    assert (tmp_path / "other" / "logs").is_dir()
    monkeypatch.setenv("TANISHI_HOME", "~/tilde")
    assert cli.cmd_install(str(tmp_path / "x.plist")) == 0
    assert (home / "tilde" / "logs").is_dir()


# ================================================================ __main__: the registry and cmd_run


def test_build_registry_loads_the_named_capability_modules(monkeypatch, capsys):
    from tanishi import tools

    packs = []
    monkeypatch.setattr(tools, "register_all_tools", lambda brain, registry: packs.append((brain, registry)))
    registered = []
    mod_a = types.ModuleType("f12_r3_a")
    mod_a.CAPABILITIES = {"a.do": "adapter-a"}
    mod_a.register = lambda registry: registered.append(("a", registry))
    mod_b = types.ModuleType("f12_r3_b")
    mod_b.CAPABILITIES = {"b.do": "adapter-b"}
    mod_c = types.ModuleType("f12_r3_c")  # no CAPABILITIES, no register
    for mod in (mod_a, mod_b, mod_c):
        monkeypatch.setitem(sys.modules, mod.__name__, mod)
    monkeypatch.setenv("TANISHI_MISSION_CAPABILITIES", " f12_r3_a, ,f12_r3_b ,,f12_r3_c")
    registry, adapters = cli._build_registry()
    from tanishi.tools.registry import ToolRegistry

    assert isinstance(registry, ToolRegistry)
    assert adapters == {"a.do": "adapter-a", "b.do": "adapter-b"}
    assert registered == [("a", registry)] and packs == [(None, registry)]
    assert capsys.readouterr().err == ""
    monkeypatch.delenv("TANISHI_MISSION_CAPABILITIES")
    assert cli._build_registry()[1] == {}


def test_build_registry_survives_a_tool_pack_that_does_not_import(monkeypatch, capsys):
    from tanishi import tools

    def broken(brain, registry):
        raise ImportError("no such pack")

    monkeypatch.setattr(tools, "register_all_tools", broken)
    registry, adapters = cli._build_registry()
    assert adapters == {} and registry is not None
    assert capsys.readouterr().err == "tool packs not registered: ImportError\n"


def _fake_runner(monkeypatch):
    from tanishi.missions import runner as runner_mod

    made = []

    class FakeRunner:
        def __init__(self, registry, **kw):
            self.registry, self.kw, self.stopped = registry, kw, 0
            made.append(self)

        def stop(self):
            self.stopped += 1

        def run(self):
            return 17

    monkeypatch.setattr(runner_mod, "Runner", FakeRunner)
    monkeypatch.setattr(cli, "_build_registry", lambda: ("REG", {"x": "adapter"}))
    return made


def test_cmd_run_builds_a_contract_only_runner_and_stops_it_on_sigterm(monkeypatch):
    from tanishi.missions import safety

    monkeypatch.setattr(safety, "require_safe_sqlite", lambda: "3.99.0")
    made = _fake_runner(monkeypatch)
    handlers = {}
    monkeypatch.setattr(cli.signal, "signal", lambda sig, fn: handlers.setdefault(sig, fn))
    db.set_durable(False)
    assert cli.cmd_run(True) == 17
    assert made[0].registry == "REG"
    assert made[0].kw == {"adapters": {"x": "adapter"}, "until_idle": True, "require_contract": True}
    assert db._durable is True
    handlers[cli.signal.SIGTERM](15, None)
    assert made[0].stopped == 1
    assert cli.cmd_run(False) == 17 and made[1].kw["until_idle"] is False


def test_cmd_run_refuses_an_unsafe_sqlite_before_doing_anything(monkeypatch, capsys):
    from tanishi.missions import runner as runner_mod
    from tanishi.missions import safety

    def unsafe():
        raise safety.UnsafeSQLite("too old\nSQLite 3.1 is not safe")

    monkeypatch.setattr(safety, "require_safe_sqlite", unsafe)
    monkeypatch.setattr(cli, "_build_registry", lambda: pytest.fail("a refused runner builds nothing"))
    monkeypatch.setattr(runner_mod, "Runner", lambda *a, **k: pytest.fail("a refused runner is not created"))
    db.set_durable(False)
    assert cli.cmd_run(True) == runner_mod.EXIT_UNSAFE_SQLITE == 3
    assert capsys.readouterr().err == "too old\nSQLite 3.1 is not safe\n"
    assert db._durable is False


def test_the_environment_is_not_leaked_into_the_cli_tests():
    assert os.environ["TANISHI_HOME"].endswith("th")


def test_the_modules_run_their_own_top_level_code_the_same_way_again(fresh):
    copy = fresh(plist)
    assert copy.LABEL == "com.tanishi.runner" and copy.FORBIDDEN_DIRS == ("Documents", "Desktop", "Downloads")
    assert copy.CANDIDATES == ("/opt/homebrew/bin/python3.12", "/opt/homebrew/bin/python3", "/usr/local/bin/python3",
                               "/usr/bin/python3")
    assert copy._s("<a>") == "<string>&lt;a&gt;</string>"
    main_copy = fresh(cli)
    assert main_copy.main([]) == 2 and main_copy.main(["bogus"]) == 2
    assert main_copy.cmd_plist() == 0
    import inspect
    assert inspect.signature(main_copy.main).parameters["argv"].default is None
    assert inspect.signature(main_copy.cmd_install).parameters["dest"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
