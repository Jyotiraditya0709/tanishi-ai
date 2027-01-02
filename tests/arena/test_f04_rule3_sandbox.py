"""F04 rule-3 strengthener for tanishi.sandbox: annotations resolve and the documented limits are the defaults."""
from __future__ import annotations

import inspect
import typing

from f04_rule3_helpers import fresh, resolve_all

import tanishi.sandbox
from tanishi.sandbox import backends, core

# Collection-time guard (see test_f04_rule3_ollama.py): the documented defaults, checked when the file is collected.
_params = inspect.signature(core.Sandbox.__init__).parameters
assert _params["max_processes"].default == 64 and _params["max_disk_mb"].default == 128
typing.get_type_hints(backends.pick_loopback_backend)


def test_every_annotation_in_the_sandbox_modules_resolves():
    assert tanishi.sandbox is not None
    backends, core = fresh("tanishi.sandbox.backends"), fresh("tanishi.sandbox.core")
    assert resolve_all(backends) > 5 and resolve_all(core) > 5
    assert typing.get_type_hints(backends.pick_loopback_backend)["trusted"] == bool | None


def test_sandbox_defaults_are_the_documented_limits():
    core = fresh("tanishi.sandbox.core")
    p = inspect.signature(core.Sandbox.__init__).parameters
    assert p["max_processes"].default == 64 and p["max_disk_mb"].default == 128
    box = core.Sandbox()
    assert box.max_processes == 64 and box.max_disk_mb == 128


def test_a_sandbox_made_now_has_the_documented_limits_and_keeps_its_annotations():
    import pytest

    box = core.Sandbox()
    assert box.max_processes == 64 and box.max_disk_mb == 128
    assert typing.get_type_hints(core.Sandbox.__init__)["max_processes"] is int
    with pytest.raises(backends.SandboxUnavailable):
        backends.pick_loopback_backend(False)  # code a model wrote never gets the loopback grant
    assert typing.get_type_hints(backends.pick_loopback_backend)["trusted"] == bool | None
