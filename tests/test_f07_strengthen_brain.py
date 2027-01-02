"""F07 strengthener (rule 3): the parts of tanishi.core.brain that F07 changed.

The brain is built without its constructor and given only what the code under test reads. No model, no Warden, no
network and no event database is touched: the models, the tool registry, the spend check and the event log are
stand-ins. The facts and messages are invented."""
from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
import time as real_time
from types import SimpleNamespace

import pytest

brain_mod = importlib.import_module("tanishi.core.brain")
TanishiBrain = brain_mod.TanishiBrain
Message = brain_mod.Message
BrainResponse = brain_mod.BrainResponse


def run(coro):
    return asyncio.run(coro)


def make(**attrs) -> TanishiBrain:
    brain = TanishiBrain.__new__(TanishiBrain)
    brain.config = SimpleNamespace(offline_mode=False, privacy_mode=False, max_conversation_history=10,
                                   ollama_model="", ollama_base_url=None)
    brain.conversation_history = []
    for name, value in attrs.items():
        setattr(brain, name, value)
    return brain


@pytest.fixture
def events(monkeypatch):
    seen = []
    monkeypatch.setattr(brain_mod, "_record", lambda kind, payload, session_id: seen.append((kind, payload, session_id)))
    return seen


# ---------------------------------------------------------------- _ToolOutcomes


class _Lost(BaseException):
    """Not an Exception: what a cancelled or interrupted call raises."""


def _outcomes(result=None, error=None):
    async def execute(name, *args, **kwargs):
        if error is not None:
            raise error
        return result

    return brain_mod._ToolOutcomes(SimpleNamespace(execute=execute))


def test_a_tool_call_is_noted_as_failed_unless_it_says_it_succeeded():
    for result in (SimpleNamespace(success=False), SimpleNamespace(), SimpleNamespace(success="yes"),
                   SimpleNamespace(success=None)):
        tools = _outcomes(result)
        assert run(tools.execute("t")) is result
        assert tools.failed == ["t"], result
    ok = _outcomes(SimpleNamespace(success=True))
    run(ok.execute("t"))
    assert ok.failed == []


def test_a_tool_call_that_raises_anything_is_noted_and_raised_again():
    for error in (RuntimeError("x"), _Lost(), KeyboardInterrupt()):
        tools = _outcomes(error=error)
        with pytest.raises(type(error)):
            run(tools.execute("t"))
        assert tools.failed == ["t"]


def test_everything_else_passes_through_to_the_registry():
    tools = brain_mod._ToolOutcomes(SimpleNamespace(tools={"a": 1}))
    assert tools.tools == {"a": 1}


# ---------------------------------------------------------------- refusing a cloud-tagged Ollama model


def test_refusal_names_the_mode_and_the_model(monkeypatch):
    monkeypatch.delenv("TANISHI_OFFLINE", raising=False)
    offline = make(config=SimpleNamespace(offline_mode=True, privacy_mode=False, ollama_model="big:cloud",
                                          ollama_base_url=None))
    with pytest.raises(brain_mod.CloudBlockedError) as caught:
        offline._refuse_cloud_tagged_model()
    assert str(caught.value) == (
        "offline mode is on, and OLLAMA_MODEL (big:cloud) is an Ollama cloud model, not a local one. "
        "Set OLLAMA_MODEL to a model that runs on this machine.")


def test_refusal_without_a_mode_reason_says_privacy_and_an_unset_model(monkeypatch):
    monkeypatch.delenv("TANISHI_OFFLINE", raising=False)
    plain = make(config=SimpleNamespace(offline_mode=False, privacy_mode=False, ollama_model="",
                                        ollama_base_url=None))
    with pytest.raises(brain_mod.CloudBlockedError) as caught:
        plain._refuse_cloud_tagged_model()
    assert str(caught.value).startswith("privacy mode is on, and OLLAMA_MODEL (unset) is an Ollama cloud model")


def test_a_local_model_is_not_refused():
    make(config=SimpleNamespace(offline_mode=True, privacy_mode=False, ollama_model="gemma3:4b",
                                ollama_base_url="http://localhost:11434"))._refuse_cloud_tagged_model()


# ---------------------------------------------------------------- history a cloud model may see


def test_history_for_cloud_keeps_user_words_and_cloud_answers_only():
    stand_in = brain_mod.LOCAL_ANSWER_STANDIN
    history_for_cloud = TanishiBrain._history_for_cloud
    assert history_for_cloud(Message("user", "my words", metadata={"model_used": "ollama"})) == "my words"
    assert history_for_cloud(Message("assistant", "a", metadata={"model_used": "claude (x)"})) == "a"
    assert history_for_cloud(Message("assistant", "a", metadata={"model_used": "claude (error)"})) == stand_in
    assert history_for_cloud(Message("assistant", "a", metadata={"model_used": "ollama (gemma)"})) == stand_in
    assert history_for_cloud(Message("assistant", "a", metadata={})) == stand_in
    assert history_for_cloud(Message("assistant", "a", metadata={"model_used": None})) == stand_in
    assert history_for_cloud(Message("assistant", "a", metadata=None)) == stand_in


def test_build_messages_defaults_to_the_history_as_it_is():
    assert inspect.signature(TanishiBrain._build_messages).parameters["for_cloud"].default is False
    brain = make(conversation_history=[Message("user", "q"),
                                       Message("assistant", "local secret", metadata={"model_used": "ollama"})])
    assert brain._build_messages("next") == [{"role": "user", "content": "q"},
                                             {"role": "assistant", "content": "local secret"},
                                             {"role": "user", "content": "next"}]
    assert brain._build_messages("next", for_cloud=True)[1]["content"] == brain_mod.LOCAL_ANSWER_STANDIN


# ---------------------------------------------------------------- where a turn goes when saved facts bear on it


def _routed(model, facts, keep_local, local_up=True):
    """Which model answers: a fake `_think` environment that records the route and the prompt."""
    seen = {}

    async def claude(system_prompt, messages, user_input):
        seen["route"] = "claude"
        return BrainResponse(content="c", model_used="claude (x)")

    async def ollama(system_prompt, messages):
        seen["route"] = "ollama"
        return BrainResponse(content="o", model_used="ollama (x)")

    def system_prompt(user_input, mood, style, extra, saved_facts="", personal=False):
        seen["prompt"] = (saved_facts, personal)
        return "SYSTEM"

    brain = make(
        _select_model=lambda u: model, _saved_facts=lambda u: facts,
        _saved_facts_keep_turn_local=lambda u: keep_local, _local_model_up=lambda: local_up,
        _system_prompt=system_prompt, _build_messages=lambda u, for_cloud=False: [{"for_cloud": for_cloud}],
        _think_claude_with_tools=claude, _think_ollama=ollama, _schedule_skill_extraction=lambda r: None,
    )
    run(brain._think("a question", "casual", "", ""))
    seen["history"] = [(m.role, m.content) for m in brain.conversation_history]
    return seen


@pytest.mark.parametrize("model, facts, keep_local, route", [
    ("claude", "FACT", True, "ollama"),     # saved facts bear on it and the local model is up: stays on this machine
    ("claude", "", True, "claude"),         # no facts: nothing to protect
    ("claude", "FACT", False, "claude"),    # a turn that needs live tools stays on the model that has them
    ("claude", "", False, "claude"),
    ("ollama", "FACT", True, "ollama"),
    ("ollama", "", False, "ollama"),
])
def test_turn_routing_with_saved_facts(model, facts, keep_local, route):
    assert _routed(model, facts, keep_local)["route"] == route


def test_saved_facts_reach_only_a_prompt_for_a_local_model():
    local = _routed("claude", "FACT", True)
    assert local["prompt"] == ("FACT", True)
    cloud = _routed("claude", "FACT", False)
    assert cloud["prompt"] == ("", False)
    assert _routed("ollama", "FACT", True, local_up=False)["prompt"] == ("", False)
    assert local["history"] == [("user", "a question"), ("assistant", "o")]


def test_the_history_sent_to_a_cloud_model_is_the_cloud_view():
    seen = {}

    async def claude(system_prompt, messages, user_input):
        seen["messages"] = messages
        return BrainResponse(content="c", model_used="claude (x)")

    brain = make(_select_model=lambda u: "claude", _saved_facts=lambda u: "", _local_model_up=lambda: True,
                 _system_prompt=lambda *a, **k: "S", _think_claude_with_tools=claude,
                 _schedule_skill_extraction=lambda r: None,
                 _build_messages=lambda u, for_cloud=False: [{"for_cloud": for_cloud}])
    run(brain._think("q", "casual", "", ""))
    assert seen["messages"] == [{"for_cloud": True}]


@pytest.mark.parametrize("local_up, realtime, client, expected", [
    (False, False, None, False),
    (False, True, object(), False),
    (True, False, None, True),
    (True, False, object(), True),
    (True, True, None, True),
    (True, True, object(), False),   # needs the live tools and there is a Claude client: stays on Claude
])
def test_saved_facts_keep_turn_local(local_up, realtime, client, expected):
    brain = make(_local_model_up=lambda: local_up, _needs_realtime_tools=lambda u: realtime, claude_client=client)
    assert brain._saved_facts_keep_turn_local("a message") is expected


def test_saved_facts_keep_turn_local_without_any_claude_client_attribute():
    brain = make(_local_model_up=lambda: True, _needs_realtime_tools=lambda u: True)
    assert brain._saved_facts_keep_turn_local("a message") is True


# ---------------------------------------------------------------- the system prompt and personal memory


@pytest.fixture
def prompt_env(monkeypatch):
    skill_store = importlib.import_module("tanishi.skills.skill_store")
    monkeypatch.setattr(skill_store, "find_matching_skills", lambda *a, **k: [])
    dream = importlib.import_module("tanishi.memory.dream")
    asked = {}

    class FakeDream:
        def __init__(self, memory, config):
            pass

        def get_dream_context(self, max_tokens):
            asked["max_tokens"] = max_tokens
            return asked.get("text", "")

    monkeypatch.setattr(dream, "DreamCycle", FakeDream)
    monkeypatch.setattr(brain_mod, "get_system_prompt", lambda current_mode, style, extra_context: extra_context)
    return asked


def _prompt_brain(core="CORE"):
    return make(memory_manager=SimpleNamespace(build_core_context=lambda: core))


def test_personal_prompt_holds_dream_core_extra_and_facts_in_that_order(prompt_env):
    prompt_env["text"] = "- a dream"
    out = _prompt_brain()._system_prompt("q", "casual", "", "EXTRA", saved_facts="FACTS", personal=True)
    assert out == "- a dream\n\nCORE\n\nEXTRA\n\nFACTS"
    assert prompt_env["max_tokens"] == 500


def test_personal_prompt_without_extra_context(prompt_env):
    assert _prompt_brain()._system_prompt("q", "casual", "", "", saved_facts="FACTS", personal=True) == "CORE\n\nFACTS"
    assert _prompt_brain()._system_prompt("q", "casual", "", "", personal=True) == "CORE"
    assert _prompt_brain(core="")._system_prompt("q", "casual", "", "EXTRA", saved_facts="FACTS",
                                                 personal=True) == "EXTRA\n\nFACTS"


def test_a_prompt_for_another_model_has_no_personal_memory(prompt_env):
    prompt_env["text"] = "- a dream"
    brain = _prompt_brain()
    out = brain._system_prompt("q", "casual", "", "CORE\n\nEXTRA", saved_facts="FACTS", personal=False)
    assert out == "EXTRA"                       # the core block a caller put in extra_context is taken out too
    assert "max_tokens" not in prompt_env


def test_core_memory_block_is_empty_and_quiet_when_it_cannot_be_read(caplog):
    def broken():
        raise RuntimeError("CORE-SECRET-TEXT")

    brain = make(memory_manager=SimpleNamespace(build_core_context=broken))
    with caplog.at_level(logging.WARNING, logger=brain_mod.logger.name):
        assert brain._core_memory_block() == ""
    assert "RuntimeError" in caplog.text and "CORE-SECRET-TEXT" not in caplog.text
    assert make(memory_manager=None)._core_memory_block() == ""
    assert make()._core_memory_block() == ""
    assert _prompt_brain(core="  CORE  ")._core_memory_block() == "CORE"
    assert _prompt_brain(core=None)._core_memory_block() == ""


def test_without_core_memory_removes_only_the_block():
    brain = _prompt_brain()
    assert brain._without_core_memory("a CORE b") == "a  b"
    assert brain._without_core_memory("nothing") == "nothing"
    assert _prompt_brain(core="")._without_core_memory("a CORE b") == "a CORE b"


# ---------------------------------------------------------------- the substrate path


def test_substrate_gives_the_local_model_a_personal_prompt_with_the_saved_facts(monkeypatch, events):
    loop = importlib.import_module("tanishi.substrate.loop")

    def cannot_build(*args, **kwargs):
        raise RuntimeError("stop before anything runs")

    monkeypatch.setattr(loop, "CognitiveLoop", cannot_build)
    calls = []

    def system_prompt(user_input, mood, style, extra, saved_facts="", personal=False):
        calls.append((saved_facts, personal))
        return "P" if personal else "S"

    async def fallback(user_input, mood, style, extra):
        return "fell back"

    brain = make(_system_prompt=system_prompt, _local_model_up=lambda: True, _saved_facts=lambda u: "FACTS",
                 _think=fallback, tool_registry=None, memory_manager=None, max_tool_loops=1)
    assert run(brain._think_substrate("a question", "casual", "", "")) == "fell back"
    assert calls == [("", False), ("FACTS", True)]
    assert events[0][0] == "loop_fallback"
    calls.clear()
    brain._local_model_up = lambda: False
    run(brain._think_substrate("a question", "casual", "", ""))
    assert calls == [("", False)]               # no local model: no personal prompt is built at all


def _decision(provider):
    return SimpleNamespace(provider=provider, model_id="m")


def test_substrate_generate_uses_the_local_prompt_only_for_the_local_model():
    router = importlib.import_module("tanishi.substrate.router")
    prompts = []

    async def ollama(system_prompt, messages):
        prompts.append(system_prompt)
        return BrainResponse(content="ok", model_used="ollama (x)")

    brain = make(_think_ollama=ollama)
    assert run(brain._substrate_generate("SHARED", local_system_prompt="LOCAL")(
        _decision(router.LOCAL_PROVIDER), "p")) == "ok"
    assert run(brain._substrate_generate("SHARED")(_decision(router.LOCAL_PROVIDER), "p")) == "ok"
    assert run(brain._substrate_generate("SHARED", local_system_prompt="")(_decision(router.LOCAL_PROVIDER), "p")) == "ok"
    assert prompts == ["LOCAL", "SHARED", ""]


# ---------------------------------------------------------------- skill candidates


def _response(content="done", **kwargs):
    return BrainResponse(content=content, model_used=kwargs.pop("model_used", "claude (x)"),
                         tools_used=kwargs.pop("tools_used", ["a", "b"]), **kwargs)


def _hist(*roles):
    return [Message(role, f"{role} {i}") for i, role in enumerate(roles)]


def _schedule(monkeypatch, history, response=None, should=True, turn=None, session="s1"):
    extractor = importlib.import_module("tanishi.skills.skill_extractor")
    monkeypatch.setattr(extractor, "should_extract_skill", lambda t, tools: should)
    brain = make(conversation_history=history)
    if session is not None:
        brain._active_session_id = session
    token = brain_mod._CURRENT_TURN.set(turn)
    try:
        brain._schedule_skill_extraction(response or _response())
    finally:
        brain_mod._CURRENT_TURN.reset(token)
    return brain.__dict__.get("_skill_candidates", {})


def test_skill_candidate_ttl_is_thirty_minutes():
    assert brain_mod.SKILL_CANDIDATE_TTL_S == 1800


def test_a_candidate_is_the_turn_think_recorded_not_the_history(monkeypatch):
    got = _schedule(monkeypatch, [], turn=("s7", "the request"))
    assert list(got) == ["s7"]
    assert got["s7"]["turn"] == [{"role": "user", "content": "the request"},
                                 {"role": "assistant", "content": "done"}]
    assert got["s7"]["tools"] == ["a", "b"]
    assert got["s7"]["at"] <= real_time.monotonic()


def test_a_candidate_outside_think_is_taken_from_the_last_two_messages(monkeypatch):
    for roles in (("user", "assistant"), ("user", "user", "assistant"), ("assistant", "user", "assistant")):
        history = _hist(*roles)
        got = _schedule(monkeypatch, history)
        assert got["s1"]["turn"][0] == {"role": "user", "content": history[-2].content}, roles


@pytest.mark.parametrize("roles", [
    (), ("assistant",), ("user",),
    ("user", "user"), ("assistant", "assistant"), ("assistant", "user"),
    ("assistant", "user", "user"), ("user", "assistant", "assistant"), ("user", "user", "user"),
])
def test_no_candidate_when_the_last_two_messages_are_not_a_request_and_its_reply(monkeypatch, roles):
    assert _schedule(monkeypatch, _hist(*roles)) == {}


def test_no_candidate_from_a_turn_that_failed_or_said_nothing(monkeypatch):
    turn = ("s1", "the request")
    assert _schedule(monkeypatch, [], _response(error="boom"), turn=turn) == {}
    assert _schedule(monkeypatch, [], _response(model_used="claude (error)"), turn=turn) == {}
    assert _schedule(monkeypatch, [], _response(tools_failed=["a"]), turn=turn) == {}
    assert _schedule(monkeypatch, [], _response(content="   "), turn=turn) == {}
    assert _schedule(monkeypatch, [], _response(content=None), turn=turn) == {}
    assert _schedule(monkeypatch, [], should=False, turn=turn) == {}
    assert list(_schedule(monkeypatch, [], turn=turn)) == ["s1"]


def test_skill_session_key_is_the_active_session_or_nothing():
    assert make(_active_session_id="abc")._skill_session_key() == "abc"
    assert make()._skill_session_key() == ""
    assert make(_active_session_id=None)._skill_session_key() == ""
    assert make(_active_session_id=7)._skill_session_key() == ""


def _settle(monkeypatch, events, *, age, text="that's perfect", session="s1", key="s1"):
    monkeypatch.setattr(brain_mod.time, "monotonic", lambda: 100000.0)
    learned = []
    brain = make(_learn_skill=lambda turn, tools: learned.append((turn, tools)))
    if session is not None:
        brain._active_session_id = session
    turn = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}]
    brain.__dict__["_skill_candidates"] = {key: {"turn": turn, "tools": ["x", "y"], "at": 100000.0 - age}}
    brain._settle_skill_candidate(text)
    return brain, learned, turn


def test_a_confirmed_candidate_inside_the_time_limit_is_learned(monkeypatch, events):
    brain, learned, turn = _settle(monkeypatch, events, age=10)
    assert events == [("skill_feedback", {"verdict": "confirmed", "tools": ["x", "y"]}, "s1")]
    assert learned == [(turn, ["x", "y"])]
    assert brain._skill_candidates == {}


def test_the_time_limit_is_thirty_minutes_exactly(monkeypatch, events):
    _, learned, _ = _settle(monkeypatch, events, age=1800)          # still in time at exactly the limit
    assert len(events) == 1 and len(learned) == 1
    events.clear()
    brain, learned, _ = _settle(monkeypatch, events, age=1800.5)    # too late: dropped without a verdict
    assert events == [] and learned == [] and brain._skill_candidates == {}


def test_a_verdict_that_is_not_a_confirmation_is_recorded_but_not_learned(monkeypatch, events):
    _, learned, _ = _settle(monkeypatch, events, age=1, text="no, that's wrong")
    assert events[0][1]["verdict"] == "corrected" and learned == []
    events.clear()
    _, learned, _ = _settle(monkeypatch, events, age=1, text="thanks")
    assert events[0][1]["verdict"] == "none" and learned == []


def test_a_candidate_with_no_session_is_recorded_without_a_session(monkeypatch, events):
    _settle(monkeypatch, events, age=1, session=None, key="")
    assert events[0][2] is None


def test_another_sessions_candidate_is_left_alone(monkeypatch, events):
    brain, learned, _ = _settle(monkeypatch, events, age=1, session="s2", key="s1")
    assert events == [] and learned == []
    assert list(brain._skill_candidates) == ["s1"]


def test_settling_with_nothing_held_does_nothing(monkeypatch, events):
    brain = make(_active_session_id="s1")
    brain._settle_skill_candidate("that's perfect")
    brain.__dict__["_skill_candidates"] = {}
    brain._settle_skill_candidate("that's perfect")
    assert events == []


class _InlineThread:
    def __init__(self, target, daemon=None):
        self.target, self.daemon = target, daemon

    def start(self):
        self.target()


def test_learning_a_skill_saves_what_was_extracted_and_never_raises(monkeypatch, capsys, caplog):
    extractor = importlib.import_module("tanishi.skills.skill_extractor")
    store = importlib.import_module("tanishi.skills.skill_store")
    monkeypatch.setattr(brain_mod.threading, "Thread", _InlineThread)
    saved = []
    monkeypatch.setattr(store, "save_skill", saved.append)
    monkeypatch.setattr(extractor, "extract_skill", lambda turn, tools: {"title": "Tidy up", "turn": turn, "t": tools})
    turn = [{"role": "user", "content": "q"}]
    brain = make()
    brain._learn_skill(turn, ["a", "b"])                       # called on an instance: it is a static method
    TanishiBrain._learn_skill(turn, ["a"])
    assert saved[0] == {"title": "Tidy up", "turn": turn, "t": ["a", "b"]} and len(saved) == 2
    assert "[skills] extracted new skill: 'Tidy up'" in capsys.readouterr().out

    monkeypatch.setattr(extractor, "extract_skill", lambda turn, tools: None)
    brain._learn_skill(turn, ["a"])
    assert len(saved) == 2

    def broken(turn, tools):
        raise RuntimeError("LEARN-SECRET")

    monkeypatch.setattr(extractor, "extract_skill", broken)
    with caplog.at_level(logging.WARNING, logger=brain_mod.logger.name):
        brain._learn_skill(turn, ["a"])
    assert "RuntimeError" in caplog.text and "LEARN-SECRET" not in caplog.text


# ---------------------------------------------------------------- the Claude tool loop and stored history


def _claude_brain(monkeypatch, result):
    async def allowed(model, kwargs):
        return True, ""

    async def no_report(model, usage):
        return None

    monkeypatch.setattr(brain_mod, "_spend_check", allowed)
    monkeypatch.setattr(brain_mod, "_report_cost", no_report)
    monkeypatch.setattr(brain_mod, "ensure_cloud_allowed", lambda config=None: None)
    usage = SimpleNamespace(input_tokens=1, output_tokens=2)
    replies = iter([
        SimpleNamespace(usage=usage, stop_reason="tool_use",
                        content=[SimpleNamespace(type="tool_use", name="fetch", input={"u": 1}, id="t1")]),
        SimpleNamespace(usage=usage, stop_reason="end_turn", content=[SimpleNamespace(type="text", text="all done")]),
    ])
    sent = []

    def create(**kwargs):
        sent.append([dict(m) for m in kwargs["messages"]])
        return next(replies)

    async def execute(name, args):
        return result

    return make(tool_registry=SimpleNamespace(get_claude_tools=list, execute=execute),
                claude_client=SimpleNamespace(messages=SimpleNamespace(create=create)),
                _claude_model_for_input=lambda u: "claude-test", max_tool_loops=3,
                _tool_status_callback=None), sent


def test_a_failed_tool_call_is_listed_as_failed_and_the_model_is_told(monkeypatch):
    failing = SimpleNamespace(success=False, output="", error="boom", execution_time_ms=1)
    brain, sent = _claude_brain(monkeypatch, failing)
    response = run(brain._think_claude_with_tools("SYS", [{"role": "user", "content": "q"}], user_input="q"))
    assert (response.tools_used, response.tools_failed, response.content) == (["fetch"], ["fetch"], "all done")
    assert sent[1][-1]["content"][0]["content"] == "Error: boom"


def test_a_successful_tool_call_is_not_listed_as_failed(monkeypatch):
    fine = SimpleNamespace(success=True, output="page text", error="", execution_time_ms=1)
    brain, sent = _claude_brain(monkeypatch, fine)
    response = run(brain._think_claude_with_tools("SYS", [{"role": "user", "content": "q"}], user_input="q"))
    assert (response.tools_used, response.tools_failed) == (["fetch"], [])
    assert sent[1][-1]["content"][0]["content"] == "page text"


def test_loading_a_session_keeps_the_model_that_answered():
    rows = [
        {"role": "user", "content": "q", "timestamp": "t1", "model_used": None},
        {"role": "assistant", "content": "a", "timestamp": "t2", "model_used": "claude (x)"},
        {"role": "system", "content": "skipped", "timestamp": "t3", "model_used": "x"},
    ]
    brain = make(memory_manager=SimpleNamespace(get_session_history=lambda sid, limit=None: rows))
    assert brain.load_session_history("s1") == 2
    assert [(m.role, m.content, m.timestamp, m.metadata) for m in brain.conversation_history] == [
        ("user", "q", "t1", {"model_used": ""}), ("assistant", "a", "t2", {"model_used": "claude (x)"})]
