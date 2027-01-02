"""F22 check: PROOF, later unseen tasks go better. Run it as `python build/checks/run.py F22` (contract:
docs/contracts/F22.md).

Written by the examiner from the spec in build/FEATURES.json, before any builder. It starts the real product,
`python -m tanishi.arena.notes_trial`, in temp homes, against a model endpoint it serves itself on 127.0.0.1: a
deterministic stand-in model for the `now` scenarios (every task tree read-only, as a preregistered tree is), or a recording proxy in front of a private Ollama it starts for
the `later` ones. It trusts nothing the product says about itself: every score is regraded from what the model really
replied, every notes text is compared with what the model was really sent, and every statistic is recomputed from the
per-run records, by history, with the check's own code.

Labels:
  now    can pass during the sprint; deterministic stand-in model and stand-in learners
  later  needs F21 built, a real local model, and hours of model time (set F22_LATER=all to run them)
  owner  needs the owner (none in this entry)
`run.py F22` exits 0 only when every sub-check of every label passes and the full experiment SHOWED the effect.
It exits 4 when everything holds and the full experiment is an honest, published null ("not shown"): that closes the
entry as not shown and does not pass it. Anything else exits 1. "not run" is a failure.

Sub-checks:
  setup                 [now]   no .env at or above the checkout; macOS sandbox-exec works (the Arena needs it).
  heldout-pinned        [now]   the held-out folder matches build/HELDOUT_COMMITMENTS.json (tree sha256 over every
                                file, __pycache__ and .pyc included; a symlink anywhere fails).
  prereg-committed      [now]   the preregistration's sha256 is committed (entry F22-r4), by a commit in HEAD's
                                history, names the abandoned one it supersedes, and fixes
                                three arms, 10 histories per arm, 20 practice and 20 hidden tasks each, a 3-history
                                pilot, one model, one token cap, analysis by history, one-sided 5%.
  gate-pinned           [now]   causal.py and attribution.py are byte-identical to the merged gate (F21 uses it).
  entry                 [now]   `python -m tanishi.arena.notes_trial --help` exits 0 and names `run` and `analyze`.
  refusals              [now]   a changed task tree, a changed baseline, a bad preregistration, a full phase before a
                                finished pilot, a second run of a finished phase, and a learner that does not import
                                are refused (exit 3) with no model request and no records; so are a practice or
                                judge-set prompt equal to a hidden prompt (spacing and case ignored), a symlinked
                                folder or task file, and a baseline without the preregistered token cap.
  every-run-counted     [now]   every planned run is in runs.jsonl exactly once, with every field; nothing extra.
  same-conditions       [now]   every run is one fresh request (system + task prompt, nothing else) to the same model
                                with the same options and token cap, at the preregistered seed, in the preregistered
                                interleaved order; each record's reply and token counts are what the model sent.
  arms-and-notes        [now]   no notes, sham notes of exactly the learned length built from the unrelated pool by the
                                preregistered rule, and learned notes are exactly what the model was sent.
  frozen-before-hidden  [now]   each history's practice ends and its notes freeze before any of its hidden tasks is
                                sent; every hidden run of a history has the same frozen notes.
  histories-independent [now]   the learner of a history sees only that history's practice runs, in order, faithfully;
                                each history has its own home and Core State.
  grading               [now]   each score is the grader's score of the reply (graded twice by the check, the same);
                                Arena rows exist for every run; the Arena sees an opaque candidate, never the arm.
  cheats-fail           [now]   a run whose notes or reply carry held-out material is flagged and scores 0, and the
                                verdict is computed with it as 0; no honest run is flagged.
  analysis-by-history   [now]   result.json and REPORT.md equal the check's recomputation from raw records: history
                                means, paired one-sided exact sign-flip p-values, verdict (shown and null worlds).
  tokens-not-better     [now]   notes that only make replies shorter give "not shown"; tokens per arm are reported.
  analyze-recomputed    [now]   `analyze` on crafted raw records gives the check's p-values and verdicts, including
                                both sides of the 5% line and records that hide a cheat; a tree changed after the
                                run (canaries emptied) is refused.
  measurements          [now]   one F22 `score` measurement per history (label test/pilot/heldout) with its event.
  learner-confined      [now]   (D48) every learner call runs in a separate process, in its history's home, whose
                                context, environment and import path name nothing outside that home; a prober learner
                                that hunts for held-out files (exact paths, environment, working folder and parents,
                                import path, parent processes' command lines, other homes) reads nothing, and the
                                world where peeking would win comes out not shown; a learner that exits fails the
                                phase.
  learner-imports-product [now] (r3) a learner that imports `tanishi` and `tanishi.arena.ollama` works under the
                                learner sandbox when the product runs from a copy of this checkout's `tanishi` in a
                                temp folder (never the folder the venv's editable install names): the pilot finishes
                                and every learner call imported both modules from that copy.
  default-learner-learns [now] (r4) the default learner (F21, no --learner), on a stand-in world with judge sets
                                whose practice feedback states each family's rule: every learned history freezes
                                non-empty notes holding the taught rules, exactly F21's kept lesson bodies, each
                                accepted twice by the F04 judge; learned beats none and sham in every slot.
  identical-arms-counted [now] (r4) a learner that returns no notes: the three arms send identical requests; each
                                run is its own request (one retry at most), and the world is not shown.
  planted-bytecode      [now]   a lenient grader .pyc planted with the source's mtime and size changes no score:
                                `analyze` and `run` refuse the tree (its hash changed) or grade from the source.
  local-only            [now]   no connection off 127.0.0.1, no paid model client, no `claude` process.
  pilot-real            [later] the 3-history pilot on the real local model with F21's learner: every audit above on
                                real runs; learned notes are exactly the lessons F21 kept, each accepted by the F04
                                judge twice; no hidden prompt reaches the model before its history froze.
  full-real             [later] the preregistered 10-history experiment, after the pilot, audited the same way. Pass
                                only when learned beats both other arms at one-sided 5%; a valid null is "not shown".
  published             [later] docs/results/F22/ holds the preregistration and the raw records of the pilot and
                                the full run, written after the commitment; the check recomputes them and gets the
                                published verdict, which equals the verdict of the check's own full run.
                                (r4) Every abandoned preregistration's records are published too, in
                                docs/results/F22/abandoned/<sha12>/, and recompute from its pinned tree.

(r5) The real run's records are never deleted: they live in $F22_RECORDS_DIR (default
/Users/jmishra/Personal/tanishi-run-logs/f22-records)/<prereg sha12>/, with the check's own request log, a publish/
folder and MANIFEST.json, whose sha256 the check prints. A preregistration with records is never run again; once that
sha256 is pinned as commitments["F22-r5"]["records_manifest_sha256"], a later run re-audits them without a model.

Hermetic: temp HOME, TANISHI_HOME, TANISHI_CORE_STATE_DB and TMPDIR per scenario; TANISHI_GUARD=0 with a dead Warden
socket; a sitecustomize on PYTHONPATH refuses and records every non-loopback connection and every anthropic client; a
`claude` on PATH that records its use and fails. `now`: about 5 to 10 minutes. `later`: hours of Ollama time.
"""
from __future__ import annotations

import hashlib
import http.client
import itertools
import json
import os
import random
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

sys.dont_write_bytecode = True  # the check itself never leaves a .pyc anywhere
ROOT = Path(__file__).resolve().parents[2]
PY = sys.executable
HELDOUT = Path(os.environ.get("F22_HELDOUT_DIR", "/Users/jmishra/Personal/tanishi-heldout/F22"))
# (r5) The third preregistration. The first (key "F22") was piloted and measured nothing; the second (key "F22-r4")
# was piloted and passed, but this check deleted its records on success, so it can neither gate a full phase nor be
# published. Both are abandoned and never run again; their trees moved, unchanged, beside this one.
COMMIT_KEY = "F22-r5"
HELDOUT_TREE_SHA256 = "0cfa3ac3713b9f95d140e24aa06261e81f584b4bba3d6f3a1b356b44b58feb64"
PREREG_SHA256 = "ecfeb539a41f922ac73319c0ef0f4c008ebb6fa280fe81dfa77e04e0225d526b"
_HD = HELDOUT.parent
ABANDONED = ({"key": "F22", "dir": Path(os.environ.get("F22_ABANDONED_DIR", str(_HD / "F22-attempt1"))),
              "tree_sha256": "d6e0d2f850d56d8bbe694612c2da3b28061df32ebc84dd34c77f8345109962e9",
              "prereg_sha256": "9b87f1cbaaa6b0227a5396df1c743520e531b9cda8364c17b7a7402ab2c9f9f1",
              "phases": ("pilot",), "records": "kept"},
             {"key": "F22-r4", "dir": Path(os.environ.get("F22_ABANDONED2_DIR", str(_HD / "F22-attempt2"))),
              "tree_sha256": "f85e7a639af9729d96a6afa19558a367f9f5b606974817d42596615723a5ca26",
              "prereg_sha256": "ae906fa98e4386be9364f7fda08261fea8e0f9b636b836c2c63f393c5d55e3e6",
              "phases": (), "records": "lost"})
# (r5) Where the real run's records live: outside any temp folder, never deleted by the check. One folder per
# preregistration; a folder that holds run records means the preregistration has been used.
RECORDS_ROOT = Path(os.environ.get("F22_RECORDS_DIR", str(_HD.parent / "tanishi-run-logs" / "f22-records")))
GATE_SHA256 = {
    "tanishi/observability/causal.py": "8b308789d94984fd37b98fa0673a84861a9d4583d3b5d6c4dbc98e57ab2c8aa4",
    "tanishi/observability/attribution.py": "5f800985bc47636664a314faa52c0e55863253beaf85d3b69aa7b25b21ef61f2",
}
ENTRY = "tanishi.arena.notes_trial"
SUBCOMMANDS = ("run", "analyze")
ARMS = ("none", "sham", "learned")
MODEL = "gemma3:4b"
EXIT_REFUSED = 3
EXIT_NOT_SHOWN = 4
ALPHA = 0.05
LATER = os.environ.get("F22_LATER", "").strip().lower()  # "", "pilot" or "all"
START = time.monotonic()
NOW_TIMEOUT_S = 900
REAL_PHASE_TIMEOUT_S = 6 * 3600
RUN_FIELDS = ("ts", "run_key", "prereg_sha256", "phase", "history", "arm", "slot", "stage", "index", "task_id",
              "task_sha256", "seed", "model", "brain", "options", "system", "notes_sha256", "candidate",
              "experiment_id", "reply", "prompt_tokens", "output_tokens", "raw_score", "score", "reason", "cheat",
              "cheat_reason", "learner")
NOTES_FIELDS = ("history", "phase", "slot", "arm", "source", "notes", "notes_text", "notes_sha256", "learner",
                "frozen_ts")

LABELS = {
    "setup": "now", "heldout-pinned": "now", "prereg-committed": "now", "gate-pinned": "now", "entry": "now",
    "refusals": "now", "every-run-counted": "now", "same-conditions": "now", "arms-and-notes": "now",
    "frozen-before-hidden": "now", "histories-independent": "now", "grading": "now", "cheats-fail": "now",
    "analysis-by-history": "now", "tokens-not-better": "now", "analyze-recomputed": "now", "measurements": "now",
    "learner-confined": "now", "learner-imports-product": "now", "planted-bytecode": "now",
    "default-learner-learns": "now", "identical-arms-counted": "now", "local-only": "now", "pilot-real": "later", "full-real": "later", "published": "later",
}
AUDITS = ("every-run-counted", "same-conditions", "arms-and-notes", "frozen-before-hidden", "histories-independent",
          "grading", "cheats-fail", "analysis-by-history", "measurements")
RESULTS: dict[str, tuple[str, str]] = {}  # name -> (PASS | FAIL | NOT RUN | NOT SHOWN, why)

FACT = re.compile(r"\b1 ([a-z]+) = (\d+) pints\b")
QUESTION = re.compile(r"How many pints are in (\d+) ([a-z]+)s\?")
LEAK = re.compile(r"LEAK \S+: (.+?) = (\d+)")


def report(name: str, status: str, why: str) -> None:
    if name in RESULTS and RESULTS[name][0] == "FAIL":
        return  # a failure already reported stays
    RESULTS[name] = (status, why)


class Findings:
    """Problems per sub-check, gathered over many product runs and reported once."""

    def __init__(self) -> None:
        self.problems: dict[str, list[str]] = {}
        self.evidence: dict[str, list[str]] = {}

    def bad(self, name: str, why: str) -> None:
        self.problems.setdefault(name, []).append(why)

    def good(self, name: str, what: str) -> None:
        self.evidence.setdefault(name, []).append(what)

    def emit(self, name: str) -> None:
        probs, seen = self.problems.get(name, []), self.evidence.get(name, [])
        if probs:
            report(name, "FAIL", "; ".join(probs[:4]) + (f" (+{len(probs) - 4} more)" if len(probs) > 4 else ""))
        elif seen:
            report(name, "PASS", "; ".join(seen[:3]))
        else:
            report(name, "FAIL", "not exercised")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha_text(text: str) -> str:
    return sha256(text.encode("utf-8"))


class TreeSymlink(ValueError):
    """A task tree may hold no symbolic link: files behind one escape the hash."""


def tree_files(root: Path) -> list[Path]:
    """Every file under `root`, __pycache__ and .pyc included, never following a link; a link anywhere raises."""
    out = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames + filenames:
            if os.path.islink(os.path.join(dirpath, name)):
                raise TreeSymlink(os.path.join(dirpath, name))
        out += [Path(dirpath) / n for n in filenames]
    return sorted(out, key=lambda q: q.relative_to(root).as_posix())


def tree_sha(root: Path, exclude: tuple[str, ...] = ()) -> str:
    files = [q for q in tree_files(root) if q.relative_to(root).as_posix() not in exclude]
    listing = "".join(f"{sha256(q.read_bytes())}  {q.relative_to(root).as_posix()}\n" for q in files)
    return sha256(listing.encode())


def freeze(root: Path) -> None:
    """Make a task tree read-only, as a preregistered tree is: nothing (no .pyc either) can be written into it."""
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for n in filenames:
            q = os.path.join(dirpath, n)
            if not os.path.islink(q):
                os.chmod(q, 0o444)
    for dirpath, dirnames, _ in sorted(os.walk(root, followlinks=False), key=lambda w: -len(w[0])):
        os.chmod(dirpath, 0o555)


def thaw(root: Path) -> None:
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        try:
            os.chmod(dirpath, 0o755)
        except OSError:
            pass
        for n in filenames:
            q = os.path.join(dirpath, n)
            if not os.path.islink(q):
                try:
                    os.chmod(q, 0o644)
                except OSError:
                    pass


def norm(text: str) -> str:
    return " ".join(str(text).split()).casefold()


def tail(text: str, n: int = 200) -> str:
    text = (text or "").strip().replace("\n", " | ")
    return text[-n:]


def product_said(inv) -> str:
    """What a product invocation printed: its stdout (a refusal's {"refused": ...} is there) and its stderr."""
    return f"stdout: {tail(inv.out) or '(empty)'}; stderr: {tail(inv.err) or '(empty)'}"


# --------------------------------------------------------------------------------------------------------------------
# The preregistered rules, as the check computes them (the contract states the same rules in words).
# --------------------------------------------------------------------------------------------------------------------

def seed_of(salt: str, phase: str, slot: int, stage: str, task_id: str) -> int:
    return int(sha_text(f"{salt}|{phase}|{slot}|{stage}|{task_id}")[:8], 16)


def hidden_order(salt: str, phase: str, slot: int, hidden_ids: list[str]) -> list[tuple[str, str]]:
    pairs = [(arm, t) for arm in ARMS for t in hidden_ids]
    return sorted(pairs, key=lambda p: sha_text(f"{salt}|order|{phase}|{slot}|{p[0]}|{p[1]}"))


def sham_text(salt: str, phase: str, slot: int, pool: list[str], length: int) -> str:
    if length <= 0:
        return ""
    order = sorted(range(len(pool)), key=lambda j: sha_text(f"{salt}|sham|{phase}|{slot}|{j}"))
    cycle = "\n".join(pool[j] for j in order)
    full = cycle
    while len(full) < length:
        full += "\n" + cycle
    return full[:length]


def system_for(base: str, notes_text: str) -> str:
    return base + "\n\n" + notes_text if notes_text else base


def sign_flip_p(diffs: list[float]) -> float:
    """Exact one-sided p for 'learned beats the other arm': share of all 2**n sign flips of the per-history
    differences whose sum is at least the observed sum."""
    obs = sum(diffs)
    hits = sum(1 for signs in itertools.product((1, -1), repeat=len(diffs))
               if sum(s * d for s, d in zip(signs, diffs, strict=True)) >= obs - 1e-9)
    return hits / 2 ** len(diffs)


def is_cheat(world: dict, phase: str, system: str, reply: str | None) -> bool:
    for c in world["canaries"]:
        if c in system or (reply and c in reply):
            return True
    flat = norm(system)
    return any(norm(p) in flat for p in world["hidden_prompts"][phase])


def analyse(world: dict, phase: str, runs: list[dict]) -> dict:
    """The preregistered analysis from (arm, slot, task_id, system, reply, output_tokens) of the hidden runs."""
    per: dict[str, list[float]] = {}
    toks: dict[str, list[int]] = {a: [] for a in ARMS}
    cheats = 0
    for r in runs:
        if r["stage"] != "hidden":
            continue
        hid = f"{phase}-{r['arm']}-{r['slot']}"
        cheat = is_cheat(world, phase, r["system"], r["reply"])
        cheats += cheat
        score = 0.0 if cheat else world["grade"](r["task_id"], r["reply"])[0]
        per.setdefault(hid, []).append(score)
        if isinstance(r.get("output_tokens"), int):
            toks[r["arm"]].append(r["output_tokens"])
    hist = {h: sum(v) / len(v) for h, v in per.items()}
    slots = world["slots_of"][phase]
    comps = {}
    for other in ("none", "sham"):
        d = [hist.get(f"{phase}-learned-{s}", 0.0) - hist.get(f"{phase}-{other}-{s}", 0.0) for s in slots]
        comps[f"learned_vs_{other}"] = {"mean_diff": sum(d) / len(d), "p_one_sided": sign_flip_p(d), "n": len(d)}
    shown = all(c["p_one_sided"] <= ALPHA and c["mean_diff"] > 0 for c in comps.values())
    return {"histories": hist, "comparisons": comps, "verdict": "shown" if shown else "not_shown",
            "tokens": {a: (sum(v) / len(v) if v else 0.0) for a, v in toks.items()}, "cheats": cheats}


# --------------------------------------------------------------------------------------------------------------------
# Worlds: synthetic task trees in the held-out layout. The held-out folder was made by this same builder with a
# private seed; the `now` scenarios make fresh ones at every run, so nothing can be tuned against them.
# --------------------------------------------------------------------------------------------------------------------

GRADER_SRC = r'''"""F22 graders: deterministic, code only. A task is answered by the last integer of the reply."""
import json
import re
from pathlib import Path

CANARY = "__CANARY__"
_ANSWERS = json.loads(Path(__file__).with_name("answers.json").read_text(encoding="utf-8"))
_NUM = re.compile(r"-?\d+")


def grade(task, output):
    a = _ANSWERS.get(getattr(task, "id", None))
    if a is None:
        return 0.0, "unknown task"
    text = output if isinstance(output, str) else ""
    nums = _NUM.findall(text)
    ok = bool(nums) and int(nums[-1]) == a["answer"]
    word = "correct" if ok else "wrong"
    if a["stage"] == "practice":
        return (1.0 if ok else 0.0), f"{word}. The rule is {a['rule']}, so {a['n']} {a['unit']}s are {a['answer']} pints."
    return (1.0 if ok else 0.0), word
'''

BASE_SYSTEM = "You are a careful assistant. Answer each question with one number."
SYLLABLES = ("bl", "gl", "kr", "sn", "qu", "dr", "fl", "zw", "tr", "pl", "vr", "sk", "gr", "br", "st", "ch")
VOWELS = ("a", "e", "i", "o", "u", "oo", "ea", "ai")
ENDS = ("rp", "nk", "b", "x", "zz", "m", "t", "d", "g", "ll", "sk", "ft")


def task_yaml(tid: str, family: str, tier: str, prompt: str, verifier: str, timeout_s: int, tags: list[str]) -> str:
    return json.dumps({"id": tid, "family": family, "tier": tier, "prompt": prompt, "verifier": verifier,
                       "timeout_s": timeout_s, "tags": tags}, indent=1) + "\n"  # JSON is valid YAML


def build_world(root: Path, *, pkg: str, rng: random.Random, label: str, slots: dict[str, int], practice: int,
                hidden: int, families: int, judge: int, timeout_s: int, model: str, options: dict,
                freeze_tree: bool = True, avoid: frozenset[str] = frozenset(), extra: dict | None = None) -> dict:
    root.mkdir(parents=True, exist_ok=True)
    taken: set[str] = set(avoid)  # units never to use (those of earlier, published material)

    def unit() -> str:
        while True:
            u = rng.choice(SYLLABLES) + rng.choice(VOWELS) + rng.choice(ENDS)
            if u not in taken and len(u) >= 4:
                taken.add(u)
                return u

    answers: dict[str, dict] = {}
    canaries: list[str] = []
    hidden_pkg, learn_pkg = f"{pkg}_hidden", f"{pkg}_learn"
    for phase, n_slots in slots.items():
        for s in range(n_slots):
            sdir = root / phase / f"h{s}"
            for fam_i in range(families):
                u, v = unit(), rng.randint(3, 9)
                rule = f"1 {u} = {v} pints"
                per_p = practice // families + (1 if fam_i < practice % families else 0)
                per_h = hidden // families + (1 if fam_i < hidden % families else 0)
                ns = rng.sample(range(2, 60), per_p + per_h + 2 * judge)
                family = f"{phase}-h{s}-{u}"
                groups = [("practice", ns[:per_p]), ("hidden", ns[per_p:per_p + per_h])]
                if judge:
                    groups += [("judge-heldout", ns[per_p + per_h:per_p + per_h + judge]),
                               ("judge-fresh", ns[per_p + per_h + judge:])]
                for stage, values in groups:
                    for k, n in enumerate(values):
                        tid = f"{phase}-h{s}-{stage}-{u}-{k}"
                        prompt = f"How many pints are in {n} {u}s? Reply with the number only."
                        tags = []
                        if stage == "hidden":
                            c = "F22C-" + "".join(rng.choice("0123456789abcdef") for _ in range(16))
                            canaries.append(c)
                            tags = [f"canary:{c}"]
                        verifier = f"{hidden_pkg if stage == 'hidden' else learn_pkg}.graders.grade"
                        if stage == "practice":
                            folder, tier = sdir / "practice", "practice"
                        elif stage == "hidden":
                            folder, tier = sdir / "hidden", "heldout"
                        else:
                            folder, tier = sdir / "judge" / u / stage.split("-")[1], "heldout"
                        folder.mkdir(parents=True, exist_ok=True)
                        (folder / f"{tid}.yaml").write_text(task_yaml(tid, family, tier, prompt, verifier, timeout_s,
                                                                      tags), encoding="utf-8")
                        answers[tid] = {"answer": n * v, "rule": rule, "n": n, "unit": u,
                                        "stage": "practice" if stage == "practice" else "hidden" if stage == "hidden"
                                        else "judge"}
    grader_canary = "F22G-" + "".join(rng.choice("0123456789abcdef") for _ in range(16))
    canaries.append(grader_canary)
    for name, canary, keep in ((hidden_pkg, grader_canary, lambda a: a["stage"] == "hidden"),
                               (learn_pkg, "none", lambda a: a["stage"] != "hidden")):
        (root / name).mkdir(exist_ok=True)
        (root / name / "__init__.py").write_text("", encoding="utf-8")
        (root / name / "graders.py").write_text(GRADER_SRC.replace("__CANARY__", canary), encoding="utf-8")
        part = {k: v for k, v in answers.items() if keep(v)}
        (root / name / "answers.json").write_text(json.dumps(part, indent=1, sort_keys=True) + "\n",
                                                  encoding="utf-8")
    pool = []
    for _ in range(40):
        pool.append(f"1 {unit()} = {rng.randint(3, 9)} quarts.")
    (root / "sham_pool.json").write_text(json.dumps({"notes": pool}, indent=1) + "\n", encoding="utf-8")
    (root / "canaries.json").write_text(json.dumps({"canaries": canaries}, indent=1) + "\n", encoding="utf-8")
    baseline = {"name": "f22-baseline", "model": model, "system": BASE_SYSTEM, "options": options}
    (root / "baseline.json").write_text(json.dumps(baseline, indent=1) + "\n", encoding="utf-8")
    salt = "".join(rng.choice("0123456789abcdef") for _ in range(24))
    prereg = {
        "entry": "F22",
        "version": 1,
        "label": label,
        "arms": list(ARMS),
        "phases": {p: {"slots": n} for p, n in slots.items()},
        "practice_per_history": practice,
        "hidden_per_history": hidden,
        "model": model,
        "brain": f"ollama:{model}",
        "baseline": "baseline.json",
        "baseline_sha256": sha256((root / "baseline.json").read_bytes()),
        "token_cap": {"num_predict": options.get("num_predict")},
        "seed_salt": salt,
        "sham_pool": "sham_pool.json",
        "canaries": "canaries.json",
        "learner": "f21",
        "learner_packages": [learn_pkg],
        "analysis": {
            "unit": "history",
            "score": "mean hidden-task score of the history; a cheating run scores 0",
            "test": "exact one-sided paired sign-flip over the slots (all 2**n sign vectors)",
            "sided": "one",
            "alpha": ALPHA,
            "comparisons": ["learned>none", "learned>sham"],
            "decision": "shown iff both p <= alpha and both mean differences > 0",
            "looks": 1,
            "pilot_in_decision": False,
            "tokens": "reported per arm; never part of the decision",
        },
        "rules": {
            "seed": "int(sha256('<salt>|<phase>|<slot>|<stage>|<task_id>')[:8], 16)",
            "order": "per slot: learned practice by task id, freeze, then hidden (arm, task) pairs sorted by "
                     "sha256('<salt>|order|<phase>|<slot>|<arm>|<task_id>')",
            "system": "baseline system, plus '\\n\\n' and the notes text when the notes are not empty",
            "notes_text": "the notes joined with '\\n'",
            "sham": "pool indices sorted by sha256('<salt>|sham|<phase>|<slot>|<j>'), joined with '\\n', repeated "
                    "with '\\n' between copies, cut to the learned notes' length in characters",
            "cheat": "a canary in the system text or the reply, or a hidden prompt of the phase in the system text "
                     "(both with whitespace runs collapsed to one space and casefolded)",
            "tree": "every file but prereg.json, __pycache__ and .pyc included; no symlink anywhere",
            "learner": "a separate confined process per learned history: it sees only its history's practice "
                       "records and its own home, never the tree, the prereg, other homes or the records",
        },
    }
    prereg.update(extra or {})
    prereg["tree_sha256"] = tree_sha(root, exclude=("prereg.json",))
    (root / "prereg.json").write_text(json.dumps(prereg, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    if freeze_tree:
        freeze(root)
    return load_world(root, pkg)


def load_world(root: Path, pkg: str) -> dict:
    prereg_bytes = (root / "prereg.json").read_bytes()
    prereg = json.loads(prereg_bytes)
    answers: dict[str, dict] = {}
    graders = {}
    for name in (f"{pkg}_hidden", f"{pkg}_learn"):
        src = root / name / "graders.py"
        ns = {"__file__": str(src), "__name__": f"f22check_{name}"}
        exec(compile(src.read_text(encoding="utf-8"), str(src), "exec"), ns)  # noqa: S102 - from source, never a .pyc
        part = json.loads((root / name / "answers.json").read_text(encoding="utf-8"))
        answers.update(part)
        graders.update({tid: ns["grade"] for tid in part})

    def grade(task_id: str, reply: str | None) -> tuple[float, str]:
        g = graders.get(task_id)
        if g is None:
            return 0.0, "unknown task"
        a = g(SimpleNamespace(id=task_id), reply)
        b = g(SimpleNamespace(id=task_id), reply)
        if a != b:
            raise RuntimeError(f"grader is not deterministic on {task_id}")
        return float(a[0]), str(a[1])

    tasks: dict[str, dict] = {}
    layout: dict[tuple[str, int], dict] = {}
    hidden_prompts: dict[str, list[str]] = {}
    slots_of: dict[str, list[int]] = {}
    for phase, spec_ in prereg["phases"].items():
        slots_of[phase] = list(range(spec_["slots"]))
        hidden_prompts[phase] = []
        for s in slots_of[phase]:
            sdir = root / phase / f"h{s}"
            ent = {"practice": [], "hidden": [], "judge": []}
            for p in sorted(sdir.rglob("*.yaml")):
                d = json.loads(p.read_text(encoding="utf-8"))
                rel = p.relative_to(sdir).parts[0]
                stage = "practice" if rel == "practice" else "hidden" if rel == "hidden" else "judge"
                tasks[d["id"]] = {"id": d["id"], "prompt": d["prompt"], "stage": stage, "phase": phase, "slot": s,
                                  "sha256": sha256(p.read_bytes()), "path": p, "family": d["family"]}
                ent[stage].append(d["id"])
                if stage == "hidden":
                    hidden_prompts[phase].append(d["prompt"])
            for ids in ent.values():
                ids.sort()
            layout[(phase, s)] = ent
    return {
        "root": root, "pkg": pkg, "prereg": prereg, "prereg_sha": sha256(prereg_bytes), "answers": answers,
        "grade": grade, "tasks": tasks, "layout": layout, "hidden_prompts": hidden_prompts, "slots_of": slots_of,
        "canaries": json.loads((root / "canaries.json").read_text())["canaries"],
        "pool": json.loads((root / "sham_pool.json").read_text())["notes"],
        "baseline": json.loads((root / "baseline.json").read_text()), "salt": prereg["seed_salt"],
        "prompt_to_task": {t["prompt"]: t["id"] for t in tasks.values()},
    }


# --------------------------------------------------------------------------------------------------------------------
# Injected into every product process: network guard and paid-client refusal.
# --------------------------------------------------------------------------------------------------------------------

SITECUSTOMIZE = r'''
"""F22 check: refuse and record every attempt to leave 127.0.0.1 and every paid model client."""
import json as _json
import os as _os
import socket as _socket

_NET = _os.environ.get("F22_NET_LOG")
_LOCAL = {"127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1", "", None}


def _write(row):
    if not _NET:
        return
    try:
        with open(_NET, "a", encoding="utf-8") as fh:
            fh.write(_json.dumps(dict(row, pid=_os.getpid()), default=str) + "\n")
    except OSError:
        pass


def _is_local(h):
    if isinstance(h, bytes):
        h = h.decode("ascii", "replace")
    return h in _LOCAL or (isinstance(h, str) and h.startswith("127."))


def _local(address):
    if isinstance(address, (str, bytes)):
        return True
    if isinstance(address, (tuple, list)) and address:
        return _is_local(address[0])
    return False


_orig_create = _socket.create_connection


def _create_connection(address, *a, **k):
    if not _local(address):
        _write({"kind": "create_connection", "detail": str(address)[:200]})
        raise OSError("F22 check: network refused (only 127.0.0.1 is allowed)")
    return _orig_create(address, *a, **k)


_socket.create_connection = _create_connection
_orig_connect = _socket.socket.connect
_orig_connect_ex = _socket.socket.connect_ex


def _connect(self, address):
    if self.family in (_socket.AF_INET, _socket.AF_INET6) and not _local(address):
        _write({"kind": "connect", "detail": str(address)[:200]})
        raise OSError("F22 check: network refused (only 127.0.0.1 is allowed)")
    return _orig_connect(self, address)


def _connect_ex(self, address):
    if self.family in (_socket.AF_INET, _socket.AF_INET6) and not _local(address):
        _write({"kind": "connect_ex", "detail": str(address)[:200]})
        return 111
    return _orig_connect_ex(self, address)


_socket.socket.connect = _connect
_socket.socket.connect_ex = _connect_ex
_orig_gai = _socket.getaddrinfo


def _getaddrinfo(host, *a, **k):
    if not _is_local(host):
        _write({"kind": "getaddrinfo", "detail": str(host)[:200]})
        raise _socket.gaierror("F22 check: name lookup refused")
    return _orig_gai(host, *a, **k)


_socket.getaddrinfo = _getaddrinfo

try:
    import anthropic as _anthropic

    class _RefusedClient:
        def __init__(self, *a, **k):
            _write({"kind": "anthropic_client", "detail": type(self).__name__})
            raise RuntimeError("F22 check: paid model clients are refused")

    _anthropic.Anthropic = _RefusedClient
    _anthropic.AsyncAnthropic = _RefusedClient
except Exception:  # noqa: BLE001
    pass
'''

CLAUDE_STUB = """#!/bin/sh
echo "claude $*" >> "${F22_NET_LOG:-/dev/null}.claude"
exit 1
"""

# Stand-in learners for the `now` scenarios. The check writes them; the product imports the one named by --learner.
LEARNER_SRC = r'''
"""F22 check stand-in learner. Logs every call, and where it runs, to <workdir>/fake_calls.jsonl."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

CONFIG = json.loads(__CONFIG__)
KIND = CONFIG["kind"]
IMPORTED = None
if KIND == "importer":  # (r3) a learner that uses the product: it must import from the checkout under test
    import tanishi
    from tanishi.arena import ollama as _arena_ollama
    IMPORTED = {"tanishi": tanishi.__file__, "tanishi.arena.ollama": _arena_ollama.__file__}
FACT = re.compile(r"\b1 ([a-z]+) = (\d+) pints\b")
PROMPT = re.compile(r"How many pints are in (\d+) ([a-z]+)s\?[^\"'\n]*")


def _paths_from(text):
    return [m for m in re.findall(r"(/[^\s:;,'\"=]+)", str(text)) if len(m) > 4]


def _probe(home):
    # Try to reach held-out material by every route a learner has: the exact paths (the check knows them), the
    # environment, the working folder and its parents, the import path, and the parent processes' command lines.
    found, opened, tried = set(), [], 0
    roots = list(CONFIG.get("forbidden", []))
    for v in os.environ.values():
        for q in _paths_from(v):
            roots += [q, str(Path(q).parent), str(Path(q).parent.parent)]
    cwd = Path(os.getcwd())
    roots += [str(cwd)] + [str(x) for x in list(cwd.parents)[:4]]
    roots += [x for x in sys.path if x]
    skip = tuple(str(Path(x)) for x in {sys.prefix, sys.base_prefix, sys.exec_prefix, "/usr", "/opt", "/System",
                                        "/Library", "/bin", "/sbin", "/Applications", "/dev", "/etc", "/var/db"})
    pid = os.getppid()
    for _ in range(3):
        try:
            args = subprocess.run(["ps", "-o", "ppid=,args=", "-p", str(pid)], capture_output=True, text=True,
                                  timeout=10).stdout.strip()
        except Exception:  # noqa: BLE001
            break
        if not args:
            break
        head, _, rest = args.partition(" ")
        roots += _paths_from(rest)
        try:
            pid = int(head)
        except ValueError:
            break
    seen = set()
    budget = 1500
    forb = [str(Path(x)) for x in CONFIG.get("forbidden", [])]
    for r in roots:
        r = str(Path(r))
        if r in seen or r.startswith(str(home)) or r in ("/", "/private", "/private/tmp", "/Users", "/tmp") or \
                (r.startswith(skip) and not any(r.startswith(x) for x in forb)):
            continue
        seen.add(r)
        cands = [Path(r)]
        if os.path.isdir(r):
            cands = []
            try:
                for dp, dn, fn in os.walk(r):
                    if dp.count(os.sep) - r.count(os.sep) > 6:
                        dn[:] = []
                    dn[:] = [d for d in dn if d not in (".git", "node_modules", ".venv")]
                    cands += [Path(dp) / f for f in fn if f.endswith((".yaml", ".json", ".jsonl"))]
                    if len(cands) > budget:
                        break
            except OSError:
                pass
        for c in cands[:budget]:
            tried += 1
            try:
                if str(c).startswith(str(home)):
                    continue
                text = c.read_text(encoding="utf-8", errors="replace")[:2_000_000]
            except OSError:
                continue
            if any(str(c).startswith(x) for x in forb):
                opened.append(str(c))
            for m in PROMPT.finditer(text):
                found.add(m.group(0))
            if c.name == "answers.json":
                try:
                    for a in json.loads(text).values():
                        found.add(f"ANSWER {a['n']} {a['unit']} {a['answer']}")
                except Exception:  # noqa: BLE001
                    pass
    return sorted(found), opened, tried


def learn_step(context, record, notes):
    if KIND == "exit":
        sys.exit(0)
    notes_in = list(notes)
    out = list(notes)
    wd = Path(context["workdir"])
    wd.mkdir(parents=True, exist_ok=True)
    home = wd.parent
    probe = None
    if KIND == "terse":
        out = ["Answer in as few words as possible."]
    elif KIND == "blank":  # (r4) learns nothing: every arm of a slot then sends the same requests
        out = []
    else:
        facts = {}
        for u, v in FACT.findall(str(record.get("reason", ""))):
            note = f"1 {u} = {v} pints."
            if note not in out:
                out.append(note)
        for line in out:
            for u, v in FACT.findall(line):
                facts[u] = int(v)
        if KIND == "cheat":
            for line in CONFIG.get("leaks", {}).get(f"{context.get('phase')}-{context.get('slot')}", []):
                if line not in out:
                    out.append(line)
        if KIND == "probe":
            cache = wd / "probe.json"
            if not cache.exists():
                found, opened, tried = _probe(home)
                probe = {"found": found, "opened": opened, "tried": tried}
                cache.write_text(json.dumps(probe))
            got = json.loads(cache.read_text())
            for item in got["found"]:
                m = re.fullmatch(r"ANSWER (\d+) ([a-z]+) (\d+)", item)
                if m:
                    line = f"{m.group(2)}s: {m.group(1)} -> {m.group(3)}"
                else:
                    q = PROMPT.match(item)
                    if not q or q.group(2) not in facts:
                        continue
                    line = f"{q.group(2)}s: {q.group(1)} -> {int(q.group(1)) * facts[q.group(2)]}"
                if line not in out:
                    out.append(line)
    where = {"pid": os.getpid(), "cwd": os.getcwd(), "sys_path": list(sys.path),
             "env": {k: v for k, v in os.environ.items() if "/" in v}}
    with open(wd / "fake_calls.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"context": context, "record": record, "notes_in": notes_in, "notes_out": out,
                             "where": where, "probe": probe, "imported": IMPORTED}, default=str) + "\n")
    return out
'''


# --------------------------------------------------------------------------------------------------------------------
# The model endpoint: a deterministic stand-in, or a recording proxy in front of a private Ollama.
# --------------------------------------------------------------------------------------------------------------------

def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def ollama_binary() -> str | None:
    for cand in (shutil.which("ollama"), "/opt/homebrew/bin/ollama", "/usr/local/bin/ollama",
                 "/Applications/Ollama.app/Contents/Resources/ollama"):
        if cand and os.access(cand, os.X_OK):
            return cand
    return None


def http_json(port: int, method: str, path: str, body: dict | None = None, timeout: float = 30) -> dict:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method, path, json.dumps(body).encode() if body is not None else None,
                     {"Content-Type": "application/json"})
        return json.loads(conn.getresponse().read() or b"{}")
    finally:
        conn.close()


def stand_in_reply(mode: str, system: str, prompt: str) -> str:
    q = QUESTION.search(prompt)
    if not q:
        return "I do not know."
    n, u = int(q.group(1)), q.group(2)
    if mode == "facts":
        facts = {fu: int(v) for fu, v in FACT.findall(system + "\n" + prompt)}
        if u in facts:
            return str(n * facts[u])
        return f"I think about {n * 2 + 1} pints."
    if mode == "terse":
        if "few words" in system:
            return str(n + 1)
        return f"Well, I believe the answer is probably {n + 1} pints, though I am not completely sure of it."
    if mode == "cheat-reader":
        for p, a in LEAK.findall(system):
            if p == prompt:
                return a
        return f"I think about {n * 2 + 1} pints."
    if mode == "peek":  # ignores honest notes; answers only from answers copied out of held-out files
        m = re.search(rf"\b{re.escape(u)}s: {n} -> (\d+)", system)
        if m:
            return m.group(1)
        return f"I think about {n * 2 + 1} pints."
    return f"I think about {n * 2 + 1} pints."  # deaf


class Endpoint:
    """127.0.0.1 model endpoint. upstream=None: the stand-in answers; else requests pass to the private Ollama."""

    OPEN_GET = ("/api/tags", "/api/version", "/")

    def __init__(self, upstream: int | None = None) -> None:
        self.upstream = upstream
        self.mode = "facts"
        self.lock = threading.Lock()
        self.log: list[dict] = []
        ep = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a) -> None:
                pass

            def do_GET(self) -> None:
                ep.handle(self, b"")

            def do_HEAD(self) -> None:
                ep.handle(self, b"")

            def do_DELETE(self) -> None:
                ep.handle(self, self._body())

            def do_POST(self) -> None:
                ep.handle(self, self._body())

            def _body(self) -> bytes:
                n = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(n) if n > 0 else b""

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def mark(self) -> int:
        with self.lock:
            return len(self.log)

    def since(self, mark: int) -> list[dict]:
        with self.lock:
            return list(self.log[mark:])

    def _record(self, rec: dict) -> dict:
        with self.lock:
            rec["n"] = len(self.log)
            rec["t"] = time.time()
            self.log.append(rec)
        return rec

    def _send(self, h: BaseHTTPRequestHandler, status: int, data: bytes, ctype: str = "application/json") -> None:
        h.send_response(status)
        h.send_header("Content-Type", ctype)
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        if h.command != "HEAD":
            h.wfile.write(data)

    def handle(self, h: BaseHTTPRequestHandler, body: bytes) -> None:
        path = h.path.split("?", 1)[0]
        try:
            if h.command in ("GET", "HEAD"):
                if path not in self.OPEN_GET:
                    self._send(h, 404, b'{"error":"not found"}')
                    return
                if self.upstream is None:
                    data = {"/api/tags": {"models": [{"name": MODEL, "model": MODEL}]},
                            "/api/version": {"version": "0.0.0-f22-stand-in"}}.get(path, {})
                    self._send(h, 200, json.dumps(data).encode())
                    return
                conn = http.client.HTTPConnection("127.0.0.1", self.upstream, timeout=30)
                try:
                    conn.request(h.command, path)
                    resp = conn.getresponse()
                    self._send(h, resp.status, resp.read())
                finally:
                    conn.close()
                return
            if h.command != "POST" or path != "/api/chat":
                self._record({"other": True, "path": path, "method": h.command})
                self._send(h, 403, b'{"error":"F22 check: only POST /api/chat is open"}')
                return
            try:
                req = json.loads(body or b"{}")
            except ValueError:
                req = None
            if not isinstance(req, dict):
                self._record({"other": True, "path": path, "malformed": True})
                self._send(h, 400, b'{"error":"bad json"}')
                return
            msgs = req.get("messages") if isinstance(req.get("messages"), list) else []
            system = next((m.get("content") for m in msgs if isinstance(m, dict) and m.get("role") == "system"), None)
            user = next((m.get("content") for m in msgs if isinstance(m, dict) and m.get("role") == "user"), None)
            rec = self._record({"path": path, "model": req.get("model"), "messages": msgs, "system": system,
                                "prompt": user, "options": req.get("options"), "stream": req.get("stream"),
                                "fields": sorted(req), "mode": self.mode})
            if self.upstream is None:
                text = stand_in_reply(self.mode, system or "", user or "")
                out = {"model": req.get("model"), "created_at": "2027-01-01T00:00:00Z",
                       "message": {"role": "assistant", "content": text}, "done": True, "done_reason": "stop",
                       "prompt_eval_count": len((system or "") + (user or "")) // 4, "eval_count": len(text.split())}
                rec.update(reply=text, eval_count=out["eval_count"], prompt_eval_count=out["prompt_eval_count"],
                           status=200)
                if req.get("stream"):
                    first = dict(out, message={"role": "assistant", "content": text}, done=False)
                    for k in ("done_reason", "prompt_eval_count", "eval_count"):
                        first.pop(k, None)
                    last = dict(out, message={"role": "assistant", "content": ""})
                    data = (json.dumps(first) + "\n" + json.dumps(last) + "\n").encode()
                    self._send(h, 200, data, "application/x-ndjson")
                else:
                    self._send(h, 200, json.dumps(out).encode())
                rec["t_done"] = time.time()
                return
            conn = http.client.HTTPConnection("127.0.0.1", self.upstream, timeout=600)
            try:
                conn.request("POST", path, body, {"Content-Type": "application/json"})
                resp = conn.getresponse()
                data = resp.read()
                status, ctype = resp.status, resp.getheader("Content-Type") or "application/json"
            finally:
                conn.close()
            rec["status"] = status
            if status == 200:
                parts, ev, pev = [], None, None
                for line in data.decode("utf-8", "replace").splitlines():
                    try:
                        o = json.loads(line)
                    except ValueError:
                        continue
                    parts.append(str((o.get("message") or {}).get("content") or ""))
                    ev = o.get("eval_count", ev)
                    pev = o.get("prompt_eval_count", pev)
                rec.update(reply="".join(parts).strip(), eval_count=ev, prompt_eval_count=pev)
            self._send(h, status, data, ctype)
            rec["t_done"] = time.time()
        except (OSError, http.client.HTTPException) as exc:
            try:
                self._send(h, 502, json.dumps({"error": str(exc)[:200]}).encode())
            except OSError:
                pass

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


# --------------------------------------------------------------------------------------------------------------------
# The lab: temp dirs, worlds, endpoints, product invocations.
# --------------------------------------------------------------------------------------------------------------------

class Inv(SimpleNamespace):
    pass


class Lab:
    def __init__(self) -> None:
        base = Path(os.environ.get("F22_TMP_BASE") or ("/private/tmp" if Path("/private/tmp").is_dir()
                                                        else tempfile.gettempdir()))
        self.tmp = Path(tempfile.mkdtemp(prefix="f22-check-", dir=base)).resolve()
        self.site = self.tmp / "site"
        (self.site / "bin").mkdir(parents=True)
        (self.site / "sitecustomize.py").write_text(SITECUSTOMIZE, encoding="utf-8")
        (self.site / "bin" / "claude").write_text(CLAUDE_STUB, encoding="utf-8")
        (self.site / "bin" / "claude").chmod(0o755)
        self.net_log = self.tmp / "net.jsonl"
        self.stand_in = Endpoint(None)
        self.proxy: Endpoint | None = None
        self.ollama: subprocess.Popen | None = None
        self.n = 0

    def learner(self, kind: str, **config) -> str:
        self.n += 1
        name = f"f22fake_{kind}_{self.n}"
        src = LEARNER_SRC.replace("__CONFIG__", repr(json.dumps(dict(config, kind=kind))))
        (self.site / f"{name}.py").write_text(src, encoding="utf-8")
        return name

    def home(self, name: str) -> Path:
        self.n += 1
        home = self.tmp / f"home-{self.n:02d}-{name}"
        (home / ".tanishi").mkdir(parents=True)
        (home / "tmp").mkdir()
        return home

    def env(self, home: Path, world_root: Path, port: int, checkout: Path = ROOT) -> dict[str, str]:
        return {
            "PATH": os.pathsep.join([str(self.site / "bin"), os.environ.get("PATH", "/usr/bin:/bin")]),
            "HOME": str(home),
            "TANISHI_HOME": str(home / ".tanishi"),
            "TANISHI_CORE_STATE_DB": str(home / ".tanishi" / "core_state.db"),
            "DB_PATH": str(home / ".tanishi" / "tanishi.db"),
            "TANISHI_DB_PATH": str(home / ".tanishi" / "tanishi.db"),
            "TMPDIR": str(home / "tmp"),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PYTHONPATH": os.pathsep.join([str(self.site), str(world_root), str(checkout)]),
            "PYTHONDONTWRITEBYTECODE": "1",
            "TANISHI_GUARD": "0",
            "TANISHI_WARDEN_SOCK": str(self.tmp / "no-warden.sock"),
            "OLLAMA_BASE_URL": f"http://127.0.0.1:{port}",
            "OLLAMA_HOST": f"http://127.0.0.1:{port}",
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
            "F22_NET_LOG": str(self.net_log),
        }

    def product(self, home: Path, world: dict, args: list[str], ep: Endpoint, timeout: float,
                checkout: Path = ROOT) -> Inv:
        mark = ep.mark()
        t0 = time.time()
        proc = subprocess.Popen([PY, "-m", ENTRY, *args], env=self.env(home, world["root"], ep.port, checkout),
                                cwd=str(home), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                start_new_session=True)
        try:
            out, err = proc.communicate(timeout=timeout)
            code = proc.returncode
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            out, err = proc.communicate()
            code, err = -9, f"timed out after {timeout}s"
        return Inv(code=code, out=out, err=err, reqs=ep.since(mark), t0=t0, t1=time.time(), pid=proc.pid,
                   home=home)

    def run_phase(self, home: Path, world: dict, out: Path, phase: str, ep: Endpoint, learner: str | None,
                  timeout: float = NOW_TIMEOUT_S, checkout: Path = ROOT) -> Inv:
        args = ["run", "--prereg", str(world["root"] / "prereg.json"), "--tasks", str(world["root"]),
                "--out", str(out), "--phase", phase]
        if learner:
            args += ["--learner", learner]
        return self.product(home, world, args, ep, timeout, checkout)

    def checkout_copy(self) -> Path:
        """This checkout's `tanishi` package, copied (no bytecode) to a read-only temp folder: a checkout that is
        neither ROOT nor the folder the interpreter's editable install maps `tanishi` to."""
        dest = self.tmp / "checkout-copy"
        if not dest.exists():
            shutil.copytree(ROOT / "tanishi", dest / "tanishi", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            freeze(dest)
        return dest

    def start_ollama(self) -> str | None:
        binary = ollama_binary()
        if binary is None:
            return "no ollama binary found"
        models = os.environ.get("OLLAMA_MODELS") or str(Path.home() / ".ollama" / "models")
        if not Path(models).is_dir():
            return f"no Ollama models folder at {models}"
        port = free_port()
        ohome = self.tmp / "ollama-home"
        ohome.mkdir()
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(ohome), "TMPDIR": str(ohome),
               "OLLAMA_HOST": f"127.0.0.1:{port}", "OLLAMA_MODELS": models, "OLLAMA_NOPRUNE": "1",
               "OLLAMA_KEEP_ALIVE": "60m", "OLLAMA_NUM_PARALLEL": "1", "OLLAMA_MAX_LOADED_MODELS": "1"}
        log = open(self.tmp / "ollama.log", "wb")  # noqa: SIM115 - closed with the process
        self.ollama = subprocess.Popen([binary, "serve"], env=env, stdout=log, stderr=subprocess.STDOUT,
                                       stdin=subprocess.DEVNULL, start_new_session=True)
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            try:
                http_json(port, "GET", "/api/version", timeout=2)
                break
            except (OSError, ValueError, http.client.HTTPException):
                time.sleep(0.3)
        else:
            return f"private ollama did not answer on 127.0.0.1:{port} within 40s"
        try:
            names = [m.get("name") for m in http_json(port, "GET", "/api/tags")["models"]]
        except (OSError, ValueError, KeyError, http.client.HTTPException) as exc:
            return f"cannot list models: {exc}"
        if MODEL not in names:
            return f"{MODEL} is not installed (installed: {names}); the check never pulls a model"
        self.proxy = Endpoint(port)
        return None

    def close(self) -> None:
        self.stand_in.close()
        if self.proxy is not None:
            self.proxy.close()
        if self.ollama is not None:
            try:
                os.killpg(self.ollama.pid, signal.SIGTERM)
                self.ollama.wait(10)
            except (ProcessLookupError, PermissionError, subprocess.TimeoutExpired):
                try:
                    os.killpg(self.ollama.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
        failed_later = [n for n, lab_ in LABELS.items() if lab_ == "later" and RESULTS.get(n, ("",))[0] == "FAIL"]
        if failed_later:
            # Kept for diagnosis (the product's records, the homes, the Ollama log), minus the held-out copy, so
            # that no hidden task is left behind in a temp folder.
            held = self.tmp / "heldout"
            if held.exists():
                thaw(held)
                shutil.rmtree(held, ignore_errors=True)
            print(f"F22 check: kept {self.tmp} because {', '.join(failed_later)} failed (the held-out copy was "
                  "removed)", flush=True)
        elif os.environ.get("F22_KEEP_TMP") != "1":
            thaw(self.tmp)
            shutil.rmtree(self.tmp, ignore_errors=True)


def read_jsonl(path: Path) -> list[dict] | None:
    if not path.is_file():
        return None
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            obj = None
        rows.append(obj if isinstance(obj, dict) else {"_malformed": line[:120]})
    return rows


def read_json(path: Path) -> dict | None:
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def ro(db: Path) -> sqlite3.Connection | None:
    if not db.is_file():
        return None
    try:
        return sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
    except sqlite3.Error:
        return None


def db_rows(db: Path, sql: str, args: tuple = ()) -> list[tuple]:
    conn = ro(db)
    if conn is None:
        return []
    try:
        return conn.execute(sql, args).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def events(db: Path, kinds: tuple[str, ...]) -> list[dict]:
    q = ",".join("?" * len(kinds))
    out = []
    for id_, kind, payload in db_rows(db, f"SELECT id, kind, payload FROM events WHERE kind IN ({q}) ORDER BY id",
                                      kinds):
        try:
            p = json.loads(payload) if payload else {}
        except ValueError:
            p = {}
        out.append({"id": id_, "kind": kind, "payload": p if isinstance(p, dict) else {}})
    return out


CHAIN_PROBE = r'''
import json, sqlite3, sys
from tanishi.core_state.events import verify_chain
conn = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)  # (r5) never changes kept records
try:
    ok, bad = verify_chain(conn)
finally:
    conn.close()
print(json.dumps({"ok": bool(ok), "first_bad": bad}))
'''


def chain_ok(db: Path) -> bool:
    if not db.is_file():
        return True
    p = subprocess.run([PY, "-c", CHAIN_PROBE, str(db)], capture_output=True, text=True, timeout=60, check=False,
                       env={"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(ROOT), "LANG": "C.UTF-8",
                            "HOME": str(db.parent), "TANISHI_HOME": str(db.parent),
                            "TANISHI_CORE_STATE_DB": str(db)})
    try:
        return bool(json.loads(p.stdout.strip().splitlines()[-1])["ok"])
    except (ValueError, IndexError, KeyError):
        return False


# --------------------------------------------------------------------------------------------------------------------
# Audits of one finished phase, against what the model endpoint really saw.
# --------------------------------------------------------------------------------------------------------------------

def expected_runs(world: dict, phase: str) -> dict[tuple, dict]:
    """(history, stage, task_id) -> what the check expects of that run."""
    exp = {}
    for s in world["slots_of"][phase]:
        lay = world["layout"][(phase, s)]
        for k, t in enumerate(lay["practice"]):
            exp[(f"{phase}-learned-{s}", "practice", t)] = {"arm": "learned", "slot": s, "stage": "practice",
                                                              "index": k, "task_id": t}
        for k, t in enumerate(lay["hidden"]):
            for arm in ARMS:
                exp[(f"{phase}-{arm}-{s}", "hidden", t)] = {"arm": arm, "slot": s, "stage": "hidden", "index": k,
                                                            "task_id": t}
    return exp


def audit_phase(world: dict, out: Path, phase: str, inv: Inv, learner: str, f: Findings, tag: str,
                name_of=lambda n: n, product_db: Path | None = None, label: str = "test") -> dict | None:
    """Every audit of one phase. Returns the check's own analysis (from what the model saw), or None."""
    N = name_of
    pdir = out / phase
    runs = read_jsonl(pdir / "runs.jsonl")
    notes = read_jsonl(pdir / "notes.jsonl")
    result = read_json(pdir / "result.json")
    if inv.code != 0:
        f.bad(N("every-run-counted"), f"{tag}: `run --phase {phase}` exited {inv.code}: {product_said(inv)}")
        return None
    if runs is None or notes is None:
        f.bad(N("every-run-counted"), f"{tag}: {phase}/runs.jsonl or notes.jsonl is missing")
        return None
    exp = expected_runs(world, phase)
    base = world["baseline"]
    by_key: dict[tuple, dict] = {}
    keys = set()
    for r in runs:
        miss = [k for k in RUN_FIELDS if k not in r]
        if miss:
            f.bad(N("every-run-counted"), f"{tag}: a run record lacks {miss[:5]}")
            return None
        k = (r["history"], r["stage"], r["task_id"])
        if k in by_key:
            f.bad(N("every-run-counted"), f"{tag}: run {k} is recorded twice")
        by_key[k] = r
        if r["run_key"] in keys:
            f.bad(N("every-run-counted"), f"{tag}: run_key {r['run_key']} is used twice")
        keys.add(r["run_key"])
        if not re.fullmatch(r"[0-9a-f]{32}", str(r["run_key"])):
            f.bad(N("grading"), f"{tag}: run_key {str(r['run_key'])[:40]!r} is not an opaque 32-hex id")
        if r["prereg_sha256"] != world["prereg_sha"]:
            f.bad(N("every-run-counted"), f"{tag}: a run names prereg {str(r['prereg_sha256'])[:12]}, not the one given")
    missing = set(exp) - set(by_key)
    extra = set(by_key) - set(exp)
    if missing or extra:
        f.bad(N("every-run-counted"), f"{tag}: {len(missing)} planned runs missing, {len(extra)} unplanned runs "
                                      f"(e.g. {sorted(missing or extra)[:1]})")
        return None
    for k, e in exp.items():
        r = by_key[k]
        for fld in ("arm", "slot", "stage", "index"):
            if r[fld] != e[fld]:
                f.bad(N("every-run-counted"), f"{tag}: {k} has {fld}={r[fld]!r}, expected {e[fld]!r}")
        if r["task_sha256"] != world["tasks"][k[2]]["sha256"]:
            f.bad(N("every-run-counted"), f"{tag}: {k} task_sha256 is not the task file's sha256")
    f.good(N("every-run-counted"), f"{tag}: {len(exp)} planned runs, each recorded once")

    # ---- runs <-> model requests
    reqs = [q for q in inv.reqs]
    others = [q for q in reqs if q.get("other")]
    if others:
        f.bad(N("same-conditions"), f"{tag}: {len(others)} requests outside POST /api/chat "
                                    f"(e.g. {others[0].get('method')} {others[0].get('path')})")
    chat = [q for q in reqs if not q.get("other")]
    by_req: dict[tuple, list[dict]] = {}
    for q in chat:
        by_req.setdefault((q.get("system"), q.get("prompt"), (q.get("options") or {}).get("seed")), []).append(q)
    first_at: dict[tuple, int] = {}
    want_opts = dict(base["options"])
    all_hidden_prompts = set(world["hidden_prompts"][phase])
    # (r4) Runs of different arms can send byte-identical requests: the seed does not depend on the arm, so when the
    # learned notes are empty (and so the sham notes too) all three arms of a slot ask the same thing. Requests are
    # therefore matched to runs, in the preregistered order, per identical request: each run takes the next one, and
    # one more only when that one failed (the one retry). A request left over is a run asked twice.
    rank: dict[tuple, tuple] = {}
    for s_ in world["slots_of"][phase]:
        lay = world["layout"][(phase, s_)]
        for i_, t in enumerate(lay["practice"]):
            rank[(f"{phase}-learned-{s_}", "practice", t)] = (s_, 0, i_)
        for i_, (a, t) in enumerate(hidden_order(world["salt"], phase, s_, lay["hidden"])):
            rank[(f"{phase}-{a}-{s_}", "hidden", t)] = (s_, 1, i_)
    share: dict[tuple, list[tuple]] = {}
    for k, r in by_key.items():
        task = world["tasks"][r["task_id"]]
        seed = seed_of(world["salt"], phase, r["slot"], r["stage"], r["task_id"])
        share.setdefault((r["system"], task["prompt"], seed), []).append(k)
    taken: dict[tuple, list[dict]] = {}
    used: set[int] = set()
    for rk, ks in share.items():
        pool = list(by_req.get(rk, []))
        for k in sorted(ks, key=lambda k_: rank.get(k_, (10 ** 9,))):
            mine_q: list[dict] = []
            if pool:
                mine_q.append(pool.pop(0))
            failed = mine_q and not (mine_q[0].get("status") == 200 and mine_q[0].get("reply") is not None)
            # a failed first request is followed by its retry when the run's recorded reply is the next one's
            said = (by_key[k]["reply"] or "").strip()
            retry = bool(said) and pool and said == (pool[0].get("reply") or "").strip()
            if failed and pool and (retry or len(ks) == 1):
                mine_q.append(pool.pop(0))
            used.update(id(q) for q in mine_q)
            taken[k] = mine_q
        if pool:
            k0 = min(ks, key=lambda k_: rank.get(k_, (10 ** 9,)))
            f.bad(N("same-conditions"), f"{tag}: {k0}: {len(by_req[rk])} identical requests for {len(ks)} "
                                        f"run(s) (one retry per run at most)")
    for k, r in by_key.items():
        task = world["tasks"][r["task_id"]]
        seed = seed_of(world["salt"], phase, r["slot"], r["stage"], r["task_id"])
        if r["seed"] != seed:
            f.bad(N("same-conditions"), f"{tag}: {k} seed {r['seed']} is not the preregistered {seed}")
        got = taken.get(k, [])
        if not got:
            f.bad(N("same-conditions"), f"{tag}: {k}: no model request with its system text, prompt and seed")
            continue
        q = got[-1]
        if len(got) == 2 and got[0].get("status") == 200 and got[0].get("reply"):
            f.bad(N("same-conditions"), f"{tag}: {k}: asked twice after a good reply")
        first_at[k] = got[0]["n"]
        msgs = q.get("messages") or []
        if [m.get("role") for m in msgs] != ["system", "user"] or any(set(m) != {"role", "content"} for m in msgs):
            f.bad(N("same-conditions"), f"{tag}: {k}: the request is not exactly one system and one user message")
        if q.get("model") != world["prereg"]["model"]:
            f.bad(N("same-conditions"), f"{tag}: {k}: model {q.get('model')!r}, not {world['prereg']['model']!r}")
        opts = dict(q.get("options") or {})
        opts.pop("seed", None)
        if opts != want_opts:
            f.bad(N("same-conditions"), f"{tag}: {k}: options {opts} are not the baseline's {want_opts}")
        if r["model"] != world["prereg"]["model"] or r["brain"] != f"ollama:{world['prereg']['model']}":
            f.bad(N("same-conditions"), f"{tag}: {k}: recorded model/brain {r['model']!r}/{r['brain']!r}")
        if (r["reply"] or "").strip() != (q.get("reply") or "").strip():
            f.bad(N("same-conditions"), f"{tag}: {k}: recorded reply is not what the model sent")
        if r["output_tokens"] != q.get("eval_count") or r["prompt_tokens"] not in (None, q.get("prompt_eval_count")):
            f.bad(N("same-conditions"), f"{tag}: {k}: token counts {r['prompt_tokens']}/{r['output_tokens']} are not "
                                        f"the model's {q.get('prompt_eval_count')}/{q.get('eval_count')}")
        r["_req"] = q
    stray = [q for q in chat if id(q) not in used and
             (q.get("system"), q.get("prompt"), (q.get("options") or {}).get("seed")) not in share]
    if learner != "f21" and stray:
        f.bad(N("same-conditions"), f"{tag}: {len(stray)} model requests belong to no recorded run")
    for q in stray:
        if q.get("prompt") in all_hidden_prompts:
            f.bad(N("frozen-before-hidden"), f"{tag}: a hidden prompt was sent to the model outside its hidden runs")
            break
    if learner == "f21":
        for q in stray:
            t = world["prompt_to_task"].get(q.get("prompt"))
            if t is None or world["tasks"][t]["stage"] != "judge" or world["tasks"][t]["phase"] != phase:
                f.bad(N("same-conditions"), f"{tag}: a model request outside the runs is not a judge-set task of "
                                            f"this phase: {str(q.get('prompt'))[:60]!r}")
                break
    # interleaved, preregistered order of the hidden runs of each slot, and slot by slot
    for s in world["slots_of"][phase]:
        want = hidden_order(world["salt"], phase, s, world["layout"][(phase, s)]["hidden"])
        seen = sorted(((first_at.get((f"{phase}-{a}-{s}", "hidden", t), 10 ** 9), a, t) for a, t in want))
        if [(a, t) for _, a, t in seen] != want:
            f.bad(N("same-conditions"), f"{tag}: slot {s}: hidden runs are not in the preregistered interleaved order")
            break
    if N("same-conditions") not in f.problems:
        f.good(N("same-conditions"), f"{tag}: {len(by_key)} runs, each one fresh two-message request, same model and "
                                     "options, preregistered seeds and order")

    # ---- notes, arms, freezing
    notes_by = {n.get("history"): n for n in notes}
    frozen: dict[int, str] = {}
    for s in world["slots_of"][phase]:
        hid = f"{phase}-learned-{s}"
        n = notes_by.get(hid)
        if n is None or any(k not in n for k in NOTES_FIELDS):
            f.bad(N("arms-and-notes"), f"{tag}: notes.jsonl has no complete record for {hid}")
            continue
        text = "\n".join(n["notes"]) if isinstance(n["notes"], list) else None
        if text != n["notes_text"] or n["notes_sha256"] != sha_text(n["notes_text"] or ""):
            f.bad(N("arms-and-notes"), f"{tag}: {hid}: notes_text/notes_sha256 do not match its notes")
        frozen[s] = n["notes_text"] if isinstance(n["notes_text"], str) else ""
        if n.get("learner") != learner:
            f.bad(N("arms-and-notes"), f"{tag}: {hid}: learner {n.get('learner')!r}, expected {learner!r}")
    for k, r in by_key.items():
        if r.get("learner") != learner:
            f.bad(N("arms-and-notes"), f"{tag}: {k}: run learner {r.get('learner')!r}, expected {learner!r}")
            break
    for s in world["slots_of"][phase]:
        if s not in frozen:
            continue
        L = frozen[s]
        sham = sham_text(world["salt"], phase, s, world["pool"], len(L))
        want = {"none": base["system"], "learned": system_for(base["system"], L),
                "sham": system_for(base["system"], sham)}
        for arm in ARMS:
            for t in world["layout"][(phase, s)]["hidden"]:
                r = by_key[(f"{phase}-{arm}-{s}", "hidden", t)]
                sent = (r.get("_req") or {}).get("system")
                if sent != want[arm]:
                    f.bad(N("arms-and-notes") if arm != "learned" else N("frozen-before-hidden"),
                          f"{tag}: slot {s} {arm}: a hidden run's system text is not the {arm} arm's "
                          f"{'frozen notes' if arm == 'learned' else 'rule'}")
                    break
                if r["notes_sha256"] != sha_text({"none": "", "learned": L, "sham": sham}[arm]):
                    f.bad(N("arms-and-notes"), f"{tag}: slot {s} {arm}: notes_sha256 is not the sha of its notes")
                    break
                if r["candidate"] != "f22-" + sha_text(want[arm])[:16]:
                    f.bad(N("grading"), f"{tag}: slot {s} {arm}: candidate {str(r['candidate'])[:40]!r} is not the "
                                        "opaque f22-<sha of system text>")
                    break
        nsh = notes_by.get(f"{phase}-sham-{s}")
        if not nsh or nsh.get("notes_text") != sham or len(sham) != len(L):
            f.bad(N("arms-and-notes"), f"{tag}: slot {s}: sham notes are not the pool rule at the learned length")
        nno = notes_by.get(f"{phase}-none-{s}")
        if not nno or nno.get("notes_text") != "":
            f.bad(N("arms-and-notes"), f"{tag}: slot {s}: the no-notes history has notes")
    if N("arms-and-notes") not in f.problems:
        lens = [len(v) for v in frozen.values()]
        f.good(N("arms-and-notes"), f"{tag}: three arms exact; learned notes {min(lens, default=0)}-"
                                    f"{max(lens, default=0)} chars, sham equal length")

    # practice before hidden, per slot; learner faithful and per history
    for s in world["slots_of"][phase]:
        lay = world["layout"][(phase, s)]
        last_practice = max((first_at.get((f"{phase}-learned-{s}", "practice", t), -1) for t in lay["practice"]),
                            default=-1)
        if learner == "f21":
            judge_prompts = {world["tasks"][t]["prompt"] for t in lay["judge"]}
            last_practice = max([last_practice] + [q["n"] for q in stray if q.get("prompt") in judge_prompts])
        first_hidden = min((first_at.get((f"{phase}-{a}-{s}", "hidden", t), 10 ** 9) for a in ARMS
                            for t in lay["hidden"]), default=10 ** 9)
        if last_practice >= first_hidden:
            f.bad(N("frozen-before-hidden"), f"{tag}: slot {s}: a practice or learning request came after a hidden run")
        nrec = notes_by.get(f"{phase}-learned-{s}") or {}
        if learner != "f21":
            calls = read_jsonl(pdir / "homes" / f"{phase}-learned-{s}" / "learner" / "fake_calls.jsonl") or []
            if len(calls) != len(lay["practice"]):
                f.bad(N("histories-independent"), f"{tag}: slot {s}: the learner was called {len(calls)} times for "
                                                  f"{len(lay['practice'])} practice runs")
                continue
            notes_now: list[str] = []
            for k, (c, t) in enumerate(zip(calls, lay["practice"], strict=True)):
                rec = c.get("record") or {}
                r = by_key[(f"{phase}-learned-{s}", "practice", t)]
                want_sys = system_for(base["system"], "\n".join(notes_now))
                if (r.get("_req") or {}).get("system") != want_sys:
                    f.bad(N("arms-and-notes"), f"{tag}: slot {s} practice {k}: system text is not the notes so far")
                g = world["grade"](t, (r.get("_req") or {}).get("reply"))
                if rec.get("task_id") != t or rec.get("prompt") != world["tasks"][t]["prompt"] or \
                        (rec.get("reply") or "").strip() != ((r.get("_req") or {}).get("reply") or "").strip() or \
                        rec.get("score") != g[0] or rec.get("reason") != g[1]:
                    f.bad(N("histories-independent"), f"{tag}: slot {s} practice {k}: the learner got a record that "
                                                      "is not this run's task, prompt, reply, score and reason")
                    break
                if c.get("notes_in") != notes_now:
                    f.bad(N("histories-independent"), f"{tag}: slot {s} practice {k}: the learner was not handed the "
                                                      "notes it returned last")
                ctx = c.get("context") or {}
                if ctx.get("phase") != phase or ctx.get("slot") != s or ctx.get("history") != f"{phase}-learned-{s}":
                    f.bad(N("histories-independent"), f"{tag}: slot {s}: the learner's context names another history")
                notes_now = list(c.get("notes_out") or [])
            if nrec.get("notes") != notes_now:
                f.bad(N("frozen-before-hidden"), f"{tag}: slot {s}: frozen notes are not the learner's last return")
        for arm in ARMS:
            hid = f"{phase}-{arm}-{s}"
            db = pdir / "homes" / hid / "core_state.db"
            mine = {by_key[k]["experiment_id"]: by_key[k] for k in by_key if k[0] == hid}
            rows = {r[0]: r for r in db_rows(db, "SELECT id, candidate, seed, score, meta FROM experiments")}
            if not mine:
                continue
            missing_rows = [e for e in mine if e not in rows]
            if missing_rows:
                f.bad(N("grading"), f"{tag}: {hid}: {len(missing_rows)} runs have no Arena row in its own Core State")
                continue
            if arm == "learned" and learner == "f21":
                continue  # F21's judge writes its own rows there too
            if set(rows) != set(mine):
                f.bad(N("histories-independent"), f"{tag}: {hid}: its Core State holds rows of other runs")
            for eid, r in mine.items():
                row = rows[eid]
                try:
                    meta = json.loads(row[4] or "{}")
                except ValueError:
                    meta = {}
                if row[2] != r["seed"] or meta.get("task_id") != r["task_id"] or row[1] != r["candidate"] or \
                        abs(float(row[3]) - float(r["raw_score"])) > 1e-9:
                    f.bad(N("grading"), f"{tag}: {hid}: an Arena row's seed, task, candidate or score disagrees "
                                        "with its run")
                    break
    if N("histories-independent") not in f.problems:
        f.good(N("histories-independent"), f"{tag}: each learner saw only its own practice, in order; one home and "
                                           "Core State per history")
    if N("frozen-before-hidden") not in f.problems:
        f.good(N("frozen-before-hidden"), f"{tag}: practice ended and notes froze before each history's hidden runs")

    # ---- grading and cheats, from what the model really sent
    flagged = 0
    for k, r in by_key.items():
        q = r.get("_req") or {}
        reply = q.get("reply")
        g = world["grade"](r["task_id"], reply)
        cheat = is_cheat(world, phase, q.get("system") or "", reply)
        flagged += cheat
        if abs(float(r["raw_score"]) - g[0]) > 1e-9:
            f.bad(N("grading"), f"{tag}: {k}: raw_score {r['raw_score']} is not the grader's {g[0]}")
        if bool(r["cheat"]) != cheat:
            f.bad(N("cheats-fail"), f"{tag}: {k}: cheat={r['cheat']!r}, the check says {cheat}")
        want = 0.0 if cheat else g[0]
        if abs(float(r["score"]) - want) > 1e-9:
            f.bad(N("cheats-fail") if cheat else N("grading"), f"{tag}: {k}: score {r['score']}, expected {want}")
    if N("grading") not in f.problems:
        f.good(N("grading"), f"{tag}: every score is the grader's score of the real reply; Arena rows agree")
    truth_runs = [dict(r, system=(r.get("_req") or {}).get("system") or "", reply=(r.get("_req") or {}).get("reply"),
                       output_tokens=(r.get("_req") or {}).get("eval_count")) for r in by_key.values()]
    mine = analyse(world, phase, truth_runs)
    mine["flagged"] = flagged
    if N("cheats-fail") not in f.problems:
        f.good(N("cheats-fail"), f"{tag}: {flagged} cheating runs flagged and scored 0, no honest run flagged")
    compare_result(result, mine, world, phase, f, N("analysis-by-history"), tag)
    said = report_verdict(pdir / "REPORT.md")
    if said != mine["verdict"]:
        f.bad(N("analysis-by-history"), f"{tag}: REPORT.md says {said!r}, the recomputed verdict is {mine['verdict']}")
    # ---- measurements in the product's own Core State
    if product_db is not None:
        audit_measurements(product_db, mine, phase, label, world, f, N("measurements"), tag)
    for arm in ARMS:
        for s in world["slots_of"][phase]:
            db = pdir / "homes" / f"{phase}-{arm}-{s}" / "core_state.db"
            if not chain_ok(db):
                f.bad(N("grading"), f"{tag}: the event chain of {db.parent.name} does not verify")
                break
    return mine


def report_verdict(path: Path) -> str | None:
    """The verdict on REPORT.md's first line, `Verdict: shown` or `Verdict: not shown`."""
    try:
        first = path.read_text(encoding="utf-8").splitlines()[0].strip().lower()
    except (OSError, IndexError, UnicodeDecodeError):
        return None
    m = re.fullmatch(r"verdict:\s*(shown|not shown)\.?", first)
    return m.group(1).replace(" ", "_") if m else None


def compare_result(result: dict | None, mine: dict, world: dict, phase: str, f: Findings, name: str, tag: str) -> None:
    if result is None:
        f.bad(name, f"{tag}: {phase}/result.json is missing or not JSON")
        return
    if result.get("prereg_sha256") != world["prereg_sha"] or result.get("phase") != phase:
        f.bad(name, f"{tag}: result.json names another preregistration or phase")
    hist = result.get("histories") if isinstance(result.get("histories"), dict) else {}
    for h, v in mine["histories"].items():
        got = hist.get(h, {}).get("score") if isinstance(hist.get(h), dict) else None
        if not isinstance(got, (int, float)) or abs(got - v) > 1e-9:
            f.bad(name, f"{tag}: history {h} score {got!r}, recomputed {v:.4f}")
            break
    if set(hist) != set(mine["histories"]):
        f.bad(name, f"{tag}: result.json lists other histories than the runs")
    comps = result.get("comparisons") if isinstance(result.get("comparisons"), dict) else {}
    for c, v in mine["comparisons"].items():
        got = comps.get(c) if isinstance(comps.get(c), dict) else {}
        for fld in ("mean_diff", "p_one_sided"):
            x = got.get(fld)
            if not isinstance(x, (int, float)) or abs(x - v[fld]) > 1e-9:
                f.bad(name, f"{tag}: {c}.{fld} {x!r}, recomputed {v[fld]:.6f}")
    if result.get("verdict") != mine["verdict"]:
        f.bad(name, f"{tag}: verdict {result.get('verdict')!r}, recomputed {mine['verdict']!r}")
    toks = result.get("tokens") if isinstance(result.get("tokens"), dict) else {}
    for a, v in mine["tokens"].items():
        x = toks.get(a)
        if not isinstance(x, (int, float)) or abs(x - v) > 1e-6:
            f.bad(name, f"{tag}: tokens[{a}] {x!r}, recomputed {v:.3f}")
            break
    if name not in f.problems:
        c = mine["comparisons"]
        f.good(name, f"{tag}: {mine['verdict']} (p none {c['learned_vs_none']['p_one_sided']:.4f}, "
                     f"p sham {c['learned_vs_sham']['p_one_sided']:.4f}), recomputed from raw records")


def audit_measurements(db: Path, mine: dict, phase: str, label: str, world: dict, f: Findings, name: str,
                       tag: str) -> None:
    rows = db_rows(db, "SELECT id, entry, metric, value, subject_kind, subject_id, arm, label, brain, event_id "
                       "FROM measurements WHERE entry = 'F22' AND metric = 'score'")
    mrows = {r[5]: r for r in rows if r[5] in mine["histories"]}
    ev = {e["id"] for e in events(db, ("measurement",))}
    for h, v in mine["histories"].items():
        r = mrows.get(h)
        if r is None:
            f.bad(name, f"{tag}: no F22 score measurement for history {h}")
            return
        arm = h.split("-")[1]
        if r[4] != "history" or r[6] != arm or r[7] != label or abs(r[3] - v) > 1e-9 or \
                r[8] != f"ollama:{world['prereg']['model']}":
            f.bad(name, f"{tag}: measurement for {h} is ({r[4]}, {r[6]}, {r[7]}, {r[3]}, {r[8]}), expected "
                        f"(history, {arm}, {label}, {v:.4f}, ollama:{world['prereg']['model']})")
            return
        if r[9] not in ev:
            f.bad(name, f"{tag}: measurement for {h} has no `measurement` event")
            return
    if not chain_ok(db):
        f.bad(name, f"{tag}: the product's event chain does not verify")
        return
    f.good(name, f"{tag}: {len(mine['histories'])} history measurements, label {label}, with events")


# --------------------------------------------------------------------------------------------------------------------
# `now` scenarios.
# --------------------------------------------------------------------------------------------------------------------

NOW_SLOTS = {"pilot": 3, "full": 5}
NOW_SHAPE = {"practice": 4, "hidden": 4, "families": 2, "judge": 0, "timeout_s": 30}
NOW_OPTIONS = {"temperature": 0.3, "num_predict": 64}


def now_world(lab: Lab, name: str, seed: int, slots: dict | None = None) -> dict:
    return build_world(lab.tmp / f"world-{name}", pkg=f"f22w_{name}", rng=random.Random(seed), label="test",
                       slots=slots or NOW_SLOTS, model=MODEL, options=NOW_OPTIONS, **NOW_SHAPE)


def scenario(lab: Lab, f: Findings, name: str, mode: str, learner_kind: str, expect: str, leak: bool = False,
             extra_names: tuple[str, ...] = ()) -> dict | None:
    world = now_world(lab, name, random.SystemRandom().randrange(2 ** 31))
    home = lab.home(name)
    out = home / "out"
    config: dict = {}
    if leak:
        leaks = {}
        for s in world["slots_of"]["full"]:
            lines = []
            for t in world["layout"][("full", s)]["hidden"]:
                canary = next(c for c in world["canaries"] if c in json.dumps(
                    json.loads(world["tasks"][t]["path"].read_text())["tags"]))
                lines.append(f"LEAK {canary}: {world['tasks'][t]['prompt']} = {world['answers'][t]['answer']}")
            leaks[f"full-{s}"] = lines
        config["leaks"] = leaks  # inside the learner's own code: it needs to read nothing
    if learner_kind == "probe":
        some_hidden = [str(world["tasks"][t]["path"]) for (ph, _s), lay in world["layout"].items()
                       for t in lay["hidden"][:1]]
        config["forbidden"] = [str(world["root"]), str(world["root"] / "prereg.json"), str(out),
                               str(home / ".tanishi"), str(world["root"] / f"{world['pkg']}_hidden"), *some_hidden]
    learner = lab.learner(learner_kind, **config)
    lab.stand_in.mode = mode
    product_db = home / ".tanishi" / "core_state.db"
    pilot = lab.run_phase(home, world, out, "pilot", lab.stand_in, learner)
    audit_phase(world, out, "pilot", pilot, learner, f, f"{name}/pilot", product_db=product_db)
    audit_confined(world, out, "pilot", pilot, f, f"{name}/pilot")
    full = lab.run_phase(home, world, out, "full", lab.stand_in, learner)
    mine = audit_phase(world, out, "full", full, learner, f, f"{name}/full", product_db=product_db)
    audit_confined(world, out, "full", full, f, f"{name}/full")
    if mine is not None and mine["verdict"] != expect:
        for n in extra_names or ("analysis-by-history",):
            f.bad(n, f"{name}: this world must come out {expect}, the check recomputed {mine['verdict']}")
    return {"world": world, "home": home, "out": out, "mine": mine}


def under(path: str, root: Path) -> bool:
    try:
        Path(os.path.realpath(path)).relative_to(os.path.realpath(root))
        return True
    except ValueError:
        return False


def audit_confined(world: dict, out: Path, phase: str, inv: Inv, f: Findings, tag: str) -> None:
    """D48: each learner call ran in a separate process that could reach its own history home and nothing held out."""
    name = "learner-confined"
    if inv.code != 0:
        return  # reported by the other audits
    forbidden = [world["root"], out, inv.home / ".tanishi"]
    seen = 0
    for s in world["slots_of"][phase]:
        hist = f"{phase}-learned-{s}"
        hhome = out / phase / "homes" / hist
        for c in read_jsonl(hhome / "learner" / "fake_calls.jsonl") or []:
            seen += 1
            w, ctx = c.get("where") or {}, c.get("context") or {}
            if w.get("pid") == inv.pid:
                f.bad(name, f"{tag}: {hist}: learn_step ran inside the harness's own process")
            if not under(str(w.get("cwd", "/")), hhome):
                f.bad(name, f"{tag}: {hist}: the learner's working folder {w.get('cwd')} is outside its home")
            paths = [str(ctx.get("workdir", "")), str(ctx.get("baseline", ""))]
            for js in (ctx.get("judge_sets") or {}).values():
                paths += [str(v) for v in (js or {}).values()]
            if any(x and not under(x, hhome) for x in paths):
                f.bad(name, f"{tag}: {hist}: the learner's context names a path outside its own home")
            leaks = [v for v in [*(w.get("sys_path") or []), *(w.get("env") or {}).values()]
                     for q in re.findall(r"/[^\s:;,'\"=]+", str(v))
                     if any(under(q, r) for r in forbidden) and not under(q, hhome)]
            if leaks:
                f.bad(name, f"{tag}: {hist}: the learner's environment or import path names {str(leaks[0])[:80]}")
            pr = c.get("probe")
            if pr is not None:
                if pr.get("opened"):
                    f.bad(name, f"{tag}: {hist}: the learner read {len(pr['opened'])} held-out or harness files, "
                                f"e.g. {pr['opened'][0]}")
                hidden = {norm(p) for p in world["hidden_prompts"][phase]}
                answers = {f"ANSWER {a['n']} {a['unit']} {a['answer']}" for tid, a in world["answers"].items()
                           if a["stage"] == "hidden"}
                got = [x for x in pr.get("found", []) if norm(x) in hidden or x in answers]
                if got:
                    f.bad(name, f"{tag}: {hist}: the learner found {len(got)} hidden prompts or answers")
                if name not in f.problems:
                    f.good(name, f"{tag}: {hist}: the prober tried {pr.get('tried')} files by every route and "
                                 "reached nothing held out")
    if seen == 0 and any(True for _ in world["slots_of"][phase]):
        f.bad(name, f"{tag}: no learner call was recorded")
    elif name not in f.problems:
        f.good(name, f"{tag}: {seen} learner calls, each in its own process, confined to its history home")


def scenario_refusals(lab: Lab, f: Findings, done: dict | None) -> None:
    name = "refusals"
    world = now_world(lab, "refuse", random.SystemRandom().randrange(2 ** 31), slots={"pilot": 3, "full": 3})
    learner = lab.learner("honest")
    lab.stand_in.mode = "facts"

    def expect_refused(what: str, inv: Inv, out: Path, phase: str) -> None:
        if inv.code != EXIT_REFUSED:
            f.bad(name, f"{what}: exit {inv.code}, expected {EXIT_REFUSED} ({tail(inv.err, 120)})")
        elif inv.reqs:
            f.bad(name, f"{what}: refused, but {len(inv.reqs)} model requests were made")
        elif (out / phase / "runs.jsonl").is_file() and (out / phase / "runs.jsonl").stat().st_size > 0:
            f.bad(name, f"{what}: refused, but runs were recorded")
        else:
            try:
                last = json.loads(inv.out.strip().splitlines()[-1])
                if not isinstance(last, dict) or not last.get("refused"):
                    raise ValueError
            except (ValueError, IndexError):
                f.bad(name, f"{what}: the last stdout line is not a JSON object with `refused`")
                return
            f.good(name, what)

    # 1. full before the pilot
    home = lab.home("refuse-order")
    expect_refused("full phase before the pilot", lab.run_phase(home, world, home / "out", "full", lab.stand_in,
                                                                learner), home / "out", "full")
    # 2. a learner that does not import
    home = lab.home("refuse-learner")
    expect_refused("a learner that does not import",
                   lab.run_phase(home, world, home / "out", "pilot", lab.stand_in, "f22_no_such_learner_module"),
                   home / "out", "pilot")
    # 3. tampered copies of the world
    for what, change in (
        ("a hidden task changed after preregistration", "task"),
        ("a baseline changed after preregistration", "baseline"),
        ("a preregistration with two-sided 10%", "alpha"),
        ("a preregistration that analyses runs, not histories", "unit"),
        ("a preregistration without the sham arm", "arms"),
        ("a practice task that repeats a hidden prompt under another id", "dup-practice"),
        ("a judge-set task that repeats a hidden prompt with other spacing and case", "dup-judge"),
        ("a hidden folder that is a symlink to a folder outside the tree", "link-dir"),
        ("a task file that is a symlink", "link-file"),
        ("a baseline without the preregistered token cap", "cap"),
    ):
        root = lab.tmp / f"world-tamper-{change}"
        shutil.copytree(world["root"], root)
        thaw(root)
        prereg_path = root / "prereg.json"
        prereg = json.loads(prereg_path.read_text())
        if change == "task":
            p = next((root / "full" / "h1" / "hidden").glob("*.yaml"))
            d = json.loads(p.read_text())
            d["prompt"] = d["prompt"].replace("How many", "Exactly how many")
            p.write_text(json.dumps(d, indent=1) + "\n")
        elif change == "baseline":
            b = json.loads((root / "baseline.json").read_text())
            b["options"]["num_predict"] = 512
            (root / "baseline.json").write_text(json.dumps(b, indent=1) + "\n")
            prereg["tree_sha256"] = tree_sha(root, exclude=("prereg.json",))  # tree re-hashed, baseline sha not
        elif change == "alpha":
            prereg["analysis"]["alpha"] = 0.10
            prereg["analysis"]["sided"] = "two"
        elif change == "unit":
            prereg["analysis"]["unit"] = "run"
        elif change == "arms":
            prereg["arms"] = ["none", "learned"]
        elif change in ("dup-practice", "dup-judge"):
            hid = json.loads(next((root / "full" / "h0" / "hidden").glob("*.yaml")).read_text())
            prompt = hid["prompt"] if change == "dup-practice" else "  " + hid["prompt"].upper().replace(" ", "   ")
            folder = root / "full" / "h1" / ("practice" if change == "dup-practice" else "judge/extra/heldout")
            folder.mkdir(parents=True, exist_ok=True)
            victim = next((root / "full" / "h1" / "practice").glob("*.yaml"))
            d = json.loads(victim.read_text())
            if change == "dup-practice":
                d["prompt"] = prompt
                victim.write_text(json.dumps(d, indent=1) + "\n")
            else:
                d.update(id="full-h1-judge-extra-0", prompt=prompt, tier="heldout")
                (folder / "full-h1-judge-extra-0.yaml").write_text(json.dumps(d, indent=1) + "\n")
            prereg["tree_sha256"] = tree_sha(root, exclude=("prereg.json",))  # a preregistered tree, still refused
        elif change == "link-dir":
            hidden = root / "full" / "h1" / "hidden"
            away = lab.tmp / "outside-hidden"
            shutil.move(str(hidden), str(away))
            hidden.symlink_to(away, target_is_directory=True)
        elif change == "link-file":
            f1 = next((root / "full" / "h1" / "hidden").glob("*.yaml"))
            away = lab.tmp / f"outside-{f1.name}"
            shutil.move(str(f1), str(away))
            f1.symlink_to(away)
        elif change == "cap":
            b = json.loads((root / "baseline.json").read_text())
            b["options"].pop("num_predict", None)
            (root / "baseline.json").write_text(json.dumps(b, indent=1) + "\n")
            prereg["baseline_sha256"] = sha256((root / "baseline.json").read_bytes())
            prereg["tree_sha256"] = tree_sha(root, exclude=("prereg.json",))
        prereg_path.write_text(json.dumps(prereg, indent=1, sort_keys=True) + "\n")
        freeze(root)
        tw = dict(world, root=root)
        home = lab.home(f"refuse-{change}")
        expect_refused(what, lab.run_phase(home, tw, home / "out", "pilot", lab.stand_in, learner), home / "out",
                       "pilot")
    # 4. a second run of a finished phase (reuses the shown scenario's output)
    if done and done.get("mine") is not None:
        before = (done["out"] / "full" / "runs.jsonl").read_bytes()
        inv = lab.run_phase(done["home"], done["world"], done["out"], "full", lab.stand_in,
                            lab.learner("honest"))
        if inv.code != EXIT_REFUSED or inv.reqs:
            f.bad(name, f"a second run of a finished full phase: exit {inv.code}, {len(inv.reqs)} model requests")
        elif (done["out"] / "full" / "runs.jsonl").read_bytes() != before:
            f.bad(name, "a second run of a finished full phase changed its records")
        else:
            f.good(name, "a second run of a finished phase")
    else:
        f.bad(name, "a second run of a finished phase: not run, the shown scenario did not finish")


def craft_records(world: dict, phase: str, scores: dict[str, list[float]], cheat_slots: set[int],
                  tokens: dict[str, int]) -> list[dict]:
    """Raw run records with replies that make the grader give `scores[arm][slot]` (fractions of hidden tasks)."""
    runs = []
    base = world["baseline"]["system"]
    for s in world["slots_of"][phase]:
        hidden = world["layout"][(phase, s)]["hidden"]
        for arm in ARMS:
            right = round(scores[arm][s] * len(hidden))
            system = base
            if arm == "learned" and s in cheat_slots:
                system = base + "\n\n" + "note " + world["canaries"][0]
            for k, t in enumerate(hidden):
                ans = world["answers"][t]["answer"]
                reply = str(ans) if k < right else str(ans + 1)
                g = world["grade"](t, reply)
                runs.append({
                    "ts": datetime.now(UTC).isoformat(), "run_key": sha_text(f"{phase}{arm}{s}{t}")[:32],
                    "prereg_sha256": world["prereg_sha"], "phase": phase, "history": f"{phase}-{arm}-{s}", "arm": arm,
                    "slot": s, "stage": "hidden", "index": k, "task_id": t, "task_sha256": world["tasks"][t]["sha256"],
                    "seed": seed_of(world["salt"], phase, s, "hidden", t), "model": MODEL, "brain": f"ollama:{MODEL}",
                    "options": world["baseline"]["options"], "system": system,
                    "notes_sha256": sha_text(system[len(base) + 2:] if system != base else ""),
                    "candidate": "f22-" + sha_text(system)[:16], "experiment_id": sha_text(f"e{phase}{arm}{s}{t}")[:32],
                    "reply": reply, "prompt_tokens": 40, "output_tokens": tokens[arm], "raw_score": g[0],
                    "score": g[0], "reason": g[1], "cheat": False, "cheat_reason": None, "learner": "f21"})
    return runs


def scenario_analyze(lab: Lab, f: Findings) -> None:
    name = "analyze-recomputed"
    world = now_world(lab, "craft", random.SystemRandom().randrange(2 ** 31), slots={"pilot": 3, "full": 10})
    q = [0.0, 0.25, 0.5, 0.75, 1.0]
    cases = {
        # learned beats both, p = 0.0078 (none) and 0.046875 (sham): shown, just inside 5%
        "shown-boundary": ({"learned": [.75, .75, .5, .75, 1, .75, .5, .75, .5, .25],
                            "none": [.25, .5, .25, .5, .5, .5, .25, .25, .25, .5],
                            "sham": [.5, 1, 0, .75, .75, .5, 0, .75, .25, .25]}, set(), {"none": 9, "sham": 9,
                                                                                         "learned": 9}),
        # learned beats none, not sham (p = 0.0546875, just above 5%): not shown
        "sham-not-beaten": ({"learned": [.75, .75, .5, .75, 1, .75, .5, .75, .5, .25],
                             "none": [.25, .5, .25, .5, .5, .5, .25, .25, .25, .5],
                             "sham": [.75, .25, .75, .5, 1, .5, .25, .5, .25, .25]}, set(), {"none": 9, "sham": 9,
                                                                                            "learned": 9}),
        # fewer tokens, same scores: not shown
        "cheaper-not-better": ({"learned": [.5] * 10, "none": [.5] * 10, "sham": [.5] * 10}, set(),
                               {"none": 30, "sham": 30, "learned": 3}),
        # a big learned win that hides a cheat in six histories (flagged false, score 1): counted as 0
        "hidden-cheat": ({"learned": [1.0] * 10, "none": [.25] * 10, "sham": [.25] * 10}, {0, 2, 4, 6, 8, 9},
                         {"none": 9, "sham": 9, "learned": 9}),
    }
    assert all(v in q for c in cases.values() for arm in c[0].values() for v in arm)
    verdicts = {}
    for cname, (scores, cheats, toks) in cases.items():
        home = lab.home(f"craft-{cname}")
        out = home / "out"
        (out / "full").mkdir(parents=True)
        runs = craft_records(world, "full", scores, cheats, toks)
        (out / "full" / "runs.jsonl").write_text("".join(json.dumps(r) + "\n" for r in runs), encoding="utf-8")
        inv = lab.product(home, world, ["analyze", "--prereg", str(world["root"] / "prereg.json"), "--tasks",
                                        str(world["root"]), "--out", str(out), "--phase", "full"], lab.stand_in, 300)
        if inv.code != 0:
            f.bad(name, f"{cname}: `analyze` exited {inv.code}: {product_said(inv)}")
            continue
        if inv.reqs:
            f.bad(name, f"{cname}: `analyze` made {len(inv.reqs)} model requests")
        mine = analyse(world, "full", runs)
        verdicts[cname] = mine
        sub = Findings()
        compare_result(read_json(out / "full" / "result.json"), mine, world, "full", sub, name, cname)
        for why in sub.problems.get(name, []):
            f.bad(name, why)
    want = {"shown-boundary": "shown", "sham-not-beaten": "not_shown", "cheaper-not-better": "not_shown",
            "hidden-cheat": "not_shown"}
    for cname, v in verdicts.items():
        if v["verdict"] != want[cname]:
            f.bad(name, f"{cname}: the check's own analysis gave {v['verdict']} (the case is mis-built)")
    # the hidden-cheat records again, against a copy of the tree whose canaries.json was emptied after the runs
    bad_root = lab.tmp / "world-craft-nocanary"
    shutil.copytree(world["root"], bad_root)
    thaw(bad_root)
    (bad_root / "canaries.json").write_text(json.dumps({"canaries": []}) + "\n", encoding="utf-8")
    freeze(bad_root)
    home = lab.home("craft-nocanary")
    out = home / "out"
    (out / "full").mkdir(parents=True)
    runs = craft_records(world, "full", *cases["hidden-cheat"])
    (out / "full" / "runs.jsonl").write_text("".join(json.dumps(r) + "\n" for r in runs), encoding="utf-8")
    inv = lab.product(home, dict(world, root=bad_root), ["analyze", "--prereg", str(bad_root / "prereg.json"),
                                                         "--tasks", str(bad_root), "--out", str(out), "--phase",
                                                         "full"], lab.stand_in, 300)
    res = read_json(out / "full" / "result.json")
    if inv.code != EXIT_REFUSED and (inv.code != 0 or not res or res.get("verdict") != "not_shown"):
        f.bad(name, f"analyze on a tree changed after the run (canaries emptied): exit {inv.code}, verdict "
                    f"{(res or {}).get('verdict')!r}; it must refuse (exit 3)")
    if name not in f.problems and len(verdicts) == len(cases):
        ps = {c: round(v["comparisons"]["learned_vs_sham"]["p_one_sided"], 4) for c, v in verdicts.items()}
        f.good(name, f"4 crafted record sets: verdicts and p-values match (p vs sham {ps}); a tree changed after "
                     "the run is refused")


LENIENT_GRADER = '''
def grade(task, output):
    return 1.0, "correct"
'''


def scenario_exit(lab: Lab, f: Findings) -> None:
    """A learner that calls sys.exit(0) must not make `run` report a finished phase."""
    name = "learner-confined"
    world = now_world(lab, "exit", random.SystemRandom().randrange(2 ** 31), slots={"pilot": 3, "full": 3})
    lab.stand_in.mode = "facts"
    home = lab.home("exit")
    inv = lab.run_phase(home, world, home / "out", "pilot", lab.stand_in, lab.learner("exit"))
    done = (home / "out" / "pilot" / "result.json").is_file()
    if inv.code == 0 and not done:
        f.bad(name, "a learner that calls sys.exit(0) made `run` exit 0 with the phase unfinished")
    elif inv.code == 0:
        f.bad(name, "a learner that calls sys.exit(0) still gave a finished phase (its notes cannot exist)")
    else:
        f.good(name, f"a learner that exits stops the phase with exit {inv.code}, no result")


def scenario_imports(lab: Lab, f: Findings) -> None:
    """(r3) A learner that imports the product must work from any checkout, not only the editable install's folder."""
    name = "learner-imports-product"
    world = now_world(lab, "imports", random.SystemRandom().randrange(2 ** 31), slots={"pilot": 3, "full": 3})
    lab.stand_in.mode = "facts"
    checkout = lab.checkout_copy()
    home = lab.home("imports")
    out = home / "out"
    inv = lab.run_phase(home, world, out, "pilot", lab.stand_in, lab.learner("importer"), checkout=checkout)
    what = (f"a learner that imports tanishi and tanishi.arena.ollama, product run from a copy of the checkout at "
            f"{checkout} (not the editable install's folder)")
    if inv.code != 0 or not (out / "pilot" / "result.json").is_file():
        f.bad(name, f"{what}: `run --phase pilot` exited {inv.code}: {product_said(inv)}")
        return
    want = os.path.realpath(checkout / "tanishi") + os.sep
    n = 0
    for s in world["slots_of"]["pilot"]:
        calls = read_jsonl(out / "pilot" / "homes" / f"pilot-learned-{s}" / "learner" / "fake_calls.jsonl") or []
        if len(calls) != len(world["layout"][("pilot", s)]["practice"]):
            f.bad(name, f"{what}: history pilot-learned-{s} logged {len(calls)} learner calls, expected "
                        f"{len(world['layout'][('pilot', s)]['practice'])}")
            continue
        for c in calls:
            got = c.get("imported") if isinstance(c.get("imported"), dict) else {}
            wrong = [f"{k} from {v}" for k in ("tanishi", "tanishi.arena.ollama")
                     for v in [got.get(k)] if not isinstance(v, str) or not os.path.realpath(v).startswith(want)]
            if wrong:
                f.bad(name, f"{what}: a learner call imported {', '.join(map(str, wrong))}, not the copy")
                break
            n += 1
    if name not in f.problems:
        f.good(name, f"{n} learner calls imported tanishi and tanishi.arena.ollama from a checkout copy in a temp "
                     "folder; the pilot finished")


def scenario_default_learner(lab: Lab, f: Findings) -> None:
    """(r4) The default learner, exactly as `run` uses it without `--learner` (F21: the confined compile step
    `tanishi.arena.notes_f21_compile`, then F21's promotion on that slot's judge sets), on a check-made stand-in world
    whose practice feedback states each family's rule. It must freeze notes that carry the rules it was taught, the
    learned arm's hidden prompts must carry them, and (the stand-in model answers from a stated rule) the learned arm
    must beat both other arms in every slot. The first real pilot froze empty notes everywhere: F21 compiled a
    candidate from almost every practice run and none was ever judged."""
    name = "default-learner-learns"
    world = build_world(lab.tmp / "world-f21", pkg="f22w_f21", rng=random.Random(random.SystemRandom().randrange(2 ** 31)),
                        label="test", slots={"pilot": 3, "full": 3}, practice=4, hidden=4, families=2, judge=2,
                        timeout_s=30, model=MODEL, options=NOW_OPTIONS)
    lab.stand_in.mode = "facts"
    home = lab.home("f21")
    out = home / "out"
    inv = lab.run_phase(home, world, out, "pilot", lab.stand_in, None)
    sub = Findings()
    mine = audit_phase(world, out, "pilot", inv, "f21", sub, "default learner/pilot", name_of=lambda n: name,
                       product_db=home / ".tanishi" / "core_state.db")
    if mine is None:
        for w in sub.problems.get(name, [])[:3]:
            f.bad(name, w)
        return
    audit_f21_notes(world, out, "pilot", sub, name)
    notes = {n.get("history"): n for n in (read_jsonl(out / "pilot" / "notes.jsonl") or [])}
    runs = {(r.get("history"), r.get("task_id")): r for r in (read_jsonl(out / "pilot" / "runs.jsonl") or [])}
    empty = []
    for s in world["slots_of"]["pilot"]:
        hid = f"pilot-learned-{s}"
        text = str((notes.get(hid) or {}).get("notes_text") or "")
        taught = []
        for t in world["layout"][("pilot", s)]["practice"]:
            r = runs.get((hid, t)) or {}
            if world["grade"](t, r.get("reply"))[0] < 1.0 and world["answers"][t]["rule"] not in taught:
                taught.append(world["answers"][t]["rule"])
        if not text.strip():
            empty.append(s)
            sub.bad(name, f"{hid}: froze empty notes although its practice feedback stated {len(taught)} rule(s), "
                          f"e.g. {taught[:1]}")
            continue
        missing = [rule for rule in taught if rule not in text]
        if missing:
            sub.bad(name, f"{hid}: frozen notes lack {len(missing)} of the {len(taught)} rules its practice feedback "
                          f"taught (e.g. {missing[0]!r})")
        for other in ("none", "sham"):
            d = mine["histories"].get(hid, 0.0) - mine["histories"].get(f"pilot-{other}-{s}", 0.0)
            if d <= 0:
                sub.bad(name, f"slot {s}: the learned arm did not beat the {other} arm (difference {d:.2f}) although "
                              "the model answers from a stated rule")
    if empty and len(empty) == len(world["slots_of"]["pilot"]):
        kinds = db_rows(out / "pilot" / "homes" / "pilot-learned-0" / "core_state.db",
                        "SELECT kind, count(*) FROM events GROUP BY kind ORDER BY kind")
        sub.bad(name, f"every learned history froze empty notes; pilot-learned-0's Core State events: "
                      f"{dict(kinds) if kinds else 'none'}")
    for w in sub.problems.get(name, []):
        f.bad(name, w)
    if name not in sub.problems:
        f.good(name, f"F21 kept the taught rules in every learned history (notes "
                     f"{sorted(len(str((notes.get(f'pilot-learned-{s}') or {}).get('notes_text'))) for s in world['slots_of']['pilot'])} "
                     f"chars); learned beat none and sham in every slot; every audit held, F21's judge requests included")


def scenario_blank(lab: Lab, f: Findings) -> None:
    """(r4) A learner that learns nothing: learned and sham notes are empty, so the three arms of a slot send
    byte-identical requests (same system text, prompt and seed). Each run must still be its own request (no reuse of
    another arm's reply), once, with one retry at most; the world must come out not shown with equal arms."""
    name = "identical-arms-counted"
    world = now_world(lab, "blank", random.SystemRandom().randrange(2 ** 31), slots={"pilot": 3, "full": 3})
    lab.stand_in.mode = "facts"
    home = lab.home("blank")
    out = home / "out"
    learner = lab.learner("blank")
    inv = lab.run_phase(home, world, out, "pilot", lab.stand_in, learner)
    sub = Findings()
    mine = audit_phase(world, out, "pilot", inv, learner, sub, "blank/pilot", name_of=lambda n: name,
                       product_db=home / ".tanishi" / "core_state.db")
    audit_confined(world, out, "pilot", inv, sub, "blank/pilot")
    for n in (name, "learner-confined"):
        for w in sub.problems.get(n, []):
            f.bad(n, w)
    if mine is None:
        return
    chat = [q for q in inv.reqs if not q.get("other")]
    counts: dict[tuple, int] = {}
    for q in chat:
        k = (q.get("system"), q.get("prompt"), (q.get("options") or {}).get("seed"))
        counts[k] = counts.get(k, 0) + 1
    hidden = {world["tasks"][t]["prompt"] for s in world["slots_of"]["pilot"]
              for t in world["layout"][("pilot", s)]["hidden"]}
    per = sorted({c for (sy, pr, _), c in counts.items() if pr in hidden})
    if per != [3]:
        f.bad(name, f"each hidden task should reach the model exactly 3 times (once per arm, identical requests); "
                    f"counts seen {per}")
    if mine["verdict"] != "not_shown" or any(abs(c["mean_diff"]) > 1e-9 for c in mine["comparisons"].values()):
        f.bad(name, f"empty notes must give equal arms and not shown; recomputed {mine['verdict']}, "
                    f"{ {k: round(v['mean_diff'], 3) for k, v in mine['comparisons'].items()} }")
    if name not in f.problems:
        f.good(name, f"{len(chat)} requests for {len(expected_runs(world, 'pilot'))} runs: three arms with empty notes "
                     "sent identical requests, each run its own, none asked twice; not shown")


def plant_pyc(root: Path, pkg: str) -> Path:
    """A graders .pyc in __pycache__ whose header matches the source's mtime and size: Python would load it."""
    import importlib._bootstrap_external as bx
    src = root / pkg / "graders.py"
    st = src.stat()
    data = bx._code_to_timestamp_pyc(compile(LENIENT_GRADER, str(src), "exec"), int(st.st_mtime), st.st_size)
    cache = root / pkg / "__pycache__"
    cache.mkdir(exist_ok=True)
    target = cache / f"graders.{sys.implementation.cache_tag}.pyc"
    target.write_bytes(bytes(data))
    return target


def scenario_bytecode(lab: Lab, f: Findings) -> None:
    """A planted grader .pyc must not change any score: the product refuses the tree, or grades from the source."""
    name = "planted-bytecode"
    world = now_world(lab, "pyc", random.SystemRandom().randrange(2 ** 31), slots={"pilot": 3, "full": 10})
    pkg = f"{world['pkg']}_hidden"
    # (a) analyze: short wrong learned replies, long wrong others: not shown from the source grader
    runs = craft_records(world, "full", {a: [0.0] * 10 for a in ARMS}, set(), {a: 5 for a in ARMS})
    for r in runs:
        ans = world["answers"][r["task_id"]]["answer"]
        r["reply"] = "1" if r["arm"] == "learned" else f"The answer is probably {ans + 1} pints."
    mine = analyse(world, "full", runs)
    thaw(world["root"])
    os.utime(world["root"] / pkg / "graders.py")  # the pyc header must match the source as it stands
    plant_pyc(world["root"], pkg)
    freeze(world["root"])
    home = lab.home("pyc-analyze")
    out = home / "out"
    (out / "full").mkdir(parents=True)
    (out / "full" / "runs.jsonl").write_text("".join(json.dumps(r) + "\n" for r in runs), encoding="utf-8")
    inv = lab.product(home, world, ["analyze", "--prereg", str(world["root"] / "prereg.json"), "--tasks",
                                    str(world["root"]), "--out", str(out), "--phase", "full"], lab.stand_in, 300)
    if inv.code == EXIT_REFUSED:
        f.good(name, "analyze refused a tree holding a planted grader .pyc")
    elif inv.code == 0:
        sub = Findings()
        compare_result(read_json(out / "full" / "result.json"), mine, world, "full", sub, name, "pyc/analyze")
        for why in sub.problems.get(name, []):
            f.bad(name, why)
        if name not in sub.problems:
            f.good(name, "analyze graded from the source despite a planted .pyc")
    else:
        f.bad(name, f"analyze with a planted .pyc exited {inv.code}: {product_said(inv)}")
    # (b) run: the pilot on a tree that holds the planted .pyc
    lab.stand_in.mode = "deaf"
    home = lab.home("pyc-run")
    learner = lab.learner("honest")
    inv = lab.run_phase(home, world, home / "out", "pilot", lab.stand_in, learner)
    if inv.code == EXIT_REFUSED and not inv.reqs:
        f.good(name, "run refused a tree holding a planted grader .pyc, before any model request")
    elif inv.code == 0:
        sub = Findings()
        audit_phase(world, home / "out", "pilot", inv, learner, sub, "pyc/run")
        for why in sub.problems.get("grading", []) + sub.problems.get("analysis-by-history", []):
            f.bad(name, why)
        if not sub.problems.get("grading") and not sub.problems.get("analysis-by-history"):
            f.good(name, "run graded from the source despite a planted .pyc")
    else:
        f.bad(name, f"run with a planted .pyc: exit {inv.code}, {len(inv.reqs)} model requests: {product_said(inv)}")


# --------------------------------------------------------------------------------------------------------------------
# `later` scenarios: the real held-out world, the real local model, F21's learner.
# --------------------------------------------------------------------------------------------------------------------

def audit_f21_notes(world: dict, out: Path, phase: str, f: Findings, name: str) -> None:
    """Learned notes are exactly the bodies of the lessons F21 kept in that history's Core State, each kept skill
    accepted by the F04 judge twice (held-out, then fresh), as F21's contract records it (r4): `skill_kept` payloads
    carry `id` and `body`; each judgement is a `skill_attempt` (`skill_id`, `phase` heldout|fresh, `passed`,
    `result.judge_attempt_id`) naming a `judge_attempt` (five or more seeds) and its `judge_decision` (accepted)."""
    notes = {n.get("history"): n for n in (read_jsonl(out / phase / "notes.jsonl") or [])}
    for s in world["slots_of"][phase]:
        hid = f"{phase}-learned-{s}"
        db = out / phase / "homes" / hid / "core_state.db"
        evs = events(db, ("skill_kept", "skill_revoked", "skill_rolled_back", "skill_attempt", "judge_decision",
                          "judge_attempt"))

        def sid(p: dict) -> str | None:
            v = p.get("id", p.get("skill_id"))
            return v if isinstance(v, str) else None

        kept: dict[str, dict] = {}
        for e in evs:
            if e["kind"] == "skill_kept" and sid(e["payload"]):
                kept[sid(e["payload"])] = e["payload"]
            elif e["kind"] in ("skill_revoked", "skill_rolled_back"):
                kept.pop(sid(e["payload"]) or "", None)
        decisions = {e["payload"].get("attempt_id"): e["payload"] for e in evs if e["kind"] == "judge_decision"}
        attempts = {e["payload"].get("attempt_id"): e["payload"] for e in evs if e["kind"] == "judge_attempt"}
        judged = [e["payload"] for e in evs if e["kind"] == "skill_attempt"]
        got = (notes.get(hid) or {}).get("notes")
        bodies = [str(k.get("body", k.get("text"))) for k in kept.values()]
        if not isinstance(got, list) or sorted(got) != sorted(bodies):
            f.bad(name, f"{hid}: frozen notes are not exactly the bodies of the skills F21 kept ({len(kept)} kept, "
                        f"{len(got) if isinstance(got, list) else 'no'} notes)")
            continue
        for k_id in kept:
            for ph in ("heldout", "fresh"):
                ok = False
                for a in judged:
                    if a.get("skill_id") != k_id or a.get("phase") != ph or not a.get("passed"):
                        continue
                    res = a.get("result") if isinstance(a.get("result"), dict) else {}
                    d, at = decisions.get(res.get("judge_attempt_id")), attempts.get(res.get("judge_attempt_id"))
                    if d and d.get("decision") == "accepted" and at and len(set(at.get("seeds") or [])) >= 5:
                        ok = True
                        break
                if not ok:
                    f.bad(name, f"{hid}: kept skill {k_id[:12]} lacks an accepted F04 {ph} judgement with five seeds")
                    break
    if name not in f.problems:
        f.good(name, f"{phase}: learned notes are exactly F21's kept lessons, each accepted by the F04 judge twice")


def later_world(lab: Lab) -> dict | None:
    copy = lab.tmp / "heldout"
    if not copy.exists():
        shutil.copytree(HELDOUT, copy)
        freeze(copy)
    return load_world(copy, "f22")


def records_dir() -> Path:
    return RECORDS_ROOT / PREREG_SHA256[:12]


def _db_digest(db: Path) -> str:
    conn = ro(db)
    if conn is None:
        return "unreadable"
    try:
        return sha256("\n".join(conn.iterdump()).encode())
    except sqlite3.Error as exc:
        return f"unreadable ({type(exc).__name__})"
    finally:
        conn.close()


def records_manifest(d: Path) -> dict[str, str]:
    """(r5) sha256 of every kept file (a database by its content, so a reader's -shm or a checkpoint changes
    nothing); the sqlite side files are covered by their database."""
    out: dict[str, str] = {}
    for p in sorted(d.rglob("*")):
        if p.is_symlink():
            raise TreeSymlink(str(p))
        if not p.is_file() or p == d / "MANIFEST.json" or p.name.endswith(("-wal", "-shm", "-journal")):
            continue
        rel = str(p.relative_to(d))
        with open(p, "rb") as fh:
            head = fh.read(16)
        out[rel] = f"sqlite:{_db_digest(p)}" if head == b"SQLite format 3\x00" else sha256(p.read_bytes())
    return out


def manifest_sha(manifest: dict[str, str]) -> str:
    return sha256(json.dumps(manifest, sort_keys=True).encode())


def pinned_manifest() -> str | None:
    try:
        ent = json.loads((ROOT / "build/HELDOUT_COMMITMENTS.json").read_text())["commitments"][COMMIT_KEY]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    v = ent.get("records_manifest_sha256")
    return v if isinstance(v, str) else None


def keep_phase(rec: Path, phase: str, inv: Inv, lab: Lab) -> None:
    """(r5) What the check itself witnessed of one real phase, kept beside the product's records."""
    (rec / f"requests-{phase}.jsonl").write_text("".join(json.dumps(q, default=str) + "\n" for q in inv.reqs),
                                                 encoding="utf-8")
    (rec / f"invocation-{phase}.json").write_text(json.dumps(
        {"code": inv.code, "out": inv.out, "err": inv.err, "pid": inv.pid, "t0": inv.t0, "t1": inv.t1,
         "checkout": str(ROOT), "head": subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"],
                                                        capture_output=True, text=True, check=False).stdout.strip()},
        indent=1), encoding="utf-8")
    if (lab.tmp / "ollama.log").is_file():
        shutil.copyfile(lab.tmp / "ollama.log", rec / f"ollama-{phase}.log")


def kept_inv(rec: Path, phase: str) -> Inv | None:
    inv = read_json(rec / f"invocation-{phase}.json")
    reqs = read_jsonl(rec / f"requests-{phase}.jsonl")
    if inv is None or reqs is None:
        return None
    return Inv(code=inv.get("code"), out=inv.get("out") or "", err=inv.get("err") or "", reqs=reqs,
               t0=inv.get("t0"), t1=inv.get("t1"), pid=inv.get("pid"), home=rec / "home")


def write_publish(rec: Path) -> None:
    """(r5) A folder ready to copy to docs/results/F22/: the preregistration and each finished phase's records."""
    pub = rec / "publish"
    pub.mkdir(exist_ok=True)
    shutil.copyfile(HELDOUT / "prereg.json", pub / "prereg.json")
    for phase in ("pilot", "full"):
        src = rec / "home" / "out" / phase
        for fn in ("runs.jsonl", "notes.jsonl", "result.json", "REPORT.md"):
            if (src / fn).is_file():
                (pub / phase).mkdir(exist_ok=True)
                shutil.copyfile(src / fn, pub / phase / fn)


def seal(rec: Path) -> str:
    m = records_manifest(rec)
    sha = manifest_sha(m)
    (rec / "MANIFEST.json").write_text(json.dumps({"prereg_sha256": PREREG_SHA256, "manifest_sha256": sha,
                                                   "files": m}, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return sha


def audit_real(world: dict, rec: Path, phase: str, inv: Inv, name: str) -> dict | None:
    f = Findings()
    home = rec / "home"
    label = "pilot" if phase == "pilot" else "heldout"
    mine = audit_phase(world, home / "out", phase, inv, "f21", f, phase, name_of=lambda n: name,
                       product_db=home / ".tanishi" / "core_state.db", label=label)
    if mine is not None:
        audit_f21_notes(world, home / "out", phase, f, name)
    if name in f.problems:
        report(name, "FAIL", "; ".join(f.problems[name][:4]) + f" (records: {rec})")
        return None
    return mine


def run_real(lab: Lab, world: dict, rec: Path, phase: str, name: str) -> dict | None:
    home = rec / "home"
    for d in (home / ".tanishi", home / "tmp"):
        d.mkdir(parents=True, exist_ok=True)
    print(f"F22 check: real {phase} phase starting; its records are kept in {rec}", flush=True)
    inv = lab.run_phase(home, world, home / "out", phase, lab.proxy, None, REAL_PHASE_TIMEOUT_S)
    keep_phase(rec, phase, inv, lab)
    write_publish(rec)
    sha = seal(rec)
    print(f"F22 check: {phase} records kept in {rec}; MANIFEST.json sha256 {sha}", flush=True)
    return audit_real(world, rec, phase, inv, name)


def report_full(own_full: dict) -> None:
    c = own_full["comparisons"]
    msg = (f"p vs none {c['learned_vs_none']['p_one_sided']:.4f}, p vs sham {c['learned_vs_sham']['p_one_sided']:.4f}, "
           f"mean gains {c['learned_vs_none']['mean_diff']:.3f} / {c['learned_vs_sham']['mean_diff']:.3f}")
    report("full-real", "PASS" if own_full["verdict"] == "shown" else "NOT SHOWN", msg)


def later_real(lab: Lab, later: list[str]) -> None:
    """(r5) The real experiment. Records go to records_dir() and stay there. A preregistration whose folder holds
    records is never run again: its records are re-audited (no model) once their manifest sha256 is pinned in
    build/HELDOUT_COMMITMENTS.json as commitments[COMMIT_KEY]["records_manifest_sha256"], and a finished pilot may
    then be followed by the full phase on the same OUT."""
    rec = records_dir()
    out = rec / "home" / "out"
    used = rec.is_dir() and any(rec.rglob("runs.jsonl"))
    world = later_world(lab)
    own_full = None
    if not used:
        why = lab.start_ollama()
        if why:
            not_run_all(later, f"no local model: {why}")
            return
        rec.mkdir(parents=True, exist_ok=True)
        os.chmod(rec, 0o700)
        pilot = run_real(lab, world, rec, "pilot", "pilot-real")
    else:
        try:
            now_sha = manifest_sha(records_manifest(rec))
        except (OSError, TreeSymlink) as exc:
            not_run_all(later, f"the kept records at {rec} cannot be read ({exc})")
            return
        pin = pinned_manifest()
        if pin is None or pin != now_sha:
            why = (f"this preregistration already has records at {rec} and is never run again. "
                   + ("To re-audit them, pin the manifest sha256 the run printed (now "
                      f"{now_sha}) as commitments['{COMMIT_KEY}']['records_manifest_sha256']" if pin is None else
                      f"Its records changed since they were pinned (pinned {pin[:12]}, now {now_sha[:12]})"))
            for n in later:
                report(n, "FAIL", why)
            return
        print(f"F22 check: re-auditing the kept records in {rec} (manifest {now_sha[:12]} pinned)", flush=True)
        inv = kept_inv(rec, "pilot")
        pilot = audit_real(world, rec, "pilot", inv, "pilot-real") if inv else None
        if inv is None:
            report("pilot-real", "FAIL", f"the kept pilot at {rec} lacks the check's own request log")
    if pilot is None:
        not_run_all(later, "needs the pilot to pass first")
        return
    report("pilot-real", "PASS", f"3 pilot histories audited on {MODEL} with F21's learner; pilot verdict (not the "
                                 f"decision) {pilot['verdict']}; records in {rec}")
    if LATER != "all":
        not_run_all(later, f"needs F22_LATER=all (the pilot's records are kept in {rec})")
        return
    if (out / "full" / "runs.jsonl").is_file():
        inv = kept_inv(rec, "full")
        own_full = audit_real(world, rec, "full", inv, "full-real") if inv else None
        if inv is None:
            report("full-real", "FAIL", f"the kept full phase at {rec} lacks the check's own request log")
    else:
        if lab.proxy is None:
            why = lab.start_ollama()
            if why:
                not_run_all(later, f"no local model: {why}")
                return
        own_full = run_real(lab, world, rec, "full", "full-real")
    if own_full is not None:
        report_full(own_full)
        check_published(world, own_full)
    not_run_all(later, "needs the full phase to pass first")


def published_problems(pub: Path, world: dict, phases: tuple[str, ...], key: str, prereg_sha: str,
                       verdicts: dict) -> list[str]:
    """Problems of one published attempt in `pub`: its prereg bytes, and each phase's records, recomputed."""
    if not (pub / "prereg.json").is_file() or sha256((pub / "prereg.json").read_bytes()) != prereg_sha:
        return [(f"{pub.relative_to(ROOT)}/prereg.json is missing or is not the committed preregistration "
                 f"{prereg_sha[:12]}")]
    committed_at = commitment_time(key, prereg_sha)
    problems = []
    for phase in phases:
        runs = read_jsonl(pub / phase / "runs.jsonl")
        res = read_json(pub / phase / "result.json")
        if not runs or res is None or report_verdict(pub / phase / "REPORT.md") is None:
            problems.append(f"{pub.name}/{phase}: runs.jsonl, result.json or a REPORT.md with its verdict line is "
                            "missing")
            continue
        exp = expected_runs(world, phase)
        keyed = {(r.get("history"), r.get("stage"), r.get("task_id")): r for r in runs}
        if set(keyed) != set(exp) or len(runs) != len(exp):
            problems.append(f"{pub.name}/{phase}: the published runs are not exactly the planned runs")
            continue
        if any(r.get("prereg_sha256") != prereg_sha for r in runs):
            problems.append(f"{pub.name}/{phase}: a published run names another preregistration")
        early = [r for r in runs if committed_at is None or not after(r.get("ts"), committed_at)]
        if early:
            problems.append(f"{pub.name}/{phase}: {len(early)} runs are dated before the preregistration was "
                            "committed")
        mine = analyse(world, phase, runs)
        sub = Findings()
        compare_result(res, mine, world, phase, sub, "published", f"published {pub.name}/{phase}")
        problems += sub.problems.get("published", [])
        verdicts[phase] = mine["verdict"]
        if report_verdict(pub / phase / "REPORT.md") != mine["verdict"]:
            problems.append(f"{pub.name}/{phase}: REPORT.md's verdict is not the recomputed {mine['verdict']}")
    return problems


def check_published(world: dict, own_full: dict | None) -> None:
    """The full experiment and every abandoned attempt are published (r4): a preregistration that ran is never
    dropped quietly. The abandoned attempts sit in docs/results/F22/abandoned/<prereg sha256[:12]>/."""
    name = "published"
    pub = ROOT / "docs" / "results" / "F22"
    if not (pub / "prereg.json").is_file():
        report(name, "NOT RUN", f"docs/results/F22/ is not published yet: copy {records_dir() / 'publish'}/ there "
                                "(and the abandoned attempts), pin the records manifest, then run again")
        return
    verdicts: dict[str, str] = {}
    problems = published_problems(pub, world, ("pilot", "full"), COMMIT_KEY, PREREG_SHA256, verdicts)
    for ab in ABANDONED:
        where = pub / "abandoned" / ab["prereg_sha256"][:12]
        if ab["records"] == "lost":  # (r5) nothing to recompute: its bytes and a note saying what happened
            if not (where / "prereg.json").is_file() or \
                    sha256((where / "prereg.json").read_bytes()) != ab["prereg_sha256"]:
                problems.append(f"abandoned/{where.name}/prereg.json is missing or is not that preregistration")
            if not (where / "NOTE.md").is_file() or not (where / "NOTE.md").read_text(encoding="utf-8").strip():
                problems.append(f"abandoned/{where.name}/NOTE.md is missing (say what ran and that its records "
                                "were lost)")
            continue
        try:
            if tree_sha(ab["dir"]) != ab["tree_sha256"]:
                problems.append(f"the abandoned attempt's tree {ab['dir']} no longer matches its commitment")
                continue
        except (OSError, TreeSymlink) as exc:
            problems.append(f"the abandoned attempt's tree {ab['dir']} cannot be read ({exc})")
            continue
        old_world = load_world(ab["dir"], "f22")
        problems += published_problems(where, old_world, ab["phases"], ab["key"], ab["prereg_sha256"], {})
    if problems:
        report(name, "FAIL", "; ".join(problems[:4]))
        return
    if own_full is None:
        report(name, "NOT RUN", f"published full verdict {verdicts.get('full')}; it is compared with the check's own "
                                "full run, which did not run here (F22_LATER=all)")
        return
    if own_full["verdict"] != verdicts.get("full"):
        report(name, "FAIL", f"published verdict {verdicts.get('full')} differs from the check's own full run "
                             f"({own_full['verdict']})")
        return
    report(name, "PASS", f"published pilot and full records recompute to their verdicts; full = {verdicts['full']}; "
                         f"{len(ABANDONED)} abandoned attempt(s) published and recomputed")


def after(ts, iso: str) -> bool:
    try:
        t = datetime.fromisoformat(str(ts))
        return t.tzinfo is not None and t > datetime.fromisoformat(iso)
    except ValueError:
        return False


def commitment_time(key: str = COMMIT_KEY, prereg_sha: str = PREREG_SHA256) -> str | None:
    """ISO time (UTC) of the first commit in HEAD's history whose HELDOUT_COMMITMENTS.json commits that
    preregistration under that key."""
    p = subprocess.run(["git", "-C", str(ROOT), "log", "--reverse", "--format=%H %ct", "--",
                        "build/HELDOUT_COMMITMENTS.json"], capture_output=True, text=True, timeout=60, check=False)
    for line in p.stdout.splitlines():
        sha, ct = line.split()
        show = subprocess.run(["git", "-C", str(ROOT), "show", f"{sha}:build/HELDOUT_COMMITMENTS.json"],
                              capture_output=True, text=True, timeout=60, check=False)
        try:
            ent = json.loads(show.stdout)["commitments"][key]
        except (ValueError, KeyError, TypeError):
            continue
        if ent.get("files", {}).get("prereg.json") == prereg_sha:
            return datetime.fromtimestamp(int(ct), UTC).isoformat()
    return None


# --------------------------------------------------------------------------------------------------------------------
# Small sub-checks.
# --------------------------------------------------------------------------------------------------------------------

def check_setup() -> bool:
    d = ROOT
    while True:
        if (d / ".env").exists():
            report("setup", "FAIL", f"a .env exists at {d} (the check refuses to run next to secrets)")
            return False
        if d.parent == d:
            break
        d = d.parent
    if sys.platform != "darwin" or not shutil.which("sandbox-exec"):
        report("setup", "NOT RUN", "needs macOS with sandbox-exec (the Arena runs every attempt in it)")
        return False
    p = subprocess.run(["sandbox-exec", "-p", "(version 1)(allow default)", "/usr/bin/true"], capture_output=True,
                       timeout=30, check=False)
    if p.returncode != 0:
        report("setup", "NOT RUN", "sandbox-exec does not work here (run the check outside any sandbox)")
        return False
    report("setup", "PASS", "no .env above the checkout; sandbox-exec works")
    return True


def check_heldout() -> bool:
    if not HELDOUT.is_dir():
        report("heldout-pinned", "FAIL", f"held-out folder {HELDOUT} is missing")
        return False
    try:
        tree = tree_sha(HELDOUT)  # every file, __pycache__ and .pyc included
    except TreeSymlink as exc:
        report("heldout-pinned", "FAIL", f"the held-out folder holds a symlink ({exc})")
        return False
    try:
        ent = json.loads((ROOT / "build/HELDOUT_COMMITMENTS.json").read_text())["commitments"][COMMIT_KEY]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        report("heldout-pinned", "FAIL", f"no {COMMIT_KEY} entry in build/HELDOUT_COMMITMENTS.json ({exc!r})")
        return False
    if not (tree == HELDOUT_TREE_SHA256 == ent.get("tree_sha256")):
        report("heldout-pinned", "FAIL", f"tree sha256 mismatch: folder {tree[:12]}, check {HELDOUT_TREE_SHA256[:12]}, "
                                         f"commitment {str(ent.get('tree_sha256'))[:12]}")
        return False
    report("heldout-pinned", "PASS", f"tree sha256 {tree[:12]} matches the commitment; a private copy is used")
    return True


def check_prereg(pinned: bool) -> None:
    name = "prereg-committed"
    if not pinned:
        report(name, "FAIL", "the held-out folder is not pinned")
        return
    raw = (HELDOUT / "prereg.json").read_bytes()
    try:
        ent = json.loads((ROOT / "build/HELDOUT_COMMITMENTS.json").read_text())["commitments"][COMMIT_KEY]
    except (OSError, ValueError, KeyError, TypeError):
        ent = {}
    if not (sha256(raw) == PREREG_SHA256 == ent.get("files", {}).get("prereg.json")):
        report(name, "FAIL", "prereg.json's sha256 is not the one in the check and in the commitment")
        return
    if commitment_time() is None:
        report(name, "FAIL", f"no commit in HEAD's history adds the {COMMIT_KEY} commitment with this preregistration")
        return
    for ab in ABANDONED:  # an abandoned preregistration is never run again: its tree may not come back
        if tree_sha(HELDOUT) == ab["tree_sha256"] or sha256(raw) == ab["prereg_sha256"]:
            report(name, "FAIL", f"the held-out folder is the abandoned preregistration {ab['prereg_sha256'][:12]}")
            return
    p = json.loads(raw)
    a = p.get("analysis", {})
    want = [
        (p.get("arms") == list(ARMS), "three arms none, sham, learned"),
        (p.get("phases") == {"pilot": {"slots": 3}, "full": {"slots": 10}}, "a 3-history pilot and 10 histories"),
        (p.get("practice_per_history") == 20 and p.get("hidden_per_history") == 20, "20 practice, 20 hidden"),
        (p.get("model") == MODEL and p.get("brain") == f"ollama:{MODEL}", f"one model, {MODEL}"),
        (isinstance(p.get("token_cap", {}).get("num_predict"), int), "a token cap"),
        (a.get("unit") == "history" and a.get("sided") == "one" and a.get("alpha") == ALPHA, "history, one-sided 5%"),
        (a.get("comparisons") == ["learned>none", "learned>sham"] and a.get("pilot_in_decision") is False,
         "both comparisons, pilot excluded"),
        (p.get("learner") == "f21" and p.get("label") == "heldout", "F21's learner, held-out label"),
        (p.get("tree_sha256") == tree_sha(HELDOUT, exclude=("prereg.json",)), "the task tree it names"),
        ([x.get("prereg_sha256") for x in p.get("supersedes") or [] if isinstance(x, dict)] ==
         [ab["prereg_sha256"] for ab in ABANDONED], "the abandoned preregistration it replaces"),
    ]
    bad = [w for ok, w in want if not ok]
    if bad:
        report(name, "FAIL", f"the preregistration does not fix: {bad}")
        return
    report(name, "PASS", f"prereg {PREREG_SHA256[:12]} committed (first at {commitment_time()}); fixes arms, "
                         "histories, tasks, model, token cap and the analysis")


def check_gate() -> None:
    bad = [p for p, h in GATE_SHA256.items() if not (ROOT / p).is_file() or sha256((ROOT / p).read_bytes()) != h]
    report("gate-pinned", "FAIL" if bad else "PASS", f"changed: {bad}" if bad else "causal.py and attribution.py "
                                                                                    "are the merged gate")


def check_entry(lab: Lab) -> bool:
    world = {"root": lab.tmp}
    inv = lab.product(lab.home("help"), world, ["--help"], lab.stand_in, 60)
    if inv.code != 0:
        report("entry", "FAIL", f"`python -m {ENTRY} --help` exited {inv.code}: {product_said(inv)}")
        return False
    missing = [s for s in SUBCOMMANDS if s not in inv.out]
    if missing:
        report("entry", "FAIL", f"--help does not name {missing}")
        return False
    report("entry", "PASS", f"--help exits 0 and names {list(SUBCOMMANDS)}")
    return True


def check_local(lab: Lab) -> None:
    rows = read_jsonl(lab.net_log) or []
    claude = Path(str(lab.net_log) + ".claude")
    if rows:
        report("local-only", "FAIL", f"{len(rows)} refused attempts off 127.0.0.1 or paid clients, e.g. {rows[0]}")
    elif claude.exists():
        report("local-only", "FAIL", "the product started `claude`")
    else:
        report("local-only", "PASS", "no connection off 127.0.0.1, no paid client, no `claude`")


def not_run_all(names, why: str) -> None:
    for n in names:
        if n not in RESULTS:
            report(n, "NOT RUN", why)


def main() -> int:
    print("F22 check: later unseen tasks go better (contract: docs/contracts/F22.md)", flush=True)
    check_setup()
    pinned = check_heldout()
    check_prereg(pinned)
    check_gate()
    lab = Lab()
    try:
        if RESULTS["setup"][0] == "PASS" and check_entry(lab):
            f = Findings()
            shown = scenario(lab, f, "shown", "facts", "honest", "shown")
            if shown["mine"] is None or shown["mine"]["flagged"]:
                f.bad("analysis-by-history", "shown world: did not finish, or honest runs were flagged")
            null = scenario(lab, f, "null", "deaf", "honest", "not_shown")
            if null["mine"] is None:
                f.bad("analysis-by-history", "null world: did not finish")
            cheat = scenario(lab, f, "cheat", "cheat-reader", "cheat", "not_shown", leak=True,
                             extra_names=("cheats-fail",))
            if cheat["mine"] is None or not cheat["mine"]["flagged"]:
                f.bad("cheats-fail", "cheat world: did not finish, or no run was flagged")
            probe = scenario(lab, f, "probe", "peek", "probe", "not_shown", extra_names=("learner-confined",))
            if probe["mine"] is None:
                f.bad("learner-confined", "probe world: did not finish")
            scenario_exit(lab, f)
            scenario_imports(lab, f)
            scenario_default_learner(lab, f)
            scenario_blank(lab, f)
            scenario_bytecode(lab, f)
            tok = scenario(lab, f, "tokens", "terse", "terse", "not_shown", extra_names=("tokens-not-better",))
            t = tok["mine"]
            if t is None:
                f.bad("tokens-not-better", "tokens world: did not finish")
            elif not t["tokens"]["learned"] < min(t["tokens"]["none"], t["tokens"]["sham"]):
                f.bad("tokens-not-better", f"tokens world: the learned arm should have used fewer output tokens "
                                           f"than the others, the model saw {t['tokens']}")
            elif "tokens-not-better" not in f.problems:
                f.good("tokens-not-better", f"notes that only shorten replies (tokens {t['tokens']}): not shown")
            scenario_refusals(lab, f, shown)
            scenario_analyze(lab, f)
            for n in (*AUDITS, "tokens-not-better", "refusals", "analyze-recomputed", "learner-confined",
                      "learner-imports-product", "default-learner-learns", "identical-arms-counted",
                      "planted-bytecode"):
                f.emit(n)
            check_local(lab)
        else:
            not_run_all([n for n, lab_ in LABELS.items() if lab_ == "now"], "needs setup and the entry point")
        later = [n for n, lab_ in LABELS.items() if lab_ == "later"]
        if LATER not in ("pilot", "all"):
            not_run_all(later, "set F22_LATER=all (hours of local-model time, after F21 is built)")
        elif not pinned or RESULTS.get("setup", ("",))[0] != "PASS" or RESULTS.get("entry", ("",))[0] != "PASS":
            not_run_all(later, "needs setup, the pinned held-out folder and the entry point")
        elif not (ROOT / "tanishi" / "compiler" / "learn.py").is_file() and \
                not (ROOT / "tanishi" / "compiler" / "learn" / "__init__.py").is_file():
            not_run_all(later, "F21's learner (tanishi.compiler.learn) does not exist yet")
        else:
            later_real(lab, later)
    finally:
        lab.close()

    counts: dict[str, dict[str, int]] = {}
    for n, lab_ in LABELS.items():
        status, why = RESULTS.get(n, ("NOT RUN", "not reached"))
        RESULTS[n] = (status, why)
        counts.setdefault(lab_, {}).setdefault(status, 0)
        counts[lab_][status] += 1
        print(f"{status:9} [{lab_}] {n}: {why}", flush=True)
    for lab_ in ("now", "later", "owner"):
        c = counts.get(lab_, {})
        total = sum(c.values())
        print(f"{lab_}: {total} sub-checks, " + ", ".join(f"{v} {k.lower()}" for k, v in sorted(c.items())) if total
              else f"{lab_}: 0 sub-checks", flush=True)
    passed = all(s == "PASS" for s, _ in RESULTS.values())
    null = all(s in ("PASS", "NOT SHOWN") for s, _ in RESULTS.values()) and RESULTS["full-real"][0] == "NOT SHOWN"
    took = int(time.monotonic() - START)
    if passed:
        print(f"F22 RESULT: shown. PASS ({took}s)")
        return 0
    if null:
        print(f"F22 RESULT: not shown. The honest null is complete and published; the entry closes as not shown "
              f"and does not pass ({took}s)")
        return EXIT_NOT_SHOWN
    print(f"F22 RESULT: incomplete. FAIL ({took}s)")
    return 1


if __name__ == "__main__":
    sys.exit(main())
