"""F04 rule-3 strengthener for tanishi.arena.ollama: the edges a fake server cannot show.

Stand-ins only: a scripted `_chat`, a fake clock and a fake connection. No model, no socket.
"""
from __future__ import annotations

import types
import typing

import pytest
from f04_rule3_helpers import fresh, resolve_all

from tanishi.arena import ollama
from tanishi.arena.ollama import (
    CandidateConfig,
    ConfigError,
    Endpoint,
    ModelUnreachable,
    OllamaExecutor,
    parse_config,
)
from tanishi.arena.task import TaskBrief

# Collection-time guard: a corrupted signature in the module under test stops this file from being collected at all,
# so the mutation harness sees it at once instead of after every slower test of the module has run.
assert typing.get_type_hints(ollama.parse_endpoint)["base_url"] == str | None


def _brief(prompt="2+2?", timeout_s=10.0):
    return TaskBrief("t1", "arith", "heldout", prompt, timeout_s, ())


def _exec(options=None):
    return OllamaExecutor(CandidateConfig("n", "gemma3:4b", "sys", options or {}), Endpoint("127.0.0.1", 1))


def test_the_retry_is_taken_when_exactly_the_minimum_time_is_left(monkeypatch):
    # a frozen clock: after the first failure there is exactly MIN_TRY_S left, and that is enough for the one retry
    monkeypatch.setattr(ollama, "time", types.SimpleNamespace(monotonic=lambda: 0.0))
    calls = []

    def chat(endpoint, body, timeout_s):
        calls.append(timeout_s)
        if len(calls) == 1:
            raise ollama._Transient("reset")
        return " ok "

    monkeypatch.setattr(ollama, "_chat", chat)
    assert _exec()(_brief(timeout_s=1.5), "c", 1).output == "ok"
    assert calls == [ollama.MIN_TRY_S, ollama.MIN_TRY_S]


def test_no_retry_when_less_than_the_minimum_time_is_left(monkeypatch):
    ticks = iter([0.0, 0.0, 0.01])  # deadline made, first try's budget, then the check after the failure
    monkeypatch.setattr(ollama, "time", types.SimpleNamespace(monotonic=lambda: next(ticks)))
    monkeypatch.setattr(ollama, "_chat", lambda *a: (_ for _ in ()).throw(ollama._Transient("reset")))
    with pytest.raises(ModelUnreachable, match="reset"):
        _exec()(_brief(timeout_s=1.5), "c", 1)


def test_an_over_long_model_name_is_clipped_at_eighty_characters_in_the_refusal():
    blob = ("m" * 100 + ":cloud").encode()
    with pytest.raises(ConfigError) as err:
        parse_config(b'{"model": "' + blob + b'", "system": ""}')
    text = str(err.value)
    assert "m" * 80 + "'" in text and "m" * 81 not in text


def test_the_request_body_is_utf8_not_escaped(monkeypatch):
    sent = []
    monkeypatch.setattr(ollama, "_chat", lambda endpoint, body, t: sent.append(body) or "x")
    _exec()(_brief(prompt="caf\u00e9 \u4e2d"), "c", 1)
    assert "caf\u00e9 \u4e2d".encode() in sent[0] and b"\\u" not in sent[0]


def test_a_nan_option_is_refused_before_anything_is_sent(monkeypatch):
    sent = []
    monkeypatch.setattr(ollama, "_chat", lambda endpoint, body, t: sent.append(body) or "x")
    with pytest.raises(ValueError):
        _exec({"temperature": float("nan")})(_brief(), "c", 1)
    assert sent == []


def test_the_reply_is_read_with_a_cap_one_byte_over_the_limit(monkeypatch):
    reads = []

    class Resp:
        status = 200

        def read(self, n):
            reads.append(n)
            return b'{"message": {"content": "hi"}}'

    class Conn:
        def __init__(self, *a, **k):
            pass

        def request(self, *a, **k):
            pass

        def getresponse(self):
            return Resp()

        def close(self):
            pass

    monkeypatch.setattr(ollama.http.client, "HTTPConnection", Conn)
    assert ollama._chat(Endpoint("127.0.0.1", 1), b"{}", 5.0) == "hi"
    assert reads == [ollama.MAX_REPLY_BYTES + 1]


def test_every_annotation_in_the_ollama_module_resolves():
    copy = fresh("tanishi.arena.ollama")
    assert resolve_all(copy) > 8
    assert typing.get_type_hints(copy.parse_endpoint)["base_url"] == str | None


def test_parse_endpoint_runs_and_keeps_an_annotation_that_resolves():
    assert ollama.parse_endpoint(None) == Endpoint("127.0.0.1", 11434)
    assert ollama.parse_endpoint("localhost:9") == Endpoint("127.0.0.1", 9)
    assert typing.get_type_hints(ollama.parse_endpoint)["base_url"] == str | None
