"""F01 strengthener: the type annotations in the F01 files are real and evaluate.

These modules use `from __future__ import annotations`, so an annotation is a string until something resolves it.
Covers tanishi.safety_switch and tanishi.substrate.router. Resolving each one (and checking the result) means a corrupted annotation such as `Path & None` raises here."""
# ruff: noqa: UP045  (the annotations are written Optional[...] in the source they check)
from __future__ import annotations

import importlib
import typing
from collections.abc import Mapping
from pathlib import Path

safety_switch = importlib.import_module("tanishi.safety_switch")
router = importlib.import_module("tanishi.substrate.router")


def _hints(fn):
    return typing.get_type_hints(fn)


def test_startup_warning_annotations_resolve():
    hints = _hints(safety_switch.startup_warning)
    assert hints["environ"] == typing.Optional[Mapping[str, str]]
    assert hints["return"] == typing.Optional[str]


def test_env_files_annotations_resolve():
    hints = _hints(safety_switch.env_files)
    assert hints["cwd"] == typing.Optional[Path]
    assert hints["return"] == list[Path]


def test_load_env_files_annotations_resolve():
    hints = _hints(safety_switch.load_env_files)
    assert hints["cwd"] == typing.Optional[Path]
    assert hints["return"] == list[Path]


def test_estimate_cost_annotations_resolve():
    hints = _hints(router.estimate_cost)
    assert hints["input_tokens"] == typing.Optional[int]
    assert hints["output_tokens"] is int
    assert hints["return"] is float
