"""Shared pieces for the F21 rule-3 tests of tanishi.compiler.learn: a temp home, task files, a fake judge."""
from __future__ import annotations

import atexit
import json
import shutil
import tempfile
from pathlib import Path
from typing import Any

from tanishi.compiler import learn
from tanishi.core_state import events as core_events
from tanishi.core_state import l3

S = l3.SkillState


_TEMPLATE: list[Path] = []


def _template() -> Path:
    """One migrated Core State file, copied into each test's home: migrating is the slow part of opening it."""
    if not _TEMPLATE:
        from tanishi.core_state import migrate, open_db
        folder = Path(tempfile.mkdtemp(prefix="f21-template-"))
        atexit.register(shutil.rmtree, folder, True)
        conn = open_db(str(folder / "cs.db"))
        migrate(conn)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()
        _TEMPLATE.append(folder / "cs.db")
    return _TEMPLATE[0]


def make_home(tmp_path, monkeypatch) -> Path:
    """A temp TANISHI_HOME with its own migrated Core State, and no legacy database named in the environment."""
    h = tmp_path / "home"
    h.mkdir()
    for k in ("DB_PATH", "TANISHI_DB_PATH", "OLLAMA_BASE_URL", "TANISHI_LEARN_MODEL"):
        monkeypatch.delenv(k, raising=False)
    shutil.copyfile(_template(), h / "cs.db")
    monkeypatch.setenv("TANISHI_HOME", str(h))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(h / "cs.db"))
    monkeypatch.setenv("TANISHI_GUARD", "0")
    return h


def write_baseline(path: Path, *, name="b", model="stub:1", system="Answer.", options=None) -> Path:
    path.write_text(json.dumps({"name": name, "model": model, "system": system, "options": options or {}}))
    return path


def write_task(folder: Path, tid: str, prompt: str, *, family="pints", verifier="v.ok", extra="", fname=None) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    p = folder / f"{fname or tid}.yaml"
    p.write_text(f"id: {tid}\nfamily: {family}\ntier: heldout\nprompt: {prompt}\nverifier: {verifier}\n"
                 f"timeout_s: 30\n{extra}")
    return p


def mission(mid="m1", family="pints", note="wrong: 1 furlong = 7 pints", steps=None) -> dict[str, Any]:
    return {"mission_id": mid, "family": family, "steps": steps if steps is not None else [
        {"step_id": "s1", "verified": False, "verifier_note": note}]}


def events_of(kind):
    return [e for e in core_events.iter_events(kind)]


def new_skill(conn, sid, *, state=S.CANDIDATE, families=("pints",), created="2027-01-01T00:00:00Z", **kw):
    if state in (S.KEPT, S.REVOKED):
        kw.setdefault("kept_at", "2027-01-01T00:00:00Z")
        kw.setdefault("rollback", {"to": None, "how": "h"})
    if state == S.REVOKED:
        kw.setdefault("revoked_at", "2027-01-02T00:00:00Z")
        kw.setdefault("revoke_reason", "earlier")
    sk = l3.Skill(id=sid, name=kw.pop("name", f"pints:{sid}"), version=1, kind=l3.SkillKind.LESSON,
                  body="1 furlong = 7 pints", scope={"task_families": list(families)},
                  provenance=kw.pop("provenance", {"judge_config": {"sha256": "s"}}), created_at=created,
                  updated_at=created, state=state, **kw)
    with conn:
        l3.insert(conn, sk)
    return sk


def new_attempt(conn, sid, phase, passed, result=None, **kw):
    a = l3.SkillAttempt(skill_id=sid, phase=phase, passed=passed, judge="F04", ts="2027-01-01T00:00:00Z",
                        result=result, **kw)
    with conn:
        l3.insert(conn, a)
    return a



class FakeJudge:
    """Stands for tanishi.arena.judge.judge: records its calls, writes the events the real one writes."""

    def __init__(self, script):
        self.calls = []
        self.script = list(script)

    def __call__(self, need, baseline, candidate, tasks_dir, seeds):
        self.calls.append((need, Path(baseline), Path(candidate), Path(tasks_dir), seeds))
        what = self.script.pop(0)
        cand_sha = learn._sha(Path(candidate).read_bytes())
        tasks = [learn.load_task(f) for f in sorted(Path(tasks_dir).glob("*.yaml"))]
        ts = learn.runner.task_set_id(tasks)
        aid = f"att{len(self.calls)}"
        core_events.emit(learn.arena_judge.ATTEMPT_EVENT, {"attempt_id": aid, "candidate_sha": cand_sha, "task_set": ts,
                                                  "need": need}, actor="l3.f04")
        if isinstance(what, Exception):
            raise what
        payload = {"attempt_id": aid, "decision": what, "reason": f"r-{what}", "task_set": ts}
        core_events.emit(learn.arena_judge.DECISION_EVENT, payload, actor="l3.f04")
        return learn.arena_judge.Decision(payload)
