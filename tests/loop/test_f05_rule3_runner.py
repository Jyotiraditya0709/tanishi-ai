"""F05 rule-3 strengthener for tanishi.loop.runner: the record a run leaves, the labels on its ledger rows and the
limits on what its refusals print. Each test drives the real runner over a throwaway git repo with a copy of the repo
as the workspace; the scorer, analyst and proposer are stand-ins. No model, no network.
"""
from __future__ import annotations

import importlib
import inspect
import json
import re
import shutil
import subprocess
import tempfile
import typing
from contextlib import contextmanager
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import SimpleNamespace

import pytest

from tanishi.core_state import events
from tanishi.core_state.db import open_db
from tanishi.observability.attribution import Verdict

R = importlib.import_module("tanishi.loop.runner")
W = importlib.import_module("tanishi.loop.workspace")

PRACTICE = ["p-1", "p-2", "p-3"]
FRONTIER = ["f-1", "f-2"]
SEEDS = [1, 2, 3, 4, 5]
CONFIRM = [21, 22, 23, 24, 25]
FAILURE = {"task_id": "p-2", "score": 0.0, "reason": "wrong"}
FILES = {"app/core.py": "LEVEL = 1\n", "app/__init__.py": ""}


def git(repo, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args], cwd=repo,
                          capture_output=True, text=True, check=True).stdout.strip()


def _make_repo(root, files):
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "base")
    return root


@pytest.fixture
def repo(tmp_path):
    return _make_repo(tmp_path / "repo", FILES)


@contextmanager
def copy_ws(repo):
    with tempfile.TemporaryDirectory() as d:
        dest = Path(d) / "ws"
        shutil.copytree(repo, dest, ignore=shutil.ignore_patterns(".git"), symlinks=True)
        yield dest


def junk_ws(count):
    """A workspace factory whose copies also hold `count` files HEAD does not have."""
    @contextmanager
    def factory(repo):
        with copy_ws(repo) as ws:
            for i in range(count):
                (ws / f"junk{i:02d}.tmp").write_text("x")
            yield ws
    return factory


class Scores:
    def __init__(self, gain=0.2):
        self.gain = gain
        self.tasks = []

    def scorer(self, arm, slice_, task, seed, ws):
        self.tasks.append((slice_, task))
        text = (Path(ws) / "app/core.py").read_text()
        return 0.5 + (self.gain if "LEVEL = 2" in text else 0.0), 0.001

    def sealed(self, arm, ws, seed):
        return 0.5, 0.002


def analyst(failure):
    return {"diagnosis": "level too low", "hypothesis": "raise the level", "predicted_gain": 0.1, "cost": 0.05}


def good(ws, hyp):
    (Path(ws) / "app/core.py").write_text("LEVEL = 2\n")
    return {"summary": "raise level", "cost": 0.1}


def nothing(ws, hyp):
    return {"summary": "", "cost": 0.0}


def make(repo, scores=None, **kw):
    scores = scores or Scores()
    args = {"repo": repo, "analyst": analyst, "proposer": good, "unit_tests": lambda ws: True,
            "regression": lambda ws: True, "scorer": scores.scorer, "sealed": scores.sealed,
            "practice_tasks": PRACTICE, "frontier_tasks": FRONTIER, "seeds": SEEDS, "confirm_seeds": CONFIRM,
            "workspace_factory": copy_ws}
    args.update(kw)
    return R.LoopRunner(**args)


def summary(run_id):
    conn = open_db()
    try:
        for meta, cand, base in conn.execute("SELECT meta, candidate, baseline FROM experiments"):
            m = json.loads(meta)
            if m.get("run_id") == run_id and m.get("decision"):
                return m, cand, base
    finally:
        conn.close()
    return None


# ---------------------------------------------------------------- shapes


def test_every_annotation_in_the_runner_resolves():
    seen = 0
    for obj in vars(R).values():
        if getattr(obj, "__module__", None) != R.__name__:
            continue
        if inspect.isfunction(obj) or inspect.isclass(obj):
            typing.get_type_hints(obj, localns=vars(R))
            seen += 1
        if inspect.isclass(obj):
            for member in vars(obj).values():
                if inspect.isfunction(member):
                    typing.get_type_hints(member, localns=vars(R))
                    seen += 1
    assert seen > 20


def test_keyword_only_markers_are_where_the_signatures_put_them():
    kinds = {n: p.kind for n, p in inspect.signature(R._task_list).parameters.items()}
    assert kinds["allow_empty"] is inspect.Parameter.KEYWORD_ONLY and kinds["tasks"].name == "POSITIONAL_OR_KEYWORD"
    init = inspect.signature(R.LoopRunner.__init__).parameters
    assert all(p.kind is inspect.Parameter.KEYWORD_ONLY for n, p in init.items() if n != "self")
    assert inspect.signature(R.LoopRunner._untouched).parameters["bytes_too"].kind is inspect.Parameter.KEYWORD_ONLY
    site = inspect.signature(R.LoopRunner._site).parameters["deep"]
    assert site.kind is inspect.Parameter.KEYWORD_ONLY and site.default is False
    with pytest.raises(TypeError):
        R._task_list("x", ["a"], True)  # allow_empty cannot be passed by position


def test_a_loop_result_is_frozen_and_defaults_to_no_human_time_and_no_cost():
    res = R.LoopResult(accepted=False, reason="r", run_id="x")
    assert res.human_minutes == 0.0 and res.cost == 0.0 and res.branch is None and res.stage == ""
    with pytest.raises(FrozenInstanceError):
        res.cost = 1.0


# ---------------------------------------------------------------- an accepted run


def test_an_accepted_run_reports_and_records_exactly(repo):
    res = make(repo).run(dict(FAILURE))
    assert res.accepted, res.reason
    assert re.fullmatch(r"loop-\d{8}T\d{6}Z-[0-9a-f]{12}", res.run_id)
    assert res.human_minutes == 0.0 and res.stage == "landed"
    assert res.branch == f"loop/{res.run_id}" and res.commit and res.evidence_path
    assert git(repo, "rev-parse", res.branch) == res.commit

    text = git(repo, "show", f"{res.commit}:{res.evidence_path}")
    assert text + "\n" == json.dumps(json.loads(text), indent=2, sort_keys=True) + "\n"
    assert text.startswith('{\n  "candidate_sha"') and "\n    " in text
    assert json.loads(text)["human_minutes"] == 0

    meta, cand, base = summary(res.run_id)
    assert meta["human_minutes"] == 0 and meta["decision"] == "accepted"
    assert meta["branch"] == res.branch and meta["commit"] == res.commit and meta["evidence_path"] == res.evidence_path
    assert cand == f"{res.run_id}/candidate@{res.candidate_sha[:16]}"
    assert base == f"{res.run_id}/parent@{meta['parent'][:12]}"
    decision = [e.payload for e in events.iter_events("loop_decision") if e.payload["run_id"] == res.run_id]
    assert len(decision) == 1 and decision[0]["human_minutes"] == 0 and decision[0]["accepted"] is True


def test_every_ledger_row_is_labelled_with_the_arm_whose_bytes_it_scored(repo):
    res = make(repo).run(dict(FAILURE))
    assert res.accepted, res.reason
    _, cand, base = summary(res.run_id)
    conn = open_db()
    try:
        rows = conn.execute(
            "SELECT json_extract(meta, '$.arm'), score FROM experiments WHERE seed IS NOT NULL "
            "AND json_extract(meta, '$.run_id') = ? AND json_extract(meta, '$.stage') = 'score'",
            (res.run_id,)).fetchall()
    finally:
        conn.close()
    by_arm = {}
    for arm, score in rows:
        by_arm.setdefault(arm, set()).add(round(score, 6))
    assert by_arm == {f"{base}": {0.5}, f"{base}#tuned": {0.5}, f"{cand}": {0.7}, f"{cand}#tuned": {0.7}}


def test_a_task_id_with_a_colon_reaches_the_scorer_whole(repo):
    scores = Scores()
    res = make(repo, scores, practice_tasks=["p:1", "p-2", "p-3"]).run(dict(FAILURE))
    assert res.accepted, res.reason
    assert ("practice", "p:1") in scores.tasks and ("frontier", "f-1") in scores.tasks


# ---------------------------------------------------------------- a rejected run


def test_a_rejected_run_leaves_no_branch_and_a_full_record(repo):
    res = make(repo, unit_tests=lambda ws: False).run(dict(FAILURE))
    assert not res.accepted and res.stage == "unit_tests"
    assert res.branch is None and res.commit is None and res.evidence_path is None and res.human_minutes == 0.0
    assert git(repo, "branch", "--list", "loop/*") == ""
    meta, cand, base = summary(res.run_id)
    assert meta["human_minutes"] == 0 and meta["decision"] == "rejected"
    assert meta["branch"] is None and meta["commit"] is None and meta["evidence_path"] is None
    assert cand == f"{res.run_id}/candidate@{res.candidate_sha[:16]}" and len(res.candidate_sha) == 64
    assert base == f"{res.run_id}/parent@{git(repo, 'rev-parse', 'HEAD')[:12]}"
    decision = [e.payload for e in events.iter_events("loop_decision") if e.payload["run_id"] == res.run_id]
    assert decision[0]["human_minutes"] == 0 and decision[0]["accepted"] is False


def test_the_summary_keeps_the_first_twenty_pruned_paths(repo):
    res = make(repo, proposer=nothing, workspace_factory=junk_ws(25)).run(dict(FAILURE))
    assert not res.accepted and "changed nothing" in res.reason
    meta, _, _ = summary(res.run_id)
    assert meta["pruned"]["count"] == 25
    assert meta["pruned"]["paths"] == [f"junk{i:02d}.tmp" for i in range(20)]


def test_the_dirty_refusal_names_five_paths_at_most(tmp_path):
    files = {f"m{i}.txt": "a\n" for i in range(7)}
    repo = _make_repo(tmp_path / "dirty", {**FILES, **files})
    runner = make(repo)
    for name in files:
        (repo / name).write_text("b\n")
    res = runner.run(dict(FAILURE))
    assert not res.accepted and res.stage == "parent" and "uncommitted changes" in res.reason
    # (the first name loses two characters to the strip() in land.git; see build/memory/open-problems/F05-rule3.md)
    assert re.findall(r"\d\.txt", res.reason) == [f"{i}.txt" for i in range(5)]


def test_a_workspace_path_that_cannot_be_pruned_is_named_five_at_most(repo, monkeypatch):
    monkeypatch.setattr(R.wsp, "prune", lambda ws, keep: [])
    res = make(repo, workspace_factory=junk_ws(7)).run(dict(FAILURE))
    assert not res.accepted and "still holds paths HEAD does not" in res.reason
    assert re.findall(r"junk\d\d\.tmp", res.reason) == [f"junk{i:02d}.tmp" for i in range(5)]


def test_a_planted_directory_list_is_cut_at_five(tmp_path):
    ws = tmp_path / "ws"
    for i in range(7):
        (ws / f"d{i}").mkdir(parents=True)
    obj = object.__new__(R.LoopRunner)
    run = R._Run(run_id="x", failure={})
    with pytest.raises(R._Rejected) as err:
        obj._untouched(run, "parent", ws, "before scoring")
    assert re.findall(r"\bd\d\b", err.value.reason.split(" before scoring")[0]) == [f"d{i}" for i in range(5)]


# ---------------------------------------------------------------- the gate's own arithmetic


def test_a_score_that_is_not_a_finite_number_is_a_rejection_not_a_crash():
    obj = object.__new__(R.LoopRunner)
    run = R._Run(run_id="x", failure={})
    for bad in (float("nan"), float("inf"), "0.5", None):
        with pytest.raises(R._Rejected, match="not a finite number"):
            obj._value(run, bad, "the scorer")
    assert obj._value(run, 0.25, "the scorer") == 0.25
    assert obj._value(run, (3, 0.5), "the scorer") == 3.0 and run.cost == 0.5


def test_a_seed_with_scores_for_only_one_arm_is_refused_cleanly():
    obj = object.__new__(R.LoopRunner)
    obj.seeds, obj.confirm_seeds = list(SEEDS), list(CONFIRM)
    obj._check_ledger = lambda r, conn: None
    for parent_has, cand_has in ((False, True), (True, False), (False, False)):
        run = R._Run(run_id="x", failure={})
        run.stage = "gate"
        run.verdict_scores = {"parent": {s: {"t": 0.1} for s in SEEDS + CONFIRM if s != 3 or parent_has},
                              "candidate": {s: {"t": 0.2} for s in SEEDS + CONFIRM if s != 3 or cand_has}}
        with pytest.raises(R._Rejected, match="seed 3 lacks paired scores"):
            obj._decide(run, None, {}, {})


def _verdicts(monkeypatch, effect):
    calls = []

    def fake(base, cand):
        calls.append(1)
        real = len(calls) < 3  # the main and confirmation gains are real; the sealed check shows no drop
        return Verdict(real, effect, 0.0, 0.0, len(base), len(cand), "stub")

    monkeypatch.setattr(R, "is_real_gain", fake)


def test_a_non_finite_effect_never_lands_a_commit(repo, monkeypatch):
    _verdicts(monkeypatch, float("nan"))
    with pytest.raises(ValueError):  # the summary row cannot hold NaN: nothing is recorded as a decision
        make(repo).run(dict(FAILURE))
    assert git(repo, "branch", "--list", "loop/*") == ""


def test_the_gate_stub_itself_lets_a_finite_effect_land(repo, monkeypatch):
    _verdicts(monkeypatch, 0.2)
    res = make(repo).run(dict(FAILURE))
    assert res.accepted, res.reason
    assert SimpleNamespace(**json.loads(git(repo, "show", f"{res.commit}:{res.evidence_path}"))).effect == 0.2


def test_the_private_bytecode_cache_is_removed_leniently_and_restored(monkeypatch):
    seen = []
    real = shutil.rmtree
    monkeypatch.setattr(R.shutil, "rmtree", lambda path, **kw: (seen.append(kw), real(path, **kw)))
    before = (R.sys.pycache_prefix, R.os.environ.get("PYTHONPYCACHEPREFIX"))
    with R._private_bytecode():
        assert R.sys.pycache_prefix is not None and R.sys.pycache_prefix != before[0]
    assert seen == [{"ignore_errors": True}]
    assert (R.sys.pycache_prefix, R.os.environ.get("PYTHONPYCACHEPREFIX")) == before


def test_the_baseline_check_goes_on_past_a_path_the_copy_leaves_out():
    obj = object.__new__(R.LoopRunner)
    run = R._Run(run_id="x", failure={})
    run.stage = "build"
    head = {"a.py": (W.MODE_FILE, "0" * 40), "b.py": (W.MODE_FILE, W.Entry(W.MODE_FILE, b"HEAD").blob_id())}
    start = {"b.py": W.Entry(W.MODE_FILE, b"edited")}  # a.py is left out (skipped by the factory), b.py is wrong
    with pytest.raises(R._Rejected, match=r"copy of b\.py differs from HEAD"):
        obj._check_baseline(run, start, head, "sha1")
    start = {"b.py": W.Entry(W.MODE_EXEC, b"HEAD")}
    with pytest.raises(R._Rejected, match=r"b\.py has mode"):
        obj._check_baseline(run, start, head, "sha1")
    obj._check_baseline(run, {"b.py": W.Entry(W.MODE_FILE, b"HEAD")}, head, "sha1")


def test_the_summary_row_is_stored_as_sorted_json(repo):
    res = make(repo, unit_tests=lambda ws: False).run(dict(FAILURE))
    conn = open_db()
    try:
        raws = [m for (m,) in conn.execute("SELECT meta FROM experiments") if f'"run_id": "{res.run_id}"' in m
                and '"decision"' in m]
    finally:
        conn.close()
    assert len(raws) == 1
    assert raws[0] == json.dumps(json.loads(raws[0]), sort_keys=True)


def test_a_summary_that_cannot_be_plain_json_is_never_stored(monkeypatch):
    monkeypatch.setattr(R.events, "emit", lambda *a, **k: 1)  # the decision event itself refuses NaN; skip it here
    obj = object.__new__(R.LoopRunner)
    obj.need = None
    run = R._Run(run_id="loop-nan-run", failure={"task_id": "p-2"})
    run.effect = float("nan")
    with pytest.raises(ValueError):
        obj._finish(run, False, "why")
    assert summary("loop-nan-run") is None
