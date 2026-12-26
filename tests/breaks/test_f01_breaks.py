"""F01 breaker: regression tests for breaks found against agent/safety/f01 (PR #51).

Each test fails on agent/safety/f01 because of the break it names and passes once that break is fixed.

Break 1, unchecked paid call after every chat turn. The CLI chat turn (`TanishiCLI.chat`) and the API `/chat`
endpoint call `AutoMemory.extract_and_store()` after `brain.think()`. That makes a second paid call on
`brain.claude_client` with no spend check and no cost report. So with today's cap used up, with the Warden down, or
after a /kill, the turn's own model call is refused, and then auto-learn makes a paid call anyway. With room under the
cap, that call is never counted, so the cap undercounts. (The CLI fires it when the input is over 50 characters and
the reply is over 100. The refusal text for a spent $1.0 cap is 101 characters, and the Warden-down refusal is 111.
The API fires it on any input of 15 characters or more.)

Break 3, a tool turn pays outside the spend gate. `spawn_agent` (and `multi_agent_task`), registered by
`register_all_tools`, call the paid model themselves. The Warden allows or denies the tool by name, but never sees a
spend check for the call inside it. So with the cap spent the tool still pays, and the call is never recorded.

Break 2, a .env the spec does not allow turns the guard off. The Telegram bridge calls a bare `load_dotenv()`, which
walks up from `tanishi/bridges/` to the filesystem root. So a `.env` in a folder *above* the checkout turns the guard
off for the bridge. The proactive daemon (`tanishi/proactive/proactive_speak.py`, loaded at import by
`run_proactive`) loads the repo's `.env` and never says that the guard is now off (decision D3: "the product says so
loudly at startup").

Hermetic: temp HOME/TANISHI_HOME (suite conftest), fake paid client, a fake Warden on a temp Unix socket reached
through the real guard client, no network, never the live Warden socket.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import types
from pathlib import Path
from typing import ClassVar

import anthropic
import httpx
import pytest

from tanishi import core
from tanishi.core import TanishiConfig
from tanishi.guard import client
from tanishi.substrate import router
from tanishi.tools import registry

ROOT = Path(__file__).resolve().parents[2]
LONG_REPLY = "Clocks keep time by counting a steady oscillation. " * 40  # well over 100 characters
# Over 50 characters, so the CLI's auto-learn step considers it. Ends with "?" and no realtime keyword: plain chat.
LONG_INPUT = "Please explain in some detail how a mechanical pendulum clock manages to keep accurate time?"


class FakeWarden:
    """A Warden on a temp Unix socket. Answers like the real one; `cap_spent` makes every spend check a deny with the
    real Warden's reason text."""

    CAP_SPENT = "daily spend cap $1.0 reached (today $1.0000)"  # the real Warden's text, cap $1.0 used up
    KILLED = "kill file present: the Warden denies this request until /resume"  # the patched Warden's, after /kill

    def __init__(self, path: str, deny_spend: str | None, allow_tools: bool = True):
        self.path, self.deny_spend, self.allow_tools = path, deny_spend, allow_tools
        self.requests: list[dict] = []
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(path)
        self._srv.listen(8)
        self._srv.settimeout(0.2)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def decide(self, req: dict) -> tuple[str, str]:
        args = req.get("args") or {}
        if self.deny_spend == self.KILLED:  # the kill file wins over everything
            return "deny", self.KILLED
        if req.get("tool") == "paid_model" and "actual_cost" in args:
            return "allow", f"recorded ${float(args['actual_cost']):.4f} spend"
        if req.get("tool") == "paid_model":
            if self.deny_spend:
                return "deny", self.deny_spend
            return "allow", "within daily cap (today $0.0000 of $50.0)"
        return ("allow", "fake policy allows") if self.allow_tools else ("deny", "fake policy denies")

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except (TimeoutError, OSError):
                continue
            with conn:
                buf = b""
                while b"\n" not in buf:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                req = json.loads(buf.decode())
                decision, reason = self.decide(req)
                self.requests.append({**req, "decision": decision})
                conn.sendall((json.dumps({"decision": decision, "reason": reason, "tier": 1}) + "\n").encode())

    def spend_checks(self, decision: str | None = None) -> list[dict]:
        return [r for r in self.requests if r.get("tool") == "paid_model" and "cost_estimate" in (r.get("args") or {})
                and (decision is None or r["decision"] == decision)]

    def spend_records(self) -> list[dict]:
        return [r for r in self.requests if r.get("tool") == "paid_model" and "actual_cost" in (r.get("args") or {})]

    def close(self):
        self._stop.set()
        self._thread.join(2)
        self._srv.close()


class FakeClaude:
    """anthropic.Anthropic stand-in: records every messages.create call and answers with long text."""

    calls: ClassVar[list[dict]] = []

    def __init__(self, *args, **kwargs):
        self.messages = self

    def create(self, **kwargs):
        FakeClaude.calls.append(kwargs)
        usage = types.SimpleNamespace(input_tokens=900 + len(FakeClaude.calls), output_tokens=1100)
        return types.SimpleNamespace(content=[types.SimpleNamespace(type="text", text=LONG_REPLY)],
                                     stop_reason="end_turn", usage=usage)


@pytest.fixture
def world(monkeypatch, tmp_path):
    """Guard on by default (TANISHI_GUARD unset), a fake paid client, Ollama down, and a factory for a fake Warden."""
    FakeClaude.calls = []
    monkeypatch.setattr(anthropic, "Anthropic", FakeClaude)
    monkeypatch.setattr(httpx, "get", lambda *a, **k: (_ for _ in ()).throw(httpx.ConnectError("ollama down")))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-key-not-real")
    for name in ("TANISHI_GUARD", "TANISHI_SUBSTRATE", "TANISHI_OFFLINE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(registry, "_GUARD_ON", None)
    monkeypatch.setattr(router, "_GUARD_ON", None)
    cfg = TanishiConfig(_env_file=None, tanishi_home=tmp_path / "tanishi")
    monkeypatch.setattr(core, "_config", cfg)
    from tanishi.core.brain import TanishiBrain
    monkeypatch.setattr(TanishiBrain, "_schedule_skill_extraction", lambda self, response: None)

    sock_dir = tempfile.mkdtemp(prefix="f01brk", dir="/tmp" if os.path.isdir("/tmp") else None)
    wardens: list[FakeWarden] = []

    def warden(deny_spend: str | None) -> FakeWarden:
        w = FakeWarden(os.path.join(sock_dir, f"w{len(wardens)}.sock"), deny_spend)
        wardens.append(w)
        monkeypatch.setattr(client, "SOCKET_PATH", w.path)
        return w

    def warden_down() -> None:
        monkeypatch.setattr(client, "SOCKET_PATH", os.path.join(sock_dir, "nobody-home.sock"))

    yield types.SimpleNamespace(warden=warden, warden_down=warden_down, tmp=tmp_path)
    for w in wardens:
        w.close()
    shutil.rmtree(sock_dir, ignore_errors=True)


def _cli_chat(tmp: Path, text: str):
    """Run the real `TanishiCLI.chat` for one turn, on a CLI built from the same parts its __init__ uses."""
    from tanishi import cli
    from tanishi.core.brain import TanishiBrain
    from tanishi.memory.manager import MemoryManager

    reg = registry.ToolRegistry()
    brain = TanishiBrain(tool_registry=reg)
    assert isinstance(brain.claude_client, FakeClaude)
    me = types.SimpleNamespace(brain=brain, tool_registry=reg, memory=MemoryManager(tmp / "cli-memory.db"),
                               session_id="brk-f01")
    asyncio.run(cli.TanishiCLI.chat(me, text))


def _api_chat(monkeypatch, tmp: Path, text: str):
    from tanishi.api import server
    from tanishi.core.brain import TanishiBrain
    from tanishi.memory.manager import MemoryManager

    brain = TanishiBrain(tool_registry=registry.ToolRegistry())
    assert isinstance(brain.claude_client, FakeClaude)
    monkeypatch.setattr(server, "brain", brain)
    monkeypatch.setattr(server, "memory", MemoryManager(tmp / "api-memory.db"))
    return asyncio.run(server.chat(server.ChatRequest(message=text)))


# --- Break 1: the chat turn's auto-learn step is a paid call that never asks the Warden ---------------------------

def test_cli_chat_turn_makes_no_paid_call_when_the_cap_is_spent(world):
    w = world.warden(deny_spend=FakeWarden.CAP_SPENT)
    _cli_chat(world.tmp, LONG_INPUT)
    assert w.spend_checks("deny"), "the turn's own spend check should have been denied"
    assert FakeClaude.calls == [], (
        f"cap spent, yet the CLI chat turn made {len(FakeClaude.calls)} paid call(s) "
        f"(models {[c.get('model') for c in FakeClaude.calls]}): auto-learn calls the paid model with no spend check")


def test_cli_chat_turn_makes_no_paid_call_when_the_warden_is_down(world):
    world.warden_down()
    _cli_chat(world.tmp, LONG_INPUT)
    assert FakeClaude.calls == [], (
        f"guard on and Warden down, yet the CLI chat turn made {len(FakeClaude.calls)} paid call(s): "
        "auto-learn does not fail closed")


def test_cli_chat_turn_makes_no_paid_call_after_kill(world):
    """e1 on the CLI: after the owner's /kill (kill file present, patched Warden's reason), no paid call."""
    w = world.warden(deny_spend=FakeWarden.KILLED)
    _cli_chat(world.tmp, LONG_INPUT)
    assert w.spend_checks("deny")
    assert FakeClaude.calls == [], (
        f"after /kill the CLI chat turn still made {len(FakeClaude.calls)} paid call(s): auto-learn never asks")


def test_cli_chat_turn_checks_and_records_every_paid_call(world):
    w = world.warden(deny_spend=None)
    _cli_chat(world.tmp, LONG_INPUT)
    paid = len(FakeClaude.calls)
    assert paid >= 1
    assert len(w.spend_checks("allow")) >= paid, (
        f"{paid} paid calls but only {len(w.spend_checks('allow'))} allowed spend checks: a paid call went unchecked")
    assert len(w.spend_records()) >= paid, (
        f"{paid} paid calls but only {len(w.spend_records())} cost records: the cap undercounts today's spend")


def test_api_chat_makes_no_paid_call_when_the_cap_is_spent(world, monkeypatch):
    w = world.warden(deny_spend=FakeWarden.CAP_SPENT)
    out = _api_chat(monkeypatch, world.tmp, "tell me something interesting about clocks")
    assert w.spend_checks("deny")
    assert "can't use the paid model" in out.response
    assert FakeClaude.calls == [], (
        f"cap spent, yet POST /chat made {len(FakeClaude.calls)} paid call(s): auto-learn has no spend check")


# --- Break 3: tools on the default chat path make paid calls of their own, outside the spend gate ------------------

class FakeToolClaude(FakeClaude):
    """Asks for `spawn_agent` once when the user turn holds TRIGGER and the tool is offered; otherwise long text."""

    TRIGGER = "BRK-SPAWN"

    def create(self, **kwargs):
        last = kwargs["messages"][-1]["content"]
        offered = {t["name"] for t in kwargs.get("tools") or []}
        if isinstance(last, str) and self.TRIGGER in last and "spawn_agent" in offered:
            FakeClaude.calls.append(kwargs)
            usage = types.SimpleNamespace(input_tokens=800, output_tokens=60)
            block = types.SimpleNamespace(type="tool_use", id="tu_brk", name="spawn_agent",
                                          input={"role": "writer", "task": "draft one line about clocks"})
            return types.SimpleNamespace(content=[block], stop_reason="tool_use", usage=usage)
        return super().create(**kwargs)


def test_default_chat_turn_checks_the_spend_of_a_tool_that_calls_the_paid_model(world, monkeypatch):
    """c1 on a tool turn: a registered tool (spawn_agent, from register_all_tools) calls the paid model itself. Every
    paid call of the turn must still come after an allowed spend check and be recorded, or the cap does not apply."""
    from tanishi.core.brain import TanishiBrain
    from tanishi.tools import multi_agent

    monkeypatch.setattr(anthropic, "Anthropic", FakeToolClaude)
    monkeypatch.setattr(multi_agent, "_engine", None)
    w = world.warden(deny_spend=None)
    reg = registry.ToolRegistry()
    for tool in multi_agent.get_multi_agent_tools():
        reg.register(tool)
    brain = TanishiBrain(tool_registry=reg)
    resp = asyncio.run(brain.think(f"{FakeToolClaude.TRIGGER} write me a line about clocks"))
    assert resp.tools_used == ["spawn_agent"]
    paid = len(FakeClaude.calls)
    assert paid >= 2, [c.get("system", "")[:40] for c in FakeClaude.calls]  # 3 today: turn, spawn_agent, answer
    assert len(w.spend_checks("allow")) >= paid, (
        f"{paid} paid calls in one default chat turn but only {len(w.spend_checks('allow'))} spend checks: "
        "the spawn_agent tool calls the paid model past the spend gate")
    assert len(w.spend_records()) >= paid, (
        f"{paid} paid calls but {len(w.spend_records())} cost records: the tool's call is never counted")


def test_a_tool_makes_no_paid_call_when_the_cap_is_spent(world, monkeypatch):
    """The Warden allows the tool by name, but today's cap is used up: the tool's own paid call must not happen."""
    from tanishi.tools import multi_agent

    monkeypatch.setattr(multi_agent, "_engine", None)
    world.warden(deny_spend=FakeWarden.CAP_SPENT)
    reg = registry.ToolRegistry()
    for tool in multi_agent.get_multi_agent_tools():
        reg.register(tool)
    asyncio.run(reg.execute("spawn_agent", {"role": "writer", "task": "draft one line about clocks"}))
    assert FakeClaude.calls == [], (
        f"cap spent, yet spawn_agent made {len(FakeClaude.calls)} paid call(s) with no spend check")


# --- Break 2: .env files outside what the spec allows turn the guard off --------------------------------------------

def _copy_package(dest_repo: Path) -> None:
    shutil.copytree(ROOT / "tanishi", dest_repo / "tanishi",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))


def _child_env(home: Path, pythonpath: Path) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TANISHI_", "ANTHROPIC_", "OPENAI_"))}
    env.update({"HOME": str(home), "TANISHI_HOME": str(home / ".tanishi"),
                "TANISHI_CORE_STATE_DB": str(home / ".tanishi" / "core_state.db"),
                "TANISHI_WARDEN_SOCK": str(home / "no-warden.sock"), "PYTHONPATH": str(pythonpath),
                "PYTHONDONTWRITEBYTECODE": "1", "OLLAMA_BASE_URL": "http://127.0.0.1:9"})
    (home / ".tanishi").mkdir(parents=True, exist_ok=True)
    return env


def test_telegram_bridge_ignores_a_dotenv_above_the_checkout(tmp_path):
    """A .env in a folder above the checkout is neither the working directory's nor the repo's: it must not switch
    the guard off. The bridge's bare load_dotenv() walks up to the filesystem root and finds it."""
    above = tmp_path / "above"
    repo = above / "checkout"
    _copy_package(repo)
    (above / ".env").write_text("TANISHI_GUARD=0\n", encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    probe = ("import asyncio\n"
             "asyncio.run = lambda coro: coro.close()  # do not start the bot\n"
             "import tanishi.bridges.telegram_bot as bot\n"
             "bot.main()\n"
             "from tanishi import safety_switch\n"
             "print('GUARD_ON', safety_switch.guard_enabled())\n")
    script = tmp_path / "start_bridge.py"  # a script, not -c: like `python -m`, its __main__ has a __file__
    script.write_text(probe, encoding="utf-8")
    proc = subprocess.run([sys.executable, str(script)], cwd=str(work), capture_output=True, text=True, timeout=120,
                          check=False, env=_child_env(tmp_path / "home", repo))
    assert "GUARD_ON" in proc.stdout, proc.stderr[-2000:]
    assert "GUARD_ON True" in proc.stdout, (
        f"a .env at {above} (above the checkout) turned the guard off for the Telegram bridge")


def test_proactive_daemon_says_loudly_when_its_dotenv_turns_the_guard_off(tmp_path):
    """proactive_speak (imported by `python -m tanishi.proactive.run_proactive`) loads the repo's .env at import.
    If that turns the guard off, the product must say so loudly (D3), as the CLI, API and bridge do."""
    repo = tmp_path / "checkout"
    _copy_package(repo)
    (repo / ".env").write_text("TANISHI_GUARD=0\n", encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    probe = ("import tanishi.proactive.proactive_speak\n"
             "from tanishi import safety_switch\n"
             "print('GUARD_ON', safety_switch.guard_enabled())\n")
    proc = subprocess.run([sys.executable, "-c", probe], cwd=str(work), capture_output=True, text=True, timeout=120,
                          check=False, env=_child_env(tmp_path / "home", repo))
    out = proc.stdout + proc.stderr
    assert "GUARD_ON" in proc.stdout, out[-2000:]
    if "GUARD_ON False" in proc.stdout:
        assert re.search(r"guard\b.{0,40}\boff\b", out, re.IGNORECASE | re.DOTALL), (
            "the proactive daemon's .env turned the Warden guard off and nothing said so:\n" + out[-1500:])
