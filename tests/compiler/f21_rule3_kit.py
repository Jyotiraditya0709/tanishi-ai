"""Shared pieces for the F21 rule-3 tests of tanishi.compiler.learn: a temp home, task files, a fake judge."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tanishi.compiler import learn
from tanishi.core_state import events as core_events


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    for k in ("DB_PATH", "TANISHI_DB_PATH", "OLLAMA_BASE_URL", "TANISHI_LEARN_MODEL"):
        monkeypatch.delenv(k, raising=False)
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


class FakeJudge:
    """Stands for tanishi.arena.judge.judge: records its calls, writes the events the real one writes."""

    def __init__(self, learn_module, script):
        self.calls = []
        self.script = list(script)
        self.mod = learn_module

    def __call__(self, need, baseline, candidate, tasks_dir, seeds):
        self.calls.append((need, Path(baseline), Path(candidate), Path(tasks_dir), seeds))
        what = self.script.pop(0)
        cand_sha = learn._sha(Path(candidate).read_bytes())
        tasks = [learn.load_task(f) for f in sorted(Path(tasks_dir).glob("*.yaml"))]
        ts = learn.runner.task_set_id(tasks)
        aid = f"att{len(self.calls)}"
        core_events.emit(self.mod.ATTEMPT_EVENT, {"attempt_id": aid, "candidate_sha": cand_sha, "task_set": ts,
                                                  "need": need}, actor="l3.f04")
        if isinstance(what, Exception):
            raise what
        payload = {"attempt_id": aid, "decision": what, "reason": f"r-{what}", "task_set": ts}
        core_events.emit(self.mod.DECISION_EVENT, payload, actor="l3.f04")
        return self.mod.Decision(payload)
