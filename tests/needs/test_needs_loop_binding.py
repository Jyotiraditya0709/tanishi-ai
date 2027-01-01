"""F03 builder tests: the loop runner (F05) bound to a need passes the build gate first and charges the sealed check
as one held-out query."""
import json
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

import pytest
from needs_helpers import commit_commitment, git, make_heldout, make_repo

from tanishi.core_state import events
from tanishi.loop.runner import LoopRunner
from tanishi.needs import gate, heldout, records

PRACTICE = ["p-1", "p-2"]
FRONTIER = ["f-1"]
SEEDS = [1, 2, 3, 4, 5]
CONFIRM = [21, 22, 23, 24, 25]
FAILURE = {"task_id": "p-2", "score": 0.0, "reason": "wrong"}


@contextmanager
def copy_ws(repo):
    with tempfile.TemporaryDirectory() as d:
        dest = Path(d) / "ws"
        shutil.copytree(repo, dest, ignore=shutil.ignore_patterns(".git"), symlinks=True)
        yield dest


class Calls:
    def __init__(self):
        self.analyst = 0
        self.sealed = 0

    def analyse(self, failure):
        self.analyst += 1
        return {"diagnosis": "level too low", "hypothesis": "raise it", "predicted_gain": 0.1}

    def score(self, arm, slice_, task, seed, ws):
        return 0.5 + (0.2 if "LEVEL = 2" in (Path(ws) / "app/core.py").read_text() else 0.0)

    def seal(self, arm, ws, seed):
        self.sealed += 1
        return 0.5


def propose(ws, hyp):
    (Path(ws) / "app/core.py").write_text("LEVEL = 2\n")
    return {"summary": "raise level"}


def runner(repo, calls, binding):
    return LoopRunner(repo=repo, analyst=calls.analyse, proposer=propose, unit_tests=lambda ws: True,
                      regression=lambda ws: True, scorer=calls.score, sealed=calls.seal, practice_tasks=PRACTICE,
                      frontier_tasks=FRONTIER, seeds=SEEDS, confirm_seeds=CONFIRM, workspace_factory=copy_ws,
                      need=binding)


@pytest.fixture
def bound(tmp_path):
    repo = make_repo(tmp_path / "repo")
    held = make_heldout(tmp_path / "held")
    need = records.add("raise the level", ["level is 2"], query_cap=1)
    commit_commitment(repo, need.need_id, heldout.folder_hash(held))
    return repo, held, need


def test_a_bound_run_is_gated_charged_and_records_the_need(bound):
    repo, held, need = bound
    calls = Calls()
    res = runner(repo, calls, gate.HeldoutBinding(need.need_id, held)).run(dict(FAILURE))
    assert res.accepted, res.reason
    assert records.queries_used(need.need_id) == 1
    started = [e.payload for e in events.iter_events(records.KIND_BUILD_STARTED)]
    assert [s["need_id"] for s in started] == [need.need_id]
    evidence = json.loads(git(repo, "show", f"{res.commit}:{res.evidence_path}"))
    assert evidence["need"]["need_id"] == need.need_id
    assert evidence["need"]["heldout_sha256"] == heldout.folder_hash(held)
    assert evidence["need"]["heldout_query"] == 1

    # The cap (1) is used: the next bound run is refused before any model is called.
    again = Calls()
    res2 = runner(repo, again, gate.HeldoutBinding(need.need_id, held)).run(dict(FAILURE))
    assert not res2.accepted and res2.stage == "need" and "cap reached (1/1)" in res2.reason
    assert again.analyst == 0 and again.sealed == 0


@pytest.mark.parametrize("break_it", ["changed_folder", "no_commitment", "inside_repo"])
def test_a_refused_gate_rejects_before_anything_is_built(tmp_path, break_it):
    repo = make_repo(tmp_path / "repo")
    held = make_heldout(tmp_path / "held")
    need = records.add("t", ["c"])
    if break_it == "inside_repo":
        held = make_heldout(repo / "held")  # untracked, so the repo is still clean; same bytes, matching hash
    if break_it != "no_commitment":
        commit_commitment(repo, need.need_id, heldout.folder_hash(held))
    if break_it == "changed_folder":
        (held / "salt").write_text("other\n")
    calls = Calls()
    res = runner(repo, calls, gate.HeldoutBinding(need.need_id, held)).run(dict(FAILURE))
    assert not res.accepted and res.stage == "need" and "build gate refused" in res.reason
    assert calls.analyst == 0 and calls.sealed == 0
    assert records.queries_used(need.need_id) == 0
    decision = [e.payload for e in events.iter_events("loop_decision")]
    assert decision[-1]["accepted"] is False and decision[-1]["stage"] == "need"


def test_the_folder_changing_during_the_run_stops_the_sealed_check(bound):
    repo, held, need = bound
    calls = Calls()

    def score(arm, slice_, task, seed, ws):
        (held / "salt").write_text("swapped mid-run\n")
        return calls.score(arm, slice_, task, seed, ws)

    r = runner(repo, calls, gate.HeldoutBinding(need.need_id, held))
    r.scorer = score
    res = r.run(dict(FAILURE))
    assert not res.accepted and res.stage == "sealed" and "no held-out query" in res.reason
    assert calls.sealed == 0 and records.queries_used(need.need_id) == 0


def test_need_must_be_a_binding(tmp_path):
    repo = make_repo(tmp_path / "repo")
    with pytest.raises(TypeError):
        runner(repo, Calls(), {"need_id": "x"})


def test_an_unbound_runner_is_unchanged(tmp_path):
    repo = make_repo(tmp_path / "repo")
    calls = Calls()
    res = runner(repo, calls, None).run(dict(FAILURE))
    assert res.accepted, res.reason
    assert list(events.iter_events(records.KIND_BUILD_STARTED)) == []
    assert calls.sealed == 2 * (len(SEEDS) + len(CONFIRM))
