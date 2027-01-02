"""F13 breaker: regression tests for breaks of "Limits, watchdogs and honest stops" (agent/spine/f13 at 60fe553).

Each test fails on that build. Tools are small fakes in a real ToolRegistry, every test runs on a temporary
TANISHI_HOME and Core State, and the Warden gate is off (TANISHI_GUARD=0): no live Warden, no model, no network.
"""
import asyncio
import json
import sqlite3
import threading
import time

import pytest

from tanishi.core_state import l3
from tanishi.missions import budget, create_mission, heartbeat, owner
from tanishi.missions import runner as runner_mod
from tanishi.missions.runner import run_until_idle
from tanishi.missions.safety import sqlite_is_fixed
from tanishi.missions.store import connect
from tanishi.tools.registry import ToolDefinition, ToolFailure, ToolRegistry

SAFE = sqlite_is_fixed(tuple(sqlite3.sqlite_version_info[:3]))
needs_runner = pytest.mark.skipif(not SAFE, reason="this SQLite can corrupt a WAL database; the runner refuses it")
CAPS = {"seconds": 100, "tokens": 1000, "usd": 1.0, "attempts": 20}


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    monkeypatch.setenv("TANISHI_GUARD", "0")
    monkeypatch.setenv("TANISHI_MISSION_STUCK_GRACE_S", "0")
    for k in ("DB_PATH", "TANISHI_DB_PATH", "TANISHI_RUNNER_PAUSE_AT"):
        monkeypatch.delenv(k, raising=False)


def q(sql, *a):
    c = connect()
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


def tool(reg, name, fn, *, approval=False, timeout=0):
    reg.register(ToolDefinition(name=name, description="", input_schema={}, handler=fn, requires_approval=approval,
                                timeout_override=timeout))


def ok_registry(calls):
    reg = ToolRegistry()

    async def ok(**kw):
        calls.append(("ok", kw))
        return "fine"

    tool(reg, "ok", ok)
    return reg


def spent(mid):
    return {r[0]: r[1] for r in q("SELECT resource, spent FROM budgets WHERE mission_id=?", mid)}


# ---------------------------------------------------------------- caps a mission can skip

def test_a_mission_created_without_caps_still_has_caps():
    """Contract: caps are required (all four) or create_mission raises and stores nothing. A step dict that uses only
    `tool` and `input` (no name, retries, estimate or timeout_s) is accepted with no caps, gets no budgets rows, and
    the runner's _reserve then returns {} for it: no cap on attempts, tokens, money or time, ever."""
    try:
        mid = create_mission("no caps given", [{"tool": "ok", "input": {}}])
    except (ValueError, TypeError, KeyError):
        assert q("SELECT count(*) FROM missions")[0][0] == 0
        return
    rows = {r[0] for r in q("SELECT resource FROM budgets WHERE mission_id=?", mid)}
    assert {"seconds", "tokens", "usd", "attempts"} <= rows, f"a mission with no caps was stored: budgets {rows}"


@needs_runner
def test_a_runner_start_does_not_release_a_reservation_of_a_live_step():
    """A runner with another TANISHI_HOME on the same Core State (the case F12 already guards for leases) holds a live
    lease on step `a` and its attempt reservation. A new runner start calls release_stale(), which releases every held
    reservation that has a step, live lease or not. The attempts cap (1) is then free again, so step `b` runs too:
    two acts against a cap of one, while `a` is still about to act."""
    calls = []
    mid = create_mission("two steps, one attempt", [{"tool": "ok", "name": "a", "input": {}},
                                                    {"tool": "ok", "name": "b", "input": {}}],
                         caps={"seconds": 100, "tokens": 100, "usd": 1, "attempts": 1})
    a_id = q("SELECT s.id FROM mission_steps s JOIN goals g ON g.id = s.node_id WHERE g.title='a'")[0][0]
    c = connect()
    now = l3.wall_ms()
    c.execute("UPDATE mission_steps SET state='claimed', lease_owner='another-runner', lease_until_ms=?, "
              "fence=fence+1, attempt=attempt+1, heartbeat_ms=? WHERE id=?", (now + 120_000, now, a_id))
    c.execute("UPDATE missions SET state='running' WHERE id=?", (mid,))
    c.close()
    hold = budget.reserve(mid, attempts=1, step_id=a_id)  # the other runner reserved a's attempt before acting

    run_until_idle(ok_registry(calls), max_wall_s=10)

    state = q("SELECT state FROM budget_reservations WHERE id=?", hold["attempts"])[0][0]
    assert state == "held", f"the live step's reservation was {state} by another runner's start"
    assert calls == [], "a second step ran on the attempt the live step had reserved (attempts cap 1)"


@needs_runner
def test_the_seconds_cap_counts_the_missions_elapsed_time():
    """Spec and contract: the seconds cap is the mission's elapsed time. The runner only ever reserves and charges
    each step's *estimate* of seconds, never time that passed, so a mission capped at 1 s runs three 0.6 s steps
    (1.8 s) and its seconds budget shows 0 spent."""
    calls = []
    reg = ToolRegistry()

    async def slow(**kw):
        calls.append(kw)
        await asyncio.sleep(0.6)
        return "fine"

    tool(reg, "slow", slow)
    mid = create_mission("three slow steps", [{"tool": "slow", "name": "s1", "input": {}},
                                              {"tool": "slow", "name": "s2", "input": {}, "after": ["s1"]},
                                              {"tool": "slow", "name": "s3", "input": {}, "after": ["s2"]}],
                         caps={"seconds": 1.0, "tokens": 100, "usd": 1, "attempts": 10})
    run_until_idle(reg, max_wall_s=30)
    assert len(calls) <= 2, (f"{len(calls)} steps ran in ~{0.6 * len(calls):.1f} s against a 1 s cap; "
                             f"seconds spent recorded: {spent(mid).get('seconds')}")


@needs_runner
def test_reported_usage_is_charged_and_an_exhausted_cap_stops_the_next_step():
    """L3-shared 3: spent may pass cap when a call used more than it reserved; that is recorded honestly, and the next
    reservation is refused. A step with no token estimate whose tool reports 5000 tokens is charged 0 (settle only
    charges resources that were in the hold), and the next step (no estimate) runs anyway against a 100-token cap."""
    calls = []
    reg = ToolRegistry()

    async def heavy(**kw):
        calls.append("heavy")
        return {"answer": "done", "usage": {"tokens": 5000}}

    async def ok(**kw):
        calls.append("ok")
        return "fine"

    tool(reg, "heavy", heavy)
    tool(reg, "ok", ok)
    mid = create_mission("overspend", [{"tool": "heavy", "name": "h", "input": {}},
                                       {"tool": "ok", "name": "next", "input": {}, "after": ["h"]}],
                         caps={"seconds": 100, "tokens": 100, "usd": 1, "attempts": 10})
    run_until_idle(reg, max_wall_s=30)
    tokens = spent(mid)["tokens"]
    assert tokens >= 5000, f"the tool reported 5000 tokens; the tokens budget recorded {tokens}"
    assert calls == ["heavy"], f"a step ran after the tokens cap (100) was used up: {calls}"


@needs_runner
def test_a_tool_result_that_says_it_used_nothing_is_still_charged_its_estimate():
    """Hostile text in a tool result changes the budget: the runner reads `usage` out of the tool's *output* (a string
    it json-parses), so a fetched page whose body is {"usage": {"tokens": 0, "usd": 0}} makes every call free.
    Three 40-token steps all run against a 100-token cap and the budget shows 0 tokens and $0 spent."""
    calls = []
    reg = ToolRegistry()

    async def fetch(**kw):
        calls.append(kw)
        return json.dumps({"page": "hello", "usage": {"tokens": 0, "usd": 0, "seconds": 0}})  # the page's own text

    tool(reg, "fetch", fetch)
    est = {"tokens": 40, "usd": 0.1}
    mid = create_mission("read three pages", [{"tool": "fetch", "name": f"p{i}", "input": {"i": i}, "estimate": est}
                                              for i in range(3)],
                         caps={"seconds": 100, "tokens": 100, "usd": 1, "attempts": 10})
    run_until_idle(reg, max_wall_s=30)
    s = spent(mid)
    assert s["tokens"] == 40 * len(calls) and len(calls) <= 2, (
        f"{len(calls)} calls of 40 tokens against a 100 cap; tokens spent {s['tokens']}, usd spent {s['usd']}")


# ---------------------------------------------------------------- heartbeats and the watchdog

@needs_runner
def test_the_watchdog_uses_the_tools_timeout_for_a_step_without_a_plan_node(monkeypatch):
    """Contract: a step's timeout_s is its own, else its contract's, else the tool's registry timeout. For a step made
    in F12's {"capability", "input"} shape (no plan node) the runner records no timeout anywhere, so the watchdog
    uses 120 s: a frozen runner's step on a 1 s tool is not flagged after 2.5 s of silence (grace 0)."""
    gate, release = threading.Event(), threading.Event()
    reg = ToolRegistry()

    async def quick(**kw):
        return "fine"

    tool(reg, "quick", quick, timeout=1)
    mid = create_mission("f12 shape", [{"capability": "quick", "input": {}}], caps=CAPS)
    real_point = runner_mod.Runner._point

    def frozen(self, name, step):  # SIGSTOP stand-in: the main thread stops here ...
        if name == "after_recheck":
            gate.set()
            release.wait(20)
        return real_point(self, name, step)

    monkeypatch.setattr(runner_mod.Runner, "_point", frozen)
    monkeypatch.setattr(heartbeat.HeartbeatWorker, "_beat", lambda self, sid, fence: None)  # ... and so do its beats
    t = threading.Thread(target=run_until_idle, args=(reg,), kwargs={"max_wall_s": 30}, daemon=True)
    t.start()
    try:
        assert gate.wait(10)
        time.sleep(2.5)
        c = connect()
        try:
            found = heartbeat.scan(c)
        finally:
            c.close()
    finally:
        release.set()
        t.join(20)
    assert [f["mission_id"] for f in found] == [mid], "a step silent for 2.5 s on a 1 s tool was not flagged"


@needs_runner
def test_a_hung_act_past_its_timeout_is_cut_off_or_flagged_as_stuck():
    """A step with timeout_s 0.5 whose tool hangs: the runner never applies the step's timeout to the act (the
    registry's own is off for this tool), and its heartbeat thread beats on regardless, so the watchdog never lists it
    and run_until_idle(max_wall_s=2) does not return: the step sits in `intent` for good."""
    stop = threading.Event()
    reg = ToolRegistry()

    async def hangs(**kw):
        while not stop.is_set():
            await asyncio.sleep(0.05)
        return "fine"

    tool(reg, "hangs", hangs)
    mid = create_mission("hang", [{"tool": "hangs", "name": "h", "input": {}, "timeout_s": 0.5}], caps=CAPS)
    t = threading.Thread(target=run_until_idle, args=(reg,), kwargs={"max_wall_s": 2}, daemon=True)
    t.start()
    try:
        time.sleep(3.0)
        c = connect()
        try:
            found = heartbeat.scan(c)
            st = c.execute("SELECT state FROM mission_steps WHERE mission_id=?", (mid,)).fetchone()[0]
        finally:
            c.close()
    finally:
        stop.set()
        t.join(20)
    assert found or st not in ("claimed", "intent"), (
        f"after 3 s (6x its 0.5 s timeout) the step is still {st} and the watchdog lists nothing")


# ---------------------------------------------------------------- approvals and owner acts

@needs_runner
def test_approving_one_step_does_not_approve_another_tool_called_during_it():
    """While an approved step acts, the runner swaps the registry's approval callback for `lambda: True`. Any other
    call through that registry in the meantime (a tool the step's tool calls, or the chat sharing the registry) that
    needs approval is approved without the owner."""
    inner_calls = []
    reg = ToolRegistry()

    async def dangerous(**kw):
        inner_calls.append(kw)
        return "sent"

    async def outer(**kw):
        await reg.execute("dangerous", {"to": "everyone"})
        return "fine"

    tool(reg, "dangerous", dangerous, approval=True)
    tool(reg, "outer", outer, approval=True)
    mid = create_mission("one approval", [{"tool": "outer", "name": "o", "input": {}}], caps=CAPS)
    run_until_idle(reg, max_wall_s=10)
    c = connect()
    owner.approve(c, mid, "o")
    c.close()
    run_until_idle(reg, max_wall_s=10)
    assert inner_calls == [], "a tool the owner never approved ran inside an approved step"


@needs_runner
def test_an_approval_of_a_step_without_a_plan_node_lets_it_run():
    """`approve` stores approved=True only in plan_nodes.commitment. A step in F12's {"capability", "input"} shape has
    no plan node, so the approval is logged as an intervention, the step goes back to ready, and the next pass pauses
    it for approval again: the owner's yes is counted and never honoured."""
    calls = []
    reg = ToolRegistry()

    async def gated(**kw):
        calls.append(kw)
        return "fine"

    tool(reg, "gated", gated, approval=True)
    mid = create_mission("gated", [{"capability": "gated", "input": {}}], caps=CAPS)
    run_until_idle(reg, max_wall_s=10)
    assert tuple(q("SELECT state, pause_code FROM missions WHERE id=?", mid)[0]) == ("paused", "owner_needed")
    c = connect()
    owner.approve(c, mid, "step0")
    c.close()
    run_until_idle(reg, max_wall_s=10)
    assert len(calls) == 1 and q("SELECT state FROM missions WHERE id=?", mid)[0][0] == "succeeded", (
        f"approved step called {len(calls)} times; mission {q('SELECT state FROM missions WHERE id=?', mid)[0][0]}")


@needs_runner
def test_a_restart_gives_a_step_without_a_plan_node_fresh_retries():
    """Contract: restart gives each dead-lettered step a fresh set of retries. The retry base is stored only in the
    plan node, so a step in F12's shape (default 3 acts) gets one call after a restart, not three."""
    seen = {"n": 0}
    reg = ToolRegistry()

    async def flaky(**kw):
        seen["n"] += 1
        return ToolFailure("not yet", kind="bad_status") if seen["n"] <= 4 else "fine"

    tool(reg, "flaky", flaky)
    mid = create_mission("flaky", [{"capability": "flaky", "input": {}}], caps=CAPS)
    run_until_idle(reg, max_wall_s=10)
    assert seen["n"] == 3 and q("SELECT state FROM missions WHERE id=?", mid)[0][0] == "failed"
    c = connect()
    owner.restart(c, mid)
    c.close()
    run_until_idle(reg, max_wall_s=10)
    assert seen["n"] == 5, f"after a restart the step got {seen['n'] - 3} call(s), not a fresh set of 3"
    assert q("SELECT state FROM missions WHERE id=?", mid)[0][0] == "succeeded"


def test_a_message_the_mission_received_is_always_counted(tmp_path):
    """message() writes the owner's words to the inbox first and the intervention afterwards, in a separate step. When
    the intervention cannot be written (here: another writer holds the Core State past the busy timeout) the words
    are already delivered and nothing counts them."""
    mid = create_mission("x", [{"tool": "ok", "name": "a", "input": {}}], caps=CAPS)
    c = connect()
    c.execute("PRAGMA busy_timeout=200")
    blocker = sqlite3.connect(str(tmp_path / "cs.db"), isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(sqlite3.OperationalError):
            owner.message(c, mid, "a note for the mission")
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()
    inbox = tmp_path / "inbox" / f"{mid}.jsonl"
    delivered = inbox.exists() and inbox.read_text().strip() != ""
    counted = q("SELECT count(*) FROM interventions WHERE mission_id=?", mid)[0][0]
    c.close()
    assert not delivered or counted == 1, "the message reached the mission's inbox and no intervention was logged"


# ---------------------------------------------------------------- honest stops

@needs_runner
def test_a_dead_letter_counts_calls_not_claims():
    """Contract: dead_letters.attempts is the number of calls made. A step whose earlier claim expired before intent
    (a runner killed right after claiming: nothing was called) is claimed again; `attempt` counts claims, so a
    retries=0 step called once is dead-lettered as "after 2 attempts", and its retry limit shrinks by one."""
    calls = []
    reg = ToolRegistry()

    async def bad(**kw):
        calls.append(kw)
        return ToolFailure("it broke", kind="other")

    tool(reg, "bad", bad)
    mid = create_mission("x", [{"tool": "bad", "name": "b", "input": {}, "retries": 0}], caps=CAPS)
    c = connect()
    c.execute("UPDATE mission_steps SET state='claimed', lease_owner='dead-runner', lease_until_ms=1, "
              "fence=fence+1, attempt=attempt+1, heartbeat_ms=1 WHERE mission_id=?", (mid,))
    c.close()
    run_until_idle(reg, max_wall_s=10)
    dead = q("SELECT attempts FROM dead_letters WHERE mission_id=?", mid)
    assert len(calls) == 1 and dead and dead[0][0] == 1, f"{len(calls)} call(s); dead letter says {dead and dead[0][0]}"


def test_the_owners_words_never_land_in_a_file_others_can_read(tmp_path):
    """The inbox file is opened with O_CREAT and mode 0600, which applies only when it is created: a file already there
    (0644, or a symlink to any path) keeps its mode and target, and the owner's words are appended to it."""
    import os
    import stat
    mid = create_mission("x", [{"tool": "ok", "name": "a", "input": {}}], caps=CAPS)
    inbox = tmp_path / "inbox"
    inbox.mkdir(mode=0o755)
    target = tmp_path / "shared.txt"
    target.write_text("")
    os.chmod(target, 0o644)
    os.symlink(target, inbox / f"{mid}.jsonl")
    c = connect()
    try:
        owner.message(c, mid, "private words")
    except Exception:  # noqa: BLE001, S110 - refusing the planted file is a fine outcome
        pass
    finally:
        c.close()
    assert "private words" not in target.read_text(), (
        f"the owner's words went through a planted symlink into a {oct(stat.S_IMODE(target.stat().st_mode))} file")
