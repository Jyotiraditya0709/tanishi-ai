"""F22 rule 3: direct unit tests of tanishi.arena.notes_executor (no server, no network: `_chat` is faked)."""
from __future__ import annotations

import dataclasses
import json
import typing

import pytest

import tanishi.arena.notes_executor  # noqa: F401 - the module under test, by its full name
from tanishi.arena import notes_executor as ne
from tanishi.arena import ollama
from tanishi.arena.runner import Attempt
from tanishi.arena.task import TaskBrief


def body(n, text="hi"):
    return json.dumps({"message": {"content": text}, "eval_count": n}).encode()


def test_signature_hint_is_evaluated():
    # `int | None` must stay a union (a mutated `&` would fail here)
    hints = typing.get_type_hints(ne.eval_count)
    assert hints["return"] == int | None
    assert hints["raw"] is bytes


@pytest.mark.parametrize("raw,want", [
    (b'{"eval_count": 7}', 7),
    (b'{"eval_count": 0}', 0),            # zero is a count
    (b'{"eval_count": -1}', None),        # never negative
    (b'{"eval_count": true}', None),      # a bool is not a count
    (b'{"eval_count": 1.5}', None),
    (b'{"eval_count": "7"}', None),
    (b'{"eval_count": null}', None),
    (b'{"done": true}', None),
    (b'[1, 2]', None),                    # not an object
    (b'"x"', None),
    (b'{"eval_count": 3}\n\n{"eval_count": 9}\n', 9),       # last wins; a blank line is skipped, not the end
    (b'{"eval_count": 3}\n   \n{"done": true}\n', 3),       # a later line without one keeps the earlier count
    (b'{"eval_count": 3}\n{"eval_count": -5}', 3),
    (b'{"eval_count": 3}\n[1]', 3),
    (b'{"eval_count": 3}\n{"eval_count": false}', 3),
    (b'', None),
    (b'\n  \n', None),
    (b'\xff\xfe', None),                  # not UTF-8
    (b'not json', None),                  # not JSON
    (b'{"eval_count": 4}\nnot json', None),  # any bad line voids the body
])
def test_eval_count(raw, want):
    got = ne.eval_count(raw)
    assert got == want and (got is None or type(got) is int)


def test_eval_count_bool_is_not_zero_or_one():
    assert ne.eval_count(b'{"eval_count": false}') is None


def make(monkeypatch, replies):
    """A CountingExecutor whose `_chat` feeds each of `replies` through ollama.reply_text (or raises it)."""
    calls = []
    queue = list(replies)

    def fake_chat(endpoint, data, timeout_s):
        calls.append(json.loads(data))
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, str):
            return item  # a reply that did not go through reply_text
        return ollama.reply_text(item)

    monkeypatch.setattr(ollama, "_chat", fake_chat)
    cfg = ollama.parse_config(json.dumps({"name": "c", "model": "m", "system": "s"}).encode())
    return ne.CountingExecutor(cfg, ollama.parse_endpoint("127.0.0.1:1")), calls


BRIEF = TaskBrief(id="t", family="f", tier="heldout", prompt="p", timeout_s=30.0)


def test_call_reports_eval_count_as_cost(monkeypatch):
    ex, calls = make(monkeypatch, [body(7, "  answer \n")])
    a = ex(BRIEF, "cand", 5)
    assert a == Attempt("answer", 7.0) and type(a.cost) is float
    assert calls[0]["options"]["seed"] == 5


def test_call_zero_count_is_zero_not_half(monkeypatch):
    ex, _ = make(monkeypatch, [body(0)])
    assert ex(BRIEF, "c", 1).cost == 0.0


def test_call_without_count_costs_half(monkeypatch):
    ex, _ = make(monkeypatch, [json.dumps({"message": {"content": "x"}}).encode()])
    a = ex(BRIEF, "c", 1)
    assert a.output == "x" and a.cost == 0.5


def test_call_with_no_captured_reply_costs_half(monkeypatch):
    ex, _ = make(monkeypatch, ["plain text, never parsed"])
    a = ex(BRIEF, "c", 1)
    assert a == Attempt("plain text, never parsed", 0.5)


def test_call_uses_the_last_reply_after_a_retry(monkeypatch):
    ex, _ = make(monkeypatch, [])
    state = {"n": 0}

    def chat(endpoint, data, timeout_s):
        state["n"] += 1
        if state["n"] == 1:
            ollama.reply_text(body(11, "first"))  # parsed (so captured), then the transport fails
            raise ollama._Transient("HTTP 503")
        return ollama.reply_text(body(22, "second"))

    monkeypatch.setattr(ollama, "_chat", chat)
    assert ex(BRIEF, "c", 1) == Attempt("second", 22.0)
    assert state["n"] == 2


def test_call_restores_reply_text_even_on_error(monkeypatch):
    original = ollama.reply_text
    ex, _ = make(monkeypatch, [body(1)])
    ex(BRIEF, "c", 1)
    assert ollama.reply_text is original

    def boom(endpoint, data, timeout_s):
        raise ollama.ModelError("HTTP 400")

    monkeypatch.setattr(ollama, "_chat", boom)
    with pytest.raises(ollama.ModelError):
        ex(BRIEF, "c", 1)
    assert ollama.reply_text is original


def test_executor_is_a_frozen_dataclass_of_its_own():
    assert "__dataclass_fields__" in vars(ne.CountingExecutor)
    assert ne.CountingExecutor.__dataclass_params__.frozen is True
    cfg = ollama.parse_config(b'{"model": "m", "system": "s"}')
    ex = ne.CountingExecutor(cfg, ollama.parse_endpoint("127.0.0.1:2"))
    with pytest.raises(dataclasses.FrozenInstanceError):
        ex.config = cfg  # frozen
    assert ex.loopback_ports == (2,)
