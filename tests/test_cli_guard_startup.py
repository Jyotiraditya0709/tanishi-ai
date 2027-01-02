"""tanishi.cli (F01): the startup warning names who turned the guard off, `.env` loading at import only under
`python -m tanishi.cli`, and auto-learn only after a substantial turn that did not fail.

In process and fast: `main()` is stopped right after its startup warning (argparse is replaced by a stand-in that
raises), the console is a recording one, and the brain and memory are fakes. No Warden, network or real home.
"""
from __future__ import annotations

import asyncio
import importlib.util
import io
import os
from pathlib import Path

import pytest
from rich.console import Console

from tanishi import cli, safety_switch
from tanishi.core.brain import BrainResponse


class _Stop(Exception):
    pass


def _stop(*args, **kwargs):
    raise _Stop


@pytest.fixture
def startup(monkeypatch):
    """Run cli.main() up to its argument parser; return (printed text, load_env_files calls)."""
    out = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=out, width=400, color_system=None, highlight=False))
    monkeypatch.setattr(cli.argparse, "ArgumentParser", _stop)
    monkeypatch.setattr(cli.sys, "argv", ["tanishi"])
    monkeypatch.setattr(safety_switch, "_forced_off", None)
    monkeypatch.delenv(safety_switch.ENV_VAR, raising=False)
    calls: list = []

    def run(*, loaded, before, files_set_off=False, files=()):
        monkeypatch.setattr(cli, "_ENV_FILES_LOADED", list(loaded))
        monkeypatch.setattr(cli, "_GUARD_SET_BEFORE_ENV_FILES", before)

        def load_env_files(cwd=None):
            calls.append(cwd)
            if files_set_off:
                os.environ[safety_switch.ENV_VAR] = "0"
            return list(files)

        monkeypatch.setattr(safety_switch, "load_env_files", load_env_files)
        with pytest.raises(_Stop):
            cli.main()
        return out.getvalue(), calls

    yield run
    os.environ.pop(safety_switch.ENV_VAR, None)


def test_off_in_the_real_environment_is_said_to_come_from_the_environment(startup, monkeypatch):
    monkeypatch.setenv(safety_switch.ENV_VAR, "0")
    text, calls = startup(loaded=[], before=True, files=[Path("/nowhere/.env")])
    assert "Warden guard is OFF" in text
    assert "Set by: the environment" in text and "/nowhere/.env" not in text
    assert calls == [None], "main() loads the .env files when the import did not"


def test_off_from_a_dotenv_loaded_by_main_names_that_file(startup):
    text, calls = startup(loaded=[], before=False, files_set_off=True, files=[Path("/w/.env"), Path("/r/.env")])
    assert "Warden guard is OFF" in text
    assert "Set by: /w/.env / /r/.env" in text
    assert calls == [None]


def test_files_loaded_at_import_are_not_loaded_again_and_are_named(startup, monkeypatch):
    monkeypatch.setenv(safety_switch.ENV_VAR, "off")  # what the import-time load put there
    text, calls = startup(loaded=[Path("/a/.env"), Path("/b/.env")], before=False, files=[Path("/other/.env")])
    assert calls == [], "the files the import loaded are used, not loaded a second time"
    assert "Set by: /a/.env / /b/.env" in text and "the environment" not in text.split("Set by:")[1]


def test_set_before_the_import_time_load_is_the_environment(startup, monkeypatch):
    monkeypatch.setenv(safety_switch.ENV_VAR, "0")
    text, calls = startup(loaded=[Path("/a/.env")], before=True)
    assert calls == []
    assert "Set by: the environment" in text and "/a/.env" not in text


def test_off_with_no_file_and_not_from_the_environment_still_names_a_source(startup):
    safety_switch._forced_off = "probe"
    text, _ = startup(loaded=[], before=False, files=[])
    assert "Warden guard is OFF" in text
    assert "Set by: the environment" in text


def test_guard_on_prints_no_warning(startup):
    text, calls = startup(loaded=[], before=False, files=[])
    assert text == ""
    assert calls == [None]


def test_importing_the_cli_outside_dash_m_loads_no_env_file(tmp_path, monkeypatch, startup):
    """Only `python -m tanishi.cli` loads `.env` at import; importing the module from elsewhere loads nothing (and
    main() then loads the files itself)."""
    (tmp_path / "repo").mkdir()
    monkeypatch.setattr(safety_switch, "_REPO_ROOT", tmp_path / "repo")
    (tmp_path / ".env").write_text("F01_CLI_IMPORT_PROBE=loaded\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    os.environ.pop("F01_CLI_IMPORT_PROBE", None)
    spec = importlib.util.spec_from_file_location("tanishi_cli_import_probe", cli.__file__)
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
        assert mod._ENV_FILES_LOADED == []
        assert "F01_CLI_IMPORT_PROBE" not in os.environ
        text, calls = startup(loaded=mod._ENV_FILES_LOADED, before=False)
        assert calls == [None] and text == ""
    finally:
        os.environ.pop("F01_CLI_IMPORT_PROBE", None)


# ---------------------------------------------------------------- auto-learn after a turn


class _Memory:
    def log_message(self, *args, **kwargs):
        pass


class _Brain:
    local_model_reply = None
    claude_client = object()

    def __init__(self, response):
        self.response = response

    async def think(self, **kwargs):
        return self.response


@pytest.fixture
def turn(monkeypatch):
    learned: list = []

    class AutoMemory:
        def __init__(self, memory, client=None, local_chat=None):
            pass

        async def extract_and_store(self, user_input, content):
            learned.append((user_input, content))
            return []

    from tanishi.memory import auto_learn

    monkeypatch.setattr(auto_learn, "AutoMemory", AutoMemory)
    monkeypatch.setattr(cli, "chat_extra_context", lambda memory, registry: "")
    monkeypatch.setattr(cli, "console", Console(file=io.StringIO(), width=200, color_system=None))

    def run(user_input, content, error=""):
        c = object.__new__(cli.TanishiCLI)
        c.memory, c.session_id, c.tool_registry = _Memory(), "s", None
        c.brain = _Brain(BrainResponse(content=content, model_used="claude (x)", error=error))
        asyncio.run(c.chat(user_input))
        return list(learned)

    return run


def test_a_substantial_turn_is_learned_from(turn):
    assert turn("u" * 51, "r" * 101) == [("u" * 51, "r" * 101)]


@pytest.mark.parametrize("n_in, n_out", [(50, 101), (51, 100), (50, 100)])
def test_a_short_turn_is_not_learned_from(turn, n_in, n_out):
    assert turn("u" * n_in, "r" * n_out) == []


def test_a_failed_turn_is_never_learned_from(turn):
    assert turn("u" * 200, "r" * 300, error="Paid model call not allowed: cap") == []
