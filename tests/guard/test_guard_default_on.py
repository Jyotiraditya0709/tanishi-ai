"""F01 builder tests: the guard is on by default in ToolRegistry.execute(), through the real guard client.

A fake Warden listens on a temp Unix socket (never the live one) and answers from a small policy; the guard client is
pointed at it. Nothing here forces registry._GUARD_ON: the default (None, follow TANISHI_GUARD) is what is tested.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import tempfile
import threading

import pytest

from tanishi.guard import client
from tanishi.tools import registry
from tanishi.tools.registry import ToolDefinition, ToolRegistry


class FakeWarden:
    """A Unix-socket Warden: one JSON line in, one JSON line out. Records every request."""

    def __init__(self, path: str, policy: dict[str, str]):
        self.path, self.policy, self.requests = path, policy, []
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(path)
        self._srv.listen(8)
        self._srv.settimeout(0.2)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except (TimeoutError, OSError):
                continue
            with conn:
                buf = b""
                while b"\n" not in buf:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                req = json.loads(buf.decode())
                self.requests.append(req)
                decision = self.policy.get(req["tool"], "deny")
                conn.sendall((json.dumps({"decision": decision, "reason": f"fake policy: {decision}"}) + "\n").encode())

    def close(self):
        self._stop.set()
        self._thread.join(2)
        self._srv.close()


@pytest.fixture
def sock_dir():
    d = tempfile.mkdtemp(prefix="f01g")  # short: macOS caps a Unix socket path near 104 bytes
    yield d
    for name in os.listdir(d):
        os.unlink(os.path.join(d, name))
    os.rmdir(d)


@pytest.fixture
def warden(sock_dir, monkeypatch):
    w = FakeWarden(os.path.join(sock_dir, "w.sock"), {"probe_read": "allow", "probe_ask": "ask"})
    monkeypatch.setattr(client, "SOCKET_PATH", w.path)
    monkeypatch.setattr(registry, "_GUARD_ON", None)  # the default: follow the environment
    yield w
    w.close()


def _registry(ran: list) -> ToolRegistry:
    reg = ToolRegistry()
    for name in ("probe_read", "probe_write", "probe_ask"):
        reg.register(ToolDefinition(name=name, description="test tool", input_schema={},
                                    handler=lambda _n=name, **kw: ran.append(_n) or "done"))
    reg.set_approval_callback(lambda *a, **k: True)
    return reg


def test_unset_means_the_warden_is_asked_and_a_deny_does_not_run(warden, monkeypatch):
    monkeypatch.delenv("TANISHI_GUARD", raising=False)
    ran: list = []
    reg = _registry(ran)
    denied = asyncio.run(reg.execute("probe_write", {"path": "x"}))
    allowed = asyncio.run(reg.execute("probe_read", {}))
    assert denied.success is False and "Warden denied probe_write" in denied.error
    assert allowed.success is True
    assert ran == ["probe_read"]
    assert [r["tool"] for r in warden.requests] == ["probe_write", "probe_read"]
    assert warden.requests[0]["args"] == {"path": "x"}


@pytest.mark.parametrize("value", ["", "1", "flase"])
def test_empty_or_unreadable_values_keep_it_on(warden, monkeypatch, value):
    monkeypatch.setenv("TANISHI_GUARD", value)
    ran: list = []
    assert asyncio.run(_registry(ran).execute("probe_write", {})).success is False
    assert ran == [] and len(warden.requests) == 1


def test_an_ask_needs_approval_even_for_a_plain_tool(warden, monkeypatch):
    monkeypatch.delenv("TANISHI_GUARD", raising=False)
    ran: list = []
    reg = _registry(ran)
    reg.set_approval_callback(lambda *a, **k: False)
    assert asyncio.run(reg.execute("probe_ask", {})).success is False
    assert ran == []


@pytest.mark.parametrize("value", ["0", "false", "off", "no"])
def test_explicit_off_means_no_warden_request_at_all(warden, monkeypatch, value):
    monkeypatch.setenv("TANISHI_GUARD", value)
    ran: list = []
    assert asyncio.run(_registry(ran).execute("probe_write", {})).success is True
    assert ran == ["probe_write"]
    assert warden.requests == []


def test_no_warden_listening_means_nothing_runs(sock_dir, monkeypatch):
    monkeypatch.setattr(client, "SOCKET_PATH", os.path.join(sock_dir, "nobody.sock"))
    monkeypatch.setattr(registry, "_GUARD_ON", None)
    monkeypatch.delenv("TANISHI_GUARD", raising=False)
    ran: list = []
    reg = _registry(ran)
    for name in ("probe_read", "probe_write"):
        result = asyncio.run(reg.execute(name, {}))
        assert result.success is False and "failing closed" in result.error
    assert ran == []


def test_the_setting_applies_without_a_restart(warden, monkeypatch):
    """A .env loaded after the registry was imported (CLI, Telegram bridge) must still take effect."""
    ran: list = []
    reg = _registry(ran)
    monkeypatch.delenv("TANISHI_GUARD", raising=False)
    assert asyncio.run(reg.execute("probe_write", {})).success is False
    monkeypatch.setenv("TANISHI_GUARD", "0")
    assert asyncio.run(reg.execute("probe_write", {})).success is True
    assert ran == ["probe_write"] and len(warden.requests) == 1
