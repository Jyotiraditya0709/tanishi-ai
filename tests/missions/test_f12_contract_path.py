"""A contracted capability runs through capabilities.call() inside mission_scope; an uncontracted one is refused by the
CLI's runner (require_contract) but allowed for library callers."""
import sqlite3

import pytest

from tanishi import capabilities
from tanishi.core_state import db, l3
from tanishi.missions import create_mission
from tanishi.missions.runner import run_until_idle
from tanishi.missions.safety import sqlite_is_fixed
from tanishi.tools.registry import ToolRegistry

pytestmark = pytest.mark.skipif(not sqlite_is_fixed(tuple(sqlite3.sqlite_version_info[:3])),
                                reason="SQLite can corrupt WAL: the runner refuses to start")


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    monkeypatch.setenv("TANISHI_GUARD", "0")


def _contract():
    return l3.CapabilityContract(
        name="f12.echo", version=1, tool_name="f12_echo", adapter="fake", args_schema={"type": "object", "properties": {"a": {"type": "integer"}}},
        timeout_s=5, permission=l3.Permission.ALONE, cost=l3.CostEstimate(), retry=l3.RetryPolicy(),
        idempotency=l3.Idempotency.PURE, verify="the echo came back", personal=False,
        migrated=l3.MigrationStatus.CONTRACT, description="echo", has_lookup=False,
        updated_at=l3.now_iso())


def test_contracted_capability_runs_through_call_and_leaves_a_call_row():
    reg = ToolRegistry()

    async def echo(**kw):
        return "echo"

    def verify(args, before, res):
        return l3.Verification(ok=res.output == "echo", checked="echo compared", evidence={"seen": res.output},
                               at=l3.now_iso())
    capabilities.register_capability(reg, _contract(), echo, verify=verify)
    mid = create_mission("x", [{"tool": "f12_echo", "input": {"a": 1}}])
    run_until_idle(reg, max_wall_s=20, require_contract=True)
    c = db.open_db()
    step = c.execute("SELECT id, state, verification FROM mission_steps WHERE mission_id=?", (mid,)).fetchone()
    assert step[1] == "done" and "echo compared" in step[2]
    call = c.execute("SELECT status, step_id, mission_id FROM capability_calls").fetchone()
    assert tuple(call) == ("ok", step[0], mid)


def test_uncontracted_tool_is_refused_when_a_contract_is_required():
    from tanishi.tools.registry import ToolDefinition
    reg = ToolRegistry()
    called = []

    async def h(**kw):
        called.append(kw)
        return "x"
    reg.register(ToolDefinition(name="t", description="", input_schema={}, handler=h))
    mid = create_mission("x", [{"tool": "t", "input": {}}])
    run_until_idle(reg, max_wall_s=20, require_contract=True)
    assert called == []
    c = db.open_db()
    assert c.execute("SELECT state FROM mission_steps WHERE mission_id=?", (mid,)).fetchone()[0] == "failed"
    assert capabilities is not None
