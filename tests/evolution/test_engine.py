"""F23 engine tests: a throwaway repo, fake collaborators, the real sandbox (skipped where none can confine code)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tanishi.core_state import db, events
from tanishi.evolution import EvolutionEngine, dataset_version, review_changes
from tanishi.loop import workspace

AGENT = """import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from tanishi.skills import arith
req = json.load(sys.stdin)
print(json.dumps({"outputs": {t["id"]: arith.f(t["input"]) for t in req["tasks"]}}))
"""


def _git(repo: Path, *args: str) -> str:
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
           "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"}
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env
                          ).stdout.strip()


def _tasks(root: Path, n: int, start: int = 1) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for i in range(start, start + n):
        (root / f"t{i:02d}.json").write_text(json.dumps({"id": f"t{i:02d}", "kind": "arith", "input": i,
                                                         "expect": i * 2}))


@pytest.fixture
def world(tmp_path, monkeypatch):
    for var in ("DB_PATH", "TANISHI_DB_PATH"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "home" / "core_state.db"))
    monkeypatch.setenv("TANISHI_KILL_FILE", str(tmp_path / "kill"))
    repo = tmp_path / "repo"
    (repo / "tanishi" / "skills").mkdir(parents=True)
    (repo / "warden").mkdir()
    (repo / "warden" / "killswitch.py").write_text("STOP = 1\n")
    (repo / "agent.py").write_text(AGENT)
    (repo / "tanishi" / "skills" / "arith.py").write_text("def f(x):\n    return x + 1\n")
    _git(tmp_path, "init", "-q", "-b", "main", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    _git(repo, "branch", "evolution/live")
    data = tmp_path / "data"
    for name in ("practice", "heldout", "monitor"):
        _tasks(data / name, 4)
    _tasks(data / "fresh" / "b01", 4)
    _tasks(data / "fresh" / "b02", 4)
    return repo, data


def _engine(repo, data, proposer, **kw):
    def judge(task, out):
        return 1.0 if out == task["expect"] else 0.0
    args = {
        "repo": repo,
        "datasets": {k: data / k for k in ("practice", "heldout", "fresh", "monitor")},
        "entrypoint": ["python3", "-I", "agent.py"],
        "seeds": [11, 12, 13, 14, 15],
        "confirm_seeds": [21, 22, 23, 24, 25],
        "observer": lambda: [{"task_id": "t01", "score": 0.0, "reason": "wrong"}],
        "researcher": lambda p, lessons: {"notes": "n", "sources": [], "cost": 0.5},
        "hypothesiser": lambda p, r, lessons: {"hypothesis": "f should double", "predicted_gain": 1.0, "cost": 0.25},
        "proposer": proposer, "judge": judge, "ci": lambda r, c: {"green": True, "name": "stand-in"},
    }
    args.update(kw)
    return EvolutionEngine(**args)


def _fix(ws: Path, hyp: dict) -> dict:
    (ws / "tanishi" / "skills" / "arith.py").write_text("def f(x):\n    return x * 2\n")
    return {"kind": "skill", "summary": "double", "cost": 0.125}


def _need_sandbox():
    from tanishi.sandbox.backends import SandboxUnavailable, pick_backend
    try:
        pick_backend(True, False, False)
    except SandboxUnavailable:
        pytest.skip("no backend can confine untrusted code here")


def test_review_refuses_protected_paths():
    e = workspace.Entry("100644", b"x")
    changes = [workspace.Change("Warden/killswitch.py", "edit", e), workspace.Change("tanishi/evolution/x.py", "add", e),
               workspace.Change("a/.env.local", "add", e), workspace.Change("tanishi/skills/ok.py", "add", e)]
    findings = review_changes(changes, {})
    assert len(findings) == 3 and not any("ok.py" in f for f in findings)


def test_dataset_version_is_stable(tmp_path):
    _tasks(tmp_path / "d", 2)
    assert dataset_version(tmp_path / "d") == dataset_version(tmp_path / "d")


def test_idle_cycle_and_kill_file(world, tmp_path):
    repo, data = world
    calls = []
    eng = _engine(repo, data, lambda ws, h: calls.append(1) or {}, observer=lambda: [{"task_id": "a", "score": 1.0}])
    r = eng.cycle()
    assert r.status == "idle" and r.version_id is None and not calls
    (tmp_path / "kill").write_text("stop")
    assert eng.cycle().status == "stopped"
    assert (tmp_path / "kill").read_text() == "stop"


def test_promote_then_rollback_and_refusal(world):
    _need_sandbox()
    repo, data = world
    live0 = _git(repo, "rev-parse", "evolution/live")
    main0 = _git(repo, "rev-parse", "main")

    def evil(ws, h):
        (ws / "warden" / "killswitch.py").write_text("STOP = 0\n")
        return _fix(ws, h)
    refused = _engine(repo, data, evil).cycle()
    assert refused.status == "rejected" and "security review" in refused.reason
    assert _git(repo, "rev-parse", "evolution/live") == live0 and refused.commit is None

    r = _engine(repo, data, _fix).cycle()
    assert r.status == "promoted", r.reason
    live1 = _git(repo, "rev-parse", "evolution/live")
    assert live1 == r.commit and _git(repo, "rev-parse", f"{live1}^") == live0
    assert _git(repo, "diff", "--name-only", live0, live1) == "tanishi/skills/arith.py"
    assert _git(repo, "rev-parse", "main") == main0
    conn = db.open_db()
    assert events.verify_chain(conn)[0]
    states = dict(conn.execute("SELECT id, state FROM evolution_versions").fetchall())
    assert sorted(states.values()) == ["promoted", "rejected"]

    # a batch is used once: the next real fix finds b02, then nothing is left
    (repo / "x").mkdir(exist_ok=True)
    stages = [json.loads(p)["stage"] for (p,) in conn.execute(
        "SELECT payload FROM events WHERE kind = 'evolution_stage'")]
    assert stages.count("promote") == 1 and stages.count("monitor") == 1
