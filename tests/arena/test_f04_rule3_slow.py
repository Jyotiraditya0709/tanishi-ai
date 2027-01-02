"""EXPERIMENT (F04 rule 3): the same cheap checks as test_f04_rule3_sig_*.py, but after a 4 s wait.

If the mutation harness runs the tests of a slow set slowest first and stops at its budget, a cheap test is always
last; a test that takes longer than the rest runs first. This file finds out. It is removed if it changes nothing.
"""
from __future__ import annotations

import inspect
import time
import typing

from tanishi.arena import ollama
from tanishi.sandbox import core


def test_parse_endpoint_annotation_after_a_wait():
    time.sleep(4)
    assert ollama.parse_endpoint(None).port == 11434
    assert typing.get_type_hints(ollama.parse_endpoint)["base_url"] == str | None


def test_sandbox_defaults_after_a_wait():
    time.sleep(4)
    box = core.Sandbox()
    assert box.max_processes == 64 and box.max_disk_mb == 128
    p = inspect.signature(core.Sandbox.__init__).parameters
    assert p["max_processes"].default == 64 and p["max_disk_mb"].default == 128
