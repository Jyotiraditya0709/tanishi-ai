"""F04 rule-3 strengthener for tanishi.arena.judge (and the funnel in tanishi.observability.north_star).

Fast and in-process: the Arena run is a stand-in returning canned results, and events go to the temp Core State
database every test gets. No model, no socket.
"""
from __future__ import annotations

import collections.abc
import inspect
import json
import os
import types
import typing
from pathlib import Path

import pytest
from f04_rule3_helpers import fresh, resolve_all
from judge_fakes import scripted_for, write_tasks

import tanishi
from tanishi.arena import judge as judge_mod
from tanishi.arena import runner
from tanishi.arena.ollama import NO_REPLY_ERRORS
from tanishi.core_state import events as core_events
from tanishi.observability import north_star

SEEDS = [21, 22, 23, 24, 25]


def _cfg(tmp_path, name, system):
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps({"name": name, "model": "gemma3:4b", "system": system}))
    return path


def _result(*errors):
    rows = tuple(types.SimpleNamespace(error=e, failure_kind=None, score=0.0) for e in errors)
    return types.SimpleNamespace(run_id="r", score=0.0, results=rows)


def test_no_reply_message_names_the_first_silent_attempt_and_the_counts(tmp_path, monkeypatch):
    tasks = write_tasks(tmp_path / "heldout", n=3)
    base, cand = _cfg(tmp_path, "a", "one"), _cfg(tmp_path, "b", "two")
    assert NO_REPLY_ERRORS >= {"ModelError", "ModelUnreachable"}
    monkeypatch.setattr(runner, "run", lambda *a, **k: _result(None, "ModelError", "ModelUnreachable"))
    with pytest.raises(judge_mod.NoModelReply) as err:
        judge_mod.judge("need", base, cand, tasks, SEEDS, executor_for=scripted_for, environ={})
    text = str(err.value)
    assert text.startswith("2 of 3 attempts for the ")
    assert "(ModelError)" in text and "ModelUnreachable" not in text
    # the functions that just ran keep annotations that mean something (a test that runs them is what the mutation
    # harness credits for their signature lines)
    for fn in (judge_mod.judge, judge_mod._config, judge_mod._seeds, judge_mod._tasks, judge_mod._load_tasks,
               judge_mod._counted_before):
        typing.get_type_hints(fn, localns=dict(vars(runner)))
    kinds = {n: p.kind for n, p in inspect.signature(judge_mod.judge).parameters.items()}
    assert [n for n, k in kinds.items() if k is inspect.Parameter.KEYWORD_ONLY] == ["executor_for", "environ", "on_run"]


def test_a_task_file_linked_from_the_checkout_is_refused_for_being_inside_it(tmp_path):
    practice = Path(tanishi.__file__).resolve().parents[1] / "tanishi/arena/practice/tasks"
    target = min(practice.glob("*.yaml"))
    folder = tmp_path / "linked"
    folder.mkdir()
    (folder / "t.yaml").symlink_to(target)
    tasks, problem = judge_mod._load_tasks(folder)
    assert problem is not None and "inside this checkout" in problem
    assert tasks


def test_a_missing_tasks_folder_says_it_does_not_exist(tmp_path):
    assert judge_mod._load_tasks(tmp_path / "nope") == (
        [], "the tasks folder does not exist, so there are no held-out tasks")


def test_main_prints_the_decision_with_sorted_keys(monkeypatch, capsys):
    payload = {"zeta": 1, "alpha": 2, "decision": "accepted", "reason": "r"}
    monkeypatch.setattr(judge_mod, "judge", lambda *a, **k: judge_mod.Decision(payload))
    code = judge_mod.main(["--need", "n", "--baseline", "b", "--candidate", "c", "--tasks", "t"])
    out = capsys.readouterr().out.strip()
    assert code == 0
    assert out == json.dumps(payload, sort_keys=True) and out.index('"alpha"') < out.index('"zeta"')


def test_counting_skips_refused_and_later_attempts_but_keeps_counting():
    def attempt(aid, need="n", sha="s"):
        return core_events.emit(judge_mod.ATTEMPT_EVENT, {"attempt_id": aid, "need": need, "candidate_sha": sha},
                                actor=judge_mod.ACTOR)

    attempt("refused-one")  # first in the log, refused: must not stop the count
    core_events.emit(judge_mod.DECISION_EVENT, {"attempt_id": "refused-one", "decision": "refused"},
                     actor=judge_mod.ACTOR)
    attempt("other-need", need="m")
    attempt("counted-a")
    attempt("counted-b", sha="t")
    me = attempt("me")
    attempt("later")  # recorded after this attempt: not counted against it
    assert judge_mod._counted_before(me, "n", "s") == {"candidate": 1, "need": 2}
    assert judge_mod._counted_before(me, "n", None) == {"candidate": 0, "need": 2}


def test_the_funnel_does_not_judge_a_pair_when_either_arm_is_short_of_seeds(monkeypatch):
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    monkeypatch.setattr(north_star, "_rows", lambda *a, **k: [("b", "c", now.isoformat())])
    full, thin = [0.5] * north_star.JUDGED_MIN_SEEDS, [0.5] * (north_star.JUDGED_MIN_SEEDS - 1)
    for pair in ((full, thin), (thin, full)):
        monkeypatch.setattr(north_star, "seed_scores", lambda conn, b, c, pair=pair: pair)
        assert north_star._funnel(None, now - timedelta(days=1))["judged"] == 0
    monkeypatch.setattr(north_star, "seed_scores", lambda conn, b, c: (full, full))
    assert north_star._funnel(None, now - timedelta(days=1))["judged"] == 1


# ---------------------------------------------------------------- annotations, signatures and constants


def test_every_annotation_in_the_judge_resolves():
    assert resolve_all(fresh("tanishi.arena.judge"), vars(runner)) > 8  # judge's ExecutorFor names runner.Attempt


def test_judge_signature_shapes():
    judge_mod = fresh("tanishi.arena.judge")  # this copy runs the module's own lines now
    p = inspect.signature(judge_mod.judge).parameters
    assert [n for n, x in p.items() if x.kind is inspect.Parameter.KEYWORD_ONLY] == ["executor_for", "environ", "on_run"]
    assert [n for n, x in p.items() if x.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD] == [
        "need", "baseline", "candidate", "tasks_dir", "seeds"]
    hints = typing.get_type_hints(judge_mod.judge, localns=dict(vars(runner)))
    assert typing.get_origin(hints["executor_for"]) is not None and type(None) in typing.get_args(hints["executor_for"])
    assert hints["environ"] == collections.abc.Mapping[str, str] | None
    assert hints["baseline"] == str | os.PathLike and hints["return"] is judge_mod.Decision
    assert typing.get_type_hints(judge_mod.main)["argv"] == collections.abc.Sequence[str] | None
    assert typing.get_type_hints(judge_mod._seeds)["seeds"] == collections.abc.Sequence[int] | str | None


def test_exit_codes_are_distinct_and_documented():
    judge_mod = fresh("tanishi.arena.judge")
    assert (judge_mod.EXIT_JUDGED, judge_mod.EXIT_ERROR, judge_mod.EXIT_USAGE, judge_mod.EXIT_REFUSED) == (0, 1, 2, 3)
    assert judge_mod.Decision({"decision": "refused"}).exit_code == 3
    assert judge_mod.Decision({"decision": "accepted"}).exit_code == 0
