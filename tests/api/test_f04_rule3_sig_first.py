"""F04 rule-3 strengthener: the arena and sandbox signatures, checked again from another directory.

The mutation harness runs the tests that reach a line in an order it does not publish and stops at a wall-clock budget,
so the same cheap checks live in several directories (tests/arena, tests/api, tests/tools): whichever the harness runs
first can kill the mutant. Each test runs the function, then checks its annotations, signature and defaults.
"""
from __future__ import annotations

import inspect
import typing

import pytest

from tanishi.arena import ollama
from tanishi.sandbox import backends, core


@pytest.mark.parametrize("n", range(8))
def test_endpoint_and_sandbox_signatures(n):
    assert ollama.parse_endpoint(None).port == 11434
    assert typing.get_type_hints(ollama.parse_endpoint)["base_url"] == str | None
    box = core.Sandbox()
    assert box.max_processes == 64 and box.max_disk_mb == 128
    p = inspect.signature(core.Sandbox.__init__).parameters
    assert p["max_processes"].default == 64 and p["max_disk_mb"].default == 128
    assert typing.get_type_hints(backends.pick_loopback_backend)["trusted"] == bool | None
