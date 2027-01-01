"""F16 on a fake probe and a scripted planner: what the plan layer does with a plan."""
import json
import sqlite3
import threading
import time

import f16_fakes as fk
import pytest

from tanishi.core_state import db, events
from tanishi.missions.safety import sqlite_is_fixed
from tanishi.plans.cli import main

pytestmark = pytest.mark.skipif(not sqlite_is_fixed(tuple(sqlite3.sqlite_version_info[:3])),
                                reason="SQLite can corrupt WAL: the runner refuses to start")


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    monkeypatch.setenv("TANISHI_GUARD", "0")


def objective(tmp_path, **kw):
    spec = {"title": "Get it done", "detail": "d", "deadline": "2030-01-01T00:00:00+00:00", "commitment": "to me",
            "parent_goal_id": None, **kw}
    p = tmp_path / "objective.json"
    p.write_text(json.dumps(spec))
    return str(p)


def run(tmp_path, monkeypatch, replies, probe=None, args=(), after=None):
    probe = probe or fk.Probe()
    _script, log = fk.install_brain(tmp_path, monkeypatch, replies)
    reg = fk.make_registry(probe)
    code = main(["pursue", "--objective", objective(tmp_path), *args], registry=reg)
    return code, probe, fk.requests(log)


def rows(sql, *a):
    c = db.open_db()
    c.row_factory = sqlite3.Row
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


def plan(tasks, check=None, projects=None):
    out = {"objective_check": check or fk.chk(**{t["args"]["task"]: "ok" for t in tasks}), "tasks": tasks}
    if projects:
        out["projects"] = projects
    return out


def test_parallel_order_and_stored_plan(tmp_path, monkeypatch):
    tasks = [fk.task("a", 800), fk.task("b", 800), fk.task("c", 800), fk.task("d", 0, deps=["a", "b", "c"])]
    code, probe, reqs = run(tmp_path, monkeypatch, [plan(tasks, projects=[{"key": "p", "title": "P", "commitment": "x"}])])
    assert code == 0 and len(reqs) == 1
    assert reqs[0]["kind"] == "plan" and {c["name"] for c in reqs[0]["capabilities"]} == {"probe.act", "probe.check"}
    acts = {t: (s, e) for t, s, e in probe.acts}
    for x, y in (("a", "b"), ("a", "c"), ("b", "c")):
        assert min(acts[x][1], acts[y][1]) - max(acts[x][0], acts[y][0]) > 0.5
    assert acts["d"][0] >= max(acts[t][1] for t in "abc")
    m = rows("SELECT * FROM missions")[0]
    assert m["state"] == "succeeded" and m["plan_version"] == 1 and json.loads(m["done_check"])["written_at"]
    nodes = rows("SELECT n.*, g.title FROM plan_nodes n JOIN goals g ON g.id=n.goal_id WHERE kind='task'")
    assert {n["state"] for n in nodes} == {"done"} and len(nodes) == 4
    assert len(rows("SELECT 1 FROM mission_steps WHERE state='done'")) == 4
    assert len(rows("SELECT 1 FROM plan_deps")) == 3
    assert db.open_db().execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert events.verify_chain(db.open_db())


def test_refused_replies_never_run(tmp_path, monkeypatch):
    good = plan([fk.task("a")])
    bad_cap = plan([{**fk.task("a"), "capability": "nope"}])
    no_check = {"tasks": [fk.task("a")]}
    cyc = plan([fk.task("a", deps=["b"]), fk.task("b", deps=["a"])])
    late = plan([fk.task("a", deadline="2031-01-01T00:00:00+00:00")])
    dangling = plan([fk.task("a", deps=["zz"])])
    nodc = plan([{k: v for k, v in fk.task("a").items() if k != "done_check"}])
    code, probe, reqs = run(tmp_path, monkeypatch, [bad_cap, no_check, cyc, late, dangling, nodc, good][:6] + [good])
    assert code == 1  # six refusals in a row: no plan
    assert probe.acts == [] and rows("SELECT 1 FROM plan_nodes") == []
    assert all("problems" in r for r in reqs[1:]) and "problems" not in reqs[0]
    assert len(reqs) == 5


def test_refused_then_valid_runs(tmp_path, monkeypatch):
    code, probe, reqs = run(tmp_path, monkeypatch, [plan([{**fk.task("a"), "capability": "nope"}]), plan([fk.task("a")])])
    assert code == 0 and [t[0] for t in probe.acts] == ["a"] and len(reqs) == 2 and reqs[1]["problems"]


def test_failure_is_replanned_and_dependent_waits(tmp_path, monkeypatch):
    probe = fk.Probe()
    probe.fail_tasks = {"a"}
    first = plan([fk.task("a"), fk.task("b", deps=["a"])], check=fk.chk(a="ok", b="ok"))
    replan = {"tasks": [fk.task("a2", put={"a": "ok"}), fk.task("b", deps=["a2"])]}
    code, probe, reqs = run(tmp_path, monkeypatch, [first, replan], probe)
    assert code == 0
    assert reqs[1]["kind"] == "replan" and reqs[1]["trigger"]["type"] == "task_failed" and reqs[1]["trigger"]["task"] == "a"
    assert [t[0] for t in probe.acts].count("b") == 1 and [t[0] for t in probe.acts][:1] == ["a"]
    states = {r["title"]: r["state"] for r in rows("SELECT g.title, n.state FROM plan_nodes n JOIN goals g ON g.id=n.goal_id WHERE kind='task'")}
    assert states["Task [a]"] == "failed" and states["Task [a2]"] == "done"
    assert rows("SELECT plan_version FROM missions")[0][0] == 2
    assert json.loads(rows("SELECT payload FROM events WHERE kind='plan_replanned'")[0][0])["why"]["type"] == "task_failed"


def test_done_check_honest(tmp_path, monkeypatch):
    lying = {**fk.task("a"), "args": {"task": "a", "ms": 0, "put": {"a": "wrong"}}}
    first = plan([lying], check=fk.chk(a="ok"))
    replan = {"tasks": [fk.task("a")]}
    code, _probe, reqs = run(tmp_path, monkeypatch, [first, replan])
    assert code == 0 and reqs[1]["trigger"]["type"] == "task_failed"
    assert {r["state"] for r in rows("SELECT state FROM plan_nodes")} == {"failed", "done"}


def _inform_when(probe, task_name, oid_box, text):
    def go():
        for _ in range(400):
            if task_name in probe.started:
                break
            time.sleep(0.02)
        c = db.open_db()
        oid = c.execute("SELECT id FROM missions").fetchone()[0]
        c.close()
        oid_box.append(main(["inform", oid, "--text", text]))
    t = threading.Thread(target=go)
    t.start()
    return t


def test_information_replans_and_drop_is_recorded(tmp_path, monkeypatch):
    first = plan([fk.task("a", 1500), fk.task("x", 0, deps=["a"]), fk.task("y", 0)], check=fk.chk(a="ok", y="ok"))
    reply = {"drop": [{"key": "x", "reason": "the owner no longer wants x"}]}
    probe, box = fk.Probe(), []
    t = _inform_when(probe, "a", box, "new info: skip x")
    code, probe, reqs = run(tmp_path, monkeypatch, [first, reply], probe)
    t.join()
    assert code == 0 and box == [0]
    assert reqs[1]["trigger"] == {"type": "information", "text": "new info: skip x"}
    assert "x" not in [a[0] for a in probe.acts]
    x = rows("SELECT n.state, n.drop_reason, n.goal_id FROM plan_nodes n JOIN goals g ON g.id=n.goal_id WHERE g.title='Task [x]'")[0]
    assert x["state"] == "dropped" and x["drop_reason"] == "the owner no longer wants x"
    ev = [json.loads(r[0]) for r in rows("SELECT payload FROM events WHERE kind='task_dropped'")]
    assert ev == [{"mission_id": ev[0]["mission_id"], "node_id": x["goal_id"], "reason": "the owner no longer wants x"}]
    assert json.loads(rows("SELECT payload FROM events WHERE kind='plan_replanned'")[0][0])["why"]["type"] == "information"
    assert "y" in [a[0] for a in probe.acts]


def test_objective_unmet_fails(tmp_path, monkeypatch):
    first = plan([fk.task("a")], check=fk.chk(z="never"))
    code, _probe, reqs = run(tmp_path, monkeypatch, [first, {}])
    assert code == 1 and reqs[1]["trigger"]["type"] == "objective_unmet"
    assert rows("SELECT state FROM missions")[0][0] == "failed"


def test_objective_check_stored_before_first_act(tmp_path, monkeypatch):
    seen = []
    probe = fk.Probe()
    orig = probe.act

    def act(task, ms=0, put=None):
        seen.append(rows("SELECT done_check, plan_version FROM missions")[0][:])
        return orig(task, ms, put)
    probe.act = act
    code, _probe, _ = run(tmp_path, monkeypatch, [plan([fk.task("a")])], probe)
    assert code == 0 and seen[0][1] == 1 and json.loads(seen[0][0])["spec"]["capability"] == "probe.check"


def test_resume_after_kill_9(tmp_path, monkeypatch):
    import os
    import signal
    import subprocess
    import sys
    a, b = fk.task("a", 0), fk.task("b", 4000, deps=["a"])
    fk.install_brain(tmp_path, monkeypatch, [plan([a, b])])
    base = [sys.executable, os.path.join(os.path.dirname(__file__), "f16_driver.py"), str(tmp_path / "probe")]
    env = {**os.environ, "PYTHONPATH": os.path.dirname(__file__) + os.pathsep + os.environ.get("PYTHONPATH", "")}
    p = subprocess.Popen([*base, "pursue", "--objective", objective(tmp_path)], env=env, start_new_session=True,
                         stdout=subprocess.PIPE, text=True)
    for _ in range(300):  # wait until b is in flight
        if os.path.exists(str(tmp_path / "probe.acts")) and (tmp_path / "probe.acts").read_text().split() == ["a", "b"]:
            break
        time.sleep(0.1)
    os.killpg(p.pid, signal.SIGKILL)
    p.wait()
    oid = rows("SELECT id FROM missions")[0][0]
    r = subprocess.run([*base, "resume", oid], env=env, capture_output=True, text=True, timeout=120, check=False)
    assert r.returncode == 0, r.stderr
    acts = (tmp_path / "probe.acts").read_text().split()
    assert acts.count("a") == 1 and acts.count("b") == 2
    assert len(fk.requests(tmp_path / "requests.jsonl")) == 1
    assert rows("SELECT state FROM missions")[0][0] == "succeeded"
