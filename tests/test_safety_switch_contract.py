"""tanishi.safety_switch (F01): the documented edges of the guard's on/off switch and of the `.env` files the entry
points load. Every test sets the switch it needs and resets `_forced_off`, so nothing leaks into other tests."""
from __future__ import annotations

import collections.abc
import io
import os
import typing
from pathlib import Path

import pytest

import tanishi
from tanishi import safety_switch


@pytest.fixture(autouse=True)
def _clean_switch(monkeypatch):
    monkeypatch.setattr(safety_switch, "_forced_off", None)
    monkeypatch.delenv(safety_switch.ENV_VAR, raising=False)


class _Stream(io.StringIO):
    def __init__(self):
        super().__init__()
        self.flushed = 0

    def flush(self):
        self.flushed += 1
        super().flush()


def test_the_switch_and_its_annotations():
    """Runs the switch (so it sorts among its callers) and checks the module's annotations evaluate."""
    assert safety_switch.guard_enabled() is True
    assert typing.get_type_hints(safety_switch.guard_enabled)["return"] is bool
    assert typing.get_type_hints(safety_switch)["_forced_off"] == str | None


def _call(name, tmp_path):
    fn = getattr(safety_switch, name)
    if name == "force_off":
        return fn("annotation probe")
    if name in ("env_files", "load_env_files", "load_env_files_and_warn"):
        return fn(tmp_path)
    if name == "warn_if_off":
        return fn(io.StringIO())
    return fn()


@pytest.mark.parametrize("name, hints", [
    ("guard_enabled", {"environ": collections.abc.Mapping[str, str] | None, "return": bool}),
    ("startup_warning", {"environ": collections.abc.Mapping[str, str] | None,
                         "return": str | None}),
    ("env_files", {"cwd": Path | None, "return": list[Path]}),
    ("load_env_files", {"cwd": Path | None, "return": list[Path]}),
    ("load_env_files_and_warn", {"cwd": Path | None, "return": list[Path]}),
    ("warn_if_off", {"stream": typing.TextIO | None, "return": str | None}),
    ("force_off", {"reason": str, "return": type(None)}),
])
def test_each_function_runs_and_its_annotations_evaluate(name, hints, tmp_path, monkeypatch):
    """Annotations are strings here (`from __future__ import annotations`); tools that read them
    (typing.get_type_hints, inspect.signature(eval_str=True)) need them to evaluate to the documented types."""
    monkeypatch.setattr(safety_switch, "_REPO_ROOT", tmp_path)
    _call(name, tmp_path)
    assert typing.get_type_hints(getattr(safety_switch, name)) == hints


def test_unset_is_on_and_an_empty_mapping_is_on():
    assert safety_switch.guard_enabled() is True
    assert safety_switch.guard_enabled({}) is True
    assert safety_switch.startup_warning() is None


def test_the_process_environment_is_read_at_each_call(monkeypatch):
    monkeypatch.setenv(safety_switch.ENV_VAR, "off")
    assert safety_switch.guard_enabled() is False
    monkeypatch.setenv(safety_switch.ENV_VAR, "on")
    assert safety_switch.guard_enabled() is True


def test_an_explicit_mapping_wins_over_the_process_environment(monkeypatch):
    monkeypatch.setenv(safety_switch.ENV_VAR, "0")
    assert safety_switch.guard_enabled({}) is True
    assert safety_switch.guard_enabled({safety_switch.ENV_VAR: "1"}) is True
    monkeypatch.setenv(safety_switch.ENV_VAR, "1")
    assert safety_switch.guard_enabled({safety_switch.ENV_VAR: "no"}) is False


def test_force_off_applies_to_the_process_only_not_to_a_mapping():
    safety_switch.force_off("  parent runs off  ")
    assert safety_switch._forced_off == "parent runs off"
    assert safety_switch.guard_enabled() is False
    assert safety_switch.guard_enabled({}) is True
    assert safety_switch.startup_warning({}) is None
    warning = safety_switch.startup_warning()
    assert warning is not None and "(forced off: parent runs off)" in warning
    named = safety_switch.startup_warning({safety_switch.ENV_VAR: "off"})
    assert "(TANISHI_GUARD='off')" in named and "forced off" not in named


def test_the_warning_names_the_value_that_turned_it_off(monkeypatch):
    monkeypatch.setenv(safety_switch.ENV_VAR, "  OFF ")
    warning = safety_switch.startup_warning()
    assert warning.startswith("WARNING: the Warden guard is OFF (TANISHI_GUARD='OFF').")
    assert "forced off" not in warning
    assert safety_switch.startup_warning({safety_switch.ENV_VAR: "false"}).startswith(
        "WARNING: the Warden guard is OFF (TANISHI_GUARD='false').")


def test_warn_if_off_prints_to_the_stream_flushed_and_returns_it(monkeypatch, capsys):
    monkeypatch.setenv(safety_switch.ENV_VAR, "0")
    stream = _Stream()
    printed = safety_switch.warn_if_off(stream)
    assert printed == safety_switch.startup_warning()
    assert stream.getvalue() == printed + "\n" and stream.flushed >= 1
    assert capsys.readouterr().err == ""
    assert safety_switch.warn_if_off() == printed
    assert capsys.readouterr().err == printed + "\n"


def test_warn_if_off_is_silent_when_on(capsys):
    stream = _Stream()
    assert safety_switch.warn_if_off(stream) is None and stream.getvalue() == ""
    assert safety_switch.warn_if_off() is None and capsys.readouterr().err == ""


def test_env_files_default_to_the_working_directory(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(safety_switch, "_REPO_ROOT", repo)
    (tmp_path / ".env").write_text("X=1\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert safety_switch.env_files() == [Path.cwd() / ".env"]
    assert safety_switch.env_files(repo) == []


def test_a_folder_named_dot_env_is_not_an_env_file(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / ".env").mkdir(parents=True)
    monkeypatch.setattr(safety_switch, "_REPO_ROOT", repo)
    assert safety_switch.env_files(tmp_path) == []


def test_the_repo_env_file_sits_next_to_the_tanishi_package(tmp_path, monkeypatch):
    repo_env = Path(tanishi.__file__).resolve().parent.parent / ".env"
    real_is_file = Path.is_file
    monkeypatch.setattr(Path, "is_file", lambda self: True if self == repo_env else real_is_file(self))
    assert safety_switch.env_files(tmp_path) == [repo_env]


def test_an_unresolvable_working_directory_still_finds_the_repo_file(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".env").write_text("X=1\n", encoding="utf-8")
    monkeypatch.setattr(safety_switch, "_REPO_ROOT", repo)
    real_resolve = Path.resolve
    bad = tmp_path / "bad"

    def resolve(self, strict=False):
        if self == bad / ".env":
            raise OSError("cannot resolve")
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve)
    assert safety_switch.env_files(bad) == [repo / ".env"]


def test_load_env_files_never_overrides_the_real_environment(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(safety_switch, "_REPO_ROOT", repo)
    (tmp_path / ".env").write_text("F01_SW_PROBE=dotenv\nF01_SW_NEW=dotenv\n", encoding="utf-8")
    monkeypatch.setenv("F01_SW_PROBE", "real")
    monkeypatch.setenv("F01_SW_NEW", "placeholder")
    monkeypatch.delenv("F01_SW_NEW")
    assert safety_switch.load_env_files(tmp_path) == [tmp_path / ".env"]
    assert os.environ["F01_SW_PROBE"] == "real"
    assert os.environ["F01_SW_NEW"] == "dotenv"


def test_load_env_files_and_warn_loads_then_warns(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(safety_switch, "_REPO_ROOT", repo)
    (tmp_path / ".env").write_text("TANISHI_GUARD=no\n", encoding="utf-8")
    monkeypatch.setenv(safety_switch.ENV_VAR, "x")
    monkeypatch.delenv(safety_switch.ENV_VAR)
    assert safety_switch.load_env_files_and_warn(tmp_path) == [tmp_path / ".env"]
    assert "Warden guard is OFF (TANISHI_GUARD='no')" in capsys.readouterr().err
