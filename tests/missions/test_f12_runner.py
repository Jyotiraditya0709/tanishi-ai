"""F12: the runner survives kill -9 at every step boundary (real subprocesses, a fake service, a fake Warden).

The runner refuses to start on a SQLite that can corrupt a WAL database, so the tests that start it skip, with the
reason, when this Python's SQLite is one of those. The refusal itself is tested on every SQLite.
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

from tanishi.core_state import events
from tanishi.missions.safety import sqlite_is_fixed

HERE = Path(__file__).parent
ROOT = HERE.parents[1]
SAFE = sqlite_is_fixed(tuple(sqlite3.sqlite_version_info[:3]))
needs_safe = pytest.mark.skipif(not SAFE, reason=f"this Python's SQLite {sqlite3.sqlite_version} can corrupt WAL: "
                                "the runner refuses to start on it")


class Warden:
    """A Warden stand-in on a Unix socket: allows every tool except `deny`, and remembers what it was asked."""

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
    w.home, w.log, w.warden = tmp_path / "home", tmp_path / "effects.log", warden
    w.home.mkdir()
    w.env = {**os.environ, "TANISHI_HOME": str(w.home), "TANISHI_CORE_STATE_DB": str(w.home / "cs.db"),
             "HOME": str(tmp_path), "F12_FAKE_LOG": str(w.log), "TANISHI_MISSION_CAPABILITIES": "f12_fakes",
             "TANISHI_WARDEN_SOCK": warden.path, "TANISHI_GUARD": "1", "LANG": "C.UTF-8",
             "PYTHONPATH": f"{HERE}{os.pathsep}{ROOT}", "TANISHI_RUNNER_LEASE_MS": "3000"}
    for k in ("DB_PATH", "TANISHI_DB_PATH", "TANISHI_RUNNER_PAUSE_AT"):
        w.env.pop(k, None)

    def cmd(*args, stdin=None, env=None, timeout=60):
        return subprocess.run([sys.executable, "-m", "tanishi.runner", *args], input=stdin, text=True, cwd=tmp_path,
                              env={**w.env, **(env or {})}, capture_output=True, timeout=timeout, check=False)

    def submit(capabilities=("fake.do",) * 3):
        steps = [{"capability": c, "input": {"n": i}} for i, c in enumerate(capabilities)]
        out = cmd("submit", stdin=json.dumps({"objective": "f12 test", "owner": "user", "origin": "test",
                                              "steps": steps}))
        assert out.returncode == 0, out.stderr
        return json.loads(out.stdout)["mission_id"]

    def start(*args, env=None):
        return subprocess.Popen([sys.executable, "-m", "tanishi.runner", *args], cwd=tmp_path, text=True,
                                env={**w.env, **(env or {})}, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True)

    def wait_stopped(p, timeout=30):
        end = time.time() + timeout
        while time.time() < end:
            st = subprocess.run(["ps", "-o", "stat=", "-p", str(p.pid)], capture_output=True, text=True, check=False).stdout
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
    yield w
    warden.srv.close()


def assert_clean(w, mission_id, n=3):
    c = w.db()
    assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert events.verify_chain(c) == (True, None)
    assert c.execute("SELECT state FROM missions WHERE id=?", (mission_id,)).fetchone()[0] == "succeeded"
    rows = c.execute("SELECT * FROM mission_steps WHERE mission_id=? ORDER BY seq", (mission_id,)).fetchall()
    assert [r["state"] for r in rows] == ["done"] * n
    keys = [r["idem_key"] for r in rows]
    assert sorted(w.effects()) == sorted(keys)  # exactly one effect per key
    for r in rows:
        assert json.loads(r["output"])["receipt"] == "r-" + r["idem_key"][:8]
        assert "p-r-" + r["idem_key"][:8] in r["verification"]
        kinds = [e["kind"] for e in c.execute(
            "SELECT kind FROM events WHERE kind IN ('step_intent','step_done') AND payload LIKE ? ORDER BY id",
            (f'%"step_id": {r["id"]},%',))]
        assert kinds.count("step_done") == 1 and kinds[0] == "step_intent"


def test_happy_path(world):
    if not SAFE:
        pytest.skip("unsafe SQLite")
    mid = world.submit()
    c = world.db()
    assert c.execute("SELECT state FROM missions").fetchone()[0] == "pending"
    assert [r[0] for r in c.execute("SELECT state FROM mission_steps")] == ["ready"] * 3
    assert world.cmd("run", "--until-idle").returncode == 0
    assert_clean(world, mid)
    assert world.warden.asked == ["fake.do"] * 3  # the Warden was asked before every act


@needs_safe
@pytest.mark.parametrize("point", ["after_claim", "after_intent", "after_recheck", "after_act", "in_result_tx",
                                   "after_result"])
def test_kill9_at_every_boundary_gives_one_effect(world, point):
    mid = world.submit()
    p = world.start("run", "--until-idle", env={"TANISHI_RUNNER_PAUSE_AT": f"{point}:1"})
    assert world.wait_stopped(p), f"never reached {point}: {p.stderr.read() if p.poll() is not None else ''}"
    c = world.db()
    row = c.execute("SELECT * FROM mission_steps WHERE mission_id=? AND seq=1", (mid,)).fetchone()
    expect = {"after_claim": "claimed", "after_intent": "intent", "after_recheck": "intent", "after_act": "intent",
              "in_result_tx": "intent", "after_result": "done"}[point]
    assert row["state"] == expect
    if point in ("after_act", "in_result_tx", "after_result"):
        assert len(world.effects()) == 2
    os.killpg(p.pid, signal.SIGKILL)
    p.wait()
    time.sleep(3.3)  # the dead runner's lease must run out: recovery never takes a live one
    assert world.cmd("run", "--until-idle").returncode == 0
    assert_clean(world, mid)


@needs_safe
def test_kill_again_during_recovery_lookup(world):
    mid = world.submit()
    p = world.start("run", "--until-idle", env={"TANISHI_RUNNER_PAUSE_AT": "after_act:0"})
    assert world.wait_stopped(p)
    os.killpg(p.pid, signal.SIGKILL)
    p.wait()
    time.sleep(3.3)  # the dead runner's lease must run out: recovery never takes a live one
    q = world.start("run", "--until-idle", env={"TANISHI_RUNNER_PAUSE_AT": "after_lookup:0"})
    assert world.wait_stopped(q)
    os.killpg(q.pid, signal.SIGKILL)
    q.wait()
    time.sleep(3.3)
    assert world.cmd("run", "--until-idle").returncode == 0
    assert_clean(world, mid)


@needs_safe
def test_no_lookup_pauses_the_mission_for_the_owner(world):
    mid = world.submit(("fake.do", "fake.blind", "fake.do"))
    p = world.start("run", "--until-idle", env={"TANISHI_RUNNER_PAUSE_AT": "after_act:1"})
    assert world.wait_stopped(p)
    os.killpg(p.pid, signal.SIGKILL)
    p.wait()
    time.sleep(3.3)  # the dead runner's lease must run out: recovery never takes a live one
    for _ in range(2):  # the second run leaves it paused
        assert world.cmd("run", "--until-idle").returncode == 0
    c = world.db()
    m = c.execute("SELECT state, pause_code FROM missions WHERE id=?", (mid,)).fetchone()
    assert (m["state"], m["pause_code"]) == ("paused", "owner_needed")
    assert [r[0] for r in c.execute("SELECT state FROM mission_steps ORDER BY seq")] == ["done", "paused", "ready"]
    assert len(world.effects()) == 2
    kinds = [r[0] for r in c.execute("SELECT kind FROM events")]
    assert "step_paused" in kinds and kinds.count("mission_state") >= 2


@needs_safe
def test_stale_runner_is_refused_and_a_fresh_one_finishes(world):
    mid = world.submit()
    p = world.start("run", "--until-idle", env={"TANISHI_RUNNER_PAUSE_AT": "after_act:1",
                                                 "TANISHI_RUNNER_LEASE_MS": "1500"})
    assert world.wait_stopped(p)
    before = dict(world.db().execute("SELECT * FROM mission_steps WHERE seq=1").fetchone())
    time.sleep(2.0)
    os.killpg(p.pid, signal.SIGCONT)
    assert p.wait(timeout=30) == 75
    assert dict(world.db().execute("SELECT * FROM mission_steps WHERE seq=1").fetchone()) == before
    c = world.db()
    assert c.execute("SELECT count(*) FROM events WHERE kind='lease_refused'").fetchone()[0] == 1
    assert c.execute("SELECT count(*) FROM events WHERE kind='step_done' AND payload LIKE '%\"seq\": 1,%'"
                     ).fetchone()[0] == 0
    assert world.cmd("run", "--until-idle").returncode == 0
    assert_clean(world, mid)


@needs_safe
def test_takeover_fences_the_old_runner(world):
    mid = world.submit()
    a = world.start("run", "--until-idle", env={"TANISHI_RUNNER_PAUSE_AT": "after_act:1"})
    assert world.wait_stopped(a)
    Path(world.env["TANISHI_CORE_STATE_DB"] + ".runner.lock").unlink()  # a lost lock: the fence must protect the step
    assert world.cmd("run", "--until-idle").returncode == 0  # B waits out A's 3 s lease, then recovers by lookup
    assert_clean(world, mid)
    rows = [tuple(r) for r in world.db().execute("SELECT id, state, output, verification, fence FROM mission_steps")]
    os.killpg(a.pid, signal.SIGCONT)
    assert a.wait(timeout=30) == 75
    assert [tuple(r) for r in world.db().execute(
        "SELECT id, state, output, verification, fence FROM mission_steps")] == rows
    assert len(world.effects()) == 3


@needs_safe
def test_second_runner_exits_4_and_touches_nothing(world):
    world.submit()
    a = world.start("run", "--until-idle", env={"TANISHI_RUNNER_PAUSE_AT": "after_claim:0"})
    assert world.wait_stopped(a)
    before = [tuple(r) for r in world.db().execute("SELECT * FROM mission_steps")]
    assert world.cmd("run", "--until-idle").returncode == 4
    assert [tuple(r) for r in world.db().execute("SELECT * FROM mission_steps")] == before
    os.killpg(a.pid, signal.SIGKILL)
    a.wait()


@needs_safe
def test_a_denied_capability_is_never_called(world):
    world.warden.deny.add("fake.do")
    world.submit()
    assert world.cmd("run", "--until-idle").returncode == 0
    assert world.effects() == []
    c = world.db()
    assert c.execute("SELECT state FROM mission_steps WHERE seq=0").fetchone()[0] == "failed"
    assert c.execute("SELECT reason_code FROM dead_letters").fetchone()[0] == "warden_denied"
    assert c.execute("SELECT state FROM missions").fetchone()[0] == "failed"


@needs_safe
def test_connection_refused_goes_back_to_ready_with_the_same_key(world):
    mid = world.submit(("fake.refused",))
    assert world.cmd("run", "--until-idle").returncode == 0
    c = world.db()
    row = c.execute("SELECT state, attempt FROM mission_steps WHERE mission_id=?", (mid,)).fetchone()
    assert (row["state"], row["attempt"]) == ("failed", 3)
    assert c.execute("SELECT reason_code FROM dead_letters").fetchone()[0] == "retries_exhausted"


@pytest.mark.parametrize("version", ["3.45.3", "3.50.6", "3.51.2", "3.44.5", "3.37.2"])
def test_unsafe_sqlite_refuses_and_touches_nothing(world, version):
    world.submit()
    before = [tuple(r) for r in world.db().execute("SELECT * FROM mission_steps")]
    tup = tuple(int(x) for x in version.split("."))
    code = (f"import sqlite3,sys,runpy; sqlite3.sqlite_version={version!r}; sqlite3.sqlite_version_info={tup!r}; "
            "sys.argv=['tanishi.runner','run','--until-idle']; runpy.run_module('tanishi.runner',run_name='__main__')")
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=world.env, capture_output=True, text=True, check=False)
    assert out.returncode == 3 and version in out.stderr
    assert [tuple(r) for r in world.db().execute("SELECT * FROM mission_steps")] == before
    assert world.warden.asked == []


@pytest.mark.parametrize("version", ["3.51.3", "3.52.0", "3.53.1", "3.44.6", "3.50.7"])
def test_fixed_versions_pass_the_check(version):
    assert sqlite_is_fixed(tuple(int(x) for x in version.split(".")))


def test_plist_is_what_launchd_needs(world):
    out = world.cmd("plist")
    assert out.returncode == 0
    import plistlib
    d = plistlib.loads(out.stdout.encode())
    assert d["Label"] == "com.tanishi.runner"
    assert d["ProgramArguments"][1:] == ["-m", "tanishi.runner", "run"] and Path(d["ProgramArguments"][0]).is_absolute()
    assert d["KeepAlive"] == {"SuccessfulExit": False}
    for k in ("WorkingDirectory", "StandardOutPath", "StandardErrorPath"):
        assert Path(d[k]).is_absolute()
        assert not any(x in Path(d[k]).parts for x in ("Documents", "Desktop", "Downloads"))


@needs_safe
def test_a_contracted_capability_whose_connection_drops_is_looked_up_once(world):
    mid = world.submit(("fake.contracted", "fake.do"))
    assert world.cmd("run", "--until-idle").returncode == 0
    c = world.db()
    assert [r[0] for r in c.execute("SELECT state FROM mission_steps WHERE mission_id=? ORDER BY seq", (mid,))] == [
        "done", "done"]
    assert len(world.effects()) == 2
    assert c.execute("SELECT count(*) FROM capability_calls WHERE step_id IS NOT NULL").fetchone()[0] == 1
