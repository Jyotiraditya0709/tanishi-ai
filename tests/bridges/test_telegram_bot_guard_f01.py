"""tanishi.bridges.telegram_bot (F01): the message handler never auto-learns from a failed or refused turn.

`run_telegram_bot()` is started with stand-ins for the Telegram application, the brain, the memory and the tools;
it stops at `app.initialize()`, after registering its handlers. The text handler is then called with a fake update.
Nothing reaches Telegram, a model or a database."""
from __future__ import annotations

import asyncio
import types

import pytest

pytest.importorskip("telegram.ext", reason="python-telegram-bot is not installed (CI does not install it)")
import telegram.ext

import tanishi.core.brain as brain_mod
import tanishi.memory.manager as manager_mod
import tanishi.tools as tools_pkg
import tanishi.tools.registry as registry_mod
from tanishi.bridges import telegram_bot
from tanishi.core.brain import BrainResponse
from tanishi.memory import auto_learn


class _Stop(Exception):
    pass


class _App:
    def __init__(self):
        self.handlers = []

    def add_handler(self, handler):
        self.handlers.append(handler)

    async def initialize(self):
        raise _Stop


class _Builder:
    def __init__(self, app):
        self.app = app

    def token(self, token):
        return self

    def build(self):
        return self.app


class _Memory:
    def __init__(self, *args, **kwargs):
        pass

    def build_core_context(self):
        return ""

    def log_message(self, *args, **kwargs):
        pass


class _Registry:
    def __init__(self):
        self.tools = {}

    def set_approval_callback(self, cb):
        pass


class _Message:
    def __init__(self, text):
        self.text = text
        self.replies = []
        self.chat = types.SimpleNamespace(send_action=self._action)

    async def _action(self, action):
        pass

    async def reply_text(self, text, **kwargs):
        self.replies.append(text)


@pytest.fixture
def handle(monkeypatch):
    learned: list = []
    reply: dict = {}

    class AutoMemory:
        def __init__(self, memory, client=None, local_chat=None):
            pass

        async def extract_and_store(self, user_input, content):
            learned.append((user_input, content))
            return []

    class Brain:
        local_model_reply = None
        claude_client = object()

        def __init__(self, *args, **kwargs):
            pass

        def load_session_history(self, *args, **kwargs):
            return 0

        def get_status(self):
            return {"claude": "offline"}

        async def think(self, **kwargs):
            return reply["response"]

    app = _App()
    monkeypatch.setattr(telegram.ext.Application, "builder", staticmethod(lambda: _Builder(app)))
    monkeypatch.setattr(brain_mod, "TanishiBrain", Brain)
    monkeypatch.setattr(manager_mod, "MemoryManager", _Memory)
    monkeypatch.setattr(registry_mod, "ToolRegistry", _Registry)
    monkeypatch.setattr(tools_pkg, "register_all_tools", lambda brain, registry: None)
    monkeypatch.setattr(auto_learn, "AutoMemory", AutoMemory)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake-token")
    monkeypatch.delenv("TELEGRAM_ALLOWED_IDS", raising=False)
    with pytest.raises(_Stop):
        asyncio.run(telegram_bot.run_telegram_bot())
    text_handler = next(h for h in app.handlers if isinstance(h, telegram.ext.MessageHandler))

    def send(response, text="tell me about clocks"):
        reply["response"] = response
        message = _Message(text)
        update = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=1), message=message,
                                       effective_chat=types.SimpleNamespace(id=1))
        asyncio.run(text_handler.callback(update, types.SimpleNamespace(bot=None)))
        assert message.replies == [response.content]
        return list(learned)

    return send


def test_a_turn_that_did_not_fail_is_learned_from(handle):
    assert handle(BrainResponse(content="a pendulum swings", model_used="claude (x)")) == [
        ("tell me about clocks", "a pendulum swings")]


def test_a_refused_turn_is_never_learned_from(handle):
    refused = BrainResponse(content="I can't use the paid model right now: cap.", model_used="claude (x)",
                            error="Paid model call not allowed: cap")
    assert handle(refused) == []
