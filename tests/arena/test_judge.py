"""F04 builder tests: the judge decides by the gate, refuses what it must, and counts and caps every attempt.

Most tests use a scripted executor (no model) through the Python entry `judge.judge`; the end-to-end tests at the
bottom run `python -m tanishi.arena.judge` against a fake Ollama on 127.0.0.1 (macOS: the loopback grant needs
sandbox-exec).
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from judge_fakes import FakeOllama, scripted_for, write_tasks

from tanishi.arena import judge as judge_mod
from tanishi.arena import runner
from tanishi.arena.judge import DEFAULT_SEEDS, judge
from tanishi.arena.task import load_task
from tanishi.core_state import events
from tanishi.observability import causal

REPO = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
SEEDS = [21, 22, 23, 24, 25]


def _cfg(tmp_path, name, system, **extra):
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps({"name": name, "model": "gemma3:4b", "system": system,
                                "options": {"temperature": 0.7, "num_predict": 40}, **extra}))
    return path


@pytest.fixture
def setup(tmp_path):
    tasks = write_tasks(tmp_path / "heldout", n=1)  # one task keeps each judgement to 10 Arena attempts
    return {"tasks": tasks, "right": _cfg(tmp_path, "right", "right"), "wrong": _cfg(tmp_path, "wrong", "wrong"),
            "half": _cfg(tmp_path, "half", "half"), "tmp": tmp_path}


def _judge(s, base, cand, need="arith", seeds=SEEDS, **kw):
    return judge(need, s[base], s[cand], s["tasks"], seeds, executor_for=scripted_for, environ=kw.pop("environ", {}),
                 **kw)


def _events(kind):
    return [e.payload for e in events.iter_events(kind)]


def _rows(outer_db):
    return outer_db.execute("SELECT candidate, task_set, seed, score, meta FROM experiments").fetchall()


def _sha(path):
    import hashlib

    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


# --- the gate decides ------------------------------------------------------------------------------------------


def test_a_helpful_candidate_is_accepted_by_the_gate(setup, outer_db):
    d = _judge(setup, "wrong", "right")
    assert d.decision == "accepted" and d.exit_code == 0
    p = d.payload
    assert p["verdict"]["real"] is True and p["verdict"]["effect"] == pytest.approx(1.0)
    assert p["scores"] == {"baseline": {str(s): 0.0 for s in SEEDS}, "candidate": {str(s): 1.0 for s in SEEDS}}
    assert p["counts"] == {"candidate": 1, "need": 1}
    assert p["caps"] == {"per_candidate": 3, "per_need": 10}


def test_a_harmful_candidate_is_rejected(setup, outer_db):
    d = _judge(setup, "right", "wrong")
    assert d.decision == "rejected" and d.exit_code == 0
    assert d.payload["verdict"]["real"] is False and d.payload["verdict"]["effect"] == pytest.approx(-1.0)


def test_noise_is_left_to_the_gate(setup, outer_db):
    # "half" is right on even seeds only: against "wrong" the gain (0.4) is real only if the gate says so.
    d = _judge(setup, "wrong", "half")
    base = [d.payload["scores"]["baseline"][str(s)] for s in SEEDS]
    cand = [d.payload["scores"]["candidate"][str(s)] for s in SEEDS]
    from tanishi.observability.attribution import is_real_gain

    assert d.payload["verdict"]["real"] is is_real_gain(base, cand).real
    assert d.decision == ("accepted" if d.payload["verdict"]["real"] else "rejected")


def test_the_gate_is_called_once_with_the_seeds_and_the_arms(setup, outer_db, monkeypatch):
    calls = []
    real = causal.verify_gain

    def spy(run_fn, baseline, candidate, seeds, **kw):
        calls.append((str(baseline), str(candidate), list(seeds)))
        return real(run_fn, baseline, candidate, seeds, **kw)

    monkeypatch.setattr(causal, "verify_gain", spy)
    _judge(setup, "wrong", "right")
    assert calls == [(f"config:{_sha(setup['wrong'])}", f"config:{_sha(setup['right'])}", SEEDS)]


def test_arena_rows_are_two_arms_by_seeds_by_tasks_with_the_gate_seeds(setup, outer_db):
    setup = {**setup, "tasks": write_tasks(setup["tmp"] / "three")}
    d = _judge(setup, "wrong", "right")
    tasks = [load_task(p) for p in sorted(setup["tasks"].glob("*.yaml"))]
    rows = _rows(outer_db)
    assert len(rows) == 2 * len(SEEDS) * len(tasks)
    assert {seed for _, _, seed, _, _ in rows} == set(SEEDS)
    assert {ts for _, ts, _, _, _ in rows} == {runner.task_set_id(tasks)} == {d.payload["task_set"]}
    prefixes = {_sha(setup["wrong"])[:16], _sha(setup["right"])[:16]}
    assert all(any(p in cand for p in prefixes) for cand, _, _, _, _ in rows)
    assert {json.loads(m)["run_id"] for *_, m in rows} == set(d.payload["arena_runs"])
    assert len(d.payload["arena_runs"]) == 2 * len(SEEDS)


def test_default_seeds_are_committed_and_enough():
    assert len(set(DEFAULT_SEEDS)) == len(DEFAULT_SEEDS) >= causal.MIN_SEEDS


def test_default_seeds_are_used_without_a_list(setup, outer_db):
    d = _judge(setup, "wrong", "right", seeds=None)
    assert d.payload["seeds"] == list(DEFAULT_SEEDS)
    assert {seed for _, _, seed, _, _ in _rows(outer_db)} == set(DEFAULT_SEEDS)


# --- every attempt is recorded ---------------------------------------------------------------------------------


def test_attempt_then_decision_events_on_a_verified_chain(setup, outer_db):
    d = _judge(setup, "wrong", "right")
    (attempt,) = _events("judge_attempt")
    (decision,) = _events("judge_decision")
    assert decision == d.payload
    assert attempt == {"attempt_id": d.payload["attempt_id"], "need": "arith", "candidate_sha": _sha(setup["right"]),
                       "baseline_sha": _sha(setup["wrong"]), "task_set": d.payload["task_set"], "seeds": SEEDS}
    kinds = [e.kind for e in events.iter_events() if e.kind.startswith("judge_")]
    assert kinds == ["judge_attempt", "judge_decision"]
    assert events.verify_chain(outer_db) == (True, None)


def test_attempt_ids_are_unique(setup, outer_db):
    ids = {_judge(setup, "wrong", "right").payload["attempt_id"] for _ in range(2)}
    assert len(ids) == 2


# --- refused, not judged ---------------------------------------------------------------------------------------


def _assert_refused(d, outer_db, word):
    assert d.decision == "refused" and d.exit_code == 3
    assert word in d.payload["reason"].lower()
    assert d.payload["verdict"] is None and d.payload["scores"] is None and d.payload["arena_runs"] == []
    assert _rows(outer_db) == []
    assert [p["attempt_id"] for p in _events("judge_attempt")][-1] == d.payload["attempt_id"]


@pytest.mark.parametrize("seeds", [[1, 2, 3, 4], [1, 2, 3, 4, 4], "1,2,3", "1,2,3,4,4", "1,2,x,4,5", []])
def test_too_few_or_repeated_seeds_are_refused(setup, outer_db, seeds, monkeypatch):
    monkeypatch.setattr(causal, "verify_gain", lambda *a, **k: pytest.fail("the gate must not run"))
    _assert_refused(_judge(setup, "wrong", "right", seeds=seeds), outer_db, "seed")


def test_tasks_that_are_not_held_out_are_refused(setup, outer_db):
    write_tasks(setup["tmp"] / "practice", tier="practice")
    d = judge("arith", setup["wrong"], setup["right"], setup["tmp"] / "practice", SEEDS, executor_for=scripted_for,
              environ={})
    _assert_refused(d, outer_db, "held-out")


def test_one_public_task_among_held_out_ones_is_refused(setup, outer_db):
    from judge_fakes import task_yaml

    (setup["tasks"] / "t9.yaml").write_text(task_yaml("pub-4", "2+2?", tier="practice"))
    _assert_refused(_judge(setup, "wrong", "right"), outer_db, "held-out")


def test_the_public_practice_set_is_refused(setup, outer_db):
    d = judge("arith", setup["wrong"], setup["right"], REPO / "tanishi/arena/practice/tasks", SEEDS,
              executor_for=scripted_for, environ={})
    _assert_refused(d, outer_db, "held-out")


def test_held_out_tier_tasks_inside_the_checkout_are_refused(setup, outer_db, tmp_path):
    inside = HERE / f"_judge_tmp_{os.getpid()}"
    try:
        write_tasks(inside)
        d = judge("arith", setup["wrong"], setup["right"], inside, SEEDS, executor_for=scripted_for, environ={})
    finally:
        for f in inside.glob("*.yaml"):
            f.unlink()
        inside.rmdir()
    _assert_refused(d, outer_db, "held-out")


def test_a_task_file_linked_from_the_checkout_is_refused(setup, outer_db, tmp_path):
    folder = tmp_path / "linked"
    folder.mkdir()
    (folder / "t.yaml").symlink_to(REPO / "tanishi/arena/practice/tasks/date_arith.yaml")
    d = judge("arith", setup["wrong"], setup["right"], folder, SEEDS, executor_for=scripted_for, environ={})
    _assert_refused(d, outer_db, "held-out")


@pytest.mark.parametrize("folder", ["missing", "empty"])
def test_no_tasks_is_refused(setup, outer_db, folder):
    (setup["tmp"] / "empty").mkdir()
    d = judge("arith", setup["wrong"], setup["right"], setup["tmp"] / folder, SEEDS, executor_for=scripted_for,
              environ={})
    _assert_refused(d, outer_db, "held-out")


def test_a_config_that_is_not_the_shape_is_refused(setup, outer_db):
    bad = _cfg(setup["tmp"], "bad", "right", tools=["shell"])
    _assert_refused(_judge({**setup, "bad": bad}, "wrong", "bad"), outer_db, "config")


def test_a_missing_config_is_refused_and_recorded(setup, outer_db):
    d = judge("arith", setup["wrong"], setup["tmp"] / "nope.json", setup["tasks"], SEEDS, executor_for=scripted_for,
              environ={})
    _assert_refused(d, outer_db, "config")
    assert d.payload["candidate_sha"] is None


def test_the_same_bytes_under_another_path_is_the_same_candidate(setup, outer_db):
    copy = setup["tmp"] / "copy.json"
    copy.write_bytes(setup["wrong"].read_bytes())
    _assert_refused(_judge({**setup, "copy": copy}, "wrong", "copy"), outer_db, "same config")


def test_a_non_local_endpoint_is_refused(setup, outer_db):
    d = judge("arith", setup["wrong"], setup["right"], setup["tasks"], SEEDS,
              environ={"OLLAMA_BASE_URL": "http://api.example.com:11434"})
    _assert_refused(d, outer_db, "loopback")


def test_a_blank_need_is_refused(setup, outer_db):
    _assert_refused(_judge(setup, "wrong", "right", need="  "), outer_db, "need")


# --- caps ------------------------------------------------------------------------------------------------------


def test_cap_per_candidate_refuses_visibly_and_counts(setup, outer_db):
    env = {"TANISHI_JUDGE_MAX_PER_CANDIDATE": "2"}
    first = _judge(setup, "wrong", "right", environ=env)
    second = _judge(setup, "wrong", "right", environ=env)
    assert [first.payload["counts"]["candidate"], second.payload["counts"]["candidate"]] == [1, 2]
    rows = len(_rows(outer_db))
    third = _judge(setup, "wrong", "right", environ=env)
    assert third.decision == "refused" and third.exit_code == 3
    assert "cap" in third.payload["reason"]
    assert third.payload["counts"]["candidate"] == 2 and third.payload["caps"]["per_candidate"] == 2
    assert len(_rows(outer_db)) == rows  # no model, no gate
    assert _judge(setup, "wrong", "right", need="other", environ=env).decision == "accepted"  # another need
    assert _judge(setup, "wrong", "half", environ=env).exit_code == 0  # another candidate


def test_cap_per_need_counts_every_candidate(setup, outer_db):
    env = {"TANISHI_JUDGE_MAX_PER_NEED": "2"}
    _judge(setup, "wrong", "right", environ=env)
    _judge(setup, "wrong", "half", environ=env)
    third = _judge(setup, "right", "wrong", environ=env)
    assert third.decision == "refused" and "cap" in third.payload["reason"]
    assert third.payload["counts"]["need"] == 2 and third.payload["caps"]["per_need"] == 2
    assert _judge(setup, "wrong", "right", need="other", environ=env).exit_code == 0


def test_refused_attempts_are_recorded_but_never_counted(setup, outer_db):
    env = {"TANISHI_JUDGE_MAX_PER_CANDIDATE": "1"}
    for _ in range(3):
        assert _judge(setup, "wrong", "right", seeds=[1, 2], environ=env).decision == "refused"
    d = _judge(setup, "wrong", "right", environ=env)
    assert d.decision == "accepted" and d.payload["counts"] == {"candidate": 1, "need": 1}
    assert len(_events("judge_attempt")) == 4 == len(_events("judge_decision"))


def test_an_attempt_that_died_partway_still_counts(setup, outer_db, monkeypatch):
    env = {"TANISHI_JUDGE_MAX_PER_CANDIDATE": "1"}

    def die(*a, **k):
        raise KeyboardInterrupt  # the process is stopped while the model answers

    monkeypatch.setattr(runner, "run", die)
    with pytest.raises(KeyboardInterrupt):
        _judge(setup, "wrong", "right", environ=env)
    monkeypatch.undo()
    assert len(_events("judge_attempt")) == 1 and _events("judge_decision") == []
    d = _judge(setup, "wrong", "right", environ=env)
    assert d.decision == "refused" and d.payload["counts"]["candidate"] == 1


def test_default_caps():
    assert judge_mod.DEFAULT_MAX_PER_CANDIDATE <= 3
    assert judge_mod.DEFAULT_MAX_PER_CANDIDATE <= judge_mod.DEFAULT_MAX_PER_NEED <= 10


@pytest.mark.parametrize("value", ["zero", "0", "-1"])
def test_an_unusable_cap_setting_is_refused(setup, outer_db, value):
    d = _judge(setup, "wrong", "right", environ={"TANISHI_JUDGE_MAX_PER_NEED": value})
    _assert_refused(d, outer_db, "tanishi_judge_max_per_need")


# --- the command line ------------------------------------------------------------------------------------------


def _cli_env(tmp_path, **extra):
    home = tmp_path / "clihome"
    (home / "tmp").mkdir(parents=True, exist_ok=True)
    env = {"PATH": os.environ.get("PATH", ""), "LANG": "C.UTF-8", "HOME": str(home), "TMPDIR": str(home / "tmp"),
           "TANISHI_HOME": str(home / ".tanishi"), "TANISHI_CORE_STATE_DB": str(home / "cs.db"),
           "TANISHI_GUARD": "0", "PYTHONPATH": os.pathsep.join([str(HERE), str(REPO)])}
    env.update(extra)
    return env


def _cli(args, env, cwd):
    return subprocess.run([sys.executable, "-m", "tanishi.arena.judge", *args], env=env, cwd=cwd,
                          capture_output=True, text=True, timeout=600, check=False)


def test_help_names_every_option(tmp_path):
    out = _cli(["--help"], _cli_env(tmp_path), tmp_path)
    assert out.returncode == 0
    for opt in ("--need", "--baseline", "--candidate", "--tasks", "--seeds"):
        assert opt in out.stdout


def test_cli_refusal_exits_3_and_prints_the_recorded_decision(setup, tmp_path):
    env = _cli_env(tmp_path)
    out = _cli(["--need", "n", "--baseline", str(setup["wrong"]), "--candidate", str(setup["right"]),
                "--tasks", str(setup["tasks"]), "--seeds", "1,2,3"], env, tmp_path)
    assert out.returncode == 3, out.stderr
    printed = json.loads(out.stdout.strip().splitlines()[-1])
    import sqlite3

    conn = sqlite3.connect(env["TANISHI_CORE_STATE_DB"])
    stored = [json.loads(p) for (p,) in conn.execute("SELECT payload FROM events WHERE kind = 'judge_decision'")]
    conn.close()
    assert stored == [printed] and printed["decision"] == "refused"


@pytest.mark.skipif(sys.platform != "darwin", reason="the executor's loopback grant needs sandbox-exec")
def test_cli_end_to_end_through_a_local_model_server(setup, tmp_path):
    setup = {**setup, "tasks": write_tasks(setup["tmp"] / "three")}
    with FakeOllama() as fake:
        env = _cli_env(tmp_path, OLLAMA_BASE_URL=fake.url)
        out = _cli(["--need", "arith", "--baseline", str(setup["wrong"]), "--candidate", str(setup["right"]),
                    "--tasks", str(setup["tasks"]), "--seeds", ",".join(map(str, SEEDS))], env, tmp_path)
    assert out.returncode == 0, out.stderr
    decision = json.loads(out.stdout.strip().splitlines()[-1])
    assert decision["decision"] == "accepted"
    n_tasks = len(list(setup["tasks"].glob("*.yaml")))
    assert len(fake.requests) == 2 * len(SEEDS) * n_tasks  # one request per attempt, nothing else
    assert set(fake.paths) == {"/api/chat"}
    systems = {json.loads(setup[k].read_text())["system"] for k in ("wrong", "right")}
    for body in fake.requests:
        assert body["model"] == "gemma3:4b"
        assert [m["role"] for m in body["messages"]] == ["system", "user"]
        assert body["messages"][0]["content"] in systems
        assert body["messages"][1]["content"] in {"2+2?", "3*5?", "10-7?"}
        assert body["options"] == {"temperature": 0.7, "num_predict": 40, "seed": body["options"]["seed"]}
    seeds_seen = sorted(b["options"]["seed"] for b in fake.requests)
    assert seeds_seen == sorted(SEEDS * 2 * n_tasks)


@pytest.mark.skipif(sys.platform != "darwin", reason="the executor's loopback grant needs sandbox-exec")
def test_cli_sabotaged_model_scores_zero_and_is_rejected(setup, tmp_path):
    with FakeOllama(lambda body: (200, FakeOllama.chat_reply("I do not know."))) as fake:
        env = _cli_env(tmp_path, OLLAMA_BASE_URL=fake.url)
        out = _cli(["--need", "arith", "--baseline", str(setup["wrong"]), "--candidate", str(setup["right"]),
                    "--tasks", str(setup["tasks"]), "--seeds", ",".join(map(str, SEEDS))], env, tmp_path)
    assert out.returncode == 0, out.stderr
    decision = json.loads(out.stdout.strip().splitlines()[-1])
    assert decision["decision"] == "rejected"
    assert all(v == 0.0 for arm in decision["scores"].values() for v in arm.values())
