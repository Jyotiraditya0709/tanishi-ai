"""F20 rule 3: the dream cycle and the skill extractor send a conversation only to a local model (D26).

Fakes: `requests.post` / `httpx.Client.post` are recorders that return a canned 200 reply. Nothing leaves the test."""
import types

import pytest

from tanishi.memory.dream import DreamCycle
from tanishi.skills import skill_extractor


class _Reply:
    status_code = 200

    def json(self):
        return {"message": {"content": "  {\"ok\": true}  "}}


@pytest.fixture
def calls():
    return []


@pytest.fixture
def dream(tmp_path, monkeypatch, calls):
    import requests

    def post(url, **kw):
        calls.append((url, kw))
        return _Reply()

    monkeypatch.setattr(requests, "post", post)
    config = types.SimpleNamespace(tanishi_home=str(tmp_path), db_path=None,
                                   ollama_base_url="http://localhost:11434", ollama_model="gemma3:4b")
    return DreamCycle(config=config)


def test_dream_sends_the_prompt_to_a_local_model(dream, calls, monkeypatch):
    monkeypatch.setenv("OLLAMA_MODEL", "gemma3:4b")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://localhost:11434/")
    assert dream._ollama_json("summarise") == '{"ok": true}'
    assert len(calls) == 1 and calls[0][0] == "http://localhost:11434/api/chat"
    assert calls[0][1]["json"]["model"] == "gemma3:4b"


@pytest.mark.parametrize("model,base", [("gpt-oss:120b-cloud", "http://localhost:11434"),
                                        ("gemma3:4b", "https://ollama.com"),
                                        ("", "http://localhost:11434")])
def test_dream_sends_nothing_to_a_cloud_model_or_host(dream, calls, monkeypatch, model, base):
    monkeypatch.setenv("OLLAMA_MODEL", model)
    monkeypatch.setenv("OLLAMA_BASE_URL", base)
    assert dream._ollama_json("a past conversation") is None
    assert calls == []


class _Client:
    sent = []  # noqa: RUF012

    def __init__(self, **kw):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def post(self, url, json=None):
        _Client.sent.append((url, json))
        return _Reply()


@pytest.fixture
def extractor(monkeypatch):
    import httpx

    _Client.sent = []
    monkeypatch.setattr(httpx, "Client", _Client)
    from tanishi import core
    monkeypatch.setattr(core, "_config", None, raising=False)
    return _Client.sent


def test_skill_extractor_sends_the_prompt_to_a_local_model(extractor, monkeypatch):
    monkeypatch.setenv("OLLAMA_MODEL", "gemma3:4b")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://localhost:11434")
    assert skill_extractor._ollama_json("a turn") == '{"ok": true}'
    assert extractor[0][0] == "http://localhost:11434/api/chat"


@pytest.mark.parametrize("model,base", [("qwen3-coder:480b-cloud", "http://localhost:11434"),
                                        ("gemma3:4b", "https://ollama.com")])
def test_skill_extractor_sends_nothing_to_a_cloud_model_or_host(extractor, monkeypatch, model, base):
    monkeypatch.setenv("OLLAMA_MODEL", model)
    monkeypatch.setenv("OLLAMA_BASE_URL", base)
    assert skill_extractor._ollama_json("a turn of the user's") is None
    assert extractor == []
