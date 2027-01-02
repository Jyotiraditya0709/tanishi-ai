"""Direct tests of tanishi.plans.brain: the choice of planner and each planner, with the outside world faked."""
import io
import json
import subprocess
import urllib.request

import pytest

from tanishi.brains import claude_plan
from tanishi.core_state import l3
from tanishi.plans import brain
from tanishi.plans.brain import (
    BrainError,
    ClaudePlanner,
    CommandPlanner,
    OllamaPlanner,
    Planner,
    PlanLimitReached,
    select,
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("TANISHI_PLAN_BRAIN", "TANISHI_CLAUDE_PLAN", "TANISHI_PLAN_OLLAMA_MODEL", "OLLAMA_HOST", "TANISHI_PLAN_BRAIN_TIMEOUT"):
        monkeypatch.delenv(k, raising=False)


def test_constants():
    assert brain.ENV == "TANISHI_PLAN_BRAIN"
    assert brain.DEFAULT_OLLAMA_MODEL == "gemma3:4b"
    assert brain.SCHEMA == "tanishi.plan_request/v1"
    assert Planner.name is None and CommandPlanner.name is None and ClaudePlanner.name == l3.CLAUDE_PLAN == "claude-plan"
    assert brain.REPLY_SCHEMA["properties"]["tasks"]["items"]["required"] == ["key", "capability", "done_check"]
    assert brain.REPLY_SCHEMA["properties"]["drop"]["items"]["required"] == ["key", "reason"]


def test_select_default_is_personal_flag_false_and_ollama_when_nothing_is_set(monkeypatch):
    p = select()
    assert isinstance(p, OllamaPlanner) and p.model == "gemma3:4b" and p.name == l3.ollama("gemma3:4b")
    monkeypatch.setenv("TANISHI_PLAN_OLLAMA_MODEL", "tiny:1b")
    assert select().model == "tiny:1b" and select(personal=True).model == "tiny:1b"


def test_select_claude_on_by_switch_and_personal_never_claude(monkeypatch):
    monkeypatch.setenv("TANISHI_CLAUDE_PLAN", "1")
    p = select()  # personal defaults to False
    assert isinstance(p, ClaudePlanner) and p.model == "sonnet"
    q = select(personal=True)
    assert isinstance(q, OllamaPlanner) and q.model == "gemma3:4b"
    monkeypatch.setenv("TANISHI_PLAN_OLLAMA_MODEL", "tiny:1b")
    assert select(personal=True).model == "tiny:1b"
    monkeypatch.setenv("TANISHI_CLAUDE_PLAN", "0")
    assert isinstance(select(), OllamaPlanner)


def test_select_explicit_claude(monkeypatch):
    monkeypatch.setenv("TANISHI_PLAN_BRAIN", "claude")
    assert isinstance(select(), ClaudePlanner) and select().model == "sonnet"
    monkeypatch.setenv("TANISHI_PLAN_BRAIN", "claude:opus")
    assert select().model == "opus"
    assert isinstance(select(personal=True), OllamaPlanner)  # a personal objective is never sent to Claude
    monkeypatch.setenv("TANISHI_PLAN_BRAIN", "  claude:haiku ")
    assert select().model == "haiku"


def test_select_explicit_ollama_and_command(monkeypatch):
    monkeypatch.setenv("TANISHI_PLAN_BRAIN", "ollama")
    assert isinstance(select(), OllamaPlanner) and select().model == "gemma3:4b"
    monkeypatch.setenv("TANISHI_PLAN_BRAIN", "ollama:qwen3:8b")
    p = select()
    assert isinstance(p, OllamaPlanner) and p.model == "qwen3:8b" and p.name == l3.ollama("qwen3:8b")
    monkeypatch.setenv("TANISHI_PLAN_BRAIN", "command:/bin/x")
    c = select()
    assert isinstance(c, CommandPlanner) and c.path == "/bin/x"
    monkeypatch.setenv("TANISHI_PLAN_BRAIN", "command:")
    with pytest.raises(BrainError, match="needs an absolute path"):
        select()


def test_select_unknown_is_refused_even_when_claude_is_on(monkeypatch):
    monkeypatch.setenv("TANISHI_PLAN_BRAIN", "bogus")
    with pytest.raises(BrainError, match="unknown TANISHI_PLAN_BRAIN 'bogus'"):
        select()
    monkeypatch.setenv("TANISHI_CLAUDE_PLAN", "yes")
    with pytest.raises(BrainError, match="unknown TANISHI_PLAN_BRAIN 'bogus'"):
        select()
    monkeypatch.setenv("TANISHI_PLAN_BRAIN", "ollama")
    assert isinstance(select(), OllamaPlanner)  # an explicit choice beats the switch


def test_ask_holds_the_lock_and_base_class_refuses():
    seen = []

    class P(Planner):
        def _ask(self, request):
            seen.append(brain._lock.locked())
            return {"echo": request}

    assert P().ask({"a": 1}) == {"echo": {"a": 1}} and seen == [True] and not brain._lock.locked()
    with pytest.raises(NotImplementedError):
        Planner().ask({})
    assert not brain._lock.locked()


class Done:
    def __init__(self, out="", code=0):
        self.stdout, self.returncode = out, code


def test_command_planner_runs_the_path_with_the_request(monkeypatch):
    calls = []

    def run(argv, **kw):
        calls.append((argv, kw))
        return Done('{"tasks": []}')

    monkeypatch.setattr(subprocess, "run", run)
    assert CommandPlanner("/x/brain").ask({"b": 1, "a": 2}) == {"tasks": []}
    argv, kw = calls[0]
    assert argv == ["/x/brain"] and kw == {"input": json.dumps({"b": 1, "a": 2}), "capture_output": True, "text": True,
                                           "check": False, "timeout": 180.0}
    assert kw["check"] is False and isinstance(kw["timeout"], float)
    monkeypatch.setenv("TANISHI_PLAN_BRAIN_TIMEOUT", "7")
    CommandPlanner("/x/brain").ask({})
    assert calls[1][1]["timeout"] == 7.0


def test_command_planner_failures(monkeypatch):
    def boom(exc):
        def run(argv, **kw):
            raise exc
        return run

    monkeypatch.setattr(subprocess, "run", boom(FileNotFoundError("nope")))
    with pytest.raises(BrainError) as e:
        CommandPlanner("/x").ask({})
    assert str(e.value) == "planner command failed: FileNotFoundError" and e.value.__cause__ is None
    monkeypatch.setattr(subprocess, "run", boom(subprocess.TimeoutExpired("x", 1)))
    with pytest.raises(BrainError) as e:
        CommandPlanner("/x").ask({})
    assert str(e.value) == "planner command failed: TimeoutExpired"
    monkeypatch.setattr(subprocess, "run", boom(PermissionError("denied")))
    with pytest.raises(BrainError, match="planner command failed: PermissionError"):
        CommandPlanner("/x").ask({})
    monkeypatch.setattr(subprocess, "run", boom(RuntimeError("other")))
    with pytest.raises(RuntimeError):
        CommandPlanner("/x").ask({})
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: Done("{}", 3))
    with pytest.raises(BrainError) as e:
        CommandPlanner("/x").ask({})
    assert str(e.value) == "planner command exited 3"
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: Done("not json"))
    with pytest.raises(BrainError, match="did not answer with JSON"):
        CommandPlanner("/x").ask({})


def test_as_object():
    assert brain._as_object('{"a": 1}') == {"a": 1}
    for bad in ("", "nope", "{", None, 5):  # None and 5 are a TypeError to json.loads
        with pytest.raises(BrainError) as e:
            brain._as_object(bad)
        assert str(e.value) == "the brain did not answer with JSON"
    for bad in ("[1]", '"s"', "null", "3"):
        with pytest.raises(BrainError) as e:
            brain._as_object(bad)
        assert str(e.value) == "the brain's answer is not a JSON object"


def test_claude_planner_passes_the_request_to_the_plan_brain(monkeypatch):
    calls = []

    def ask_plan(system, prompt, schema, **kw):
        calls.append((system, prompt, schema, kw))
        return {"tasks": []}

    monkeypatch.setattr(claude_plan, "ask_plan", ask_plan)
    assert ClaudePlanner().model == "sonnet"
    assert ClaudePlanner("opus").ask({"b": 1, "a": 2}) == {"tasks": []}
    system, prompt, schema, kw = calls[0]
    assert system is brain.GUIDE and prompt == '{"a": 2, "b": 1}' and schema is brain.REPLY_SCHEMA
    assert kw == {"model": "opus", "personal": False} and kw["personal"] is False


def test_claude_planner_errors(monkeypatch):
    def raising(exc):
        def ask_plan(*a, **k):
            raise exc
        return ask_plan

    monkeypatch.setattr(claude_plan, "ask_plan", raising(claude_plan.PlanLimit("reset at 9")))
    with pytest.raises(PlanLimitReached) as e:
        ClaudePlanner().ask({})
    assert str(e.value) == "reset at 9" and not isinstance(e.value, BrainError)
    long = "x" * 400
    for exc in (claude_plan.BrainError(long), claude_plan.BrainRefused(long)):
        monkeypatch.setattr(claude_plan, "ask_plan", raising(exc))
        with pytest.raises(BrainError) as e:
            ClaudePlanner().ask({})
        assert str(e.value) == "x" * 300
    monkeypatch.setattr(claude_plan, "ask_plan", raising(claude_plan.BrainRefused("off")))
    with pytest.raises(BrainError, match="^off$"):
        ClaudePlanner().ask({})
    monkeypatch.setattr(claude_plan, "ask_plan", raising(RuntimeError("other")))
    with pytest.raises(RuntimeError):
        ClaudePlanner().ask({})


def _urlopen(monkeypatch, payload=None, exc=None):
    calls = []

    def urlopen(req, timeout=None):
        calls.append((req, timeout))
        if exc:
            raise exc
        return io.BytesIO(payload if isinstance(payload, bytes) else json.dumps(payload).encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return calls


def test_ollama_planner_request(monkeypatch):
    calls = _urlopen(monkeypatch, {"message": {"content": '{"tasks": []}'}})
    assert OllamaPlanner("m:1").ask({"b": 1, "a": 2}) == {"tasks": []}
    req, timeout = calls[0]
    assert timeout == 900 and req.full_url == "http://localhost:11434/api/chat"
    assert req.get_header("Content-type") == "application/json"
    body = json.loads(req.data.decode())
    assert body == {"model": "m:1", "stream": False, "format": "json", "options": {"temperature": 0},
                    "messages": [{"role": "system", "content": brain.GUIDE}, {"role": "user", "content": '{"a": 2, "b": 1}'}]}
    assert body["stream"] is False and body["options"]["temperature"] == 0 and not isinstance(body["options"]["temperature"], bool)


def test_ollama_planner_host_and_default_model(monkeypatch):
    calls = _urlopen(monkeypatch, {"message": {"content": "{}"}})
    assert OllamaPlanner().model == "gemma3:4b" and OllamaPlanner().name == "ollama:gemma3:4b"
    monkeypatch.setenv("OLLAMA_HOST", "http://box:9/")
    OllamaPlanner().ask({})
    assert calls[0][0].full_url == "http://box:9/api/chat"
    monkeypatch.setenv("OLLAMA_HOST", "http://box:9///")
    OllamaPlanner().ask({})
    assert calls[1][0].full_url == "http://box:9/api/chat"


def test_ollama_planner_failures(monkeypatch):
    _urlopen(monkeypatch, exc=ConnectionRefusedError("down"))
    with pytest.raises(BrainError) as e:
        OllamaPlanner().ask({})
    assert str(e.value) == "ollama failed: ConnectionRefusedError"
    _urlopen(monkeypatch, payload=b"<html>")
    with pytest.raises(BrainError) as e:
        OllamaPlanner().ask({})
    assert str(e.value) == "ollama failed: JSONDecodeError"
    _urlopen(monkeypatch, exc=RuntimeError("other"))
    with pytest.raises(RuntimeError):
        OllamaPlanner().ask({})
    for payload in ({}, {"message": None}, {"message": {}}, {"message": {"content": ""}}):
        _urlopen(monkeypatch, payload)
        with pytest.raises(BrainError, match="did not answer with JSON"):
            OllamaPlanner().ask({})
    _urlopen(monkeypatch, {"message": {"content": "[1]"}})
    with pytest.raises(BrainError, match="not a JSON object"):
        OllamaPlanner().ask({})
