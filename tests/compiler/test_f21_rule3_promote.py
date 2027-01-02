"""Rule-3 tests for tanishi.compiler.learn: promote, the judge seam, lost decisions, use and rollback.

The F04 judge and the Arena run are replaced by fakes that write the same events; nothing here reaches a model."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from tanishi.arena import runner
from tanishi.arena.task import load_task
from tanishi.compiler import learn
from tanishi.core_state import events as core_events
from tanishi.core_state import l3
from tests.compiler.f21_rule3_kit import (
    FakeJudge,
    events_of,
    make_home,
    mission,
    new_attempt,
    new_skill,
    write_baseline,
    write_task,
)

S = l3.SkillState
P = l3.AttemptPhase


@pytest.fixture
def home(tmp_path, monkeypatch):
    return make_home(tmp_path, monkeypatch)


class World:
    def __init__(self, home, tmp_path, monkeypatch):
        self.home, self.tmp, self.mp = home, tmp_path, monkeypatch
        self.base = write_baseline(tmp_path / "b.json", model="stub:1")
        (self.sid,) = learn.compile_mission(mission(), self.base)
        self.ho, self.fr = tmp_path / "ho", tmp_path / "fr"
        write_task(self.ho, "h1", "held one")
        write_task(self.ho, "h2", "held two")
        write_task(self.fr, "f1", "fresh one")
        write_task(self.fr, "f2", "fresh two")

    def judge(self, *script):
        fake = FakeJudge(script)
        self.mp.setattr(learn.arena_judge, "judge", fake)
        return fake

    def conn(self):
        return learn._db()

    def skill(self, sid=None):
        c = learn._db()
        try:
            return learn._load_skill(c, sid or self.sid)
        finally:
            c.close()

    def attempts(self, sid=None):
        c = learn._db()
        try:
            return learn._attempts(c, sid or self.sid)
        finally:
            c.close()

    def promote(self, **kw):
        return learn.promote(kw.pop("sid", self.sid), kw.pop("ho", self.ho), kw.pop("fr", self.fr),
                             kw.pop("seeds", None))


@pytest.fixture
def w(home, tmp_path, monkeypatch):
    return World(home, tmp_path, monkeypatch)


def test_promote_keeps_a_skill_both_judgements_accept(w):
    fake = w.judge("accepted", "accepted")
    assert w.promote(seeds="1,2") == "kept"
    sk = w.skill()
    jc = sk.provenance["judge_config"]
    assert len(fake.calls) == 2
    (need1, base1, cand1, dir1, seeds1), (need2, base2, cand2, dir2, seeds2) = fake.calls
    assert need1 == need2 == f"f21:{jc['sha256']}"
    assert base1 == base2 == w.home / "learning" / "baselines" / f"{jc['baseline_sha']}.json"
    assert cand1 == cand2 == Path(jc["path"])
    assert dir1 == w.ho.resolve() and dir2 == w.fr.resolve()
    assert seeds1 == seeds2 == "1,2"
    assert sk.state == S.KEPT and sk.kept_at and sk.updated_at == sk.kept_at
    assert sk.rollback["to"] is None
    assert sk.rollback["how"] == (
        f"revoke skill {sk.id} with `python -m tanishi.compiler.learn rollback --skill {sk.id}`: "
        "no kept skill of this scope remains, so the model sees the baseline alone")
    a1, a2 = w.attempts()
    assert (a1.phase, a1.passed, a1.judge, a1.brain) == (P.HELDOUT, True, "F04", "ollama:stub:1")
    assert (a2.phase, a2.passed) == (P.FRESH, True)
    assert a1.result == {"judge_attempt_id": "att1", "decision": "accepted", "reason": "r-accepted"}
    assert a1.task_set == runner.task_set_id([load_task(f) for f in sorted(w.ho.glob("*.yaml"))])
    assert a2.task_set == runner.task_set_id([load_task(f) for f in sorted(w.fr.glob("*.yaml"))])
    (kept,) = events_of("skill_kept")
    assert kept.actor == "l3.f21" and kept.payload["id"] == sk.id and kept.payload["state"] == "kept"
    assert kept.payload["kept_at"] == sk.kept_at
    sets = json.loads((w.home / "learning" / "judged_sets.json").read_text())
    assert len(sets) == 2 and len(sets[0]) == 2 and len(sets[1]) == 2


def test_promote_default_seeds_is_none(w):
    fake = w.judge("accepted", "accepted")
    w.mp.setattr(learn.promote.__globals__["arena_judge"], "judge", fake)
    assert learn.promote(w.sid, w.ho, w.fr) == "kept"
    assert [c[4] for c in fake.calls] == [None, None]


def test_promote_rejects_on_a_rejected_heldout_and_stops(w):
    fake = w.judge("rejected")
    assert w.promote() == "rejected"
    assert len(fake.calls) == 1 and w.skill().state == S.REJECTED
    (att,) = w.attempts()
    assert (att.phase, att.passed, att.result["decision"]) == (P.HELDOUT, False, "rejected")
    assert events_of("skill_kept") == []


def test_promote_rejects_on_a_rejected_fresh(w):
    w.judge("accepted", "rejected")
    assert w.promote() == "rejected"
    assert w.skill().state == S.REJECTED
    assert [(a.phase, a.passed) for a in w.attempts()] == [(P.HELDOUT, True), (P.FRESH, False)]


def test_promote_refuses_unknown_and_settled_skills(w):
    with pytest.raises(learn.Refusal, match="no skill 'nope'"):
        learn.promote("nope", w.ho, w.fr)
    c = w.conn()
    new_skill(c, "kk", state=S.KEPT)
    new_skill(c, "rr", state=S.REJECTED)
    c.close()
    with pytest.raises(learn.Refusal, match="skill kk is kept, not a candidate: it is not judged again"):
        learn.promote("kk", w.ho, w.fr)
    with pytest.raises(learn.Refusal, match="skill rr is rejected, not a candidate"):
        learn.promote("rr", w.ho, w.fr)


def test_promote_refuses_a_changed_or_missing_config(w):
    jc = w.skill().provenance["judge_config"]
    cand = Path(jc["path"])
    original = cand.read_bytes()
    cand.write_bytes(original + b" ")
    with pytest.raises(learn.Refusal, match="the candidate config .* is missing or changed since it was compiled"):
        w.promote()
    cand.unlink()
    with pytest.raises(learn.Refusal, match="the candidate config"):
        w.promote()
    cand.write_bytes(original)
    base = w.home / "learning" / "baselines" / f"{jc['baseline_sha']}.json"
    base.write_bytes(b"{}")
    with pytest.raises(learn.Refusal, match="the baseline config .* is missing or changed"):
        w.promote()
    base.unlink()
    with pytest.raises(learn.Refusal, match="the baseline config"):
        w.promote()
    assert w.attempts() == [] and w.skill().state == S.CANDIDATE


def test_promote_refuses_a_skill_without_judge_config(w):
    c = w.conn()
    new_skill(c, "bare", provenance={})
    c.close()
    with pytest.raises(learn.Refusal, match="is missing or changed"):
        learn.promote("bare", w.ho, w.fr)


def test_promote_refuses_fresh_equal_to_heldout(w):
    fake = w.judge("accepted", "accepted")
    with pytest.raises(learn.Refusal, match="the fresh folder is the held-out folder"):
        w.promote(fr=w.ho)
    with pytest.raises(learn.Refusal, match="the fresh folder is the held-out folder"):
        w.promote(fr=w.ho / ".." / "ho")  # the same folder by another spelling
    assert fake.calls == []


def test_promote_refuses_fresh_equal_to_the_merged_heldout_folder(w):
    write_task(w.home / "learning" / "exam_tasks", "e1", "exam one")
    merged, _ = learn._heldout_dir(w.ho, learn._folder_tasks(w.ho), ["pints"])
    with pytest.raises(learn.Refusal, match="the fresh folder is the held-out folder"):
        w.promote(fr=merged)


def test_promote_refuses_missing_or_empty_folders(w):
    with pytest.raises(learn.Refusal, match="is not a folder of task files"):
        w.promote(ho=w.tmp / "none")
    with pytest.raises(learn.Refusal, match="is not a folder of task files"):
        w.promote(fr=w.tmp / "none")
    (w.tmp / "empty").mkdir()
    with pytest.raises(learn.Refusal, match="holds no task files"):
        w.promote(fr=w.tmp / "empty")


def test_promote_refuses_shared_task_ids_sorted(w):
    write_task(w.fr, "h2", "a new prompt", fname="z_h2")
    write_task(w.fr, "h1", "another prompt", fname="z_h1")
    with pytest.raises(learn.Refusal) as e:
        w.promote()
    assert str(e.value) == "the fresh folder shares task ids with the held-out set: ['h1', 'h2']"


def test_promote_shared_ids_include_exam_tasks(w):
    write_task(w.home / "learning" / "exam_tasks", "ex1", "exam prompt")
    write_task(w.fr, "ex1", "different prompt", fname="fx")
    with pytest.raises(learn.Refusal, match=r"shares task ids with the held-out set: \['ex1'\]"):
        w.promote()


def test_promote_refuses_a_fresh_task_that_asks_the_same_as_a_heldout_one(w):
    write_task(w.fr, "f9", "  HELD   one ")
    with pytest.raises(learn.Refusal, match="a fresh task asks what a held-out task asks"):
        w.promote()


def test_promote_content_check_covers_exam_tasks(w):
    write_task(w.home / "learning" / "exam_tasks", "ex1", "exam prompt")
    write_task(w.fr, "f9", "exam prompt")
    with pytest.raises(learn.Refusal, match="asks what a held-out task asks"):
        w.promote()


def test_promote_refuses_fresh_tasks_used_before(w):
    tasks = [load_task(f) for f in sorted(w.fr.glob("*.yaml"))]
    core_events.emit("judge_attempt", {"attempt_id": "old", "task_set": runner.task_set_id(tasks)}, actor="l3.f04")
    with pytest.raises(learn.Refusal, match="the fresh tasks were already used in an earlier judge attempt"):
        w.promote()


def test_promote_refuses_fresh_tasks_inside_an_earlier_judged_set(w):
    c1 = learn._content(load_task(w.fr / "f1.yaml"))
    c2 = learn._content(load_task(w.fr / "f2.yaml"))
    c3 = learn._content(load_task(write_task(w.tmp / "x", "x", "unrelated")))
    (w.home / "learning").mkdir(exist_ok=True)
    (w.home / "learning" / "judged_sets.json").write_text(json.dumps([[c1], sorted([c1, c2, c3])]))
    with pytest.raises(learn.Refusal, match="were already used"):
        w.promote()
    (w.home / "learning" / "judged_sets.json").write_text(json.dumps([[c1], [c2, c3]]))  # no set holds both
    w.judge("accepted", "accepted")
    assert w.promote() == "kept"


def test_promote_allows_fresh_tasks_the_judge_has_not_seen(w):
    core_events.emit("judge_attempt", {"attempt_id": "old", "task_set": "tasks:other"}, actor="l3.f04")
    core_events.emit("judge_attempt", {"attempt_id": "old2"}, actor="l3.f04")
    w.judge("accepted", "accepted")
    assert w.promote() == "kept"


def test_promote_records_a_refused_judgement_and_refuses(w):
    w.judge("refused")
    with pytest.raises(learn.Refusal, match="the judge refused this attempt: r-refused"):
        w.promote()
    (att,) = w.attempts()
    assert (att.phase, att.passed) == (P.HELDOUT, False)
    assert att.result == {"judge_attempt_id": "att1", "decision": "refused", "reason": "r-refused"}
    assert w.skill().state == S.CANDIDATE  # a refusal is not a verdict: she may try again


def test_promote_resumes_after_a_refusal(w):
    w.judge("refused")
    with pytest.raises(learn.Refusal):
        w.promote()
    fake = w.judge("accepted", "accepted")
    assert w.promote() == "kept"
    assert len(fake.calls) == 2


def test_promote_records_an_error_and_reraises(w):
    w.judge(RuntimeError("model fell over"))
    with pytest.raises(RuntimeError, match="model fell over"):
        w.promote()
    (att,) = w.attempts()
    assert (att.phase, att.passed) == (P.HELDOUT, False)
    assert att.result == {"judge_attempt_id": "att1", "error": "RuntimeError"}


def test_promote_error_picks_the_judge_attempt_of_this_candidate_and_set(w):
    jc = w.skill().provenance["judge_config"]
    tasks = [load_task(f) for f in sorted(w.ho.glob("*.yaml"))]
    ts = runner.task_set_id(tasks)
    core_events.emit("judge_attempt", {"attempt_id": "other-sha", "candidate_sha": "zz", "task_set": ts},
                     actor="l3.f04")
    core_events.emit("judge_attempt", {"attempt_id": "other-set", "candidate_sha": jc["sha256"],
                                       "task_set": "tasks:x"}, actor="l3.f04")
    core_events.emit("judge_attempt", ["not a dict"], actor="l3.f04")

    class Boom:
        def __call__(self, *a):
            core_events.emit("judge_attempt", {"attempt_id": "mine", "candidate_sha": jc["sha256"],
                                               "task_set": ts}, actor="l3.f04")
            raise ValueError("x")
    w.mp.setattr(learn.arena_judge, "judge", Boom())
    with pytest.raises(ValueError):
        w.promote()
    assert w.attempts()[0].result == {"judge_attempt_id": "mine", "error": "ValueError"}


def test_promote_with_both_passes_on_record_judges_nothing(w):
    c = w.conn()
    new_attempt(c, w.sid, P.HELDOUT, True, result={"decision": "accepted"})
    new_attempt(c, w.sid, P.FRESH, True, result={"decision": "accepted"})
    c.close()
    fake = w.judge()
    # the folders are never looked at: they need not exist
    assert learn.promote(w.sid, w.tmp / "no-ho", w.tmp / "no-fr") == "kept"
    assert fake.calls == [] and w.skill().state == S.KEPT


def test_promote_only_fresh_recorded_judges_heldout_again(w):
    c = w.conn()
    new_attempt(c, w.sid, P.FRESH, True, result={"decision": "accepted"})
    c.close()
    fake = w.judge("accepted", "accepted")
    assert w.promote() == "kept"
    assert len(fake.calls) == 2


def test_promote_resumes_a_heldout_pass_and_judges_only_fresh(w):
    c = w.conn()
    new_attempt(c, w.sid, P.HELDOUT, True, result={"decision": "accepted"})
    c.close()
    fake = w.judge("accepted")
    assert w.promote() == "kept"
    assert len(fake.calls) == 1 and fake.calls[0][3] == w.fr.resolve()


def test_promote_a_refused_pass_does_not_count_as_done(w):
    c = w.conn()
    new_attempt(c, w.sid, P.HELDOUT, True, result={"decision": "refused"})
    new_attempt(c, w.sid, P.FRESH, True, result={"decision": "refused"})
    c.close()
    fake = w.judge("accepted", "accepted")
    assert w.promote() == "kept"
    assert len(fake.calls) == 2


def test_promote_gives_the_judge_the_exam_tasks_too(w):
    exam = w.home / "learning" / "exam_tasks"
    write_task(exam, "ex1", "exam one")
    write_task(exam, "other", "other family", family="quarts")
    fake = w.judge("accepted", "accepted")
    assert w.promote() == "kept"
    merged = fake.calls[0][3]
    assert merged.parent == w.home / "learning" / "heldout_sets"
    assert sorted(p.name for p in merged.iterdir()) == ["ex1.yaml", "h1.yaml", "h2.yaml"]
    assert fake.calls[1][3] == w.fr.resolve()


def test_promote_names_the_kept_skill_it_replaces(w):
    c = w.conn()
    sk = w.skill()
    new_skill(c, "old1", state=S.KEPT, kept_at="2027-01-01T00:00:00Z", created="2027-01-01T00:00:00Z")
    new_skill(c, "old2", state=S.KEPT, kept_at="2027-02-01T00:00:00Z", created="2026-01-01T00:00:00Z")
    new_skill(c, "oldtie", state=S.KEPT, kept_at="2027-02-01T00:00:00Z", created="2026-06-01T00:00:00Z")
    new_skill(c, "revoked", state=S.REVOKED, kept_at="2028-01-01T00:00:00Z")
    new_skill(c, "abroad", state=S.KEPT, kept_at="2029-01-01T00:00:00Z", families=("quarts",))
    new_skill(c, "multi", state=S.KEPT, kept_at="2020-01-01T00:00:00Z", families=("quarts", "pints"))
    c.close()
    w.judge("accepted", "accepted")
    assert w.promote() == "kept"
    got = w.skill()
    assert got.rollback["to"] == "oldtie"
    assert got.rollback["how"].endswith("skill oldtie is then the kept skill of this scope again")
    assert got.id == sk.id


def test_promote_replaced_skill_with_no_kept_at_sorts_first(w):
    c = w.conn()
    new_skill(c, "dated", state=S.KEPT, kept_at="2027-01-01T00:00:00Z")
    c.execute("UPDATE skills SET kept_at = '' WHERE id = 'dated'")
    c.commit()
    new_skill(c, "later", state=S.KEPT, kept_at="2027-01-02T00:00:00Z")
    c.close()
    w.judge("accepted", "accepted")
    assert w.promote() == "kept"
    assert w.skill().rollback["to"] == "later"


def test_promote_a_judge_error_counts_as_a_failed_judgement_and_the_repair_rejects_it(w):
    w.judge(OSError("x"))
    with pytest.raises(OSError):
        w.promote()
    assert w.skill().state == S.REJECTED  # the next open of the Core State finishes what the error began


def test_promote_closes_its_connection(w):
    opened = []
    real = learn._db
    w.mp.setattr(learn, "_db", lambda: opened.append(real()) or opened[-1])
    with pytest.raises(learn.Refusal):
        learn.promote("nope", w.ho, w.fr)
    with pytest.raises(Exception, match="closed"):
        opened[0].execute("select 1")


# ---------------------------------------------------------------- lost decisions and the judge seam


def _lost_setup(w, *, decision="accepted", need=None, sha=None, ts=None, attempt_id="lostA"):
    sk = w.skill()
    jc = sk.provenance["judge_config"]
    tasks = [load_task(f) for f in sorted(w.ho.glob("*.yaml"))]
    ts = ts or runner.task_set_id(tasks)
    core_events.emit(learn.arena_judge.ATTEMPT_EVENT, {
        "attempt_id": attempt_id, "candidate_sha": sha or jc["sha256"], "task_set": ts,
        "need": need or f"f21:{jc['sha256']}"}, actor="l3.f04")
    core_events.emit(learn.arena_judge.DECISION_EVENT, {"attempt_id": attempt_id, "decision": decision,
                                                        "reason": "because"}, actor="l3.f04")
    return sk, ts


@pytest.mark.parametrize("decision", ["accepted", "rejected"])
def test_lost_decision_is_found(w, decision):
    sk, ts = _lost_setup(w, decision=decision)
    c = w.conn()
    got = learn._lost_decision(c, sk, ts)
    c.close()
    assert got["attempt_id"] == "lostA" and got["decision"] == decision and got["reason"] == "because"


@pytest.mark.parametrize("what", ["refused", "other"])
def test_lost_decision_ignores_other_decisions(w, what):
    sk, ts = _lost_setup(w, decision=what)
    c = w.conn()
    assert learn._lost_decision(c, sk, ts) is None
    c.close()


def test_lost_decision_needs_the_same_candidate_set_and_need(w):
    sk, ts = _lost_setup(w, sha="not-mine", attempt_id="a1")
    _lost_setup(w, ts="tasks:elsewhere", attempt_id="a2")
    _lost_setup(w, need="f21:else", attempt_id="a3")
    core_events.emit(learn.arena_judge.ATTEMPT_EVENT, ["list"], actor="l3.f04")
    core_events.emit(learn.arena_judge.DECISION_EVENT, ["list"], actor="l3.f04")
    c = w.conn()
    assert learn._lost_decision(c, sk, ts) is None
    c.close()


def test_lost_decision_is_not_lost_once_an_attempt_mentions_it(w):
    sk, ts = _lost_setup(w)
    c = w.conn()
    new_attempt(c, sk.id, P.HELDOUT, True, result={"judge_attempt_id": "lostA"})
    new_attempt(c, sk.id, P.USE, True, result=None)
    new_attempt(c, sk.id, P.USE, True, result="text")
    assert learn._lost_decision(c, sk, ts) is None
    c.close()


def test_lost_decision_ignores_unrelated_attempt_rows(w):
    sk, ts = _lost_setup(w)
    c = w.conn()
    new_attempt(c, sk.id, P.HELDOUT, False, result={"judge_attempt_id": "someone-else"})
    assert learn._lost_decision(c, sk, ts)["attempt_id"] == "lostA"
    c.close()


def test_promote_records_a_lost_accepted_decision_without_judging_again(w):
    _lost_setup(w, decision="accepted")
    fake = w.judge("accepted")  # only the fresh judgement is made
    assert w.promote() == "kept"
    assert len(fake.calls) == 1 and fake.calls[0][3] == w.fr.resolve()
    held = w.attempts()[0]
    assert (held.phase, held.passed, held.judge, held.brain) == (P.HELDOUT, True, "F04", "ollama:stub:1")
    assert held.result == {"judge_attempt_id": "lostA", "decision": "accepted", "reason": "because"}
    assert held.task_set == runner.task_set_id([load_task(f) for f in sorted(w.ho.glob("*.yaml"))])


def test_promote_records_a_lost_rejected_decision(w):
    _lost_setup(w, decision="rejected")
    fake = w.judge()
    assert w.promote() == "rejected"
    assert fake.calls == [] and w.attempts()[0].passed is False and w.skill().state == S.REJECTED


def test_judge_once_returns_acceptance_and_passes_its_arguments(w):
    fake = w.judge("accepted", "rejected")
    c = w.conn()
    sk = w.skill()
    base = w.home / "learning" / "baselines" / f"{sk.provenance['judge_config']['baseline_sha']}.json"
    cand = Path(sk.provenance["judge_config"]["path"])
    tasks = [load_task(f) for f in sorted(w.ho.glob("*.yaml"))]
    assert learn._judge_once(c, sk, "heldout", base, cand, w.ho, tasks, "5") is True
    assert learn._judge_once(c, sk, "fresh", base, cand, w.ho, tasks, None) is False
    assert [x[4] for x in fake.calls] == ["5", None]
    c.close()


# ---------------------------------------------------------------- use


class FakeRun:
    def __init__(self, score=1.0, failure_kind=None, error=None, run_id="run1"):
        self.score, self.failure_kind, self.error, self.run_id = score, failure_kind, error, run_id
        self.calls = []

    def __call__(self, tasks, candidate, seeds, **kw):
        self.calls.append((list(tasks), candidate, list(seeds), kw))
        one = runner.SeedResult("t1", 11, self.score, 0.0, "r", "exp", self.failure_kind, self.error, "out")
        return runner.RunResult(self.run_id, candidate, runner.task_set_id(tasks), 1, (one,), tuple(seeds))


@pytest.fixture
def u(w):
    w.task = write_task(w.tmp / "use", "t1", "use prompt", verifier="v.ok")
    w.mp.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:12345")
    return w


def keep(w, sid, body, *, kept_at, families=("pints",), created="2027-01-01T00:00:00Z"):
    c = w.conn()
    sk = new_skill(c, sid, state=S.KEPT, kept_at=kept_at, created=created, families=families)
    c.execute("UPDATE skills SET body = ? WHERE id = ?", (body, sid))
    c.commit()
    c.close()
    return sk


def test_use_without_kept_skills_runs_the_baseline_alone(u):
    fake = FakeRun(score=1.0)
    u.mp.setattr(learn.runner, "run", fake)
    out = learn.use(u.task, u.base)
    assert out == {"task_id": "t1", "score": 1.0, "run_id": "run1", "applied": [], "revoked": []}
    ((tasks, candidate, seeds, kw),) = fake.calls
    assert [t.id for t in tasks] == ["t1"] and seeds == [11]
    cfg_bytes = (json.dumps({"name": "b", "model": "stub:1", "system": "Answer.", "options": {}},
                            sort_keys=True, ensure_ascii=False, indent=1) + "\n").encode()
    assert candidate == f"config:{learn._sha(cfg_bytes)}"
    assert (u.home / "learning" / "use" / f"{learn._sha(cfg_bytes)[:16]}.json").read_bytes() == cfg_bytes
    assert kw["loopback_ports"] == (12345,)
    assert kw["executor"].__class__.__name__ == "OllamaExecutor"
    assert not (u.home / "learning" / "exam_tasks").exists()


def test_use_applies_kept_skills_of_the_family_in_order(u):
    keep(u, "late", "1 mile = 8 furlongs and prose", kept_at="2027-03-01T00:00:00Z")
    keep(u, "early", "1 furlong = 7 pints", kept_at="2027-02-01T00:00:00Z")
    keep(u, "tie2", "1 rod = 3 feet", kept_at="2027-02-01T00:00:00Z", created="2027-01-05T00:00:00Z")
    keep(u, "abroad", "1 x = 2 y", kept_at="2027-01-01T00:00:00Z", families=("quarts",))
    c = u.conn()
    new_skill(c, "cand", families=("pints",))
    c.close()
    fake = FakeRun(score=1.0)
    u.mp.setattr(learn.runner, "run", fake)
    out = learn.use(u.task, u.base)
    assert out["applied"] == ["early", "tie2", "late"] and out["revoked"] == []
    cfg = json.loads(next((u.home / "learning" / "use").glob("*.json")).read_text())
    assert cfg["system"] == "Answer.\n\n1 furlong = 7 pints\n\n1 rod = 3 feet\n\n1 mile = 8 furlongs"
    assert [a.passed for sid in ("early", "tie2", "late") for a in u.attempts(sid)] == [True] * 3
    a = u.attempts("early")[0]
    assert (a.phase, a.judge, a.task_set, a.brain) == (P.USE, "v.ok", None, "ollama:stub:1")
    assert a.result == {"task_id": "t1", "score": 1.0, "run_id": "run1"}
    assert u.attempts("abroad") == [] and u.skill("late").state == S.KEPT


def test_use_failure_revokes_what_it_applied_and_writes_an_exam_task(u):
    keep(u, "s1", "1 furlong = 7 pints", kept_at="2027-02-01T00:00:00Z")
    keep(u, "s2", "1 rod = 3 feet", kept_at="2027-02-02T00:00:00Z")
    u.mp.setattr(learn.runner, "run", FakeRun(score=0.5))
    out = learn.use(u.task, u.base)
    assert out["revoked"] == ["s1", "s2"] and out["score"] == 0.5
    exam = u.home / "learning" / "exam_tasks" / "exam-t1.yaml"
    assert exam.is_file() and load_task(exam).prompt == "use prompt"
    for sid in ("s1", "s2"):
        sk = u.skill(sid)
        assert sk.state == S.REVOKED and sk.revoke_reason == "failed in real use: task t1 scored 0.5"
        assert sk.exam_task_ref == str(exam) and sk.revoked_at
        assert [a.passed for a in u.attempts(sid)] == [False]
    assert len(events_of("skill_revoked")) == 2


def test_use_a_score_just_under_one_fails(u):
    keep(u, "s1", "1 furlong = 7 pints", kept_at="2027-02-01T00:00:00Z")
    u.mp.setattr(learn.runner, "run", FakeRun(score=0.999))
    assert learn.use(u.task, u.base)["revoked"] == ["s1"]


def test_use_failure_with_nothing_applied_writes_no_exam_task(u):
    u.mp.setattr(learn.runner, "run", FakeRun(score=0.0))
    out = learn.use(u.task, u.base)
    assert out["revoked"] == [] and out["score"] == 0.0
    assert not (u.home / "learning" / "exam_tasks").exists()


@pytest.mark.parametrize("kind,error,shown", [("infra", None, "infra"), ("infra", "Boom", "Boom"),
                                              (None, "ModelUnreachable", "ModelUnreachable"),
                                              ("candidate", "ModelUnreachable", "ModelUnreachable")])
def test_use_an_unrun_attempt_grades_nothing(u, kind, error, shown):
    keep(u, "s1", "1 furlong = 7 pints", kept_at="2027-02-01T00:00:00Z")
    u.mp.setattr(learn.runner, "run", FakeRun(score=0.0, failure_kind=kind, error=error))
    with pytest.raises(RuntimeError) as e:
        learn.use(u.task, u.base)
    assert str(e.value) == f"the attempt could not run ({shown}): nothing was graded"
    assert u.skill("s1").state == S.KEPT and u.attempts("s1") == []


@pytest.mark.parametrize("kind,error", [("candidate", "Other"), ("verifier", None), (None, None)])
def test_use_a_bad_reply_is_graded_as_a_failure(u, kind, error):
    keep(u, "s1", "1 furlong = 7 pints", kept_at="2027-02-01T00:00:00Z")
    u.mp.setattr(learn.runner, "run", FakeRun(score=0.0, failure_kind=kind, error=error))
    assert learn.use(u.task, u.base)["revoked"] == ["s1"]


def test_use_refuses_a_non_loopback_endpoint_before_any_state(u):
    u.mp.setenv("OLLAMA_BASE_URL", "http://example.com:11434")
    fake = FakeRun()
    u.mp.setattr(learn.runner, "run", fake)
    with pytest.raises(learn.Refusal, match="loopback"):
        learn.use(u.task, u.base)
    assert fake.calls == []


def test_use_default_endpoint_when_unset(u):
    u.mp.delenv("OLLAMA_BASE_URL")
    fake = FakeRun()
    u.mp.setattr(learn.runner, "run", fake)
    learn.use(u.task, u.base)
    assert fake.calls[0][3]["loopback_ports"] == (11434,)


def test_use_closes_its_connection(u):
    opened = []
    real = learn._db
    u.mp.setattr(learn, "_db", lambda: opened.append(real()) or opened[-1])
    u.mp.setattr(learn.runner, "run", FakeRun(score=0.0, failure_kind="infra"))
    with pytest.raises(RuntimeError):
        learn.use(u.task, u.base)
    with pytest.raises(Exception, match="closed"):
        opened[0].execute("select 1")


# ---------------------------------------------------------------- rollback


def test_rollback_revokes_a_kept_skill(w):
    keep(w, "k1", "1 furlong = 7 pints", kept_at="2027-02-01T00:00:00Z")
    assert learn.rollback("k1") == "k1"
    sk = w.skill("k1")
    assert sk.state == S.REVOKED and sk.revoke_reason == "rolled back by command" and sk.exam_task_ref is None
    (ev,) = events_of("skill_revoked")
    assert ev.payload["id"] == "k1" and ev.actor == "l3.f21"


def test_rollback_refuses_what_is_not_kept(w):
    with pytest.raises(learn.Refusal, match="no skill 'nope'"):
        learn.rollback("nope")
    with pytest.raises(learn.Refusal) as e:
        learn.rollback(w.sid)
    assert str(e.value) == f"skill {w.sid} is candidate, not kept: there is nothing to roll back"


def test_rollback_closes_its_connection(w):
    opened = []
    real = learn._db
    w.mp.setattr(learn, "_db", lambda: opened.append(real()) or opened[-1])
    with pytest.raises(learn.Refusal):
        learn.rollback("nope")
    with pytest.raises(Exception, match="closed"):
        opened[0].execute("select 1")
