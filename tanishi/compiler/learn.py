"""F21: experience becomes tested skill. The Learning Compiler's mission-to-skill path, as a command.

    python -m tanishi.compiler.learn compile  --mission MISSION.json --baseline BASE.json
    python -m tanishi.compiler.learn promote  --candidate ID --heldout DIR --fresh DIR [--seeds 11,12,13,14,15]
    python -m tanishi.compiler.learn use      --task TASK.yaml --baseline BASE.json
    python -m tanishi.compiler.learn rollback --skill ID
    python -m tanishi.compiler.learn publish  [--out FILE]

Contract: docs/contracts/F21.md. Records: docs/contracts/L3-shared.md section 8 (`tanishi.core_state.l3` `Skill` and
`SkillAttempt`). This module decides nothing about whether a candidate is good: every judgement is one F04 judge
attempt (`tanishi.arena.judge.judge`, which writes its own `judge_attempt` and `judge_decision` events), and a real
use is one Arena run graded by the task's own verifier.

- compile: a finished mission becomes one candidate (state `candidate`). The lesson is what the mission's failed
  steps say: a `verifier_note` that states a fact `1 <unit> = <n> <unit>` gives that fact; any other note is kept as
  written. Nothing is sent to a model. The same mission compiled again writes nothing new.
- promote: held-out judgement, and only if accepted, a judgement on fresh tasks; kept only if both accept. Exam tasks
  made by earlier failures in use join the held-out set, never the fresh one.
- use: applies every kept skill of the task's family, runs the task once, and revokes what it applied if the score
  is below 1, in the same run, turning the failed task into a held-out exam task.
- rollback: revokes one kept skill by hand.
- publish: `$TANISHI_HOME/learning/published.json`, rewritten after every other command.

Exit codes: 0 done (kept or rejected is done), 3 refused (nothing was evaluated), 2 bad command line, 1 an error.

`after_mission(mission_id)` is the hook for the mission runner (F12): it compiles a finished mission from the Core
State. It is not wired into the runner by this module.
"""
from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import re
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import yaml

from tanishi.arena import judge as arena_judge
from tanishi.arena import runner
from tanishi.arena.ollama import (
    CandidateConfig,
    EndpointError,
    OllamaExecutor,
    parse_config,
    parse_endpoint,
)
from tanishi.arena.task import Task, load_task
from tanishi.core_state import events as core_events
from tanishi.core_state import l3, migrate, open_db

ACTOR = "l3.f21"
COMPILER_PASS = "mission_lessons"
COMPILER_VERSION = "f21-1"
JUDGE_NAME = "F04"
USE_SEED = 11
EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_REFUSED = 0, 1, 2, 3
_FACT = re.compile(r"\b1\s+([A-Za-z][A-Za-z_-]*)\s*=\s*(\d+(?:\.\d+)?)\s+([A-Za-z][A-Za-z_-]*)")


class Refusal(Exception):
    """The command is refused: nothing was evaluated and no state changed. The message is the reason."""


# ---------------------------------------------------------------- places


def _home() -> Path:
    home = os.environ.get("TANISHI_HOME", "").strip()
    if not home:
        raise RuntimeError("TANISHI_HOME is not set")
    return Path(home)


def _learning(*parts: str) -> Path:
    return _home().joinpath("learning", *parts)


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _db():
    conn = open_db()
    migrate(conn)
    try:
        _repair(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def _repair(conn) -> None:
    """Finish what a kill left half done, before anything else reads the tables.

    Every write here is event first, row second, so a kill can leave an event whose row is missing. Repaired: a
    `skill_attempt` event without its row; a `skill_kept` or `skill_revoked` event whose skill row is behind; a
    kept skill with a failed real use (revocation not finished); a candidate with a failed judgement (it is
    rejected, and so never judged again)."""
    have = {r[0] for r in conn.execute("SELECT event_id FROM skill_attempts WHERE event_id IS NOT NULL")}
    for ev in core_events.iter_events("skill_attempt"):
        p = ev.payload
        if ev.actor != ACTOR or ev.id in have or not isinstance(p, dict):
            continue
        if _load_skill(conn, p.get("skill_id", "")) is None:
            continue
        with conn:
            l3.insert(conn, l3.SkillAttempt(
                skill_id=p["skill_id"], phase=l3.AttemptPhase(p["phase"]), passed=bool(p["passed"]),
                judge=p["judge"], ts=p["ts"], task_set=p.get("task_set"), mission_id=p.get("mission_id"),
                result=p.get("result"), brain=p.get("brain"), event_id=ev.id))
    for kind, want in (("skill_kept", l3.SkillState.KEPT), ("skill_revoked", l3.SkillState.REVOKED)):
        for ev in core_events.iter_events(kind):
            p = ev.payload
            skill = _load_skill(conn, p.get("id", "")) if ev.actor == ACTOR and isinstance(p, dict) else None
            if skill is None or skill.state == want or (want == l3.SkillState.KEPT
                                                        and skill.state == l3.SkillState.REVOKED):
                continue
            fields = ("kept_at", "rollback") if want == l3.SkillState.KEPT else (
                "revoked_at", "revoke_reason", "exam_task_ref")
            _save_state(conn, skill, state=want, **{k: p.get(k) for k in fields})
    for skill in _all_skills(conn):
        attempts = _attempts(conn, skill.id)
        if skill.state == l3.SkillState.KEPT and any(a.phase == l3.AttemptPhase.USE and not a.passed
                                                      for a in attempts):
            failed = [a for a in attempts if a.phase == l3.AttemptPhase.USE and not a.passed][-1]
            tid = failed.result.get("task_id", "") if isinstance(failed.result, dict) else ""
            safe = re.sub(r"[^A-Za-z0-9_.-]", "_", f"exam-{tid}")
            exam = _learning("exam_tasks", f"{safe}.yaml")
            _revoke(conn, skill, "failed in real use (revocation finished after an interrupted run)",
                    str(exam) if exam.is_file() else None)
        elif skill.state == l3.SkillState.CANDIDATE and any(
                not a.passed and a.phase in (l3.AttemptPhase.HELDOUT, l3.AttemptPhase.FRESH)
                and not _refused(a) for a in attempts):
            _save_state(conn, skill, state=l3.SkillState.REJECTED)


def _attempts(conn, skill_id: str) -> list[l3.SkillAttempt]:
    cols = ", ".join(l3.SkillAttempt.columns())
    return [l3.SkillAttempt.from_row(r) for r in conn.execute(
        f"SELECT {cols} FROM skill_attempts WHERE skill_id = ? ORDER BY id", (skill_id,)).fetchall()]


def _refused(a: l3.SkillAttempt) -> bool:
    return isinstance(a.result, dict) and a.result.get("decision") == "refused"


# ---------------------------------------------------------------- the Core State records


def _load_skill(conn, skill_id: str) -> l3.Skill | None:
    return l3.get(conn, l3.Skill, skill_id)


def _all_skills(conn) -> list[l3.Skill]:
    cols = ", ".join(l3.Skill.columns())
    rows = conn.execute(f"SELECT {cols} FROM skills ORDER BY created_at, rowid").fetchall()
    return [l3.Skill.from_row(r) for r in rows]


def _families(skill: l3.Skill) -> list[str]:
    scope = skill.scope if isinstance(skill.scope, dict) else {}
    found = scope.get("task_families", scope.get("families")) or []
    return [f for f in found if isinstance(f, str)]


def _save_state(conn, skill: l3.Skill, **changes: Any) -> l3.Skill:
    """Write the changed columns of a skill, stamp updated_at, and return the new record (the event's payload)."""
    changes.setdefault("updated_at", l3.now_iso())
    new = dataclasses.replace(skill, **changes)
    row = new.to_row()
    sets = ", ".join(f"{k} = :{k}" for k in row if k != "id")
    with conn:
        conn.execute(f"UPDATE skills SET {sets} WHERE id = :id", row)
    return new


def _record_attempt(conn, skill: l3.Skill, *, phase: str, passed: bool, judge: str, task_set: str | None,
                    result: dict[str, Any], model: str) -> None:
    """One `skill_attempt` event, then its `skill_attempts` row. Only called after the evaluation's decision."""
    attempt = l3.SkillAttempt(skill_id=skill.id, phase=l3.AttemptPhase(phase), passed=passed, judge=judge,
                              ts=l3.now_iso(), task_set=task_set, result=result, brain=l3.ollama(model))
    event_id = core_events.emit("skill_attempt", attempt.to_payload(), actor=ACTOR)
    with conn:
        l3.insert(conn, dataclasses.replace(attempt, event_id=event_id))


def _model_of(skill: l3.Skill) -> str:
    cfg = _read_config(Path(skill.provenance["judge_config"]["path"]))
    return cfg.model


def _read_config(path: Path) -> CandidateConfig:
    return parse_config(path.read_bytes())


# ---------------------------------------------------------------- compile


def _fact_lines(note: str) -> list[str]:
    return [f"1 {u} = {n} {w}" for u, n, w in _FACT.findall(note)]


def _lesson(mission: dict[str, Any]) -> tuple[str, str, list[str]] | None:
    """(body, name key, step ids) from the facts the mission's failed steps state, or None when it taught nothing."""
    lines: list[str] = []
    steps: list[str] = []
    key: str | None = None
    for step in mission["steps"]:
        if step.get("verified") is not False:
            continue
        note = str(step.get("verifier_note") or "")
        facts = _fact_lines(note)  # only a stated fact is carried; every other word of a note is data, not a lesson
        if not facts:
            continue
        if key is None:
            key = _FACT.search(note).group(1)  # type: ignore[union-attr]
        for line in facts:
            if line not in lines:
                lines.append(line)
        steps.append(str(step["step_id"]))
    if not lines:
        return None
    return "\n".join(lines), key or str(mission["mission_id"]), steps


def _check_mission(mission: Any) -> dict[str, Any]:
    if not isinstance(mission, dict):
        raise TypeError("a mission must be one JSON object")
    for name in ("mission_id", "family"):
        if not isinstance(mission.get(name), str) or not mission[name].strip():
            raise ValueError(f"mission field {name!r} must be a non-blank string")
    steps = mission.get("steps")
    if not isinstance(steps, list) or not all(isinstance(s, dict) and s.get("step_id") is not None for s in steps):
        raise ValueError("mission steps must be a list of objects with a step_id")
    return mission


def _baseline_copy(baseline: Path) -> tuple[str, CandidateConfig, Path]:
    """(sha256 of the baseline's bytes, its parsed config, the stored copy the judge will be given)."""
    data = baseline.read_bytes()
    cfg = parse_config(data)
    sha = _sha(data)
    stored = _learning("baselines", f"{sha}.json")
    if not stored.exists():
        _write_atomic(stored, data)
    return sha, cfg, stored


def _system_with(base: str, bodies: Sequence[str]) -> str:
    return "\n\n".join([p for p in (base, *bodies) if p])


def compile_mission(mission: dict[str, Any], baseline: Path) -> list[str]:
    """Candidate skill ids for a finished mission: new ones, or the ones this mission already made."""
    mission = _check_mission(mission)
    base_sha, base_cfg, _ = _baseline_copy(baseline)
    lesson = _lesson(mission)
    conn = _db()
    try:
        mission_id = mission["mission_id"]
        if lesson is None:
            core_events.emit("skill_compile_skipped", {
                "mission_id": mission_id, "reason": "no failed step carried a verifier note, so nothing was learned"},
                actor=ACTOR)
            return []
        body, key, steps = lesson
        existing = _all_skills(conn)
        for s in existing:
            if mission_id in (s.provenance.get("mission_ids") or []) and s.body == body:
                return [s.id]
        family = mission["family"]
        name = f"{family}:{key}"
        same = [s for s in existing if s.name == name]
        parent = max(same, key=lambda s: s.version) if same else None
        skill_id = uuid.uuid4().hex
        # The name holds nothing of this record: the same lesson on the same baseline is the same config, sha and need.
        cand_cfg = {"name": f"{base_cfg.name}+lesson" if base_cfg.name else "lesson",
                    "model": base_cfg.model, "system": _system_with(base_cfg.system, [body]),
                    "options": base_cfg.options}
        cand_bytes = (json.dumps(cand_cfg, sort_keys=True, ensure_ascii=False, indent=1) + "\n").encode()
        cand_path = _learning("candidates", f"{skill_id}.json")
        _write_atomic(cand_path, cand_bytes)
        now = l3.now_iso()
        skill = l3.Skill(
            id=skill_id, name=name, version=parent.version + 1 if parent else 1, kind=l3.SkillKind.LESSON,
            body=body, scope={"task_families": [family], "families": [family]},
            provenance={"mission_ids": [mission_id], "experience_event_ids": [], "compiler_pass": COMPILER_PASS,
                        "compiler_version": COMPILER_VERSION, "steps": steps,
                        "judge_config": {"path": str(cand_path), "sha256": _sha(cand_bytes),
                                         "baseline_sha": base_sha}},
            created_at=now, updated_at=now, parent_id=parent.id if parent else None)
        core_events.emit("skill_candidate", skill.to_payload(), actor=ACTOR)
        with conn:
            l3.insert(conn, skill)
        return [skill_id]
    finally:
        conn.close()


def _mission_from_core_state(mission_id: str) -> dict[str, Any]:
    conn = _db()
    try:
        m = l3.get(conn, l3.Mission, mission_id)
        if m is None:
            raise ValueError(f"no mission {mission_id!r} in the Core State")
        cols = ", ".join(l3.MissionStep.columns())
        rows = conn.execute(f"SELECT {cols} FROM mission_steps WHERE mission_id = ? ORDER BY seq",
                            (mission_id,)).fetchall()
        steps, family, brain = [], "general", ""
        for row in rows:
            st = l3.MissionStep.from_row(row)
            if isinstance(st.input, dict) and isinstance(st.input.get("family"), str):
                family = st.input["family"]
            brain = brain or (st.brain or "")
            v = st.verification
            note = ""
            if v is not None:
                note = f"{v.checked} {json.dumps(v.evidence, sort_keys=True)}".strip()
            steps.append({"step_id": str(st.id if st.id is not None else st.seq), "capability": st.capability,
                          "action": json.dumps(st.input, sort_keys=True, default=str)[:500],
                          "output": json.dumps(st.output, sort_keys=True, default=str)[:500],
                          "verified": bool(v.ok) if v is not None else False, "verifier_note": note})
        return {"mission_id": m.id, "objective": m.objective, "family": family,
                "status": "completed" if m.state == l3.MissionState.SUCCEEDED else "failed",
                "brain": brain, "steps": steps}
    finally:
        conn.close()


def _default_baseline() -> Path:
    path = _learning("baseline.json")
    if not path.exists():
        cfg = {"name": "baseline", "model": os.environ.get("TANISHI_LEARN_MODEL", "gemma3:4b"),
               "system": "", "options": {}}
        _write_atomic(path, (json.dumps(cfg, sort_keys=True) + "\n").encode())
    return path


def after_mission(mission_id: str, baseline: str | os.PathLike | None = None) -> list[str]:
    """The runner's hook: compile a finished mission (completed or failed) from the Core State.

    Returns the candidate ids. An empty list means the mission taught nothing, and a `skill_compile_skipped` event
    says why. The baseline config is `baseline` or `$TANISHI_HOME/learning/baseline.json`."""
    ids = compile_mission(_mission_from_core_state(mission_id),
                          Path(baseline) if baseline is not None else _default_baseline())
    _publish_quietly()
    return ids


# ---------------------------------------------------------------- promote


def _exam_tasks(families: Sequence[str]) -> list[tuple[Path, Task]]:
    folder = _learning("exam_tasks")
    found = []
    for f in sorted(folder.glob("*.yaml")) if folder.is_dir() else []:
        t = load_task(f)
        if t.family in families:
            found.append((f, t))
    return found


def _folder_tasks(folder: Path) -> list[tuple[Path, Task]]:
    if not folder.is_dir():
        raise Refusal(f"{folder} is not a folder of task files")
    files = sorted(folder.glob("*.yaml"))
    if not files:
        raise Refusal(f"{folder} holds no task files (*.yaml)")
    try:
        return [(f, load_task(f)) for f in files]
    except Exception as e:  # noqa: BLE001 - a folder that cannot be loaded is refused, with the reason
        raise Refusal(f"a task file in {folder} cannot be loaded ({type(e).__name__}: {e})") from None


def _heldout_dir(folder: Path, own: list[tuple[Path, Task]], families: Sequence[str]) -> tuple[Path, set[str]]:
    """The held-out folder the judge gets: the one given, plus the exam tasks of the candidate's families."""
    ids = {t.id for _, t in own}
    extra = [(f, t) for f, t in _exam_tasks(families) if t.id not in ids]
    if not extra:
        return folder, ids
    files = [f for f, _ in own] + [f for f, _ in extra]
    digest = _sha("\n".join(f"{f.name}:{_sha(f.read_bytes())}" for f in files).encode())[:16]
    merged = _learning("heldout_sets", digest)
    merged.mkdir(parents=True, exist_ok=True)
    for f in files:
        if not (merged / f.name).exists():
            _write_atomic(merged / f.name, f.read_bytes())
    return merged, ids | {t.id for _, t in extra}


def _earlier_task_sets() -> set[str]:
    return {e.payload["task_set"] for e in core_events.iter_events(arena_judge.ATTEMPT_EVENT)
            if isinstance(e.payload, dict) and e.payload.get("task_set")}


def _content(task: Task) -> str:
    """What the model and the grader see of a task: its prompt (spacing and case aside) and its verifier. Ids,
    timeouts, tags and every other field are left out, so changing them does not make a judged task new."""
    return _sha(json.dumps([" ".join(task.prompt.lower().split()), task.verifier.strip()]).encode())


def _judged_sets() -> list[set[str]]:
    path = _learning("judged_sets.json")
    try:
        return [set(x) for x in json.loads(path.read_text())]
    except (OSError, ValueError):
        return []


def _note_judged(tasks: Sequence[Task]) -> None:
    """Written before the judge runs, so a judgement that was killed still counts as having seen these tasks."""
    sets = [sorted(x) for x in _judged_sets()]
    sets.append(sorted({_content(t) for t in tasks}))
    _write_atomic(_learning("judged_sets.json"), json.dumps(sets).encode())


def _lost_decision(conn, skill: l3.Skill, task_set: str) -> dict[str, Any] | None:
    """A judge decision for this candidate and task set that no skill_attempt mentions (a kill between them)."""
    sha = skill.provenance["judge_config"]["sha256"]
    seen = set()
    for (text,) in conn.execute("SELECT result FROM skill_attempts WHERE result IS NOT NULL"):
        result = json.loads(text)
        if isinstance(result, dict):
            seen.add(result.get("judge_attempt_id"))
    mine = {e.payload["attempt_id"] for e in core_events.iter_events(arena_judge.ATTEMPT_EVENT)
            if isinstance(e.payload, dict) and e.payload.get("candidate_sha") == sha
            and e.payload.get("task_set") == task_set and e.payload.get("need") == _need(skill)}
    for e in core_events.iter_events(arena_judge.DECISION_EVENT):
        p = e.payload
        if (isinstance(p, dict) and p.get("attempt_id") in mine and p["attempt_id"] not in seen
                and p.get("decision") in ("accepted", "rejected")):
            return p
    return None


def _need(skill: l3.Skill) -> str:
    """The judge's need id: the content of what the model is shown, so the same lesson compiled from many
    missions shares one cap on held-out looks, not one cap each."""
    return f"f21:{skill.provenance['judge_config']['sha256']}"


def _judge_once(conn, skill: l3.Skill, phase: str, baseline: Path, candidate: Path, tasks_dir: Path,
                tasks: list[Task], seeds: str | None) -> bool:
    """One F04 judge attempt and its skill_attempt. True if accepted. Raises Refusal if the judge refused."""
    model = _model_of(skill)
    task_set = runner.task_set_id(tasks)
    lost = _lost_decision(conn, skill, task_set)
    if lost is not None:  # judged before a kill, never recorded: record it, do not look at the tasks again
        accepted = lost["decision"] == "accepted"
        _record_attempt(conn, skill, phase=phase, passed=accepted, judge=JUDGE_NAME, task_set=task_set,
                        result={"judge_attempt_id": lost["attempt_id"], "decision": lost["decision"],
                                "reason": lost.get("reason")}, model=model)
        return accepted
    _note_judged(tasks)
    try:
        decision = arena_judge.judge(_need(skill), baseline, candidate, tasks_dir, seeds)
    except Exception as e:
        sha = skill.provenance["judge_config"]["sha256"]
        attempt_id = None
        for ev in core_events.iter_events(arena_judge.ATTEMPT_EVENT):
            p = ev.payload
            if isinstance(p, dict) and p.get("candidate_sha") == sha and p.get("task_set") == task_set:
                attempt_id = p.get("attempt_id")
        _record_attempt(conn, skill, phase=phase, passed=False, judge=JUDGE_NAME, task_set=task_set,
                        result={"judge_attempt_id": attempt_id, "error": type(e).__name__}, model=model)
        raise
    p = decision.payload
    if decision.decision == "refused":  # the judge wrote its attempt event first, so the refusal is recorded too
        _record_attempt(conn, skill, phase=phase, passed=False, judge=JUDGE_NAME, task_set=p.get("task_set"),
                        result={"judge_attempt_id": p["attempt_id"], "decision": "refused",
                                "reason": p.get("reason")}, model=model)
        raise Refusal(f"the judge refused this attempt: {p.get('reason')}")
    accepted = decision.decision == "accepted"
    _record_attempt(conn, skill, phase=phase, passed=accepted, judge=JUDGE_NAME, task_set=p.get("task_set"),
                    result={"judge_attempt_id": p["attempt_id"], "decision": decision.decision,
                            "reason": p.get("reason")}, model=model)
    return accepted


def promote(skill_id: str, heldout: Path, fresh: Path, seeds: str | None = None) -> str:
    """Judge a candidate on held-out tasks, then on fresh ones; returns its new state (`kept` or `rejected`).

    A judgement already on record (passed) is not made again: a promotion that was killed carries on from it."""
    conn = _db()
    try:
        skill = _load_skill(conn, skill_id)
        if skill is None:
            raise Refusal(f"no skill {skill_id!r}")
        if skill.state != l3.SkillState.CANDIDATE:
            raise Refusal(f"skill {skill_id} is {skill.state.value}, not a candidate: it is not judged again")
        jc = skill.provenance.get("judge_config") or {}
        cand_path = Path(jc.get("path", ""))
        base_path = _learning("baselines", f"{jc.get('baseline_sha')}.json")
        for label, p, sha in (("candidate config", cand_path, jc.get("sha256")),
                              ("baseline config", base_path, jc.get("baseline_sha"))):
            if not p.is_file() or _sha(p.read_bytes()) != sha:
                raise Refusal(f"the {label} {p} is missing or changed since it was compiled")
        done = {a.phase for a in _attempts(conn, skill.id) if a.passed and not _refused(a)}
        families = _families(skill)
        heldout, fresh = heldout.resolve(), fresh.resolve()
        if not {l3.AttemptPhase.HELDOUT, l3.AttemptPhase.FRESH} <= done:
            own = _folder_tasks(heldout)
            heldout_dir, heldout_ids = _heldout_dir(heldout, own, families)
            heldout_tasks = [t for _, t in _folder_tasks(heldout_dir)]
            if fresh == heldout or fresh == heldout_dir.resolve():
                raise Refusal("the fresh folder is the held-out folder")
            fresh_tasks = [t for _, t in _folder_tasks(fresh)]
            shared = sorted(heldout_ids & {t.id for t in fresh_tasks})
            if shared:
                raise Refusal(f"the fresh folder shares task ids with the held-out set: {shared}")
            fresh_content = {_content(t) for t in fresh_tasks}
            if fresh_content & {_content(t) for t in heldout_tasks}:
                raise Refusal("a fresh task asks what a held-out task asks (same prompt and grader): not fresh")
            if runner.task_set_id(fresh_tasks) in _earlier_task_sets() or any(
                    fresh_content <= earlier for earlier in _judged_sets()):
                raise Refusal("the fresh tasks were already used in an earlier judge attempt, so they are not fresh")
            if l3.AttemptPhase.HELDOUT not in done and not _judge_once(
                    conn, skill, "heldout", base_path, cand_path, heldout_dir, heldout_tasks, seeds):
                _save_state(conn, skill, state=l3.SkillState.REJECTED)
                return "rejected"
            if not _judge_once(conn, skill, "fresh", base_path, cand_path, fresh, fresh_tasks, seeds):
                _save_state(conn, skill, state=l3.SkillState.REJECTED)
                return "rejected"
        earlier = [s for s in _all_skills(conn) if s.state == l3.SkillState.KEPT and s.id != skill.id
                   and set(_families(s)) & set(families)]
        replaced = max(earlier, key=lambda s: (s.kept_at or "", s.created_at)) if earlier else None
        how = (f"revoke skill {skill.id} with `python -m tanishi.compiler.learn rollback --skill {skill.id}`: "
               + (f"skill {replaced.id} is then the kept skill of this scope again" if replaced
                  else "no kept skill of this scope remains, so the model sees the baseline alone"))
        now = l3.now_iso()
        kept = dataclasses.replace(skill, state=l3.SkillState.KEPT, kept_at=now, updated_at=now,
                                   rollback={"to": replaced.id if replaced else None, "how": how})
        core_events.emit("skill_kept", kept.to_payload(), actor=ACTOR)
        _save_state(conn, skill, state=kept.state, kept_at=now, updated_at=now, rollback=kept.rollback)
        return "kept"
    finally:
        conn.close()


# ---------------------------------------------------------------- use, revoke, rollback


def _revoke(conn, skill: l3.Skill, reason: str, exam_ref: str | None = None) -> l3.Skill:
    now = l3.now_iso()
    revoked = dataclasses.replace(skill, state=l3.SkillState.REVOKED, revoked_at=now, updated_at=now,
                                  revoke_reason=reason, exam_task_ref=exam_ref)
    core_events.emit("skill_revoked", revoked.to_payload(), actor=ACTOR)
    return _save_state(conn, skill, state=revoked.state, revoked_at=now, updated_at=now, revoke_reason=reason,
                       exam_task_ref=exam_ref)


def _write_exam_task(task: Task) -> Path:
    data: dict[str, Any] = {"id": f"exam-{task.id}", "family": task.family, "tier": "heldout",
                            "prompt": task.prompt, "verifier": task.verifier, "timeout_s": task.timeout_s,
                            "tags": list(task.tags)}
    if task.setup is not None:
        data["setup"] = task.setup
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", data["id"])
    path = _learning("exam_tasks", f"{safe}.yaml")
    text = yaml.safe_dump(data, sort_keys=True, allow_unicode=True)
    if path.exists():
        old = load_task(path)
        if (old.prompt, old.verifier, old.family) == (task.prompt, task.verifier, task.family):
            return path
        path = path.with_name(f"{path.stem}-{uuid.uuid4().hex[:8]}.yaml")
        text = text.replace(f"id: {data['id']}", f"id: {path.stem}", 1)
    _write_atomic(path, text.encode())
    load_task(path)  # it must load
    return path


def use(task_path: Path, baseline: Path) -> dict[str, Any]:
    """Run one task with every kept skill of its family applied; revoke what was applied if the score is below 1."""
    task = load_task(task_path)
    base_cfg = parse_config(baseline.read_bytes())
    try:
        endpoint = parse_endpoint(os.environ.get("OLLAMA_BASE_URL"))
    except EndpointError as e:
        raise Refusal(str(e)) from None
    conn = _db()
    try:
        applied = sorted((s for s in _all_skills(conn) if s.state == l3.SkillState.KEPT
                          and task.family in _families(s)), key=lambda s: (s.kept_at or "", s.created_at))
        config = {"name": base_cfg.name, "model": base_cfg.model,
                  "system": _system_with(base_cfg.system, ["\n".join(_fact_lines(s.body)) for s in applied]),
                  "options": base_cfg.options}
        data = (json.dumps(config, sort_keys=True, ensure_ascii=False, indent=1) + "\n").encode()
        cfg_path = _learning("use", f"{_sha(data)[:16]}.json")
        _write_atomic(cfg_path, data)
        cfg = parse_config(data)
        result = runner.run([task], f"config:{_sha(data)}", [USE_SEED], executor=OllamaExecutor(cfg, endpoint),
                            loopback_ports=(endpoint.port,))
        one = result.results[0]
        # A server that answered with an error or an over-long reply is a failed reply, graded as one (score 0).
        # Only "nobody answered" and a setup that could not run leave the task ungraded.
        if one.failure_kind == "infra" or one.error == "ModelUnreachable":
            raise RuntimeError(f"the attempt could not run ({one.error or one.failure_kind}): nothing was graded")
        passed = one.score >= 1
        summary: dict[str, Any] = {"task_id": task.id, "score": one.score, "run_id": result.run_id,
                                   "applied": [s.id for s in applied], "revoked": []}
        exam_ref: str | None = None
        if applied and not passed:
            exam_ref = str(_write_exam_task(task))
        for s in applied:
            _record_attempt(conn, s, phase="use", passed=passed, judge=task.verifier, task_set=None,
                            result={"task_id": task.id, "score": one.score, "run_id": result.run_id},
                            model=base_cfg.model)
            if not passed:
                _revoke(conn, s, f"failed in real use: task {task.id} scored {one.score}", exam_ref)
                summary["revoked"].append(s.id)
        return summary
    finally:
        conn.close()


def rollback(skill_id: str) -> str:
    conn = _db()
    try:
        skill = _load_skill(conn, skill_id)
        if skill is None:
            raise Refusal(f"no skill {skill_id!r}")
        if skill.state != l3.SkillState.KEPT:
            raise Refusal(f"skill {skill_id} is {skill.state.value}, not kept: there is nothing to roll back")
        _revoke(conn, skill, "rolled back by command")
        return skill_id
    finally:
        conn.close()


# ---------------------------------------------------------------- publish


def published() -> dict[str, Any]:
    """What has been tried, rejected ones included, counted from the tables."""
    conn = _db()
    try:
        skills = _all_skills(conn)
        cols = ", ".join(l3.SkillAttempt.columns())
        rows = [l3.SkillAttempt.from_row(r) for r in
                conn.execute(f"SELECT {cols} FROM skill_attempts ORDER BY id").fetchall()]
    finally:
        conn.close()
    by_skill: dict[str, list[dict[str, Any]]] = {s.id: [] for s in skills}
    counts: dict[str, Any] = {"skills": len(skills), **{p: {"passed": 0, "failed": 0} for p in ("heldout", "fresh", "use")},
                              **{s.value: 0 for s in l3.SkillState}}
    for a in rows:
        jid = a.result.get("judge_attempt_id") if isinstance(a.result, dict) else None
        by_skill[a.skill_id].append({"phase": a.phase.value, "passed": a.passed, "judge_attempt_id": jid})
        counts[a.phase.value]["passed" if a.passed else "failed"] += 1
    for s in skills:
        counts[s.state.value] += 1
    return {"skills": [{"id": s.id, "name": s.name, "version": s.version, "state": s.state.value,
                        "attempts": by_skill[s.id]} for s in skills], "counts": counts}


def publish(out: Path | None = None) -> Path:
    path = out if out is not None else _learning("published.json")
    _write_atomic(path, (json.dumps(published(), sort_keys=True, indent=1) + "\n").encode())
    return path


def _publish_quietly() -> None:
    try:
        publish()
    except Exception as e:  # noqa: BLE001 - the command's own result stands; say that the file is stale
        print(f"learn: could not rewrite published.json ({type(e).__name__})", file=sys.stderr)


# ---------------------------------------------------------------- command line


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m tanishi.compiler.learn",
        description="Turn finished missions into candidate skills, keep only those the F04 judge accepts twice, and "
                    "revoke any that fail in use. Subcommands: compile, promote, use, rollback, publish. "
                    "Exit 0 done, 3 refused, 1 error.")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("compile", help="a finished mission becomes candidate lessons")
    c.add_argument("--mission", required=True, help="mission JSON file, or a mission id in the Core State")
    c.add_argument("--baseline", required=True)
    q = sub.add_parser("promote", help="judge a candidate on held-out tasks, then on fresh ones")
    q.add_argument("--candidate", required=True)
    q.add_argument("--heldout", required=True)
    q.add_argument("--fresh", required=True)
    q.add_argument("--seeds", default=None)
    u = sub.add_parser("use", help="run a task with the kept skills of its family; revoke them on failure")
    u.add_argument("--task", required=True)
    u.add_argument("--baseline", required=True)
    r = sub.add_parser("rollback", help="revoke a kept skill")
    r.add_argument("--skill", required=True)
    b = sub.add_parser("publish", help="write the published counts")
    b.add_argument("--out", default=None)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.cmd == "compile":
            src = Path(args.mission)
            if src.is_file():
                mission = json.loads(src.read_text(encoding="utf-8"))
            else:
                mission = _mission_from_core_state(args.mission)
            ids = compile_mission(mission, Path(args.baseline))
            print(json.dumps({"candidates": ids}))
        elif args.cmd == "promote":
            state = promote(args.candidate, Path(args.heldout), Path(args.fresh), args.seeds)
            print(json.dumps({"skill": args.candidate, "state": state}))
        elif args.cmd == "use":
            print(json.dumps(use(Path(args.task), Path(args.baseline))))
        elif args.cmd == "rollback":
            print(json.dumps({"rolled_back": rollback(args.skill)}))
        else:
            print(str(publish(Path(args.out) if args.out else None)))
            return EXIT_OK
    except Refusal as r:
        print(f"learn: refused: {r}", file=sys.stderr)
        _publish_quietly()
        return EXIT_REFUSED
    except Exception as e:  # noqa: BLE001 - reported; what was recorded stays recorded
        print(f"learn: error ({type(e).__name__}: {e})", file=sys.stderr)
        return EXIT_ERROR
    _publish_quietly()
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
