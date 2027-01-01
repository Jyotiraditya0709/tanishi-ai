"""F10 on a machine without sandbox-exec (Linux CI): the turn refuses up front, it never publishes a verdict."""
import sys

import pytest

from tanishi.rehearsal import turn
from tanishi.sandbox import backends


def test_linux_has_no_loopback_backend_so_a_turn_could_only_score_zeros(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(backends.SandboxUnavailable):
        backends.pick_loopback_backend(trusted=True)


def test_run_turn_uses_the_sandbox_module_names():
    assert turn.SandboxUnavailable is backends.SandboxUnavailable
    assert turn.pick_loopback_backend is backends.pick_loopback_backend
