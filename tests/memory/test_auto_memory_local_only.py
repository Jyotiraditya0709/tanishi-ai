"""D26: AutoMemory extraction of a chat exchange runs on the local model or is skipped; a cloud model gets none of it.

Regression for the F07 r2 break (a3): POST /chat answered a question about a saved /remember fact on the local model,
whose reply quoted the fact, and then AutoMemory sent that exchange to the paid model to extract facts from it. So a
saved fact reached the cloud on a turn that never went there.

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
from tanishi.memory.auto_learn import AutoMemory
from tanishi.memory.manager import MemoryEntry, MemoryManager
from tanishi.tools.registry import ToolRegistry

FACT_WORD = "Vellorine"
FACT = f"My canoe is named {FACT_WORD}."
QUESTION = "What did I name my canoe, the one I keep at the lake house?"


class FakeClaude:
    """Stands in for anthropic.Anthropic. Records every request; answers with an extraction-shaped JSON array."""

    calls: ClassVar[list] = []

    def __init__(self, *args, **kwargs):
        self.messages = self

    def create(self, **kwargs):
        FakeClaude.calls.append(kwargs)
        block = types.SimpleNamespace(type="text", text=json.dumps([{"content": "User has a canoe"}]))
        return types.SimpleNamespace(content=[block], stop_reason="end_turn",
                                     usage=types.SimpleNamespace(input_tokens=1, output_tokens=1))


def _carries(word: str, request) -> bool:
    return word in json.dumps(request, default=str)


@pytest.fixture(autouse=True)
def fakes(monkeypatch):
    FakeClaude.calls = []
    monkeypatch.setattr(anthropic, "Anthropic", FakeClaude)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-key")
    monkeypatch.setenv("TANISHI_API_TOKEN", "test-token")
    monkeypatch.setenv("OLLAMA_MODEL", "gemma3:4b")
    for name in ("TANISHI_OFFLINE", "TANISHI_SUBSTRATE", "PRIVACY_MODE", "OFFLINE_MODE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(httpx, "get", lambda *a, **k: types.SimpleNamespace(status_code=200))  # Ollama is up


@pytest.fixture
def config(monkeypatch, tmp_path):
    # DB_PATH / TANISHI_DB_PATH from a developer's shell would point the config at a real memory database.
    monkeypatch.delenv("DB_PATH", raising=False)
    monkeypatch.delenv("TANISHI_DB_PATH", raising=False)
    cfg = TanishiConfig(_env_file=None, tanishi_home=tmp_path / "tanishi")
    assert tmp_path in cfg.db_path.parents, "the test database must be under the test's temp dir"
    monkeypatch.setattr(core, "_config", cfg)
    return cfg


@pytest.fixture
def local_calls(monkeypatch):
    """The fake local model: answers from the saved fact when it was sent the fact, else "Noted."."""
    calls: list[tuple[str, list]] = []

    async def local_reply(self, system_prompt, messages):
        calls.append((system_prompt, messages))
        sent = system_prompt + json.dumps(messages)
        text = f"Your canoe is called {FACT_WORD}." if FACT_WORD in sent else "Noted."
        return BrainResponse(content=text, model_used="ollama (gemma3:4b)")

    monkeypatch.setattr(TanishiBrain, "_think_ollama", local_reply)
    monkeypatch.setattr(TanishiBrain, "_schedule_skill_extraction", lambda self, response: None)
    return calls


def _save_fact(config) -> MemoryManager:
    memory = MemoryManager(config.db_path)
    memory.remember(MemoryEntry(id="fact-1", content=FACT, category="fact", importance=0.7, source="api"))
    return memory


def test_api_chat_does_not_send_a_saved_fact_to_the_paid_model_for_extraction(config, monkeypatch, local_calls):
    from tanishi.api import server

    memory = _save_fact(config)
    brain = TanishiBrain(tool_registry=ToolRegistry())
    monkeypatch.setattr(server, "config", config)
    monkeypatch.setattr(server, "brain", brain)
    monkeypatch.setattr(server, "memory", memory)

    out = asyncio.run(server.chat(server.ChatRequest(message=QUESTION, session_id="s-1")))

    assert FACT_WORD in out.response, "precondition: the local model answered from the saved fact"
    leaked = [c for c in FakeClaude.calls if _carries(FACT_WORD, c)]
    assert leaked == [], f"{len(leaked)} paid request(s) carried a saved fact (AutoMemory extraction on the cloud)"


def test_auto_memory_never_calls_the_cloud_client(config):
    """Given only a paid client (the old signature), extraction is skipped: there is no local model to run it."""
    auto = AutoMemory(_save_fact(config), FakeClaude())
    assert asyncio.run(auto.extract_and_store(QUESTION, f"Your canoe is called {FACT_WORD}.")) == []
    assert FakeClaude.calls == []


def test_auto_memory_extracts_on_the_local_model(config):
    """The control: extraction still works when a local model is given, so 'never extract' would not pass."""
    prompts: list[str] = []

    async def local_chat(prompt: str) -> str:
        prompts.append(prompt)
        return '```json\n[{"content": "User keeps a canoe at the lake house", "category": "fact"}]\n```'

    memory = MemoryManager(config.db_path)
    auto = AutoMemory(memory, FakeClaude(), local_chat=local_chat)
    stored = asyncio.run(auto.extract_and_store(QUESTION, "Noted."))
    assert [m.content for m in stored] == ["User keeps a canoe at the lake house"]
    assert len(prompts) == 1 and QUESTION in prompts[0]
    assert FakeClaude.calls == []


def test_brain_local_model_reply_is_none_for_a_cloud_tagged_model(config, monkeypatch, local_calls):
    """The local_chat the server and CLI pass (brain.local_model_reply) refuses an Ollama cloud model."""
    monkeypatch.setattr(config, "ollama_model", "gpt-oss:120b-cloud")
    brain = TanishiBrain(tool_registry=ToolRegistry())
    assert asyncio.run(brain.local_model_reply("extract facts from: " + FACT)) is None
    assert local_calls == []
    monkeypatch.setattr(config, "ollama_model", "gemma3:4b")
    assert asyncio.run(brain.local_model_reply("hello")) == "Noted."
