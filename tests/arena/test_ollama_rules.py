"""F04 strengthener tests for tanishi.arena.ollama: endpoint, config, retry and reply rules at their edges.

Everything runs against a fake /api/chat server on 127.0.0.1 (tests/arena/judge_fakes.py), never a model.
"""
from __future__ import annotations

import json
import socket
import threading
import time

import pytest
from judge_fakes import FakeOllama

from tanishi.arena import ollama
from tanishi.arena.ollama import (
    CandidateConfig,
    ConfigError,
    Endpoint,
    EndpointError,
    ModelError,
    ModelUnreachable,
    OllamaExecutor,
    is_cloud_model,
    parse_config,
    parse_endpoint,
    probe,
    reply_text,
)
from tanishi.arena.task import TaskBrief


def _brief(timeout_s=10.0):
    return TaskBrief("t1", "arith", "heldout", "2+2?", timeout_s, ())


def _executor(port, options=None):
    return OllamaExecutor(CandidateConfig("n", "gemma3:4b", "sys", options or {}), Endpoint("127.0.0.1", port))


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_documented_constants():
    assert ollama.DEFAULT_BASE_URL == "http://127.0.0.1:11434"
    assert ollama.CHAT_PATH == "/api/chat"
    assert ollama.LOOPBACK_HOSTS == {"127.0.0.1": "127.0.0.1", "localhost": "127.0.0.1", "::1": "::1"}
    assert ollama.CONFIG_KEYS == {"name", "model", "system", "options"}
    assert ollama.NO_REPLY_ERRORS == {"ModelUnreachable", "ModelError"}
    assert ollama.MAX_REPLY_BYTES == 4 * 1024 * 1024
    assert ollama.MIN_TRY_S == 0.5 and ollama.PROBE_TIMEOUT_S == 3.0


def test_error_kinds():
    assert issubclass(ConfigError, ValueError) and issubclass(EndpointError, ValueError)
    assert issubclass(ModelError, RuntimeError) and issubclass(ModelUnreachable, ConnectionError)


# --- endpoint ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("url,want", [
    ("http://127.0.0.1", Endpoint("127.0.0.1", 11434)), ("  http://LOCALHOST:7  ", Endpoint("127.0.0.1", 7)),
    ("localhost", Endpoint("127.0.0.1", 11434)), ("   ", Endpoint("127.0.0.1", 11434)),
    ("http://[::1]", Endpoint("::1", 11434)),
])
def test_endpoint_defaults_and_forms(url, want):
    assert parse_endpoint(url) == want


@pytest.mark.parametrize("url,word", [
    ("http://127.0.0.1:x", "not a URL"), ("ftp://127.0.0.1:1", "plain http"), ("http://127.0.0.1:1#f", "just"),
    ("http://u@127.0.0.1:1", "just"), ("http://:pw@127.0.0.1:1", "just"), ("http://127.0.0.1:1/api", "just"),
    ("http://0.0.0.0:1", "loopback"),
])
def test_endpoint_refusals_say_why(url, word):
    with pytest.raises(EndpointError, match=word):
        parse_endpoint(url)


def test_endpoint_url_brackets_ipv6_only():
    assert Endpoint("::1", 5).url == "http://[::1]:5"
    assert Endpoint("127.0.0.1", 5).url == "http://127.0.0.1:5"


def test_probe_sends_nothing_and_fails_only_when_nobody_listens():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    got = []

    def accept():
        conn, _ = srv.accept()
        conn.settimeout(2)
        try:
            got.append(conn.recv(10))
        except OSError:
            got.append(None)
        conn.close()

    t = threading.Thread(target=accept)
    t.start()
    try:
        assert probe(Endpoint("127.0.0.1", srv.getsockname()[1])) is None
        t.join(5)
    finally:
        srv.close()
    assert got == [b""]
    port = _free_port()
    with pytest.raises(ModelUnreachable, match=rf"^nothing answers at http://127.0.0.1:{port} \("):
        probe(Endpoint("127.0.0.1", port))


# --- config ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("model", ["m:Cloud", "m:x-CLOUD", "a/b:cloud ", "m:7b-cloud", "x:y:cloud"])
def test_cloud_tags(model):
    assert is_cloud_model(model)


@pytest.mark.parametrize("model", ["m:cloudy", "m:cloud-7b", "cloud/m", "m:7b", "x-cloud", "m:cloud/x",
                                   "registry:5000/model-cloud", "x:cloud:7b"])
def test_not_cloud_tags(model):
    assert not is_cloud_model(model)


@pytest.mark.parametrize("data,word", [
    (b'{"name": 1, "model": "m", "system": "s"}', "name must be a string"),
    (b'{"model": "  ", "system": "s"}', "non-blank"),
    (b'{"model": 3, "system": "s"}', "non-blank"),
    (b'{"model": "m:cloud", "system": "s"}', "cloud model"),
    (b'{"model": "m", "system": null}', "system must be a string"),
    (b'{"model": "m", "system": "s", "options": null}', "options must be an object"),
    (b'{"model": "m", "system": "s", "options": {"seed": 0}}', "seed"),
    (b'"text"', "JSON object"),
    (b'{"model": "m", "system": "s", "options": {"t": Infinity}}', "not a JSON object"),
    (b'{"model": "m", "system": "s", "options": {"t": -Infinity}}', "not a JSON object"),
])
def test_config_refusals_say_why(data, word):
    with pytest.raises(ConfigError, match=word):
        parse_config(data)


def test_config_defaults_and_kept_values():
    assert parse_config(b'{"model": "m", "system": "s"}') == CandidateConfig("", "m", "s", {})
    cfg = parse_config('{"name": "é", "model": " m ", "system": " s ", "options": {"top_k": 3}}'.encode())
    assert cfg == CandidateConfig("é", " m ", " s ", {"top_k": 3})
    assert CandidateConfig("a", "m", "s").options == {}


# --- the executor ------------------------------------------------------------------------------------------------


def test_options_are_sent_as_given_with_the_seed_last():
    ex = _executor(1, {"temperature": 0.25, "stop": ["x"]})
    body = ex.request_body("p", 7)
    assert body == {"model": "gemma3:4b", "messages": [{"role": "system", "content": "sys"},
                                                       {"role": "user", "content": "p"}],
                    "options": {"temperature": 0.25, "stop": ["x"], "seed": 7}, "stream": False}
    assert ex.config.options == {"temperature": 0.25, "stop": ["x"]}  # not changed in place


def test_non_ascii_is_sent_as_utf8():
    with FakeOllama(lambda body: (200, FakeOllama.chat_reply("ok"))) as fake:
        OllamaExecutor(CandidateConfig("n", "m", "système", {}), Endpoint("127.0.0.1", fake.port))(
            TaskBrief("t", "f", "heldout", "名前?", 10.0, ()), "c", 1)
    assert fake.requests[0]["messages"][0]["content"] == "système"
    assert fake.requests[0]["messages"][1]["content"] == "名前?"


def test_a_short_task_has_no_time_for_a_retry():
    # timeout 1.4 s: the attempt's deadline is max(0.4, MIN_TRY_S) = 0.5 s, so after a failed try < 0.5 s is left.
    with FakeOllama(lambda body: (500, b"{}")) as fake, pytest.raises(ModelUnreachable, match="HTTP 500"):
        _executor(fake.port)(_brief(1.4), "c", 1)
    assert len(fake.requests) == 1


def test_a_two_second_task_still_gets_its_retry():
    # timeout 2.0 s: deadline 1.0 s after the start, so a fast failure leaves time for the one retry.
    with FakeOllama(lambda body: (502, b"{}")) as fake, pytest.raises(ModelUnreachable, match="HTTP 502"):
        _executor(fake.port)(_brief(2.0), "c", 1)
    assert len(fake.requests) == 2


def test_the_retry_gets_only_the_time_that_is_left():
    answers = iter([(503, b"{}"), None])

    def respond(body):
        nxt = next(answers)
        if nxt is None:
            time.sleep(1.5)
            return 200, FakeOllama.chat_reply("late")
        return nxt

    with FakeOllama(respond) as fake:
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            _executor(fake.port)(_brief(2.0), "c", 1)  # deadline 1.0 s after the start
        assert time.monotonic() - start < 1.45
        assert len(fake.requests) == 2


def test_a_garbled_status_line_is_retried():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    seen = []

    def serve():
        for _ in range(2):
            conn, _ = srv.accept()
            seen.append(conn.recv(65536))
            conn.sendall(b"HELLO THERE\r\n\r\n")
            conn.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    try:
        with pytest.raises(ModelUnreachable, match="BadStatusLine"):
            _executor(srv.getsockname()[1])(_brief(), "c", 1)
        t.join(5)
    finally:
        srv.close()
    assert len(seen) == 2


def test_values_are_frozen():
    import dataclasses

    for value, name in ((Endpoint("127.0.0.1", 1), "port"), (CandidateConfig("n", "m", "s"), "model"),
                        (_executor(1), "endpoint")):
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(value, name, None)
    assert hash(Endpoint("::1", 2)) == hash(Endpoint("::1", 2))


def test_a_refused_connection_is_retried_once_then_unreachable():
    port = _free_port()
    with pytest.raises(ModelUnreachable, match="ConnectionRefusedError"):
        _executor(port)(_brief(10.0), "c", 1)


def test_a_slow_model_is_a_timeout_not_unreachable_and_not_retried():
    def slow(body):
        time.sleep(1.2)
        return 200, FakeOllama.chat_reply("late")

    with FakeOllama(slow) as fake:
        with pytest.raises(TimeoutError) as e:
            _executor(fake.port)(_brief(1.5), "c", 1)  # deadline 0.5 s
        assert not isinstance(e.value, ModelUnreachable)
        assert len(fake.requests) == 1


@pytest.mark.parametrize("status", [201, 204, 301, 400, 499])
def test_any_status_other_than_200_below_500_is_a_model_error_without_retry(status):
    with FakeOllama(lambda body: (status, FakeOllama.chat_reply("x"))) as fake, \
            pytest.raises(ModelError, match=f"HTTP {status}"):
        _executor(fake.port)(_brief(), "c", 1)
    assert len(fake.requests) == 1


def _padded(n):
    head = FakeOllama.chat_reply("ok")
    return head + b" " * (n - len(head))


def test_a_reply_of_exactly_the_limit_is_read():
    with FakeOllama(lambda body: (200, _padded(ollama.MAX_REPLY_BYTES))) as fake:
        assert _executor(fake.port)(_brief(), "c", 1).output == "ok"


def test_a_reply_one_byte_over_the_limit_is_refused():
    with FakeOllama(lambda body: (200, _padded(ollama.MAX_REPLY_BYTES + 1))) as fake, \
            pytest.raises(ModelError, match="too long"):
        _executor(fake.port)(_brief(), "c", 1)


def test_a_server_error_with_a_long_body_is_still_retried():
    with FakeOllama(lambda body: (500, b"x" * (ollama.MAX_REPLY_BYTES + 10))) as fake, \
            pytest.raises(ModelUnreachable):
        _executor(fake.port)(_brief(), "c", 1)
    assert len(fake.requests) == 2


def test_a_server_that_closes_without_answering_is_retried():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    seen = []

    def serve():
        for _ in range(2):
            conn, _ = srv.accept()
            seen.append(conn.recv(65536))
            conn.settimeout(0.2)  # D60: drain the rest of the request so close() is a clean FIN, not a reset (Linux)
            try:
                while conn.recv(65536):
                    pass
            except OSError:
                pass
            conn.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    try:
        with pytest.raises(ModelUnreachable, match="RemoteDisconnected"):
            _executor(srv.getsockname()[1])(_brief(), "c", 1)
        t.join(5)
    finally:
        srv.close()
    assert len(seen) == 2 and all(b"POST /api/chat " in r for r in seen)
    assert all(b"content-type: application/json" in r.lower() for r in seen)


# --- reply text --------------------------------------------------------------------------------------------------


def test_reply_text_rules():
    assert reply_text(b'\n{"message": {"content": "a"}}\n\n{"message": {"content": "b"}}\n') == "ab"
    assert reply_text(b'{"message": {"content": ""}}') == ""
    for raw, word in [(b"", "no reply object"), (b"  \n ", "no reply object"), (b"[1]", "no reply object"),
                      (b'{"message": {"content": "a"}}\n[1]', "no reply object"),
                      (b'{"message": {"content": "a"}}\n{"error": "x"}', "error"),
                      (b'{"message": "text"}', "no message content"), (b'{"message": {"content": 3}}', "no message"),
                      (b"\xff", "not JSON"), (b'{"message": {"content": "a"}}\nnope', "not JSON")]:
        with pytest.raises(ModelError, match=word):
            reply_text(raw)


def test_an_error_object_with_content_is_still_an_error():
    with pytest.raises(ModelError, match="error"):
        reply_text(json.dumps({"error": "x", "message": {"content": "4"}}).encode())
