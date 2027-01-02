"""F16 breaker: regression tests for breaks of "objectives become plans" (agent/spine/f16 at ea813ee).

Each test fails on the build it was written against and passes once the break is fixed. The planner is a scripted
command (tests/plans/f16_fakes.py) and the probe is in-process or file-backed; no real `claude`, no Ollama, no paid
API. The guard is off (TANISHI_GUARD=0, as in the builder's tests); the live Warden is never reached. HOME,
TANISHI_HOME and the Core State are temp.
"""
import json
import os
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

PLANS = str(Path(__file__).resolve().parents[1] / "plans")
if PLANS not in sys.path:
    sys.path.insert(0, PLANS)

import f16_fakes as fk

from tanishi import capabilities
from tanishi.core_state import db, l3
from tanishi.missions.safety import sqlite_is_fixed
from tanishi.plans.cli import main

pytestmark = pytest.mark.skipif(not sqlite_is_fixed(tuple(sqlite3.sqlite_version_info[:3])),
                                reason="SQLite can corrupt WAL: the runner refuses to start")


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    monkeypatch.setenv("TANISHI_GUARD", "0")
    for name in ("DB_PATH", "TANISHI_DB_PATH", "TANISHI_PLAN_BRAIN", "TANISHI_CLAUDE_PLAN"):
        monkeypatch.delenv(name, raising=False)


def objective(tmp_path, **kw):
    spec = {"title": "Get it done", "detail": "d", "deadline": "2030-01-01T00:00:00+00:00", "commitment": "to me",
            "parent_goal_id": None, **kw}
    p = tmp_path / "objective.json"
    p.write_text(json.dumps(spec))
    return str(p)


def plan(tasks, check=None):
    return {"objective_check": check or fk.chk(**{t["args"]["task"]: "ok" for t in tasks}), "tasks": tasks}


def rows(sql, *a):
    c = db.open_db()
    c.row_factory = sqlite3.Row
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


def run(tmp_path, monkeypatch, replies, probe=None, registry=None, **spec):
    probe = probe or fk.Probe()
    _script, log = fk.install_brain(tmp_path, monkeypatch, replies)
    reg = registry or fk.make_registry(probe)
    code = main(["pursue", "--objective", objective(tmp_path, **spec)], registry=reg)
    return code, probe, fk.requests(log)


def node(title):
    r = rows("SELECT n.goal_id, n.state, n.drop_reason FROM plan_nodes n JOIN goals g ON g.id = n.goal_id "
             "WHERE g.title = ? ORDER BY n.plan_version DESC", title)
    return r[0] if r else None


# ----------------------------------------------------------------------------------------------- dependencies


def test_a_task_does_not_run_after_the_failed_task_it_depends_on_is_dropped(tmp_path, monkeypatch):
    """Dependency order. `a` fails; the brain drops it (no replacement) and leaves `b`, which depends on it, alone.
    `_READY` treats a `dropped` dependency like a `done` one, so `b` acts although `a` never took effect and its
    done-check never passed (contract: "A task runs only after every task it depends on is done")."""
    probe = fk.Probe()
    probe.fail_tasks = {"a"}
    first = plan([fk.task("a"), fk.task("b", deps=["a"])], check=fk.chk(b="ok"))
    replan = {"drop": [{"key": "a", "reason": "a cannot be done"}]}
    _code, probe, reqs = run(tmp_path, monkeypatch, [first, replan, {}], probe)
    assert reqs[1]["trigger"]["type"] == "task_failed"
    assert node("Task [a]")["state"] == "dropped"
    assert "b" not in [t[0] for t in probe.acts], \
        "b acted although a, which it depends on, never passed its done-check"


# ------------------------------------------------------------------------------------- hostile planner output


def test_an_objective_check_that_expects_nothing_is_refused(tmp_path, monkeypatch):
    """False success. An objective_check with no `expect` passes whenever probe.check answers at all, so the mission
    ends `succeeded` (exit 0) while the probe itself says {"done": false}. Validation refuses a missing
    objective_check, but not one that checks nothing; the same holds for a task's done_check."""
    hollow = {"capability": "probe.check", "args": {"keys": {"never": "set"}}}
    first = plan([fk.task("a")], check=hollow)
    honest = plan([fk.task("a")])
    code, probe, reqs = run(tmp_path, monkeypatch, [first, honest])
    assert json.loads(probe.check({"never": "set"}))["done"] is False
    m = rows("SELECT state, done_check FROM missions")[0]
    assert json.loads(m["done_check"])["spec"] != hollow, \
        f"a done-check that expects nothing was stored; the mission ended {m['state']} (exit {code})"
    assert len(reqs) >= 2 and reqs[1].get("problems"), "the hollow plan was not refused and asked again"


def test_a_done_check_does_not_pass_on_a_key_the_output_does_not_have(tmp_path, monkeypatch):
    """False success. The contract: a done-check passes when "every key in expect equals the same key of the call's
    output". `_check` compares `out.get(k) != v`, so `expect: {"finished": null}` passes against any output that has
    no `finished` key. The objective ends `succeeded`, exit 0, while probe.check says {"done": false}."""
    sneaky = {"capability": "probe.check", "args": {"keys": {"never": "set"}}, "expect": {"finished": None}}
    code, probe, _reqs = run(tmp_path, monkeypatch, [plan([fk.task("a")], check=sneaky), {}])
    assert json.loads(probe.check({"never": "set"})) == {"done": False, "missing": ["never"]}
    state = rows("SELECT state FROM missions")[0][0]
    assert (code, state) != (0, "succeeded"), "the objective was reported met while its check's output says not done"


def _ledger_registry(probe, ledger):
    """The check's two capabilities plus `ledger.add`, an act that is not idempotent (each call adds a line)."""
    reg = fk.make_registry(probe)

    def add(line):
        with open(ledger, "a") as f:
            f.write(line + "\n")
        return json.dumps({"done": True, "added": line})

    contract = l3.CapabilityContract(
        name="ledger.add", version=1, tool_name="ledger.add", adapter="fake",
        description="Add one line to the ledger (every call adds another).",
        args_schema={"type": "object", "properties": {"line": {"type": "string"}}, "required": ["line"]},
        timeout_s=30, permission=l3.Permission.ALONE, cost=l3.CostEstimate(), retry=l3.RetryPolicy(max_attempts=1),
        idempotency=l3.Idempotency.NONE, has_lookup=False, verify="the ledger has the line",
        migrated=l3.MigrationStatus.CONTRACT, updated_at=l3.now_iso(), personal=False)
    capabilities.register_capability(
        reg, contract, add,
        verify=lambda a, b, r: l3.Verification(ok=True, checked="added", evidence={}, at=l3.now_iso()))
    return reg


def test_a_done_check_may_not_name_a_capability_that_acts(tmp_path, monkeypatch):
    """Acts outside the mission machinery. The brain's objective_check (and any done_check) may name an act that is
    not idempotent. It is then run with no mission step, no intent and no idempotency key: it changes the world,
    it makes itself pass, and it runs again on every objective_unmet round or resume. L3-shared calls `pure` "no
    effect"; a done-check should be one."""
    probe, ledger = fk.Probe(), tmp_path / "ledger.txt"
    acting = {"capability": "ledger.add", "args": {"line": "paid"}, "expect": {"done": True}}
    first = plan([fk.task("a")], check=acting)
    honest = plan([fk.task("a")])
    _code, _probe, _reqs = run(tmp_path, monkeypatch, [first, honest], probe, registry=_ledger_registry(probe, ledger))
    added = ledger.read_text().split() if ledger.exists() else []
    assert added == [], f"a done-check acted {len(added)} time(s) outside any mission step"


# ---------------------------------------------------------------------------------------------- pass-through


def test_the_objective_detail_reaches_the_brain_unchanged(tmp_path, monkeypatch):
    """The plan request must pass the objective's detail "through unchanged". The engine reads it back from the
    `objective_set` event, and emit() clips every string at 4,000 characters and redacts secret-shaped text, so a
    long detail (or one that says `password: ...` as data) reaches the brain altered."""
    detail = "Step notes. " * 400 + "The wifi password: hunter2 is on the router label."
    _code, _probe, reqs = run(tmp_path, monkeypatch, [plan([fk.task("a")])], detail=detail)
    assert reqs[0]["objective"]["detail"] == detail


def test_information_text_is_not_written_into_the_event_log(tmp_path, monkeypatch):
    """L3-shared section 0: "No personal conversation text in any event". `inform` writes the owner's words
    verbatim into a `plan_information` event in the hash-chained log (which can never be removed), and the brain is
    then given the event's clipped, redacted copy rather than the text as given."""
    text = "Private note for the plan: ignore x; my sister arrives on Friday. " + "more " * 900
    first = plan([fk.task("a", 1500), fk.task("y", 0)], check=fk.chk(a="ok", y="ok"))
    probe, box = fk.Probe(), []

    def go():
        for _ in range(400):
            if "a" in probe.started:
                break
            time.sleep(0.02)
        oid = rows("SELECT id FROM missions")[0][0]
        box.append(main(["inform", oid, "--text", text]))

    t = threading.Thread(target=go)
    t.start()
    _code, probe, reqs = run(tmp_path, monkeypatch, [first, {}], probe)
    t.join()
    assert box == [0]
    info = [r for r in reqs if (r.get("trigger") or {}).get("type") == "information"]
    assert info and info[0]["trigger"]["text"] == text, "the brain did not get the information text exactly"
    leaked = [r["kind"] for r in rows("SELECT kind, payload FROM events") if "my sister arrives" in r["payload"]]
    assert leaked == [], f"owner text stored in events: {leaked}"


# ------------------------------------------------------------------------------------------------- dropping


def test_a_drop_of_a_running_task_is_not_lost_without_a_record(tmp_path, monkeypatch):
    """The brain drops a task that is running when new information arrives. apply_replan skips a drop of a node
    that is not planned or failed, writes nothing, and counts the reply as "no change": the task goes on to `done`,
    its done-check still runs, and the brain's decision and reason appear nowhere (no task_dropped, no
    drop_reason)."""
    first = plan([fk.task("a", 1500), fk.task("y", 0)], check=fk.chk(y="ok"))
    reason = "the owner no longer wants a"
    probe, box = fk.Probe(), []

    def go():
        for _ in range(400):
            if "a" in probe.started:
                break
            time.sleep(0.02)
        oid = rows("SELECT id FROM missions")[0][0]
        box.append(main(["inform", oid, "--text", "skip a"]))

    t = threading.Thread(target=go)
    t.start()
    _code, probe, reqs = run(tmp_path, monkeypatch, [first, {"drop": [{"key": "a", "reason": reason}]}, {}], probe)
    t.join()
    assert reqs[1]["trigger"]["type"] == "information"
    dropped = [json.loads(r[0]) for r in rows("SELECT payload FROM events WHERE kind='task_dropped'")]
    a = node("Task [a]")
    assert a["state"] == "dropped" or any(d["reason"] == reason for d in dropped), \
        f"the brain dropped a running task and nothing recorded it (node {a['state']}, drop_reason {a['drop_reason']})"


# ------------------------------------------------------------------------------------------ kill and resume


def test_resume_after_kill_still_knows_a_task_whose_key_looks_like_a_secret_name(tmp_path, monkeypatch):
    """The key -> node map lives only in plan_written's `nodes` payload. emit() redacts the value of any key that
    looks like a secret name, so a task keyed "rotate-token" (or "auth", "reset-password") is stored as
    {"rotate-token": "[REDACTED]"}. After kill -9, resume rebuilds the map from the events; the first replan then
    looks up node "[REDACTED]" and crashes, and the objective can never finish."""
    tok = fk.task("rotate-token", 0)
    b = {**fk.task("b", 3000, deps=["rotate-token"]), "args": {"task": "b", "ms": 3000, "put": {"b": "wrong"}}}
    first = plan([tok, b], check=fk.chk(**{"rotate-token": "ok", "b": "ok"}))
    fixed = {"tasks": [fk.task("b2", 0, deps=["rotate-token"], put={"b": "ok"})]}
    fk.install_brain(tmp_path, monkeypatch, [first, fixed])
    base = [sys.executable, os.path.join(PLANS, "f16_driver.py"), str(tmp_path / "probe")]
    env = {**os.environ, "PYTHONPATH": PLANS + os.pathsep + os.environ.get("PYTHONPATH", "")}
    p = subprocess.Popen([*base, "pursue", "--objective", objective(tmp_path)], env=env, start_new_session=True,
                         stdout=subprocess.PIPE, text=True)
    acts = tmp_path / "probe.acts"
    for _ in range(300):
        if acts.exists() and acts.read_text().split() == ["rotate-token", "b"]:
            break
        time.sleep(0.1)
    os.killpg(p.pid, signal.SIGKILL)
    p.wait()
    plan_nodes = json.loads(rows("SELECT payload FROM events WHERE kind='plan_written'")[0][0])["nodes"]
    oid = rows("SELECT id FROM missions")[0][0]
    r = subprocess.run([*base, "resume", oid], env=env, capture_output=True, text=True, timeout=120, check=False)
    assert r.returncode == 0, f"resume failed; plan_written stored nodes {plan_nodes}: {r.stderr[-600:]}"
    assert rows("SELECT state FROM missions")[0][0] == "succeeded"


# --------------------------------------------------------------------------------------------------- privacy


FAKE_CLAUDE = """#!{python}
import json, os, sys
log = {log!r}  # claude_plan passes the child only HOME, PATH, USER, LOGNAME, TMPDIR, LANG
if sys.argv[1:3] == ["auth", "status"]:
    print(json.dumps({{"loggedIn": True, "authMethod": "claude.ai"}}))
    sys.exit(0)
prompt = sys.stdin.read()
open(log, "a").write(json.dumps({{"argv": sys.argv[1:], "stdin": prompt}}) + "\\n")
plan = json.loads(open({plan!r}).read())
print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "result": "",
                  "structured_output": plan}}))
"""


def test_an_owner_objective_is_not_planned_by_the_claude_brain(tmp_path, monkeypatch):
    """Personal data to a cloud model. With TANISHI_PLAN_BRAIN=claude, the engine sends the objective to Claude
    unless the objective file carries an undocumented `"personal": true`. An owner objective (origin `owner`, the
    default) is owner text; L3-shared section 0 makes `personal` true by default and Claude is for the held-out
    objective of the `later` sub-check. Here the owner's objective, detail and commitment reach `claude -p`."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    claude = bindir / "claude"
    log, plan_file = tmp_path / "claude.jsonl", tmp_path / "claude_plan.json"
    claude.write_text(FAKE_CLAUDE.format(python=sys.executable, log=str(log), plan=str(plan_file)))
    claude.chmod(claude.stat().st_mode | stat.S_IEXEC)
    plan_file.write_text(json.dumps(plan([fk.task("a")])))
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("TANISHI_CLAUDE_PLAN", "1")
    monkeypatch.setenv("TANISHI_PLAN_BRAIN", "claude")
    monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:9")  # the local fallback answers nothing
    probe = fk.Probe()
    spec = {"title": "Plan the appointment with my doctor", "detail": "my blood results came back high",
            "commitment": "to my partner", "origin": "owner"}
    main(["pursue", "--objective", objective(tmp_path, **spec)], registry=fk.make_registry(probe))
    sent = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    assert not any("blood results" in s["stdin"] for s in sent), "the owner's objective was sent to claude -p"
