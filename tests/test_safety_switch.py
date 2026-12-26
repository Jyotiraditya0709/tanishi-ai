"""F01 builder tests: tanishi/safety_switch.py, the guard's on/off switch, and the .env files entry points load."""
import os
import subprocess
import sys

import pytest

from tanishi import safety_switch
from tanishi.substrate import router
from tanishi.tools import registry


@pytest.mark.parametrize("value", [None, "", "  ", "1", "true", "on", "yes", "ON", "flase", "of", "2", "-1"])
def test_guard_is_on_unless_explicitly_off(value):
    env = {} if value is None else {"TANISHI_GUARD": value}
    assert safety_switch.guard_enabled(env) is True
    assert safety_switch.startup_warning(env) is None


@pytest.mark.parametrize("value", ["0", "false", "off", "no", " OFF ", "False", "No\n"])
def test_only_an_explicit_off_value_turns_it_off(value):
    env = {"TANISHI_GUARD": value}
    assert safety_switch.guard_enabled(env) is False
    warning = safety_switch.startup_warning(env)
    assert warning and "OFF" in warning and "TANISHI_GUARD" in warning and "spend cap" in warning


def test_the_switch_is_read_at_each_call_not_at_import(monkeypatch):
    monkeypatch.setattr(registry, "_GUARD_ON", None)
    monkeypatch.setattr(router, "_GUARD_ON", None)
    monkeypatch.delenv("TANISHI_GUARD", raising=False)
    assert registry.guard_on() is True and router.guard_on() is True
    monkeypatch.setenv("TANISHI_GUARD", "0")
    assert registry.guard_on() is False and router.guard_on() is False
    monkeypatch.setenv("TANISHI_GUARD", "garbage")
    assert registry.guard_on() is True and router.guard_on() is True


def test_a_forced_module_value_still_wins_for_tests(monkeypatch):
    monkeypatch.setenv("TANISHI_GUARD", "0")
    monkeypatch.setattr(registry, "_GUARD_ON", True)
    assert registry.guard_on() is True
    monkeypatch.delenv("TANISHI_GUARD")
    monkeypatch.setattr(router, "_GUARD_ON", False)
    assert router.guard_on() is False


def test_a_fresh_process_with_nothing_set_has_the_guard_on():
    env = {k: v for k, v in os.environ.items() if k != "TANISHI_GUARD"}
    code = "from tanishi.tools import registry; from tanishi.substrate import router; " \
           "print(registry.guard_on(), router.guard_on())"
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
    assert out.stdout.split() == ["True", "True"]


def test_force_off_turns_it_off_for_the_process_only(monkeypatch):
    monkeypatch.setattr(safety_switch, "_forced_off", None)
    monkeypatch.delenv("TANISHI_GUARD", raising=False)
    safety_switch.force_off("parent is off")
    assert safety_switch.guard_enabled() is False
    assert "forced off: parent is off" in safety_switch.startup_warning()
    assert "TANISHI_GUARD" not in os.environ, "force_off never touches the environment"
    assert safety_switch.guard_enabled({}) is True, "an explicit environment ignores the process override"


@pytest.mark.parametrize("reason", ["", "   ", None, 3])
def test_force_off_needs_a_reason(monkeypatch, reason):
    monkeypatch.setattr(safety_switch, "_forced_off", None)
    with pytest.raises(ValueError):
        safety_switch.force_off(reason)
    assert safety_switch._forced_off is None


def test_env_files_are_the_working_directory_then_the_repo(tmp_path, monkeypatch):
    repo, cwd = tmp_path / "repo", tmp_path / "cwd"
    repo.mkdir()
    cwd.mkdir()
    monkeypatch.setattr(safety_switch, "_REPO_ROOT", repo)
    assert safety_switch.env_files(cwd) == []
    (repo / ".env").write_text("F01_PROBE_A=repo\nF01_PROBE_B=repo\n", encoding="utf-8")
    (cwd / ".env").write_text("F01_PROBE_A=cwd\n", encoding="utf-8")
    assert safety_switch.env_files(cwd) == [cwd / ".env", repo / ".env"]
    assert safety_switch.env_files(repo) == [repo / ".env"], "the same file is not listed twice"

    for name in ("F01_PROBE_A", "F01_PROBE_B", "F01_PROBE_C"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("F01_PROBE_C", "real")
    (cwd / ".env").write_text("F01_PROBE_A=cwd\nF01_PROBE_C=dotenv\n", encoding="utf-8")
    assert safety_switch.load_env_files(cwd) == [cwd / ".env", repo / ".env"]
    assert os.environ["F01_PROBE_A"] == "cwd", "the working directory's file wins over the repo's"
    assert os.environ["F01_PROBE_B"] == "repo"
    assert os.environ["F01_PROBE_C"] == "real", "the real environment wins over any .env"


def _cli(cwd, *args):
    env = {k: v for k, v in os.environ.items() if k not in ("TANISHI_GUARD", "ANTHROPIC_API_KEY")}
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env["PYTHONPATH"] = root
    return subprocess.run([sys.executable, "-m", "tanishi.cli", *args], cwd=cwd, env=env, capture_output=True,
                          text=True, timeout=120, check=False)


def test_cli_warns_at_startup_when_a_dotenv_turns_the_guard_off(tmp_path):
    (tmp_path / ".env").write_text("TANISHI_GUARD=0\n", encoding="utf-8")
    out = _cli(tmp_path, "--check-deps")
    text = out.stdout + out.stderr
    assert "Warden guard is OFF" in text, text[-2000:]
    assert str(tmp_path / ".env") in text.replace("\n", ""), "the warning names the file that turned it off"


def test_cli_says_nothing_about_the_guard_when_it_is_on(tmp_path):
    out = _cli(tmp_path, "--check-deps")
    assert "Warden guard is OFF" not in out.stdout + out.stderr
