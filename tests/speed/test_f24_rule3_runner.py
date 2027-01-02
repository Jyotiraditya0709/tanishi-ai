"""F24 rule 3: direct tests for tanishi.speed.runner (reply parsing, the brain-call loop with its retries and plan-limit
waits, routing, the tool step, the mission loop and run_all). The brain is a scripted fake and the tool call
(`capabilities.call`) is a fake that behaves like the real one on the points the runner relies on; a few tests at the
end use the real call through a fake HTTP post. Nothing sleeps: `asyncio.sleep` is replaced where the runner waits."""
from __future__ import annotations

import asyncio
import dataclasses
import inspect
import json
import logging
import random
import re
import time
import types
import typing

import pytest

from tanishi import capabilities
from tanishi.brains import claude_plan as cp
from tanishi.core_state import events, l3
from tanishi.speed import meter, prompts, workload
from tanishi.speed import runner as rn  # tanishi.speed.runner
from tanishi.speed.brain import BrainCall, FailedCall, PlanBrain, Usage
from tanishi.speed.pricing import call_cost
from tanishi.speed.runner import MissionRun, Reply, Runner, ToolRec, parse_reply
from tanishi.speed.workload import Mission, Tool, Workload
from tanishi.tools.registry import current_mission

# ------------------------------------------------------------------ fixtures and fakes

LOOK_SCHEMA = {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]}
SUB_SCHEMA = {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}


def make_workload(n=1, tools=("look", "sub")):
    return Workload("wl", [Mission(f"M-{i}", f"objective {i}", tuple(tools)) for i in range(n)],
                    {"look": Tool("look", "Look one up.", LOOK_SCHEMA, True, "http://h/look"),
                     "sub": Tool("sub", "Deliver once.", SUB_SCHEMA, False, "http://h/sub")})


def look(key, **more):
    return {"tool": "look", "input": {"key": key, **more}}


def sub(text="ANSWER"):
    return {"tool": "sub", "input": {"text": text}}


DONE = {"tool": "none", "input": {}}


def one(action, done=False, notes=None):
    r = {"action": action, "done": done}
    if notes is not None:
        r["notes"] = notes
    return r


def many(*actions, done=False, notes=None):
    r = {"actions": list(actions), "done": done}
    if notes is not None:
        r["notes"] = notes
    return r


USAGE = Usage(10, 0, 0, 5)


class ScriptBrain:
    """Answers from a list. An item is a structured dict, (structured, usage), or an exception to raise."""

    def __init__(self, *script):
        self.script = list(script)
        self.asked: list[dict] = []
        self._clock = 0.0

    async def ask(self, system, prompt, schema, *, model):
        self.asked.append({"system": system, "prompt": prompt, "schema": schema, "model": model})
        if not self.script:
            raise AssertionError("the brain was asked more often than the test scripted")
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        structured, usage = item if isinstance(item, tuple) else (item, USAGE)
        self._clock += 1.0
        return structured, usage, self._clock, self._clock + 0.5


class FakeTools:
    """Stands in for capabilities.call on the points the runner relies on: the raw text goes to RAW_TEXT as soon as the
    tool has answered, the rest ("recording") finishes afterwards, and a delivery is OK only when it names the mission."""

    def __init__(self, monkeypatch):
        self.calls: list[dict] = []
        self.handlers: dict = {}
        self.active = 0
        self.max_active = 0
        self.recorded: list = []
        self.scopes: list = []
        self.give_at = None  # a fixed time to report, else perf_counter
        self.raw = True
        self.output = None  # when set, the result's output (instead of the text)
        self.twice = False
        self.record_steps = 2  # loop turns the recording takes after the text was handed over
        monkeypatch.setattr(capabilities, "call", self.call)

    async def call(self, registry, tool, args, *, mission_id, brain, model, personal):
        self.calls.append({"registry": registry, "tool": tool, "args": args, "mission_id": mission_id, "brain": brain,
                           "model": model, "personal": personal})
        self.scopes.append(current_mission())
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            for _ in range(3):
                await asyncio.sleep(0)  # lets calls that run together overlap
            handler = self.handlers.get(tool)
            try:
                text = handler(args) if handler else (f"RECEIPT[{mission_id}]" if tool == "sub" else f"VALUE[{args.get('key')}]=1")
            except Exception as e:  # noqa: BLE001
                return types.SimpleNamespace(status=l3.CallStatus.FAILED, output=f"{type(e).__name__}: {e}",
                                             failure_kind="other")
            give = workload.RAW_TEXT.get()
            if give is not None and self.raw:
                give(text, self.give_at if self.give_at is not None else time.perf_counter())
                if self.twice:
                    give("second text", 99.0)
            for _ in range(self.record_steps):
                await asyncio.sleep(0)
            self.recorded.append((tool, dict(args)))
            ok = tool != "sub" or mission_id in text
            return types.SimpleNamespace(status=l3.CallStatus.OK if ok else l3.CallStatus.FAILED,
                                         output=self.output if self.output is not None else text,
                                         failure_kind=None if ok else "other")
        finally:
            self.active -= 1


@pytest.fixture()
def tools(monkeypatch):
    return FakeTools(monkeypatch)


@pytest.fixture()
def sleeps(monkeypatch):
    """The waits the runner asked for; none of them really waits."""
    waited: list[float] = []

    async def fake_sleep(s, result=None):
        waited.append(s)
        return result

    monkeypatch.setattr(rn.asyncio, "sleep", fake_sleep)
    return waited


def runner_for(brain, cfg=None, *, n=1, tools=("look", "sub"), on_done=None):
    return Runner(make_workload(n, tools), cfg or prompts.Config(), brain=brain, on_done=on_done)


def go(coro):
    return asyncio.run(coro)


def do_mission(script, cfg=None, *, tools_allowed=("look", "sub"), mission=0):
    brain = ScriptBrain(*script)
    r = runner_for(brain, cfg, tools=tools_allowed)
    run = go(r.run_mission(r.workload.missions[mission]))
    return r, brain, run


# ------------------------------------------------------------------ plain values


def test_constants_and_exports():
    assert (rn.MAX_BRAIN_CALLS, rn.MAX_STALLS, rn.MAX_CALL_RETRIES) == (24, 2, 2)
    assert rn.PLAN_LIMIT_WAITS == (30.0, 120.0, 300.0)
    assert rn.__all__ == ["MissionRun", "Reply", "Runner", "ToolRec", "Usage", "parse_reply"]
    assert rn.logger.name == "tanishi.speed.runner"


def test_new_call_id_is_a_fresh_32_character_hex_string():
    a, b = rn.new_call_id(), rn.new_call_id()
    assert re.fullmatch(r"[0-9a-f]{32}", a) and a != b


def test_toolrec_and_reply_and_missionrun_defaults():
    t = ToolRec("look", {"k": 1}, 1.0, 2.0, True, False, "sonnet")
    assert (t.tool, t.input, t.t_start, t.t_end, t.ok, t.read_only, t.model) == ("look", {"k": 1}, 1.0, 2.0, True, False, "sonnet")
    assert t == ToolRec("look", {"k": 1}, 1.0, 2.0, True, False, "sonnet")
    assert dataclasses.is_dataclass(ToolRec) and dataclasses.is_dataclass(Reply) and dataclasses.is_dataclass(MissionRun)
    r = Reply([], "", False)
    assert r.malformed is False
    run = MissionRun(Mission("M", "o", ()))
    assert (run.calls, run.tools, run.pending, run.trace) == ([], [], [], [])
    assert (run.effect_attempted, run.effect_ok, run.error, run.paused) == (False, False, None, False)
    other = MissionRun(Mission("N", "o", ()))
    assert run.calls is not other.calls and run.tools is not other.tools and run.pending is not other.pending
    assert run.trace is not other.trace


def test_missionrun_times_and_cost_are_properties():
    for name in ("t_first", "t_submit_end", "t_last", "cost_usd"):
        assert isinstance(inspect.getattr_static(MissionRun, name), property)
    run = MissionRun(Mission("M", "o", ()))
    assert run.t_first == 0.0 and run.t_last == 0.0 and run.t_submit_end is None and run.cost_usd == 0
    assert isinstance(run.t_first, float) and isinstance(run.t_last, float)

    def bc(t0, t1, cost):
        return BrainCall("M", "sonnet", t0, t1, USAGE, {}, cost)

    run.calls += [bc(5.0, 6.0, 0.25), bc(3.0, 9.0, 0.5)]
    run.tools += [ToolRec("look", {}, 4.0, 4.5, True, True, "s"), ToolRec("sub", {}, 7.0, 8.5, True, False, "s"),
                  ToolRec("sub", {}, 6.0, 8.0, False, False, "s"), ToolRec("look", {}, 6.0, 12.0, True, True, "s")]
    assert run.t_first == 3.0
    assert run.t_last == 12.0
    assert run.t_submit_end == 8.5  # the latest end of a tool with an effect; lookups do not count
    assert run.cost_usd == 0.75
    only_reads = MissionRun(Mission("M", "o", ()))
    only_reads.tools.append(ToolRec("look", {}, 1.0, 2.0, True, True, "s"))
    assert only_reads.t_submit_end is None and only_reads.t_first == 1.0 and only_reads.t_last == 2.0


def test_runner_annotations_evaluate():
    # `from __future__ import annotations`: a broken annotation only shows when it is evaluated
    assert typing.get_type_hints(MissionRun.t_submit_end.fget)["return"] == typing.Optional[float]  # noqa: UP045
    assert typing.get_type_hints(Runner.__init__)["brain"] == typing.Optional[PlanBrain]  # noqa: UP045
    assert "on_done" in typing.get_type_hints(Runner.__init__)
    assert typing.get_type_hints(Runner._ask)["return"] == typing.Optional[BrainCall]  # noqa: UP045
    assert typing.get_type_hints(Runner._decide)["return"] == typing.Optional[Reply]  # noqa: UP045
    assert typing.get_type_hints(MissionRun)["error"] == typing.Optional[str]  # noqa: UP045
    assert typing.get_type_hints(Runner.run_mission)["return"] is MissionRun


def test_runner_takes_its_brain_and_callback_by_keyword_only():
    params = inspect.signature(Runner.__init__).parameters
    assert params["brain"].kind is inspect.Parameter.KEYWORD_ONLY and params["brain"].default is None
    assert params["on_done"].kind is inspect.Parameter.KEYWORD_ONLY and params["on_done"].default is None
    assert params["workload"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    with pytest.raises(TypeError):
        Runner(make_workload(), prompts.Config(), ScriptBrain())  # type: ignore[misc]


def test_runner_keeps_its_parts_and_registers_the_workload_tools():
    wl = make_workload()
    brain = ScriptBrain()
    seen = []
    r = Runner(wl, prompts.Config(caching=True), brain=brain, on_done=seen.append)
    assert r.workload is wl and r.cfg == prompts.Config(caching=True) and r.brain is brain and r.on_done == seen.append
    assert {"look", "sub"} <= set(r.registry.contracts)
    d = Runner(wl, prompts.Config())
    assert isinstance(d.brain, PlanBrain) and d.on_done is None


def test_caps_json_lists_the_missions_tools_sorted_by_key():
    r = runner_for(ScriptBrain())
    m = Mission("M", "o", ("sub", "look"))
    text = r._caps_json(m)
    assert text == json.dumps([
        {"tool": "sub", "description": "Deliver once.", "args_schema": r.registry.contracts["sub"].contract.args_schema},
        {"tool": "look", "description": "Look one up.", "args_schema": r.registry.contracts["look"].contract.args_schema},
    ], sort_keys=True)
    assert text.index('"args_schema"') < text.index('"description"') < text.index('"tool"')  # keys are sorted
    assert [d["tool"] for d in json.loads(r._caps_json(Mission("M", "o", ("look",))))] == ["look"]


# ------------------------------------------------------------------ parse_reply


OFFERED = {"look", "sub"}


def test_parse_reply_reads_a_list_of_actions_notes_and_done():
    r = parse_reply({"actions": [look("a"), sub("x")], "notes": "N", "done": True}, OFFERED)
    assert r == Reply([("look", {"key": "a"}), ("sub", {"text": "x"})], "N", True, malformed=False)


def test_parse_reply_reads_the_single_action_form():
    r = parse_reply({"action": look("a"), "done": False}, OFFERED)
    assert r.actions == [("look", {"key": "a"})] and r.notes == "" and r.done is False and r.malformed is False
    assert parse_reply({"action": None}, OFFERED) == Reply([], "", False)
    assert parse_reply({}, OFFERED) == Reply([], "", False)  # neither key: nothing asked, and not malformed
    assert parse_reply({"action": look("a"), "actions": []}, OFFERED).actions == []  # `actions` wins when present


def test_parse_reply_actions_that_are_not_a_list_are_malformed():
    for bad in ("look", 5, {"tool": "look"}, None):
        r = parse_reply({"actions": bad, "done": True, "notes": "n"}, OFFERED)
        assert r == Reply([], "", False, malformed=True)  # even a "done" is not believed
    assert parse_reply({"action": [look("a")]}, OFFERED) == Reply([], "", False, malformed=True)


def test_parse_reply_the_none_tool_and_nulls_are_not_actions_and_not_malformed():
    r = parse_reply({"actions": [None, DONE, look("a")], "done": True}, OFFERED)
    assert r.actions == [("look", {"key": "a"})] and r.malformed is False and r.done is True
    assert parse_reply({"action": DONE, "done": True}, OFFERED) == Reply([], "", True)


def test_parse_reply_a_bad_entry_is_skipped_but_marks_the_reply_malformed_and_the_rest_still_count():
    good = look("b")
    for bad in (5, "look", ["look"], {"input": {}}, {"tool": 5, "input": {}}, {"tool": "look", "input": "x"},
                {"tool": "look", "input": None}, {"tool": "rm", "input": {}}, {"tool": "none2"}):
        first = parse_reply({"actions": [bad, good]}, OFFERED)
        assert first.actions == [("look", {"key": "b"})] and first.malformed is True, bad
        last = parse_reply({"actions": [good, bad]}, OFFERED)
        assert last.actions == [("look", {"key": "b"})] and last.malformed is True, bad


def test_parse_reply_an_action_without_input_gets_an_empty_one_and_the_input_is_copied():
    r = parse_reply({"actions": [{"tool": "look"}]}, OFFERED)
    assert r.actions == [("look", {})] and r.malformed is False
    given = {"key": "a"}
    out = parse_reply({"actions": [{"tool": "look", "input": given}]}, OFFERED).actions[0][1]
    assert out == {"key": "a"} and out is not given
    assert parse_reply({"actions": [{"tool": "look", "input": {}}]}, OFFERED).actions == [("look", {})]


def test_parse_reply_a_tool_that_was_not_offered_is_dropped():
    r = parse_reply({"actions": [look("a")]}, {"sub"})
    assert r.actions == [] and r.malformed is True
    assert parse_reply({"actions": [look("a")]}, set()).malformed is True


def test_parse_reply_notes_only_count_when_text_and_done_only_when_true():
    assert parse_reply({"notes": 5}, OFFERED).notes == ""
    assert parse_reply({"notes": None}, OFFERED).notes == ""
    assert parse_reply({"notes": "x"}, OFFERED).notes == "x"
    for not_true in ("yes", 1, "true", None, 0, []):
        assert parse_reply({"done": not_true}, OFFERED).done is False
    assert parse_reply({"done": True}, OFFERED).done is True


# ------------------------------------------------------------------ _ask


def _failed(cause, usage=None, t0=1.0, t1=2.0):
    return FailedCall(cause, usage or Usage(input_tokens=7), t0, t1)


def _ask(script, *, model="sonnet"):
    brain = ScriptBrain(*script)
    r = runner_for(brain)
    run = MissionRun(r.workload.missions[0])
    got = go(r._ask(run, "PROMPT", {"schema": 1}, model))
    return got, run, brain


def test_ask_success_records_the_call_with_its_cost():
    got, run, brain = _ask([({"x": 1}, Usage(100, 200, 300, 400))], model="haiku")
    assert run.calls == [got]
    assert got.mission_id == "M-0" and got.model == "haiku" and got.structured == {"x": 1}
    assert (got.t_start, got.t_end) == (1.0, 1.5) and got.usage == Usage(100, 200, 300, 400)
    assert got.cost_usd == call_cost("haiku", 100, 200, 300, 400) > 0
    assert got.kept is True and got.error is None
    assert brain.asked == [{"system": prompts.SYSTEM, "prompt": "PROMPT", "schema": {"schema": 1}, "model": "haiku"}]


def test_ask_a_failed_call_is_recorded_with_cost_and_asked_again():
    got, run, brain = _ask([_failed(cp.BrainError("boom"), Usage(1000, 2, 3, 4)), ({"ok": 1}, USAGE)])
    assert len(brain.asked) == 2 and got is run.calls[1] and got.kept is True
    bad = run.calls[0]
    assert bad.kept is False and bad.structured is None and bad.error == "boom" and bad.model == "sonnet"
    assert (bad.t_start, bad.t_end) == (1.0, 2.0) and bad.usage == Usage(1000, 2, 3, 4)
    assert bad.cost_usd == call_cost("sonnet", 1000, 2, 3, 4) > 0
    assert run.error is None and run.paused is False


def test_ask_gives_up_after_two_retries_and_keeps_the_tail_of_the_error():
    msg = "A" * 250 + "B" * 150 + "C" * 300
    got, run, brain = _ask([_failed(cp.BrainError(msg)) for _ in range(3)] + [({"never": 1}, USAGE)])
    assert got is None and len(brain.asked) == 3 and len(brain.script) == 1
    assert len(run.calls) == 3 and all(c.kept is False for c in run.calls)
    assert run.error == "brain error: " + msg[-300:] and len(run.error) == len("brain error: ") + 300
    assert run.calls[0].error == msg[:200]  # a row keeps the start of it
    assert run.paused is False


def test_ask_a_plan_limit_pauses_the_mission_after_the_waits_and_does_not_count_as_a_failure(sleeps):
    limit = "L" * 250
    got, run, brain = _ask([_failed(cp.PlanLimit(limit)) for _ in range(4)])
    assert got is None and sleeps == [30.0, 120.0, 300.0] and len(brain.asked) == 4
    assert run.paused is True and run.error == "plan limit: " + limit[:200]
    assert len(run.calls) == 4 and all(c.kept is False for c in run.calls)


def test_ask_a_plan_limit_that_clears_goes_on(sleeps):
    got, run, _brain = _ask([_failed(cp.PlanLimit("limit")), _failed(cp.PlanLimit("limit")), ({"ok": 1}, USAGE)])
    assert got is run.calls[2] and sleeps == [30.0, 120.0]
    assert run.paused is False and run.error is None and [c.kept for c in run.calls] == [False, False, True]


def test_ask_a_retry_does_not_use_up_a_plan_limit_wait(sleeps):
    script = [_failed(cp.BrainError("e1")), _failed(cp.PlanLimit("l")), _failed(cp.BrainError("e2")),
              _failed(cp.PlanLimit("l")), ({"ok": 1}, USAGE)]
    got, run, brain = _ask(script)
    assert got is run.calls[-1] and sleeps == [30.0, 120.0] and len(brain.asked) == 5


def test_ask_retries_after_the_last_plan_limit_wait_are_still_allowed(sleeps):
    script = [_failed(cp.PlanLimit("l")) for _ in range(3)] + [_failed(cp.BrainError("e")), ({"ok": 1}, USAGE)]
    got, run, brain = _ask(script)
    assert got is run.calls[-1] and sleeps == [30.0, 120.0, 300.0] and len(brain.asked) == 5


def test_ask_a_plan_limit_raised_before_any_tokens_is_handled_the_same_way(sleeps):
    limit = "P" * 260
    got, run, brain = _ask([cp.PlanLimit(limit)] * 4)
    assert got is None and sleeps == [30.0, 120.0, 300.0] and len(brain.asked) == 4
    assert run.paused is True and run.error == "plan limit: " + limit[:200] and run.calls == []


def test_ask_a_bare_plan_limit_that_clears_goes_on(sleeps):
    got, run, _brain = _ask([cp.PlanLimit("l"), ({"ok": 1}, USAGE)])
    assert got is run.calls[0] and sleeps == [30.0] and run.paused is False and run.error is None


def test_ask_a_refusal_stops_at_once_with_the_reason(sleeps):
    got, run, brain = _ask([cp.BrainRefused("the claude command is not installed"), ({"x": 1}, USAGE)])
    assert got is None and run.error == "brain refused: the claude command is not installed"
    assert len(brain.asked) == 1 and sleeps == [] and run.calls == [] and run.paused is False


def test_ask_a_login_check_that_timed_out_is_tried_again_after_one_second(sleeps):
    got, run, brain = _ask([cp.BrainRefused("claude auth status did not answer"), ({"ok": 1}, USAGE)])
    assert got is run.calls[0] and sleeps == [1.0] and len(brain.asked) == 2 and run.error is None


def test_ask_a_login_check_that_keeps_timing_out_is_refused_after_the_waits_are_used(sleeps):
    refused = cp.BrainRefused("claude auth status did not answer")
    got, run, brain = _ask([refused] * 5)
    assert got is None and sleeps == [1.0, 1.0, 1.0] and len(brain.asked) == 4
    assert run.error == "brain refused: claude auth status did not answer"


def test_ask_a_brain_error_before_tokens_stops_at_once_with_the_tail(sleeps):
    msg = "x" * 300 + "TAIL" * 25
    got, run, brain = _ask([cp.BrainError(msg), ({"x": 1}, USAGE)])
    assert got is None and len(brain.asked) == 1 and sleeps == [] and run.calls == []
    assert run.error == "brain error: " + msg[-300:]


def test_ask_another_exception_is_not_swallowed():
    with pytest.raises(RuntimeError, match="unexpected"):
        _ask([RuntimeError("unexpected")])


# ------------------------------------------------------------------ _needs_strong


def _strong(actions, *, done=False, malformed=False, attempted=False):
    r = runner_for(ScriptBrain())
    run = MissionRun(r.workload.missions[0])
    run.effect_attempted = attempted
    return r._needs_strong(Reply(actions, "", done, malformed=malformed), run)


@pytest.mark.parametrize("actions,done,malformed,attempted,want", [
    ([("look", {})], False, True, False, True),  # malformed: always
    ([], True, True, True, True),
    ([("sub", {})], False, False, False, True),  # an effect
    ([("look", {}), ("sub", {})], False, False, True, True),  # an effect among lookups
    ([("sub", {})], True, False, True, True),
    ([], False, False, False, True),  # nothing asked and not done
    ([], False, False, True, True),
    ([], True, False, False, True),  # "done" before any delivery was tried
    ([], True, False, True, False),  # "done" after the delivery: a cheap model may say so
    ([("look", {})], False, False, False, False),  # a plain lookup is kept
    ([("look", {}), ("look", {})], False, False, True, False),
    ([("look", {})], True, False, False, True),  # "done" with work still listed means nothing
])
def test_needs_strong_table(actions, done, malformed, attempted, want):
    assert _strong(actions, done=done, malformed=malformed, attempted=attempted) is want


# ------------------------------------------------------------------ _decide


def _decide(script, cfg, *, ctx=None, tools_allowed=("look", "sub")):
    brain = ScriptBrain(*script)
    r = runner_for(brain, cfg, tools=tools_allowed)
    run = MissionRun(r.workload.missions[0])
    ctx = ctx or prompts.MissionContext("objective 0")
    schema = prompts.schema_for(cfg, list(run.mission.tools))
    caps = r._caps_json(run.mission)
    reply = go(r._decide(run, ctx, schema, caps))
    return reply, run, brain, r, schema, caps


def test_decide_without_routing_asks_the_strong_model_once():
    cfg = prompts.Config()
    reply, run, brain, _r, schema, caps = _decide([one(look("a"))], cfg)
    assert reply == Reply([("look", {"key": "a"})], "", False)
    assert [a["model"] for a in brain.asked] == ["sonnet"]
    assert brain.asked[0]["prompt"] == prompts.build_prompt(cfg, prompts.MissionContext("objective 0"), caps)
    assert brain.asked[0]["schema"] == schema
    assert len(run.trace) == 1
    t = run.trace[0]
    assert t == {"model": "sonnet", "prompt": brain.asked[0]["prompt"], "reply": one(look("a")),
                 "usage": dataclasses.asdict(USAGE), "t0": 1.0, "t1": 1.5}


def test_decide_with_routing_keeps_a_cheap_lookup():
    cfg = prompts.Config(routing=True)
    reply, run, brain, *_ = _decide([one(look("a"))], cfg)
    assert reply.actions == [("look", {"key": "a"})]
    assert [a["model"] for a in brain.asked] == ["haiku"]
    assert [c.kept for c in run.calls] == [True]


def test_decide_with_routing_a_cheap_effect_is_asked_again_on_the_strong_model():
    cfg = prompts.Config(routing=True, clearing=True)
    ctx = prompts.MissionContext("objective 0", notes="CHEAP NOTES", dropped=3)
    ctx.entries.append(prompts.Entry("look", {"key": "z"}, "CLEARED", True))
    kept = prompts.Entry("look", {"key": "a"}, "VALUE a", True)
    ctx.history.extend([prompts.Entry("look", {"key": "z"}, "CLEARED", True), kept])
    reply, run, brain, _r, schema, caps = _decide([one(sub("X")), one(sub("Y"), done=True)], cfg, ctx=ctx)
    assert reply == Reply([("sub", {"text": "Y"})], "", True)
    assert [a["model"] for a in brain.asked] == ["haiku", "sonnet"]
    assert [c.kept for c in run.calls] == [False, True] and [c.model for c in run.calls] == ["haiku", "sonnet"]
    # the cheap model was asked with the notes, the strong one from every result, never from the notes
    assert brain.asked[0]["schema"] == schema and "notes" in schema["properties"]
    assert "CHEAP NOTES" in brain.asked[0]["prompt"]
    strong_ctx = prompts.MissionContext("objective 0", list(ctx.history))
    assert brain.asked[1]["prompt"] == prompts.build_prompt(cfg, strong_ctx, caps)
    assert "CHEAP NOTES" not in brain.asked[1]["prompt"] and "[result 1] look {\"key\": \"z\"}" in brain.asked[1]["prompt"]
    assert brain.asked[1]["schema"] == prompts.schema_for(cfg, ["look", "sub"], notes=False)
    assert "notes" not in brain.asked[1]["schema"]["properties"]
    assert [t["model"] for t in run.trace] == ["haiku", "sonnet"]


def test_decide_the_strong_reply_is_taken_as_it_comes_even_when_malformed():
    cfg = prompts.Config(routing=True)
    reply, run, brain, *_ = _decide([one(sub("X")), {"actions": "garbage"}], cfg)
    assert reply.malformed is True and len(brain.asked) == 2 and [c.kept for c in run.calls] == [False, True]


def test_decide_cheap_done_after_the_delivery_is_kept():
    cfg = prompts.Config(routing=True)
    r = runner_for(ScriptBrain(one(DONE, done=True)), cfg)
    run = MissionRun(r.workload.missions[0])
    run.effect_attempted = True
    reply = go(r._decide(run, prompts.MissionContext("o"), prompts.schema_for(cfg, ["look", "sub"]), "[]"))
    assert reply.done is True and [c.model for c in run.calls] == ["haiku"] and run.calls[0].kept is True


def test_decide_gives_up_when_a_call_cannot_be_made():
    cfg = prompts.Config(routing=True)
    reply, run, brain, *_ = _decide([cp.BrainError("nope"), one(look("a"))], cfg)
    assert reply is None and len(brain.asked) == 1 and run.error == "brain error: nope"
    reply, run, brain, *_ = _decide([one(sub("X")), cp.BrainError("second")], cfg)
    assert reply is None and len(brain.asked) == 2 and run.error == "brain error: second"
    assert [c.kept for c in run.calls] == [False]


def test_decide_only_offers_the_missions_tools():
    cfg = prompts.Config()
    reply, *_ = _decide([one(sub("X"))], cfg, tools_allowed=("look",))
    assert reply.actions == [] and reply.malformed is True


def test_decide_an_empty_structured_answer_is_an_empty_reply():
    reply, *_ = _decide([({}, USAGE)], prompts.Config())
    assert reply == Reply([], "", False)


# ------------------------------------------------------------------ _act


def _act(tools, tool, args, *, model="sonnet", mission="M-0", cfg=None):
    r = runner_for(ScriptBrain(), cfg)
    run = MissionRun(r.workload.missions[0])

    async def go_():
        with capabilities.mission_scope(mission):
            entry = await r._act(run, tool, args, model)
            rec_before = list(run.pending)
            await asyncio.gather(*run.pending)
            return entry, rec_before

    entry, pending = go(go_())
    return entry, run, r, pending


def test_act_a_lookup_goes_to_the_brain_as_soon_as_the_server_answered(tools):
    tools.handlers["look"] = lambda a: "VALUE=7"
    tools.give_at = 123.5
    entry, run, r, pending = _act(tools, "look", {"key": "a"}, model="haiku")
    assert entry == prompts.Entry("look", {"key": "a"}, "VALUE=7", True)
    (rec,) = run.tools
    assert rec.tool == "look" and rec.input == {"key": "a"} and rec.ok is True and rec.read_only is True
    assert rec.model == "haiku" and rec.t_end == 123.5 and isinstance(rec.t_start, float)
    assert len(pending) == 1 and len(run.pending) == 1 and run.pending[0].done()
    (call,) = tools.calls
    assert call["registry"] is r.registry and call["tool"] == "look" and call["args"] == {"key": "a"}
    assert call["mission_id"] == "M-0" and call["brain"] == l3.CLAUDE_PLAN and call["model"] == "haiku"
    assert call["personal"] is False
    assert workload.RAW_TEXT.get() is None  # the listener was put away again
    assert run.trace == [{"tool": "look", "input": {"key": "a"}, "ok": True, "text": "VALUE=7", "t0": rec.t_start,
                          "t1": 123.5}]


def test_act_a_lookup_hands_over_the_first_text_only(tools):
    tools.handlers["look"] = lambda a: "first text"
    tools.twice = True
    tools.output = "THE RECORDED COPY"
    entry, run, *_ = _act(tools, "look", {"key": "a"})
    assert entry.text == "first text" and run.tools[0].t_end != 99.0


def test_act_the_brain_gets_redacted_but_unclipped_text_and_the_trace_is_clipped(tools):
    secret = "sk-ant-api03-" + "a1B2c3D4e5" * 6
    text = "V" * 700 + " " + secret
    tools.handlers["look"] = lambda a: text
    entry, run, *_ = _act(tools, "look", {"key": "a"})
    assert entry.text == events.redact(text) and secret not in entry.text and len(entry.text) > 700
    assert run.trace[0]["text"] == entry.text[:600] and len(run.trace[0]["text"]) == 600


def test_act_a_lookup_that_failed_is_an_error_entry_and_is_not_handed_on_early(tools):
    def boom(a):
        raise RuntimeError("server down")

    tools.handlers["look"] = boom
    entry, run, _r, pending = _act(tools, "look", {"key": "a"})
    assert entry == prompts.Entry("look", {"key": "a"}, "RuntimeError: server down", False)
    (rec,) = run.tools
    assert rec.ok is False and rec.read_only is True and pending == [] and run.pending == []
    t = run.trace[0]
    assert t["ok"] is False and t["status"] == "failed" and t["failure_kind"] == "other"
    assert t["text"] == "RuntimeError: server down" and set(t) == {"tool", "input", "ok", "text", "status", "failure_kind", "t0", "t1"}


def test_act_a_delivery_is_awaited_in_full_and_confirmed_by_the_receipt(tools):
    entry, run, _r, pending = _act(tools, "sub", {"text": "ANSWER"}, model="sonnet")
    assert entry == prompts.Entry("sub", {"text": "ANSWER"}, "RECEIPT[M-0]", True)
    (rec,) = run.tools
    assert (rec.tool, rec.ok, rec.read_only, rec.model) == ("sub", True, False, "sonnet")
    assert run.pending == [] and pending == []
    t = run.trace[0]
    assert t["ok"] is True and t["status"] == "ok" and t["failure_kind"] is None and t["text"] == "RECEIPT[M-0]"
    assert t["t0"] == rec.t_start and t["t1"] == rec.t_end and rec.t_start <= rec.t_end


def test_act_a_long_receipt_goes_whole_to_the_brain_and_clipped_to_the_trace(tools):
    text = "RECEIPT[M-0] " + "r" * 700
    tools.handlers["sub"] = lambda a: text
    entry, run, *_ = _act(tools, "sub", {"text": "A"})
    assert entry.text == text and entry.ok is True
    assert run.trace[0]["text"] == text[:600] and len(run.trace[0]["text"]) == 600


def test_act_a_delivery_takes_the_end_time_from_the_server_answer(tools):
    tools.give_at = 55.0
    _entry, run, *_ = _act(tools, "sub", {"text": "A"})
    assert run.tools[0].t_end == 55.0 and run.trace[0]["t1"] == 55.0


def test_act_a_delivery_the_receipt_does_not_confirm_is_not_ok(tools):
    tools.handlers["sub"] = lambda a: "RECEIPT[SOMEONE ELSE]"
    entry, run, *_ = _act(tools, "sub", {"text": "A"})
    assert entry.ok is False and entry.text == "RECEIPT[SOMEONE ELSE]" and run.tools[0].ok is False
    assert run.trace[0]["ok"] is False and run.trace[0]["status"] == "failed" and run.trace[0]["failure_kind"] == "other"


def test_act_a_delivery_is_redacted_too(tools):
    secret = "sk-ant-api03-" + "Z9y8X7w6V5" * 6
    tools.handlers["sub"] = lambda a: f"RECEIPT[M-0] {secret}"
    entry, _run, *_ = _act(tools, "sub", {"text": "A"})
    assert entry.text == events.redact(f"RECEIPT[M-0] {secret}") and secret not in entry.text


def test_act_without_raw_text_the_recorded_output_is_used(tools):
    tools.raw = False
    tools.handlers["sub"] = lambda a: "RECEIPT[M-0]"
    entry, run, *_ = _act(tools, "sub", {"text": "A"})
    assert entry.text == "RECEIPT[M-0]" and entry.ok is True
    tools.output = {"receipt": "M-0", "n": 1}
    entry, run, *_ = _act(tools, "sub", {"text": "A"})
    assert entry.text == json.dumps({"receipt": "M-0", "n": 1}) and run.trace[0]["text"] == entry.text


def test_act_a_lookup_that_never_gave_its_text_falls_back_to_the_recorded_output(tools):
    tools.raw = False
    tools.handlers["look"] = lambda a: "VALUE=1"
    entry, run, _r, _pending = _act(tools, "look", {"key": "a"})
    assert entry == prompts.Entry("look", {"key": "a"}, "VALUE=1", True)
    assert run.tools[0].read_only is True and run.pending == [] and "status" in run.trace[0]


# ------------------------------------------------------------------ run_mission


def _texts(brain):
    return [a["prompt"] for a in brain.asked]


def test_a_none_arm_mission_goes_lookups_then_delivery_then_done(tools):
    _r, brain, run = do_mission([one(look("a")), one(look("b")), one(sub("ANSWER")), one(DONE, done=True)])
    assert run.error is None and run.effect_attempted is True and run.effect_ok is True and run.paused is False
    assert len(brain.asked) == 4 and len(run.calls) == 4 and all(c.kept for c in run.calls)
    assert [(t["tool"], t["args"]) for t in tools.calls] == [("look", {"key": "a"}), ("look", {"key": "b"}),
                                                              ("sub", {"text": "ANSWER"})]
    assert [t.tool for t in run.tools] == ["look", "look", "sub"]
    assert [a["model"] for a in brain.asked] == ["sonnet"] * 4
    assert "[result 1] look" in _texts(brain)[1] and "[result 2] look" in _texts(brain)[2]
    assert "[result 3] sub" in _texts(brain)[3] and "RECEIPT[M-0]" in _texts(brain)[3]
    assert run.pending and all(p.done() for p in run.pending) and len(run.pending) == 2  # the two lookups
    assert tools.recorded == [("look", {"key": "a"}), ("look", {"key": "b"}), ("sub", {"text": "ANSWER"})]
    # every call gets the same schema bytes, and only the mission's capabilities are offered
    assert all(a["schema"] == brain.asked[0]["schema"] for a in brain.asked)
    assert brain.asked[0]["schema"] == prompts.schema_for(prompts.Config(), ["look", "sub"])
    assert all(a["system"] == prompts.SYSTEM for a in brain.asked)


def test_a_mission_runs_inside_its_mission_scope(tools):
    do_mission([one(look("a")), one(sub()), one(DONE, done=True)])
    assert tools.scopes == ["M-0", "M-0"] and current_mission() is None


def test_only_the_missions_own_tools_are_offered(tools):
    _r, brain, run = do_mission([one(look("a")), one(DONE, done=True)], tools_allowed=("look",))
    assert '"tool": "look"' in _texts(brain)[0] and '"tool": "sub"' not in _texts(brain)[0]
    assert run.effect_attempted is False and run.error is None


def test_a_technique_arm_stops_at_the_receipt_without_asking_for_done(tools):
    _r, brain, run = do_mission([one(look("a")), one(sub())], prompts.Config(caching=True))
    assert len(brain.asked) == 2 and run.effect_ok is True and run.error is None
    _r, brain, run = do_mission([one(look("a"), notes="n"), one(sub())], prompts.Config(clearing=True))
    assert len(brain.asked) == 2 and run.effect_ok is True


def test_a_technique_arm_goes_on_when_the_receipt_is_not_confirmed(tools):
    tools.handlers["sub"] = lambda a: "RECEIPT[NOBODY]"
    _r, brain, run = do_mission([one(sub()), one(DONE, done=True)], prompts.Config(caching=True))
    assert run.effect_attempted is True and run.effect_ok is False
    assert len(brain.asked) == 2 and run.error is None


def test_a_reply_that_says_done_along_with_its_action_ends_the_mission(tools):
    _r, brain, run = do_mission([one(sub(), done=True)])
    assert len(brain.asked) == 1 and run.effect_ok is True and run.error is None
    _r, brain, run = do_mission([many(look("a"), done=True)], prompts.Config(parallel=True))
    assert len(brain.asked) == 1 and [t.tool for t in run.tools] == ["look"]


def test_done_with_nothing_to_do_ends_the_mission_quietly(tools):
    _r, brain, run = do_mission([one(DONE, done=True)])
    assert len(brain.asked) == 1 and run.error is None and run.tools == [] and run.effect_attempted is False


def test_a_brain_that_names_no_action_is_stopped_on_the_third_empty_reply(tools):
    _r, brain, run = do_mission([one(DONE), one(None), {"done": False}, one(look("a"))])
    assert len(brain.asked) == 3 and run.error == "the brain named no action" and run.tools == []
    assert len(brain.script) == 1


def test_one_or_two_empty_replies_are_forgiven(tools):
    _r, brain, run = do_mission([one(DONE), one(DONE), one(look("a")), one(sub()), one(DONE, done=True)])
    assert run.error is None and run.effect_ok is True and len(brain.asked) == 5
    _r, brain, run = do_mission([one(DONE), one(DONE, done=True)])
    assert run.error is None and len(brain.asked) == 2


def test_a_brain_that_loops_is_stopped_after_24_calls(tools):
    _r, brain, run = do_mission([one(look(f"k{i}")) for i in range(30)])
    assert len(brain.asked) == 24 and len(run.calls) == 24 and run.error is None
    assert len(brain.script) == 6 and len(run.tools) == 24


def test_when_the_brain_cannot_be_asked_the_mission_stops_with_its_error(tools):
    _r, brain, run = do_mission([cp.BrainError("nope"), one(look("a"))])
    assert len(brain.asked) == 1 and run.error == "brain error: nope" and run.tools == [] and run.calls == []


def test_a_plan_limit_pauses_the_mission(tools, sleeps):
    _r, _brain, run = do_mission([cp.PlanLimit("limit")] * 4 + [one(look("a"))])
    assert run.paused is True and run.error == "plan limit: limit" and run.tools == []
    assert sleeps == [30.0, 120.0, 300.0]


def test_a_failure_in_the_loop_is_the_missions_outcome_and_is_logged(tools, caplog):
    caplog.set_level(logging.WARNING, logger="tanishi.speed.runner")
    _r, _brain, run = do_mission([RuntimeError("x" * 300)])
    assert run.error == "RuntimeError: " + "x" * 200
    assert any(rec.levelno == logging.WARNING and "mission M-0 stopped: RuntimeError: " in rec.getMessage()
               for rec in caplog.records)


def test_a_failure_inside_a_tool_step_does_not_escape(tools):
    def bad(a):
        raise KeyError("k")

    tools.handlers["look"] = bad
    _r, brain, run = do_mission([one(look("a")), one(DONE, done=True)])
    assert run.error is None and run.tools[0].ok is False
    assert "ERROR: KeyError: 'k'" in _texts(brain)[1]


def test_the_loop_waits_for_the_records_of_lookups_handed_on_early(tools):
    tools.record_steps = 12  # much longer than the loop needs to end: it must wait for them
    _r, _brain, run = do_mission([many(look("a"), look("b"), done=True)], prompts.Config(parallel=True))
    assert len(run.pending) == 2 and all(p.done() and not p.cancelled() for p in run.pending)
    assert len(tools.recorded) == 2


def test_a_record_that_fails_in_the_background_does_not_fail_the_mission(monkeypatch):
    async def call(registry, tool, args, *, mission_id, brain, model, personal):
        workload.RAW_TEXT.get()("text", time.perf_counter())
        await asyncio.sleep(0)
        raise RuntimeError("the database write failed")

    monkeypatch.setattr(capabilities, "call", call)
    _r, _brain, run = do_mission([many(look("a"), done=True)], prompts.Config(parallel=True))
    assert run.error is None and len(run.pending) == 1 and run.tools[0].ok is True


def test_lookups_of_one_reply_run_together_only_with_parallel(tools):
    _r, _brain, run = do_mission([many(look("a"), look("b"), look("c"), done=True)], prompts.Config(parallel=True))
    assert tools.max_active == 3 and len(run.tools) == 3
    tools.max_active = 0
    _r, _brain, run = do_mission([many(look("a"), look("b"), look("c"), done=True)], prompts.Config())
    # without `parallel` the reply form is the same here, but the lookups go one at a time
    assert tools.max_active == 1 and [t.input["key"] for t in run.tools] == ["a", "b", "c"]


def test_the_same_lookup_in_one_reply_runs_once(tools):
    _r, _brain, _run = do_mission([many(look("a", z=1), look("b"), {"tool": "look", "input": {"z": 1, "key": "a"}},
                                     look("a", z=1), done=True)], prompts.Config(parallel=True))
    assert [t["args"] for t in tools.calls] == [{"key": "a", "z": 1}, {"key": "b"}]


def test_an_effect_is_never_run_in_the_same_reply_as_a_lookup(tools):
    cfg = prompts.Config(parallel=True)
    _r, brain, run = do_mission([many(look("a"), sub("EARLY")), many(sub("LATE")), many(done=True)], cfg)
    assert [(t["tool"], t["args"]) for t in tools.calls] == [("look", {"key": "a"}), ("sub", {"text": "LATE"})]
    assert run.effect_attempted is True and run.error is None and len(brain.asked) == 2
    assert "EARLY" not in " ".join(_texts(brain)[1:])


def test_only_one_effect_is_ever_run(tools):
    _r, brain, run = do_mission([one(sub("FIRST")), one(sub("SECOND")), one(DONE, done=True)])
    assert [t["args"] for t in tools.calls] == [{"text": "FIRST"}]
    assert len(brain.asked) == 3 and run.effect_ok is True
    _r, brain, run = do_mission([many(sub("A"), sub("B"), done=False), many(done=True)], prompts.Config(parallel=True))
    assert [t["args"] for t in tools.calls[1:]] == [{"text": "A"}]


def test_lookups_after_a_delivery_still_run_and_are_not_a_second_delivery(tools):
    _r, brain, run = do_mission([one(sub()), one(look("late")), one(DONE, done=True)])
    assert [t.tool for t in run.tools] == ["sub", "look"] and len(brain.asked) == 3


def test_notes_clear_what_they_cover_only_with_clearing_on(tools):
    script = [one(look("a"), notes="A=1"), one(look("b"), notes="A=1 B=2"), one(sub(), done=True)]
    _r, brain, _run = do_mission(list(script), prompts.Config(clearing=True))
    p = _texts(brain)
    assert "Your notes" not in p[0]
    assert "A=1\n\n" in p[1] and "[result 1] look" in p[1]
    assert "A=1 B=2" in p[2] and "[result 2] look {\"key\": \"b\"}" in p[2] and "[result 1]" not in p[2]
    assert "Your notes" in p[2] and "look {\"key\": \"a\"}" not in p[2]
    _r, brain, _run = do_mission(list(script), prompts.Config())
    p = _texts(brain)
    assert all("Your notes" not in x and "A=1" not in x for x in p)
    assert "[result 1] look" in p[2] and "[result 2] look" in p[2]


def test_blank_notes_change_nothing(tools):
    script = [one(look("a"), notes="A=1"), one(look("b"), notes="   "), one(look("c"), notes=""), one(DONE, done=True)]
    _r, brain, _run = do_mission(script, prompts.Config(clearing=True))
    last = _texts(brain)[3]
    assert "A=1" in last and "[result 1] look {\"key\": \"a\"}" in last and "[result 3] look" in last


def test_routing_sends_lookups_cheap_and_the_delivery_strong(tools):
    script = [one(look("a")), one(sub("X")), one(sub("X")), one(DONE, done=True)]
    _r, brain, run = do_mission(script, prompts.Config(routing=True))
    assert [a["model"] for a in brain.asked] == ["haiku", "haiku", "sonnet"]
    assert [c.kept for c in run.calls] == [True, False, True]
    assert [(t.tool, t.model) for t in run.tools] == [("look", "haiku"), ("sub", "sonnet")]
    assert [c["model"] for c in tools.calls] == ["haiku", "sonnet"]
    assert [t["args"] for t in tools.calls if t["tool"] == "sub"] == [{"text": "X"}]  # the cheap delivery was not run
    assert run.effect_ok is True and len(brain.script) == 1


# ------------------------------------------------------------------ run_all


def _fake_missions(r, order, live=None, gap=5):
    async def run_mission(m):
        order.append(("start", m.id))
        if live is not None:
            live["n"] += 1
            live["max"] = max(live["max"], live["n"])
        for _ in range(gap):
            await asyncio.sleep(0)
        if live is not None:
            live["n"] -= 1
        order.append(("end", m.id))
        return MissionRun(m)

    r.run_mission = run_mission


def test_run_all_orders_the_missions_by_the_seed_and_returns_them_in_that_order():
    r = runner_for(ScriptBrain(), n=10)
    originals = list(r.workload.missions)
    order: list = []
    _fake_missions(r, order)
    runs = go(r.run_all(1, 3))
    want = list(originals)
    random.Random(3).shuffle(want)
    assert [x.mission.id for x in runs] == [m.id for m in want]
    assert [m for k, m in order if k == "start"] == [m.id for m in want]
    assert r.workload.missions == originals  # the workload's own list is left alone
    other = list(originals)
    random.Random(4).shuffle(other)
    assert [m.id for m in other] != [m.id for m in want]
    runs2 = go(r.run_all(1, 4))
    assert [x.mission.id for x in runs2] == [m.id for m in other]


@pytest.mark.parametrize("concurrency,expect", [(1, 1), (2, 2), (3, 3), (0, 1), (-4, 1)])
def test_run_all_keeps_at_most_that_many_missions_in_flight(concurrency, expect):
    r = runner_for(ScriptBrain(), n=6)
    live = {"n": 0, "max": 0}
    _fake_missions(r, [], live)
    assert len(go(r.run_all(concurrency, 0))) == 6
    assert live["max"] == expect


def test_run_all_calls_on_done_for_each_mission_before_the_next_one_starts():
    log: list = []
    r = runner_for(ScriptBrain(), n=4, on_done=lambda run: log.append(("done", run.mission.id)))
    order: list = []
    _fake_missions(r, log)
    runs = go(r.run_all(1, 0))
    assert [x for x in log if x[0] == "done"] == [("done", x.mission.id) for x in runs]
    ids = [x.mission.id for x in runs]
    assert log == [e for i in ids for e in (("start", i), ("end", i), ("done", i))]
    assert order == []


def test_run_all_on_done_runs_off_the_event_loop_thread():
    import threading
    main = threading.get_ident()
    threads: list = []
    r = runner_for(ScriptBrain(), n=2, on_done=lambda run: threads.append(threading.get_ident()))
    _fake_missions(r, [])
    go(r.run_all(1, 0))
    assert len(threads) == 2 and all(t != main for t in threads)


def test_run_all_without_on_done_just_returns_the_runs():
    r = runner_for(ScriptBrain(), n=3)
    _fake_missions(r, [])
    assert len(go(r.run_all(2, 0))) == 3
    assert go(runner_for(ScriptBrain(), n=0).run_all(1, 0)) == []


# ------------------------------------------------------------------ the real call through a fake HTTP post


def test_a_whole_mission_through_the_real_capability_call(monkeypatch):
    posted: list = []

    def post(url, args):
        posted.append((url, args))
        return f"RECEIPT[{args['text'][:20]}]" if url.endswith("sub") else "VALUE=3 NEXT=b"

    monkeypatch.setattr(workload, "_post", post)
    wl = make_workload()
    meter.ensure_missions(wl.missions, label="test")
    brain = ScriptBrain(one(look("a")), one(sub("M-0 answer")), one(DONE, done=True))
    r = Runner(wl, prompts.Config(), brain=brain)
    run = go(r.run_mission(wl.missions[0]))
    assert run.error is None and run.effect_ok is True and [t.tool for t in run.tools] == ["look", "sub"]
    assert posted == [("http://h/look", {"key": "a"}), ("http://h/sub", {"text": "M-0 answer"})]
    assert "VALUE=3 NEXT=b" in _texts(brain)[1]
    assert all(p.done() for p in run.pending)
