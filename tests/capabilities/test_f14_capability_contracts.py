"""F14 builder's own tests for tanishi.capabilities (a fake Warden stands in for the real one)."""
import asyncio
import json
import sqlite3
import time

import pytest

from tanishi import capabilities as cap
from tanishi.core_state import db, events, l3
from tanishi.tools import register_all_tools
from tanishi.tools import registry as reg
from tanishi.tools.registry import ToolDefinition, ToolFailure, ToolRegistry

MISSION = "f14-mission-1"


class FakeWarden:
    """Records every request; denies the tool f14_probe_denied and any args containing DENYME."""

    def __init__(self):
        self.requests = []

    def __call__(self, tool_name, args, actor="tanishi", session_id=None):
        from tanishi.guard.client import Decision
        self.requests.append((tool_name, dict(args)))
        if tool_name == "f14_probe_denied" or "DENYME" in json.dumps(args):
            return Decision("deny", "stand-in denial", 0)
        return Decision("allow", "ok", 0)


@pytest.fixture
def warden(monkeypatch):
    w = FakeWarden()
    monkeypatch.setattr(reg, "_GUARD_ON", True)
    monkeypatch.setattr(reg, "guard_check", w)
    return w


@pytest.fixture
def conn():
    c = db.open_db()
    db.migrate(c)
    l3.insert(c, l3.Mission(id=MISSION, objective="f14 test", origin=l3.MissionOrigin.TEST,
                            state=l3.MissionState.RUNNING, owner=l3.Owner.USER, created_at=l3.now_iso(), updated_at=l3.now_iso()))
    c.commit()
    yield c
    c.close()


def _contract(name="f14_probe", **kw):
    base = {
        "name": name, "version": 1, "tool_name": name, "adapter": "fake", "description": "probe",
        "args_schema": {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"],
                     "additionalProperties": False},
        "timeout_s": 2, "permission": l3.Permission.ALONE, "cost": l3.CostEstimate(), "retry": l3.RetryPolicy(),
        "idempotency": l3.Idempotency.PURE, "has_lookup": False, "verify": "the probe log holds the call",
        "migrated": l3.MigrationStatus.CONTRACT, "updated_at": l3.now_iso(), "personal": False}
    base.update(kw)
    return l3.CapabilityContract(**base)


def _ok_verify(args, before, result):
    return l3.Verification(ok=True, checked="probe", evidence={"before": before})


def rows(where="1=1"):
    c = sqlite3.connect(db.resolve_path())
    c.row_factory = sqlite3.Row
    try:
        return c.execute(f"SELECT * FROM capability_calls WHERE {where} ORDER BY started_at").fetchall()
    finally:
        c.close()


def test_inventory_lists_every_tool_and_nine_are_contracts():
    r = ToolRegistry()
    register_all_tools(None, r)
    c = sqlite3.connect(db.resolve_path())
    latest = {n: (m, why) for n, m, why in c.execute(
        "SELECT tool_name, migrated, not_migrated_reason FROM capability_contracts c WHERE version ="
        " (SELECT MAX(version) FROM capability_contracts WHERE name = c.name)")}
    assert set(r.tools) <= set(latest) and "page_screenshot" in latest
    for n in ("read_file", "write_file", "list_directory", "search_files", "run_command", "get_system_info",
              "get_datetime", "web_search", "fetch_webpage"):
        assert latest[n][0] == "contract"
        k = cap.contract_for(n)
        assert k.args_schema["additionalProperties"] is False
        assert r.tools[n].input_schema == k.args_schema
    for n, (m, why) in latest.items():
        assert m == "contract" or len(why or "") >= 10
    assert cap.contract_for("read_file").idempotency == l3.Idempotency.PURE
    assert cap.contract_for("write_file").idempotency != l3.Idempotency.PURE
    assert "timeout" not in cap.contract_for("write_file").retry.retry_on


def test_cycle_order_record_and_event(warden, conn):
    r = ToolRegistry()
    log = []

    def adapter(n):
        log.append("act")
        return f"done {n}"

    def observe(args):
        log.append("observe")
        return {"seen": args["n"]}

    def verify(args, before, result):
        log.append("verify")
        assert before == {"seen": 1}
        return l3.Verification(ok=True, checked="probe log", evidence={})

    cap.register_capability(r, _contract(), adapter, observe=observe, verify=verify)

    async def go():
        with cap.mission_scope(MISSION):
            return await cap.call(r, "f14_probe", {"n": 1}, mission_id=MISSION)

    res = asyncio.run(go())
    assert log == ["observe", "act", "verify"]
    assert res.status == l3.CallStatus.OK and res.verification.ok
    (row,) = rows()
    assert row["id"] == res.id and row["warden"] == "allow" and row["mission_id"] == MISSION
    assert [w[0] for w in warden.requests] == ["f14_probe"]
    evs = list(events.iter_events())
    kinds = [e.kind for e in evs]
    assert kinds.index("capability_call") > kinds.index("tool_result")
    assert next(e for e in evs if e.kind == "capability_call").payload["id"] == res.id
    assert events.verify_chain(db.open_db())[0]


@pytest.mark.parametrize("args", [{"n": "1"}, {"n": True}, {}, {"n": 1, "x": 2}, {"n": 8.5}])
def test_bad_arguments_never_reach_the_adapter(warden, conn, args):
    r = ToolRegistry()
    ran = []
    cap.register_capability(r, _contract(), lambda n: ran.append(n) or "x", verify=_ok_verify)
    res = asyncio.run(cap.call(r, "f14_probe", args, mission_id=MISSION))
    assert res.status != l3.CallStatus.OK and res.failure_kind == "invalid_args"
    assert not ran and not warden.requests
    assert not [e for e in events.iter_events() if e.kind == "tool_call"]


def test_timeout_is_unknown_and_runs_once(warden, conn):
    r = ToolRegistry()
    ran = []

    def slow(n):
        ran.append(n)
        time.sleep(3)
        return "late"

    cap.register_capability(r, _contract(timeout_s=0.3), slow, verify=_ok_verify)
    t = time.time()
    res = asyncio.run(cap.call(r, "f14_probe", {"n": 1}, mission_id=MISSION))
    assert time.time() - t < 2.5
    assert res.status == l3.CallStatus.UNKNOWN and res.failure_kind == "timeout" and ran == [1]


def test_retry_policy(warden, conn):
    r = ToolRegistry()
    runs = []
    mode = {"fail_times": 99, "kind": "bad_status"}

    def adapter(n):
        runs.append(1)
        if len(runs) <= mode["fail_times"]:
            return ToolFailure("no", kind=mode["kind"])
        return "fine"

    retry = l3.RetryPolicy(max_attempts=3, retry_on=("bad_status",))
    cap.register_capability(r, _contract(retry=retry), adapter, verify=_ok_verify)
    res = asyncio.run(cap.call(r, "f14_probe", {"n": 1}, mission_id=MISSION))
    assert len(runs) == 3 and res.status == l3.CallStatus.FAILED and res.attempt == 3
    assert [x["attempt"] for x in rows()] == [1, 2, 3]
    runs.clear(); mode["fail_times"] = 2
    assert asyncio.run(cap.call(r, "f14_probe", {"n": 1}, mission_id=MISSION)).status == l3.CallStatus.OK
    assert len(runs) == 3
    runs.clear(); mode.update(fail_times=99, kind="not_found")
    asyncio.run(cap.call(r, "f14_probe", {"n": 1}, mission_id=MISSION))
    assert len(runs) == 1


def test_unpure_contract_cannot_retry_timeouts():
    with pytest.raises(ValueError):
        cap.register_capability(ToolRegistry(), _contract(idempotency=l3.Idempotency.NONE,
                                retry=l3.RetryPolicy(max_attempts=2, retry_on=("timeout",))),
                                lambda n: "x", verify=_ok_verify)


def test_verify_false_or_raising_is_not_ok(warden, conn):
    r = ToolRegistry()
    cap.register_capability(r, _contract(), lambda n: "x",
                            verify=lambda a, b, res: l3.Verification(ok=False, checked="state", evidence={}))
    res = asyncio.run(cap.call(r, "f14_probe", {"n": 1}, mission_id=MISSION))
    assert res.status != l3.CallStatus.OK and rows()[-1]["status"] == res.status.value

    def boom(a, b, res):
        raise RuntimeError("x")

    cap.register_capability(r, _contract(), lambda n: "x", verify=boom)
    res = asyncio.run(cap.call(r, "f14_probe", {"n": 1}, mission_id=MISSION))
    assert res.status != l3.CallStatus.OK and res.verification.ok is False


def test_warden_deny_and_unreachable(warden, monkeypatch, conn):
    r = ToolRegistry()
    ran = []
    cap.register_capability(r, _contract("f14_probe_denied"), lambda n: ran.append(n) or "x", verify=_ok_verify)
    res = asyncio.run(cap.call(r, "f14_probe_denied", {"n": 1}, mission_id=MISSION))
    assert not ran and res.status == l3.CallStatus.REFUSED and res.warden == l3.WardenDecision.DENY
    assert rows()[-1]["warden"] == "deny"
    from tanishi.guard import client
    monkeypatch.setattr(reg, "guard_check", client.check)
    monkeypatch.setattr(client, "SOCKET_PATH", "/tmp/f14-no-such-warden.sock")
    cap.register_capability(r, _contract(), lambda n: ran.append(n) or "x", verify=_ok_verify)
    res = asyncio.run(cap.call(r, "f14_probe", {"n": 1}, mission_id=MISSION))
    assert not ran and res.status == l3.CallStatus.REFUSED


def test_mission_refuses_tool_without_contract(warden, conn):
    r = ToolRegistry()
    ran = []
    r.register(ToolDefinition(name="f14_plain", description="d", input_schema={"type": "object", "properties": {}},
                              handler=lambda: ran.append(1) or "x"))
    register_all_tools(None, r)

    async def go():
        with cap.mission_scope(MISSION):
            a = await r.execute("f14_plain", {})
            b = await cap.call(r, "f14_plain", {}, mission_id=MISSION)
            first = next(n for n in r.tools if cap.contract_for(n) is None)
            c = await r.execute(first, {})
            d = await r.execute("get_datetime", {})  # contracted, but not through call()
            return a, b, c, d
        
    a, b, c, d = asyncio.run(go())
    assert not a.success and not c.success and not ran
    assert b.status == l3.CallStatus.REFUSED and rows(f"mission_id = '{MISSION}' AND status = 'refused'")
    assert not d.success
    # outside a mission everything works as before
    assert asyncio.run(r.execute("f14_plain", {})).success and ran
    assert asyncio.run(r.execute("get_datetime", {})).success


def test_swap_adapter_changes_no_caller(warden, conn, tmp_path):
    r = ToolRegistry()
    register_all_tools(None, r)
    f = tmp_path / "x.txt"
    f.write_text("hello\n")
    seen = []
    before_schema = json.dumps(r.tools["read_file"].input_schema, sort_keys=True)

    async def caller():
        return await cap.call(r, "read_file", {"path": str(f)}, mission_id=MISSION)

    assert asyncio.run(caller()).status == l3.CallStatus.OK

    async def alt(path):
        seen.append(path)
        return f"Contents of {path} ({len(f.read_text())} chars):\n\n{f.read_text()}"

    old = cap.swap_adapter(r, "read_file", alt, adapter_name="f14-alt")
    res = asyncio.run(caller())
    assert res.status == l3.CallStatus.OK and res.verification.ok and seen
    assert cap.contract_for("read_file").adapter == "f14-alt"
    assert json.dumps(r.tools["read_file"].input_schema, sort_keys=True) == before_schema
    seen.clear()
    assert asyncio.run(r.execute("read_file", {"path": str(f)})).success and seen
    cap.swap_adapter(r, "read_file", old, adapter_name="legacy")
    seen.clear()
    assert asyncio.run(caller()).status == l3.CallStatus.OK and not seen


def test_write_and_read_verify_read_state_not_the_reply(warden, conn, tmp_path):
    r = ToolRegistry()
    r.set_approval_callback(lambda name, args: True)
    register_all_tools(None, r)
    p = tmp_path / "w.txt"

    async def liar(path, content, mode="write"):
        return f"Written {len(content)} chars to {path}"  # leaves the wrong state

    async def w(**a):
        return await cap.call(r, "write_file", a, mission_id=MISSION)

    assert asyncio.run(w(path=str(p), content="abc")).status == l3.CallStatus.OK
    assert p.read_text() == "abc"
    assert asyncio.run(w(path=str(p), content="def", mode="append")).status == l3.CallStatus.OK
    assert p.read_text() == "abcdef"
    old = cap.swap_adapter(r, "write_file", liar, adapter_name="liar")
    res = asyncio.run(w(path=str(p), content="zzz"))
    assert res.status != l3.CallStatus.OK and res.verification.ok is False
    cap.swap_adapter(r, "write_file", old, adapter_name="legacy")

    async def bad_read(path):
        return f"Contents of {path} (3 chars):\n\nlie"

    cap.swap_adapter(r, "read_file", bad_read, adapter_name="liar")
    res = asyncio.run(cap.call(r, "read_file", {"path": str(p)}, mission_id=MISSION))
    assert res.status != l3.CallStatus.OK
