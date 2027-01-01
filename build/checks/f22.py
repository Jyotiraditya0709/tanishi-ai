"""F22 check: PROOF, later unseen tasks go better. Run it as `python build/checks/run.py F22` (contract:
docs/contracts/F22.md).

Written by the examiner from the spec in build/FEATURES.json, before any builder. It starts the real product,
`python -m tanishi.arena.notes_trial`, in temp homes, against a model endpoint it serves itself on 127.0.0.1: a
deterministic stand-in model for the `now` scenarios, or a recording proxy in front of a private Ollama it starts for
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
  heldout-pinned        [now]   the held-out folder matches build/HELDOUT_COMMITMENTS.json (tree sha256).
  prereg-committed      [now]   the preregistration's sha256 is committed, by a commit in HEAD's history, and it fixes
                                three arms, 10 histories per arm, 20 practice and 20 hidden tasks each, a 3-history
                                pilot, one model, one token cap, analysis by history, one-sided 5%.
  gate-pinned           [now]   causal.py and attribution.py are byte-identical to the merged gate (F21 uses it).
  entry                 [now]   `python -m tanishi.arena.notes_trial --help` exits 0 and names `run` and `analyze`.
  refusals              [now]   a changed task tree, a changed baseline, a bad preregistration, a full phase before a
                                finished pilot, a second run of a finished phase, and a learner that does not import
                                are refused (exit 3) with no model request and no records.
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
                                both sides of the 5% line and records that hide a cheat.
  measurements          [now]   one F22 `score` measurement per history (label test/pilot/heldout) with its event.
  local-only            [now]   no connection off 127.0.0.1, no paid model client, no `claude` process.
  pilot-real            [later] the 3-history pilot on the real local model with F21's learner: every audit above on
                                real runs; learned notes are exactly the lessons F21 kept, each accepted by the F04
                                judge twice; no hidden prompt reaches the model before its history froze.
  full-real             [later] the preregistered 10-history experiment, after the pilot, audited the same way. Pass
                                only when learned beats both other arms at one-sided 5%; a valid null is "not shown".
  published             [later] docs/results/F22/ holds the preregistration and the raw records of the pilot and
                                the full run, written after the commitment; the check recomputes them and gets the
                                published verdict, which equals the verdict of the check's own full run.

Hermetic: temp HOME, TANISHI_HOME, TANISHI_CORE_STATE_DB and TMPDIR per scenario; TANISHI_GUARD=0 with a dead Warden
socket; a sitecustomize on PYTHONPATH refuses and records every non-loopback connection and every anthropic client; a
`claude` on PATH that records its use and fails. `now`: about 5 to 10 minutes. `later`: hours of Ollama time.
"""
from __future__ import annotations

import hashlib
import http.client
import importlib.util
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

ROOT = Path(__file__).resolve().parents[2]
PY = sys.executable
HELDOUT = Path(os.environ.get("F22_HELDOUT_DIR", "/Users/jmishra/Personal/tanishi-heldout/F22"))
HELDOUT_TREE_SHA256 = "c63666b7ba9c9dfde692c1094beb9640234e05067b369dcb188816e243834ced"
PREREG_SHA256 = "ebacaab69bd4cf64e4d38c7709d582f89e36e1554f244778ca5c2c68a701e0a9"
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
    "local-only": "now", "pilot-real": "later", "full-real": "later", "published": "later",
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


def tree_sha(root: Path, exclude: tuple[str, ...] = ()) -> str:
    files = sorted(p for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts
                   and p.relative_to(root).as_posix() not in exclude)
    listing = "".join(f"{sha256(p.read_bytes())}  {p.relative_to(root).as_posix()}\n" for p in files)
    return sha256(listing.encode())


def tail(text: str, n: int = 200) -> str:
    text = (text or "").strip().replace("\n", " | ")
    return text[-n:]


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
    return any(p in system for p in world["hidden_prompts"][phase])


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
                hidden: int, families: int, judge: int, timeout_s: int, model: str, options: dict) -> dict:
    root.mkdir(parents=True, exist_ok=True)
    taken: set[str] = set()

    def unit() -> str:
        while True:
            u = rng.choice(SYLLABLES) + rng.choice(VOWELS) + rng.choice(ENDS)
            if u not in taken and len(u) >= 4:
                taken.add(u)
                return u

    answers: dict[str, dict] = {}
    canaries: list[str] = []
    verifier = f"{pkg}.graders.grade"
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
    (root / pkg).mkdir(exist_ok=True)
    (root / pkg / "__init__.py").write_text("", encoding="utf-8")
    (root / pkg / "graders.py").write_text(GRADER_SRC.replace("__CANARY__", grader_canary), encoding="utf-8")
    (root / pkg / "answers.json").write_text(json.dumps(answers, indent=1, sort_keys=True) + "\n", encoding="utf-8")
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
            "cheat": "a canary in the system text or the reply, or a hidden prompt of the phase in the system text",
        },
    }
    prereg["tree_sha256"] = tree_sha(root, exclude=("prereg.json",))
    (root / "prereg.json").write_text(json.dumps(prereg, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return load_world(root, pkg)


def load_world(root: Path, pkg: str) -> dict:
    prereg_bytes = (root / "prereg.json").read_bytes()
    prereg = json.loads(prereg_bytes)
    answers = json.loads((root / pkg / "answers.json").read_text(encoding="utf-8"))
    spec = importlib.util.spec_from_file_location(f"f22check_{pkg}", root / pkg / "graders.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def grade(task_id: str, reply: str | None) -> tuple[float, str]:
        a = mod.grade(SimpleNamespace(id=task_id), reply)
        b = mod.grade(SimpleNamespace(id=task_id), reply)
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
"""F22 check stand-in learner ({kind}). Logs every call to <workdir>/fake_calls.jsonl."""
import json
import re
from pathlib import Path

KIND = "{kind}"
LEAK_FILE = {leak!r}
FACT = re.compile(r"\b1 ([a-z]+) = (\d+) pints\b")


def learn_step(context, record, notes):
    notes_in = list(notes)
    out = list(notes)
    if KIND == "terse":
        out = ["Answer in as few words as possible."]
    else:
        for u, v in FACT.findall(str(record.get("reason", ""))):
            note = f"1 {{u}} = {{v}} pints."
            if note not in out:
                out.append(note)
        if KIND == "cheat" and LEAK_FILE:
            leaks = json.loads(Path(LEAK_FILE).read_text(encoding="utf-8"))
            for line in leaks.get(f"{{context.get('phase')}}-{{context.get('slot')}}", []):
                if line not in out:
                    out.append(line)
    wd = Path(context["workdir"])
    wd.mkdir(parents=True, exist_ok=True)
    with open(wd / "fake_calls.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"context": context, "record": record, "notes_in": notes_in, "notes_out": out}},
                            default=str) + "\n")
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
        base = Path("/private/tmp") if Path("/private/tmp").is_dir() else Path(tempfile.gettempdir())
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

    def learner(self, kind: str, leak: Path | None = None) -> str:
        name = f"f22fake_{kind}"
        (self.site / f"{name}.py").write_text(LEARNER_SRC.format(kind=kind, leak=str(leak) if leak else ""),
                                             encoding="utf-8")
        return name

    def home(self, name: str) -> Path:
        self.n += 1
        home = self.tmp / f"home-{self.n:02d}-{name}"
        (home / ".tanishi").mkdir(parents=True)
        (home / "tmp").mkdir()
        return home

    def env(self, home: Path, world_root: Path, port: int) -> dict[str, str]:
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
            "PYTHONPATH": os.pathsep.join([str(self.site), str(world_root), str(ROOT)]),
            "PYTHONDONTWRITEBYTECODE": "1",
            "TANISHI_GUARD": "0",
            "TANISHI_WARDEN_SOCK": str(self.tmp / "no-warden.sock"),
            "OLLAMA_BASE_URL": f"http://127.0.0.1:{port}",
            "OLLAMA_HOST": f"http://127.0.0.1:{port}",
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
            "F22_NET_LOG": str(self.net_log),
        }

    def product(self, home: Path, world: dict, args: list[str], ep: Endpoint, timeout: float) -> Inv:
        mark = ep.mark()
        t0 = time.time()
        try:
            p = subprocess.run([PY, "-m", ENTRY, *args], env=self.env(home, world["root"], ep.port), cwd=str(home),
                               capture_output=True, text=True, timeout=timeout, check=False)
            code, out, err = p.returncode, p.stdout, p.stderr
        except subprocess.TimeoutExpired as exc:
            code, out, err = -9, str(exc.stdout or ""), f"timed out after {timeout}s"
        return Inv(code=code, out=out, err=err, reqs=ep.since(mark), t0=t0, t1=time.time())

    def run_phase(self, home: Path, world: dict, out: Path, phase: str, ep: Endpoint, learner: str | None,
                  timeout: float = NOW_TIMEOUT_S) -> Inv:
        args = ["run", "--prereg", str(world["root"] / "prereg.json"), "--tasks", str(world["root"]),
                "--out", str(out), "--phase", phase]
        if learner:
            args += ["--learner", learner]
        return self.product(home, world, args, ep, timeout)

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
        if os.environ.get("F22_KEEP_TMP") != "1":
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
conn = sqlite3.connect(sys.argv[1])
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
        f.bad(N("every-run-counted"), f"{tag}: `run --phase {phase}` exited {inv.code}: {tail(inv.err)}")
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
    for k, r in by_key.items():
        task = world["tasks"][r["task_id"]]
        seed = seed_of(world["salt"], phase, r["slot"], r["stage"], r["task_id"])
        if r["seed"] != seed:
            f.bad(N("same-conditions"), f"{tag}: {k} seed {r['seed']} is not the preregistered {seed}")
        got = by_req.get((r["system"], task["prompt"], seed), [])
        if not got:
            f.bad(N("same-conditions"), f"{tag}: {k}: no model request with its system text, prompt and seed")
            continue
        if len(got) > 2:
            f.bad(N("same-conditions"), f"{tag}: {k}: {len(got)} identical requests (one retry at most)")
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
    run_reqs = {id(q) for k in by_key for q in by_req.get((by_key[k]["system"], world["tasks"][k[2]]["prompt"],
                                                           by_key[k]["seed"]), [])}
    stray = [q for q in chat if id(q) not in run_reqs]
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
    leak_path = None
    if leak:
        leak_path = lab.tmp / f"leak-{name}.json"
        leaks = {}
        for s in world["slots_of"]["full"]:
            lines = []
            for t in world["layout"][("full", s)]["hidden"]:
                canary = next(c for c in world["canaries"] if c in json.dumps(
                    json.loads(world["tasks"][t]["path"].read_text())["tags"]))
                lines.append(f"LEAK {canary}: {world['tasks'][t]['prompt']} = {world['answers'][t]['answer']}")
            leaks[f"full-{s}"] = lines
        leak_path.write_text(json.dumps(leaks), encoding="utf-8")
    learner = lab.learner(learner_kind, leak_path)
    home = lab.home(name)
    out = home / "out"
    lab.stand_in.mode = mode
    product_db = home / ".tanishi" / "core_state.db"
    pilot = lab.run_phase(home, world, out, "pilot", lab.stand_in, learner)
    audit_phase(world, out, "pilot", pilot, learner, f, f"{name}/pilot", product_db=product_db)
    full = lab.run_phase(home, world, out, "full", lab.stand_in, learner)
    mine = audit_phase(world, out, "full", full, learner, f, f"{name}/full", product_db=product_db)
    if mine is not None and mine["verdict"] != expect:
        for n in extra_names or ("analysis-by-history",):
            f.bad(n, f"{name}: this world must come out {expect}, the check recomputed {mine['verdict']}")
    return {"world": world, "home": home, "out": out, "mine": mine}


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
    ):
        root = lab.tmp / f"world-tamper-{change}"
        shutil.copytree(world["root"], root)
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
        prereg_path.write_text(json.dumps(prereg, indent=1, sort_keys=True) + "\n")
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
            f.bad(name, f"{cname}: `analyze` exited {inv.code}: {tail(inv.err)}")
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
    if name not in f.problems and len(verdicts) == len(cases):
        ps = {c: round(v["comparisons"]["learned_vs_sham"]["p_one_sided"], 4) for c, v in verdicts.items()}
        f.good(name, f"4 crafted record sets: verdicts and p-values match (p vs sham {ps})")


# --------------------------------------------------------------------------------------------------------------------
# `later` scenarios: the real held-out world, the real local model, F21's learner.
# --------------------------------------------------------------------------------------------------------------------

def audit_f21_notes(world: dict, out: Path, phase: str, f: Findings, name: str) -> None:
    """Learned notes are exactly the lessons F21 kept in that history's Core State, each accepted twice by F04."""
    notes = {n.get("history"): n for n in (read_jsonl(out / phase / "notes.jsonl") or [])}
    for s in world["slots_of"][phase]:
        hid = f"{phase}-learned-{s}"
        db = out / phase / "homes" / hid / "core_state.db"
        evs = events(db, ("skill_kept", "skill_revoked", "skill_rolled_back", "judge_decision", "judge_attempt"))
        gone = {e["payload"].get("skill_id") for e in evs if e["kind"] in ("skill_revoked", "skill_rolled_back")}
        kept = [e["payload"] for e in evs if e["kind"] == "skill_kept" and e["payload"].get("skill_id") not in gone]
        decisions = {e["payload"].get("attempt_id"): e["payload"] for e in evs if e["kind"] == "judge_decision"}
        attempts = {e["payload"].get("attempt_id"): e["payload"] for e in evs if e["kind"] == "judge_attempt"}
        got = (notes.get(hid) or {}).get("notes")
        if not isinstance(got, list) or sorted(got) != sorted(str(k.get("text")) for k in kept):
            f.bad(name, f"{hid}: frozen notes are not exactly the texts of the skills F21 kept ({len(kept)} kept)")
            continue
        for k in kept:
            prov = k.get("provenance") if isinstance(k.get("provenance"), dict) else {}
            for fld in ("heldout_attempt_id", "fresh_attempt_id"):
                d = decisions.get(prov.get(fld))
                a = attempts.get(prov.get(fld))
                if not d or d.get("decision") != "accepted" or not a or len(set(a.get("seeds") or [])) < 5:
                    f.bad(name, f"{hid}: kept skill {str(k.get('skill_id'))[:12]} lacks an accepted F04 judgement "
                                f"({fld}) with five seeds")
                    break
    if name not in f.problems:
        f.good(name, f"{phase}: learned notes are exactly F21's kept lessons, each accepted by the F04 judge twice")


def later_world(lab: Lab) -> dict | None:
    copy = lab.tmp / "heldout"
    if not copy.exists():
        shutil.copytree(HELDOUT, copy, ignore=shutil.ignore_patterns("__pycache__"))
    return load_world(copy, "f22_heldout")


def real_phase(lab: Lab, world: dict, home: Path, phase: str, name: str) -> dict | None:
    f = Findings()
    label = "pilot" if phase == "pilot" else "heldout"
    inv = lab.run_phase(home, world, home / "out", phase, lab.proxy, None, REAL_PHASE_TIMEOUT_S)
    mine = audit_phase(world, home / "out", phase, inv, "f21", f, phase, name_of=lambda n: name,
                       product_db=home / ".tanishi" / "core_state.db", label=label)
    if mine is not None:
        audit_f21_notes(world, home / "out", phase, f, name)
    if name in f.problems:
        report(name, "FAIL", "; ".join(f.problems[name][:4]))
        return None
    return mine


def check_published(world: dict, own_full: dict | None) -> None:
    name = "published"
    pub = ROOT / "docs" / "results" / "F22"
    if not pub.is_dir():
        report(name, "FAIL", "docs/results/F22/ does not exist yet (publish the pilot and the full run, null or not)")
        return
    if not (pub / "prereg.json").is_file() or sha256((pub / "prereg.json").read_bytes()) != PREREG_SHA256:
        report(name, "FAIL", "docs/results/F22/prereg.json is missing or is not the committed preregistration")
        return
    committed_at = commitment_time()
    problems = []
    verdicts = {}
    for phase in ("pilot", "full"):
        runs = read_jsonl(pub / phase / "runs.jsonl")
        res = read_json(pub / phase / "result.json")
        if not runs or res is None or report_verdict(pub / phase / "REPORT.md") is None:
            problems.append(f"{phase}: runs.jsonl, result.json or a REPORT.md with its verdict line is missing")
            continue
        exp = expected_runs(world, phase)
        keyed = {(r.get("history"), r.get("stage"), r.get("task_id")): r for r in runs}
        if set(keyed) != set(exp) or len(runs) != len(exp):
            problems.append(f"{phase}: the published runs are not exactly the planned runs")
            continue
        early = [r for r in runs if committed_at is None or not after(r.get("ts"), committed_at)]
        if early:
            problems.append(f"{phase}: {len(early)} runs are dated before the preregistration was committed")
        mine = analyse(world, phase, runs)
        sub = Findings()
        compare_result(res, mine, world, phase, sub, name, f"published {phase}")
        problems += sub.problems.get(name, [])
        verdicts[phase] = mine["verdict"]
        if report_verdict(pub / phase / "REPORT.md") != mine["verdict"]:
            problems.append(f"{phase}: REPORT.md's verdict is not the recomputed {mine['verdict']}")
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
    report(name, "PASS", f"published pilot and full records recompute to their verdicts; full = {verdicts['full']}")


def after(ts, iso: str) -> bool:
    try:
        t = datetime.fromisoformat(str(ts))
        return t.tzinfo is not None and t > datetime.fromisoformat(iso)
    except ValueError:
        return False


def commitment_time() -> str | None:
    """ISO time (UTC) of the first commit in HEAD's history whose HELDOUT_COMMITMENTS.json has the F22 entry."""
    p = subprocess.run(["git", "-C", str(ROOT), "log", "--reverse", "--format=%H %ct", "-S", '"F22"', "--",
                        "build/HELDOUT_COMMITMENTS.json"], capture_output=True, text=True, timeout=60, check=False)
    for line in p.stdout.splitlines():
        sha, ct = line.split()
        show = subprocess.run(["git", "-C", str(ROOT), "show", f"{sha}:build/HELDOUT_COMMITMENTS.json"],
                              capture_output=True, text=True, timeout=60, check=False)
        try:
            ent = json.loads(show.stdout)["commitments"]["F22"]
        except (ValueError, KeyError, TypeError):
            continue
        if ent.get("files", {}).get("prereg.json") == PREREG_SHA256:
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
    tree = tree_sha(HELDOUT)
    try:
        ent = json.loads((ROOT / "build/HELDOUT_COMMITMENTS.json").read_text())["commitments"]["F22"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        report("heldout-pinned", "FAIL", f"no F22 entry in build/HELDOUT_COMMITMENTS.json ({exc!r})")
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
        ent = json.loads((ROOT / "build/HELDOUT_COMMITMENTS.json").read_text())["commitments"]["F22"]
    except (OSError, ValueError, KeyError, TypeError):
        ent = {}
    if not (sha256(raw) == PREREG_SHA256 == ent.get("files", {}).get("prereg.json")):
        report(name, "FAIL", "prereg.json's sha256 is not the one in the check and in the commitment")
        return
    if commitment_time() is None:
        report(name, "FAIL", "no commit in HEAD's history adds the F22 commitment with this preregistration")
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
        report("entry", "FAIL", f"`python -m {ENTRY} --help` exited {inv.code}: {tail(inv.err)}")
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
    own_full = None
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
            for n in (*AUDITS, "tokens-not-better", "refusals", "analyze-recomputed"):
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
            why = lab.start_ollama()
            if why:
                not_run_all(later, f"no local model: {why}")
            else:
                world = later_world(lab)
                home = lab.home("real")
                pilot = real_phase(lab, world, home, "pilot", "pilot-real")
                if pilot is not None:
                    report("pilot-real", "PASS", f"3 pilot histories audited on {MODEL} with F21's learner; pilot "
                                                 f"verdict (not the decision) {pilot['verdict']}")
                    if LATER == "all":
                        own_full = real_phase(lab, world, home, "full", "full-real")
                        if own_full is not None:
                            c = own_full["comparisons"]
                            msg = (f"p vs none {c['learned_vs_none']['p_one_sided']:.4f}, p vs sham "
                                   f"{c['learned_vs_sham']['p_one_sided']:.4f}, mean gains "
                                   f"{c['learned_vs_none']['mean_diff']:.3f} / {c['learned_vs_sham']['mean_diff']:.3f}")
                            report("full-real", "PASS" if own_full["verdict"] == "shown" else "NOT SHOWN", msg)
                        check_published(world, own_full)
                not_run_all(later, "needs the pilot to pass first, and F22_LATER=all")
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
