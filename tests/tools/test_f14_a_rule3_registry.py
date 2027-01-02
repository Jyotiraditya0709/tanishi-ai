"""F14 rule 3: the F14 hunks of tanishi/tools/registry.py and tanishi/tools/__init__.py."""
import asyncio
import logging
import types

from tanishi import tools
from tanishi.capabilities import core
from tanishi.tools import registry as reg
from tanishi.tools.registry import ToolDefinition, ToolRegistry


def _tool(name="r3_tool", handler=None, **kw):
    return ToolDefinition(name=name, description="d", input_schema={"type": "object", "properties": {}},
                          handler=handler or (lambda: "ok"), **kw)


def _fake_clock(monkeypatch, start=100.0, later=100.25):
    calls = []

    def now():
        calls.append(1)
        return start if len(calls) == 1 else later

    monkeypatch.setattr(reg, "time", types.SimpleNamespace(time=now))
    return calls


def test_mission_var_defaults_to_none_and_follows_scope():
    assert reg.current_mission() is None and reg._mission.get() is None
    with core.mission_scope("r3-m"):
        assert reg.current_mission() == "r3-m"
    assert reg.current_mission() is None


def test_register_drops_a_stale_contract_and_contracts_start_empty():
    r = ToolRegistry()
    assert r.contracts == {}
    r.contracts["r3_tool"] = object()
    r.contracts["other"] = object()
    r.register(_tool())
    assert "r3_tool" not in r.contracts and "other" in r.contracts and "r3_tool" in r.tools


def test_mission_refuses_an_uncontracted_tool_and_times_the_refusal(monkeypatch):
    r = ToolRegistry()
    ran = []
    r.register(_tool(handler=lambda: ran.append(1)))
    _fake_clock(monkeypatch)

    async def go():
        with core.mission_scope("r3-m"):
            return await r.execute("r3_tool", {})

    res = asyncio.run(go())
    assert not res.success and res.failure_kind == reg.REFUSED and not ran
    assert res.error == "'r3_tool' has no capability contract, so it cannot run inside a mission."
    assert res.execution_time_ms == 250.0 and res.output == "" and res.tool_name == "r3_tool"


def test_mission_lets_a_contracted_tool_through_and_outside_a_mission_all_run():
    r = ToolRegistry()
    r.register(_tool())
    r.contracts["r3_tool"] = object()

    async def go():
        with core.mission_scope("r3-m"):
            return await r.execute("r3_tool", {})

    assert asyncio.run(go()).success
    r2 = ToolRegistry()
    r2.register(_tool())
    assert asyncio.run(r2.execute("r3_tool", {})).success


def test_a_run_reports_its_elapsed_milliseconds(monkeypatch):
    r = ToolRegistry()
    r.register(_tool())
    _fake_clock(monkeypatch)
    res = asyncio.run(r.execute("r3_tool", {}))
    assert res.success and res.output == "ok" and res.execution_time_ms == 250.0


def test_a_timeout_says_how_long_it_waited(monkeypatch):
    monkeypatch.setattr(reg.tool_cfg, "TOOL_RETRIES", 0)

    async def slow():
        await asyncio.sleep(5)

    r = ToolRegistry()
    r.register(_tool(handler=slow, timeout_override=0.02))
    res = asyncio.run(r.execute("r3_tool", {}))
    assert not res.success and res.failure_kind == "timeout" and res.error == "Timeout after 0.02s"


def test_timeout_seconds_of_a_tool(monkeypatch):
    assert reg._registry_timeout_seconds(_tool(timeout_override=0)) is None
    assert reg._registry_timeout_seconds(_tool(timeout_override=7)) == 7
    monkeypatch.setattr(reg.tool_cfg, "DEFAULT_TOOL_TIMEOUT", 13)
    assert reg._registry_timeout_seconds(_tool()) == 13


def test_annotations_are_real_types():
    # the module does not use `from __future__ import annotations`, so these are evaluated at import
    assert reg.current_mission.__annotations__["return"] == (str | None)
    assert reg._registry_timeout_seconds.__annotations__["return"] == (float | None)
    assert reg._run_handler_with_timeout.__annotations__["timeout_s"] == (float | None)


def test_register_all_tools_survives_a_failing_contract_registration(monkeypatch, caplog):
    from tanishi.capabilities import builtin

    def boom(registry):
        raise RuntimeError("contracts broke")

    monkeypatch.setattr(builtin, "register_builtin", boom)
    r = ToolRegistry()
    with caplog.at_level(logging.WARNING, logger="tanishi.tools"):
        out = tools.register_all_tools(None, r)
    assert out["tools_registered"] == len(r.tools) > 5
    rec = [x for x in caplog.records if x.getMessage() == "capability contracts could not be registered"]
    assert len(rec) == 1 and rec[0].levelno == logging.WARNING
    assert rec[0].exc_info is not None and rec[0].exc_info[0] is RuntimeError
    assert "read_file" not in r.contracts and "read_file" in r.tools
