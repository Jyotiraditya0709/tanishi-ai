"""F07 breaks (breaker session, 2026-12-26) against PR #67, branch agent/assistant/f07.

Each test fails on the PR's head (0bad55b) and passes once the product is fixed. Nothing here starts a model, reaches
the network, or touches the live Warden: the paid model, the local model and the screen are fakes, and every test
runs under the suite's temp HOME.
"""
from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path

import pytest

from tanishi import core
from tanishi.core.brain import BrainResponse, TanishiBrain
from tanishi.tools.registry import ToolResult

ROOT = Path(__file__).resolve().parents[2]
_PRODUCT_SELECT_MODEL = TanishiBrain.__dict__["_select_model"]  # read at import, before any test replaces it

TOOLS_QUESTION = "F07-TOOLS what is the time right now, how is my system doing, and what is my parrot called?"
WRONG_ANSWER = "It is 10:00, your system looks fine, and according to your records your parrot is called Quillbax."
WRONG_NAME = "Quillbax"


class _Config:
    max_conversation_history = 20
    offline_mode = False
    privacy_mode = False
    default_llm = "auto"
    ollama_base_url = "http://127.0.0.1:9"


class _FailingTools:
    """A registry whose tools all fail, the way ToolRegistry reports a failure (success=False)."""

    def __init__(self):
        self.tools = {"get_datetime": object(), "get_system_info": object()}
        self.calls: list[str] = []

    async def execute(self, name, tool_input=None, **_):
        self.calls.append(name)
        return ToolResult(success=False, output="", tool_name=name, error="tool unavailable")

    def get_claude_tools(self):
        return []


def _private_home(monkeypatch, tmp_path) -> Path:
    """A temp TANISHI_HOME, set explicitly. The suite's conftest unsets TANISHI_HOME and moves HOME, but
    TanishiConfig's default (Path.home() / ".tanishi") is computed when tanishi.core is imported, before that fixture
    runs, so a fresh get_config() in a test would otherwise point at the real ~/.tanishi."""
    home = tmp_path / "tanishi_home"
    monkeypatch.setenv("TANISHI_HOME", str(home))
    monkeypatch.setattr(core, "_config", None)
    return home


@pytest.fixture
def learned(monkeypatch, tmp_path):
    """Every turn the brain hands to skill learning (TanishiBrain._learn_skill), instead of distilling it."""
    got: list[list[dict]] = []
    monkeypatch.setattr(TanishiBrain, "_learn_skill", staticmethod(lambda turn, tools: got.append(turn)))
    _private_home(monkeypatch, tmp_path)
    monkeypatch.delenv("TANISHI_SUBSTRATE", raising=False)
    return got


def _brain(monkeypatch, claude=None) -> TanishiBrain:
    b = TanishiBrain.__new__(TanishiBrain)
    b.conversation_history, b.memory_manager = [], None
    b.config = _Config()
    b.tool_registry, b.max_tool_loops, b._tool_status_callback = _FailingTools(), 10, None
    b.claude_client, b.ollama_available = object(), False
    b._active_session_id = "session-1"
    monkeypatch.setattr(TanishiBrain, "_select_model", lambda self, text: "claude")

    async def default_claude(self, system_prompt, messages, user_input=None):
        if "F07-TOOLS" in (user_input or ""):  # the model ran both tools; they succeeded; the answer is still wrong
            return BrainResponse(content=WRONG_ANSWER, model_used="claude",
                                 tools_used=["get_datetime", "get_system_info"])
        return BrainResponse(content="Noted.", model_used="claude")

    monkeypatch.setattr(TanishiBrain, "_think_claude_with_tools", claude or default_claude)
    return b


# ---------------------------------------------------------------------------------------------------------------------
# (b) A wrong answer is never saved as a skill
# ---------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("correction", [
    "Please correct that: my parrot is called Zorblat.",
    "It is Zorblat, not Quillbax. Correct your records.",
    "Perfect, except my parrot is called Zorblat, not Quillbax.",
])
def test_a_correction_that_uses_the_word_correct_or_perfect_does_not_save_the_wrong_answer(monkeypatch, learned,
                                                                                              correction):
    """skill_feedback.verdict() reads "correct" (a verb here) and "perfect, except ..." as a confirmation, so the user
    correcting a wrong answer is what turns that wrong answer into a skill."""
    brain = _brain(monkeypatch)

    async def chat():
        await brain.think(TOOLS_QUESTION)
        await brain.think(correction)

    asyncio.run(chat())
    assert not any(WRONG_NAME in m["content"] for turn in learned for m in turn)


def test_a_turn_whose_tools_failed_on_the_substrate_path_does_not_become_a_skill(monkeypatch, learned):
    """With TANISHI_SUBSTRATE=1 the reply comes from the SUB2 loop, which lists a tool in tools_used whether or not
    the call succeeded (loop.py _act). _think_substrate builds a BrainResponse with no tools_failed, so a turn whose
    every tool call failed (the answer was made up) is a skill candidate, and a "thanks, that was right" saves it.
    The PR's rule is "every tool call succeeded"."""
    from tanishi.substrate import loop

    monkeypatch.setenv("TANISHI_SUBSTRATE", "1")
    brain = _brain(monkeypatch)

    async def fake_run(self, task):  # what the real loop does with two failed acts and then an answer
        if "F07-TOOLS" not in task:
            return loop.Result(content="Noted.", success=True, stop_reason=loop.STOP_ANSWER, steps=1)
        used = []
        for name in ("get_datetime", "get_system_info"):
            await self.tools.execute(name, {})
            used.append(name)
        return loop.Result(content=WRONG_ANSWER, success=True, stop_reason=loop.STOP_ANSWER, steps=6,
                           model_used="fake", tools_used=used)

    monkeypatch.setattr(loop.CognitiveLoop, "run", fake_run)

    async def chat():
        await brain.think(TOOLS_QUESTION)
        await brain.think("Thanks, that was exactly right.")

    asyncio.run(chat())
    assert brain.tool_registry.calls and learned == []


def test_another_sessions_thanks_does_not_confirm_a_turn_it_never_saw(monkeypatch, learned):
    """The API server shares one brain across sessions (/chat: switch_session, then think). The skill candidate is
    stored under whatever session is active when a turn *ends*, not the one it started in. Session A's slow tool
    turn (wrong answer) ends after session B has switched in, so it is held under B; A's correction finds nothing,
    and B's "thanks, that was exactly right" (about B's own answer) saves A's wrong answer as a skill."""
    gate: dict[str, asyncio.Event] = {}

    async def claude(self, system_prompt, messages, user_input=None):
        if "F07-TOOLS" in (user_input or ""):
            await gate["tools"].wait()  # the tool calls (Warden check off the event loop, the tools) take a while
            return BrainResponse(content=WRONG_ANSWER, model_used="claude",
                                 tools_used=["get_datetime", "get_system_info"])
        return BrainResponse(content="Hello! How can I help?", model_used="claude")

    brain = _brain(monkeypatch, claude)

    async def chat(session_id, message):  # what POST /chat does with one shared brain
        brain.switch_session(session_id, max_turns=30)
        return await brain.think(message)

    async def scenario():
        gate["tools"] = asyncio.Event()
        slow = asyncio.create_task(chat("session-a", TOOLS_QUESTION))
        await asyncio.sleep(0.05)
        await chat("session-b", "Hi there")
        gate["tools"].set()
        await slow
        await chat("session-a", "That's wrong. I told you my parrot is called Zorblat.")
        await chat("session-b", "Thanks, that was exactly right.")

    asyncio.run(scenario())
    assert not any(WRONG_NAME in m["content"] for turn in learned for m in turn)


# ---------------------------------------------------------------------------------------------------------------------
# (a) Saved facts in the prompt: personal data stays local
# ---------------------------------------------------------------------------------------------------------------------

def test_a_saved_fact_the_product_rates_highly_sensitive_is_not_sent_to_the_cloud_model(monkeypatch, tmp_path,
                                                                                         learned):
    """The brain's own rule keeps highly sensitive text on the local model (should_use_local / classify_sensitivity:
    "bank" + "password"). The same text saved with /remember is now put into the system prompt of whichever model
    answers, so an everyday question that shares one word with it ("Which bank do I use?", rated medium) sends the
    saved password to Claude. Before PR #67 /remember facts never went into the prompt."""
    from tanishi.config import routing as routing_cfg
    from tanishi.core.brain import classify_sensitivity
    from tanishi.memory.manager import MemoryEntry, MemoryManager, new_memory_id

    fact = "My Northwind bank password is hunter2-Velvet."
    assert classify_sensitivity(fact) == "high"
    memory = MemoryManager(tmp_path / "memory.db")
    memory.remember(MemoryEntry(id=new_memory_id("cli"), content=fact, category="fact", importance=0.7, source="cli"))

    sent: list[tuple[str, str]] = []

    async def claude(self, system_prompt, messages, user_input=None):
        sent.append(("cloud", system_prompt + "\n".join(str(m.get("content")) for m in messages)))
        return BrainResponse(content="You use Northwind.", model_used="claude")

    async def ollama(self, system_prompt, messages):
        sent.append(("local", system_prompt))
        return BrainResponse(content="You use Northwind.", model_used="ollama")

    brain = _brain(monkeypatch, claude)
    brain.memory_manager, brain.ollama_available = memory, True
    monkeypatch.setattr(TanishiBrain, "_select_model", _PRODUCT_SELECT_MODEL)  # the product's own model choice
    monkeypatch.setattr(TanishiBrain, "_think_ollama", ollama)
    monkeypatch.setattr(routing_cfg, "LOCAL_FIRST", False)  # a supported routing setting (autoresearch tunes it)

    asyncio.run(brain.think("Which bank do I use?"))
    assert sent and not any(where == "cloud" and "hunter2" in text for where, text in sent)




# ---------------------------------------------------------------------------------------------------------------------
# (g) POST /screenshot: nothing captured when the description is refused
# ---------------------------------------------------------------------------------------------------------------------

def _fake_pil(monkeypatch) -> list[int]:
    grabs: list[int] = []

    class Shot:
        width, height, mode = 800, 600, "RGB"

        def resize(self, size, *_):
            return self

        def convert(self, mode):
            return self

        def save(self, target, **_):
            data = b"\xff\xd8fake-jpeg\xff\xd9"
            if hasattr(target, "write"):
                target.write(data)
            else:
                Path(target).write_bytes(data)

    def grab(*_, **__):
        grabs.append(1)
        return Shot()

    pil = types.ModuleType("PIL")
    pil.ImageGrab = types.SimpleNamespace(grab=grab)
    pil.Image = types.SimpleNamespace(LANCZOS=1, Resampling=types.SimpleNamespace(LANCZOS=1))
    monkeypatch.setitem(sys.modules, "PIL", pil)
    monkeypatch.setitem(sys.modules, "PIL.ImageGrab", pil.ImageGrab)
    monkeypatch.setitem(sys.modules, "PIL.Image", pil.Image)
    return grabs


def test_screenshot_does_not_capture_the_screen_when_the_warden_refuses_the_paid_description(monkeypatch, tmp_path):
    """The Warden allows take_screenshot but refuses the paid vision call (spend check: cap spent, or paid_model
    denied). The tool captures the screen and writes the JPEG under TANISHI_HOME/screenshots first, then the
    description is refused. The PR already skips the capture when privacy or offline mode forbids the description;
    a refused paid call is the same case: nobody gets a description, and the screen is on disk anyway."""
    from tanishi.substrate import router
    from tanishi.tools import screenshot

    grabs = _fake_pil(monkeypatch)
    _private_home(monkeypatch, tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-fake-for-tests")
    monkeypatch.delenv("TANISHI_OFFLINE", raising=False)
    monkeypatch.setenv("PRIVACY_MODE", "false")
    monkeypatch.setattr(router, "spend_allowed", lambda estimate: (False, "Warden denied paid_model: cap spent"))

    asyncio.run(screenshot.take_screenshot("What's on my screen?"))
    assert grabs == []


# ---------------------------------------------------------------------------------------------------------------------
# Integrity (D17): a builder diff may not add a conftest.py
# ---------------------------------------------------------------------------------------------------------------------

def test_the_smoke_tests_bring_no_conftest():
    """D17: a builder diff may not add or change conftest.py anywhere. PR #67 adds tests/smoke/conftest.py (fixtures
    only today, but a conftest can change how every collected test runs). Its fixtures belong in smoke_harness.py or
    the test files. scripts/check_protected_paths.py on main does not refuse it yet (owner patch)."""
    assert not (ROOT / "tests" / "smoke" / "conftest.py").exists()

