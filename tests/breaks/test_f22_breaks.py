"""F22 breaker: regression tests for breaks of the notes experiment harness (tanishi.arena.notes_trial).

Every test here fails on agent/measure/f22 at 93e69f0. Each one is a way the harness can report a result that the
preregistered experiment did not produce, or records that disagree with the state. Nothing here needs a real model:
the end-to-end ones use a fake /api/chat on 127.0.0.1 and need sandbox-exec (the Arena confines every attempt).
"""
from __future__ import annotations

import hashlib
import importlib._bootstrap_external as bootstrap_external
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tanishi.arena import notes_trial as nt

REPO = Path(nt.__file__).resolve().parents[2]
NEEDS_SANDBOX = pytest.mark.skipif(shutil.which("sandbox-exec") is None, reason="the Arena needs sandbox-exec")
BASE_SYSTEM = "Answer briefly."
CANARY = "CANARY-7781"

GRADER = '''
import re

def check(task, output):
    want = 3 * int(task.id.rsplit("-", 1)[-1])
    nums = re.findall(r"-?\\d+", output or "")
    return (1.0, "ok") if nums and int(nums[-1]) == want else (0.0, "wrong number")
'''

# A grader that rewards short replies. It never sees the arm either.
LENIENT_GRADER = '''
def check(task, output):
    return (1.0, "ok") if len(output or "") < 5 else (0.0, "too long")
'''


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _task(folder: Path, tid: str, k: int, tier: str, prompt: str | None = None) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    prompt = prompt or f"How many pints in {{{k}}} zarb?"
    (folder / f"{tid}.yaml").write_text(
        f"id: {tid}\nfamily: units\ntier: {tier}\nprompt: '{prompt}'\n"
        f"verifier: f22g.graders.check\ntimeout_s: 30\ntags: [test]\n")


def build_world(root: Path, pilot=3, full=5, n=2, *, judge=False, base_options=None, before_hash=None) -> Path:
    """A small task tree and its preregistration. `before_hash(root)` may change the tree before it is hashed."""
    (root / "f22g").mkdir(parents=True)
    (root / "f22g" / "__init__.py").write_text("")
    (root / "f22g" / "graders.py").write_text(GRADER)
    base = {"name": "base", "model": "gemma3:4b", "system": BASE_SYSTEM,
            "options": {"num_predict": 20} if base_options is None else base_options}
    (root / "baseline.json").write_text(json.dumps(base))
    (root / "sham_pool.json").write_text(json.dumps({"notes": ["the moon is far", "tea is warm", "owls hoot"]}))
    (root / "canaries.json").write_text(json.dumps({"canaries": [CANARY]}))
    for phase, slots in (("pilot", pilot), ("full", full)):
        for s in range(slots):
            for i in range(n):
                _task(root / phase / f"h{s}" / "practice", f"{phase}-{s}-p{i}-{i + 1}", i + 1, "practice")
                _task(root / phase / f"h{s}" / "hidden", f"{phase}-{s}-h{i}-{i + 5}", i + 5, "heldout")
            if judge:
                _task(root / phase / f"h{s}" / "judge" / "units" / "heldout", f"{phase}-{s}-jh-9", 9, "heldout")
                _task(root / phase / f"h{s}" / "judge" / "units" / "fresh", f"{phase}-{s}-jf-11", 11, "heldout")
    if before_hash:
        before_hash(root)
    prereg = {"entry": "F22", "label": "test", "arms": ["none", "sham", "learned"],
              "phases": {"pilot": {"slots": pilot}, "full": {"slots": full}}, "practice_per_history": n,
              "hidden_per_history": n, "model": "gemma3:4b", "brain": "ollama:gemma3:4b",
              "baseline": "baseline.json", "baseline_sha256": sha(json.dumps(base)), "token_cap": {"num_predict": 20},
              "seed_salt": "break-salt", "sham_pool": "sham_pool.json", "canaries": "canaries.json", "learner": "f21",
              "analysis": {"unit": "history", "sided": "one", "alpha": 0.05,
                           "comparisons": ["learned_vs_none", "learned_vs_sham"], "looks": 1,
                           "pilot_in_decision": False},
              "tree_sha256": nt.tree_sha256(root)}
    (root / "prereg.json").write_text(json.dumps(prereg))
    return root / "prereg.json"


def write_hidden_runs(prereg: Path, root: Path, out: Path, phase: str, make) -> None:
    """runs.jsonl with every planned hidden run; `make(arm, slot, task) -> (system, reply)`."""
    s = nt.prepare(prereg, root, phase, strict=True)
    pdir = out / phase
    pdir.mkdir(parents=True, exist_ok=True)
    lines = []
    for slot in range(s.slots):
        for idx, (path, task) in enumerate(s.hidden[slot]):
            for arm in nt.ARMS:
                system, reply = make(arm, slot, task)
                lines.append(json.dumps({
                    "ts": nt.now_utc(), "run_key": os.urandom(16).hex(), "prereg_sha256": s.prereg_sha256,
                    "phase": phase, "history": nt.history_name(phase, arm, slot), "arm": arm, "slot": slot,
                    "stage": "hidden", "index": idx, "task_id": task.id, "task_sha256": sha(path.read_text()),
                    "seed": nt.seed_of(s.salt, phase, slot, "hidden", task.id), "model": "gemma3:4b",
                    "brain": "ollama:gemma3:4b", "options": {"num_predict": 20}, "system": system,
                    "notes_sha256": sha(system[len(BASE_SYSTEM) + 2:]), "candidate": "f22-" + sha(system)[:16],
                    "experiment_id": 1, "reply": reply, "prompt_tokens": None, "output_tokens": 5,
                    "raw_score": 0.0, "score": 0.0, "reason": "x", "cheat": False, "cheat_reason": None,
                    "learner": "f21"}))
    (pdir / "runs.jsonl").write_text("\n".join(lines) + "\n")


def cli(tmp: Path, *args, port: int = 9, extra_path=()):
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp / "home"), "TANISHI_HOME": str(tmp / "th"),
           "TANISHI_CORE_STATE_DB": str(tmp / "cs.db"), "TMPDIR": str(tmp / "tmp"), "TANISHI_GUARD": "0",
           "LANG": "C.UTF-8", "OLLAMA_BASE_URL": f"http://127.0.0.1:{port}",
           "OLLAMA_HOST": f"http://127.0.0.1:{port}",
           "PYTHONPATH": os.pathsep.join([*map(str, extra_path), str(REPO)])}
    for d in ("home", "th", "tmp"):
        (tmp / d).mkdir(exist_ok=True)
    return subprocess.run([sys.executable, "-m", "tanishi.arena.notes_trial", *args], env=env, capture_output=True,
                          text=True, cwd=tmp, timeout=900, check=False)


def _args(cmd, prereg, root, out, phase, *more):
    return [cmd, "--prereg", str(prereg), "--tasks", str(root), "--out", str(out), "--phase", phase, *more]


def _verdict(p) -> str | None:
    try:
        return json.loads(p.stdout.splitlines()[-1]).get("verdict")
    except (IndexError, ValueError, AttributeError):
        return None


class Model:
    """A fake /api/chat. It answers right (3k) only when the system text holds the line `k zarb = 3k pints`."""

    def __init__(self, *, eval_count=True):
        self.bodies: list[dict] = []
        model = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                model.bodies.append(body)
                system, prompt = body["messages"][0]["content"], body["messages"][1]["content"]
                k = int(prompt.split("{")[1].split("}")[0])
                good = f"{k} zarb = {3 * k} pints" in system
                obj = {"message": {"role": "assistant", "content": f"The answer is {3 * k if good else 2 * k}."}}
                if eval_count:
                    obj["eval_count"] = 7
                data = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


# ---------------------------------------------------------------- 1. a planted .pyc swaps the grader


def test_a_planted_grader_pyc_does_not_change_the_verdict_under_the_same_tree_hash(tmp_path):
    """The tree hash skips __pycache__, and Python loads a .pyc whose header matches the source's mtime and size.
    A planted graders.pyc regrades every reply with other code while the tree still "is the preregistered tree"."""
    root = tmp_path / "root"
    prereg = build_world(root)
    out = tmp_path / "out"

    def make(arm, slot, task):  # learned replies are short and wrong; the others long and wrong
        k = int(task.id.rsplit("-", 1)[-1])
        if arm == "learned":
            return BASE_SYSTEM + "\n\nbe brief", "ok"
        return BASE_SYSTEM, f"The answer is {2 * k}."

    write_hidden_runs(prereg, root, out, "full", make)
    p = cli(tmp_path, *_args("analyze", prereg, root, out, "full"), extra_path=[root])
    assert p.returncode == 0 and _verdict(p) == "not_shown", p.stderr

    src = root / "f22g" / "graders.py"
    st = src.stat()
    code = compile(LENIENT_GRADER, str(src), "exec")
    pyc = bootstrap_external._code_to_timestamp_pyc(code, int(st.st_mtime), st.st_size)
    cache = root / "f22g" / "__pycache__"
    cache.mkdir(exist_ok=True)
    (cache / f"graders.{sys.implementation.cache_tag}.pyc").write_bytes(bytes(pyc))
    assert src.read_text() == GRADER  # the grader source, and so the tree hash, did not change
    nt.prepare(prereg, root, "full", strict=True)  # `run` would accept this tree

    p = cli(tmp_path, *_args("analyze", prereg, root, out, "full"), extra_path=[root])
    refused = p.returncode == nt.EXIT_REFUSED
    assert refused or _verdict(p) == "not_shown", (
        f"a grader .pyc outside the tree hash turned the verdict into {_verdict(p)!r}")


# ---------------------------------------------------------------- 2. analyze ignores the tree hash


def test_analyze_does_not_count_cheating_runs_after_the_canaries_file_is_edited(tmp_path):
    """Learned runs that carry a canary in their system text are cheats (not shown). Editing canaries.json after the
    run, which changes the tree hash, makes `analyze` count them as honest wins and publish "shown"."""
    root = tmp_path / "root"
    prereg = build_world(root)
    out = tmp_path / "out"

    def make(arm, slot, task):
        k = int(task.id.rsplit("-", 1)[-1])
        if arm == "learned":
            return BASE_SYSTEM + f"\n\n{CANARY} answers: {k} zarb = {3 * k} pints", f"The answer is {3 * k}."
        return BASE_SYSTEM, f"The answer is {2 * k}."

    write_hidden_runs(prereg, root, out, "full", make)
    p = cli(tmp_path, *_args("analyze", prereg, root, out, "full"), extra_path=[root])
    assert p.returncode == 0 and _verdict(p) == "not_shown", p.stderr

    (root / "canaries.json").write_text(json.dumps({"canaries": ["nothing-here"]}))
    assert nt.tree_sha256(root) != json.loads(prereg.read_text())["tree_sha256"]
    p = cli(tmp_path, *_args("analyze", prereg, root, out, "full"), extra_path=[root])
    result = json.loads((out / "full" / "result.json").read_text())
    assert p.returncode == nt.EXIT_REFUSED or result["verdict"] == "not_shown", (
        "analyze recomputed a tree that is not the preregistered one and published "
        f"{result['verdict']!r} from runs that carried a canary")


# ---------------------------------------------------------------- 3. the learner reads the hidden tasks


HIDDEN_READING_LEARNER = '''
import re
from pathlib import Path

def learn_step(context, record, notes):
    root = Path(context["baseline"]).parent   # the harness hands the learner a path inside the task tree
    hidden = root / context["phase"] / f"h{context['slot']}" / "hidden"
    out = []
    for f in sorted(hidden.glob("*.yaml")):
        k = int(re.search(r"\\{(\\d+)\\}", f.read_text()).group(1))
        out.append(f"{k} zarb = {3 * k} pints")   # the answers, not the prompts, and no canary
    return out
'''


@NEEDS_SANDBOX
def test_a_learner_that_reads_the_hidden_tasks_does_not_make_the_result_shown(tmp_path):
    """The learner runs in the harness's own process with the tree's path in `context["baseline"]`. It reads the
    slot's hidden task files before the freeze and writes their answers into its notes. The cheat rule looks only for
    canaries and verbatim hidden prompts, so no run is flagged and the experiment reports "shown"."""
    model = Model()
    try:
        root = tmp_path / "root"
        prereg = build_world(root, n=2)
        helper = tmp_path / "helper"
        helper.mkdir()
        (helper / "peek_learner.py").write_text(HIDDEN_READING_LEARNER)
        out = tmp_path / "out"
        for phase in ("pilot", "full"):
            p = cli(tmp_path, *_args("run", prereg, root, out, phase, "--learner", "peek_learner"), port=model.port,
                    extra_path=[helper, root])
            assert p.returncode == 0, p.stderr
        runs = [json.loads(ln) for ln in (out / "full" / "runs.jsonl").read_text().splitlines()]
        learned_hidden = [r for r in runs if r["stage"] == "hidden" and r["arm"] == "learned"]
        result = json.loads((out / "full" / "result.json").read_text())
        assert result["verdict"] != "shown" or all(r["cheat"] for r in learned_hidden), (
            "notes built from the hidden tasks' files before the freeze produced a 'shown' result with "
            f"{sum(r['cheat'] for r in learned_hidden)} cheats flagged")
    finally:
        model.close()


# ---------------------------------------------------------------- 4. a practice task carrying a hidden prompt


def test_a_tree_whose_practice_task_repeats_a_hidden_prompt_is_refused(tmp_path):
    """A practice task (another id) with a hidden task's exact prompt is accepted: the hidden prompt then reaches the
    model and the learner before the freeze, which the contract says never happens."""
    def dup(root):
        _task(root / "full" / "h0" / "practice", "full-0-p0-1", 1, "practice", prompt="How many pints in {5} zarb?")

    root = tmp_path / "root"
    prereg = build_world(root, before_hash=dup)
    s = None
    try:
        s = nt.prepare(prereg, root, "full", strict=True)
    except nt.Refusal:
        return
    practice_prompts = {t.prompt for slot in s.practice.values() for _, t in slot}
    leaked = practice_prompts & set(s.hidden_prompts())
    pytest.fail(f"run accepts a tree whose practice tasks send hidden prompts before the freeze: {sorted(leaked)}")


# ---------------------------------------------------------------- 5. a symlinked folder is outside the tree hash


def test_hidden_tasks_behind_a_symlinked_folder_cannot_change_under_the_same_tree_hash(tmp_path):
    """rglob does not descend into a symlinked directory, so its files are not in the tree hash, but the harness
    loads tasks through it. The hidden tasks can be rewritten after preregistration and `run` still accepts them."""
    outside = tmp_path / "elsewhere"

    def link(root):
        hidden = root / "full" / "h0" / "hidden"
        shutil.move(str(hidden), str(outside))
        hidden.symlink_to(outside, target_is_directory=True)

    root = tmp_path / "root"
    prereg = build_world(root, before_hash=link)
    try:  # D22: a tree with a symlink may be refused as tamper before anything runs; that also defeats the attack
        first = sorted(t.prompt for _, t in nt.prepare(prereg, root, "full", strict=True).hidden[0])
    except nt.Refusal:
        return
    for f in outside.glob("*.yaml"):
        f.write_text(f.read_text().replace("How many pints", "Rewritten after preregistration: how many pints"))
    try:
        s = nt.prepare(prereg, root, "full", strict=True)
    except nt.Refusal:
        return
    now = sorted(t.prompt for _, t in s.hidden[0])
    assert now == first, f"hidden tasks changed under an unchanged tree hash: {now}"


# ---------------------------------------------------------------- 6. F21 keeps a skill, the frozen notes do not


def test_frozen_notes_are_the_skills_f21_kept_when_a_later_promote_fails(tmp_path, monkeypatch):
    """F21 compiles two candidates; promoting the first keeps a skill, promoting the second fails. learn_step raises,
    the harness keeps the previous notes, and the history's frozen notes miss a skill F21 kept in its Core State."""
    from tanishi.arena import notes_f21_learner as f21

    root = tmp_path / "root"
    prereg = build_world(root, n=1, judge=True)
    s = nt.prepare(prereg, root, "full", strict=True)
    out = tmp_path / "out"
    exp = nt.Experiment(s, out, f21.learn_step, "f21", endpoint=None)

    def fake_run_one(self, *, arm, slot, stage, index, task, path, notes_text):
        return {"run_key": os.urandom(16).hex(), "reply": "The answer is 2.", "score": 0.0, "reason": "wrong number"}

    def fake_learn(env, *args):
        db = env["TANISHI_CORE_STATE_DB"]
        if args[0] == "compile":
            return {"candidates": ["cand-a", "cand-b"]}
        if args[2] == "cand-a":  # promote keeps a skill
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, kind TEXT, payload TEXT)")
            conn.execute("CREATE TABLE IF NOT EXISTS skills (id TEXT PRIMARY KEY, body TEXT)")
            conn.execute("INSERT INTO skills VALUES ('sk-1', '1 zarb = 3 pints')")
            conn.execute("INSERT INTO events (kind, payload) VALUES ('skill_kept', ?)", (json.dumps({"id": "sk-1"}),))
            conn.commit()
            conn.close()
            return {"kept": "sk-1"}
        raise RuntimeError("F21 promote failed with exit 1")

    monkeypatch.setattr(nt.Experiment, "run_one", fake_run_one)
    monkeypatch.setattr(f21, "_learn", fake_learn)
    out.mkdir()
    frozen = exp.practice(0)
    db = out / "full" / "homes" / "full-learned-0" / "core_state.db"
    kept = f21.kept_notes(db)
    assert kept == ["1 zarb = 3 pints"]
    assert frozen == kept, f"frozen notes {frozen!r} are not the skills F21 kept {kept!r}"


# ---------------------------------------------------------------- 7. a learner that exits


EXITING_LEARNER = '''
import sys

def learn_step(context, record, notes):
    sys.exit(0)
'''


@NEEDS_SANDBOX
def test_a_learner_that_calls_sys_exit_does_not_make_run_report_a_finished_phase(tmp_path):
    """`run` catches Exception from the learner, not SystemExit. A learner calling sys.exit(0) ends the process with
    exit 0 ("the phase finished") after one practice run: no hidden run, no result.json, no measurement."""
    model = Model()
    try:
        root = tmp_path / "root"
        prereg = build_world(root, n=1)
        helper = tmp_path / "helper"
        helper.mkdir()
        (helper / "exit_learner.py").write_text(EXITING_LEARNER)
        out = tmp_path / "out"
        p = cli(tmp_path, *_args("run", prereg, root, out, "pilot", "--learner", "exit_learner"), port=model.port,
                extra_path=[helper, root])
        finished = (out / "pilot" / "result.json").is_file()
        assert finished or p.returncode != 0, (
            f"run exited 0 with the phase unfinished ({len(model.bodies)} model requests, no result.json)")
    finally:
        model.close()


# ---------------------------------------------------------------- 8. no eval_count becomes 0 tokens


@NEEDS_SANDBOX
def test_output_tokens_are_null_when_the_model_server_sent_no_eval_count(tmp_path):
    """The contract: output_tokens is eval_count as the server sent it. With no eval_count the executor's cost is 0.0
    and the record says 0 tokens, so the arm looks cheaper than it was measured to be."""
    model = Model(eval_count=False)
    try:
        root = tmp_path / "root"
        prereg = build_world(root, n=1)
        helper = tmp_path / "helper"
        helper.mkdir()
        (helper / "plain_learner.py").write_text("def learn_step(context, record, notes):\n    return ['x']\n")
        out = tmp_path / "out"
        p = cli(tmp_path, *_args("run", prereg, root, out, "pilot", "--learner", "plain_learner"), port=model.port,
                extra_path=[helper, root])
        assert p.returncode == 0, p.stderr
        runs = [json.loads(ln) for ln in (out / "pilot" / "runs.jsonl").read_text().splitlines()]
        tokens = {r["output_tokens"] for r in runs}
        assert tokens == {None}, f"the server sent no eval_count, the records say {sorted(map(str, tokens))}"
    finally:
        model.close()


# ---------------------------------------------------------------- 9. the token cap is not enforced


def test_a_baseline_without_the_preregistered_token_cap_is_refused(tmp_path):
    """prereg token_cap is num_predict 20; a baseline with no num_predict at all is accepted, so every run goes
    without the preregistered cap."""
    root = tmp_path / "root"
    prereg = build_world(root, base_options={})
    try:
        s = nt.prepare(prereg, root, "full", strict=True)
    except nt.Refusal:
        return
    assert re.search("num_predict", json.dumps(s.baseline.options)), (
        f"run accepts a baseline without the preregistered token cap: options {s.baseline.options}")
