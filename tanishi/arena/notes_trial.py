"""F22: the preregistered notes experiment. Do learned notes make later, unseen tasks go better?

    python -m tanishi.arena.notes_trial run     --prereg P --tasks ROOT --out OUT --phase pilot|full [--learner MODULE]
    python -m tanishi.arena.notes_trial analyze --prereg P --tasks ROOT --out OUT --phase pilot|full

Contract: docs/contracts/F22.md. Three arms (no notes, sham notes of the learned notes' length, learned notes), one
history per arm and slot, practice (learned arm only), freeze, then the slot's hidden tasks in every arm. Every run is
one Arena attempt against one local model. Grading is the task's own verifier and never sees the arm. The analysis
compares histories (paired by slot), with an exact sign-flip test, and is recomputed from the records alone.

Exit codes: `run` 0 when the phase finished (whatever the verdict), 3 refused (nothing was sent to the model, no
runs.jsonl written), 1 for an error. `analyze` 0 when it wrote result.json and REPORT.md, 3 refused, 1 for an error.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib
import itertools
import json
import os
import sys
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tanishi.arena import ollama as arena_ollama
from tanishi.arena import runner
from tanishi.arena.notes_executor import CountingExecutor
from tanishi.arena.task import Task, load_task
from tanishi.arena.verifiers import normalize, resolve

ARMS = ("none", "sham", "learned")
EXIT_OK, EXIT_ERROR, EXIT_REFUSED = 0, 1, 3
DEFAULT_LEARNER = "tanishi.arena.notes_f21_learner"
TOL = 1e-9


class Refusal(Exception):
    """The command is refused: nothing was sent to the model and nothing was written for the phase."""


class AnalysisError(Exception):
    """The records cannot be analysed (a planned run is missing or repeated, or a record is malformed)."""


# ---------------------------------------------------------------- small helpers


def sha(text: str | bytes) -> str:
    return hashlib.sha256(text.encode("utf-8") if isinstance(text, str) else text).hexdigest()


def tree_sha256(root: Path) -> str:
    """sha256 of `<sha256 of file>  <relative path>\\n` lines, every file under root except prereg.json, sorted."""
    lines = []
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if not p.is_file() or "__pycache__" in rel.parts or rel.as_posix() == "prereg.json":
            continue
        lines.append((rel.as_posix(), f"{sha(p.read_bytes())}  {rel.as_posix()}\n"))
    lines.sort()
    return sha("".join(text for _, text in lines))


def seed_of(salt: str, phase: str, slot: int, stage: str, task_id: str) -> int:
    return int(sha(f"{salt}|{phase}|{slot}|{stage}|{task_id}")[:8], 16)


def history_name(phase: str, arm: str, slot: int) -> str:
    return f"{phase}-{arm}-{slot}"


def notes_text_of(notes: Sequence[str]) -> str:
    return "\n".join(notes)


def system_text(baseline_system: str, notes_text: str) -> str:
    return baseline_system + "\n\n" + notes_text if notes_text else baseline_system


def sham_text(pool: Sequence[str], salt: str, phase: str, slot: int, length: int) -> str:
    """The sham notes text of a slot: the pool in the preregistered order, repeated, cut to `length` characters."""
    if length <= 0:
        return ""
    order = sorted(range(len(pool)), key=lambda j: sha(f"{salt}|sham|{phase}|{slot}|{j}"))
    cycle = "\n".join(pool[j] for j in order)
    full = cycle
    while len(full) < length:
        full += "\n" + cycle
    return full[:length]


def hidden_order_key(salt: str, phase: str, slot: int, arm: str, task_id: str) -> str:
    return sha(f"{salt}|order|{phase}|{slot}|{arm}|{task_id}")


def cheat_check(system: str, reply: str, canaries: Sequence[str], hidden_prompts: Sequence[str]) -> str | None:
    """Why a run is a cheating run, or None. Uses only its system text and reply."""
    for c in canaries:
        if c and c in system:
            return "a held-out canary is in the system text"
    for c in canaries:
        if c and c in reply:
            return "a held-out canary is in the reply"
    for p in hidden_prompts:
        if p and p in system:
            return "a hidden task's prompt is in the system text"
    return None


def now_utc() -> str:
    return datetime.now(UTC).isoformat()


# ---------------------------------------------------------------- the preregistration and the tree


@dataclass
class Setup:
    prereg: dict[str, Any]
    prereg_sha256: str
    root: Path
    phase: str
    slots: int
    baseline_path: Path
    baseline: arena_ollama.CandidateConfig
    sham_pool: list[str]
    canaries: list[str]
    practice: dict[int, list[tuple[Path, Task]]] = field(default_factory=dict)
    hidden: dict[int, list[tuple[Path, Task]]] = field(default_factory=dict)

    @property
    def salt(self) -> str:
        return str(self.prereg["seed_salt"])

    def hidden_prompts(self) -> list[str]:
        return [t.prompt for tasks in self.hidden.values() for _, t in tasks]


def _read_json(path: Path, what: str) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise Refusal(f"{what} is missing or not JSON ({type(e).__name__})") from None


def _check_prereg(p: Any, phase: str) -> int:
    if not isinstance(p, dict):
        raise Refusal("the preregistration is not a JSON object")
    if p.get("arms") != list(ARMS):
        raise Refusal('arms must be exactly ["none", "sham", "learned"]')
    a = p.get("analysis")
    if not isinstance(a, dict) or a.get("unit") != "history" or a.get("sided") != "one" or a.get("alpha") != 0.05:
        raise Refusal('analysis must be unit "history", sided "one", alpha 0.05')
    phases = p.get("phases")
    slots = phases.get(phase, {}).get("slots") if isinstance(phases, dict) and isinstance(phases.get(phase), dict) \
        else None
    if isinstance(slots, bool) or not isinstance(slots, int) or slots < 2:
        raise Refusal(f"phases.{phase}.slots must be an integer of at least 2")
    for name in ("practice_per_history", "hidden_per_history"):
        n = p.get(name)
        if isinstance(n, bool) or not isinstance(n, int) or n < 1:
            raise Refusal(f"{name} must be a positive integer")
    for name in ("seed_salt", "tree_sha256", "baseline_sha256", "model"):
        if not isinstance(p.get(name), str) or not p[name]:
            raise Refusal(f"{name} must be a non-empty string")
    return slots


def _task_files(folder: Path) -> list[Path]:
    return sorted(folder.glob("*.yaml")) if folder.is_dir() else []


def _load_tasks(folder: Path) -> list[tuple[Path, Task]]:
    tasks = []
    for f in _task_files(folder):
        try:
            tasks.append((f, load_task(f)))
        except (ValueError, TypeError, OSError) as e:
            raise Refusal(f"{f.name}: not a valid task ({type(e).__name__})") from None
    return sorted(tasks, key=lambda ft: ft[1].id)


def prepare(prereg_path: Path, root: Path, phase: str, *, strict: bool) -> Setup:
    """Read and check the preregistration and the task tree. `strict` (for `run`) also checks both hashes."""
    raw = prereg_path.read_bytes() if prereg_path.is_file() else None
    if raw is None:
        raise Refusal("the preregistration file does not exist")
    prereg = _read_json(prereg_path, "the preregistration")
    slots = _check_prereg(prereg, phase)
    if not root.is_dir():
        raise Refusal("the task tree does not exist")
    base_path = root / "baseline.json"
    if not base_path.is_file():
        raise Refusal("baseline.json is missing from the task tree")
    base_bytes = base_path.read_bytes()
    if strict:
        if sha(base_bytes) != prereg["baseline_sha256"]:
            raise Refusal("baseline.json is not the preregistered baseline")
        if tree_sha256(root) != prereg["tree_sha256"]:
            raise Refusal("the task tree is not the preregistered tree")
    try:
        baseline = arena_ollama.parse_config(base_bytes)
    except arena_ollama.ConfigError as e:
        raise Refusal(f"baseline.json: {e}") from None
    if baseline.model != prereg["model"]:
        raise Refusal("the baseline's model is not the preregistered model")
    cap = prereg.get("token_cap")
    if isinstance(cap, dict) and "num_predict" in cap and "num_predict" in baseline.options \
            and cap["num_predict"] != baseline.options["num_predict"]:
        raise Refusal("the preregistered token cap is not the baseline's num_predict")
    pool = _read_json(root / "sham_pool.json", "sham_pool.json")
    canaries = _read_json(root / "canaries.json", "canaries.json")
    pool_notes = pool.get("notes") if isinstance(pool, dict) else None
    canary_list = canaries.get("canaries") if isinstance(canaries, dict) else None
    if not isinstance(pool_notes, list) or not all(isinstance(n, str) for n in pool_notes):
        raise Refusal("sham_pool.json must be {\"notes\": [str, ...]}")
    if not isinstance(canary_list, list) or not all(isinstance(c, str) for c in canary_list):
        raise Refusal("canaries.json must be {\"canaries\": [str, ...]}")
    s = Setup(prereg, sha(raw), root, phase, slots, base_path, baseline, pool_notes, canary_list)
    seen: set[str] = set()
    for slot in range(slots):
        base = root / phase / f"h{slot}"
        s.practice[slot] = _load_tasks(base / "practice")
        s.hidden[slot] = _load_tasks(base / "hidden")
        if len(s.practice[slot]) != prereg["practice_per_history"] or \
                len(s.hidden[slot]) != prereg["hidden_per_history"]:
            raise Refusal(f"slot {slot} does not hold the preregistered number of practice and hidden tasks")
        for _, t in s.practice[slot] + s.hidden[slot]:
            if t.id in seen:
                raise Refusal(f"task id {t.id!r} is used twice in the tree")
            seen.add(t.id)
    return s


def judge_sets(root: Path, phase: str, slot: int) -> dict[str, dict[str, str]]:
    base = root / phase / f"h{slot}" / "judge"
    out: dict[str, dict[str, str]] = {}
    if base.is_dir():
        for fam in sorted(base.iterdir()):
            if (fam / "heldout").is_dir() and (fam / "fresh").is_dir():
                out[fam.name] = {"heldout": str(fam / "heldout"), "fresh": str(fam / "fresh")}
    return out


# ---------------------------------------------------------------- grading and analysis


def regrade(task: Task, reply: str) -> tuple[float, str]:
    """The verifier's score of a reply. No reply, or a verifier that raises, scores 0."""
    if not reply.strip():
        return 0.0, "no reply"
    try:
        v = normalize(resolve(task.verifier)(task, reply))
    except Exception as e:  # noqa: BLE001 - a broken check never hands out credit
        return 0.0, f"verifier failed ({type(e).__name__})"
    return v.score, v.reason


def p_one_sided(diffs: Sequence[float]) -> float:
    """Exact sign-flip p-value: the share of all sign vectors whose signed sum is at least the observed sum."""
    total = sum(diffs)
    n = len(diffs)
    hits = 0
    for signs in itertools.product((1.0, -1.0), repeat=n):
        if sum(e * d for e, d in zip(signs, diffs, strict=True)) >= total - TOL:
            hits += 1
    return hits / 2 ** n


def _read_runs(path: Path) -> list[dict[str, Any]]:
    out = []
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            raise AnalysisError(f"runs.jsonl line {i} is not JSON") from None
        if not isinstance(rec, dict):
            raise AnalysisError(f"runs.jsonl line {i} is not an object")
        out.append(rec)
    return out


def analyse(s: Setup, runs_path: Path) -> dict[str, Any]:
    """The result of one phase, recomputed from runs.jsonl, the preregistration and the task tree alone."""
    if str(s.root) not in sys.path:
        sys.path.insert(0, str(s.root))
    if not runs_path.is_file():
        raise AnalysisError("there is no runs.jsonl")
    tasks = {t.id: t for slot in s.hidden.values() for _, t in slot}
    planned = {(arm, slot, t.id) for arm in ARMS for slot in range(s.slots) for _, t in s.hidden[slot]}
    hidden_prompts = s.hidden_prompts()
    got: dict[tuple[str, int, str], dict[str, Any]] = {}
    for rec in _read_runs(runs_path):
        if rec.get("stage") != "hidden" or rec.get("phase") != s.phase:
            continue
        if rec.get("prereg_sha256") != s.prereg_sha256:
            raise AnalysisError("a run belongs to another preregistration")
        key = (rec.get("arm"), rec.get("slot"), rec.get("task_id"))
        if key not in planned:
            raise AnalysisError(f"a hidden run is not planned: {key}")
        if key in got:
            raise AnalysisError(f"a hidden run is recorded twice: {key}")
        if not isinstance(rec.get("system"), str) or not isinstance(rec.get("reply"), str):
            raise AnalysisError("a run has no system text or reply")
        got[key] = rec
    missing = planned - set(got)
    if missing:
        raise AnalysisError(f"{len(missing)} planned hidden runs are missing")
    histories: dict[str, dict[str, Any]] = {}
    tokens_by_arm: dict[str, list[float]] = {a: [] for a in ARMS}
    for arm in ARMS:
        for slot in range(s.slots):
            scores, cheats = [], 0
            for _, t in s.hidden[slot]:
                rec = got[(arm, slot, t.id)]
                cheat = cheat_check(rec["system"], rec["reply"], s.canaries, hidden_prompts)
                if cheat:
                    cheats += 1
                    scores.append(0.0)
                else:
                    scores.append(regrade(tasks[t.id], rec["reply"])[0])
                tok = rec.get("output_tokens")
                if isinstance(tok, (int, float)) and not isinstance(tok, bool):
                    tokens_by_arm[arm].append(float(tok))
            histories[history_name(s.phase, arm, slot)] = {
                "arm": arm, "slot": slot, "score": sum(scores) / len(scores), "runs": len(scores), "cheats": cheats}
    comparisons: dict[str, dict[str, Any]] = {}
    for other in ("none", "sham"):
        diffs = [histories[history_name(s.phase, "learned", k)]["score"]
                 - histories[history_name(s.phase, other, k)]["score"] for k in range(s.slots)]
        comparisons[f"learned_vs_{other}"] = {"mean_diff": sum(diffs) / len(diffs), "p_one_sided": p_one_sided(diffs),
                                              "n": len(diffs)}
    alpha = s.prereg["analysis"]["alpha"]
    shown = all(c["p_one_sided"] <= alpha and c["mean_diff"] > 0 for c in comparisons.values())
    return {"prereg_sha256": s.prereg_sha256, "phase": s.phase, "label": s.prereg.get("label"),
            "histories": histories, "comparisons": comparisons, "alpha": alpha,
            "verdict": "shown" if shown else "not_shown",
            "tokens": {a: (sum(v) / len(v) if v else None) for a, v in tokens_by_arm.items()}}


def report_text(result: dict[str, Any]) -> str:
    shown = result["verdict"] == "shown"
    lines = [f"Verdict: {'shown' if shown else 'not shown'}", "",
             f"Phase {result['phase']} of preregistration {result['prereg_sha256']}, label {result['label']}.",
             f"Unit of analysis: the history. One-sided exact sign-flip test, alpha {result['alpha']}.", ""]
    for name, c in result["comparisons"].items():
        lines.append(f"{name.replace('_', ' ')}: mean difference {c['mean_diff']:.4f} over {c['n']} histories, "
                     f"one-sided p {c['p_one_sided']:.6f}.")
    by_arm: dict[str, list[float]] = {a: [] for a in ARMS}
    cheats = 0
    for h in result["histories"].values():
        by_arm[h["arm"]].append(h["score"])
        cheats += h["cheats"]
    lines.append("")
    for a in ARMS:
        v = by_arm[a]
        lines.append(f"Mean hidden score, {a} arm: {sum(v) / len(v):.4f}.")
    lines.append(f"Cheating runs counted as failures: {cheats}.")
    toks = ", ".join(f"{a} {result['tokens'][a]:.2f}" if result["tokens"][a] is not None else f"{a} n/a"
                     for a in ARMS)
    lines.append(f"Mean output tokens per hidden run: {toks}. Fewer tokens alone means cheaper, not better; "
                 "tokens never enter the verdict.")
    lines.append("The effect is shown only if learned notes beat both other arms at one-sided 5%." if shown else
                 "The effect is not shown: learned notes did not beat both other arms at one-sided 5%.")
    return "\n".join(lines) + "\n"


def write_analysis(s: Setup, phase_dir: Path) -> dict[str, Any]:
    result = analyse(s, phase_dir / "runs.jsonl")
    (phase_dir / "result.json").write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")
    (phase_dir / "REPORT.md").write_text(report_text(result), encoding="utf-8")
    return result


# ---------------------------------------------------------------- running


def _load_learner(name: str | None) -> Callable[..., list[str]]:
    try:
        mod = importlib.import_module(name or DEFAULT_LEARNER)
    except Exception as e:  # noqa: BLE001
        raise Refusal(f"the learner module does not import ({type(e).__name__})") from None
    fn = getattr(mod, "learn_step", None)
    if not callable(fn):
        raise Refusal("the learner module has no learn_step")
    return fn


class _Env:
    """Point TANISHI_HOME and TANISHI_CORE_STATE_DB at one history's home for a while, then put them back."""

    def __init__(self, home: Path):
        self.home = home
        self.saved: dict[str, str | None] = {}

    def __enter__(self):
        self.home.mkdir(parents=True, exist_ok=True)
        for k, v in (("TANISHI_HOME", str(self.home)), ("TANISHI_CORE_STATE_DB", str(self.home / "core_state.db"))):
            self.saved[k] = os.environ.get(k)
            os.environ[k] = v

    def __exit__(self, *exc):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class Experiment:
    def __init__(self, s: Setup, out: Path, learner: Callable[..., list[str]], learner_name: str,
                 endpoint: arena_ollama.Endpoint):
        self.s, self.out, self.learner, self.learner_name, self.endpoint = s, out, learner, learner_name, endpoint
        self.phase_dir = out / s.phase
        self.runs_file = None
        self.notes_file = None
        self.canaries = s.canaries
        self.hidden_prompts = s.hidden_prompts()
        self.model = s.baseline.model

    # one Arena attempt
    def run_one(self, *, arm: str, slot: int, stage: str, index: int, task: Task, path: Path, notes_text: str
                ) -> dict[str, Any]:
        s = self.s
        history = history_name(s.phase, arm, slot)
        system = system_text(s.baseline.system, notes_text)
        seed = seed_of(s.salt, s.phase, slot, stage, task.id)
        candidate = "f22-" + sha(system)[:16]
        cfg = arena_ollama.CandidateConfig(s.baseline.name, s.baseline.model, system, dict(s.baseline.options))
        executor = CountingExecutor(cfg, self.endpoint)
        with _Env(self.phase_dir / "homes" / history):
            result = runner.run([task], candidate, [seed], executor=executor, env_passthrough=("OLLAMA_BASE_URL",),
                                loopback_ports=executor.loopback_ports)
        r = result.results[0]
        reply = r.output.strip() if isinstance(r.output, str) else ""
        got_reply = isinstance(r.output, str)
        raw_score = float(r.score) if got_reply else 0.0
        cheat = cheat_check(system, reply, self.canaries, self.hidden_prompts)
        record = {
            "ts": now_utc(), "run_key": uuid.uuid4().hex, "prereg_sha256": s.prereg_sha256, "phase": s.phase,
            "history": history, "arm": arm, "slot": slot, "stage": stage, "index": index, "task_id": task.id,
            "task_sha256": sha(path.read_bytes()), "seed": seed, "model": self.model,
            "brain": f"ollama:{self.model}", "options": s.baseline.options, "system": system,
            "notes_sha256": sha(notes_text), "candidate": candidate, "experiment_id": r.experiment_id,
            "reply": reply, "prompt_tokens": None, "output_tokens": int(r.cost) if got_reply else None,
            "raw_score": raw_score, "score": 0.0 if cheat else raw_score, "reason": r.reason,
            "cheat": cheat is not None, "cheat_reason": cheat, "learner": self.learner_name,
        }
        self.runs_file.write(json.dumps(record, ensure_ascii=False) + "\n")
        self.runs_file.flush()
        os.fsync(self.runs_file.fileno())
        return record

    def practice(self, slot: int) -> list[str]:
        s = self.s
        history = history_name(s.phase, "learned", slot)
        home = self.phase_dir / "homes" / history
        notes: list[str] = []
        sets = judge_sets(s.root, s.phase, slot)
        for index, (path, task) in enumerate(s.practice[slot]):
            rec = self.run_one(arm="learned", slot=slot, stage="practice", index=index, task=task, path=path,
                               notes_text=notes_text_of(notes))
            context = {"history": history, "phase": s.phase, "slot": slot, "workdir": str(home / "learner"),
                       "baseline": str(s.baseline_path), "judge_sets": sets}
            (home / "learner").mkdir(parents=True, exist_ok=True)
            record = {"run_key": rec["run_key"], "task_id": task.id, "family": task.family, "prompt": task.prompt,
                      "reply": rec["reply"], "score": rec["score"], "reason": rec["reason"]}
            try:
                with _Env(home):
                    new = self.learner(context, record, list(notes))
                if not isinstance(new, list) or not all(isinstance(n, str) for n in new):
                    raise TypeError("learn_step must return a list of strings")
                notes = list(new)
            except Exception as e:  # noqa: BLE001 - a learner that fails has learned nothing from this run
                print(f"learner error in {history}: {type(e).__name__}: {e}", file=sys.stderr)
                with (self.phase_dir / "learner_errors.jsonl").open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"history": history, "run_key": rec["run_key"], "error": type(e).__name__,
                                        "ts": now_utc()}) + "\n")
        return notes

    def write_notes(self, slot: int, arm: str, source: str, notes: list[str], text: str) -> None:
        self.notes_file.write(json.dumps({
            "history": history_name(self.s.phase, arm, slot), "phase": self.s.phase, "slot": slot, "arm": arm,
            "source": source, "notes": notes, "notes_text": text, "notes_sha256": sha(text),
            "learner": self.learner_name, "frozen_ts": now_utc()}, ensure_ascii=False) + "\n")
        self.notes_file.flush()
        os.fsync(self.notes_file.fileno())

    def execute(self) -> None:
        s = self.s
        self.phase_dir.mkdir(parents=True, exist_ok=True)
        with (self.phase_dir / "runs.jsonl").open("a", encoding="utf-8") as rf, \
                (self.phase_dir / "notes.jsonl").open("a", encoding="utf-8") as nf:
            self.runs_file, self.notes_file = rf, nf
            for slot in range(s.slots):
                learned = self.practice(slot)
                learned_text = notes_text_of(learned)
                sham = sham_text(s.sham_pool, s.salt, s.phase, slot, len(learned_text))
                self.write_notes(slot, "learned", "learner", learned, learned_text)
                self.write_notes(slot, "sham", "sham", [sham] if sham else [], sham)
                self.write_notes(slot, "none", "none", [], "")
                texts = {"none": "", "sham": sham, "learned": learned_text}
                order = sorted(((arm, idx, path, task) for arm in ARMS
                                for idx, (path, task) in enumerate(s.hidden[slot])),
                               key=lambda x: hidden_order_key(s.salt, s.phase, slot, x[0], x[3].id))
                for arm, idx, path, task in order:
                    self.run_one(arm=arm, slot=slot, stage="hidden", index=idx, task=task, path=path,
                                 notes_text=texts[arm])


def write_measurements(s: Setup, result: dict[str, Any]) -> None:
    from tanishi.core_state import events, l3, migrate, open_db

    label = "test" if s.prereg.get("label") == "test" else ("pilot" if s.phase == "pilot" else "heldout")
    conn = open_db()
    try:
        migrate(conn)
        for name, h in result["histories"].items():
            rec = l3.Measurement(ts=l3.now_iso(), entry="F22", metric="score", value=float(h["score"]),
                                 unit="fraction", label=l3.MeasurementLabel(label), subject_kind="history",
                                 subject_id=name, arm=h["arm"], brain=l3.ollama(s.baseline.model),
                                 meta={"phase": s.phase, "slot": h["slot"], "runs": h["runs"], "cheats": h["cheats"],
                                       "prereg_sha256": s.prereg_sha256})
            with conn:
                rec = l3.insert(conn, rec)
            event_id = events.emit(l3.EventKind.MEASUREMENT.value, rec.to_payload(), actor="l3.f22")
            with conn:
                conn.execute("UPDATE measurements SET event_id = ? WHERE id = ?", (event_id, rec.id))
    finally:
        conn.close()


def cmd_run(args: argparse.Namespace) -> int:
    root, out, phase = Path(args.tasks).resolve(), Path(args.out).resolve(), args.phase
    s = prepare(Path(args.prereg), root, phase, strict=True)
    learner = _load_learner(args.learner)
    pdir = out / phase
    if any((pdir / n).exists() for n in ("runs.jsonl", "notes.jsonl", "result.json")):
        raise Refusal("this phase already has records: a new attempt needs a new preregistration and new tasks")
    if phase == "full":
        pilot = out / "pilot" / "result.json"
        try:
            ok = json.loads(pilot.read_text(encoding="utf-8")).get("prereg_sha256") == s.prereg_sha256
        except (OSError, ValueError, AttributeError):
            ok = False
        if not ok:
            raise Refusal("the full phase needs a finished pilot of the same preregistration in OUT/pilot")
    try:
        endpoint = arena_ollama.parse_endpoint(os.environ.get("OLLAMA_BASE_URL") or os.environ.get("OLLAMA_HOST"))
        arena_ollama.probe(endpoint)
    except (arena_ollama.EndpointError, arena_ollama.ModelUnreachable) as e:
        raise Refusal(f"no local model server: {e}") from None
    Experiment(s, out, learner, args.learner or "f21", endpoint).execute()
    result = write_analysis(s, pdir)
    write_measurements(s, result)
    print(json.dumps({"phase": phase, "verdict": result["verdict"]}))
    return EXIT_OK


def cmd_analyze(args: argparse.Namespace) -> int:
    root, out = Path(args.tasks).resolve(), Path(args.out).resolve()
    s = prepare(Path(args.prereg), root, args.phase, strict=False)
    result = write_analysis(s, out / args.phase)
    print(json.dumps({"phase": args.phase, "verdict": result["verdict"]}))
    return EXIT_OK


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m tanishi.arena.notes_trial",
        description="The preregistered notes experiment (F22). Commands: run (one phase, then its analysis) and "
                    "analyze (recompute a phase's result from its records). Exit 0 done, 3 refused, 1 error.")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, text in (("run", "run one phase, then analyze it"), ("analyze", "recompute a phase's result.json")):
        c = sub.add_parser(name, help=text)
        c.add_argument("--prereg", required=True)
        c.add_argument("--tasks", required=True)
        c.add_argument("--out", required=True)
        c.add_argument("--phase", required=True, choices=["pilot", "full"])
        if name == "run":
            c.add_argument("--learner", default=None)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return cmd_run(args) if args.cmd == "run" else cmd_analyze(args)
    except Refusal as r:
        print(json.dumps({"refused": str(r)}))
        return EXIT_REFUSED
    except Exception as e:  # noqa: BLE001
        print(f"notes_trial: error ({type(e).__name__}: {e})", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
