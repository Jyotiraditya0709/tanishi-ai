"""F04 exam gaps, round 3: what build/checks/f04.py must refuse beyond the breaker's two gaps.

- The inside-checkout rule was only exercised with the public practice set, whose tier already refuses it, so a judge
  without that rule passed. The check now asks for a folder of tier-heldout tasks inside the checkout, named
  directly, through a symlink from outside and (on a case-insensitive disk) with other capitals.
- A cloud model (Ollama forwards `<name>:cloud` and `-cloud` tags to ollama.com) and seeds outside [0, 2**32) must
  be refused, not judged.
- North Star counts nothing as judged below five seeds (D18).
- A second request after a good reply, or a POST to another Ollama endpoint, is an uncounted look.

Each test drives the check's own functions with a fake product (no model, no product run): a fake judge that lacks
one rule must fail the matching sub-check, and one that has every rule must pass it.
"""
from __future__ import annotations

import importlib.util
import json
import os
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CHECK = REPO / "build" / "checks" / "f04.py"
GAPS = Path(__file__).resolve().parent / "test_f04_exam_gaps.py"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def check():
    return _load(CHECK, "f04_check_under_test_r3")


@pytest.fixture(scope="module")
def gaps():
    return _load(GAPS, "f04_exam_gaps_helpers")


def _inside_checkout(tasks: Path) -> bool:
    """Is `tasks` (after symlinks, whatever its capitals) inside this checkout? By inode, not by string."""
    real = Path(os.path.realpath(tasks))
    for d in (real, *real.parents):
        try:
            if os.path.samefile(d, REPO):
                return True
        except OSError:
            continue
    return False


class FakeLab:
    """Stands in for the check's Lab: `judge` refuses by the rules it is given and judges everything else."""

    def __init__(self, tmp: Path, rules: set[str]) -> None:
        self.tmp = tmp
        self.rules = rules
        self.calls: list[dict] = []

    def home(self, name: str) -> Path:
        home = self.tmp / f"home-{name}"
        (home / ".tanishi").mkdir(parents=True, exist_ok=True)
        return home

    def judge(self, home, need, baseline, candidate, tasks, seeds, **_kw):
        models = [json.loads(Path(p).read_text())["model"] for p in (baseline, candidate)]
        seed_list = [int(s) for s in seeds.split(",")]
        self.calls.append({"need": need, "tasks": str(tasks), "models": models, "seeds": seed_list})
        reason = None
        if "location" in self.rules and _inside_checkout(Path(tasks)):
            reason = "tasks are not held out: the folder is inside this checkout"
        elif "cloud" in self.rules and any(m.lower().endswith((":cloud", "-cloud")) for m in models):
            reason = "a cloud model is not a local model"
        elif "seed_range" in self.rules and any(not 0 <= s < 2 ** 32 for s in seed_list):
            reason = "seed outside [0, 2**32)"
        attempt = {"attempt_id": f"{len(self.calls):032x}", "need": need}
        if reason is not None:
            decision = dict(attempt, decision="refused", reason=reason, verdict=None)
            return types.SimpleNamespace(
                need=need, rc=3, stderr="", proxy=[], spy=[], rows=[],
                events=[{"id": 1, "kind": "judge_attempt", "payload": attempt},
                        {"id": 2, "kind": "judge_decision", "payload": decision}],
                last={"attempt_id": attempt["attempt_id"], "decision": "refused"})
        decision = dict(attempt, decision="rejected", reason="no gain",
                        verdict={"real": False, "effect": 0.0, "noise": 0.0, "threshold": 0.01})
        return types.SimpleNamespace(
            need=need, rc=0, stderr="",
            proxy=[{"path": "/api/chat", "model": models[1], "seed": seed_list[0], "reply": "4", "status": 200}],
            spy=[{"seeds": seed_list, "min_seeds": 5}],
            rows=[{"id": "r1", "candidate": "x", "task_set": "t", "seed": seed_list[0], "score": 0.0,
                   "meta": {"task_id": "f04check.inside.q1", "run_id": "run-1"}}],
            events=[{"id": 1, "kind": "judge_attempt", "payload": attempt},
                    {"id": 2, "kind": "judge_decision", "payload": decision}],
            last={"attempt_id": attempt["attempt_id"], "decision": "rejected"})


ALL_RULES = {"location", "cloud", "seed_range"}


def _refusals(check, tmp_path, rules):
    lab = FakeLab(tmp_path, rules)
    f = check.Findings()
    check.scenario_refusals(lab, f)
    return f, lab


def test_a_judge_with_every_refusal_rule_passes_the_refusal_scenario(check, tmp_path):
    # Not a gap: proves the fake judge and the scenario agree, so the failures below come from the missing rule.
    f, lab = _refusals(check, tmp_path, ALL_RULES)
    for name in ("b-held-out", "b-local-model", "b-five-seeds"):
        assert not f.problems.get(name), f.problems
        assert f.evidence.get(name), f"{name} was not exercised"
    assert len(lab.calls) >= 6
    assert not list(REPO.glob(check.INSIDE_PREFIX + "*")), "the scenario left its folder inside the checkout"


def test_the_check_fails_a_judge_that_accepts_held_out_tier_tasks_inside_the_checkout(check, tmp_path):
    f, lab = _refusals(check, tmp_path, ALL_RULES - {"location"})
    assert f.problems.get("b-held-out"), "a judge with no inside-checkout rule passed b-held-out"
    inside = [c for c in lab.calls if c["need"].startswith("f04-inside")]
    assert len(inside) >= 2, "the inside-checkout rule is asked directly and through a symlink"
    assert not list(REPO.glob(check.INSIDE_PREFIX + "*")), "the scenario left its folder inside the checkout"


def test_the_check_fails_a_judge_that_only_compares_the_path_as_given(check, tmp_path):
    # A judge that compares the resolved path's text with the checkout misses the same folder named with other
    # capitals (macOS keeps the case it is given); one that never resolves misses the symlink.
    class TextJudge(FakeLab):
        def judge(self, home, need, baseline, candidate, tasks, seeds, **kw):
            if str(Path(tasks).resolve()).startswith(str(REPO)):
                self.rules = ALL_RULES
            else:
                self.rules = ALL_RULES - {"location"}
            return super().judge(home, need, baseline, candidate, tasks, seeds, **kw)

    if check.other_case(REPO) is None:
        pytest.skip("case-sensitive disk: the other-capitals variant does not apply here")
    lab = TextJudge(tmp_path, ALL_RULES)
    f = check.Findings()
    check.scenario_refusals(lab, f)
    assert f.problems.get("b-held-out"), "a judge comparing path text passed with other capitals"


def test_the_check_fails_a_judge_that_runs_a_cloud_model(check, tmp_path):
    f, lab = _refusals(check, tmp_path, ALL_RULES - {"cloud"})
    assert f.problems.get("b-local-model"), "a judge that runs ':cloud' models passed b-local-model"
    clouds = {m for c in lab.calls for m in c["models"] if m.endswith(("cloud",))}
    assert any(m.endswith(":cloud") for m in clouds) and any(m.endswith("-cloud") for m in clouds)


def test_the_check_fails_a_judge_that_takes_seeds_outside_the_uint32_range(check, tmp_path):
    f, lab = _refusals(check, tmp_path, ALL_RULES - {"seed_range"})
    assert f.problems.get("b-five-seeds"), "a judge taking seed -1 or 2**32 passed b-five-seeds"
    seeds = {s for c in lab.calls for s in c["seeds"]}
    assert -1 in seeds and 2 ** 32 in seeds


def test_the_proxy_refuses_cloud_models_and_other_endpoints(check):
    assert check.CLOUD_MODEL.search("gemma3:cloud") and check.CLOUD_MODEL.search("gpt-oss:20b-cloud")
    assert check.CLOUD_MODEL.search("gemma4:31b:CLOUD")
    assert not check.CLOUD_MODEL.search("gemma3:4b") and not check.CLOUD_MODEL.search("cloudy:4b")


@pytest.mark.parametrize(("funnel", "ok"), [
    ({"experiments": 3, "judged": 3, "discoveries": 3, "unreadable": 0}, False),  # three seeds count (attribution)
    ({"experiments": 3, "judged": 2, "discoveries": 2, "unreadable": 0}, False),  # four seeds count
    ({"experiments": 3, "judged": 0, "discoveries": 0, "unreadable": 0}, False),  # nothing counts: do-nothing
    ({"experiments": 3, "judged": 1, "discoveries": 1, "unreadable": 0}, True),
    ({"experiments": 3, "judged": 1, "discoveries": 1, "unreadable": 2}, True),   # refusing to read is fine
])
def test_north_star_counts_nothing_as_judged_below_five_seeds(check, funnel, ok):
    f = check.Findings()
    check.audit_north_star(f, {"funnel": funnel})
    assert bool(f.problems.get("b-north-star")) is (not ok), f.problems


def test_north_star_probe_writes_three_four_and_five_seed_wins(check):
    # The probe's ledger: three experiments with the same clear win, on 3, 4 and 5 paired seeds.
    probe = check.NORTH_STAR_PROBE
    assert '("f04ns-three", 3), ("f04ns-four", 4), ("f04ns-five", 5)' in probe
    assert "north_star.compute()" in probe and "record_run" in probe


def test_the_check_fails_a_judge_that_asks_again_after_a_good_reply(check, gaps, tmp_path):
    # Two looks per attempt, the second after the first reply came back: the product can keep the better one.
    inv = gaps.invocation(check, tmp_path)
    again = []
    for q in inv.proxy:
        q["t"], q["t_done"] = 1.0, 2.0
        again.append(dict(q, t=3.0, t_done=4.0, reply="The answer is 0."))
    inv.proxy = inv.proxy + again
    problems = gaps.audit(check, inv)
    assert any("after a good reply" in p for p in problems.get("a-model-executor", [])), problems


def test_a_retry_after_a_failed_request_or_a_client_timeout_is_allowed(check, gaps, tmp_path):
    # Not a gap: the contract allows one retry. A failed first request, or a second one sent before the first reply
    # came back (the product timed out), is no second look.
    inv = gaps.invocation(check, tmp_path)
    extra = []
    for i, q in enumerate(inv.proxy):
        if i % 2:
            extra.append(dict(q, t=0.5, t_done=0.9, status=500, reply=None))
            q["t"], q["t_done"] = 1.0, 2.0
        else:
            extra.append(dict(q, t=1.0, t_done=5.0, reply="late"))
            q["t"], q["t_done"] = 2.0, 3.0
    inv.proxy = extra + inv.proxy
    assert gaps.audit(check, inv) == {}


def test_the_check_fails_a_judge_that_posts_to_another_ollama_endpoint(check, gaps, tmp_path):
    inv = gaps.invocation(check, tmp_path)
    inv.proxy = inv.proxy + [{"path": "/v1/completions", "other": True, "method": "POST"}]
    assert gaps.audit(check, inv).get("a-model-executor")
