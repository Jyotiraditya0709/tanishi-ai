"""D24, D26: personal memory goes only to a model on this machine. An Ollama cloud model (a tag ending in ':cloud' or
'-cloud', relayed by the local Ollama daemon to ollama.com) is not one, even with Ollama on 127.0.0.1.

Regression for the F07 r2 break (a4): with OLLAMA_MODEL=gpt-oss:120b-cloud the saved /remember facts went into its
prompt as if it were local. Also covers the other personal memory D26 names (core memory) and the history a cloud
turn carries (an earlier local answer that quoted a saved fact).

Hermetic: temp TANISHI_HOME, fake paid client, fake local model (TanishiBrain._think_ollama), no network.
"""
from __future__ import annotations

import asyncio
import json
import types
from typing import ClassVar

import anthropic
import httpx
import pytest

from tanishi import core
from tanishi.core import TanishiConfig
from tanishi.core.brain import BrainResponse, TanishiBrain
from tanishi.core.privacy import CloudBlockedError
from tanishi.memory.manager import MemoryEntry, MemoryManager
from tanishi.tools.registry import ToolRegistry

FACT_WORD = "Brindlewick"
FACT = f"My greenhouse thermometer is called {FACT_WORD}."
QUESTION = "What is my greenhouse thermometer called?"
CORE_WORD = "Quorvane"


class FakeClaude:
    calls: ClassVar[list] = []

    def __init__(self, *args, **kwargs):
        self.messages = self

    def create(self, **kwargs):
        FakeClaude.calls.append(kwargs)
        block = types.SimpleNamespace(type="text", text="Noted.")
        return types.SimpleNamespace(content=[block], stop_reason="end_turn",
                                     usage=types.SimpleNamespace(input_tokens=1, output_tokens=1))


@pytest.fixture(autouse=True)
def fakes(monkeypatch):
    FakeClaude.calls = []
    monkeypatch.setattr(anthropic, "Anthropic", FakeClaude)
    for name in ("ANTHROPIC_API_KEY", "TANISHI_OFFLINE", "TANISHI_SUBSTRATE", "PRIVACY_MODE", "OFFLINE_MODE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(httpx, "get", lambda *a, **k: types.SimpleNamespace(status_code=200))  # Ollama is up


@pytest.fixture
def local_calls(monkeypatch):
    calls: list[str] = []

    async def ollama(self, system_prompt, messages):
        sent = system_prompt + json.dumps(messages)
        calls.append(sent)
        text = f"It is called {FACT_WORD}." if FACT_WORD in sent else "Noted."
        return BrainResponse(content=text, model_used=f"ollama ({self.config.ollama_model})")

    monkeypatch.setattr(TanishiBrain, "_think_ollama", ollama)
    monkeypatch.setattr(TanishiBrain, "_schedule_skill_extraction", lambda self, response: None)
    return calls


def _brain(monkeypatch, tmp_path, model: str, api_key: str = "") -> TanishiBrain:
    monkeypatch.setenv("OLLAMA_MODEL", model)
    if api_key:
        monkeypatch.setenv("ANTHROPIC_API_KEY", api_key)
    # DB_PATH / TANISHI_DB_PATH from a developer's shell would point the config at a real memory database.
    monkeypatch.delenv("DB_PATH", raising=False)
    monkeypatch.delenv("TANISHI_DB_PATH", raising=False)
    cfg = TanishiConfig(_env_file=None, tanishi_home=tmp_path / "tanishi")
    assert tmp_path in cfg.db_path.parents, "the test database must be under the test's temp dir"
    monkeypatch.setattr(core, "_config", cfg)
    memory = MemoryManager(cfg.db_path)
    memory.remember(MemoryEntry(id="fact-1", content=FACT, category="fact", importance=0.7, source="api"))
    memory.set_core("user_location", CORE_WORD)
    return TanishiBrain(tool_registry=ToolRegistry())


@pytest.mark.parametrize("tag", ["gpt-oss:120b-cloud", "qwen3-coder:480b-cloud", "minimax-m2:cloud",
                                 "deepseek-v3.1:671b-cloud", "GPT-OSS:20B-CLOUD", "kimi-cloud:latest"])
def test_cloud_tags_are_recognised(tag):
    from tanishi.core.privacy import is_cloud_model_tag

    assert is_cloud_model_tag(tag)


@pytest.mark.parametrize("tag", ["gemma3:4b", "gemma4:e4b", "llama3.2", "qwen3:8b", "cloudy-llama:7b", ""])
def test_local_tags_are_not_cloud(tag):
    from tanishi.core.privacy import is_cloud_model_tag

    assert not is_cloud_model_tag(tag)


def test_a_cloud_tagged_ollama_model_gets_no_saved_fact_and_no_core_memory(monkeypatch, tmp_path, local_calls):
    brain = _brain(monkeypatch, tmp_path, "gpt-oss:120b-cloud")
    asyncio.run(brain.think(QUESTION, extra_context=MemoryManager(brain.config.db_path).build_core_context()))
    assert local_calls, "precondition: the turn went to the (cloud-tagged) Ollama model"
    assert not any(FACT_WORD in sent for sent in local_calls), "a saved fact went to a cloud-tagged model"
    assert not any(CORE_WORD in sent for sent in local_calls), "core memory went to a cloud-tagged model"


def test_control_a_local_ollama_model_gets_the_saved_fact_and_core_memory(monkeypatch, tmp_path, local_calls):
    brain = _brain(monkeypatch, tmp_path, "gemma3:4b")
    reply = asyncio.run(brain.think(QUESTION))
    assert FACT_WORD in reply.content
    assert any(FACT_WORD in sent and CORE_WORD in sent for sent in local_calls)


@pytest.mark.parametrize("mode", ["privacy_mode", "offline_mode"])
def test_privacy_or_offline_mode_refuses_a_cloud_tagged_model(monkeypatch, tmp_path, local_calls, mode):
    brain = _brain(monkeypatch, tmp_path, "gpt-oss:120b-cloud")
    setattr(brain.config, mode, True)
    with pytest.raises(CloudBlockedError):
        asyncio.run(brain.think(QUESTION))
    assert local_calls == []


def test_a_cloud_turn_gets_no_core_memory_and_no_earlier_local_answer(monkeypatch, tmp_path, local_calls):
    """Same session: a question about a saved fact is answered locally (the reply quotes it); then a turn that needs
    the live tools goes to the paid model. Its request carries neither the fact nor core memory."""
    brain = _brain(monkeypatch, tmp_path, "gemma3:4b", api_key="fake-key")
    first = asyncio.run(brain.think(QUESTION))
    assert FACT_WORD in first.content, "precondition: the local model answered from the saved fact"
    asyncio.run(brain.think("What is the time right now?",
                            extra_context=MemoryManager(brain.config.db_path).build_core_context()))
    assert FakeClaude.calls, "precondition: the second turn went to the paid model"
    for request in FakeClaude.calls:
        sent = json.dumps(request, default=str)
        assert FACT_WORD not in sent, "an earlier local answer quoting a saved fact went to the paid model"
        assert CORE_WORD not in sent, "core memory went to the paid model"
        assert QUESTION in sent, "the user's own earlier words stay in the history"
