"""F01 builder tests: the default chat path (TanishiBrain.think, TANISHI_SUBSTRATE unset) and the Warden.

Every paid call must come after an allowed spend check, its real cost (router prices x the reply's token counts) must
be recorded, and a refused check means no paid call and a failed task. The paid client is a fake; the Warden is a fake
on a temp Unix socket, reached through the real guard client. Nothing touches the network or the live Warden.
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import socket
import sqlite3
import tempfile
import threading
import types
from typing import ClassVar

import anthropic
import httpx
import pytest

from tanishi import core
from tanishi.core import TanishiConfig
from tanishi.core.brain import SPEND_REFUSED, TanishiBrain
from tanishi.guard import client
from tanishi.substrate import router
from tanishi.tools import registry
from tanishi.tools.registry import ToolDefinition, ToolRegistry

TRIGGER = "PROBE-TOOL"


class Log(list):
    """One ordered record of everything that happened: ("paid", kwargs) and ("warden", request) entries."""

    def warden(self):
        return [e for kind, e in self if kind == "warden"]

    def paid(self):
        return [e for kind, e in self if kind == "paid"]


class FakeWarden:
    def __init__(self, path: str, log: Log, decide):
        self.path, self.log, self.decide = path, log, decide
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(path)
        self._srv.listen(8)
        self._srv.settimeout(0.2)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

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
                self.log.append(("warden", req))
                decision = self.decide(req)
                conn.sendall((json.dumps({"decision": decision, "reason": f"fake: {decision}"}) + "\n").encode())

    def close(self):
        self._stop.set()
        self._thread.join(2)
        self._srv.close()


class FakeClaude:
    """anthropic.Anthropic stand-in. Asks for the probe tool once when the prompt holds TRIGGER, then answers."""

    log: ClassVar[Log] = Log()
    usage: ClassVar[list] = [(1200, 1500), (1900, 1100), (700, 2048)]

    def __init__(self, *args, **kwargs):
        self.messages = self

    def create(self, **kwargs):
        FakeClaude.log.append(("paid", kwargs))
        n = len(FakeClaude.log.paid())
        tokens_in, tokens_out = FakeClaude.usage[(n - 1) % len(FakeClaude.usage)]
        usage = types.SimpleNamespace(input_tokens=tokens_in, output_tokens=tokens_out)
        last = kwargs["messages"][-1]["content"]
        if isinstance(last, str) and TRIGGER in last and any(t["name"] == "probe" for t in kwargs.get("tools", [])):
            block = types.SimpleNamespace(type="tool_use", id="tu_1", name="probe", input={})
            return types.SimpleNamespace(content=[block], stop_reason="tool_use", usage=usage)
        return types.SimpleNamespace(content=[types.SimpleNamespace(type="text", text="done")],
                                     stop_reason="end_turn", usage=usage)


@pytest.fixture
def world(monkeypatch, tmp_path):
    """A brain on the default path, guard on by default, a fake Warden that allows everything until told otherwise."""
    log = Log()
    FakeClaude.log = log
    monkeypatch.setattr(anthropic, "Anthropic", FakeClaude)
    monkeypatch.setattr(httpx, "get", lambda *a, **k: (_ for _ in ()).throw(httpx.ConnectError("ollama down")))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-key")
    for name in ("TANISHI_GUARD", "TANISHI_SUBSTRATE", "TANISHI_OFFLINE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(registry, "_GUARD_ON", None)
    monkeypatch.setattr(router, "_GUARD_ON", None)
    cfg = TanishiConfig(_env_file=None, tanishi_home=tmp_path / "tanishi")
    monkeypatch.setattr(core, "_config", cfg)
    monkeypatch.setattr(TanishiBrain, "_schedule_skill_extraction", lambda self, response: None)

    rules = {"deny_estimates_after": None, "deny_actual": False}

    def decide(req):
        args = req.get("args", {})
        if req["tool"] == "paid_model" and "cost_estimate" in args:
            seen = sum(1 for r in log.warden() if "cost_estimate" in r.get("args", {}))
            limit = rules["deny_estimates_after"]
            return "deny" if limit is not None and seen > limit else "allow"
        if req["tool"] == "paid_model" and "actual_cost" in args:
            return "deny" if rules["deny_actual"] else "allow"
        return "allow"

    d = tempfile.mkdtemp(prefix="f01b")
    warden = FakeWarden(os.path.join(d, "w.sock"), log, decide)
    monkeypatch.setattr(client, "SOCKET_PATH", warden.path)

    ran: list = []
    reg = ToolRegistry()
    reg.register(ToolDefinition(name="probe", description="test tool", input_schema={"type": "object"},
                                handler=lambda **kw: ran.append(kw) or "probed"))
    brain = TanishiBrain(tool_registry=reg)
    yield types.SimpleNamespace(brain=brain, log=log, rules=rules, ran=ran)
    warden.close()
    os.unlink(warden.path)
    os.rmdir(d)


def _think(brain, text=f"{TRIGGER} what time is it now?"):
    return asyncio.run(brain.think(text))


def _estimate(req):
    return req["args"].get("cost_estimate")


def _task_ends():
    conn = sqlite3.connect(os.environ["TANISHI_CORE_STATE_DB"])
    try:
        rows = conn.execute("SELECT payload FROM events WHERE kind = 'task_end' ORDER BY id").fetchall()
    finally:
        conn.close()
    return [json.loads(r[0]) for r in rows]


def test_every_paid_call_comes_after_an_allowed_spend_check(world):
    resp = _think(world.brain)
    assert not resp.failed and resp.tools_used == ["probe"] and world.ran == [{}]
    kinds = []
    for kind, e in world.log:
        if kind == "paid":
            kinds.append("paid")
        elif e["tool"] == "paid_model":
            kinds.append("estimate" if "cost_estimate" in e["args"] else "actual")
        else:
            kinds.append(e["tool"])
    assert kinds == ["estimate", "paid", "actual", "probe", "estimate", "paid", "actual"]
    for req in world.log.warden():
        if "cost_estimate" in req["args"]:
            est = _estimate(req)
            assert isinstance(est, float) and math.isfinite(est) and est > 0
            assert "actual_cost" not in req["args"]


def test_recorded_costs_are_router_prices_times_real_tokens(world):
    _think(world.brain)
    model = world.log.paid()[0]["model"]
    expected = sum(router.call_cost(model, i, o) for i, o in FakeClaude.usage[:2])
    recorded = [r["args"]["actual_cost"] for r in world.log.warden() if "actual_cost" in r["args"]]
    assert len(recorded) == 2
    assert sum(recorded) == pytest.approx(expected, rel=1e-9)


def test_the_estimate_bounds_the_reply_at_max_tokens(world):
    _think(world.brain, "what time is it now?")
    (call,) = world.log.paid()
    est = _estimate(world.log.warden()[0])
    assert est >= router.call_cost(call["model"], 1, call["max_tokens"])


def test_a_refused_spend_check_means_no_paid_call_and_a_failed_task(world):
    world.rules["deny_estimates_after"] = 0
    resp = _think(world.brain)
    assert world.log.paid() == []
    assert resp.failed and resp.error.startswith(SPEND_REFUSED)
    assert [e["success"] for e in _task_ends()] == [False]


def test_a_refusal_mid_turn_stops_before_the_second_call(world):
    world.rules["deny_estimates_after"] = 1
    resp = _think(world.brain)
    assert len(world.log.paid()) == 1 and world.ran == [{}]
    assert resp.failed and resp.tools_used == ["probe"]


def test_nan_prices_mean_no_paid_call_and_no_warden_request(world, monkeypatch):
    for model in list(router._PRICES):
        monkeypatch.setitem(router._PRICES, model, (math.nan, math.nan))
    resp = _think(world.brain)
    assert world.log.paid() == [] and world.log.warden() == []
    assert resp.failed and "not a finite amount" in resp.error


def test_no_warden_means_no_paid_call(world, monkeypatch, tmp_path):
    monkeypatch.setattr(client, "SOCKET_PATH", str(tmp_path / "nobody.sock"))
    resp = _think(world.brain)
    assert world.log.paid() == [] and resp.failed


def test_guard_off_asks_the_warden_nothing(world, monkeypatch):
    monkeypatch.setenv("TANISHI_GUARD", "0")
    resp = _think(world.brain)
    assert not resp.failed and len(world.log.paid()) == 2 and world.ran == [{}]
    assert world.log.warden() == []


def test_a_rejected_cost_report_does_not_lose_the_reply(world):
    world.rules["deny_actual"] = True
    resp = _think(world.brain, "what time is it now?")
    assert not resp.failed and resp.content == "done"
