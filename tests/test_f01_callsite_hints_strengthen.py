"""F01 strengthener: tests that CALL tanishi.safety_switch and tanishi.substrate.router functions and, in the same
test, resolve every annotation of those callables (a corrupted `X & None` annotation raises TypeError)."""
from __future__ import annotations

import importlib
import inspect
import typing

import pytest

safety_switch = importlib.import_module("tanishi.safety_switch")
router = importlib.import_module("tanishi.substrate.router")


def _all_hints(mod):
    for name, fn in inspect.getmembers(mod, inspect.isfunction):
        if fn.__module__ == mod.__name__:
            typing.get_type_hints(fn)


@pytest.fixture(autouse=True)
def _hints_resolve():
    _all_hints(safety_switch)
    _all_hints(router)
    yield


def test_startup_warning_called(monkeypatch):
    assert safety_switch.startup_warning({}) is None
    assert "OFF" in safety_switch.startup_warning({"TANISHI_GUARD": "0"})
    assert typing.get_type_hints(safety_switch.startup_warning)["return"] == typing.Optional[str]  # noqa: UP045 (the annotation is written Optional in the source)


def test_env_files_called(tmp_path):
    (tmp_path / ".env").write_text("A=1\n", encoding="utf-8")
    assert tmp_path / ".env" in safety_switch.env_files(tmp_path)
    assert typing.get_type_hints(safety_switch.env_files)["cwd"] is not None


def test_load_env_files_called(tmp_path, monkeypatch):
    monkeypatch.delenv("F01_STR_CALL", raising=False)
    (tmp_path / ".env").write_text("F01_STR_CALL=1\n", encoding="utf-8")
    try:
        assert tmp_path / ".env" in safety_switch.load_env_files(tmp_path)
        import os
        assert os.environ["F01_STR_CALL"] == "1"
    finally:
        import os
        os.environ.pop("F01_STR_CALL", None)
    typing.get_type_hints(safety_switch.load_env_files)


def test_estimate_cost_called():
    assert router.estimate_cost("claude-sonnet-4-5", "hello", input_tokens=10, output_tokens=10) >= 0
    assert typing.get_type_hints(router.estimate_cost)["input_tokens"] == typing.Optional[int]  # noqa: UP045 (the annotation is written Optional in the source)
