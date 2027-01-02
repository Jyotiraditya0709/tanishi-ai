"""F22: the default learner, F21's compiler, driven one practice run at a time.

`learn_step(context, record, notes)` is the learner interface of `tanishi.arena.notes_trial`. Each practice run
becomes one F21 mission (the verifier's reason is the failed step's note), compiled with
`python -m tanishi.compiler.learn compile`, and each new candidate is promoted with `promote` on that slot's judge
sets, all in the history's own home and Core State. The notes are the `body` of the skills F21 kept in that Core
State, minus those revoked. Nothing here decides whether a lesson is good: F21 and the F04 judge do.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ACTOR_KINDS = ("skill_kept", "skill_revoked", "skill_rolled_back")


def kept_notes(core_state_db: str | os.PathLike) -> list[str]:
    """The bodies of the kept, not revoked skills in a Core State, in the order they were kept."""
    import sqlite3

    path = Path(core_state_db)
    if not path.is_file():
        return []
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT kind, payload FROM events WHERE kind IN (?, ?, ?) ORDER BY id",
                            ACTOR_KINDS).fetchall()
        bodies = dict(conn.execute("SELECT id, body FROM skills").fetchall())
    finally:
        conn.close()
    kept: dict[str, str] = {}
    for kind, payload in rows:
        try:
            obj = json.loads(payload) if payload else {}
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        sid = obj.get("id") or obj.get("skill_id")
        if not isinstance(sid, str):
            continue
        if kind == "skill_kept":
            body = bodies.get(sid, obj.get("body", obj.get("text")))
            if isinstance(body, str) and body.strip():
                kept[sid] = body
        else:
            kept.pop(sid, None)
    return list(kept.values())


def _learn(env: dict[str, str], *args: str) -> dict:
    proc = subprocess.run([sys.executable, "-m", "tanishi.compiler.learn", *args], env=env, capture_output=True,
                          text=True, timeout=3600, check=False)
    if proc.returncode == 3:
        return {}
    if proc.returncode != 0:
        raise RuntimeError(f"F21 {args[0]} failed with exit {proc.returncode}")
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    return json.loads(lines[-1]) if lines else {}


def mission_of(context: dict, record: dict) -> dict:
    """The F21 mission one practice run stands for: its failed step carries the verifier's reason as its note."""
    verified = record["score"] >= 1.0
    return {
        "mission_id": f"{context['history']}-{record['task_id']}",
        "objective": record["prompt"],
        "family": record["family"],
        "status": "completed" if verified else "failed",
        "brain": "ollama",
        "steps": [{"step_id": "1", "capability": "answer", "action": record["prompt"], "output": record["reply"],
                   "verified": verified, "verifier_note": "" if verified else str(record.get("reason") or "")}],
    }


def promote_reported(context: dict, record: dict) -> list[str]:
    """Promote the candidates the confined compile step reported, in the history's home and Core State, on that
    slot's judge-set copies; a failing promotion is recorded and the rest goes on. Returns the notes F21 kept."""
    workdir = Path(context["workdir"])
    home = workdir.parent
    env = dict(os.environ)
    repo = str(Path(__file__).resolve().parents[2])
    packages = home / "learner_packages"
    env.update({"TANISHI_HOME": str(home), "TANISHI_CORE_STATE_DB": str(home / "core_state.db"),
                "PYTHONPATH": os.pathsep.join([str(packages), repo]) if packages.is_dir() else repo})
    report = workdir / "candidates.json"
    try:
        ids = json.loads(report.read_text(encoding="utf-8")).get("candidates", [])
        report.unlink()
    except (OSError, ValueError):
        ids = []
    sets = (context.get("judge_sets") or {}).get(record["family"])
    for cid in ids if sets else []:
        try:
            _learn(env, "promote", "--candidate", str(cid), "--heldout", str(sets["heldout"]), "--fresh",
                   str(sets["fresh"]))
        except Exception as e:  # noqa: BLE001
            with (workdir / "failures.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps({"run_key": record["run_key"], "step": "promote", "error": str(e)[:300]}) + "\n")
    return kept_notes(home / "core_state.db")


def learn_step(context: dict, record: dict, notes: list[str]) -> list[str]:
    workdir = Path(context["workdir"])
    workdir.mkdir(parents=True, exist_ok=True)
    home = workdir.parent
    db = home / "core_state.db"
    env = dict(os.environ)
    env.update({"TANISHI_HOME": str(home), "TANISHI_CORE_STATE_DB": str(db)})
    mission = mission_of(context, record)
    path = workdir / f"mission-{record['run_key']}.json"
    path.write_text(json.dumps(mission, ensure_ascii=False), encoding="utf-8")
    failures = workdir / "failures.jsonl"

    def failed(step: str, e: Exception) -> None:
        with failures.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"run_key": record["run_key"], "step": step, "error": str(e)[:300]}) + "\n")

    # Whatever F21 kept is what the history learned: a step that fails is recorded and the rest goes on.
    try:
        compiled = _learn(env, "compile", "--mission", str(path), "--baseline", str(context["baseline"]))
    except Exception as e:  # noqa: BLE001
        failed("compile", e)
        compiled = {}
    sets = (context.get("judge_sets") or {}).get(record["family"])
    if sets:
        for cid in compiled.get("candidates", []):
            try:
                _learn(env, "promote", "--candidate", cid, "--heldout", str(sets["heldout"]), "--fresh",
                       str(sets["fresh"]))
            except Exception as e:  # noqa: BLE001
                failed("promote", e)
    return kept_notes(db)
