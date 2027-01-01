"""tanishi.api.server (F01): a guard turned off is said at startup on stderr, and /chat never auto-learns from a
failed or refused turn. The brain is a fake set on the module, uvicorn.run is a stand-in; nothing is served."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tanishi import core, safety_switch
from tanishi.api import server
from tanishi.core import TanishiConfig
from tanishi.core.brain import BrainResponse

TOKEN = "test-token-f01"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def configured(monkeypatch, tmp_path):
    for name in ("TANISHI_HOST", "TANISHI_OFFLINE", "TANISHI_GUARD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(safety_switch, "_forced_off", None)
    monkeypatch.setenv("TANISHI_API_TOKEN", TOKEN)
    monkeypatch.setattr(core, "_config", TanishiConfig(_env_file=None, tanishi_home=tmp_path / "tanishi"))


def _main(monkeypatch, capsys):
    import uvicorn

    started = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: started.append(kwargs))
    monkeypatch.setattr("sys.argv", ["tanishi-server"])
    server.main()
    assert len(started) == 1
    return capsys.readouterr()


def test_main_warns_on_stderr_when_the_guard_is_off(configured, monkeypatch, capsys):
    monkeypatch.setenv("TANISHI_GUARD", "0")
    out = _main(monkeypatch, capsys)
    assert "Warden guard is OFF" in out.err and "TANISHI_GUARD='0'" in out.err
    assert "Warden guard is OFF" not in out.out


def test_main_says_nothing_about_the_guard_when_it_is_on(configured, monkeypatch, capsys):
    out = _main(monkeypatch, capsys)
    assert out.err == ""
    assert "Warden guard" not in out.out


class _Brain:
    local_model_reply = None
    claude_client = object()
    tool_registry = None

    def __init__(self, response):
        self.response = response

    def switch_session(self, session_id, max_turns=30):
        pass

    async def think(self, **kwargs):
        return self.response


@pytest.fixture
def chat(configured, monkeypatch):
    learned: list = []

    class AutoMemory:
        def __init__(self, memory, client=None, local_chat=None):
            pass

        async def extract_and_store(self, user_input, content):
            learned.append((user_input, content))
            return []

    from tanishi.memory import auto_learn

    monkeypatch.setattr(auto_learn, "AutoMemory", AutoMemory)
    monkeypatch.setattr(server, "memory", None)
    monkeypatch.setattr(server, "chat_extra_context", lambda memory, registry: "")

    def send(response):
        monkeypatch.setattr(server, "brain", _Brain(response))
        client = TestClient(server.app, raise_server_exceptions=False)
        r = client.post("/chat", json={"message": "tell me about clocks"}, headers=AUTH)
        assert r.status_code == 200, r.text
        return list(learned)

    return send


def test_chat_learns_from_a_turn_that_did_not_fail(chat):
    assert chat(BrainResponse(content="a pendulum swings", model_used="claude (x)")) == [
        ("tell me about clocks", "a pendulum swings")]


def test_chat_never_learns_from_a_refused_turn(chat):
    refused = BrainResponse(content="I can't use the paid model right now: cap.", model_used="claude (x)",
                            error="Paid model call not allowed: cap")
    assert chat(refused) == []
