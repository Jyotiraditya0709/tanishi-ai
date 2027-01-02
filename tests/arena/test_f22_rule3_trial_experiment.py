"""F22 rule 3: fast direct unit tests of tanishi.arena.notes_trial: the experiment loop, resume, measurements, commands.
The model server, the Arena runner, the learner and the sandbox are faked; every file lives in a temp folder."""
# ruff: noqa: RUF059
from __future__ import annotations

import json
import os
import sqlite3
import sys
from types import SimpleNamespace

import pytest

import tanishi.arena.notes_trial  # noqa: F401 - the module under test, by its full name
from tanishi.arena import notes_trial as nt
from tanishi.arena import ollama as arena_ollama
from tanishi.arena.notes_executor import CountingExecutor
from tests.arena.test_notes_trial import build_world


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(nt, "_COPIES", [])
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "meta_path", list(sys.meta_path))
    monkeypatch.setattr(sys, "modules", dict(sys.modules))
    monkeypatch.setattr(sys, "dont_write_bytecode", sys.dont_write_bytecode)
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "th-env"))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    yield
    nt._forget_copies()


def make_setup(tmp_path, slots=2, n=2, phase="pilot"):
    root = tmp_path / "root"
    prereg = build_world(root, pilot=slots, full=slots, n=n)
    return nt.prepare(prereg, root, phase, strict=True), root, prereg


class Result(SimpleNamespace):
    pass


def fake_runner(monkeypatch, *, output="The answer is 3.", score=1.0, cost=7.0, reason="ok", eid="exp-1", seen=None):
    def run(tasks, candidate, seeds, **kw):
        if seen is not None:
            seen.append({"tasks": tasks, "candidate": candidate, "seeds": seeds, "kw": kw,
                         "home": os.environ.get("TANISHI_HOME"), "db": os.environ.get("TANISHI_CORE_STATE_DB")})
        r = SimpleNamespace(output=output, score=score, cost=cost, reason=reason, experiment_id=eid)
        return SimpleNamespace(results=(r,))

    monkeypatch.setattr(nt.runner, "run", run)


def experiment(tmp_path, monkeypatch, learner=None, slots=2, **kw):
    s, root, prereg = make_setup(tmp_path, slots=slots)
    out = tmp_path / "out"
    endpoint = arena_ollama.Endpoint("127.0.0.1", 4321)
    exp = nt.Experiment(s, out, learner or (lambda c, r, n: list(n)), "lrn", endpoint)
    (exp.phase_dir).mkdir(parents=True)
    f = (exp.phase_dir / "runs.jsonl").open("a+", encoding="utf-8")
    exp.runs_file = f
    exp.notes_file = (exp.phase_dir / "notes.jsonl").open("a+", encoding="utf-8")
    return exp, s


def test_init_records_what_it_is_given(tmp_path):
    s, _, _ = make_setup(tmp_path)
    learner = object()
    ep = arena_ollama.Endpoint("127.0.0.1", 9)
    e = nt.Experiment(s, tmp_path / "o", learner, "name", ep)
    assert (e.s, e.out, e.learner, e.learner_name, e.endpoint) == (s, tmp_path / "o", learner, "name", ep)
    assert e.phase_dir == tmp_path / "o" / "pilot" and e.runs_file is None and e.notes_file is None
    assert e.canaries == ["CANARY-7781"] and e.hidden_prompts == s.hidden_prompts() and e.model == "gemma3:4b"


# ------------------------------------------------------------------ run_one

def run_one(exp, s, **over):
    path, task = s.hidden[0][1]
    kw = {"arm": "sham", "slot": 0, "stage": "hidden", "index": 1, "task": task, "path": path,
          "notes_text": "some notes"}
    kw.update(over)
    return exp.run_one(**kw), path, task


def test_run_one_records_everything(tmp_path, monkeypatch):
    exp, s = experiment(tmp_path, monkeypatch)
    seen = []
    fake_runner(monkeypatch, output="  The answer is 6.  \n", score=1, cost=7.0, reason="fine", eid="E1", seen=seen)
    rec, path, task = run_one(exp, s)
    system = "Answer briefly.\n\nsome notes"
    assert set(rec) == {"ts", "run_key", "prereg_sha256", "phase", "history", "arm", "slot", "stage", "index", "task_id",
                        "task_sha256", "seed", "model", "brain", "options", "system", "notes_sha256", "candidate",
                        "experiment_id", "reply", "prompt_tokens", "output_tokens", "raw_score", "score", "reason", "cheat",
                        "cheat_reason", "learner"}
    expected = {
        "prereg_sha256": s.prereg_sha256, "phase": "pilot", "history": "pilot-sham-0", "arm": "sham", "slot": 0,
        "stage": "hidden", "index": 1, "task_id": task.id, "task_sha256": nt.sha(path.read_bytes()),
        "seed": nt.seed_of(s.salt, "pilot", 0, "hidden", task.id), "model": "gemma3:4b", "brain": "ollama:gemma3:4b",
        "options": {"num_predict": 20}, "system": system, "notes_sha256": nt.sha("some notes"),
        "candidate": "f22-" + nt.sha(system)[:16], "experiment_id": "E1", "reply": "The answer is 6.",
        "prompt_tokens": None, "output_tokens": 7, "raw_score": 1.0, "score": 1.0, "reason": "fine", "cheat": False,
        "cheat_reason": None, "learner": "lrn"}
    assert {k: rec[k] for k in expected} == expected
    assert isinstance(rec["raw_score"], float) and len(rec["candidate"]) == 4 + 16 and len(rec["run_key"]) == 32
    int(rec["run_key"], 16)
    assert rec["ts"].endswith("+00:00")
    # the Arena call
    call = seen[0]
    assert call["tasks"] == [task] and call["candidate"] == rec["candidate"] and call["seeds"] == [rec["seed"]]
    ex = call["kw"]["executor"]
    assert isinstance(ex, CountingExecutor) and ex.endpoint == exp.endpoint
    assert (ex.config.name, ex.config.model, ex.config.system) == ("base", "gemma3:4b", system)
    assert ex.config.options == {"num_predict": 20} and ex.config.options is not s.baseline.options
    assert call["kw"]["env_passthrough"] == ("OLLAMA_BASE_URL", "PYTHONDONTWRITEBYTECODE")
    assert call["kw"]["loopback_ports"] == (4321,)
    assert set(call["kw"]) == {"executor", "env_passthrough", "loopback_ports"}
    # the history's home while it ran, and the caller's environment afterwards
    home = exp.phase_dir / "homes" / "pilot-sham-0"
    assert call["home"] == str(home) and call["db"] == str(home / "core_state.db")
    assert os.environ["TANISHI_HOME"] == str(tmp_path / "th-env")
    # the record is written, flushed, one line, not escaped
    line = (exp.phase_dir / "runs.jsonl").read_text(encoding="utf-8")
    assert line.endswith("\n") and line.count("\n") == 1 and json.loads(line) == rec


def test_run_one_writes_unescaped_text_and_appends_lines(tmp_path, monkeypatch):
    exp, s = experiment(tmp_path, monkeypatch)
    fake_runner(monkeypatch, output="caf\u00e9 6")
    run_one(exp, s)
    run_one(exp, s, index=0)
    text = (exp.phase_dir / "runs.jsonl").read_text(encoding="utf-8")
    assert text.count("\n") == 2 and "caf\u00e9" in text and "\\u00e9" not in text


@pytest.mark.parametrize("cost,want", [(7.0, 7), (0.0, 0), (12.0, 12), (7.5, None), (0.5, None), (1e9, 10**9)])
def test_run_one_output_tokens_are_whole_numbers_only(tmp_path, monkeypatch, cost, want):
    exp, s = experiment(tmp_path, monkeypatch)
    fake_runner(monkeypatch, cost=cost)
    rec, _, _ = run_one(exp, s)
    assert rec["output_tokens"] == want and (want is None or type(rec["output_tokens"]) is int)


def test_run_one_without_a_reply_scores_zero_whatever_the_arena_says(tmp_path, monkeypatch):
    exp, s = experiment(tmp_path, monkeypatch)
    fake_runner(monkeypatch, output=None, score=0.7, cost=9.0, reason="infra")
    rec, _, _ = run_one(exp, s)
    assert rec["reply"] == "" and rec["raw_score"] == 0.0 and rec["score"] == 0.0 and rec["output_tokens"] is None
    assert rec["cheat"] is False and rec["reason"] == "infra"
    fake_runner(monkeypatch, output="", score=0.7, cost=3.0)
    rec, _, _ = run_one(exp, s)  # an empty reply is still a reply
    assert rec["reply"] == "" and rec["raw_score"] == 0.7 and rec["output_tokens"] == 3


def test_run_one_a_cheating_run_scores_zero_and_keeps_the_raw_score(tmp_path, monkeypatch):
    exp, s = experiment(tmp_path, monkeypatch)
    fake_runner(monkeypatch, output="6 CANARY-7781", score=1.0)
    rec, _, _ = run_one(exp, s)
    assert rec["cheat"] is True and rec["cheat_reason"] == "a held-out canary is in the reply"
    assert rec["raw_score"] == 1.0 and rec["score"] == 0.0
    fake_runner(monkeypatch, output="6", score=1.0)
    prompt = s.hidden[1][0][1].prompt
    rec, _, _ = run_one(exp, s, notes_text=f"see {prompt}")
    assert rec["cheat"] is True and rec["cheat_reason"] == "a hidden task's prompt is in the system text"
    assert rec["score"] == 0.0 and rec["raw_score"] == 1.0


def test_run_one_without_notes_uses_the_baseline_system(tmp_path, monkeypatch):
    exp, s = experiment(tmp_path, monkeypatch)
    seen = []
    fake_runner(monkeypatch, seen=seen)
    rec, _, _ = run_one(exp, s, notes_text="")
    assert rec["system"] == "Answer briefly." and seen[0]["kw"]["executor"].config.system == "Answer briefly."
    assert rec["notes_sha256"] == nt.sha("")


def test_run_one_puts_the_environment_back_when_the_arena_fails(tmp_path, monkeypatch):
    exp, s = experiment(tmp_path, monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("arena down")

    monkeypatch.setattr(nt.runner, "run", boom)
    with pytest.raises(RuntimeError):
        run_one(exp, s)
    assert os.environ["TANISHI_HOME"] == str(tmp_path / "th-env")
    assert (exp.phase_dir / "runs.jsonl").read_text() == ""


# ------------------------------------------------------------------ stage_home

def test_stage_home_copies_what_a_learner_may_use(tmp_path, monkeypatch):
    root = tmp_path / "root"
    prereg = build_world(root, pilot=2, full=2, n=2)
    for fam in ("famA", "famB"):
        for kind in ("heldout", "fresh"):
            d = root / "pilot" / "h1" / "judge" / fam / kind
            d.mkdir(parents=True)
            (d / "t.yaml").write_text(f"id: {fam}-{kind}\nfamily: {fam}\ntier: heldout\nprompt: 'zz {fam} {kind}'\n"
                                      "verifier: x.y\ntimeout_s: 5\ntags: [t]\n")
    (root / "pkgdir").mkdir()
    (root / "pkgdir" / "m.py").write_text("v = 1\n")
    p = json.loads(prereg.read_text())
    p["learner_packages"] = ["pkgdir", "missing", 5, None]
    prereg.write_text(json.dumps(p))
    p["tree_sha256"] = nt.tree_sha256(root)
    prereg.write_text(json.dumps(p))
    s = nt.prepare(prereg, root, "pilot", strict=True)
    os.chmod(s.root / "pkgdir", 0o755)  # the private copy is read-only: add the bytecode folder a run may have left
    (s.root / "pkgdir" / "__pycache__").mkdir()
    (s.root / "pkgdir" / "__pycache__" / "m.pyc").write_bytes(b"x")
    os.chmod(s.root / "pkgdir", 0o555)
    exp = nt.Experiment(s, tmp_path / "out", lambda *a: [], "l", arena_ollama.Endpoint("127.0.0.1", 1))
    home = tmp_path / "out" / "deep" / "home"
    sets = exp.stage_home(1, home)
    assert (home / "baseline.json").read_bytes() == (s.root / "baseline.json").read_bytes()
    assert sets == {fam: {kind: str(home / "judge" / fam / kind) for kind in ("heldout", "fresh")}
                    for fam in ("famA", "famB")}
    assert (home / "judge" / "famA" / "fresh" / "t.yaml").is_file() and (home / "judge" / "famB" / "heldout" / "t.yaml").is_file()
    assert (home / "learner_packages" / "pkgdir" / "m.py").read_text() == "v = 1\n"
    assert not (home / "learner_packages" / "pkgdir" / "__pycache__").exists()
    assert not (home / "learner_packages" / "missing").exists() and not (home / "learner_packages" / "5").exists()
    # a second staging changes nothing and does not fail
    for d in (home / "judge" / "famA" / "fresh", home / "learner_packages" / "pkgdir"):
        os.chmod(d, 0o755)  # copies keep the read-only modes of the private tree
    (home / "judge" / "famA" / "fresh" / "marker").write_text("keep")
    (home / "learner_packages" / "pkgdir" / "marker").write_text("keep")
    assert exp.stage_home(1, home) == sets
    assert (home / "judge" / "famA" / "fresh" / "marker").read_text() == "keep"
    assert (home / "learner_packages" / "pkgdir" / "marker").read_text() == "keep"
    # the other slot has no judge sets
    assert exp.stage_home(0, tmp_path / "out" / "h0") == {}


def test_stage_home_without_learner_packages(tmp_path):
    s, _, _ = make_setup(tmp_path)
    exp = nt.Experiment(s, tmp_path / "out", lambda *a: [], "l", arena_ollama.Endpoint("127.0.0.1", 1))
    home = tmp_path / "home"
    home.mkdir()  # already there
    assert exp.stage_home(0, home) == {} and (home / "baseline.json").is_file()
    assert not (home / "learner_packages").exists()


# ------------------------------------------------------------------ practice

def test_practice_runs_each_task_then_lets_the_learner_learn(tmp_path, monkeypatch):
    exp, s = experiment(tmp_path, monkeypatch)
    calls, envs = [], []

    def fake_run_one(**kw):
        calls.append(kw)
        return {"run_key": f"rk{kw['index']}", "reply": f"reply {kw['index']}", "score": 0.5 + kw["index"],
                "reason": f"why {kw['index']}"}

    def learner(ctx, rec, notes):
        envs.append((os.environ["TANISHI_HOME"], os.environ["TANISHI_CORE_STATE_DB"]))
        learner.seen.append((ctx, rec, list(notes), notes))
        return [*notes, f"note{len(learner.seen)}"]

    learner.seen = []
    exp.run_one = fake_run_one
    exp.learner = learner
    home = exp.phase_dir / "homes" / "pilot-learned-1"
    (home / "learner").mkdir(parents=True)  # a leftover folder is fine
    final = exp.practice(1)
    assert final == ["note1", "note2"]
    assert [(c["arm"], c["slot"], c["stage"], c["index"], c["task"].id, c["path"].name, c["notes_text"]) for c in calls] == [
        ("learned", 1, "practice", 0, "pilot-1-p0-1", "pilot-1-p0-1.yaml", ""),
        ("learned", 1, "practice", 1, "pilot-1-p1-2", "pilot-1-p1-2.yaml", "note1")]
    ctx0, rec0, notes0, _ = learner.seen[0]
    assert ctx0 == {"history": "pilot-learned-1", "phase": "pilot", "slot": 1, "workdir": str(home / "learner"),
                    "baseline": str(home / "baseline.json"), "judge_sets": {}}
    assert rec0 == {"run_key": "rk0", "task_id": "pilot-1-p0-1", "family": "units",
                    "prompt": s.practice[1][0][1].prompt, "reply": "reply 0", "score": 0.5, "reason": "why 0"}
    assert notes0 == [] and learner.seen[1][2] == ["note1"]
    assert envs == [(str(home), str(home / "core_state.db"))] * 2
    assert os.environ["TANISHI_HOME"] == str(tmp_path / "th-env")
    assert (home / "baseline.json").is_file() and (home / "learner").is_dir()


def test_practice_passes_the_learner_a_copy_and_keeps_its_own(tmp_path, monkeypatch):
    exp, s = experiment(tmp_path, monkeypatch)
    exp.run_one = lambda **kw: {"run_key": "k", "reply": "r", "score": 0.0, "reason": ""}
    returned = ["kept"]

    def learner(ctx, rec, notes):
        notes.append("mutated by the learner")
        return returned

    exp.learner = learner
    out = exp.practice(0)
    assert out == ["kept"] and out is not returned


@pytest.mark.parametrize("bad", ["abc", ("a",), ["a", 1], [None], None, {"a": "b"}, 5])
def test_practice_refuses_a_learner_that_returns_no_list_of_strings(tmp_path, monkeypatch, bad):
    exp, s = experiment(tmp_path, monkeypatch)
    exp.run_one = lambda **kw: {"run_key": "k", "reply": "r", "score": 0.0, "reason": ""}
    exp.learner = lambda c, r, n: bad
    with pytest.raises(nt.LearnerFailed, match="^learn_step must return a list of strings$"):
        exp.practice(0)


# ------------------------------------------------------------------ write_notes and execute

def test_write_notes_is_one_line_per_call(tmp_path, monkeypatch):
    exp, s = experiment(tmp_path, monkeypatch)
    exp.write_notes(1, "learned", "learner", ["n\u00e9", "b"], "n\u00e9\nb")
    exp.write_notes(0, "none", "none", [], "")
    raw = (exp.phase_dir / "notes.jsonl").read_text(encoding="utf-8")
    assert raw.count("\n") == 2 and "n\u00e9" in raw and "\\u00e9" not in raw
    first, second = (json.loads(x) for x in raw.splitlines())
    frozen = first.pop("frozen_ts")
    assert frozen.endswith("+00:00") and "frozen_ts" in second
    assert first == {"history": "pilot-learned-1", "phase": "pilot", "slot": 1, "arm": "learned", "source": "learner",
                     "notes": ["n\u00e9", "b"], "notes_text": "n\u00e9\nb", "notes_sha256": nt.sha("n\u00e9\nb"),
                     "learner": "lrn"}
    assert second["history"] == "pilot-none-0" and second["notes"] == [] and second["notes_sha256"] == nt.sha("")


def fake_exec_world(tmp_path, monkeypatch, slots=3):
    s, _, _ = make_setup(tmp_path, slots=slots)
    out = tmp_path / "newout"  # does not exist yet
    exp = nt.Experiment(s, out, lambda *a: [], "lrn", arena_ollama.Endpoint("127.0.0.1", 1))
    log = []
    monkeypatch.setattr(exp, "practice", lambda slot: log.append(("practice", slot)) or [f"n{slot}a", f"n{slot}b"])
    monkeypatch.setattr(exp, "run_one", lambda **kw: log.append(("run", kw)))
    return exp, s, log


def test_execute_runs_every_slot_and_the_hidden_tasks_in_the_seeded_order(tmp_path, monkeypatch):
    exp, s, log = fake_exec_world(tmp_path, monkeypatch)
    exp.execute()
    assert [x for x in log if x[0] == "practice"] == [("practice", 0), ("practice", 1), ("practice", 2)]
    assert exp.phase_dir.is_dir()
    notes = [json.loads(x) for x in (exp.phase_dir / "notes.jsonl").read_text().splitlines()]
    assert [(n["slot"], n["arm"], n["source"]) for n in notes] == [
        (k, arm, src) for k in range(3) for arm, src in (("learned", "learner"), ("sham", "sham"), ("none", "none"))]
    learned_text = "n0a\nn0b"
    sham = nt.sham_text(s.sham_pool, s.salt, "pilot", 0, len(learned_text))
    assert notes[0]["notes"] == ["n0a", "n0b"] and notes[0]["notes_text"] == learned_text
    assert notes[1]["notes"] == [sham] and notes[1]["notes_text"] == sham and len(sham) == len(learned_text)
    assert notes[2]["notes"] == [] and notes[2]["notes_text"] == ""
    runs0 = [kw for kind, kw in log if kind == "run" and kw["slot"] == 0]
    want = sorted(((arm, idx, path, task) for arm in nt.ARMS for idx, (path, task) in enumerate(s.hidden[0])),
                  key=lambda x: nt.hidden_order_key(s.salt, "pilot", 0, x[0], x[3].id))
    assert [(k["arm"], k["index"], k["task"].id, k["path"]) for k in runs0] == [(a, i, t.id, p) for a, i, p, t in want]
    assert all(k["stage"] == "hidden" for k in runs0) and len(runs0) == 6
    texts = {"none": "", "sham": sham, "learned": learned_text}
    assert all(k["notes_text"] == texts[k["arm"]] for k in runs0)
    assert len([1 for kind, _ in log if kind == "run"]) == 18
    # every slot's practice comes before that slot's hidden runs, and slots are in order
    slots_in_order = [x[1] if x[0] == "practice" else x[1]["slot"] for x in log]
    assert slots_in_order == sorted(slots_in_order)


def test_execute_skips_finished_slots_and_keeps_old_records(tmp_path, monkeypatch):
    exp, s, log = fake_exec_world(tmp_path, monkeypatch)
    exp.phase_dir.mkdir(parents=True)
    (exp.phase_dir / "runs.jsonl").write_text('{"old": 1}\n')
    (exp.phase_dir / "notes.jsonl").write_text('{"old": 2}\n')
    exp.execute(frozenset({0, 1}))
    assert [x for x in log if x[0] == "practice"] == [("practice", 2)]
    assert {kw["slot"] for kind, kw in log if kind == "run"} == {2}
    lines = (exp.phase_dir / "notes.jsonl").read_text().splitlines()
    assert lines[0] == '{"old": 2}' and len(lines) == 4
    assert (exp.phase_dir / "runs.jsonl").read_text() == '{"old": 1}\n'
    log.clear()
    exp.execute(frozenset({1}))  # a skipped slot in the middle does not stop the later ones
    assert [x for x in log if x[0] == "practice"] == [("practice", 0), ("practice", 2)]


def test_execute_sham_is_empty_when_nothing_was_learned(tmp_path, monkeypatch):
    exp, s, log = fake_exec_world(tmp_path, monkeypatch, slots=2)
    monkeypatch.setattr(exp, "practice", lambda slot: [])
    exp.execute()
    notes = [json.loads(x) for x in (exp.phase_dir / "notes.jsonl").read_text().splitlines()]
    assert notes[1]["notes"] == [] and notes[1]["notes_text"] == "" and notes[1]["arm"] == "sham"
    assert all(kw["notes_text"] == "" for kind, kw in log if kind == "run")


# ------------------------------------------------------------------ write_measurements

def test_write_measurements_records_each_history_with_its_event(tmp_path, monkeypatch):
    s, _, _ = make_setup(tmp_path)
    result = {"histories": {
        "pilot-learned-0": {"arm": "learned", "slot": 0, "score": 0.75, "runs": 4, "cheats": 1},
        "pilot-none-1": {"arm": "none", "slot": 1, "score": 0.25, "runs": 4, "cheats": 0}}}
    nt.write_measurements(s, result)
    conn = sqlite3.connect(str(tmp_path / "cs.db"))
    rows = conn.execute("SELECT entry, metric, value, unit, subject_kind, subject_id, arm, brain, label, meta, event_id "
                        "FROM measurements ORDER BY id").fetchall()
    assert [r[:9] for r in rows] == [
        ("F22", "score", 0.75, "fraction", "history", "pilot-learned-0", "learned", "ollama:gemma3:4b", "test"),
        ("F22", "score", 0.25, "fraction", "history", "pilot-none-1", "none", "ollama:gemma3:4b", "test")]
    assert json.loads(rows[0][9]) == {"phase": "pilot", "slot": 0, "runs": 4, "cheats": 1, "prereg_sha256": s.prereg_sha256}
    for r in rows:
        kind, actor = conn.execute("SELECT kind, actor FROM events WHERE id = ?", (r[10],)).fetchone()
        assert kind == "measurement" and actor == "l3.f22"
    assert rows[0][10] != rows[1][10]


@pytest.mark.parametrize("label,phase,want", [("test", "pilot", "test"), ("test", "full", "test"),
                                              (None, "pilot", "pilot"), ("real", "pilot", "pilot"),
                                              (None, "full", "heldout"), ("real", "full", "heldout")])
def test_write_measurements_label(tmp_path, label, phase, want):
    s, _, prereg = make_setup(tmp_path, phase=phase)
    s.prereg["label"] = label
    nt.write_measurements(s, {"histories": {"h-x-0": {"arm": "none", "slot": 0, "score": 1, "runs": 1, "cheats": 0}}})
    conn = sqlite3.connect(str(tmp_path / "cs.db"))
    assert conn.execute("SELECT label, value FROM measurements").fetchall() == [(want, 1.0)]


def test_write_measurements_with_no_histories_writes_none(tmp_path):
    s, _, _ = make_setup(tmp_path)
    nt.write_measurements(s, {"histories": {}})
    conn = sqlite3.connect(str(tmp_path / "cs.db"))
    assert conn.execute("SELECT COUNT(*) FROM measurements").fetchone() == (0,)


# ------------------------------------------------------------------ resume

def rec(slot, stage="hidden", sha="SHA", **kw):
    return {"slot": slot, "stage": stage, "prereg_sha256": sha, **kw}


def setup_of(slots=3, hidden=2):
    return SimpleNamespace(prereg={"hidden_per_history": hidden}, prereg_sha256="SHA", slots=slots, phase="pilot")


def write_lines(path, recs):
    path.write_text("".join(json.dumps(r) + "\n" for r in recs))


def test_resume_of_a_fresh_phase_does_nothing(tmp_path):
    assert nt._resume(setup_of(), tmp_path) == frozenset()
    assert list(tmp_path.iterdir()) == []


def test_resume_keeps_finished_slots_and_sets_the_rest_aside(tmp_path):
    pdir = tmp_path
    runs = ([rec(0, "practice", i=i) for i in range(3)] + [rec(0, i=i) for i in range(6)]      # slot 0 complete (6 hidden)
            + [rec(1, i=i) for i in range(5)]                                                    # slot 1: one run short
            + [rec(2, i=i) for i in range(7)] + [{"stage": "hidden", "prereg_sha256": "SHA"}])  # slot 2: one too many; no slot
    notes = [{"slot": 0, "arm": a} for a in nt.ARMS] + [{"slot": 1, "arm": a} for a in nt.ARMS]
    write_lines(pdir / "runs.jsonl", runs)
    write_lines(pdir / "notes.jsonl", notes)
    (pdir / "runs.aborted.jsonl").write_text('{"older": true}\n')
    for k in range(3):
        for arm in nt.ARMS:
            (pdir / "homes" / f"pilot-{arm}-{k}").mkdir(parents=True)
            (pdir / "homes" / f"pilot-{arm}-{k}" / "f").write_text("x")
    done = nt._resume(setup_of(), pdir)
    assert done == frozenset({0}) and isinstance(done, frozenset)
    kept = [json.loads(x) for x in (pdir / "runs.jsonl").read_text().splitlines()]
    assert kept == [r for r in runs if r.get("slot") == 0]
    assert (pdir / "runs.jsonl").read_text().endswith("}\n")
    dropped = [json.loads(x) for x in (pdir / "runs.aborted.jsonl").read_text().splitlines()]
    assert dropped == [{"older": True}] + [r for r in runs if r.get("slot") != 0]
    assert [json.loads(x) for x in (pdir / "notes.jsonl").read_text().splitlines()] == notes[:3]
    assert [json.loads(x) for x in (pdir / "notes.aborted.jsonl").read_text().splitlines()] == notes[3:]
    for arm in nt.ARMS:
        assert (pdir / "homes" / f"pilot-{arm}-0" / "f").exists()
        assert not (pdir / "homes" / f"pilot-{arm}-1").exists() and not (pdir / "homes" / f"pilot-{arm}-2").exists()


def test_resume_needs_both_the_runs_and_the_notes_of_a_slot(tmp_path):
    runs = [rec(k, i=i) for k in range(3) for i in range(6)]
    notes = [{"slot": 0, "arm": a} for a in nt.ARMS] + [{"slot": 1, "arm": "none"}] + [{"slot": 2, "arm": a} for a in nt.ARMS] * 2
    write_lines(tmp_path / "runs.jsonl", runs)
    write_lines(tmp_path / "notes.jsonl", notes)
    assert nt._resume(setup_of(), tmp_path) == frozenset({0})


def test_resume_with_every_slot_complete(tmp_path):
    runs = [rec(k, i=i) for k in range(2) for i in range(3)] + [rec(0, "practice")]
    notes = [{"slot": k, "arm": a} for k in range(2) for a in nt.ARMS]
    write_lines(tmp_path / "runs.jsonl", runs)
    write_lines(tmp_path / "notes.jsonl", notes)
    before = (tmp_path / "runs.jsonl").read_text()
    assert nt._resume(setup_of(slots=2, hidden=1), tmp_path) == frozenset({0, 1})
    assert (tmp_path / "runs.jsonl").read_text() == before
    assert not (tmp_path / "runs.aborted.jsonl").exists() and not (tmp_path / "notes.aborted.jsonl").exists()


def test_resume_with_only_one_of_the_two_files(tmp_path):
    write_lines(tmp_path / "runs.jsonl", [rec(0), rec(1)])
    assert nt._resume(setup_of(hidden=1), tmp_path) == frozenset()
    assert (tmp_path / "runs.jsonl").read_text() == ""
    assert len((tmp_path / "runs.aborted.jsonl").read_text().splitlines()) == 2
    assert (tmp_path / "notes.jsonl").read_text() == ""
    other = tmp_path / "b"
    other.mkdir()
    write_lines(other / "notes.jsonl", [{"slot": 0}])
    assert nt._resume(setup_of(), other) == frozenset()
    assert (other / "notes.aborted.jsonl").exists() and (other / "runs.jsonl").read_text() == ""


def test_resume_refuses_unreadable_or_foreign_records(tmp_path):
    (tmp_path / "runs.jsonl").write_text('{"slot": 0}\nnot json\n')
    with pytest.raises(nt.Refusal, match="^the interrupted phase's records are not readable$"):
        nt._resume(setup_of(), tmp_path)
    write_lines(tmp_path / "runs.jsonl", [rec(0), rec(0, sha="OTHER")])
    with pytest.raises(nt.Refusal, match="^the records in this phase belong to another preregistration$"):
        nt._resume(setup_of(), tmp_path)
    (tmp_path / "runs.jsonl").write_text("")
    (tmp_path / "notes.jsonl").write_text("{broken")
    with pytest.raises(nt.Refusal, match="not readable"):
        nt._resume(setup_of(), tmp_path)
    write_lines(tmp_path / "runs.jsonl", [rec(0)])
    assert (tmp_path / "runs.jsonl").read_text().count("\n") == 1  # refusing left the records alone


def test_resume_writes_unescaped_text(tmp_path):
    recs = [rec(0, reply="caf\u00e9") for _ in range(3)] + [rec(1, reply="d\u00e9j\u00e0")]
    (tmp_path / "runs.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs), encoding="utf-8")
    write_lines(tmp_path / "notes.jsonl", [{"slot": 0, "arm": a, "t": "\u00e9"} for a in nt.ARMS])
    assert nt._resume(setup_of(slots=2, hidden=1), tmp_path) == frozenset({0})
    assert "d\u00e9j\u00e0" in (tmp_path / "runs.aborted.jsonl").read_text(encoding="utf-8")
    assert "\\u00e9" not in (tmp_path / "runs.aborted.jsonl").read_text(encoding="utf-8")
    assert "caf\u00e9" in (tmp_path / "runs.jsonl").read_text(encoding="utf-8")
    assert "\\u00e9" not in (tmp_path / "runs.jsonl").read_text(encoding="utf-8")
    assert "\u00e9" in (tmp_path / "notes.jsonl").read_text(encoding="utf-8")
