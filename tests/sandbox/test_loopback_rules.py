"""F04 strengthener tests for tanishi.sandbox: the loopback grant's rules and Docker's health check, without a run.

Each test calls the backends functions or the Sandbox constructor directly (no process is started), so they are fast
and name one documented rule each.
"""
from __future__ import annotations

import subprocess
import sys

import pytest

from tanishi.sandbox import Sandbox, SandboxUnavailable, backends

DARWIN = sys.platform == "darwin"
TAG = ("/tmp/a", "/tmp/b")


@pytest.mark.parametrize("ports,want", [((), ()), ([1], (1,)), ((65535, 2), (65535, 2)), (iter([8080]), (8080,))])
def test_loopback_ports_accepts_ports_from_1_to_65535(ports, want):
    assert backends.loopback_ports(ports) == want


@pytest.mark.parametrize("ports", [[0], [65536], [-1], [False], [1.0], [None], [7, 7]])
def test_loopback_ports_refuses_anything_else(ports):
    with pytest.raises(ValueError):
        backends.loopback_ports(ports)


@pytest.mark.parametrize("ports", ["80", b"80", {80: 1}])
def test_loopback_ports_must_be_a_list(ports):
    with pytest.raises(TypeError, match="list of port numbers"):
        backends.loopback_ports(ports)


def test_profile_grants_every_named_port_in_one_rule():
    profile = backends.darwin_profile("/tmp/s", [], False, TAG, loopback_ports=(4242, 11434))
    assert '(allow network-outbound (remote tcp "localhost:4242") (remote tcp "localhost:11434"))' in profile
    lines = profile.splitlines()
    grant = next(i for i, ln in enumerate(lines) if "localhost:4242" in ln)
    deny = next(i for i, ln in enumerate(lines) if ln.startswith("(deny file-read* file-write*"))
    assert grant < deny


def test_profile_with_full_network_has_no_loopback_rule():
    profile = backends.darwin_profile("/tmp/s", [], True, TAG, loopback_ports=(4242,))
    assert "localhost:4242" not in profile and "(remote ip)" in profile


def test_profile_without_ports_has_no_network():
    assert "network-outbound" not in backends.darwin_profile("/tmp/s", [], False, TAG, loopback_ports=())


@pytest.mark.skipif(not DARWIN, reason="sandbox-exec is macOS only")
@pytest.mark.parametrize("trusted", [True, None])
def test_loopback_backend_is_sandbox_exec_on_macos(trusted):
    assert backends.pick_loopback_backend(trusted) == "sandbox-exec"


def test_loopback_backend_refuses_model_written_code():
    with pytest.raises(SandboxUnavailable, match="trusted=True"):
        backends.pick_loopback_backend(False)


def test_loopback_backend_refuses_off_macos(monkeypatch):
    monkeypatch.setattr(backends.sys, "platform", "linux")
    with pytest.raises(SandboxUnavailable, match="sandbox-exec"):
        backends.pick_loopback_backend(True)


@pytest.mark.skipif(not DARWIN, reason="sandbox-exec is macOS only")
def test_a_sandbox_with_ports_uses_the_loopback_backend(monkeypatch):
    monkeypatch.setattr(backends, "pick_backend", lambda *a: pytest.fail("the general backend was asked"))
    sb = Sandbox(loopback_ports=[4242], trusted=True, prefer_docker=True)
    assert sb.loopback_ports == (4242,) and sb.backend == "sandbox-exec"


def test_a_sandbox_without_ports_uses_the_general_backend(monkeypatch):
    monkeypatch.setattr(backends, "pick_loopback_backend", lambda *a: pytest.fail("the loopback backend was asked"))
    monkeypatch.setattr(backends, "pick_backend", lambda prefer, network, trusted: "picked")
    sb = Sandbox(loopback_ports=(), trusted=True, prefer_docker=False)
    assert sb.loopback_ports == () and sb.backend == "picked"


def test_full_network_ignores_bad_ports(monkeypatch):
    monkeypatch.setattr(backends, "pick_backend", lambda prefer, network, trusted: "picked")
    sb = Sandbox(network=True, loopback_ports=[0, 0], trusted=True)
    assert sb.loopback_ports == () and sb.network is True


@pytest.fixture
def fake_docker(monkeypatch):
    def install(returncode, stdout):
        monkeypatch.setattr(backends.shutil, "which", lambda name: "/fake/docker" if name == "docker" else None)
        monkeypatch.setattr(backends, "_DOCKER_OK", {})
        monkeypatch.setattr(backends.subprocess, "run",
                            lambda argv, **kw: subprocess.CompletedProcess(argv, returncode, stdout, b""))

    return install


@pytest.mark.parametrize("returncode,stdout,want", [
    (0, b"27.1\n", True), (0, None, False), (0, b"  \n\t", False), (0, b"", False), (2, b"27.1\n", False),
])
def test_docker_needs_exit_0_and_a_server_version(fake_docker, returncode, stdout, want):
    fake_docker(returncode, stdout)
    assert backends.docker_available() is want
