"""F04 fixer tests: local models only, no verdict without a model reply, seeds Ollama honours, every attempt recorded.

These cover the edges next to the breaker's tests in tests/breaks/test_f04_breaks.py: the mid-run case where the
model server stops answering, the cloud-name forms, the seed range limits and the cap count of a refused probe.
"""
from __future__ import annotations

import json
import socket
from dataclasses import dataclass

import pytest
from judge_fakes import write_tasks

from tanishi.arena.judge import SEED_LIMIT, NoModelReply, judge
from tanishi.arena.ollama import (
    ConfigError,
    ModelUnreachable,
    is_cloud_model,
    parse_config,
)
from tanishi.core_state import events

SEEDS = [21, 22, 23, 24, 25]


@dataclass(frozen=True)
class SilentServer:
    """An executor whose model server never answers, the way OllamaExecutor fails after its one retry."""

    system: str

    def __call__(self, brief, candidate, seed):
        raise ModelUnreachable("ConnectionRefusedError")


def silent_for(config):
    return SilentServer(config.system)


def _cfg(tmp_path, name, system, model="gemma3:4b"):
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps({"name": name, "model": model, "system": system, "options": {"temperature": 0.7}}))
    return path


def _payloads(kind, need):
    return [e.payload for e in events.iter_events(kind) if e.payload.get("need") == need]


def _dead_url():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"http://127.0.0.1:{port}"


@pytest.mark.parametrize("name", ["gemma4:cloud", "kimi-k2.5:Cloud", "gpt-oss:120b-cloud", " qwen3:CLOUD ",
                                  "library/gemma4:cloud"])
def test_cloud_model_names_are_not_candidate_configs(name):
    assert is_cloud_model(name)
    with pytest.raises(ConfigError, match="cloud"):
        parse_config(json.dumps({"name": "x", "model": name, "system": "s"}).encode())


@pytest.mark.parametrize("name", ["gemma3:4b", "gemma3", "cloudy:7b", "cloud", "localhost:5000/cloud",
                                  "hf.co/someone/cloud-model:q4"])
def test_local_model_names_are_not_taken_for_cloud_ones(name):
    assert not is_cloud_model(name)
    assert parse_config(json.dumps({"name": "x", "model": name, "system": "s"}).encode()).model == name


def test_a_model_server_that_stops_answering_gives_no_verdict_and_the_attempt_counts(tmp_path):
    tasks = write_tasks(tmp_path / "heldout", n=1)
    base, cand = _cfg(tmp_path, "base", "wrong"), _cfg(tmp_path, "cand", "right")
    with pytest.raises(NoModelReply, match="no reply"):
        judge("silent", base, cand, tasks, SEEDS, executor_for=silent_for, environ={})
    assert len(_payloads("judge_attempt", "silent")) == 1
    assert _payloads("judge_decision", "silent") == []  # no verdict; like a killed attempt, it counts
    d = judge("silent", base, cand, tasks, SEEDS, executor_for=silent_for,
              environ={"TANISHI_JUDGE_MAX_PER_CANDIDATE": "1"})
    assert d.decision == "refused" and "cap" in d.payload["reason"]


def test_a_refusal_for_a_server_that_is_down_does_not_count_toward_a_cap(tmp_path):
    tasks = write_tasks(tmp_path / "heldout", n=1)
    base, cand = _cfg(tmp_path, "base", "wrong"), _cfg(tmp_path, "cand", "right")
    env = {"OLLAMA_BASE_URL": _dead_url(), "TANISHI_JUDGE_MAX_PER_CANDIDATE": "1"}
    for _ in range(2):
        d = judge("down", base, cand, tasks, SEEDS, environ=env)
        assert d.decision == "refused" and "down" in d.payload["reason"]
        assert d.payload["arena_runs"] == [] and d.payload["counts"] == {"candidate": 0, "need": 0}


@pytest.mark.parametrize("seeds", [[0, 1, 2, 3, SEED_LIMIT], [-5, 1, 2, 3, 4], "-1,1,2,3,4", f"1,2,3,4,{2**40}"])
def test_seeds_outside_what_ollama_honours_are_refused(tmp_path, seeds):
    tasks = write_tasks(tmp_path / "heldout", n=1)
    base, cand = _cfg(tmp_path, "base", "wrong"), _cfg(tmp_path, "cand", "right")
    d = judge("seed-range", base, cand, tasks, seeds, environ={})
    assert d.decision == "refused" and "seed" in d.payload["reason"]


def test_a_config_too_deeply_nested_to_parse_is_refused_and_recorded(tmp_path):
    tasks = write_tasks(tmp_path / "heldout", n=1)
    base = _cfg(tmp_path, "base", "wrong")
    deep = tmp_path / "deep.json"
    deep.write_text("[" * 100000 + "]" * 100000)
    d = judge("deep-config", base, deep, tasks, SEEDS, environ={})
    assert d.decision == "refused" and "candidate config" in d.payload["reason"]
    assert len(_payloads("judge_attempt", "deep-config")) == 1
