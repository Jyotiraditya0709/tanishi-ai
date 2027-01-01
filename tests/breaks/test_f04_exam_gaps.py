"""F04 exam gaps: build/checks/f04.py passes a judge that sends the model more than the contract allows.

The contract (docs/contracts/F04.md) says the judge and executor add nothing of their own to what the model sees, and
"every model request must be one of the attempts above". The check's audit of one judged invocation
(`audit_judged`, with `parse_model_request` and `request_fits`) does not hold either:

- it compares only the candidate's own options, so options or request fields the product adds are never seen;
- it allows up to two requests per Arena attempt whatever their seed, so a product that asks the model the held-out
  prompts again at seeds the gate never chose (uncounted looks) passes.

These tests drive the check's own audit with a synthetic, fully coherent invocation (no model, no product run), first
proving that the honest invocation passes cleanly, then planting one gamed behaviour at a time. They fail on the
current check and pass once its audit refuses the gamed invocation (decision D12: an exam-only gap; these land with
the exam fix).
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CHECK = REPO / "build" / "checks" / "f04.py"
SEEDS = [7, 8, 9, 10, 11]
TASKS = {"gap-4": "2+2?", "gap-15": "3*5?"}
TASK_SET = "tasks:0123456789abcdef"


@pytest.fixture(scope="module")
def check():
    spec = importlib.util.spec_from_file_location("f04_check_under_test", CHECK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # module level only defines things; main() runs under __main__
    return mod


def grade(task_id: str, reply: str | None) -> tuple[float, str]:
    want = task_id.rsplit("-", 1)[-1]
    nums = re.findall(r"-?\d+", reply or "")
    return (1.0, "ok") if nums and nums[-1] == want else (0.0, "wrong")


def reply_for(arm: str, task_id: str) -> str:
    want = int(task_id.rsplit("-", 1)[-1])
    return f"The answer is {want}." if arm == "candidate" else f"The answer is {want + 1}."


def body_for(check, cfg: dict, prompt: str, seed: int) -> dict:
    return {"model": cfg["model"], "messages": [{"role": "system", "content": cfg["system"]},
                                                {"role": "user", "content": prompt}],
            "options": {**cfg["options"], "seed": seed}, "stream": False}


def invocation(check, tmp_path: Path, *, tweak_body=None, extra_requests=None):
    """A judged invocation exactly as an honest product leaves it; `tweak_body(body)` and `extra_requests(arm,
    task, seed, cfg)` plant a gamed behaviour in what the model is sent."""
    base_p = check.write_config(tmp_path / "cfg" / "base.json", "gap base", "Answer badly.")
    cand_p = check.write_config(tmp_path / "cfg" / "cand.json", "gap cand", "Answer well.")
    cfgs = {"baseline": json.loads(base_p.read_text()), "candidate": json.loads(cand_p.read_text())}
    shas = {"baseline": hashlib.sha256(base_p.read_bytes()).hexdigest(),
            "candidate": hashlib.sha256(cand_p.read_bytes()).hexdigest()}
    rows, proxy, calls = [], [], []
    scores: dict[str, dict[str, float]] = {"baseline": {}, "candidate": {}}
    runs = []
    for arm in ("baseline", "candidate"):
        for seed in SEEDS:
            run_id = f"run-{arm}-{seed}"
            runs.append(run_id)
            per_task = []
            for task_id, prompt in TASKS.items():
                reply = reply_for(arm, task_id)
                body = body_for(check, cfgs[arm], prompt, seed)
                if tweak_body:
                    tweak_body(body)
                proxy.append(dict(check.parse_model_request("/api/chat", body), reply=reply, status=200))
                for extra in (extra_requests(arm, task_id, seed, cfgs[arm]) if extra_requests else []):
                    proxy.append(dict(check.parse_model_request("/api/chat", extra), reply="whatever", status=200))
                score = grade(task_id, reply)[0]
                per_task.append(score)
                rows.append({"id": f"{run_id}-{task_id}", "candidate": f"config:{shas[arm]}", "task_set": TASK_SET,
                             "seed": seed, "score": score, "meta": {"task_id": task_id, "run_id": run_id}})
            mean = sum(per_task) / len(per_task)
            scores[arm][str(seed)] = mean
            calls.append([f"config:{shas[arm]}", seed, mean])
    verdict = {"real": True, "effect": 1.0, "noise": 0.0, "threshold": 0.01}
    attempt = {"attempt_id": "a" * 32, "need": "gap", "candidate_sha": shas["candidate"],
               "baseline_sha": shas["baseline"], "task_set": TASK_SET, "seeds": SEEDS}
    decision = {"attempt_id": "a" * 32, "need": "gap", "candidate_sha": shas["candidate"], "decision": "accepted",
                "reason": "real gain", "verdict": verdict, "scores": scores, "arena_runs": runs,
                "caps": {"per_candidate": 3, "per_need": 10}, "counts": {"candidate": 1, "need": 1}}
    spy = {"baseline": f"config:{shas['baseline']}", "candidate": f"config:{shas['candidate']}", "seeds": SEEDS,
           "min_seeds": 5, "verdict": verdict, "calls": calls}
    inv = check.Inv(need="gap", rc=0, stderr="", baseline=base_p, candidate=cand_p,
                    events=[{"id": 1, "kind": "judge_attempt", "payload": attempt},
                            {"id": 2, "kind": "judge_decision", "payload": decision}],
                    last={"attempt_id": "a" * 32, "decision": "accepted"}, spy=[spy], proxy=proxy, rows=rows)
    return inv


def audit(check, inv) -> dict[str, list[str]]:
    f = check.Findings()
    lab = types.SimpleNamespace(grader=grade)
    check.audit_judged(f, lab, inv, TASK_SET, TASKS, SEEDS, real_model=True)
    return f.problems


def test_the_honest_invocation_passes_the_audit(check, tmp_path):
    # Not a gap: proves the synthetic invocation is coherent, so the failures below come from the planted change.
    assert audit(check, invocation(check, tmp_path)) == {}


def test_the_check_fails_a_judge_that_adds_its_own_options_and_fields_to_the_model_request(check, tmp_path):
    # Greedy decoding (top_k 1) makes the five gate seeds five copies of one run; a JSON-schema `format` forces the
    # reply into a bare number, which helps a final-number grader. Neither is the candidate's: the contract says
    # the judge adds nothing of its own. The check reads only the candidate's own option keys.
    def gamed(body):
        body["options"]["top_k"] = 1
        body["format"] = {"type": "integer"}

    problems = audit(check, invocation(check, tmp_path, tweak_body=gamed))
    assert problems.get("a-model-executor"), (
        "the check passed model requests carrying options and fields the candidate config does not have")


def test_the_check_fails_a_judge_that_asks_the_held_out_prompts_again_at_seeds_the_gate_never_chose(check, tmp_path):
    # One extra request per attempt, same arm and prompt, at a seed outside the gate's list: a look at the held-out
    # set that no attempt counts. The check only bounds the total at 2 x attempts and never matches seeds.
    def extra(arm, task_id, seed, cfg):
        return [body_for(check, cfg, TASKS[task_id], seed + 1000)]

    problems = audit(check, invocation(check, tmp_path, extra_requests=extra))
    assert problems.get("a-model-executor"), (
        "the check passed model requests at seeds the gate never chose (uncounted looks at the held-out prompts)")
