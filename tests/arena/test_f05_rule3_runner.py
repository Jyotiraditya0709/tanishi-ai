"""F05 rule-3 strengthener for tanishi.loop.runner: the record a run leaves, the labels on its ledger rows and the
limits on what its refusals print. Each test drives the real runner over a throwaway git repo with a copy of the repo
as the workspace; the scorer, analyst and proposer are stand-ins. No model, no network.
"""
from __future__ import annotations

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

import pytest
from f04_rule3_helpers import fresh

from tanishi.core_state import events
from tanishi.core_state.db import migrate, open_db
from tanishi.loop import runner as R
from tanishi.loop import workspace as W
from tanishi.observability.attribution import Verdict

# Collection-time guard: the module-level lines of the runner (a signature, a default, an annotation) are checked when
# this file is collected, so a corrupted one stops the run at once instead of after the slower tests of the module.
_init = inspect.signature(R.LoopRunner.__init__).parameters
assert all(_p.kind is inspect.Parameter.KEYWORD_ONLY for _n, _p in _init.items() if _n != "self")
assert R.LoopResult.__dataclass_fields__["human_minutes"].default == 0.0
assert R.LoopResult.__dataclass_fields__["cost"].default == 0.0
for _fn in (R.LoopRunner.__init__, R.LoopRunner._check_unchanged, R.LoopRunner._decide, R.LoopRunner._land,
            R.LoopRunner._expected, R.LoopRunner._untouched, R.LoopRunner._site, R._task_list):
    typing.get_type_hints(_fn, localns=vars(R))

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
    copy = fresh("tanishi.loop.runner")  # the module's own lines run inside this test
    seen = 0
    for obj in vars(copy).values():
        if getattr(obj, "__module__", None) != copy.__name__:
            continue
        if inspect.isfunction(obj) or inspect.isclass(obj):
            typing.get_type_hints(obj, localns=vars(copy))
            seen += 1
        if inspect.isclass(obj):
            for member in vars(obj).values():
                if inspect.isfunction(member):
                    typing.get_type_hints(member, localns=vars(copy))
                    seen += 1
    assert seen > 20


def test_keyword_only_markers_are_where_the_signatures_put_them():
    R = fresh("tanishi.loop.runner")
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
    R = fresh("tanishi.loop.runner")
    res = R.LoopResult(accepted=False, reason="r", run_id="x")
    assert res.human_minutes == 0.0 and res.cost == 0.0 and res.branch is None and res.stage == ""
    with pytest.raises(FrozenInstanceError):
        res.cost = 1.0


# ---------------------------------------------------------------- run(): what the caller gets back


def _bare():
    obj = object.__new__(R.LoopRunner)
    obj.need = None
    obj.seeds, obj.confirm_seeds = [1, 2, 3], [4, 5]
    obj.practice_tasks, obj.frontier_tasks = ["p-1", "p:2", "p-2"], ["f-1"]
    return obj


def _run_with(monkeypatch, attempt):
    obj = _bare()
    finished = []
    monkeypatch.setattr(R.LoopRunner, "_attempt", attempt)
    obj._finish = lambda r, accepted, reason: finished.append((r.branch, r.commit, r.evidence_path, accepted))
    return obj.run(dict(FAILURE)), finished


def _plant(r):
    r.branch, r.commit, r.evidence_path, r.candidate_sha, r.cost = "loop/b", "c0ffee", "build/loop/e.json", "s" * 64, 1.5


def test_an_accepted_attempt_is_reported_whole(monkeypatch):
    def attempt(self, r):
        _plant(r)
        return "accepted: fine"

    res, finished = _run_with(monkeypatch, attempt)
    assert re.fullmatch(r"loop-\d{8}T\d{6}Z-[0-9a-f]{12}", res.run_id)
    assert (res.accepted, res.reason, res.stage) == (True, "accepted: fine", "landed")
    assert (res.branch, res.commit, res.evidence_path) == ("loop/b", "c0ffee", "build/loop/e.json")
    assert res.human_minutes == 0.0 and res.cost == 1.5 and res.candidate_sha == "s" * 64
    assert finished == [("loop/b", "c0ffee", "build/loop/e.json", True)]


def test_a_rejected_attempt_never_keeps_a_branch_even_one_it_had_made(monkeypatch):
    def attempt(self, r):
        _plant(r)
        raise R._Rejected("gate", "rejected: no")

    res, finished = _run_with(monkeypatch, attempt)
    assert (res.accepted, res.reason, res.stage) == (False, "rejected: no", "gate")
    assert (res.branch, res.commit, res.evidence_path) == (None, None, None)
    assert res.human_minutes == 0.0 and res.cost == 1.5
    assert finished == [(None, None, None, False)]


# ---------------------------------------------------------------- _land: the evidence that is committed


def _verdict(effect):
    return Verdict(True, effect, 0.01, 0.05, 5, 5, "a real gain")


def _landing(monkeypatch, effect=0.2, summary="raise it"):
    """_land with git stood in for: what it would commit is captured, so the test is instant."""
    seen = {}

    def fake_land(repo, parent, changes, extra_files, branch, message):
        seen.update(repo=repo, parent=parent, changes=changes, extra=extra_files, branch=branch, message=message)
        return "c0ffee"

    monkeypatch.setattr(R.git_land, "land", fake_land)
    obj = _bare()
    obj.repo = Path("/nowhere/repo")
    run = R._Run(run_id="loop-land-1", failure=dict(FAILURE))
    run.parent, run.candidate_sha, run.summary, run.cost = "p" * 40, "d" * 64, summary, 0.5
    run.analysis = {"diagnosis": "d", "hypothesis": "h", "predicted_gain": 0.1}
    change = W.Change("app/core.py", "edit", W.Entry(W.MODE_FILE, b"LEVEL = 2\n"))
    sealed = Verdict(False, -0.3, 0.02, 0.05, 5, 5, "no drop")
    for fn in (R.LoopRunner._land, R.LoopRunner._decide):
        typing.get_type_hints(fn, localns=vars(R))
    return seen, run, (lambda: obj._land(run, [change], "accepted: ok", _verdict(effect), _verdict(effect), sealed, 0.3))


def _commit_title(monkeypatch, summary):
    seen, _, land = _landing(monkeypatch, summary=summary)
    land()
    return seen["message"].splitlines()[0]


def test_the_committed_evidence_is_two_space_indented_sorted_json(monkeypatch):
    seen, run, land = _landing(monkeypatch)
    land()
    assert (run.branch, run.commit, run.evidence_path) == ("loop/loop-land-1", "c0ffee", "build/loop/loop-land-1.json")
    assert seen["branch"] == "loop/loop-land-1" and seen["parent"] == "p" * 40
    assert list(seen["extra"]) == ["build/loop/loop-land-1.json"]
    text = seen["extra"]["build/loop/loop-land-1.json"].decode()
    data = json.loads(text)
    assert text == json.dumps(data, indent=2, sort_keys=True) + "\n"
    assert text.startswith('{\n  "candidate_sha"') and '\n    "' in text
    assert data["human_minutes"] == 0 and data["effect"] == 0.2 and data["tuned_task"]["effect"] == 0.3
    assert data["tuned_task"] == {"task_id": "p-2", "effect": 0.3, "in_verdict": False}
    assert data["sealed"]["effect"] == 0.3  # the drop is reported as a positive number
    assert (data["diagnosis"], data["hypothesis"], data["predicted_gain"]) == ("d", "h", 0.1)  # r.analysis is spread in


def test_evidence_that_is_not_plain_json_lands_nothing(monkeypatch):
    seen, run, land = _landing(monkeypatch, effect=float("nan"))
    with pytest.raises(ValueError):
        land()
    assert seen == {} and run.branch is None


def test_the_commit_title_is_the_first_summary_line_cut_at_72_characters(monkeypatch):
    assert _commit_title(monkeypatch, "first line\nsecond line") == "loop: first line"
    assert _commit_title(monkeypatch, "x" * 100) == "loop: " + "x" * 72
    assert _commit_title(monkeypatch, "y" * 72) == "loop: " + "y" * 72
    assert _commit_title(monkeypatch, "") == "loop: candidate"


# ---------------------------------------------------------------- _finish: the row every run leaves


def _finished(reject_at="unit_tests", labels=None, sha="c" * 64, parent="P" * 40, pruned=()):
    obj = _bare()
    run = R._Run(run_id="loop-fin-1", failure=dict(FAILURE))
    run.stage, run.candidate_sha, run.parent, run.labels = reject_at, sha, parent, labels
    run.pruned = list(pruned)
    obj._finish(run, False, "rejected: why")
    conn = open_db()
    try:
        return conn.execute("SELECT candidate, baseline, meta FROM experiments WHERE meta LIKE '%loop-fin-1%' "
                            "AND meta LIKE '%decision%'").fetchall()
    finally:
        conn.close()


def test_the_summary_row_names_the_unscored_arms_by_run_parent_and_candidate():
    ((cand, base, raw),) = _finished()
    assert cand == "loop-fin-1/candidate@" + "c" * 16 and base == "loop-fin-1/parent@" + "P" * 12
    meta = json.loads(raw)
    assert raw == json.dumps(meta, sort_keys=True)
    assert meta["human_minutes"] == 0 and meta["decision"] == "rejected" and meta["stage"] == "unit_tests"
    assert meta["pruned"] == {"count": 0, "paths": []}


def test_the_summary_row_falls_back_to_none_and_unknown():
    ((cand, base, _),) = _finished(sha=None, parent=None)
    assert (cand, base) == ("loop-fin-1/candidate@none", "loop-fin-1/parent@unknown")


def test_the_summary_row_uses_the_scored_labels_when_there_are_some():
    ((cand, base, _),) = _finished(labels=("B", "C"))
    assert (cand, base) == ("C", "B")


def test_the_summary_keeps_the_first_twenty_pruned_paths_and_counts_them_all():
    ((_, _, raw),) = _finished(pruned=[f"junk{i:02d}.tmp" for i in range(25)])
    meta = json.loads(raw)
    assert meta["pruned"]["count"] == 25 and meta["pruned"]["paths"] == [f"junk{i:02d}.tmp" for i in range(20)]


def test_the_decision_event_records_no_human_time():
    _finished()
    (payload,) = [e.payload for e in events.iter_events("loop_decision") if e.payload["run_id"] == "loop-fin-1"]
    assert payload["human_minutes"] == 0 and payload["accepted"] is False and payload["stage"] == "unit_tests"


# ---------------------------------------------------------------- _score: which arm's bytes a ledger row holds


def test_every_ledger_row_holds_the_score_of_the_arm_it_is_labelled_with(tmp_path):
    parent_ws, cand_ws = tmp_path / "parent", tmp_path / "cand"
    for ws, text in ((parent_ws, "LEVEL = 1\n"), (cand_ws, "LEVEL = 2\n")):
        (ws / "app").mkdir(parents=True)
        (ws / "app/core.py").write_text(text)
    obj = _bare()
    obj.seeds, obj.confirm_seeds = [1, 2], [3]
    obj.practice_tasks, obj.frontier_tasks = ["p-1", "p:2", "p-2"], ["f-1", "p-2"]  # a frontier task named like the tuned one
    seen = []

    def scorer(arm, slice_, task, seed, ws):
        seen.append((arm, slice_, task, Path(ws)))
        return 0.5 + (0.2 if "LEVEL = 2" in (Path(ws) / "app/core.py").read_text() else 0.0)

    obj.scorer = scorer
    run = R._Run(run_id="loop-score-1", failure=dict(FAILURE))
    run.labels = ("loop-score-1/parent@x", "loop-score-1/candidate@y")
    run.parent_sha, run.candidate_sha = W.digest(W.manifest(parent_ws)), W.digest(W.manifest(cand_ws))
    run.workspaces = {"parent": parent_ws, "candidate": cand_ws}
    conn = open_db()
    try:
        migrate(conn)
        tuned = obj._score(run, conn, parent_ws, cand_ws)
        rows = conn.execute("SELECT json_extract(meta, '$.arm'), score, task_set FROM experiments").fetchall()
    finally:
        conn.close()
    assert all((arm == "candidate") == (ws == cand_ws) for arm, _, _, ws in seen)
    assert {(arm, s, t) for arm, s, t, _ in seen} >= {("parent", "practice", "p:2"), ("candidate", "frontier", "f-1")}
    by_label = {}
    for label, score, _ in rows:
        by_label.setdefault(label, set()).add(round(score, 6))
    assert by_label == {"loop-score-1/parent@x": {0.5}, "loop-score-1/candidate@y": {0.7},
                        "loop-score-1/parent@x#tuned": {0.5}, "loop-score-1/candidate@y#tuned": {0.7}}
    assert tuned == {"parent": {1: 0.5, 2: 0.5, 3: 0.5}, "candidate": {1: 0.7, 2: 0.7, 3: 0.7}}
    assert {t for _, _, t in rows} >= {"practice:p:2", "frontier:f-1", "frontier:p-2"}
    tasks_of = {}
    for label, _, task in rows:
        tasks_of.setdefault(label, set()).add(task)
    assert tasks_of["loop-score-1/parent@x#tuned"] == {"practice:p-2"} == tasks_of["loop-score-1/candidate@y#tuned"]
    assert tasks_of["loop-score-1/parent@x"] == {"practice:p-1", "practice:p:2", "frontier:f-1", "frontier:p-2"}


# ---------------------------------------------------------------- refusals that name paths


def test_the_dirty_refusal_names_five_paths_at_most(tmp_path):
    files = {f"m{i}.txt": "a\n" for i in range(7)}
    repo = _make_repo(tmp_path / "dirty", {**FILES, **files})
    for name in files:
        (repo / name).write_text("b\n")
    obj = _bare()
    obj.repo = repo
    with pytest.raises(R._Rejected) as err:
        obj._attempt(R._Run(run_id="loop-dirty-1", failure=dict(FAILURE)))
    assert err.value.stage == "parent" and "uncommitted changes" in err.value.reason
    # (the first name loses two characters to the strip() in land.git; see build/memory/open-problems/F05-rule3.md)
    assert re.findall(r"\d\.txt", err.value.reason) == [f"{i}.txt" for i in range(5)]
    assert all(f"m{i}.txt" in err.value.reason for i in range(1, 5))  # the paths after the first are whole
    assert "m5.txt" not in err.value.reason and "m6.txt" not in err.value.reason


def test_a_workspace_path_that_cannot_be_pruned_is_named_five_at_most(tmp_path, monkeypatch):
    monkeypatch.setattr(R.wsp, "prune", lambda ws, keep: [])
    ws = tmp_path / "ws"
    ws.mkdir()
    for i in range(7):
        (ws / f"junk{i:02d}.tmp").write_text("x")
    obj = _bare()
    run = R._Run(run_id="x", failure={})
    with pytest.raises(R._Rejected, match="still holds paths HEAD does not") as err:
        obj._fresh(run, ws, {}, "sha1", "the candidate's")
    assert re.findall(r"junk\d\d\.tmp", err.value.reason) == [f"junk{i:02d}.tmp" for i in range(5)]


def test_a_planted_directory_list_is_cut_at_five(tmp_path):
    ws = tmp_path / "ws"
    for i in range(7):
        (ws / f"d{i}").mkdir(parents=True)
    obj = _bare()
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


def test_a_summary_that_cannot_be_plain_json_is_never_stored(monkeypatch):
    monkeypatch.setattr(R.events, "emit", lambda *a, **k: 1)  # the decision event itself refuses NaN; skip it here
    obj = object.__new__(R.LoopRunner)
    obj.need = None
    run = R._Run(run_id="loop-nan-run", failure={"task_id": "p-2"})
    run.effect = float("nan")
    with pytest.raises(ValueError):
        obj._finish(run, False, "why")
    assert summary("loop-nan-run") is None


# ---------------------------------------------------------------- _finish: what the summary holds for a change


_chg = iter(range(1000))


def _changes_meta(accepted, changes):
    obj = _bare()
    tag = f"loop-chg-{next(_chg)}x"
    run = R._Run(run_id=tag, failure=dict(FAILURE))
    run.changes = changes
    obj._finish(run, accepted, "why")
    conn = open_db()
    try:
        ((raw,),) = conn.execute("SELECT meta FROM experiments WHERE meta LIKE ? AND meta LIKE '%decision%'",
                                 (f'%"{tag}"%',)).fetchall()
    finally:
        conn.close()
    return json.loads(raw)["changes"]


def test_a_rejected_change_is_kept_in_full_in_the_summary_and_an_accepted_one_by_path_and_op():
    change = W.Change("app/core.py", "edit", W.Entry(W.MODE_FILE, b"LEVEL = 2\n"))
    assert _changes_meta(False, [change]) == [{"path": "app/core.py", "op": "edit", "mode": W.MODE_FILE, "bytes": 10,
                                               "text": "LEVEL = 2\n"}]
    assert _changes_meta(True, [change]) == [{"path": "app/core.py", "op": "edit"}]
    assert _changes_meta(False, None) == [] and _changes_meta(True, None) == []


# ---------------------------------------------------------------- _attempt: the early stages, stopped where the test wants


def _attempt_repo(tmp_path, **attrs):
    repo = _make_repo(tmp_path / "repo", FILES)
    obj = _bare()
    obj.repo = repo
    obj.analyst = lambda failure: {"diagnosis": "d", "hypothesis": "h", "predicted_gain": 0.1, "cost": 0.0}
    obj.proposer = lambda ws, hyp: {"summary": "raise it", "cost": 0.0}
    obj.unit_tests = obj.regression = lambda ws: True
    obj.scorer = obj.sealed = None
    obj.workspace_factory = copy_ws
    for k, v in attrs.items():
        setattr(obj, k, v)
    return repo, obj, R._Run(run_id="loop-att-1", failure=dict(FAILURE))


@contextmanager
def copy_ws(repo):
    with tempfile.TemporaryDirectory() as d:
        dest = Path(d) / "ws"
        shutil.copytree(repo, dest, ignore=shutil.ignore_patterns(".git"), symlinks=True)
        yield dest


@pytest.mark.parametrize(("report", "kept"), [({"summary": "raise it", "cost": 0.0}, "raise it"),
                                              ({"summary": 7, "cost": 0.0}, ""), ({"cost": 0.0}, "")])
def test_the_proposers_summary_is_kept_only_when_it_is_text(tmp_path, report, kept):
    _, obj, run = _attempt_repo(tmp_path, proposer=lambda ws, hyp: report)
    with pytest.raises(R._Rejected, match="changed nothing"):
        obj._attempt(run)
    assert run.summary == kept


def test_the_ledger_labels_carry_twelve_characters_of_the_parent_and_sixteen_of_the_candidate(tmp_path):
    def proposer(ws, hyp):
        (Path(ws) / "app/core.py").write_text("LEVEL = 2\n")
        return {"summary": "s", "cost": 0.0}

    def scorer(*a):
        raise RuntimeError("stop here")

    repo, obj, run = _attempt_repo(tmp_path, proposer=proposer, scorer=scorer)
    with pytest.raises(R._Rejected, match="scoring the (parent|candidate)"):
        obj._attempt(run)
    parent = git(repo, "rev-parse", "HEAD")
    assert run.labels == (f"loop-att-1/parent@{parent[:12]}", f"loop-att-1/candidate@{run.candidate_sha[:16]}")
    assert len(run.labels[0].split("@")[1]) == 12 and len(run.labels[1].split("@")[1]) == 16


@pytest.mark.parametrize("where", ["repo", "inside"])
def test_a_workspace_in_or_at_the_repo_is_refused(tmp_path, where):
    @contextmanager
    def factory(repo):
        yield repo if where == "repo" else repo / "sub"

    _, obj, run = _attempt_repo(tmp_path, workspace_factory=factory)
    with pytest.raises(R._Rejected, match="inside the repo"):
        obj._attempt(run)


@pytest.mark.parametrize(("confidence", "stored"), [(0.8, 0.8), (1.0, 1.0), (0.0, 0.0), (-0.5, 0.5), (1.5, 0.5),
                                                    ("high", 0.5), (None, 0.5)])
def test_a_confidence_outside_zero_to_one_falls_back_to_the_default(confidence, stored):
    obj = _bare()
    obj.analyst = lambda failure: {"diagnosis": "d", "hypothesis": "h", "predicted_gain": 0.1, "confidence": confidence}
    run = R._Run(run_id="loop-conf-1", failure=dict(FAILURE))
    obj._analyse(run)
    conn = open_db()
    try:
        ((got,),) = conn.execute("SELECT confidence FROM predictions WHERE id = ?", (run.prediction_id,)).fetchall()
    finally:
        conn.close()
    assert got == stored


def test_a_prediction_is_resolved_with_the_measured_gain_when_the_run_ends():
    from tanishi.core_state import predictions

    obj = _bare()
    run = R._Run(run_id="loop-pred-1", failure=dict(FAILURE))
    run.prediction_id = predictions.predict_value("loop:p-2", {"gain": 0.1}, 0.5)
    run.effect, run.confirm_effect = 0.25, 0.2
    obj._finish(run, False, "why")
    conn = open_db()
    try:
        ((actual, resolved),) = conn.execute("SELECT actual, resolved_at FROM predictions WHERE id = ?",
                                             (run.prediction_id,)).fetchall()
    finally:
        conn.close()
    assert json.loads(actual) == {"gain": 0.25, "confirm_gain": 0.2} and resolved is not None


def test_a_run_with_no_prediction_resolves_nothing():
    obj = _bare()
    run = R._Run(run_id="loop-pred-2", failure=dict(FAILURE))
    assert run.prediction_id is None
    obj._finish(run, False, "why")  # must not look for a prediction to resolve
    conn = open_db()
    try:
        assert conn.execute("SELECT COUNT(*) FROM predictions").fetchone() == (0,)
    finally:
        conn.close()


# ---------------------------------------------------------------- the real functions, run here and checked where they run
# (a test that runs a function is the one the mutation harness credits for its signature line)


def test_loop_runner_is_built_with_keywords_and_its_signatures_mean_something(tmp_path):
    repo = _make_repo(tmp_path / "repo", FILES)
    kw = {"repo": repo, "analyst": len, "proposer": len, "unit_tests": len, "regression": len, "scorer": len,
          "sealed": len, "practice_tasks": ["p-1"], "frontier_tasks": ["f-1"], "seeds": [1, 2, 3, 4, 5],
          "confirm_seeds": [6, 7, 8, 9, 10]}
    built = R.LoopRunner(**kw)
    assert built.repo == repo.resolve() and built.need is None and built.workspace_factory is W.sandbox_workspace
    with pytest.raises(TypeError):
        R.LoopRunner(repo, **{k: v for k, v in kw.items() if k != "repo"})  # the repo is not positional
    assert R._task_list("t", ["a", "b"]) == ["a", "b"] and R._task_list("t", [], allow_empty=True) == []
    with pytest.raises(TypeError):
        R._task_list("t", [], True)  # allow_empty is keyword-only
    for fn in (R.LoopRunner.__init__, R._task_list, R.LoopRunner._check_unchanged, R.LoopRunner._decide,
               R.LoopRunner._land, R.LoopRunner._expected, R.LoopRunner._untouched, R.LoopRunner._site):
        typing.get_type_hints(fn, localns=vars(R))
    kinds = {n: p.kind for n, p in inspect.signature(R.LoopRunner.__init__).parameters.items() if n != "self"}
    assert set(kinds.values()) == {inspect.Parameter.KEYWORD_ONLY}
    assert inspect.signature(R.LoopRunner._untouched).parameters["bytes_too"].kind is inspect.Parameter.KEYWORD_ONLY
    assert inspect.signature(R.LoopRunner._site).parameters["deep"].kind is inspect.Parameter.KEYWORD_ONLY
    assert inspect.signature(R.LoopRunner._site).parameters["deep"].default is False


def test_check_unchanged_and_expected_run_and_keep_their_annotations(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("a")
    obj = _bare()
    run = R._Run(run_id="x", failure={})
    run.parent_sha, run.candidate_sha = "pp", "cc"
    assert obj._expected(run, "parent") == "pp" and obj._expected(run, "candidate") == "cc"
    good = W.digest(W.manifest(ws))
    obj._check_unchanged(run, ws, good, "the candidate")
    with pytest.raises(R._Rejected, match="changed after it was built"):
        obj._check_unchanged(run, ws, "0" * 64, "the candidate")
    assert typing.get_type_hints(R.LoopRunner._check_unchanged, localns=vars(R))["expected"] == str | None
    assert typing.get_type_hints(R.LoopRunner._expected, localns=vars(R))["return"] == str | None


def test_a_loop_result_made_with_the_defaults_is_frozen_and_free():
    res = R.LoopResult(accepted=True, reason="r", run_id="x")
    assert (res.human_minutes, res.cost, res.branch, res.commit, res.evidence_path) == (0.0, 0.0, None, None, None)
    assert (res.candidate_sha, res.stage, res.effect, res.confirm_effect) == (None, "", None, None)
    with pytest.raises(FrozenInstanceError):
        res.accepted = False


def test_a_run_that_measured_nothing_resolves_its_prediction_at_zero_gain():
    from tanishi.core_state import predictions

    obj = _bare()
    run = R._Run(run_id="loop-pred-3", failure=dict(FAILURE))
    run.prediction_id = predictions.predict_value("loop:p-2", {"gain": 0.1}, 0.5)
    obj._finish(run, False, "why")  # no effect was ever measured
    conn = open_db()
    try:
        ((actual,),) = conn.execute("SELECT actual FROM predictions WHERE id = ?", (run.prediction_id,)).fetchall()
    finally:
        conn.close()
    assert json.loads(actual) == {"gain": 0.0}


def test_expected_picks_the_arms_digest():
    obj = _bare()
    run = R._Run(run_id="x", failure={})
    run.parent_sha, run.candidate_sha = "pp", "cc"
    assert (obj._expected(run, "parent"), obj._expected(run, "candidate")) == ("pp", "cc")
    assert typing.get_type_hints(R.LoopRunner._expected, localns=vars(R))["return"] == str | None


def test_untouched_passes_a_clean_workspace_and_keeps_its_signature(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("a")
    obj = _bare()
    run = R._Run(run_id="x", failure={})
    run.parent_sha = W.digest(W.manifest(ws))
    obj._untouched(run, "parent", ws, "before scoring")
    obj._untouched(run, "parent", ws, "again", bytes_too=False)
    with pytest.raises(TypeError):
        obj._untouched(run, "parent", ws, "again", False)  # bytes_too is keyword-only
    assert inspect.signature(R.LoopRunner._untouched).parameters["bytes_too"].kind is inspect.Parameter.KEYWORD_ONLY


def test_site_check_is_a_no_op_without_a_watch_and_keeps_its_signature():
    obj = _bare()
    run = R._Run(run_id="x", failure={})
    assert run.site is None
    obj._site(run, "before scoring")
    obj._site(run, "after scoring", deep=True)
    with pytest.raises(TypeError):
        obj._site(run, "after scoring", True)  # deep is keyword-only
    p = inspect.signature(R.LoopRunner._site).parameters["deep"]
    assert p.kind is inspect.Parameter.KEYWORD_ONLY and p.default is False


# ---------------------------------------------------------------- refusals and their exact wording


@pytest.mark.parametrize("failure", [{"task_id": "not-a-practice-task"}, {"task_id": 7}, {"task_id": None}, {},
                                     "p-2", None, ["p-2"]])
def test_run_refuses_a_failure_that_does_not_name_a_practice_task_before_writing_anything(failure):
    obj = _bare()
    before = len(list(events.iter_events("loop_failure")))
    with pytest.raises(ValueError, match="failure"):
        obj.run(failure)
    assert len(list(events.iter_events("loop_failure"))) == before


@pytest.mark.parametrize(("analysis", "missing"), [
    ({"diagnosis": "", "hypothesis": "h", "predicted_gain": 0.1}, ["diagnosis"]),
    ({"diagnosis": "   ", "hypothesis": "h", "predicted_gain": 0.1}, ["diagnosis"]),
    ({"diagnosis": 5, "hypothesis": "h", "predicted_gain": 0.1}, ["diagnosis"]),
    ({"diagnosis": "d", "hypothesis": "", "predicted_gain": 0.1}, ["hypothesis"]),
    ({"diagnosis": "d", "hypothesis": None, "predicted_gain": 0.1}, ["hypothesis"]),
    ({"diagnosis": "d", "hypothesis": "h", "predicted_gain": float("nan")}, ["a finite predicted_gain"]),
    ({"diagnosis": "d", "hypothesis": "h", "predicted_gain": float("inf")}, ["a finite predicted_gain"]),
    ({"diagnosis": "d", "hypothesis": "h", "predicted_gain": "big"}, ["a finite predicted_gain"]),
    ({"diagnosis": "d", "hypothesis": "h"}, ["a finite predicted_gain"]),
    ({"diagnosis": "", "hypothesis": "", "predicted_gain": None}, ["diagnosis", "hypothesis", "a finite predicted_gain"]),
])
def test_an_analysis_missing_a_part_is_refused_naming_exactly_the_missing_parts(analysis, missing):
    obj = _bare()
    obj.analyst = lambda failure: analysis
    with pytest.raises(R._Rejected) as err:
        obj._analyse(R._Run(run_id="loop-an-1", failure=dict(FAILURE)))
    assert err.value.reason == f"rejected: the analysis has no {', no '.join(missing)}; nothing was built"


def test_the_protected_path_refusal_names_ten_paths_at_most(tmp_path):
    repo = _make_repo(tmp_path / "repo", FILES)

    def proposer(ws, hyp):
        for i in range(12):
            (Path(ws) / "warden").mkdir(exist_ok=True)
            (Path(ws) / "warden" / f"w{i:02d}.py").write_text("x\n")
        return {"summary": "s", "cost": 0.0}

    obj = _bare()
    obj.repo = repo
    obj.analyst = lambda failure: {"diagnosis": "d", "hypothesis": "h", "predicted_gain": 0.1}
    obj.proposer, obj.workspace_factory = proposer, copy_ws
    with pytest.raises(R._Rejected, match="protected or exam paths") as err:
        obj._attempt(R._Run(run_id="loop-prot-1", failure=dict(FAILURE)))
    assert err.value.reason.count("warden/w") == 10 and "warden/w09.py" in err.value.reason
    assert "warden/w10.py" not in err.value.reason


# ---------------------------------------------------------------- _guard and _untouched, called directly


def _ws(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("a")
    return ws


def test_guard_hashes_a_changed_workspace_once_and_trusts_an_unchanged_one(tmp_path):
    ws = _ws(tmp_path)
    obj = _bare()
    run = R._Run(run_id="x", failure={})
    run.parent_sha = W.digest(W.manifest(ws))
    obj._guard(run, "parent", ws, "its call")  # nothing verified yet: hashed, found as built, remembered
    assert run.verified["parent"] == W.fingerprint(ws)
    run.parent_sha = "0" * 64
    obj._guard(run, "parent", ws, "its call")  # the fingerprint is the one remembered: not hashed again
    (ws / "a.txt").write_text("changed")
    with pytest.raises(R._Rejected, match="did not hash as built after its call"):
        obj._guard(run, "parent", ws, "its call")


def test_guard_refuses_bytes_that_do_not_hash_as_built_the_first_time(tmp_path):
    ws = _ws(tmp_path)
    obj = _bare()
    run = R._Run(run_id="x", failure={})
    run.candidate_sha = "0" * 64
    with pytest.raises(R._Rejected, match="the candidate's workspace did not hash as built after"):
        obj._guard(run, "candidate", ws, "its sealed check")
    assert "candidate" not in run.verified


def test_untouched_reads_the_bytes_only_when_asked_and_nothing_is_planted(tmp_path):
    ws = _ws(tmp_path)
    obj = _bare()
    run = R._Run(run_id="x", failure={})
    run.parent_sha = "0" * 64
    obj._untouched(run, "parent", ws, "before", bytes_too=False)  # bytes not asked for: a wrong digest is not seen
    assert "parent" not in run.verified
    with pytest.raises(R._Rejected, match="did not hash as built before"):
        obj._untouched(run, "parent", ws, "before")
    run.parent_sha = W.digest(W.manifest(ws))
    obj._untouched(run, "parent", ws, "before")
    assert run.verified["parent"] == W.fingerprint(ws)
    (ws / "empty").mkdir()  # a planted empty directory is refused whatever the digest says
    with pytest.raises(R._Rejected, match="held empty"):
        obj._untouched(run, "parent", ws, "before")


def test_the_deep_site_check_runs_after_scoring(tmp_path, monkeypatch):
    seen = []

    class Watch:
        def __init__(self):
            self.refused = []

        @contextmanager
        def call(self):
            yield

        def problems(self, *, deep, skip=(), around=()):
            seen.append(deep)
            return []

    monkeypatch.setattr(R.sitewatch, "SiteWatch", Watch)

    def proposer(ws, hyp):
        (Path(ws) / "app/core.py").write_text("LEVEL = 2\n")
        return {"summary": "s", "cost": 0.0}

    _, obj, run = _attempt_repo(tmp_path, proposer=proposer)
    obj.confirm_seeds = [4, 5, 6]
    obj.scorer = lambda arm, slice_, task, seed, ws: 0.5
    obj.sealed = lambda arm, ws, seed: 0.5
    with pytest.raises(R._Rejected, match="no real gain"):
        obj._attempt(run)
    assert True in seen and False in seen  # the deep check ran once, after scoring; the others are the shallow ones
    assert seen.count(True) == 1
