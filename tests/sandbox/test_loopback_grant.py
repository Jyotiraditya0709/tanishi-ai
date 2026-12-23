"""F04 builder tests: the sandbox's loopback grant (TCP to named ports on 127.0.0.1, nothing else)."""
import json
import socket
import sys
import textwrap

import pytest

from tanishi.sandbox import Sandbox, SandboxUnavailable, backends

DARWIN = sys.platform == "darwin"

_PROBE = """
import json, socket, sys
out = {}
for name, host, port in json.loads(sys.argv[1]):
    try:
        socket.create_connection((host, port), timeout=3).close()
        out[name] = "connected"
    except OSError as e:
        out[name] = type(e).__name__
print(json.dumps(out))
"""


def _listener():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(8)
    return s


@pytest.mark.skipif(not DARWIN, reason="only sandbox-exec can limit a connection by host")
def test_only_the_granted_loopback_port_is_reachable():
    granted, other = _listener(), _listener()
    try:
        targets = [["granted", "127.0.0.1", granted.getsockname()[1]], ["other", "127.0.0.1", other.getsockname()[1]],
                   ["outside", "192.0.2.1", 80]]
        with Sandbox(loopback_ports=(granted.getsockname()[1],), trusted=True, prefer_docker=False,
                     wall_seconds=20, cpu_seconds=10) as sb:
            res = sb.run([sys.executable, "-I", "-c", textwrap.dedent(_PROBE), json.dumps(targets)])
    finally:
        granted.close()
        other.close()
    got = json.loads(res.stdout.strip().splitlines()[-1])
    assert got["granted"] == "connected", res
    assert got["other"] == "PermissionError", res
    assert got["outside"] == "PermissionError", res


@pytest.mark.skipif(not DARWIN, reason="checks the macOS profile text")
def test_profile_names_loopback_ports_only_when_asked():
    tag = ("/tmp/a", "/tmp/b")
    assert "network-outbound" not in backends.darwin_profile("/tmp/s", [], False, tag)
    granted = backends.darwin_profile("/tmp/s", [], False, tag, loopback_ports=(4242,))
    assert '(allow network-outbound (remote tcp "localhost:4242"))' in granted
    assert "(remote ip)" not in granted and "network-bind" not in granted and "mDNSResponder" not in granted


def test_loopback_grant_is_refused_where_it_cannot_be_confined(monkeypatch):
    monkeypatch.setattr(backends, "SANDBOX_EXEC", "/nonexistent/sandbox-exec")  # as on Linux: no sandbox-exec
    with pytest.raises(SandboxUnavailable):
        Sandbox(loopback_ports=(4242,), trusted=True, prefer_docker=False)


def test_code_a_model_wrote_never_gets_the_grant():
    with pytest.raises(SandboxUnavailable):
        Sandbox(loopback_ports=(4242,), trusted=False)


@pytest.mark.parametrize("ports", [(0,), (70000,), (True,), ("80",), (80, 80)])
def test_loopback_ports_are_checked(ports):
    with pytest.raises(ValueError):
        Sandbox(loopback_ports=ports, trusted=True, prefer_docker=False)


def test_loopback_ports_must_be_a_list():
    with pytest.raises(TypeError):
        Sandbox(loopback_ports="80", trusted=True, prefer_docker=False)


def test_a_full_network_grant_makes_loopback_ports_moot():
    try:
        sb = Sandbox(network=True, loopback_ports=(4242,), trusted=True, prefer_docker=False)
    except SandboxUnavailable:
        pytest.skip("no sandbox backend with network on this machine")
    assert sb.loopback_ports == ()
