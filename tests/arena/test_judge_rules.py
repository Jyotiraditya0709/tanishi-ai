"""F04 strengthener tests for tanishi.arena.judge: the documented rules, one fast test each.

The Arena is replaced by a fake `runner.run` (no sandbox, no model), so each test takes milliseconds and names one
rule of the module docstring or docs/contracts/F04.md: seed limits, caps at their exact edge, what is counted, the
recorded payloads, exit codes and the command line.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import ClassVar

import pytest
from judge_fakes import scripted_for, task_yaml, write_tasks

import tanishi
from tanishi.arena import judge as judge_mod
from tanishi.arena import runner
from tanishi.arena.judge import (
    DEFAULT_SEEDS,
    SEED_LIMIT,
    Arm,
    Decision,
    NoModelReply,
    Refused,
    judge,
)
from tanishi.arena.ollama import Endpoint, OllamaExecutor
from tanishi.core_state import events
from tanishi.observability import causal

SEEDS = [21, 22, 23, 24, 25]
CHECKOUT = Path(tanishi.__file__).resolve().parents[1]


# --- a fake Arena ------------------------------------------------------------------------------------------------


class FakeArena:
    """Stands in for runner.run: scores come from the arm's system text, as scripted_for would answer."""

    SCORE: ClassVar[dict[str, float]] = {"right": 1.0, "wrong": 0.0}

    def __init__(self, kind=None, error=None, failing=0):
        self.calls: list[tuple[str, list[int], tuple[int, ...]]] = []
        self.kind, self.error, self.failing = kind, error, failing

    def __call__(self, tasks, candidate, seeds, *, executor=None, loopback_ports=(), **kw):
        self.calls.append((candidate, list(seeds), tuple(loopback_ports)))
        score = self.SCORE.get(getattr(executor, "system", ""), 0.5)
        results = []
        for i, task in enumerate(tasks):
            for seed in seeds:
                bad = i < self.failing
                results.append(runner.SeedResult(task.id, seed, 0.0 if bad else score, 0.0, "r", f"x{i}{seed}",
                                                 self.kind if bad else None, self.error if bad else None))
        return runner.RunResult(f"run{len(self.calls)}", candidate, "tasks:x", len(seeds), tuple(results),
                                tuple(seeds))


@pytest.fixture
def arena(monkeypatch):
    fake = FakeArena()
    monkeypatch.setattr(runner, "run", fake)
    return fake


def _cfg(tmp_path, name, system, model="gemma3:4b"):
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps({"name": name, "model": model, "system": system, "options": {"temperature": 0.7}}))
    return path


@pytest.fixture
def s(tmp_path):
    return {"tasks": write_tasks(tmp_path / "heldout", n=2), "right": _cfg(tmp_path, "right", "right"),
            "wrong": _cfg(tmp_path, "wrong", "wrong"), "other": _cfg(tmp_path, "other", "other"), "tmp": tmp_path}


def _judge(s, base="wrong", cand="right", need="n", seeds=SEEDS, environ=None, **kw):
    return judge(need, s[base], s[cand], s["tasks"], seeds, executor_for=kw.pop("executor_for", scripted_for),
                 environ={} if environ is None else environ, **kw)


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _payloads(kind):
    return [e.payload for e in events.iter_events(kind)]


# --- constants the docstring and contract name -------------------------------------------------------------------


def test_documented_constants():
    assert DEFAULT_SEEDS == (11, 12, 13, 14, 15)
    assert SEED_LIMIT == 4294967296
    assert judge_mod.DEFAULT_MAX_PER_CANDIDATE == 3 and judge_mod.DEFAULT_MAX_PER_NEED == 10
    assert judge_mod.HELDOUT_TIER == "heldout"
    assert judge_mod.CAP_PER_CANDIDATE_ENV == "TANISHI_JUDGE_MAX_PER_CANDIDATE"
    assert judge_mod.CAP_PER_NEED_ENV == "TANISHI_JUDGE_MAX_PER_NEED"
    assert (judge_mod.ATTEMPT_EVENT, judge_mod.DECISION_EVENT) == ("judge_attempt", "judge_decision")
    assert judge_mod.ENDPOINT_ENV == "OLLAMA_BASE_URL"
    assert (judge_mod.EXIT_JUDGED, judge_mod.EXIT_ERROR, judge_mod.EXIT_USAGE, judge_mod.EXIT_REFUSED) == (0, 1, 2, 3)


def test_decision_exit_codes():
    assert Decision({"decision": "refused"}).exit_code == 3
    assert Decision({"decision": "accepted"}).exit_code == 0
    assert Decision({"decision": "rejected"}).exit_code == 0
    assert Decision({"decision": "rejected"}).decision == "rejected"


def test_arm_text_is_the_config_sha_and_nothing_else():
    a = Arm("candidate", "ab" * 32, executor=object())
    assert str(a) == "config:" + "ab" * 32
    assert repr(a) == "Arm(candidate, config:" + "ab" * 32 + ")"
    assert a == Arm("candidate", "ab" * 32, executor=object())  # the executor is not part of the identity


def test_arm_and_decision_are_frozen():
    import dataclasses

    with pytest.raises(dataclasses.FrozenInstanceError):
        Arm("baseline", "0" * 64, executor=None).sha = "1"
    with pytest.raises(dataclasses.FrozenInstanceError):
        Decision({}).payload = {}
    assert hash(Arm("baseline", "0" * 64, executor=None)) == hash(Arm("baseline", "0" * 64, executor=1))


def test_refused_and_no_reply_are_their_documented_kinds():
    assert issubclass(Refused, Exception) and not issubclass(Refused, RuntimeError)
    assert issubclass(NoModelReply, RuntimeError)


# --- the gate decides --------------------------------------------------------------------------------------------


def test_accept_and_reject_follow_the_verdict(s, arena, outer_db):
    good = _judge(s, "wrong", "right")
    assert good.decision == "accepted" and good.exit_code == 0
    assert good.payload["verdict"] == {"real": True, "effect": 1.0, "noise": 0.0,
                                       "threshold": good.payload["verdict"]["threshold"]}
    assert good.payload["scores"] == {"baseline": {str(x): 0.0 for x in SEEDS},
                                      "candidate": {str(x): 1.0 for x in SEEDS}}
    assert good.payload["reason"] and "could not run" not in good.payload["reason"]
    bad = _judge(s, "right", "wrong", need="m")
    assert bad.decision == "rejected" and bad.exit_code == 0 and bad.payload["verdict"]["real"] is False
    assert bad.payload["verdict"]["effect"] == -1.0


def test_run_fn_runs_each_arm_once_per_seed_with_that_seed(s, arena, outer_db):
    d = _judge(s)
    assert sorted(c[1] for c in arena.calls) == sorted([[x] for x in SEEDS] * 2)
    arms = {c[0] for c in arena.calls}
    assert arms == {f"config:{_sha(s['wrong'])}", f"config:{_sha(s['right'])}"}
    assert d.payload["arena_runs"] == [f"run{i}" for i in range(1, 11)]
    assert all(c[2] == () for c in arena.calls)  # a scripted executor names no loopback port


def test_the_executors_loopback_port_reaches_the_arena(s, arena, outer_db):
    def for_ollama(config):
        return OllamaExecutor(config, Endpoint("127.0.0.1", 4321))

    _judge(s, executor_for=for_ollama)
    assert arena.calls and all(c[2] == (4321,) for c in arena.calls)


def test_infra_failures_are_named_in_the_reason(s, monkeypatch, outer_db):
    fake = FakeArena(kind="infra", error="SandboxUnavailable", failing=1)
    monkeypatch.setattr(runner, "run", fake)
    d = _judge(s)
    assert d.payload["reason"].endswith(" (10 of 20 Arena attempts could not run and scored 0)")


def test_candidate_failures_are_not_called_infra(s, monkeypatch, outer_db):
    monkeypatch.setattr(runner, "run", FakeArena(kind="candidate", error="ValueError", failing=1))
    assert "could not run" not in _judge(s).payload["reason"]


@pytest.mark.parametrize("error", ["ModelUnreachable", "ModelError"])
def test_no_reply_stops_the_judgement(s, monkeypatch, outer_db, error):
    monkeypatch.setattr(runner, "run", FakeArena(kind="infra", error=error, failing=1))
    monkeypatch.setattr(causal, "verify_gain", lambda run_fn, b, c, seeds: run_fn(b, seeds[0]))
    with pytest.raises(NoModelReply, match=r"^1 of 2 attempts for the baseline at seed 21 got no reply"):
        _judge(s)
    assert len(_payloads("judge_attempt")) == 1 and _payloads("judge_decision") == []


def test_other_errors_are_not_a_missing_reply(s, monkeypatch, outer_db):
    monkeypatch.setattr(runner, "run", FakeArena(kind="infra", error="TimeoutError", failing=1))
    assert _judge(s).exit_code == 0


# --- seeds -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("seeds", [[0, 1, 2, 3, SEED_LIMIT - 1], [4294967295, 4294967294, 7, 8, 9], "0,1,2,3,4"])
def test_seeds_at_the_edges_of_the_range_are_judged(s, arena, outer_db, seeds):
    d = _judge(s, seeds=seeds)
    assert d.exit_code == 0, d.payload["reason"]


@pytest.mark.parametrize("seeds", [[0, 1, 2, 3, 4294967296], [-1, 1, 2, 3, 4], "4294967296,1,2,3,4"])
def test_seeds_just_outside_the_range_are_refused(s, arena, outer_db, seeds):
    d = _judge(s, seeds=seeds)
    assert d.decision == "refused" and "4294967295" in d.payload["reason"]
    assert arena.calls == []


def test_exactly_five_seeds_are_judged_and_four_refused(s, arena, outer_db):
    assert _judge(s, seeds=[1, 2, 3, 4, 5]).exit_code == 0
    d = _judge(s, seeds=[1, 2, 3, 4], need="four")
    assert d.decision == "refused" and d.payload["reason"].startswith("4 seeds given")


def test_six_seeds_are_judged(s, arena, outer_db):
    assert _judge(s, seeds="1,2,3,4,5,6").payload["seeds"] == [1, 2, 3, 4, 5, 6]


@pytest.mark.parametrize("seeds,word", [
    ([1, 2, 3, True, 5], "plain int"), ([1, 2, 3, 4, 5.0], "plain int"), (5, "list of int"),
    ("1,2,3,4,x", "comma-separated"), ([1, 2, 3, 4, 4], "repeated"),
])
def test_seed_problems_are_refused_with_their_reason(s, arena, outer_db, seeds, word):
    d = _judge(s, seeds=seeds)
    assert d.decision == "refused" and word in d.payload["reason"]
    assert arena.calls == []


def test_default_seeds_are_used_and_recorded(s, arena, outer_db):
    d = _judge(s, seeds=None)
    assert d.payload["seeds"] == [11, 12, 13, 14, 15]
    assert _payloads("judge_attempt")[-1]["seeds"] == [11, 12, 13, 14, 15]


def test_refused_seeds_are_still_recorded_on_the_attempt(s, arena, outer_db):
    _judge(s, seeds=[3, 3, 4, 5, 6])
    assert _payloads("judge_attempt")[-1]["seeds"] == [3, 3, 4, 5, 6]


# --- caps at their exact edge ------------------------------------------------------------------------------------


def test_the_per_candidate_cap_refuses_exactly_at_the_cap(s, arena, outer_db):
    env = {"TANISHI_JUDGE_MAX_PER_CANDIDATE": "1"}
    first = _judge(s, environ=env)
    assert first.exit_code == 0 and first.payload["counts"] == {"candidate": 1, "need": 1}
    second = _judge(s, environ=env)
    assert second.decision == "refused"
    assert second.payload["reason"] == ("cap reached: 1 counted attempts for this candidate on need 'n' "
                                        "(limit 1, TANISHI_JUDGE_MAX_PER_CANDIDATE)")
    assert second.payload["counts"] == {"candidate": 1, "need": 1}
    assert second.payload["caps"] == {"per_candidate": 1, "per_need": 10}


def test_the_per_need_cap_refuses_exactly_at_the_cap(s, arena, outer_db):
    env = {"TANISHI_JUDGE_MAX_PER_NEED": "1"}
    assert _judge(s, environ=env).exit_code == 0
    d = _judge(s, "wrong", "other", environ=env)
    assert d.decision == "refused"
    assert d.payload["reason"] == "cap reached: 1 counted attempts on need 'n' (limit 1, TANISHI_JUDGE_MAX_PER_NEED)"
    assert d.payload["counts"] == {"candidate": 0, "need": 1}


def test_default_caps_are_three_per_candidate(s, arena, outer_db):
    for i in range(3):
        d = _judge(s)
        assert d.exit_code == 0 and d.payload["counts"] == {"candidate": i + 1, "need": i + 1}
        assert d.payload["caps"] == {"per_candidate": 3, "per_need": 10}
    assert _judge(s).decision == "refused"


def test_default_cap_per_need_is_ten(s, arena, outer_db, tmp_path):
    for i in range(10):
        cand = _cfg(tmp_path, f"c{i}", f"sys{i}")
        assert judge("n", s["wrong"], cand, s["tasks"], SEEDS, executor_for=scripted_for, environ={}).exit_code == 0
    last = judge("n", s["wrong"], s["right"], s["tasks"], SEEDS, executor_for=scripted_for, environ={})
    assert last.decision == "refused" and last.payload["counts"] == {"candidate": 0, "need": 10}


@pytest.mark.parametrize("value,cap", [("1", 1), (" 2 ", 2), ("", 3), ("   ", 3)])
def test_cap_settings_are_read(s, arena, outer_db, value, cap):
    d = _judge(s, environ={"TANISHI_JUDGE_MAX_PER_CANDIDATE": value})
    assert d.exit_code == 0 and d.payload["caps"]["per_candidate"] == cap


@pytest.mark.parametrize("value,reason", [
    ("0", "TANISHI_JUDGE_MAX_PER_CANDIDATE must be at least 1 to judge anything (limit 0)"),
    ("x", "TANISHI_JUDGE_MAX_PER_CANDIDATE='x' is not a whole number, so the attempt limit is unknown"),
])
def test_unusable_cap_settings_are_refused_with_their_reason(s, arena, outer_db, value, reason):
    d = _judge(s, environ={"TANISHI_JUDGE_MAX_PER_CANDIDATE": value})
    assert d.decision == "refused" and d.payload["reason"] == reason
    assert d.payload["caps"] is None and d.payload["counts"] == {"candidate": 0, "need": 0}


def test_counts_cover_this_need_only_and_this_candidate_only(s, arena, outer_db):
    _judge(s, need="a")
    _judge(s, "wrong", "other", need="a")
    _judge(s, need="b")
    d = _judge(s, need="a")
    assert d.payload["counts"] == {"candidate": 2, "need": 3}


def test_a_refused_attempt_is_not_counted(s, arena, outer_db):
    assert _judge(s, seeds=[1]).decision == "refused"
    d = _judge(s)
    assert d.payload["counts"] == {"candidate": 1, "need": 1}


def test_a_refused_attempt_shows_the_counts_so_far(s, arena, outer_db):
    _judge(s)
    d = _judge(s, seeds=[1])
    assert d.decision == "refused" and d.payload["counts"] == {"candidate": 1, "need": 1}
    assert d.payload["caps"] == {"per_candidate": 3, "per_need": 10}


def test_an_attempt_with_no_candidate_sha_counts_for_the_need_only(s, arena, outer_db):
    events.emit("judge_attempt", {"attempt_id": "old", "need": "n", "candidate_sha": None}, actor="other")
    missing = judge("n", s["wrong"], s["tmp"] / "none.json", s["tasks"], SEEDS, executor_for=scripted_for,
                    environ={})
    assert missing.decision == "refused" and missing.payload["counts"] == {"candidate": 0, "need": 1}


def test_other_event_kinds_and_odd_payloads_are_not_counted(s, arena, outer_db):
    events.emit("judge_attempt", {"need": "n", "candidate_sha": _sha(s["right"])}, actor="other")  # no decision
    events.emit("judge_decision", {"attempt_id": "zzz", "decision": "refused"}, actor="other")
    events.emit("something_else", {"need": "n", "candidate_sha": _sha(s["right"])}, actor="other")
    d = _judge(s)
    assert d.payload["counts"] == {"candidate": 2, "need": 2}


# --- refusals ----------------------------------------------------------------------------------------------------


def test_every_refusal_runs_nothing(s, arena, outer_db, monkeypatch):
    monkeypatch.setattr(causal, "verify_gain", lambda *a, **k: pytest.fail("the gate must not run"))
    for d in (_judge(s, need=""), _judge(s, need=" \t"), _judge(s, "wrong", "wrong"), _judge(s, seeds=[1, 2])):
        assert d.decision == "refused" and d.exit_code == 3
        assert d.payload["verdict"] is None and d.payload["scores"] is None and d.payload["arena_runs"] == []
    assert arena.calls == []


def test_a_non_string_need_is_refused(s, arena, outer_db):
    d = judge(7, s["wrong"], s["right"], s["tasks"], SEEDS, executor_for=scripted_for, environ={})
    assert d.decision == "refused" and d.payload["reason"] == "need must be a non-blank id"
    assert d.payload["need"] == ""


def test_the_need_is_stored_stripped(s, arena, outer_db):
    d = _judge(s, need="  arith  ")
    assert d.payload["need"] == "arith" == _payloads("judge_attempt")[-1]["need"]


def test_same_config_is_refused_with_its_reason(s, arena, outer_db):
    d = _judge(s, "right", "right")
    assert d.payload["reason"] == ("baseline and candidate are the same config (same sha256), so there is nothing "
                                   "to judge")


def test_the_first_problem_found_is_the_reason(s, arena, outer_db):
    d = judge("n", s["tmp"] / "a.json", s["tmp"] / "b.json", s["tmp"] / "none", [1], executor_for=scripted_for,
              environ={})
    assert d.payload["reason"] == "baseline config cannot be read (FileNotFoundError)"


def test_a_bad_candidate_is_named(s, arena, outer_db):
    bad = s["tmp"] / "bad.json"
    bad.write_text('{"model": "m", "system": "s", "tools": []}')
    d = judge("n", s["wrong"], bad, s["tasks"], SEEDS, executor_for=scripted_for, environ={})
    assert d.payload["reason"].startswith("candidate config is not a candidate config: unknown keys")
    assert d.payload["candidate_sha"] == _sha(bad)


def test_a_config_that_breaks_the_parser_is_refused_not_raised(s, arena, outer_db, monkeypatch):
    def boom(data):
        raise RecursionError

    monkeypatch.setattr(judge_mod, "parse_config", boom)
    d = _judge(s)
    assert d.payload["reason"] == "baseline config is not a candidate config (RecursionError)"


def test_a_cloud_model_is_refused(s, arena, outer_db):
    cloud = _cfg(s["tmp"], "cloud", "right", model="gemma4:cloud")
    d = judge("n", s["wrong"], cloud, s["tasks"], SEEDS, executor_for=scripted_for, environ={})
    assert d.decision == "refused" and "cloud" in d.payload["reason"]


def test_endpoint_problems_are_refusals_with_the_endpoint_reason(s, arena, outer_db):
    d = judge("n", s["wrong"], s["right"], s["tasks"], SEEDS, environ={"OLLAMA_BASE_URL": "https://127.0.0.1:1"})
    assert d.decision == "refused" and d.payload["reason"] == "OLLAMA_BASE_URL must be plain http on this machine"
    assert arena.calls == []


def test_a_down_server_is_refused_before_the_arena(s, arena, outer_db, monkeypatch):
    import socket

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    d = judge("n", s["wrong"], s["right"], s["tasks"], SEEDS, environ={"OLLAMA_BASE_URL": f"127.0.0.1:{port}"})
    assert d.decision == "refused" and d.payload["reason"].startswith("the model server is down (nothing answers")
    assert d.payload["counts"] == {"candidate": 0, "need": 0} and arena.calls == []


def test_a_listening_server_is_judged_through_the_ollama_executor(s, arena, outer_db):
    import socket

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(4)
    port = sock.getsockname()[1]
    try:
        d = judge("n", s["wrong"], s["right"], s["tasks"], SEEDS, environ={"OLLAMA_BASE_URL": f"http://127.0.0.1:{port}"})
    finally:
        sock.close()
    assert d.exit_code == 0
    assert len(arena.calls) == 10 and {c[2] for c in arena.calls} == {(port,)}


def test_the_default_endpoint_comes_from_the_process_environment(s, arena, outer_db, monkeypatch):
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://api.example.com:1")
    d = judge("n", s["wrong"], s["right"], s["tasks"], SEEDS)
    assert d.decision == "refused" and "loopback" in d.payload["reason"]


def test_a_cap_after_a_bad_endpoint_does_not_hide_it(s, arena, outer_db):
    env = {"OLLAMA_BASE_URL": "http://10.0.0.1:1", "TANISHI_JUDGE_MAX_PER_CANDIDATE": "1"}
    _judge(s, environ={"TANISHI_JUDGE_MAX_PER_CANDIDATE": "1"})
    d = judge("n", s["wrong"], s["right"], s["tasks"], SEEDS, environ=env)
    assert "loopback" in d.payload["reason"]


def test_ollama_executor_for_reads_the_endpoint(monkeypatch):
    make = judge_mod.ollama_executor_for({"OLLAMA_BASE_URL": "http://localhost:5005"})
    from tanishi.arena.ollama import CandidateConfig, EndpointError

    cfg = CandidateConfig("n", "m", "s", {})
    assert make(cfg) == OllamaExecutor(cfg, Endpoint("127.0.0.1", 5005))
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://[::1]:5006")
    assert judge_mod.ollama_executor_for()(cfg).endpoint == Endpoint("::1", 5006)
    with pytest.raises(EndpointError):
        judge_mod.ollama_executor_for({"OLLAMA_BASE_URL": "http://example.com"})


# --- tasks -------------------------------------------------------------------------------------------------------


def test_a_file_instead_of_a_folder_is_refused(s, arena, outer_db):
    f = s["tmp"] / "file.yaml"
    f.write_text("x")
    d = judge("n", s["wrong"], s["right"], f, SEEDS, executor_for=scripted_for, environ={})
    assert d.payload["reason"] == "--tasks must be a folder of held-out task files"


def test_an_unloadable_task_file_is_refused_by_name(s, arena, outer_db):
    (s["tasks"] / "zz.yaml").write_text("id: [unclosed\n")
    d = _judge(s)
    assert d.decision == "refused" and d.payload["reason"].startswith("task file zz.yaml cannot be loaded (")
    assert d.payload["task_set"] is None


def test_two_tasks_with_one_id_are_refused(s, arena, outer_db):
    (s["tasks"] / "t9.yaml").write_text(task_yaml("arith1-4", "2+2?"))
    d = _judge(s)
    assert d.payload["reason"] == "two task files share an id"


def test_tasks_are_loaded_in_name_order_and_hashed(s, arena, outer_db):
    from tanishi.arena.task import load_task

    d = _judge(s)
    tasks = [load_task(p) for p in sorted(s["tasks"].glob("*.yaml"))]
    assert d.payload["task_set"] == runner.task_set_id(tasks)


def test_a_task_set_that_cannot_be_named_is_refused(s, arena, outer_db, monkeypatch):
    def boom(tasks):
        raise TypeError

    monkeypatch.setattr(runner, "task_set_id", boom)
    d = _judge(s)
    assert d.payload["reason"] == "the task set cannot be named (TypeError)" and d.payload["task_set"] is None


def test_a_task_loader_that_raises_is_refused(s, arena, outer_db, monkeypatch):
    def boom(folder):
        raise MemoryError

    monkeypatch.setattr(judge_mod, "_load_tasks", boom)
    assert _judge(s).payload["reason"] == "the tasks cannot be loaded (MemoryError)"


def test_a_public_task_is_named_in_the_reason(s, arena, outer_db):
    (s["tasks"] / "t9.yaml").write_text(task_yaml("pub-4", "2+2?", tier="practice"))
    assert _judge(s).payload["reason"] == "tasks ['pub-4'] are not held-out (tier is not 'heldout')"


def test_inside_is_by_identity():
    inner = CHECKOUT / "tanishi"
    assert judge_mod._inside(CHECKOUT, CHECKOUT)
    assert judge_mod._inside(inner, CHECKOUT)
    assert not judge_mod._inside(CHECKOUT.parent, CHECKOUT)
    assert not judge_mod._inside(Path("/"), CHECKOUT)
    assert not judge_mod._inside(inner, CHECKOUT / "no-such-folder")


def test_inside_sees_one_folder_under_two_names(tmp_path):
    real = tmp_path.resolve()
    (real / "sub").mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    assert judge_mod._inside(alias / "sub", real)  # other text, same directory
    assert judge_mod._inside(real / "sub", alias)
    assert not judge_mod._inside(real.parent, alias)


def test_inside_looks_past_parts_that_do_not_exist(tmp_path):
    real = tmp_path.resolve()
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    assert judge_mod._inside(real / "missing" / "deeper", alias)
    assert not judge_mod._inside(real / "missing" / "deeper", tmp_path / "elsewhere")


# --- the record --------------------------------------------------------------------------------------------------


def test_the_decision_printed_is_the_decision_stored(s, arena, outer_db):
    d = _judge(s)
    (stored,) = _payloads("judge_decision")
    assert d.payload == stored
    keys = {"attempt_id", "need", "candidate_sha", "baseline_sha", "task_set", "seeds", "decision", "reason",
            "verdict", "scores", "arena_runs", "caps", "counts"}
    assert set(stored) == keys
    (attempt,) = _payloads("judge_attempt")
    assert set(attempt) == {"attempt_id", "need", "candidate_sha", "baseline_sha", "task_set", "seeds"}
    assert attempt["attempt_id"] == stored["attempt_id"] and len(stored["attempt_id"]) == 32
    assert [e.actor for e in events.iter_events() if e.kind.startswith("judge_")] == ["arena.judge"] * 2


# --- command line ------------------------------------------------------------------------------------------------


def test_main_prints_the_decision_and_exits_with_its_code(s, arena, outer_db, capsys, monkeypatch):
    monkeypatch.setattr(judge_mod, "judge", lambda *a: Decision({"decision": "accepted", "reason": "why"}))
    code = judge_mod.main(["--need", "n", "--baseline", "b", "--candidate", "c", "--tasks", "t"])
    out = capsys.readouterr()
    assert code == 0
    assert out.out.splitlines()[-1] == '{"decision": "accepted", "reason": "why"}'
    assert out.err == "judge: accepted: why\n"
    monkeypatch.setattr(judge_mod, "judge", lambda *a: Decision({"decision": "refused", "reason": "r"}))
    assert judge_mod.main(["--need", "n", "--baseline", "b", "--candidate", "c", "--tasks", "t"]) == 3


def test_main_passes_its_arguments(monkeypatch):
    seen = []
    monkeypatch.setattr(judge_mod, "judge",
                        lambda *a: seen.append(a) or Decision({"decision": "rejected", "reason": "r"}))
    judge_mod.main(["--need", "n", "--baseline", "b", "--candidate", "c", "--tasks", "t", "--seeds", "1,2"])
    judge_mod.main(["--need", "n", "--baseline", "b", "--candidate", "c", "--tasks", "t"])
    assert seen == [("n", "b", "c", "t", "1,2"), ("n", "b", "c", "t", None)]


def test_main_reports_an_error_with_exit_1(monkeypatch, capsys):
    def boom(*a):
        raise NoModelReply("silent")

    monkeypatch.setattr(judge_mod, "judge", boom)
    assert judge_mod.main(["--need", "n", "--baseline", "b", "--candidate", "c", "--tasks", "t"]) == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err == "judge: error (NoModelReply: silent); the attempt was recorded and counts\n"


def test_main_needs_every_required_option(capsys):
    for missing in ("--need", "--baseline", "--candidate", "--tasks"):
        args = ["--need", "n", "--baseline", "b", "--candidate", "c", "--tasks", "t"]
        i = args.index(missing)
        with pytest.raises(SystemExit) as e:
            judge_mod.main(args[:i] + args[i + 2:])
        assert e.value.code == 2


def test_help_shows_the_default_seeds_and_the_program(capsys):
    with pytest.raises(SystemExit) as e:
        judge_mod.main(["--help"])
    assert e.value.code == 0
    out = capsys.readouterr().out
    assert out.startswith("usage: python -m tanishi.arena.judge")
    assert "default 11,12,13,14,15" in out and "at least 5" in out
