"""tanishi.proactive.proactive_speak (F01): at import the daemon loads the working directory's `.env` (then the
repo's), says which files it loaded, and warns loudly when that turns the Warden guard off.

The module's source is executed in process under a probe name, with the working directory a temp folder and the
repo root pointed at an empty temp folder, so no real `.env` is read."""
from __future__ import annotations

import importlib.util
import os

import pytest

from tanishi import safety_switch
from tanishi.proactive import proactive_speak

PROBE = "F01_PROACTIVE_PROBE"


@pytest.fixture
def fresh_import(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(safety_switch, "_REPO_ROOT", repo)
    monkeypatch.setattr(safety_switch, "_forced_off", None)
    monkeypatch.chdir(work)
    monkeypatch.setenv(PROBE, "placeholder")
    monkeypatch.delenv(PROBE)
    monkeypatch.delenv(safety_switch.ENV_VAR, raising=False)

    def run(dotenv_text):
        (work / ".env").write_text(dotenv_text, encoding="utf-8")
        spec = importlib.util.spec_from_file_location("tanishi_proactive_speak_probe", proactive_speak.__file__)
        spec.loader.exec_module(importlib.util.module_from_spec(spec))
        return work / ".env"

    yield run
    os.environ.pop(PROBE, None)


def test_import_loads_the_working_directory_dotenv_and_says_so(fresh_import, capsys):
    path = fresh_import(f"{PROBE}=loaded\n")
    out = capsys.readouterr()
    assert os.environ.get(PROBE) == "loaded"
    assert f"[proactive_speak] loaded .env from {path}" in out.out
    assert "Warden guard is OFF" not in out.err


def test_import_warns_when_the_dotenv_turns_the_guard_off(fresh_import, capsys):
    fresh_import("TANISHI_GUARD=0\n")
    out = capsys.readouterr()
    assert "Warden guard is OFF (TANISHI_GUARD='0')" in out.err
