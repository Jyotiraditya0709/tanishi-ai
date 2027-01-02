"""F12 breaker: regression tests for breaks of "Missions survive anything" (agent/spine/f12 at 4b39d4f).

Each test fails on the build it was written against and passes once the break is fixed. They start the real runner
as a subprocess against a fake service and a Warden stand-in, in temp folders only. The runner refuses to start on a
SQLite that can corrupt a WAL database, so the subprocess tests skip on such a Python (set TANISHI_RUNNER_PYTHON, or
run pytest itself with a fixed SQLite).
"""
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from tanishi.missions.safety import sqlite_is_fixed

HERE = Path(__file__).parent
ROOT = HERE.parents[1]


def _runner_python() -> str:
    return os.environ.get("TANISHI_RUNNER_PYTHON") or sys.executable


def _python_is_safe(py: str) -> bool:
    out = subprocess.run([py, "-c", "import sqlite3; print(*sqlite3.sqlite_version_info[:3])"],
                         capture_output=True, text=True, check=False)
    if out.returncode != 0:
        return False
    return sqlite_is_fixed(tuple(int(x) for x in out.stdout.split()))


PY = _runner_python()
needs_safe = pytest.mark.skipif(not _python_is_safe(PY), reason="the runner's Python has a SQLite that can corrupt "
                                "WAL, so the runner refuses to start: set TANISHI_RUNNER_PYTHON to a fixed one")


class Warden:
    """A Warden stand-in on a Unix socket: allows every tool except those in `deny`, remembers what it was asked."""

    def __init__(self, deny=()):
        self.dir = tempfile.mkdtemp(prefix="w")
        self.path = os.path.join(self.dir, "w.sock")
        self.deny, self.asked = set(deny), []
        self.srv = socket.socket(socket.AF_UNIX)
        self.srv.bind(self.path)
        self.srv.listen(8)
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            with c:
                req = json.loads(c.makefile().readline())
                self.asked.append(req["tool"])
                d = "deny" if req["tool"] in self.deny else "allow"
                c.sendall((json.dumps({"decision": d, "reason": "test", "tier": 0}) + "\n").encode())


@pytest.fixture
def world(tmp_path):
    warden = Warden()
    w = type("W", (), {})()
    w.tmp, w.home, w.log, w.warden = tmp_path, tmp_path / "home", tmp_path / "effects.log", warden
    w.home.mkdir()
    w.env = {**os.environ, "TANISHI_HOME": str(w.home), "TANISHI_CORE_STATE_DB": str(tmp_path / "cs.db"),
             "HOME": str(tmp_path), "F12_BREAK_LOG": str(w.log), "TANISHI_MISSION_CAPABILITIES": "f12_break_fakes",
             "TANISHI_WARDEN_SOCK": warden.path, "TANISHI_GUARD": "1", "LANG": "C.UTF-8",
             "PYTHONPATH": f"{HERE}{os.pathsep}{ROOT}", "TANISHI_RUNNER_LEASE_MS": "60000"}
    for k in ("DB_PATH", "TANISHI_DB_PATH", "TANISHI_RUNNER_PAUSE_AT"):
        w.env.pop(k, None)

    def cmd(*args, stdin=None, env=None, timeout=90):
        return subprocess.run([PY, "-m", "tanishi.runner", *args], input=stdin, text=True, cwd=tmp_path,
                              env={**w.env, **(env or {})}, capture_output=True, timeout=timeout, check=False)

    def submit(capabilities=("brk.do",) * 3):
        steps = [{"capability": c, "input": {"n": i}} for i, c in enumerate(capabilities)]
        out = cmd("submit", stdin=json.dumps({"objective": "f12 break", "owner": "user", "origin": "test",
                                              "steps": steps}))
        assert out.returncode == 0, out.stderr
        return json.loads(out.stdout)["mission_id"]

    def start(*args, env=None):
        return subprocess.Popen([PY, "-m", "tanishi.runner", *args], cwd=tmp_path, text=True,
                                env={**w.env, **(env or {})}, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True)

    def wait_stopped(p, timeout=60):
        end = time.time() + timeout
        while time.time() < end:
            st = subprocess.run(["ps", "-o", "stat=", "-p", str(p.pid)], capture_output=True, text=True,
                                check=False).stdout
            if st.strip().startswith("T"):
                return True
            if p.poll() is not None:
                return False
            time.sleep(0.05)
        return False

    def db():
        c = sqlite3.connect(w.env["TANISHI_CORE_STATE_DB"])
        c.row_factory = sqlite3.Row
        return c

    def effects():
        if not w.log.exists():
            return []
        return [json.loads(x)["key"] for x in w.log.read_text().splitlines()]

    w.cmd, w.submit, w.start, w.wait_stopped, w.db, w.effects = cmd, submit, start, wait_stopped, db, effects
    procs = []
    w.procs = procs
    yield w
    for p in procs:
        if p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            p.wait()
    warden.srv.close()


# ---------------------------------------------------------------------------------------------------------------------
# Break 1: a second runner whose TANISHI_HOME differs (so its lock is a different file; or the lock file was lost)
# starts on the same Core State,
# voids the first runner's *live* lease at start-up recovery ("the lock proves the old runner is gone"), finds the
# effect absent because the first runner has not sent it yet, and acts. The first runner, past its recheck, then acts
# too: two effects for one idempotency key.
# ---------------------------------------------------------------------------------------------------------------------


@needs_safe
@pytest.mark.parametrize("how", ["another_home", "lost_lock"])
def test_a_runner_with_another_home_on_the_same_core_state_does_not_duplicate_a_live_step(world, how):
    world.submit(("brk.do",))
    a = world.start("run", "--until-idle", env={"TANISHI_RUNNER_PAUSE_AT": "after_recheck:0"})
    world.procs.append(a)
    assert world.wait_stopped(a), a.stderr.read() if a.poll() is not None else "runner A never reached the point"
    row = world.db().execute("SELECT state, lease_until_ms FROM mission_steps WHERE seq=0").fetchone()
    assert row["state"] == "intent" and row["lease_until_ms"] > time.time() * 1000 + 30_000  # A's lease is live

    if how == "another_home":  # same TANISHI_CORE_STATE_DB, so a different lock file
        other_home = world.tmp / "other-home"
        other_home.mkdir()
        b = world.cmd("run", "--until-idle", env={"TANISHI_HOME": str(other_home)})
    else:  # the contract's lost lock (section 3.2), with A past its recheck and its lease still live
        (world.tmp / "cs.db.runner.lock").unlink()  # D59: the lock now sits next to the Core State file (F12 r2)
        b = world.cmd("run", "--until-idle")

    os.killpg(a.pid, signal.SIGCONT)
    a.wait(timeout=60)
    keys = world.effects()
    assert len(keys) == len(set(keys)) == 1, (
        f"one step, {len(keys)} effects at the service for the same idempotency key "
        f"(runner B exit {b.returncode}, runner A exit {a.returncode})")


# ---------------------------------------------------------------------------------------------------------------------
# Break 2: a contracted capability (the F14 path, which every real tool pack uses) whose connection drops after the
# service has acted comes back from capabilities.call() as status `failed`, kind `other`. The runner maps every
# `failed` without a failed verification to "clean": back to `ready`, the same key, acted again, three times. A dropped
# connection is an unknown outcome (L3-shared section 2): it must be looked up, never rerun blindly.
# ---------------------------------------------------------------------------------------------------------------------


@pytest.fixture
def in_process(tmp_path, monkeypatch):
    """The runner in this process on a temp Core State, with the Warden gate off (this break is not about it)."""
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    monkeypatch.setenv("TANISHI_GUARD", "0")
    for k in ("DB_PATH", "TANISHI_DB_PATH", "TANISHI_RUNNER_PAUSE_AT", "TANISHI_RUNNER_LEASE_MS"):
        monkeypatch.delenv(k, raising=False)
    # One connection, one thread: the WAL race the refusal guards against cannot happen here, so the test also runs
    # on CI's older SQLite. The refusal itself is not what this test is about.
    import tanishi.missions.runner as runner_mod
    monkeypatch.setattr(runner_mod, "require_safe_sqlite", lambda: sqlite3.sqlite_version)
    return tmp_path


def test_a_contracted_step_whose_connection_drops_after_the_act_is_looked_up_not_rerun(in_process):
    from tanishi import capabilities
    from tanishi.core_state import db, l3
    from tanishi.missions import create_mission
    from tanishi.missions.runner import current_call, run_until_idle
    from tanishi.tools.registry import ToolRegistry

    effects: list[str] = []

    def send(**args):
        effects.append(current_call().idem_key)  # the service received it and acted
        raise ConnectionResetError("connection reset by peer")  # ... and the reply never arrived

    def verify(args, before, res):
        return l3.Verification(ok=True, checked="sent", evidence={"n": len(effects)}, at=l3.now_iso())

    def lookup(idem_key):
        return l3.LookupResult.DONE if idem_key in effects else l3.LookupResult.ABSENT

    contract = l3.CapabilityContract(
        name="brk.send", version=1, tool_name="brk_send", adapter="fake", args_schema={"type": "object"},
        timeout_s=5, permission=l3.Permission.ALONE, cost=l3.CostEstimate(), retry=l3.RetryPolicy(),
        idempotency=l3.Idempotency.LOOKUP, verify="the service has it", personal=False,
        migrated=l3.MigrationStatus.CONTRACT, description="send one message", has_lookup=True,
        updated_at=l3.now_iso())
    reg = ToolRegistry()
    capabilities.register_capability(reg, contract, send, verify=verify, lookup=lookup)
    mid = create_mission("send one message", [{"tool": "brk_send", "input": {}}])
    run_until_idle(reg, max_wall_s=30, require_contract=True)

    c = db.open_db()
    state, key = c.execute("SELECT state, idem_key FROM mission_steps WHERE mission_id=?", (mid,)).fetchone()
    assert effects.count(key) == 1, (f"an unknown outcome was rerun blindly: {effects.count(key)} effects for one "
                                     f"idempotency key, step {state}")


# ---------------------------------------------------------------------------------------------------------------------
# Break 3: one service reply holding a bare NaN (valid for Python's json.loads, so any adapter that parses a reply can
# pass it on) makes the result commit raise ValueError (dumps(allow_nan=False)). The runner crashes with the step in
# `intent`; every restart recovers that step first, looks it up, gets the same reply and crashes again, so no other
# mission ever runs. Untrusted data in a tool result stops all of her missions for good.
# ---------------------------------------------------------------------------------------------------------------------


@needs_safe
def test_a_nan_in_one_service_reply_does_not_stop_every_other_mission(world):
    world.submit(("brk.hostile",))
    other = world.submit(("brk.do",))
    runs = [world.cmd("run", "--until-idle") for _ in range(3)]  # as launchd would restart it
    c = world.db()
    state = c.execute("SELECT state FROM missions WHERE id=?", (other,)).fetchone()[0]
    assert state == "succeeded" and all(r.returncode == 0 for r in runs), (
        f"exit codes {[r.returncode for r in runs]}, the unrelated mission is {state!r}; last stderr: "
        f"{runs[-1].stderr.strip().splitlines()[-1:] if runs[-1].stderr else ''}")


# ---------------------------------------------------------------------------------------------------------------------
# Break 4: a runner whose lease runs out while it is in start-up recovery (stopped at after_lookup, for instance by a
# sleep) is refused at its next write, as it should be, but the Fenced error escapes start(): the process dies with a
# traceback (exit 1) and no lease_refused event, instead of exit 75 with one (F12 contract, sections 2 and 4).
# ---------------------------------------------------------------------------------------------------------------------


@needs_safe
def test_a_runner_whose_lease_expires_during_recovery_exits_75_with_a_lease_refused_event(world):
    world.submit(("brk.do",))
    # D59: recovery now takes only an expired lease (F12 r2), so the killed runner's lease is short enough to expire
    a = world.start("run", "--until-idle", env={"TANISHI_RUNNER_PAUSE_AT": "after_act:0",
                                                "TANISHI_RUNNER_LEASE_MS": "1500"})
    world.procs.append(a)
    assert world.wait_stopped(a)
    os.killpg(a.pid, signal.SIGKILL)
    a.wait()
    r = world.start("run", "--until-idle", env={"TANISHI_RUNNER_PAUSE_AT": "after_lookup:0",
                                                "TANISHI_RUNNER_LEASE_MS": "1500"})
    world.procs.append(r)
    assert world.wait_stopped(r)
    before = dict(world.db().execute("SELECT * FROM mission_steps WHERE seq=0").fetchone())
    time.sleep(2.5)  # the recovery lease runs out while it is stopped
    os.killpg(r.pid, signal.SIGCONT)
    code = r.wait(timeout=60)
    c = world.db()
    assert dict(c.execute("SELECT * FROM mission_steps WHERE seq=0").fetchone()) == before
    refused = c.execute("SELECT count(*) FROM events WHERE kind='lease_refused'").fetchone()[0]
    assert (code, refused) == (75, 1), f"exit {code}, {refused} lease_refused events: {r.stderr.read()[-300:]}"
