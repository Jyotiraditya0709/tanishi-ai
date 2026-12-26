"""The guard client's wire behaviour, against a stand-in Warden on a temp Unix socket (F09).

tanishi.guard.client is protected: these tests only drive it. They point the client at a private socket
(`client.SOCKET_PATH`, read at each call) and never reach the live Warden. Each stand-in serves one connection
from a daemon thread and goes away with its temp folder.
"""
from __future__ import annotations

import dataclasses
import json
import os
import shutil
import socket
import tempfile
import threading
import time
import typing

import pytest

from tanishi.guard import client

MAX = 64 * 1024  # the documented cap on a Warden reply


def _short_tmpdir() -> str:
    base = tempfile.gettempdir()
    # A Unix socket path must stay under about 100 bytes (macOS: 104).
    return tempfile.mkdtemp(prefix="f09w", dir=base if len(base) < 60 else "/tmp")


class _Warden:
    """One-connection stand-in Warden. `serve(conn)` runs after the request line has been read."""

    def __init__(self, serve):
        self._serve = serve
        self._dir = _short_tmpdir()
        self.path = os.path.join(self._dir, "w.sock")
        self.requests: list[bytes] = []
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(self.path)
        self._srv.listen(1)
        self._srv.settimeout(10)
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        try:
            conn, _ = self._srv.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(10)
            buf = b""
            try:
                while b"\n" not in buf:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                self.requests.append(buf)
                self._serve(conn)
            except OSError:
                pass

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._srv.close()
        self._thread.join(timeout=5)
        shutil.rmtree(self._dir, ignore_errors=True)


def _reply(payload: bytes):
    def serve(conn):
        conn.sendall(payload)
    return serve


def _wait_for_close(conn, seconds: float) -> bool:
    """True if the client closed its end within `seconds` (it stopped reading); False on timeout."""
    conn.settimeout(seconds)
    try:
        return conn.recv(1) == b""
    except TimeoutError:
        return False
    finally:
        conn.settimeout(10)


def _line_of(length: int, decision: str = "allow") -> bytes:
    """A valid one-line Warden answer of exactly `length` bytes, the newline included."""
    base = json.dumps({"decision": decision, "reason": "", "tier": 0})
    pad = length - len(base) - 1
    assert pad >= 0
    line = json.dumps({"decision": decision, "reason": "r" * pad, "tier": 0}) + "\n"
    assert len(line) == length
    return line.encode("utf-8")


@pytest.fixture
def warden(monkeypatch):
    """Start a stand-in Warden with a serve function and point the client at it."""
    started: list[_Warden] = []

    def start(serve):
        w = _Warden(serve).__enter__()
        started.append(w)
        monkeypatch.setattr(client, "SOCKET_PATH", w.path)
        return w

    yield start
    for w in started:
        w.__exit__(None, None, None)


# ---------- Decision ----------

def test_needs_approval_is_true_only_for_ask():
    assert client.Decision("ask", "r").needs_approval is True
    assert client.Decision("allow", "r").needs_approval is False
    assert client.Decision("deny", "r").needs_approval is False


def test_a_decision_defaults_to_tier_0():
    assert client.Decision("allow", "r").tier == 0


def test_a_decision_cannot_be_changed_after_the_warden_gave_it():
    d = client.Decision("deny", "policy")
    with pytest.raises(dataclasses.FrozenInstanceError):
        d.decision = "allow"  # type: ignore[misc]
    assert d.decision == "deny"


# ---------- answers passed through ----------

def test_an_answer_without_a_tier_is_tier_0(warden):
    warden(_reply(b'{"decision": "allow", "reason": "fine"}\n'))
    d = client.check("probe", {})
    assert (d.decision, d.reason, d.tier) == ("allow", "fine", 0)


def test_a_failure_deny_is_tier_0(monkeypatch):
    monkeypatch.setattr(client, "SOCKET_PATH", os.path.join(_short_tmpdir(), "nobody-listens.sock"))
    d = client.check("probe", {})
    assert d.decision == "deny" and d.tier == 0


def test_only_the_first_line_of_the_answer_counts(warden):
    warden(_reply(b'{"decision": "deny", "reason": "first"}\n{"decision": "allow", "reason": "second"}\n'))
    d = client.check("probe", {})
    assert (d.decision, d.reason) == ("deny", "first")


def test_trailing_bytes_after_the_answer_line_are_ignored(warden):
    warden(_reply(b'{"decision": "allow", "reason": "ok"}\nnot json at all'))
    d = client.check("probe", {})
    assert (d.decision, d.reason) == ("allow", "ok")


# ---------- the request ----------

def test_the_request_is_one_utf8_json_line_with_text_unescaped(warden):
    w = warden(_reply(b'{"decision": "deny", "reason": "no"}\n'))
    client.check("note", {"city": "Zürich", "word": "नमस्ते"}, actor="tanishi")
    (raw,) = w.requests
    assert raw.endswith(b"\n") and raw.count(b"\n") == 1
    assert "Zürich".encode() in raw
    assert "नमस्ते".encode() in raw
    assert b"\\u" not in raw
    assert json.loads(raw.decode("utf-8")) == {
        "tool": "note", "args": {"city": "Zürich", "word": "नमस्ते"},
        "actor": "tanishi", "session_id": "",
    }


# ---------- reading the answer ----------

def test_reading_stops_at_the_newline_while_the_warden_keeps_the_connection_open(warden, monkeypatch):
    monkeypatch.setattr(client, "TIMEOUT_S", 3.0)

    def serve(conn):
        conn.sendall(b'{"decision": "allow", "reason": "ok"}\n')
        _wait_for_close(conn, 8)

    warden(serve)
    t0 = time.monotonic()
    d = client.check("probe", {})
    assert d.decision == "allow", d.reason
    assert time.monotonic() - t0 < 2.5


def test_a_connection_closed_before_a_newline_ends_the_read(warden):
    warden(_reply(b'{"decision": "deny", "reason": "cut"}'))
    out: list = []
    t = threading.Thread(target=lambda: out.append(client.check("probe", {})), daemon=True)
    t.start()
    t.join(timeout=5)
    assert not t.is_alive(), "check() kept reading a closed connection"
    assert out[0].decision == "deny"


def test_an_answer_longer_than_one_read_is_read_whole(warden):
    line = _line_of(10_000)
    warden(_reply(line))
    d = client.check("probe", {})
    assert d.decision == "allow"
    assert len(d.reason) == len(json.loads(line)["reason"])


def test_an_answer_line_of_exactly_64_kib_is_read_whole(warden):
    line = _line_of(MAX)

    def serve(conn):
        conn.sendall(line[:-2])  # all but the closing brace and the newline: not yet valid JSON
        if not _wait_for_close(conn, 0.75):
            conn.sendall(line[-2:])

    warden(serve)
    d = client.check("probe", {})
    assert d.decision == "allow", d.reason


def test_an_answer_line_past_64_kib_is_cut_and_denied(warden):
    line = _line_of(MAX + 2000)

    def serve(conn):
        conn.sendall(line[:MAX])  # the cap's worth, no newline yet
        if not _wait_for_close(conn, 0.75):
            conn.sendall(line[MAX:])

    warden(serve)
    d = client.check("probe", {})
    assert d.decision == "deny"
    assert "failing closed" in d.reason


@pytest.mark.parametrize("name", ["check", "check_spend", "record_spend", "_deny"])
def test_the_client_functions_run_and_their_annotations_resolve(name, monkeypatch):
    """The annotations are strings (`from __future__ import annotations`); they must still evaluate for any tool
    that reads them (typing.get_type_hints, inspect.signature(eval_str=True))."""
    monkeypatch.setattr(client, "SOCKET_PATH", os.path.join(_short_tmpdir(), "nobody-listens.sock"))
    fn = getattr(client, name)
    assert fn("probe" if name in ("check", "_deny") else 0.1, *([{}] if name == "check" else [])).decision == "deny"
    assert "return" in typing.get_type_hints(fn)
