"""F15 strengthening: the last boundaries of the browser tools (duration, what is attached to a result) and of the
task's choice of registry."""
import asyncio
import json
import types

import pytest

from tanishi import browser
from tanishi.browser import brain as brain_mod
from tanishi.browser import contracts, origins, tools
from tanishi.browser import task as task_mod
from tanishi.browser.tools import Hands

ORIGIN = "http://127.0.0.1:9"


def run(coro):
    return asyncio.run(coro)


class Session:
    def __init__(self, result):
        self.allowed, self.result = origins.normalize([ORIGIN]), result

    async def run(self, fn, *args):
        return self.result

    async def op_snapshot(self):
        raise AssertionError("not run by the fake")


@pytest.fixture
def rec(monkeypatch):
    got = []
    monkeypatch.setattr(contracts, "record_call", lambda **kw: got.append(kw))
    monkeypatch.setattr(tools, "_in_contract_call", lambda: False)
    return got


def _hands(result):
    h = Hands([ORIGIN])
    h.session = Session(result)
    return h


def test_the_duration_recorded_is_the_elapsed_time_in_milliseconds(rec, monkeypatch):
    ticks = iter([10.0, 10.5])
    monkeypatch.setattr(tools, "time", types.SimpleNamespace(perf_counter=lambda: next(ticks)))
    run(_hands(({"url": "u"}, {"ok": True, "checked": "c", "evidence": {}})).browser_snapshot())
    assert rec[0]["duration_ms"] == pytest.approx(500.0)


def test_a_result_gets_a_verification_only_when_the_adapter_gave_one(rec):
    out = run(_hands(({"url": "u"}, None)).browser_snapshot())
    assert out == {"url": "u"} and rec[0]["status"] == "ok" and rec[0]["verification"] is None
    out = run(_hands(({"url": "u"}, {"ok": True, "checked": "c", "evidence": {}})).browser_snapshot())
    assert out["verification"]["checked"] == "c"


def test_a_call_that_returns_no_page_is_still_ok_and_is_not_decorated(rec):
    assert run(_hands((None, {"ok": True, "checked": "c", "evidence": {}})).browser_snapshot()) is None
    assert rec[0]["status"] == "ok" and rec[0]["output"] is None


# ---------------------------------------------------------------------------------------------- task: which registry

class Reg:
    async def execute(self, *a, **k):
        raise AssertionError("no step is expected")


def _run_with(monkeypatch, pair, origins_of_task):
    registered = []
    state = {"pair": pair}

    def register(registry, *, allowed_origins):
        registered.append(allowed_origins)
        state["pair"] = (Reg(), _hands_for(*allowed_origins))

    monkeypatch.setattr(browser, "current", lambda: state["pair"])
    monkeypatch.setattr(browser, "register", register)
    monkeypatch.setattr(brain_mod, "chat", lambda m: (json.dumps({"finish": {"answer": "a"}}), "gemma3:4b"))
    task = {"task_id": "t", "objective": "o", "plan": [], "allowed_origins": origins_of_task}
    assert run(task_mod.run_task(task))["answer"] == "a"
    return registered


def _hands_for(*allowed):
    h = Hands(list(allowed))
    h.session = Session(None)
    return h


def test_a_task_for_exactly_the_registered_origins_reuses_the_registry(monkeypatch):
    h = _hands_for("http://127.0.0.1:5", "http://127.0.0.1:6")
    assert _run_with(monkeypatch, (Reg(), h), ["http://127.0.0.1:6", "http://127.0.0.1:5"]) == []


def test_a_task_gets_its_own_registry_when_either_half_of_the_pair_is_missing(monkeypatch):
    h = _hands_for("http://127.0.0.1:5")
    assert _run_with(monkeypatch, (None, h), ["http://127.0.0.1:5"]) == [["http://127.0.0.1:5"]]
    assert _run_with(monkeypatch, (Reg(), None), ["http://127.0.0.1:5"]) == [["http://127.0.0.1:5"]]
