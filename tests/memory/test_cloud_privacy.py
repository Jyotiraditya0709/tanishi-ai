"""Privacy and offline mode: no user text may reach a cloud model, on any path.

Every cloud client here is a fake that records what it was sent. Nothing touches the network.
"""
import asyncio
import json
import sys
import types
from typing import ClassVar

import anthropic
import httpx
import pytest

from tanishi import core
from tanishi.core import TanishiConfig
from tanishi.core.brain import BrainResponse, TanishiBrain
from tanishi.memory.auto_learn import AutoMemory
from tanishi.memory.manager import MemoryManager
from tanishi.tools.registry import ToolRegistry

SECRET = "my bank password is hunter2"
MODES = ["privacy_mode", "offline_mode"]


class FakeClaude:
    """Stands in for anthropic.Anthropic. Every instance records into the same list."""

    calls: ClassVar[list] = []

    def __init__(self, *args, **kwargs):
        self.messages = self

    def create(self, **kwargs):
        FakeClaude.calls.append(kwargs)
        block = types.SimpleNamespace(type="text", text=json.dumps([{"content": "User has a bank password"}]))
        return types.SimpleNamespace(content=[block], stop_reason="end_turn",
                                     usage=types.SimpleNamespace(input_tokens=1, output_tokens=1))


class FakeHttp:
    """Stands in for httpx.Client and httpx.AsyncClient. Records every request, then fails it."""

    calls: ClassVar[list] = []

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def post(self, url, **kwargs):
        FakeHttp.calls.append((url, kwargs))
        raise httpx.ConnectError("no network in tests")


@pytest.fixture(autouse=True)
def fakes(monkeypatch):
    FakeClaude.calls = []
    FakeHttp.calls = []
    monkeypatch.setattr(anthropic, "Anthropic", FakeClaude)
    monkeypatch.setattr(httpx, "Client", FakeHttp)
    monkeypatch.setattr(httpx, "AsyncClient", FakeHttp)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-key")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-key")
    monkeypatch.setenv("TANISHI_API_TOKEN", "test-token")
    for name in ("TANISHI_OFFLINE", "TANISHI_SUBSTRATE", "PRIVACY_MODE", "OFFLINE_MODE"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def config(monkeypatch, tmp_path):
    cfg = TanishiConfig(_env_file=None, tanishi_home=tmp_path / "tanishi")
    monkeypatch.setattr(core, "_config", cfg)
    return cfg


def make_brain(monkeypatch, ollama_up=True):
    def ping(*args, **kwargs):
        if not ollama_up:
            raise httpx.ConnectError("ollama is down")
        return types.SimpleNamespace(status_code=200)

    async def local_reply(self, system_prompt, messages):
        return BrainResponse(content="Noted, boss. I will keep that to myself.", model_used="ollama (fake)")

    monkeypatch.setattr(httpx, "get", ping)
    monkeypatch.setattr(TanishiBrain, "_think_ollama", local_reply)
    monkeypatch.setattr(TanishiBrain, "_schedule_skill_extraction", lambda self, response: None)
    return TanishiBrain(tool_registry=ToolRegistry())


# --- auto-learning -----------------------------------------------------------------------------

@pytest.mark.parametrize("mode", MODES)
def test_auto_learn_makes_no_cloud_call(config, mode):
    setattr(config, mode, True)
    auto = AutoMemory(MemoryManager(config.db_path), FakeClaude())
    assert asyncio.run(auto.extract_and_store(SECRET, "Noted.")) == []
    assert FakeClaude.calls == []


def test_auto_learn_still_works_with_both_modes_off(config):
    """The control: without it, a broken auto-learner would pass every test above.

    D26 (lead, replacing the old control that expected the paid client): extraction runs on the local model only, so
    the control is a local model that answers; the paid client is never called."""
    asked = []

    async def local_chat(prompt):
        asked.append(prompt)
        return json.dumps([{"content": "User has a bank password"}])

    auto = AutoMemory(MemoryManager(config.db_path), FakeClaude(), local_chat=local_chat)
    assert len(asyncio.run(auto.extract_and_store(SECRET, "Noted."))) == 1
    assert len(asked) == 1
    assert FakeClaude.calls == []


@pytest.mark.parametrize("mode", MODES)
def test_chat_endpoint_makes_no_cloud_call(config, monkeypatch, mode):
    from fastapi.testclient import TestClient

    from tanishi.api import server

    setattr(config, mode, True)
    monkeypatch.setattr(server, "config", config)
    monkeypatch.setattr(server, "brain", make_brain(monkeypatch))
    monkeypatch.setattr(server, "memory", MemoryManager(config.db_path))
    client = TestClient(server.app, headers={"Authorization": "Bearer test-token"})
    reply = client.post("/chat", json={"message": SECRET})
    assert reply.status_code == 200
    assert reply.json()["model_used"] == "ollama (fake)"
    assert FakeClaude.calls == []


# --- the reply itself --------------------------------------------------------------------------

@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("text", [SECRET, SECRET + " as of today", "check my memory: " + "private " * 2000],
                         ids=["plain", "realtime word", "long"])
def test_think_stays_local(config, monkeypatch, mode, text):
    setattr(config, mode, True)
    brain = make_brain(monkeypatch)
    assert asyncio.run(brain.think(text)).model_used == "ollama (fake)"
    assert FakeClaude.calls == []


@pytest.mark.parametrize("mode", MODES)
def test_think_refuses_when_ollama_is_down(config, monkeypatch, mode):
    setattr(config, mode, True)
    brain = make_brain(monkeypatch, ollama_up=False)
    with pytest.raises(RuntimeError, match="Ollama is not running"):
        asyncio.run(brain.think(SECRET))
    assert FakeClaude.calls == []


@pytest.mark.parametrize("mode", MODES)
def test_claude_paths_in_the_brain_refuse_even_if_reached(config, monkeypatch, mode):
    from tanishi.substrate import router

    brain = make_brain(monkeypatch)
    setattr(config, mode, True)
    with pytest.raises(RuntimeError):
        asyncio.run(brain._think_claude_with_tools("sys", [{"role": "user", "content": SECRET}], SECRET))
    decision = types.SimpleNamespace(provider="anthropic", model_id="claude-x")
    assert decision.provider != router.LOCAL_PROVIDER
    with pytest.raises(RuntimeError):
        asyncio.run(brain._substrate_generate("sys")(decision, SECRET))
    assert FakeClaude.calls == []


@pytest.mark.parametrize("mode", MODES)
def test_substrate_loop_treats_every_task_as_personal(config, monkeypatch, mode):
    from tanishi.substrate import loop

    seen = {}

    class Spy:
        def __init__(self, *args, personal, **kwargs):
            seen["personal"] = personal

        async def run(self, text):
            return loop.Result(content="ok", success=True, stop_reason="done", steps=1)

    monkeypatch.setattr(loop, "CognitiveLoop", Spy)
    monkeypatch.setenv("TANISHI_SUBSTRATE", "1")
    setattr(config, mode, True)
    asyncio.run(make_brain(monkeypatch).think("hello there"))
    assert seen == {"personal": True}


def test_claude_still_answers_with_both_modes_off(config, monkeypatch):
    brain = make_brain(monkeypatch, ollama_up=False)
    assert asyncio.run(brain.think("hello there")).model_used.startswith("claude")
    assert len(FakeClaude.calls) == 1


# --- tools that call Claude themselves ---------------------------------------------------------

@pytest.mark.parametrize("mode", MODES)
def test_agent_tools_make_no_cloud_call(config, monkeypatch, mode):
    from tanishi.tools import multi_agent

    monkeypatch.setattr(multi_agent, "_engine", None)
    setattr(config, mode, True)
    asyncio.run(multi_agent.multi_agent_task(SECRET))
    asyncio.run(multi_agent.spawn_agent("researcher", SECRET))
    engine = multi_agent.MultiAgentEngine(FakeClaude())
    asyncio.run(engine.execute(SECRET))
    assert FakeClaude.calls == []


@pytest.mark.parametrize("mode", MODES)
def test_learning_vision_and_clipboard_make_no_cloud_call(config, monkeypatch, tmp_path, mode):
    from tanishi.desktop.screen_watcher import create_vision_analyzer
    from tanishi.skills.summarize_clipboard.handler import summarize_clipboard
    from tanishi.tools.autonomous_learn import AutonomousLearner
    from tanishi.tools.screenshot import _analyze_with_vision

    monkeypatch.setitem(sys.modules, "pyperclip", types.SimpleNamespace(paste=lambda: SECRET))
    setattr(config, mode, True)
    asyncio.run(AutonomousLearner(tmp_path, FakeClaude())._call_claude(SECRET))
    asyncio.run(_analyze_with_vision("aW1n", SECRET))
    asyncio.run(create_vision_analyzer(FakeClaude())("aW1n", SECRET))
    asyncio.run(summarize_clipboard())
    assert FakeClaude.calls == []


# --- voice -------------------------------------------------------------------------------------

@pytest.mark.parametrize("mode", MODES)
def test_speech_output_makes_no_cloud_call(config, monkeypatch, mode):
    from tanishi.voice.speaker import TanishiSpeaker

    edge = []
    monkeypatch.setitem(sys.modules, "edge_tts",
                        types.SimpleNamespace(Communicate=lambda *a, **k: edge.append(a)))
    monkeypatch.setitem(sys.modules, "pyttsx3", None)  # not installed: stay silent, do not go to the cloud
    speaker = TanishiSpeaker()
    assert speaker.backend == "openai"
    setattr(config, mode, True)
    asyncio.run(speaker.speak(SECRET))
    speaker.backend = "edge-tts"
    asyncio.run(speaker.speak(SECRET))
    assert FakeHttp.calls == [] and edge == []


@pytest.mark.parametrize("mode", MODES)
def test_speech_input_makes_no_cloud_call(config, monkeypatch, mode):
    monkeypatch.setitem(sys.modules, "numpy", types.SimpleNamespace(ndarray=object))  # not a core dependency
    monkeypatch.delitem(sys.modules, "tanishi.voice.listener", raising=False)
    from tanishi.voice.listener import TanishiListener

    recorded = []

    async def record(self):
        recorded.append(1)

    async def no_sleep(seconds):
        return None

    monkeypatch.setattr(TanishiListener, "_record_audio", record)
    listener = TanishiListener()
    assert listener.backend == "whisper"
    setattr(config, mode, True)
    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    assert asyncio.run(listener.listen_once()) is None
    assert recorded == [] and FakeHttp.calls == []
    monkeypatch.delitem(sys.modules, "tanishi.voice.listener", raising=False)


@pytest.mark.parametrize("mode", MODES)
def test_voice_mode_does_not_start(config, monkeypatch, mode):
    monkeypatch.setitem(sys.modules, "numpy", types.SimpleNamespace(ndarray=object))
    for name in ("tanishi.voice.listener", "tanishi.voice.pipeline"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    from tanishi.voice.pipeline import VoicePipeline

    turns = []

    async def one_turn(self):
        turns.append(1)
        self._running = False

    monkeypatch.setattr(VoicePipeline, "process_once", one_turn)
    pipeline = VoicePipeline.__new__(VoicePipeline)
    pipeline._fillers_cached = True
    setattr(config, mode, True)
    asyncio.run(pipeline.run_loop())
    assert turns == []
    for name in ("tanishi.voice.listener", "tanishi.voice.pipeline"):
        monkeypatch.delitem(sys.modules, name, raising=False)


@pytest.mark.parametrize("mode", MODES)
def test_realtime_voice_does_not_connect(config, monkeypatch, mode):
    monkeypatch.setitem(sys.modules, "numpy", types.SimpleNamespace(ndarray=object))
    dialled = []

    async def connect(*args, **kwargs):
        dialled.append(args)
        raise ConnectionError("no network in tests")

    monkeypatch.setitem(sys.modules, "websockets", types.SimpleNamespace(connect=connect))
    from tanishi.voice.realtime import RealtimeVoicePipeline

    pipeline = RealtimeVoicePipeline()
    setattr(config, mode, True)
    with pytest.raises(RuntimeError):
        asyncio.run(pipeline.connect())
    assert dialled == []


@pytest.mark.parametrize("mode", MODES)
def test_proactive_speech_makes_no_cloud_call(config, monkeypatch, mode):
    import dotenv

    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: False)  # its import would load the real .env
    from tanishi.proactive import proactive_speak

    monkeypatch.setattr(proactive_speak, "OPENAI_KEY", "fake-key")
    setattr(config, mode, True)
    assert proactive_speak._openai_tts_to_file(SECRET) is None
    assert FakeHttp.calls == []


@pytest.mark.parametrize("mode", MODES)
def test_wake_word_does_not_record_or_transcribe(config, monkeypatch, mode):
    import dotenv

    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: False)
    from tanishi.proactive import proactive_speak, wake_word

    said, recorded = [], []
    monkeypatch.setattr(proactive_speak, "speak_raw", said.append)
    monkeypatch.setattr(wake_word, "_record_utterance", lambda *a, **k: recorded.append(1) or b"")
    monkeypatch.setitem(sys.modules, "speech_recognition", types.SimpleNamespace())
    setattr(config, mode, True)
    wake_word._on_wake_default(None, types.SimpleNamespace(sample_rate=16000))
    assert recorded == []
