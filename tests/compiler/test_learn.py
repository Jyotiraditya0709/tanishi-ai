"""F21 builder tests for tanishi.compiler.learn, against a stand-in Ollama (tests/compiler/learn_helpers.py).

These run the real Arena (sandbox-exec on macOS) and the real F04 judge; they are skipped where sandbox-exec is not
available or cannot nest."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from tests.compiler import learn_helpers as H

HERE = Path(__file__).parent
pytestmark = pytest.mark.skipif(shutil.which("sandbox-exec") is None, reason="needs macOS sandbox-exec")


@pytest.fixture
def env(tmp_path):
    model = H.Model()
    home = tmp_path / "home"
    home.mkdir()
    e = {**{k: v for k, v in os.environ.items() if k not in ("DB_PATH", "TANISHI_DB_PATH")},
         "HOME": str(home), "TANISHI_HOME": str(home), "TANISHI_CORE_STATE_DB": str(home / "cs.db"),
         "TMPDIR": str(home), "OLLAMA_BASE_URL": f"http://127.0.0.1:{model.port}", "TANISHI_GUARD": "0",
         "PYTHONPATH": os.pathsep.join([str(HERE), str(Path(__file__).parents[2])]), "LANG": "C.UTF-8"}
    base = tmp_path / "base.json"
    base.write_text(json.dumps({"name": "b", "model": "stub:1", "system": "Answer with a number.", "options": {}}))
    yield type("E", (), {"env": e, "model": model, "tmp": tmp_path, "base": base, "home": home})
    model.stop()


def learn(ctx, *args):
    return subprocess.run([sys.executable, "-m", "tanishi.compiler.learn", *map(str, args)], env=ctx.env,
                          cwd=ctx.home, capture_output=True, text=True, timeout=600, check=False)


def rows(ctx, sql):
    c = sqlite3.connect(ctx.env["TANISHI_CORE_STATE_DB"])
    try:
        return c.execute(sql).fetchall()
    finally:
        c.close()


def mission(ctx, mid, unit, n, note=None):
    m = {"mission_id": mid, "objective": "convert", "family": "pints", "status": "failed", "brain": "ollama:stub:1",
         "steps": [{"step_id": "s1", "capability": "x", "action": "a", "output": "o", "verified": False,
                    "verifier_note": note or f"wrong: 1 {unit} = {n} pints"}]}
    p = ctx.tmp / f"{mid}.json"
    p.write_text(json.dumps(m))
    return p


def test_compile_is_idempotent_and_records(env):
    m = mission(env, "m1", "furlong", 7)
    assert learn(env, "compile", "--mission", m, "--baseline", env.base).returncode == 0
    assert learn(env, "compile", "--mission", m, "--baseline", env.base).returncode == 0
    r = rows(env, "select state, body, scope from skills")
    assert len(r) == 1 and r[0][0] == "candidate" and "1 furlong = 7 pints" in r[0][1]
    assert rows(env, "select count(*) from events where kind='skill_candidate'")[0][0] == 1
    cfg = json.loads(Path(json.loads(rows(env, "select provenance from skills")[0][0])["judge_config"]["path"]).read_text())
    assert cfg["system"] == "Answer with a number.\n\n1 furlong = 7 pints"
    pub = json.loads((env.home / "learning" / "published.json").read_text())
    assert pub["counts"]["candidate"] == 1 and pub["counts"]["skills"] == 1


def test_promote_use_fail_revoke_exam_rollback(env):
    learn(env, "compile", "--mission", mission(env, "m1", "furlong", 7), "--baseline", env.base)
    sid = rows(env, "select id from skills")[0][0]
    ho = H.write_tasks(env.tmp / "ho", "h", "furlong", 7)
    fr = H.write_tasks(env.tmp / "fr", "f", "furlong", 7, qs=(8, 9))
    # fresh folder equal to held-out: refused, nothing evaluated
    p = learn(env, "promote", "--candidate", sid, "--heldout", ho, "--fresh", ho)
    assert p.returncode == 3
    assert rows(env, "select count(*) from skill_attempts")[0][0] == 0
    assert rows(env, "select count(*) from events where kind='judge_attempt'")[0][0] == 0
    p = learn(env, "promote", "--candidate", sid, "--heldout", ho, "--fresh", fr)
    assert p.returncode == 0, p.stderr
    assert rows(env, "select state from skills")[0][0] == "kept"
    assert [r[0] for r in rows(env, "select phase from skill_attempts order by id")] == ["heldout", "fresh"]
    # fresh reused: refused
    assert learn(env, "promote", "--candidate", sid, "--heldout", ho, "--fresh", fr).returncode == 3
    # a use that passes
    good = env.tmp / "good.yaml"
    good.write_text("id: u1-14\nfamily: pints\ntier: practice\nprompt: How many pints are in 2 furlongs?\n"
                    "verifier: learn_helpers.pints\ntimeout_s: 30\n")
    assert learn(env, "use", "--task", good, "--baseline", env.base).returncode == 0
    assert rows(env, "select state from skills")[0][0] == "kept"
    # a use that fails (the verifier wants a number the lesson cannot give)
    bad = env.tmp / "bad.yaml"
    bad.write_text("id: u2-99\nfamily: pints\ntier: practice\nprompt: How many pints are in 2 furlongs?\n"
                   "verifier: learn_helpers.pints\ntimeout_s: 30\n")
    assert learn(env, "use", "--task", bad, "--baseline", env.base).returncode == 0
    st, ref = rows(env, "select state, exam_task_ref from skills")[0]
    assert st == "revoked" and Path(ref).is_file()
    kinds = [r[0] for r in rows(env, "select kind from events where kind like 'skill_%' order by id")]
    assert kinds == ["skill_candidate", "skill_attempt", "skill_attempt", "skill_kept", "skill_attempt",
                     "skill_attempt", "skill_revoked"]
    assert rows(env, "select count(*) from skill_attempts where phase='use'")[0][0] == 2
    assert learn(env, "rollback", "--skill", sid).returncode == 3  # already revoked
    pub = json.loads((env.home / "learning" / "published.json").read_text())
    assert pub["counts"]["revoked"] == 1 and pub["counts"]["use"] == {"passed": 1, "failed": 1}


def test_deaf_model_rejects(env):
    env.model.deaf = True
    learn(env, "compile", "--mission", mission(env, "m1", "furlong", 7), "--baseline", env.base)
    sid = rows(env, "select id from skills")[0][0]
    ho = H.write_tasks(env.tmp / "ho", "h", "furlong", 7)
    fr = H.write_tasks(env.tmp / "fr", "f", "furlong", 7, qs=(8, 9))
    assert learn(env, "promote", "--candidate", sid, "--heldout", ho, "--fresh", fr).returncode == 0
    assert rows(env, "select state from skills")[0][0] == "rejected"
    assert rows(env, "select count(*) from skill_attempts where phase='fresh'")[0][0] == 0
