"""Edges of tanishi.safety_switch that the F01 tests leave open (F09).

The suite's conftest sets TANISHI_GUARD=0; each test here sets the switch it needs with monkeypatch and resets
`_forced_off`, so nothing leaks into other tests.
"""
from __future__ import annotations

import io
import os
import shutil
import tempfile
import typing
from pathlib import Path

import pytest

import tanishi
from tanishi import safety_switch


class _Stream(io.StringIO):
    def __init__(self):
        super().__init__()
        self.flushes = 0

    def flush(self):
        self.flushes += 1
        super().flush()


@pytest.fixture
def guard_off(monkeypatch):
    monkeypatch.setattr(safety_switch, "_forced_off", None)
    monkeypatch.setenv("TANISHI_GUARD", "off")


@pytest.fixture
def guard_on(monkeypatch):
    monkeypatch.setattr(safety_switch, "_forced_off", None)
    monkeypatch.delenv("TANISHI_GUARD", raising=False)


def test_warn_if_off_writes_the_warning_to_the_given_stream_and_flushes_it(guard_off, capsys):
    stream = _Stream()
    printed = safety_switch.warn_if_off(stream)
    assert printed is not None and "Warden guard is OFF" in printed
    assert stream.getvalue() == printed + "\n"
    assert stream.flushes >= 1, "the warning must be flushed at once, before anything else is printed"
    assert capsys.readouterr().err == ""


def test_warn_if_off_writes_to_stderr_by_default(guard_off, capsys):
    printed = safety_switch.warn_if_off()
    assert printed is not None
    captured = capsys.readouterr()
    assert captured.err == printed + "\n" and captured.out == ""


def test_warn_if_off_says_nothing_when_the_guard_is_on(guard_on, capsys):
    stream = _Stream()
    assert safety_switch.warn_if_off(stream) is None
    assert safety_switch.warn_if_off() is None
    assert stream.getvalue() == ""
    assert capsys.readouterr().err == ""


def test_an_explicit_environment_is_named_in_the_warning_even_when_the_process_is_forced_off(monkeypatch):
    monkeypatch.setattr(safety_switch, "_forced_off", "arena attempt")
    warning = safety_switch.startup_warning({"TANISHI_GUARD": "off"})
    assert warning is not None
    assert "TANISHI_GUARD='off'" in warning and "forced off" not in warning
    assert "forced off: arena attempt" in safety_switch.startup_warning()


def test_the_repo_env_file_is_the_one_next_to_the_tanishi_package(monkeypatch, tmp_path):
    repo_env = Path(tanishi.__file__).resolve().parent.parent / ".env"
    real_is_file = Path.is_file

    def is_file(self):
        return True if self == repo_env else real_is_file(self)

    monkeypatch.setattr(Path, "is_file", is_file)
    assert safety_switch.env_files(tmp_path) == [repo_env]


def test_a_working_directory_that_cannot_be_resolved_is_skipped(monkeypatch):
    """A relative cwd whose base was deleted cannot be resolved (OSError): the repo's file is still found."""
    root = Path(tempfile.mkdtemp(prefix="f09s"))
    repo = root / "repo"
    repo.mkdir()
    (repo / ".env").write_text("F09_PROBE=1\n", encoding="utf-8")
    gone = root / "gone"
    gone.mkdir()
    monkeypatch.setattr(safety_switch, "_REPO_ROOT", repo)
    here = os.getcwd()
    try:
        os.chdir(gone)
        gone.rmdir()
        try:
            found = safety_switch.env_files(Path("relative"))
        except OSError as e:  # the mutant that stops catching it
            found = e
    finally:
        os.chdir(here)
        shutil.rmtree(root, ignore_errors=True)
    assert found == [repo / ".env"]


@pytest.mark.parametrize("name", ["guard_enabled", "startup_warning", "env_files", "load_env_files",
                                  "warn_if_off", "load_env_files_and_warn", "force_off"])
def test_the_public_functions_annotations_resolve(name):
    """The annotations are strings (`from __future__ import annotations`); they must still evaluate, for any tool
    that reads them (typing.get_type_hints, inspect.signature(eval_str=True))."""
    hints = typing.get_type_hints(getattr(safety_switch, name))
    assert "return" in hints


def test_guard_enabled_runs_and_its_annotations_resolve():
    """The switch everything calls: its annotations resolve too (kept apart so it runs early among its callers)."""
    assert safety_switch.guard_enabled({}) is True
    assert typing.get_type_hints(safety_switch.guard_enabled)["return"] is bool
