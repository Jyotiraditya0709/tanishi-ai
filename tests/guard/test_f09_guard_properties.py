"""Property tests for the guard (F09): whatever the Warden answers, only an exact "allow" is an allow.

Drives tanishi.guard.client against a stand-in Warden on a temp Unix socket (`client.SOCKET_PATH` is read at each
call). Never the live Warden. Hypothesis is pinned (derandomize, no example database) so a verdict never flaps.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import tempfile
import threading
import typing
from unittest import mock

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from tanishi import safety_switch
from tanishi.guard import client

VALID = ("allow", "ask", "deny")
PINNED = settings(derandomize=True, database=None, deadline=None, max_examples=60,
                  suppress_health_check=[HealthCheck.too_slow])


def _short_tmpdir() -> str:
    base = tempfile.gettempdir()
    return tempfile.mkdtemp(prefix="f09p", dir=base if len(base) < 60 else "/tmp")


def _ask(reply: bytes | None, tool: str = "probe", args: dict | None = None, actor: str = "tanishi"):
    """check() against a Warden that answers `reply` (None: nobody listens). Returns (decision, request bytes)."""
    folder = _short_tmpdir()
    path = os.path.join(folder, "w.sock")
    seen: list[bytes] = []
    srv = None
    thread = None
    try:
        if reply is not None:
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(path)
            srv.listen(1)
            srv.settimeout(10)

            def serve():
                try:
                    conn, _ = srv.accept()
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
                        seen.append(buf)
                        if reply:
                            conn.sendall(reply)
                    except OSError:
                        pass

            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
        with mock.patch.object(client, "SOCKET_PATH", path), mock.patch.object(client, "TIMEOUT_S", 5.0):
            d = client.check(tool, args if args is not None else {"k": "v"}, actor=actor)
        return d, (seen[0] if seen else None)
    finally:
        if srv is not None:
            srv.close()
        if thread is not None:
            thread.join(timeout=5)
        shutil.rmtree(folder, ignore_errors=True)


_reasons = st.text(alphabet=st.characters(blacklist_categories=("Cs",)), max_size=40)
_valid = st.fixed_dictionaries({"decision": st.sampled_from(VALID), "reason": _reasons,
                                "tier": st.integers(min_value=0, max_value=3)})
_not_a_decision = st.one_of(
    st.text(max_size=12).filter(lambda s: s not in VALID),
    st.sampled_from(["ALLOW", "Allow", " allow", "allow ", "allowed", "yes", "ok", "true"]),
    st.none(), st.booleans(), st.integers(), st.lists(st.sampled_from(VALID), max_size=2),
)
_invalid = st.fixed_dictionaries({"decision": _not_a_decision, "reason": _reasons})


@st.composite
def _answers(draw):
    """(reply bytes or None, the decision the guard must return)."""
    kind = draw(st.sampled_from(["valid", "invalid", "garbage", "silent", "nobody", "not-an-object"]))
    if kind == "valid":
        obj = draw(_valid)
        return json.dumps(obj).encode() + b"\n", obj
    if kind == "invalid":
        return json.dumps(draw(_invalid)).encode() + b"\n", None
    if kind == "garbage":
        raw = draw(st.binary(max_size=200).filter(lambda b: b"decision" not in b))
        return raw + b"\n", None
    if kind == "not-an-object":
        value = draw(st.one_of(st.sampled_from(VALID), st.lists(st.sampled_from(VALID), max_size=3), st.integers()))
        return json.dumps(value).encode() + b"\n", None
    if kind == "silent":
        return b"", None
    return None, None


@PINNED
@given(answer=_answers())
def test_property_only_a_valid_answer_passes_through_and_everything_else_is_a_deny(answer):
    reply, expected = answer
    d, _ = _ask(reply)
    if expected is None:
        assert d.decision == "deny"
        assert d.allowed is False and d.needs_approval is False
        assert d.tier == 0 and "failing closed" in d.reason
    else:
        assert d.decision == expected["decision"]
        assert d.reason == expected["reason"] and d.tier == expected["tier"]
        assert d.allowed is (expected["decision"] == "allow")
        assert d.needs_approval is (expected["decision"] == "ask")


@PINNED
@given(decision=st.sampled_from(["deny", "ask"]), reason=_reasons, spend=st.booleans())
def test_property_deny_and_ask_are_never_an_allow(decision, reason, spend):
    reply = json.dumps({"decision": decision, "reason": reason}).encode() + b"\n"
    if spend:
        folder = _short_tmpdir()
        path = os.path.join(folder, "w.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(path)
        srv.listen(2)
        srv.settimeout(10)
        seen: list[bytes] = []

        def serve():
            for _ in range(2):
                try:
                    conn, _ = srv.accept()
                except OSError:
                    return
                with conn:
                    seen.append(conn.recv(65536))
                    conn.sendall(reply)

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        try:
            with mock.patch.object(client, "SOCKET_PATH", path):
                results = [client.check_spend(0.5), client.record_spend(0.25)]
        finally:
            srv.close()
            t.join(timeout=5)
            shutil.rmtree(folder, ignore_errors=True)
        assert [json.loads(s)["args"] for s in seen] == [{"cost_estimate": 0.5}, {"actual_cost": 0.25}]
    else:
        results = [_ask(reply)[0]]
    for d in results:
        assert d.decision == decision and d.allowed is False and d.reason == reason


@PINNED
@given(tool=st.text(min_size=1, max_size=20),
       args=st.dictionaries(st.text(max_size=8), st.one_of(st.text(max_size=20), st.integers(), st.booleans()),
                            max_size=4),
       actor=st.sampled_from(["tanishi", "arena", "user"]))
def test_property_the_request_is_one_json_line(tool, args, actor):
    d, raw = _ask(b'{"decision": "deny", "reason": "no"}\n', tool=tool, args=args, actor=actor)
    assert d.decision == "deny"
    assert raw is not None and raw.endswith(b"\n") and raw.count(b"\n") == 1
    req = json.loads(raw.decode("utf-8"))
    assert req == {"tool": tool, "args": args, "actor": actor, "session_id": ""}


@PINNED
@given(value=st.one_of(st.none(), st.text(max_size=10), st.sampled_from(["0", "false", "OFF", " No ", "1", "on"])))
def test_property_the_switch_is_off_only_for_an_explicit_off_value(value):
    env = {} if value is None else {"TANISHI_GUARD": value}
    expected_off = value is not None and value.strip().lower() in {"0", "false", "off", "no"}
    assert safety_switch.guard_enabled(env) is (not expected_off)
    warning = safety_switch.startup_warning(env)
    assert (warning is not None) is expected_off


def test_the_switch_annotations_resolve():
    """guard_enabled() is called by almost every test, so this check runs here, early among its callers: the
    string annotations (`from __future__ import annotations`) must evaluate for typing.get_type_hints."""
    assert safety_switch.guard_enabled({}) is True and safety_switch.startup_warning({}) is None
    hints = typing.get_type_hints(safety_switch.guard_enabled)
    assert hints["return"] is bool and set(hints) == {"environ", "return"}
