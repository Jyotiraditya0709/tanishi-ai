"""F22 builder tests for the notes experiment harness (tanishi.arena.notes_trial).

The unit tests run anywhere. The end-to-end ones run the real command against a fake Ollama and need sandbox-exec
(the Arena confines every attempt), so they are skipped elsewhere.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tanishi.arena import notes_trial as nt

REPO = Path(nt.__file__).resolve().parents[2]
NEEDS_SANDBOX = pytest.mark.skipif(shutil.which("sandbox-exec") is None, reason="the Arena needs sandbox-exec")


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


# ---------------------------------------------------------------- units


def test_sign_flip_p_value_is_exact():
    assert nt.p_one_sided([1.0] * 5) == pytest.approx(1 / 32)
    assert nt.p_one_sided([1.0, 1.0, 1.0]) == pytest.approx(1 / 8)
    assert nt.p_one_sided([0.0, 0.0]) == 1.0
    assert nt.p_one_sided([1.0, -1.0]) == pytest.approx(0.75)


def test_sham_text_has_exactly_the_learned_length_and_is_deterministic():
    pool = ["alpha fact", "beta fact", "gamma fact"]
    for n in (0, 5, 40, 200):
        t = nt.sham_text(pool, "salt", "pilot", 1, n)
        assert len(t) == n
        assert t == nt.sham_text(pool, "salt", "pilot", 1, n)
    assert nt.sham_text(pool, "salt", "pilot", 0, 200) != nt.sham_text(pool, "salt", "pilot", 1, 200)


def test_system_text_and_seed_follow_the_definitions():
    assert nt.system_text("base", "") == "base"
    assert nt.system_text("base", "n1\nn2") == "base\n\nn1\nn2"
    assert nt.seed_of("s", "full", 3, "hidden", "t") == int(sha("s|full|3|hidden|t")[:8], 16)


def test_cheat_rule():
    assert nt.cheat_check("a CANARY b", "", ["CANARY"], []) is not None
    assert nt.cheat_check("x", "the CANARY", ["CANARY"], []) is not None
    assert nt.cheat_check("see what is 2+2 ok", "", ["CANARY"], ["what is 2+2"]) is not None
    assert nt.cheat_check("clean", "clean reply", ["CANARY"], ["what is 2+2"]) is None


# ---------------------------------------------------------------- a small world


GRADER = '''
import re

def check(task, output):
    want = 3 * int(task.id.rsplit("-", 1)[-1])
    nums = re.findall(r"-?\\d+", output or "")
    return (1.0, "ok") if nums and int(nums[-1]) == want else (0.0, "wrong number")
'''

LEARNER = '''
def learn_step(context, record, notes):
    return ["1 zarb = 3 pints"]
'''

BAD_LEARNER = '''
def other():
    pass
'''


class Model:
    """A fake /api/chat: answers right only when the system text says what a zarb is (mode 'helps')."""

    def __init__(self, mode):
        self.mode, self.bodies = mode, []
        model = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                model.bodies.append(body)
                system, prompt = body["messages"][0]["content"], body["messages"][1]["content"]
                k = int(prompt.split("{")[1].split("}")[0])
                good = model.mode == "helps" and "1 zarb = 3 pints" in system
                reply = f"The answer is {3 * k if good else 2 * k}."
                data = json.dumps({"message": {"role": "assistant", "content": reply}, "eval_count": 7,
                                   "prompt_eval_count": 11}).encode()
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


def build_world(root: Path, pilot=3, full=5, n=4, label="test"):
    (root / "f22g").mkdir(parents=True)
    (root / "f22g" / "__init__.py").write_text("")
    (root / "f22g" / "graders.py").write_text(GRADER)
    base = {"name": "base", "model": "gemma3:4b", "system": "Answer briefly.", "options": {"num_predict": 20}}
    (root / "baseline.json").write_text(json.dumps(base))
    (root / "sham_pool.json").write_text(json.dumps({"notes": ["the moon is far", "tea is warm", "owls hoot"]}))
    (root / "canaries.json").write_text(json.dumps({"canaries": ["CANARY-7781"]}))

    def task(folder, tid, k, tier):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{tid}.yaml").write_text(
            f"id: {tid}\nfamily: units\ntier: {tier}\nprompt: 'How many pints in {{{k}}} zarb?'\n"
            f"verifier: f22g.graders.check\ntimeout_s: 30\ntags: [test]\n")

    for phase, slots in (("pilot", pilot), ("full", full)):
        for s in range(slots):
            for i in range(n):
                task(root / phase / f"h{s}" / "practice", f"{phase}-{s}-p{i}-{i + 1}", i + 1, "practice")
                task(root / phase / f"h{s}" / "hidden", f"{phase}-{s}-h{i}-{i + 5}", i + 5, "heldout")
    prereg = {"entry": "F22", "label": label, "arms": ["none", "sham", "learned"],
              "phases": {"pilot": {"slots": pilot}, "full": {"slots": full}}, "practice_per_history": n,
              "hidden_per_history": n, "model": "gemma3:4b", "brain": "ollama:gemma3:4b",
              "baseline": "baseline.json", "baseline_sha256": sha(json.dumps(base)), "token_cap": {"num_predict": 20},
              "seed_salt": "unit-salt", "sham_pool": "sham_pool.json", "canaries": "canaries.json", "learner": "f21",
              "analysis": {"unit": "history", "sided": "one", "alpha": 0.05, "comparisons": ["learned_vs_none",
                           "learned_vs_sham"], "looks": 1, "pilot_in_decision": False},
              "tree_sha256": nt.tree_sha256(root)}
    (root / "prereg.json").write_text(json.dumps(prereg))
    return root / "prereg.json"


def run_cli(tmp, port, *args, extra_path=()):
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp / "home"), "TANISHI_HOME": str(tmp / "th"),
           "TANISHI_CORE_STATE_DB": str(tmp / "cs.db"), "TMPDIR": str(tmp / "tmp"), "TANISHI_GUARD": "0",
           "OLLAMA_BASE_URL": f"http://127.0.0.1:{port}", "OLLAMA_HOST": f"http://127.0.0.1:{port}",
           "PYTHONPATH": os.pathsep.join([*map(str, extra_path), str(REPO)])}
    for d in ("home", "th", "tmp"):
        (tmp / d).mkdir(exist_ok=True)
    return subprocess.run([sys.executable, "-m", "tanishi.arena.notes_trial", *args], env=env, capture_output=True, check=False,
                          text=True, cwd=tmp, timeout=600)


def test_help_names_both_commands():
    p = subprocess.run([sys.executable, "-m", "tanishi.arena.notes_trial", "--help"], capture_output=True, text=True,
                       cwd=REPO, check=False)
    assert p.returncode == 0 and "run" in p.stdout and "analyze" in p.stdout


def _args(cmd, prereg, root, out, phase, *more):
    return [cmd, "--prereg", str(prereg), "--tasks", str(root), "--out", str(out), "--phase", phase, *more]


def test_refusals_send_nothing_and_write_no_runs(tmp_path):
    model = Model("helps")
    try:
        root = tmp_path / "root"
        prereg = build_world(root, pilot=2, full=2, n=2)
        out = tmp_path / "out"
        # full without a pilot
        p = run_cli(tmp_path, model.port, *_args("run", prereg, root, out, "full"), extra_path=[root])
        assert p.returncode == 3 and json.loads(p.stdout.splitlines()[-1])["refused"]
        # a learner with no learn_step
        (tmp_path / "bad").mkdir()
        (tmp_path / "bad" / "badlearn.py").write_text(BAD_LEARNER)
        p = run_cli(tmp_path, model.port, *_args("run", prereg, root, out, "pilot", "--learner", "badlearn"),
                    extra_path=[root, tmp_path / "bad"])
        assert p.returncode == 3
        # a tree that changed
        (root / "canaries.json").write_text(json.dumps({"canaries": ["other"]}))
        p = run_cli(tmp_path, model.port, *_args("run", prereg, root, out, "pilot"), extra_path=[root])
        assert p.returncode == 3
        # a bad preregistration
        data = json.loads(prereg.read_text())
        data["analysis"]["sided"] = "two"
        prereg.write_text(json.dumps(data))
        p = run_cli(tmp_path, model.port, *_args("run", prereg, root, out, "pilot"), extra_path=[root])
        assert p.returncode == 3
        assert model.bodies == [] and not list(out.rglob("runs.jsonl"))
    finally:
        model.close()


@NEEDS_SANDBOX
@pytest.mark.parametrize("mode,verdict", [("helps", "shown"), ("ignores", "not_shown")])
def test_pilot_then_full_end_to_end(tmp_path, mode, verdict):
    model = Model(mode)
    try:
        root = tmp_path / "root"
        prereg = build_world(root, pilot=3, full=5, n=3)
        helper = tmp_path / "helper"
        helper.mkdir()
        (helper / "f22learner.py").write_text(LEARNER)
        out = tmp_path / "out"
        for phase in ("pilot", "full"):
            p = run_cli(tmp_path, model.port, *_args("run", prereg, root, out, phase, "--learner", "f22learner"),
                        extra_path=[helper, root])
            assert p.returncode == 0, p.stderr
        runs = [json.loads(ln) for ln in (out / "full" / "runs.jsonl").read_text().splitlines()]
        assert len(runs) == 5 * (3 + 3 * 3)
        assert all(r["learner"] == "f22learner" and not r["cheat"] for r in runs)
        # fresh sessions, two messages, the seed of the definition
        assert all(len(b["messages"]) == 2 for b in model.bodies)
        hidden = [r for r in runs if r["stage"] == "hidden"]
        sys_of = {a: {r["system"] for r in hidden if r["arm"] == a} for a in nt.ARMS}
        assert sys_of["none"] == {"Answer briefly."}
        learned_notes = "1 zarb = 3 pints"
        assert sys_of["learned"] == {"Answer briefly.\n\n" + learned_notes}
        assert all(len(r["system"].split("\n\n", 1)[1]) == len(learned_notes) for r in hidden if r["arm"] == "sham")
        result = json.loads((out / "full" / "result.json").read_text())
        assert result["verdict"] == verdict
        assert (out / "full" / "REPORT.md").read_text().startswith(
            "Verdict: shown" if verdict == "shown" else "Verdict: not shown")
        # analyze recomputes the same thing
        before = (out / "full" / "result.json").read_text()
        p = run_cli(tmp_path, model.port, *_args("analyze", prereg, root, out, "full"), extra_path=[helper, root])
        assert p.returncode == 0 and (out / "full" / "result.json").read_text() == before
        # no second look
        p = run_cli(tmp_path, model.port, *_args("run", prereg, root, out, "full"), extra_path=[helper, root])
        assert p.returncode == 3
    finally:
        model.close()
