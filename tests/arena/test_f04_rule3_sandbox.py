"""F04 rule-3 strengthener for tanishi.sandbox: annotations resolve and the documented limits are the defaults."""
from __future__ import annotations

import inspect
import typing

from f04_rule3_helpers import resolve_all

import tanishi.sandbox
from tanishi.sandbox import backends, core


def test_every_annotation_in_the_sandbox_modules_resolves():
    assert tanishi.sandbox is not None
    assert resolve_all(backends) > 5 and resolve_all(core) > 5
    assert typing.get_type_hints(backends.pick_loopback_backend)["trusted"] == bool | None


def test_sandbox_defaults_are_the_documented_limits():
    p = inspect.signature(core.Sandbox.__init__).parameters
    assert p["max_processes"].default == 64 and p["max_disk_mb"].default == 128
    box = core.Sandbox()
    assert box.max_processes == 64 and box.max_disk_mb == 128
