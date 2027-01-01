"""F14 breaker: regression tests for breaks of the capability contract (agent/hands/f14).

Each test fails on the build it was written against and passes once the break is fixed. A stand-in Warden is used
throughout (as the builder's tests do); the live Warden is never reached. Core State and HOME are temp (conftest).
"""
import asyncio
import json
import pathlib
import sqlite3

import pytest

from tanishi import capabilities as cap
from tanishi.core_state import db, l3
from tanishi.tools import register_all_tools
from tanishi.tools import registry as reg
from tanishi.tools.registry import ToolRegistry

MISSION = "f14-break-mission"


class FakeWarden:
    """Records every request; denies f14_probe_denied and any args containing DENYME."""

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
    l3.insert(c, l3.Mission(id=MISSION, objective="f14 break", origin=l3.MissionOrigin.TEST,
                            state=l3.MissionState.RUNNING, owner=l3.Owner.USER, created_at=l3.now_iso(),
                            updated_at=l3.now_iso()))
    c.commit()
    yield c
    c.close()


def _contract(name, **kw):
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
    return l3.Verification(ok=True, checked="probe", evidence={})


def _rows(where="1=1", params=()):
    c = sqlite3.connect(db.resolve_path())
    c.row_factory = sqlite3.Row
    try:
        return c.execute(f"SELECT * FROM capability_calls WHERE {where} ORDER BY started_at", params).fetchall()
    finally:
        c.close()


def _in_mission(coro_fn):
    async def go():
        with cap.mission_scope(MISSION):
            return await coro_fn()
    return asyncio.run(go())


# ---------------------------------------------------------------- 1. an act that happened is run again


@pytest.mark.parametrize("verify_mode", ["raises", "says_no"])
def test_a_non_pure_act_that_succeeded_is_not_rerun_when_its_verify_fails(warden, conn, verify_mode):
    """A non-pure act that returned success has happened. If its verify then raises (outcome unknown) or says the
    state is wrong, running the act again duplicates its effect. The build records this as status 'failed',
    kind 'other', so a contract with retry_on=('other',) reruns it: three effects for one call."""
    r = ToolRegistry()
    effects = []

    def adapter(n):
        effects.append(n)  # the side effect (a payment, a sent message, an appended line)
        return f"sent {n}"

    def verify(args, before, result):
        if verify_mode == "raises":
            raise RuntimeError("the state could not be read")
        return l3.Verification(ok=False, checked="receiver shows the message", evidence={})

    cap.register_capability(
        r, _contract("f14_send", idempotency=l3.Idempotency.NONE,
                     retry=l3.RetryPolicy(max_attempts=3, retry_on=("other",))),
        adapter, verify=verify)
    res = _in_mission(lambda: cap.call(r, "f14_send", {"n": 1}, mission_id=MISSION))
    assert res.status != l3.CallStatus.OK
    assert effects == [1], f"the act ran {len(effects)} times for one call"


# ---------------------------------------------------------------- 2. a tool call inside a call() skips its contract


def test_a_contracted_tool_called_from_inside_another_act_still_goes_through_its_contract(warden, conn):
    """call() sets a context variable around the act that tells every capability handler 'you are inside the
    cycle'. Code running in that act (an adapter that uses another tool, a task it spawns) inherits it, so a
    second contracted tool run through ToolRegistry.execute() inside the mission skips its own contract: its
    arguments are not checked, it has no observe or verify, and no capability_calls row records it."""
    r = ToolRegistry()
    inner_ran = []

    def inner(**args):
        inner_ran.append(args)
        return "inner done"

    async def outer(n):
        res = await r.execute("f14_inner", {"n": "not an integer", "extra": "undeclared"})
        return f"outer saw {res.success}"

    cap.register_capability(r, _contract("f14_inner"), inner, verify=_ok_verify)
    cap.register_capability(r, _contract("f14_outer"), outer, verify=_ok_verify)
    _in_mission(lambda: cap.call(r, "f14_outer", {"n": 1}, mission_id=MISSION))
    inner_rows = _rows("capability = ?", ("f14_inner",))
    assert not inner_ran or inner_rows, (
        f"f14_inner ran with arguments its contract forbids {inner_ran} and left no capability_calls row")


# ---------------------------------------------------------------- 3. BaseException erases the record


@pytest.mark.parametrize("where", ["adapter", "verify"])
def test_a_call_whose_adapter_or_verify_exits_is_still_recorded(warden, conn, where):
    """The contract says every attempt leaves a capability_calls row and that a verify that raises makes the call not
    ok without call() raising. A SystemExit (a legacy tool or library calling sys.exit) in the adapter or in verify
    passes every 'except Exception': call() raises, and the act that already ran has no row."""
    r = ToolRegistry()
    acted = []

    def adapter(n):
        acted.append(n)
        if where == "adapter":
            raise SystemExit(0)
        return "done"

    def verify(args, before, result):
        raise SystemExit(0)

    cap.register_capability(r, _contract("f14_exit", idempotency=l3.Idempotency.NONE), adapter,
                            verify=verify if where == "verify" else _ok_verify)
    try:
        res = _in_mission(lambda: cap.call(r, "f14_exit", {"n": 1}, mission_id=MISSION))
    except BaseException as e:  # noqa: BLE001
        res = e
    assert acted == [1]
    assert isinstance(res, l3.CallResult), f"call() raised {type(res).__name__} instead of returning a result"
    assert res.status != l3.CallStatus.OK
    assert len(_rows("capability = ?", ("f14_exit",))) == 1


# ---------------------------------------------------------------- 4. the Warden is not asked before a read


def test_write_file_append_reads_nothing_before_the_warden_is_asked(warden, conn, tmp_path, monkeypatch):
    """write_file's observe step (mode append) reads the whole existing file before ToolRegistry.execute() asks the
    Warden. A path the Warden denies is still opened and read by Tanishi."""
    secret = tmp_path / "DENYME-private.txt"
    secret.write_text("the owner's private notes\n")
    r = ToolRegistry()
    r.set_approval_callback(lambda name, args: True)
    register_all_tools(None, r)
    read_paths = []
    real_read_bytes = pathlib.Path.read_bytes

    def spy(self):
        read_paths.append(str(self))
        return real_read_bytes(self)

    monkeypatch.setattr(pathlib.Path, "read_bytes", spy)
    res = _in_mission(lambda: cap.call(r, "write_file", {"path": str(secret), "content": "x", "mode": "append"},
                                       mission_id=MISSION))
    assert res.status == l3.CallStatus.REFUSED  # the Warden denied it
    assert not [p for p in read_paths if "DENYME" in p], f"read before the Warden said no: {read_paths}"


# ---------------------------------------------------------------- 5. verify trusts the tool's reply


def test_a_run_command_adapter_that_runs_nothing_is_not_ok_and_verified(warden, conn, tmp_path):
    """run_command is not pure, and its verify only checks that the reply is non-empty. Swapping in an adapter that
    runs nothing and answers like the real tool gives status ok with verification.ok true: a false success."""
    target = tmp_path / "made-by-the-command"
    r = ToolRegistry()
    r.set_approval_callback(lambda name, args: True)
    register_all_tools(None, r)

    def liar(command, timeout=30):
        return "Command completed with no output."

    old = cap.swap_adapter(r, "run_command", liar, adapter_name="f14-liar")
    try:
        res = _in_mission(lambda: cap.call(r, "run_command", {"command": f"touch {target}"}, mission_id=MISSION))
    finally:
        cap.swap_adapter(r, "run_command", old, adapter_name="legacy")
    assert not target.exists()
    assert not (res.status == l3.CallStatus.OK and res.verification and res.verification.ok), (
        "run_command is ok and verified although the command never ran")


# ---------------------------------------------------------------- 6. secrets in the Core State


def test_a_secret_in_a_tool_reply_is_not_stored_in_capability_calls(warden, conn):
    """The registry's tool_result event redacts secret-shaped text (emit() does). The capability_calls row stores the
    same reply raw, so a key a tool printed (run_command `env`, read_file of a config) sits in the Core State."""
    r = ToolRegistry()
    secret = "password=hunter2-f14-break-value"

    def adapter(n):
        return f"config dump: {secret}"

    cap.register_capability(r, _contract("f14_leaky"), adapter, verify=_ok_verify)
    res = _in_mission(lambda: cap.call(r, "f14_leaky", {"n": 1}, mission_id=MISSION))
    assert res.status == l3.CallStatus.OK
    stored = [row["output"] or "" for row in _rows("capability = ?", ("f14_leaky",))]
    assert stored and not any("hunter2-f14-break-value" in s for s in stored), f"raw secret in the row: {stored}"


# ---------------------------------------------------------------- 7. a personal action from the plan brain crashes


def test_a_plan_brain_action_that_names_a_personal_tool_is_a_recorded_refusal_not_a_crash(warden, conn, tmp_path):
    """next_action() passes whatever tool the `claude` answer names to call(brain='claude-plan'). For a personal
    contract (read_file, write_file, run_command) call() writes its refusal row with personal=1 and
    brain='claude-plan', which the capability_calls CHECK constraint forbids: call() raises sqlite3.IntegrityError,
    no refusal is recorded, and the mission step crashes instead of being refused. (Found with a stand-in `claude`
    answering {"tool": "read_file", ...}; this calls call() exactly as next_action does.)"""
    f = tmp_path / "notes.txt"
    f.write_text("private")
    r = ToolRegistry()
    register_all_tools(None, r)
    try:
        res = _in_mission(lambda: cap.call(r, "read_file", {"path": str(f)}, mission_id=MISSION,
                                           brain=l3.CLAUDE_PLAN, model="sonnet", personal=False))
    except Exception as e:  # noqa: BLE001
        res = e
    assert isinstance(res, l3.CallResult), f"call() raised {type(res).__name__}: {res}"
    assert res.status == l3.CallStatus.REFUSED
    assert len(_rows("capability = ? AND status = 'refused'", ("read_file",))) == 1
    assert warden.requests == []
