"""F06 verify details (tanishi.publisher.verify): each documented check, one altered field at a time, with the exact
problem list verify reports.

One throwaway base repo with a bare origin, a working clone with one published receipt, and verify called in-process
on that clone. An altered receipt is written over the published file on disk (verify reads the working tree's
receipts), so the history holds it once. No network, no model.
"""
from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tanishi.publisher import publish, verify
from tanishi.publisher.verify import DEFAULT_BASE, Result

REPO_ROOT = Path(__file__).resolve().parents[2]
SEEDS = [41, 17, 1, 5, 33]  # 1 is here so a seed of `true` compares equal to it
MODEL = {"name": "gemma3:4b", "digest": "sha256:" + "12" * 32}
GATE = ["tanishi/observability/attribution.py", "tanishi/observability/causal.py"]


@pytest.fixture(autouse=True)
def _git_env(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home" / ".tanishi"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "test@example.invalid")


def g(cwd: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=False)
    assert p.returncode == 0, f"git {' '.join(args)}: {p.stderr}"
    return p.stdout.strip()


class World:
    def __init__(self, tmp: Path, gain: float) -> None:
        tmp.mkdir(parents=True, exist_ok=True)
        seed = tmp / "seed"
        for rel in GATE:
            (seed / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(REPO_ROOT / rel, seed / rel)
        (seed / "build/exams").mkdir(parents=True)
        (seed / "build/exams/FV1-check.py").write_text("print('exam')\n")
        (seed / "build/exams/FV1-tasks.jsonl").write_text('{"task": 1}\n')
        manifest = {"entry": "FV1", "exam": ["build/exams/FV1-check.py"],
                    "task_set": ["build/exams/FV1-tasks.jsonl"], "seeds": SEEDS, "model": MODEL}
        (seed / "build/exams/FV1.json").write_text(json.dumps(manifest))
        (seed / "app.txt").write_text("v0\n")
        g(tmp, "init", "-q", "-b", "main", str(seed))
        g(seed, "add", "-A")
        g(seed, "commit", "-q", "-m", "base")
        self.seed = seed
        origin = tmp / "origin.git"
        g(tmp, "clone", "-q", "--bare", str(seed), str(origin))
        self.work = tmp / "work"
        g(tmp, "clone", "-q", str(origin), str(self.work))
        g(self.work, "checkout", "-q", "-b", "agent/fv1")
        self.base = g(self.work, "rev-parse", "origin/main")
        (self.work / "app.txt").write_text("v1\n")
        g(self.work, "commit", "-q", "-am", "candidate")
        self.cand = g(self.work, "rev-parse", "HEAD")
        base = self.base
        path = Path(publish(repo=self.work, entry="FV1", model=MODEL,
                            run_fn=lambda arm, s: 0.5 + (s % 7) * 0.001 + (0.0 if arm == base else gain)))
        self.rel = path.resolve().relative_to(self.work.resolve()).as_posix()
        self.raw = (self.work / self.rel).read_bytes()
        self.receipt = json.loads(self.raw)

    def problems(self, receipt=None, raw: bytes | None = None) -> list[str]:
        data = raw if raw is not None else json.dumps(receipt).encode()
        (self.work / self.rel).write_bytes(data)
        try:
            return verify(self.rel, repo=self.work).problems
        finally:
            (self.work / self.rel).write_bytes(self.raw)

    def altered(self, **changes):
        r = copy.deepcopy(self.receipt)
        r.update(changes)
        return r

    def commit(self, files: dict[str, str]) -> str:
        for rel, text in files.items():
            (self.work / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.work / rel).write_text(text)
        g(self.work, "add", "-A")
        g(self.work, "commit", "-q", "-m", "more")
        return g(self.work, "rev-parse", "HEAD")


@pytest.fixture
def acc(tmp_path):
    return World(tmp_path / "acc", 0.2)


@pytest.fixture
def rej(tmp_path):
    return World(tmp_path / "rej", 0.0)


def test_default_base_and_result():
    assert DEFAULT_BASE == "origin/main"
    assert Result("x").ok and not Result("x", ["p"]).ok and Result("x").data is None


def test_the_genuine_receipt_verifies(acc):
    res = verify(acc.rel, repo=acc.work)
    assert res.ok, res.problems
    assert res.receipt == acc.rel and res.data == acc.receipt and acc.receipt["decision"] == "accepted"


def test_an_absolute_receipt_path_and_another_cwd(acc, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    assert verify(acc.work / acc.rel, repo=acc.work).ok
    assert verify(acc.rel, repo=acc.work).ok


def test_a_receipt_outside_receipts_is_checked_into_the_history(acc):
    (acc.work / "elsewhere.json").write_bytes(acc.raw)
    (acc.work / acc.rel).unlink()
    try:
        assert verify("elsewhere.json", repo=acc.work).ok
    finally:
        (acc.work / acc.rel).write_bytes(acc.raw)
    # With the original still under receipts/, the same attempt appears twice.
    problems = verify("elsewhere.json", repo=acc.work).problems
    assert len(problems) == 1 and "appears twice" in problems[0]


def test_missing_file_and_non_git_folder_are_problems_not_crashes(acc, tmp_path):
    assert verify("receipts/none.json", repo=acc.work).problems
    (tmp_path / "plain").mkdir()
    (tmp_path / "plain" / "r.json").write_bytes(acc.raw)
    assert verify("r.json", repo=tmp_path / "plain").problems


def test_a_json_value_that_is_not_an_object(acc):
    assert acc.problems(raw=b"[1, 2]") == ["the receipt is not a JSON object"]


def test_schema(acc):
    assert acc.problems(acc.altered(schema="tanishi.receipt/v2")) == [
        "schema is 'tanishi.receipt/v2', not 'tanishi.receipt/v1'"
    ]


@pytest.mark.parametrize(
    ("change", "want"),
    [
        (lambda r: r.pop("candidate"), "receipt has no candidate field"),
        (lambda r: r.update(baseline=[1]), "baseline must be an object"),
        (lambda r: r["candidate"].pop("commit"), "candidate has no commit field"),
        (lambda r: r["baseline"].pop("sha256"), "baseline has no sha256 field"),
        (lambda r: r["exam"].pop("paths"), "exam has no paths field"),
        (lambda r: r["task_set"].pop("sha256"), "task_set has no sha256 field"),
        (lambda r: r.pop("per_seed"), "receipt has no per_seed field"),
        (lambda r: r.update(per_seed={"seed": 1}), "per_seed must be a list"),
        (lambda r: r["per_seed"].__setitem__(0, [41, 0.5, 0.7]), "per_seed[0] must be an object"),
        (lambda r: r["per_seed"][1].pop("candidate"), "per_seed[1] has no candidate field"),
        (lambda r: r["per_seed"][2].update(seed=True), "per_seed[2].seed must be a plain int"),
        (lambda r: r["per_seed"][3].update(baseline="0.5"), "per_seed[3] scores must be finite JSON numbers"),
        (lambda r: r["per_seed"][3].update(candidate=None), "per_seed[3] scores must be finite JSON numbers"),
        (lambda r: r.pop("verdict"), "receipt has no verdict field"),
        (lambda r: r.pop("decision"), "receipt has no decision field"),
        (lambda r: r.update(created="soon"), "created is not an ISO-8601 time"),
        (lambda r: r.pop("previous"), "receipt has no previous field"),
        (lambda r: r.update(attempt=0), "attempt must be an int >= 1"),
        (lambda r: r.update(candidate={"commit": "abc", "sha256": "0" * 64}), "candidate.commit must be a full 40-hex"),
        (lambda r: r["exam"].update(sha256="XYZ"), "exam.sha256 must be a lowercase hex sha256"),
    ],
)
def test_a_malformed_receipt_is_one_problem(acc, change, want):
    r = copy.deepcopy(acc.receipt)
    change(r)
    problems = acc.problems(r)
    assert len(problems) == 1 and problems[0].startswith(want), problems


def test_each_section_is_checked_even_after_one_has_wrong_paths(acc):
    r = copy.deepcopy(acc.receipt)
    r["exam"]["paths"] = ["build/exams/other.py"]
    r["task_set"]["sha256"] = "0" * 64
    r["gate"]["sha256"] = "1" * 64
    problems = acc.problems(r)
    assert [p.split(" ")[0] for p in problems] == ["exam.paths", "task_set.sha256", "gate.sha256"]
    assert problems[1].endswith("recomputed at the base ref it is " + acc.receipt["task_set"]["sha256"])


def test_gate_paths_must_be_the_two_gate_files_in_order(acc):
    r = copy.deepcopy(acc.receipt)
    r["gate"]["paths"] = list(reversed(GATE))
    assert acc.problems(r) == [f"gate.paths is {list(reversed(GATE))!r}, the base ref has {GATE!r}"]


def test_model(acc):
    other = {"name": "gemma3:4b", "digest": "sha256:00"}
    assert acc.problems(acc.altered(model=other)) == [
        f"model is {other!r}, the manifest at the base ref names {MODEL!r}"
    ]


def test_a_seed_of_true_is_not_the_seed_1(acc):
    seeds = [41, 17, True, 5, 33]
    assert acc.problems(acc.altered(seeds=seeds)) == [
        f"seeds are {seeds!r}, the manifest at the base ref has {SEEDS!r} in that order"
    ]


def test_seeds_in_another_order(acc):
    r = copy.deepcopy(acc.receipt)
    r["seeds"] = sorted(SEEDS)
    r["per_seed"] = sorted(r["per_seed"], key=lambda row: row["seed"])
    problems = acc.problems(r)
    assert [p.split(" ")[0] for p in problems] == ["seeds", "per_seed"]
    assert problems[1] == f"per_seed rows run over seeds {sorted(SEEDS)!r}, the manifest has {SEEDS!r}"


def test_a_candidate_commit_not_in_the_clone(acc):
    r = copy.deepcopy(acc.receipt)
    r["candidate"]["commit"] = "0" * 40
    assert acc.problems(r) == [f"candidate commit {'0' * 40} is not in this clone"]


def test_a_candidate_commit_off_the_branch(acc):
    g(acc.work, "checkout", "-q", "-b", "side", acc.base)
    side = acc.commit({"side.txt": "s"})
    g(acc.work, "checkout", "-q", "agent/fv1")
    r = copy.deepcopy(acc.receipt)
    r["candidate"]["commit"] = side
    problems = acc.problems(r)
    assert problems[0] == f"candidate commit {side} is not HEAD or an ancestor of it"
    assert problems[1].startswith("candidate.sha256 is ")
    assert len(problems) == 2


def test_a_baseline_commit_not_in_the_clone_or_not_on_the_base(acc):
    r = copy.deepcopy(acc.receipt)
    r["baseline"]["commit"] = "f" * 40
    assert acc.problems(r) == [f"baseline commit {'f' * 40} is not in this clone"]
    r["baseline"]["commit"] = acc.cand
    problems = acc.problems(r)
    assert problems[0] == f"baseline commit {acc.cand} is not origin/main or an ancestor of it"
    assert problems[1] == "candidate and baseline are the same commit"
    assert problems[2].startswith("baseline.sha256 is ") and len(problems) == 3


def test_tree_hashes(acc):
    r = copy.deepcopy(acc.receipt)
    r["candidate"]["sha256"] = "a" * 64
    r["baseline"]["sha256"] = "b" * 64
    assert acc.problems(r) == [
        f"candidate.sha256 is {'a' * 64}, the tree of {acc.cand[:12]} hashes to {acc.receipt['candidate']['sha256']}",
        f"baseline.sha256 is {'b' * 64}, the tree of {acc.base[:12]} hashes to {acc.receipt['baseline']['sha256']}",
    ]


def test_verdict_fields_are_compared_exactly(acc):
    r = copy.deepcopy(acc.receipt)
    r["verdict"].pop("reason")
    r["verdict"]["extra"] = 1
    r["verdict"]["n_baseline"] = float(r["verdict"]["n_baseline"])
    problems = acc.problems(r)
    assert problems == [
        "verdict has a field 'extra' the gate does not give",
        f"verdict.n_baseline is {float(len(SEEDS))!r}, the base ref's gate gives {len(SEEDS)!r}",
        "verdict has no reason field",
    ]


def test_a_missing_verdict_field_does_not_hide_the_next_one(acc):
    r = copy.deepcopy(acc.receipt)
    r["verdict"].pop("effect")
    r["verdict"]["reason"] = "real: trust me"
    problems = acc.problems(r)
    assert problems[0] == "verdict has no effect field"
    assert problems[1].startswith("verdict.reason is 'real: trust me', the base ref's gate gives ")
    assert len(problems) == 2


def test_a_verdict_effect_as_int_is_not_the_float(rej):
    r = copy.deepcopy(rej.receipt)
    v = r["verdict"]
    assert v["effect"] == 0.0 and type(v["effect"]) is float
    v["effect"] = 0
    assert rej.problems(r) == ["verdict.effect is 0, the base ref's gate gives 0.0"]


def test_decision(acc, rej):
    assert acc.problems(acc.altered(decision="rejected")) == [
        "decision is 'rejected', the gate's verdict means 'accepted'"
    ]
    assert rej.problems(rej.altered(decision="maybe")) == ["decision is 'maybe', the gate's verdict means 'rejected'"]


def test_a_rejected_receipt_allows_code_after_its_candidate(rej):
    rej.commit({"more.txt": "m"})
    assert verify(rej.rel, repo=rej.work).ok


def test_only_receipts_may_follow_an_accepted_candidate(acc):
    acc.commit({"receipts/note.json": "{}", "receipts/x/y.json": "{}"})
    assert verify(acc.rel, repo=acc.work).ok


def test_receipts_only_after_an_accepted_candidate_verify(acc):
    acc.commit({"receipts/other/o.json": json.dumps({"entry": "OTHER", "attempt": 1, "previous": None})})
    assert verify(acc.rel, repo=acc.work).ok


def test_five_changed_files_after_an_accepted_candidate_are_all_named(acc):
    commit = acc.commit({f"f{i}.txt": str(i) for i in range(5)})
    problems = verify(acc.rel, repo=acc.work).problems
    assert problems == [
        (
            f"commit {commit[:12]} after the accepted candidate {acc.cand[:12]} changes f0.txt, f1.txt, f2.txt, "
            "f3.txt, f4.txt; an accepted receipt covers only its candidate's code, so only receipts may follow it"
        )
    ]


def test_more_than_five_changed_files_are_counted(acc):
    first = acc.commit({f"f{i}.txt": str(i) for i in range(7)})
    second = acc.commit({"g.txt": "g", "receipts/fine.json": json.dumps({"entry": "Z", "attempt": 1,
                                                                          "previous": None})})
    problems = verify(acc.rel, repo=acc.work).problems
    assert len(problems) == 2
    assert any(p.startswith(f"commit {first[:12]} ") and "f4.txt and 2 more; an accepted" in p for p in problems)
    assert any(p.startswith(f"commit {second[:12]} ") and "changes g.txt; an accepted" in p for p in problems)


def test_an_accepted_decision_on_a_rejected_verdict_still_checks_code_after(rej):
    commit = rej.commit({"more.txt": "m"})
    problems = rej.problems(rej.altered(decision="accepted"))
    assert problems[0] == "decision is 'accepted', the gate's verdict means 'rejected'"
    assert problems[1].startswith(f"commit {commit[:12]} after the accepted candidate")
    assert len(problems) == 2


def test_a_candidate_off_the_branch_is_not_checked_for_code_after(acc):
    g(acc.work, "checkout", "-q", "-b", "side", acc.base)
    side = acc.commit({"side.txt": "s"})
    g(acc.work, "checkout", "-q", "agent/fv1")
    r = copy.deepcopy(acc.receipt)
    r["candidate"]["commit"] = side
    problems = acc.problems(r)
    assert not any("after the accepted candidate" in p for p in problems)


def test_previous_and_attempt(acc):
    assert acc.problems(acc.altered(previous="0" * 64)) == [
        f"{acc.rel} (attempt 1) has previous {'0' * 64!r}, expected None (null for attempt 1)"
    ]
    assert acc.problems(acc.altered(attempt=2)) == ["the attempts of FV1 are [2], not 1..1"]


def test_another_entrys_name_has_no_manifest(acc):
    problems = acc.problems(acc.altered(entry="FV2"))
    assert problems == ["no manifest build/exams/FV2.json at the base ref"]


def test_an_ambiguous_base_is_a_problem(acc):
    g(acc.work, "tag", "origin/main", acc.cand)
    problems = verify(acc.rel, repo=acc.work).problems
    assert len(problems) == 1 and "ambiguous" in problems[0]
    assert verify(acc.rel, repo=acc.work, base="refs/remotes/origin/main").ok
