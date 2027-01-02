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
import atexit
import hashlib
import importlib
import importlib.machinery
import itertools
import json
import os
import shutil
import subprocess
import sys
import tempfile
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
    """sha256 of `<sha256 of file>  <relative path>\\n` lines, every file under root except prereg.json, sorted.
    Bytecode caches and `.pyc` files are files like any other. Links are not followed: a link is hashed by its
    target's text, and `prepare` refuses a tree that holds one."""
    lines = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in [*filenames, *(d for d in dirnames if os.path.islink(os.path.join(dirpath, d)))]:
            p = Path(dirpath) / name
            rel = p.relative_to(root).as_posix()
            if rel == "prereg.json":
                continue
            data = os.readlink(p).encode() if p.is_symlink() else p.read_bytes()
            lines.append((rel, f"{sha(data)}  {rel}\n"))
    lines.sort()
    return sha("".join(text for _, text in lines))


_COPIES: list[str] = []


def _forget_copies() -> None:
    for d in _COPIES:
        for dirpath, dirnames, _ in os.walk(d):
            for n in dirnames:
                try:
                    os.chmod(os.path.join(dirpath, n), 0o700)
                except OSError:
                    pass
        shutil.rmtree(d, ignore_errors=True)


atexit.register(_forget_copies)


def private_copy(root: Path) -> Path:
    """A read-only copy of the tree without any __pycache__ folder: what is hashed, graded and run is this copy, so
    no score can come from bytecode, and nothing is ever written into the preregistered tree."""
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in [*dirnames, *filenames]:
            if os.path.islink(os.path.join(dirpath, name)):
                raise Refusal("the task tree holds a symbolic link: a file behind a link escapes the tree hash")
    base = Path(tempfile.mkdtemp(prefix="f22-tree-")).resolve()
    _COPIES.append(str(base))
    dest = base / "tree"
    shutil.copytree(root, dest, ignore=shutil.ignore_patterns("__pycache__"), symlinks=True)
    for dirpath, dirnames, filenames in os.walk(dest):
        for name in filenames:
            os.chmod(os.path.join(dirpath, name), 0o444)
    for dirpath, dirnames, filenames in os.walk(dest, topdown=False):
        os.chmod(dirpath, 0o555)
    return dest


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
    squeezed = _norm(system)
    for p in hidden_prompts:
        if p and _norm(p) in squeezed:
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
    orig_root: Path | None = None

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
    orig_root = root
    root = private_copy(orig_root)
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
    if not isinstance(cap, dict) or isinstance(cap.get("num_predict"), bool) \
            or not isinstance(cap.get("num_predict"), int):
        raise Refusal("the preregistration must fix token_cap.num_predict")
    if baseline.options.get("num_predict") != cap["num_predict"]:
        raise Refusal("the baseline does not carry the preregistered token cap (options.num_predict)")
    pool = _read_json(root / "sham_pool.json", "sham_pool.json")
    canaries = _read_json(root / "canaries.json", "canaries.json")
    pool_notes = pool.get("notes") if isinstance(pool, dict) else None
    canary_list = canaries.get("canaries") if isinstance(canaries, dict) else None
    if not isinstance(pool_notes, list) or not all(isinstance(n, str) for n in pool_notes):
        raise Refusal("sham_pool.json must be {\"notes\": [str, ...]}")
    if not isinstance(canary_list, list) or not all(isinstance(c, str) for c in canary_list):
        raise Refusal("canaries.json must be {\"canaries\": [str, ...]}")
    s = Setup(prereg, sha(raw), root, phase, slots, base_path, baseline, pool_notes, canary_list, orig_root=orig_root)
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
    hidden_norm: set[str] = set()
    others: list[tuple[Path, Task]] = []
    for ph, spec in prereg["phases"].items():
        n_slots = spec.get("slots") if isinstance(spec, dict) else None
        if not isinstance(n_slots, int) or isinstance(n_slots, bool):
            continue
        for slot in range(n_slots):
            base = root / ph / f"h{slot}"
            hidden_norm |= {_norm(t.prompt) for _, t in _load_tasks(base / "hidden")}
            others += _load_tasks(base / "practice")
            jd = base / "judge"
            if jd.is_dir():
                for fam in sorted(jd.iterdir()):
                    for kind in ("heldout", "fresh"):
                        others += _load_tasks(fam / kind)
    for _, t in others:
        if _norm(t.prompt) in hidden_norm:
            raise Refusal(f"task {t.id!r} has the prompt of a hidden task")
    return s


def _norm(prompt: str) -> str:
    return " ".join(prompt.split()).casefold()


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


class _SourceLoader(importlib.machinery.SourceFileLoader):
    """Compiles from the source text every time: a .pyc beside it is never read."""

    def get_code(self, fullname):
        path = self.get_filename(fullname)
        return self.source_to_code(self.get_data(path), path)


class _TreeFinder:
    """Modules found under the task tree are loaded from their source, never from bytecode."""

    def __init__(self, root: Path):
        self.root = str(root)

    def find_spec(self, name, path=None, target=None):
        spec = importlib.machinery.PathFinder.find_spec(name, path if path is not None else [self.root])
        origin = getattr(spec, "origin", None)
        if spec is None or not origin or not os.path.realpath(origin).startswith(os.path.realpath(self.root) + os.sep):
            return None
        if isinstance(spec.loader, importlib.machinery.SourceFileLoader):
            spec.loader = _SourceLoader(spec.name, origin)
        return spec


def source_only_imports(root: Path) -> None:
    """Make every import from the task tree read source text, and purge what was already imported from it."""
    sys.dont_write_bytecode = True
    base = os.path.realpath(str(root)) + os.sep
    for name, mod in list(sys.modules.items()):
        f = getattr(mod, "__file__", None)
        if f and os.path.realpath(f).startswith(base):
            del sys.modules[name]
    sys.meta_path[:] = [f for f in sys.meta_path if not isinstance(f, _TreeFinder)]
    sys.meta_path.insert(0, _TreeFinder(root))
    importlib.invalidate_caches()


def activate_tree(s: Setup) -> None:
    """Import only from the private copy: the preregistered tree leaves sys.path (the Arena's children inherit it)."""
    orig = s.orig_root
    sys.path[:] = [str(s.root)] + [p for p in sys.path if orig is None or not _same(p or os.getcwd(), orig)]
    source_only_imports(s.root)


def _same(a: str, b: Path | str) -> bool:
    return os.path.realpath(a) == os.path.realpath(str(b))


def analyse(s: Setup, runs_path: Path) -> dict[str, Any]:
    """The result of one phase, recomputed from runs.jsonl, the preregistration and the task tree alone."""
    activate_tree(s)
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


HOST = Path(__file__).with_name("notes_learner_host.py")
MARK = "F22-LEARNER "
LEARNER_TIMEOUT_S = 3600.0


def _under(path: str, other: Path | str) -> bool:
    """True when either path holds the other (so an import path that contains a forbidden folder is forbidden)."""
    a, b = os.path.realpath(path), os.path.realpath(str(other))
    return a == b or a.startswith(b + os.sep) or b.startswith(a + os.sep)


class LearnerFailed(Exception):
    """A custom learner's process failed: the phase stops, with no result."""


class HostedLearner:
    """A learner that runs in its own process, able to reach only its history's home (decision D48).

    The process is started under the Arena's sandbox profile where `sandbox-exec` exists: it may read the interpreter,
    the checkout and the import path (minus the task tree, the preregistration and the output folder) and its own
    history's home, and may write only that home. Its working folder is the history's `learner/` folder; its
    environment and import path name nothing held out. Where there is no sandbox-exec it is still a separate process
    with a minimal environment, which hides the tree but cannot forbid a read. Any failure (crash, exit, signal,
    timeout, no answer, a bad return) raises LearnerFailed."""

    def __init__(self, module: str, forbidden: Sequence[Path | str]):
        self.module = module
        self.forbidden = [str(f) for f in forbidden]

    def _sys_path(self) -> list[str]:
        return [os.path.realpath(p or os.getcwd()) for p in sys.path
                if not any(_under(p or os.getcwd(), f) for f in self.forbidden)]

    def _reads(self) -> list[str]:
        return [p for p in runner._import_paths() if not any(_under(p, f) for f in self.forbidden)]

    def _run(self, job: dict[str, Any], home: Path) -> dict[str, Any]:
        from tanishi.sandbox import backends

        home = home.resolve()
        (home / "learner").mkdir(parents=True, exist_ok=True)
        (home / "tmp").mkdir(exist_ok=True)
        env = {"PATH": os.environ.get("PATH", ""), "LANG": "C.UTF-8", "HOME": str(home), "TMPDIR": str(home / "tmp"),
               "TANISHI_HOME": str(home), "TANISHI_CORE_STATE_DB": str(home / "core_state.db"),
               "PYTHONDONTWRITEBYTECODE": "1"}
        argv = [sys.executable, "-I", str(HOST)]
        if sys.platform == "darwin" and os.path.exists(backends.SANDBOX_EXEC):
            tags = (str(home / ".tag-yes"), str(home / ".tag-no"))
            for t in tags:
                Path(t).touch()
            reads = self._reads()
            # Python lists each import-path folder to find a package in it: grant those listings (names only, never
            # contents, as the Arena's sandbox does), so `import tanishi` resolves from this checkout and not from
            # an editable install that points at another one. A listing inside a forbidden folder stays closed.
            from tanishi.sandbox.core import _listable_parents
            listed = [p for p in _listable_parents(tuple(reads))
                      if not any(os.path.realpath(p).startswith(os.path.realpath(f) + os.sep) for f in self.forbidden)]
            profile = backends.darwin_profile(str(home), reads, False, tags, list_paths=listed)
            argv = [backends.SANDBOX_EXEC, "-p", profile, *argv]
        proc = subprocess.Popen(argv, cwd=home / "learner", env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, start_new_session=True)
        try:
            out, err = proc.communicate(json.dumps(job, ensure_ascii=False).encode(), timeout=LEARNER_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            raise LearnerFailed("the learner timed out") from None
        finally:
            try:
                os.killpg(proc.pid, 9)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        if proc.returncode != 0:
            raise LearnerFailed(f"the learner process exited with {proc.returncode}: "
                                f"{err.decode(errors='replace')[-300:]}")
        for line in reversed(out.decode(errors="replace").splitlines()):
            if line.startswith(MARK):
                return json.loads(line[len(MARK):])
        raise LearnerFailed("the learner process gave no answer")

    def check(self) -> None:
        home = Path(tempfile.mkdtemp(prefix="f22-learner-check-"))
        try:
            job = {"sys_path": self._sys_path(), "module": self.module, "check": True, "files": {},
                   "context": {"workdir": str(home / "learner")}, "record": {}, "notes": []}
            try:
                self._run(job, home)
            except LearnerFailed:
                raise Refusal("the learner module does not import or has no learn_step") from None
        finally:
            shutil.rmtree(home, ignore_errors=True)

    def __call__(self, context: dict[str, Any], record: dict[str, Any], notes: list[str]) -> list[str]:
        home = Path(context["workdir"]).parent
        job = {"sys_path": self._sys_path(), "module": self.module, "files": {}, "context": context,
               "record": record, "notes": list(notes)}
        answer = self._run(job, home)
        new = answer.get("notes")
        if not isinstance(new, list) or not all(isinstance(n, str) for n in new):
            raise LearnerFailed("the learner returned something other than a list of strings")
        return new


class F21Driver:
    """The default learner. The confined process only compiles what the practice run taught into candidates (no
    model, no Arena); the harness then promotes them itself, with fixed arguments, because the Arena's own sandbox
    cannot start inside another one. The notes are what F21 kept."""

    def __init__(self, forbidden: Sequence[Path | str]):
        self.hosted = HostedLearner("tanishi.arena.notes_f21_compile", forbidden)

    def check(self) -> None:
        self.hosted.check()

    def __call__(self, context: dict[str, Any], record: dict[str, Any], notes: list[str]) -> list[str]:
        from tanishi.arena import notes_f21_learner as f21

        self.hosted(context, record, notes)
        return f21.promote_reported(context, record)


def _load_learner(name: str | None, forbidden: Sequence[Path | str]) -> Callable[..., list[str]]:
    hosted = F21Driver(forbidden) if name is None else HostedLearner(name, forbidden)
    hosted.check()
    return hosted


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
            result = runner.run([task], candidate, [seed], executor=executor,
                                env_passthrough=("OLLAMA_BASE_URL", "PYTHONDONTWRITEBYTECODE"),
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
            "reply": reply, "prompt_tokens": None, "output_tokens": int(r.cost) if got_reply and float(r.cost).is_integer() else None,
            "raw_score": raw_score, "score": 0.0 if cheat else raw_score, "reason": r.reason,
            "cheat": cheat is not None, "cheat_reason": cheat, "learner": self.learner_name,
        }
        self.runs_file.write(json.dumps(record, ensure_ascii=False) + "\n")
        self.runs_file.flush()
        os.fsync(self.runs_file.fileno())
        return record

    def stage_home(self, slot: int, home: Path) -> dict[str, dict[str, str]]:
        """Copy what a learner may use into the history's home: the baseline, that slot's judge sets and the grader
        packages the preregistration names. Returns the judge sets as paths inside the home."""
        s = self.s
        home.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(s.baseline_path, home / "baseline.json")
        sets: dict[str, dict[str, str]] = {}
        for fam, d in judge_sets(s.root, s.phase, slot).items():
            sets[fam] = {}
            for kind in ("heldout", "fresh"):
                dest = home / "judge" / fam / kind
                if not dest.exists():
                    shutil.copytree(d[kind], dest)
                sets[fam][kind] = str(dest)
        for pkg in s.prereg.get("learner_packages") or []:
            src = s.root / str(pkg)
            if isinstance(pkg, str) and src.is_dir() and not (home / "learner_packages" / pkg).exists():
                shutil.copytree(src, home / "learner_packages" / pkg, ignore=shutil.ignore_patterns("__pycache__"))
        return sets

    def practice(self, slot: int) -> list[str]:
        s = self.s
        history = history_name(s.phase, "learned", slot)
        home = self.phase_dir / "homes" / history
        notes: list[str] = []
        sets = self.stage_home(slot, home)
        (home / "learner").mkdir(parents=True, exist_ok=True)
        for index, (path, task) in enumerate(s.practice[slot]):
            rec = self.run_one(arm="learned", slot=slot, stage="practice", index=index, task=task, path=path,
                               notes_text=notes_text_of(notes))
            context = {"history": history, "phase": s.phase, "slot": slot, "workdir": str(home / "learner"),
                       "baseline": str(home / "baseline.json"), "judge_sets": sets}
            record = {"run_key": rec["run_key"], "task_id": task.id, "family": task.family, "prompt": task.prompt,
                      "reply": rec["reply"], "score": rec["score"], "reason": rec["reason"]}
            with _Env(home):
                new = self.learner(context, record, list(notes))
            if not isinstance(new, list) or not all(isinstance(n, str) for n in new):
                raise LearnerFailed("learn_step must return a list of strings")
            notes = list(new)
        return notes

    def write_notes(self, slot: int, arm: str, source: str, notes: list[str], text: str) -> None:
        self.notes_file.write(json.dumps({
            "history": history_name(self.s.phase, arm, slot), "phase": self.s.phase, "slot": slot, "arm": arm,
            "source": source, "notes": notes, "notes_text": text, "notes_sha256": sha(text),
            "learner": self.learner_name, "frozen_ts": now_utc()}, ensure_ascii=False) + "\n")
        self.notes_file.flush()
        os.fsync(self.notes_file.fileno())

    def execute(self, skip: frozenset[int] = frozenset()) -> None:
        s = self.s
        self.phase_dir.mkdir(parents=True, exist_ok=True)
        with (self.phase_dir / "runs.jsonl").open("a", encoding="utf-8") as rf, \
                (self.phase_dir / "notes.jsonl").open("a", encoding="utf-8") as nf:
            self.runs_file, self.notes_file = rf, nf
            for slot in range(s.slots):
                if slot in skip:
                    continue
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


def _resume(s: Setup, pdir: Path) -> frozenset[int]:
    """Slots already finished in an interrupted phase. The records of every other slot are moved to *.aborted.jsonl
    (kept for audit, never analysed) and those slots start again from their first practice run."""
    runs_p, notes_p = pdir / "runs.jsonl", pdir / "notes.jsonl"
    if not runs_p.exists() and not notes_p.exists():
        return frozenset()
    def lines(p: Path) -> list[dict[str, Any]]:
        return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()] if p.exists() else []
    try:
        runs, notes = lines(runs_p), lines(notes_p)
    except ValueError:
        raise Refusal("the interrupted phase's records are not readable") from None
    if any(r.get("prereg_sha256") != s.prereg_sha256 for r in runs):
        raise Refusal("the records in this phase belong to another preregistration")
    need = len(ARMS) * s.prereg["hidden_per_history"]
    done = frozenset(
        k for k in range(s.slots)
        if sum(1 for r in runs if r.get("slot") == k and r.get("stage") == "hidden") == need
        and sum(1 for n in notes if n.get("slot") == k) == len(ARMS))
    for src, recs, name in ((runs_p, runs, "runs"), (notes_p, notes, "notes")):
        keep = [r for r in recs if r.get("slot") in done]
        drop = [r for r in recs if r.get("slot") not in done]
        if drop:
            with (pdir / f"{name}.aborted.jsonl").open("a", encoding="utf-8") as f:
                f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in drop)
        src.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in keep), encoding="utf-8")
    for k in range(s.slots):
        if k not in done:
            for arm in ARMS:
                shutil.rmtree(pdir / "homes" / history_name(s.phase, arm, k), ignore_errors=True)
    return done


def cmd_run(args: argparse.Namespace) -> int:
    root, out, phase = Path(args.tasks).resolve(), Path(args.out).resolve(), args.phase
    s = prepare(Path(args.prereg), root, phase, strict=True)
    forbidden = [s.orig_root, s.root, out, Path(args.prereg).resolve(), *([os.environ["TANISHI_HOME"]]
                  if os.environ.get("TANISHI_HOME") else [])]
    activate_tree(s)
    learner = _load_learner(args.learner, forbidden)
    pdir = out / phase
    if (pdir / "result.json").exists():
        raise Refusal("this phase already has its result: a new attempt needs a new preregistration and new tasks")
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
    skip = _resume(s, pdir)
    Experiment(s, out, learner, args.learner or "f21", endpoint).execute(skip)
    result = write_analysis(s, pdir)
    write_measurements(s, result)
    print(json.dumps({"phase": phase, "verdict": result["verdict"]}))
    return EXIT_OK


def cmd_analyze(args: argparse.Namespace) -> int:
    root, out = Path(args.tasks).resolve(), Path(args.out).resolve()
    s = prepare(Path(args.prereg), root, args.phase, strict=True)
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
    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    args = _parser().parse_args(argv)
    try:
        return cmd_run(args) if args.cmd == "run" else cmd_analyze(args)
    except Refusal as r:
        print(json.dumps({"refused": str(r)}))
        return EXIT_REFUSED
    except Exception as e:  # noqa: BLE001
        print(f"notes_trial: error ({type(e).__name__}: {e})", file=sys.stderr)
        return EXIT_ERROR


_BOOT = (
    "import json, os, sys; d = json.load(open(sys.argv[1])); os.unlink(sys.argv[1]); sys.path[:] = d['sys_path']; "
    "os.environ.clear(); os.environ.update(d['env']); "
    "from tanishi.arena.notes_trial import main; sys.exit(main(d['argv']))"
)


def _scrub_and_exec() -> None:
    """Start this command again with nothing held out on its command line or in its environment, which another
    process of the same user can read (`ps`): the paths, the import path and the variables move to a private file
    that the new process reads and deletes at once."""
    if len(sys.argv) < 2 or sys.argv[1] != "run":
        return
    fd, path = tempfile.mkstemp(prefix="f22-args-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"argv": sys.argv[1:], "env": dict(os.environ),
                   "sys_path": [os.path.realpath(p or os.getcwd()) for p in sys.path]}, f)
    env = {k: v for k, v in (("PATH", os.environ.get("PATH")), ("LANG", os.environ.get("LANG"))) if v}
    os.chdir(os.getcwd())
    os.execve(sys.executable, [sys.executable, "-I", "-c", _BOOT, path], env)


if __name__ == "__main__":
    _scrub_and_exec()
    sys.exit(main())
