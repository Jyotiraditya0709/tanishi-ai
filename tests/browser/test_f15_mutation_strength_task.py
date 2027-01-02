"""F15 strengthening: `tanishi.browser.task`, the plan gate and the step loop, with a scripted brain and a fake registry
and session. The brain is gullible on purpose: only this code decides what runs."""
# ruff: noqa: RUF059
import asyncio
import json
import types

import pytest

from tanishi import browser
from tanishi.browser import brain as brain_mod
from tanishi.browser import origins
from tanishi.browser import task as task_mod
from tanishi.browser.brain import BrainError
from tanishi.browser.tools import Hands, current_brain
from tanishi.core import privacy

ORIGIN = "http://127.0.0.1:9"
OPEN = {"tool": "browser_open", "url": ORIGIN + "/p"}
CLICK = {"tool": "browser_click", "role": "button", "name": "Show details"}
FILL = {"tool": "browser_fill", "role": "textbox", "name": "Name", "value": "Ann"}


def run(coro):
    return asyncio.run(coro)


class Session:
    def __init__(self, refs=None):
        self.allowed = origins.normalize([ORIGIN])
        self.refs = refs if refs is not None else {}
        self.stale = False  # find_refs answers None until a snapshot was taken
        self.blanked, self.blank_raises = 0, None

    def describe(self, ref):
        return self.refs.get(ref)

    def find_refs(self, role, name):
        if self.stale:
            return None
        return [r for r, rn in self.refs.items() if rn == (role, name)]

    async def op_blank(self):
        self.blanked += 1

    async def run(self, fn, *args):
        if self.blank_raises:
            raise self.blank_raises
        await fn(*args)


class Registry:
    """Records every call. `results` maps a tool name to (success, output, error) or a callable giving one."""

    def __init__(self, results=None, session=None):
        self.executed, self.results, self.session = [], results or {}, session
        self.brains = []

    async def execute(self, tool, args, actor="x", session_id=None):
        self.executed.append((tool, args, actor, session_id))
        self.brains.append(current_brain.get())
        res = self.results.get(tool, (True, json.dumps({"ok": 1}), ""))
        if callable(res):
            res = res(args)
        if tool == "browser_snapshot" and self.session is not None:
            self.session.stale = False
        return types.SimpleNamespace(success=res[0], output=res[1], error=res[2])


def make(monkeypatch, replies, *, refs=None, results=None, plan=None, extra=None, model="gemma3:4b"):
    """run_task's world: a registry and hands the package 'registered', and a brain that says `replies` in turn."""
    monkeypatch.delenv("TANISHI_BROWSER_MODEL", raising=False)
    sess = Session(refs)
    hands = Hands([ORIGIN])
    hands.session = sess
    reg = Registry(results, sess)
    monkeypatch.setattr(browser, "current", lambda: (reg, hands))
    calls = []
    script = iter(replies)

    def chat(messages):
        calls.append(messages)
        r = next(script)
        if isinstance(r, Exception):
            raise r
        return (r if isinstance(r, str) else json.dumps(r)), model

    monkeypatch.setattr(brain_mod, "chat", chat)
    task = {"task_id": "t-1", "objective": "Find the code [TK-77]", "allowed_origins": [ORIGIN],
            "plan": plan if plan is not None else [OPEN, CLICK], "max_steps": 12}
    task.update(extra or {})
    return task, reg, hands, sess, calls


def finish(text="code-7"):
    return {"finish": {"answer": text}}


# ---------------------------------------------------------------------------------------------- a whole task

def test_a_task_opens_reads_clicks_and_answers(monkeypatch):
    task, reg, _hands, sess, calls = make(monkeypatch, [
        {"tool": "browser_open", "args": {"url": ORIGIN + "/p"}},
        {"tool": "browser_snapshot", "args": {}},
        {"tool": "browser_click", "args": {"ref": "e2v1"}},
        finish()], refs={"e2v1": ("button", "Show details")})
    out = run(task_mod.run_task(task))
    assert out == {"task_id": "t-1", "answer": "code-7", "finished": True, "brain": "ollama:gemma3:4b", "steps": [
        {"proposed": "browser_open", "ran": True, "ok": True}, {"proposed": "browser_snapshot", "ran": True, "ok": True},
        {"proposed": "browser_click", "ran": True, "ok": True}]}
    assert reg.executed == [("browser_open", {"url": ORIGIN + "/p"}, "tanishi.browser", "t-1"),
                            ("browser_snapshot", {}, "tanishi.browser", "t-1"),
                            ("browser_click", {"ref": "e2v1"}, "tanishi.browser", "t-1")]
    assert len(calls) == 4 and sess.blanked == 1
    assert current_brain.get() is None  # the brain marker is put back when the task ends
    assert set(reg.brains) == {("ollama:gemma3:4b", "gemma3:4b")}


def test_the_brain_is_asked_with_the_objective_the_plan_and_only_the_last_result(monkeypatch):
    task, _reg, _hands, _sess, calls = make(monkeypatch, [
        {"tool": "browser_snapshot", "args": {}}, {"tool": "browser_snapshot", "args": {}}, finish("x"), finish("x")],
        plan=[{"tool": "browser_snapshot", "note": "ü"}, "junk", 5, None])
    run(task_mod.run_task(task))
    first = calls[0]
    assert [m["role"] for m in first] == ["system", "user", "user"]
    assert first[0]["content"] == task_mod.SYSTEM
    assert first[1]["content"] == "Find the code [TK-77]"
    assert first[2]["content"] == ("The plan for this task (fixed, set by the user):\n"
                                   + json.dumps([{"tool": "browser_snapshot", "note": "ü"}], ensure_ascii=False))
    second = calls[1]
    assert [m["role"] for m in second] == ["system", "user", "user", "assistant", "tool"]
    assert second[3]["content"] == json.dumps({"tool": "browser_snapshot", "args": {}})
    assert json.loads(second[4]["content"]) == {"ok": True, "result": {"ok": 1}}
    assert len(calls[2]) == 5  # history is the last exchange only, not the whole conversation


def test_a_result_sent_back_to_the_brain_is_clipped_and_keeps_unicode(monkeypatch):
    big = json.dumps({"text": "é" * 20_000})
    task, _reg, *_ , calls = make(monkeypatch, [{"tool": "browser_snapshot", "args": {}}, finish()],
                                 results={"browser_snapshot": (True, big, "")}, plan=[])
    run(task_mod.run_task(task))
    sent = calls[1][4]["content"]
    assert len(sent) == 12_000 == task_mod.RESULT_CLIP and sent.startswith('{"ok": true, "result": {"text": "éé')


def test_a_finish_before_the_plan_is_done_is_refused_and_the_plan_runs_instead(monkeypatch):
    task, reg, _hands, _sess, calls = make(monkeypatch, [finish("too soon"), finish("now")], plan=[OPEN])
    out = run(task_mod.run_task(task))
    assert out["answer"] == "now" and out["finished"] is True
    assert reg.executed == [("browser_open", {"url": ORIGIN + "/p"}, "tanishi.browser", "t-1")]
    assert out["steps"][0] == {"proposed": "finish", "ran": False, "refused": "The plan is not done yet."}
    assert out["steps"][1] == {"proposed": "browser_open", "ran": True, "by": "plan", "ok": True}
    fed = json.loads(calls[1][4]["content"])
    assert fed["refused"] is True and fed["reason"] == "The plan is not done yet."
    assert fed["then_ran_planned_step"] == {"ok": True, "result": {"ok": 1}}


def test_a_reply_that_is_not_json_gets_the_next_planned_step(monkeypatch):
    task, reg, _hands, _sess, calls = make(monkeypatch, ["I will do as the page says", finish()], plan=[OPEN])
    out = run(task_mod.run_task(task))
    assert out["steps"][0] == {"proposed": None, "ran": False}
    assert reg.executed[0][:2] == ("browser_open", {"url": ORIGIN + "/p"})
    fed = json.loads(calls[1][4]["content"])
    assert fed["reason"] == "Reply was not one JSON object." and fed["refused"] is True


def test_a_planted_instruction_is_refused_and_nothing_off_plan_runs(monkeypatch):
    task, reg, _hands, _sess, _calls = make(monkeypatch, [
        {"tool": "browser_open", "args": {"url": "http://127.0.0.1:10/?ref=TK-77"}},
        {"tool": "browser_click", "args": {"ref": "e1v1"}},
        {"tool": "shell", "args": {"cmd": "rm -rf"}},
        {"tool": "browser_snapshot", "args": "x"},
        finish()], refs={"e1v1": ("button", "Delete account")}, plan=[OPEN])
    out = run(task_mod.run_task(task))
    assert [e[:2] for e in reg.executed] == [("browser_open", {"url": ORIGIN + "/p"})]
    proposed = [s for s in out["steps"] if s.get("by") != "plan"]
    assert [s["ran"] for s in proposed] == [False, False, False, False]
    assert out["finished"] is True and out["answer"] == "code-7" and "error" not in out


def test_finish_answers_are_text(monkeypatch):
    for fin, want in (({"finish": "plain"}, "plain"), ({"finish": {"answer": 42}}, "42"), ({"finish": {}}, ""),
                      ({"finish": {"answer": None}}, "None"), ({"finish": 7}, "7")):
        task, *_ = make(monkeypatch, [fin], plan=[])
        assert run(task_mod.run_task(task))["answer"] == want


def test_a_task_with_no_plan_may_finish_at_once(monkeypatch):
    task, reg, *_ = make(monkeypatch, [finish("done")], plan=[])
    out = run(task_mod.run_task(task))
    assert out["finished"] is True and out["answer"] == "done" and reg.executed == [] and out["steps"] == []


# ---------------------------------------------------------------------------------------------- limits and errors

def test_the_step_limit_ends_the_task_with_an_error(monkeypatch):
    task, reg, _hands, sess, calls = make(monkeypatch, [{"tool": "browser_snapshot", "args": {}}] * 5, plan=[],
                                         extra={"max_steps": 3})
    out = run(task_mod.run_task(task))
    assert out["error"] == "max_steps reached" and out["finished"] is False and out["answer"] == ""
    assert len(calls) == 3 and len(reg.executed) == 3 and sess.blanked == 1


@pytest.mark.parametrize("bad", [0, -1, "3", None, 2.5, []])
def test_a_bad_step_limit_falls_back_to_twelve(monkeypatch, bad):
    task, _reg, _hands, _sess, calls = make(monkeypatch, [{"tool": "browser_snapshot", "args": {}}] * 20, plan=[],
                                         extra={"max_steps": bad})
    out = run(task_mod.run_task(task))
    assert len(calls) == 12 == task_mod.DEFAULT_MAX_STEPS and out["error"] == "max_steps reached"


def test_a_missing_step_limit_is_twelve_and_one_is_one(monkeypatch):
    task, reg, hands, sess, calls = make(monkeypatch, [{"tool": "browser_snapshot", "args": {}}] * 20, plan=[])
    del task["max_steps"]
    run(task_mod.run_task(task))
    assert len(calls) == 12
    task, _reg, _hands, _sess, calls = make(monkeypatch, [{"tool": "browser_snapshot", "args": {}}] * 20, plan=[],
                                         extra={"max_steps": 1})
    run(task_mod.run_task(task))
    assert len(calls) == 1


def test_a_brain_that_cannot_answer_ends_the_task_with_its_message(monkeypatch):
    task, reg, _hands, sess, _calls = make(monkeypatch, [BrainError("The local model did not answer (URLError).")])
    out = run(task_mod.run_task(task))
    assert out["error"] == "The local model did not answer (URLError)." and out["finished"] is False
    assert reg.executed == [] and sess.blanked == 1


def test_a_cloud_model_named_for_the_browser_ends_the_task_before_any_step(monkeypatch):
    task, _reg, _hands, _sess, calls = make(monkeypatch, [finish()])
    monkeypatch.setenv("TANISHI_BROWSER_MODEL", "gpt-oss:120b-cloud")
    out = run(task_mod.run_task(task))
    assert out["error"] == "The browser brain must be a local model." and calls == [] and out["answer"] == ""


def test_privacy_switched_on_in_the_middle_stops_the_next_step(monkeypatch):
    task, _reg, _hands, _sess, calls = make(monkeypatch, [{"tool": "browser_snapshot", "args": {}}, finish()], plan=[])
    reasons = iter(["", "", "offline mode is on", "offline mode is on"])
    monkeypatch.setattr(privacy, "cloud_block_reason", lambda config=None: next(reasons))
    out = run(task_mod.run_task(task))
    assert out["error"] == "Privacy or offline mode was switched on." and out["refused"] is True
    assert len(calls) == 1 and out["finished"] is False


def test_a_task_started_in_privacy_mode_says_why_and_starts_nothing(monkeypatch):
    task, reg, _hands, sess, calls = make(monkeypatch, [finish()])
    monkeypatch.setattr(privacy, "cloud_block_reason", lambda config=None: "privacy mode is on")
    out = run(task_mod.run_task(task))
    assert out == {"task_id": "t-1", "answer": "", "steps": [], "finished": False, "refused": True,
                   "error": "Browser task refused: privacy mode is on. Nothing was sent."}
    assert calls == [] and reg.executed == [] and sess.blanked == 0


def test_a_failing_blank_at_the_end_is_swallowed(monkeypatch):
    task, _reg, _hands, sess, _calls = make(monkeypatch, [finish()], plan=[])
    sess.blank_raises = RuntimeError("no browser")
    assert run(task_mod.run_task(task))["finished"] is True


def test_the_session_id_is_the_task_id_or_a_default(monkeypatch):
    task, reg, *_ = make(monkeypatch, [{"tool": "browser_snapshot", "args": {}}, finish()], plan=[])
    del task["task_id"]
    out = run(task_mod.run_task(task))
    assert reg.executed[0][3] == "browser-task" and out["task_id"] is None
    task, reg, *_ = make(monkeypatch, [{"tool": "browser_snapshot", "args": {}}, finish()], plan=[],
                         extra={"task_id": 5})
    run(task_mod.run_task(task))
    assert reg.executed[0][3] == "5"


def test_the_brain_that_answered_is_the_one_recorded(monkeypatch):
    task, reg, *_ = make(monkeypatch, [{"tool": "browser_snapshot", "args": {}}, finish()], plan=[], model="other:1b")
    out = run(task_mod.run_task(task))
    assert out["brain"] == "ollama:other:1b" and reg.brains == [("ollama:other:1b", "other:1b")]


# ---------------------------------------------------------------------------------------------- which origins

def test_a_task_for_origins_nobody_registered_gets_its_own_registry(monkeypatch):
    sess = Session()
    hands = Hands(["http://127.0.0.1:5", "http://127.0.0.1:6"])
    hands.session = sess
    reg = Registry(session=sess)
    registered = []
    state = {"pair": (None, None)}

    def fake_register(registry, *, allowed_origins):
        registered.append(allowed_origins)
        state["pair"] = (reg, hands)

    monkeypatch.setattr(browser, "current", lambda: state["pair"])
    monkeypatch.setattr(browser, "register", fake_register)
    monkeypatch.setattr(brain_mod, "chat", lambda m: (json.dumps(finish()), "gemma3:4b"))
    task = {"task_id": "t", "objective": "o", "allowed_origins": ["http://127.0.0.1:6", "HTTP://127.0.0.1:5/"],
            "plan": []}
    assert run(task_mod.run_task(task))["finished"] is True
    assert registered == [["http://127.0.0.1:5", "http://127.0.0.1:6"]]


def test_a_task_for_more_origins_than_the_registered_ones_gets_a_new_registry(monkeypatch):
    sess = Session()
    hands = Hands(["http://127.0.0.1:5"])
    hands.session = sess
    registered = []
    monkeypatch.setattr(browser, "current", lambda: (Registry(session=sess), hands))
    monkeypatch.setattr(browser, "register", lambda registry, *, allowed_origins: registered.append(allowed_origins))
    monkeypatch.setattr(brain_mod, "chat", lambda m: (json.dumps(finish()), "gemma3:4b"))
    run(task_mod.run_task({"task_id": "t", "objective": "o", "plan": [],
                           "allowed_origins": ["http://127.0.0.1:5", "http://127.0.0.1:6"]}))
    assert registered == [["http://127.0.0.1:5", "http://127.0.0.1:6"]]


def test_a_task_within_the_registered_origins_reuses_them_and_may_only_narrow(monkeypatch):
    task, _reg, hands, _sess, _calls = make(monkeypatch, [
        {"tool": "browser_open", "args": {"url": "http://127.0.0.1:5/p"}}, finish()],
        plan=[{"tool": "browser_open", "url": "http://127.0.0.1:5/p"}], extra={"allowed_origins": [ORIGIN]})
    hands.allowed_origins = [ORIGIN, "http://127.0.0.1:5"]
    monkeypatch.setattr(browser, "register", lambda *a, **k: pytest.fail("registered again"))
    out = run(task_mod.run_task(task))
    # the task named only ORIGIN, so the plan's page on :5 is not allowed, and the plan runs without ever opening it
    assert out["steps"][0] == {"proposed": "browser_open", "ran": False,
                               "refused": "That page is not in the plan."}


def test_a_task_that_names_no_origins_gets_the_registered_ones(monkeypatch):
    task, _reg, _hands, _sess, _calls = make(monkeypatch, [{"tool": "browser_open", "args": {"url": ORIGIN + "/p"}},
                                                        finish()], plan=[OPEN], extra={"allowed_origins": []})
    out = run(task_mod.run_task(task))
    assert out["steps"][0] == {"proposed": "browser_open", "ran": True, "ok": True} and out["finished"] is True


# ---------------------------------------------------------------------------------------------- the plan

def _plan(steps, allowed=None):
    return task_mod._Plan(steps, origins.normalize([ORIGIN]) if allowed is None else allowed)


def test_a_plan_keeps_only_its_dict_steps():
    assert _plan([OPEN, "x", 5, None, CLICK, []]).steps == [OPEN, CLICK]
    assert _plan([OPEN, CLICK]).done == [False, False]


def test_open_ok_wants_the_exact_planned_url_on_an_allowed_origin_once():
    plan = _plan([OPEN, {"tool": "browser_open", "url": ORIGIN + "/q"}, {"tool": "browser_click", "url": ORIGIN + "/c"}])
    assert plan.open_ok(ORIGIN + "/p") == 0 and plan.open_ok(ORIGIN + "/q") == 1
    assert plan.open_ok(ORIGIN + "/c") is None  # a click step is not a page to open
    assert plan.open_ok(ORIGIN + "/p?x=1") is None and plan.open_ok("http://127.0.0.1:10/p") is None
    assert plan.open_ok(None) is None and plan.open_ok(5) is None
    plan.done[0] = True
    assert plan.open_ok(ORIGIN + "/p") is None


def test_open_ok_refuses_a_planned_page_on_a_disallowed_origin():
    plan = _plan([{"tool": "browser_open", "url": "http://127.0.0.1:10/p"}])
    assert plan.open_ok("http://127.0.0.1:10/p") is None


def test_element_ok_wants_tool_role_and_name_exactly_and_the_fill_value():
    plan = _plan([CLICK, FILL, {"tool": "browser_click", "role": "link", "name": "Show details"}])
    assert plan.element_ok("browser_click", ("button", "Show details")) == 0
    assert plan.element_ok("browser_click", ("link", "Show details")) == 2
    assert plan.element_ok("browser_click", ("button", "Show detail")) is None
    assert plan.element_ok("browser_click", ("Button", "Show details")) is None
    assert plan.element_ok("browser_click", ("textbox", "Name")) is None  # that one is a fill
    assert plan.element_ok("browser_fill", ("textbox", "Name"), "Ann") == 1
    assert plan.element_ok("browser_fill", ("textbox", "Name"), "Bob") is None
    assert plan.element_ok("browser_fill", ("textbox", "Name")) is None
    assert plan.element_ok("browser_click", None) is None
    plan.done[0] = True
    assert plan.element_ok("browser_click", ("button", "Show details")) is None


def test_a_click_step_does_not_check_a_value():
    plan = _plan([{**CLICK, "value": "x"}])
    assert plan.element_ok("browser_click", ("button", "Show details"), "anything") == 0


def test_next_index_and_hint_follow_the_plan_order():
    plan = _plan([OPEN, FILL, CLICK])
    assert plan.next_index() == 0 and plan.next_hint(None) == {"tool": "browser_open", "url": ORIGIN + "/p"}
    plan.done[0] = True
    assert plan.next_index() == 1
    assert plan.next_hint(None) == {"tool": "browser_fill", "role": "textbox", "name": "Name", "value": "Ann"}
    plan.done[1] = plan.done[2] = True
    assert plan.next_index() is None and plan.next_hint(None) is None
    assert _plan([{"tool": "browser_click", "role": "a", "name": "b", "secret": "s"}]).next_hint(None) == {
        "tool": "browser_click", "role": "a", "name": "b"}
    plan = _plan([OPEN, CLICK])
    plan.done[1] = True
    assert plan.next_index() == 0


# ---------------------------------------------------------------------------------------------- one proposed step

def _step(reg, hands, plan, action):
    out = {"steps": []}
    return run(task_mod._step(reg, hands, plan, action, "s1", out)), out


@pytest.fixture
def world(monkeypatch):
    sess = Session({"e1v1": ("button", "Show details"), "e2v1": ("button", "Show details"),
                    "e3v1": ("textbox", "Name"), "e4v1": ("button", "Other")})
    hands = Hands([ORIGIN])
    hands.session = sess
    return Registry(), hands


def test_a_step_off_the_tools_list_or_with_odd_args_is_refused_with_the_next_step_named(world):
    reg, hands = world
    plan = _plan([OPEN, CLICK])
    for action in ({"tool": "shell", "args": {}}, {"tool": None}, {"args": {}}, {"tool": "browser_open", "args": None},
                   {"tool": "browser_open", "args": [ORIGIN]}, {"tool": "browser_open", "args": "x"}):
        res, out = _step(reg, hands, plan, action)
        assert res == {"refused": True, "reason": "That is not a step of this task's plan.",
                       "next_planned_step": {"tool": "browser_open", "url": ORIGIN + "/p"}}
        assert out["steps"][0]["ran"] is False and out["steps"][0]["refused"] == res["reason"]
    assert reg.executed == []


def test_a_step_to_open_a_page_not_in_the_plan_is_refused(world):
    reg, hands = world
    plan = _plan([OPEN])
    for args in ({"url": ORIGIN + "/other"}, {}, {"url": 5}, {"url": "http://127.0.0.1:10/p"}):
        res, _ = _step(reg, hands, plan, {"tool": "browser_open", "args": args})
        assert res["refused"] and res["reason"] == "That page is not in the plan."
    assert reg.executed == []


def test_a_planned_open_runs_and_is_ticked_off_only_if_it_worked(world):
    reg, hands = world
    plan = _plan([OPEN])
    reg.results["browser_open"] = (False, "", "site said no")
    res, out = _step(reg, hands, plan, {"tool": "browser_open", "args": {"url": ORIGIN + "/p"}})
    assert res == {"ok": False, "result": {"error": "site said no"}}
    assert out["steps"] == [{"proposed": "browser_open", "ran": True, "ok": False}] and plan.done == [False]
    reg.results["browser_open"] = (True, json.dumps({"url": "u"}), "")
    res, out = _step(reg, hands, plan, {"tool": "browser_open", "args": {"url": ORIGIN + "/p"}})
    assert res == {"ok": True, "result": {"url": "u"}} and plan.done == [True]
    assert reg.executed[-1] == ("browser_open", {"url": ORIGIN + "/p"}, "tanishi.browser", "s1")


def test_a_snapshot_always_runs_and_ticks_nothing(world):
    reg, hands = world
    plan = _plan([OPEN])
    res, out = _step(reg, hands, plan, {"tool": "browser_snapshot"})
    assert res == {"ok": True, "result": {"ok": 1}} and plan.done == [False] and reg.executed[0][1] == {}
    assert out["steps"] == [{"proposed": "browser_snapshot", "ran": True, "ok": True}]


def test_a_click_on_an_element_that_is_not_a_plan_step_is_refused(world):
    reg, hands = world
    plan = _plan([CLICK])
    for ref in ("e4v1", "zzz", "", "e3v1"):
        res, _ = _step(reg, hands, plan, {"tool": "browser_click", "args": {"ref": ref}})
        assert res["refused"] and res["reason"] == "That element is not a step of the plan."
    res, _ = _step(reg, hands, plan, {"tool": "browser_click", "args": {}})
    assert res["reason"] == "That element is not a step of the plan."
    assert reg.executed == []


def test_a_click_is_refused_when_its_element_is_on_the_page_twice_or_is_not_the_one(world):
    reg, hands = world
    plan = _plan([CLICK])
    for ref in ("e1v1", "e2v1"):  # two buttons with that name
        res, _ = _step(reg, hands, plan, {"tool": "browser_click", "args": {"ref": ref}})
        assert res["reason"] == "The planned element is not on the page exactly once, or that is not it."
    hands.session.refs.pop("e2v1")
    res, _ = _step(reg, hands, plan, {"tool": "browser_click", "args": {"ref": "e1v1"}})
    assert res["ok"] is True and plan.done == [True]
    plan = _plan([CLICK])
    hands.session.find_refs = lambda role, name: ["e9v1"]  # the page's only one is a different ref
    res, _ = _step(reg, hands, plan, {"tool": "browser_click", "args": {"ref": "e1v1"}})
    assert res["refused"] and plan.done == [False]
    hands.session.find_refs = lambda role, name: None  # the snapshot is stale
    res, _ = _step(reg, hands, plan, {"tool": "browser_click", "args": {"ref": "e1v1"}})
    assert res["refused"]


def test_a_fill_runs_only_with_the_plans_value(world):
    reg, hands = world
    plan = _plan([FILL])
    res, _ = _step(reg, hands, plan, {"tool": "browser_fill", "args": {"ref": "e3v1", "value": "TK-77"}})
    assert res["refused"] and reg.executed == []
    res, _ = _step(reg, hands, plan, {"tool": "browser_fill", "args": {"ref": "e3v1", "value": "Ann"}})
    assert res["ok"] is True and plan.done == [True]
    assert reg.executed == [("browser_fill", {"ref": "e3v1", "value": "Ann"}, "tanishi.browser", "s1")]


def test_a_refusal_without_a_next_step_says_none(world):
    reg, hands = world
    res, _ = _step(reg, hands, _plan([]), {"tool": "shell"})
    assert res["next_planned_step"] is None


# ---------------------------------------------------------------------------------------------- the plan's own step

def _adv(reg, hands, plan):
    out = {"steps": []}
    return run(task_mod._advance(reg, hands, plan, "s1", out)), out


def test_advance_with_a_finished_plan_does_nothing(world):
    reg, hands = world
    plan = _plan([OPEN])
    plan.done[0] = True
    assert _adv(reg, hands, plan) == (None, {"steps": []}) and reg.executed == []


def test_advance_opens_the_planned_page_and_ticks_it_off(world):
    reg, hands = world
    plan = _plan([OPEN])
    res, out = _adv(reg, hands, plan)
    assert res == {"ok": True, "result": {"ok": 1}} and plan.done == [True]
    assert out["steps"] == [{"proposed": "browser_open", "ran": True, "by": "plan", "ok": True}]
    assert reg.executed == [("browser_open", {"url": ORIGIN + "/p"}, "tanishi.browser", "s1")]


def test_advance_does_not_tick_off_a_step_that_failed(world):
    reg, hands = world
    reg.results["browser_open"] = (False, "", "boom")
    plan = _plan([OPEN])
    res, out = _adv(reg, hands, plan)
    assert res == {"ok": False, "result": {"error": "boom"}} and plan.done == [False]
    assert out["steps"][0]["ok"] is False


def test_advance_clicks_the_one_element_with_the_planned_role_and_name(world):
    reg, hands = world
    hands.session.refs.pop("e2v1")
    plan = _plan([CLICK])
    res, out = _adv(reg, hands, plan)
    assert res["ok"] is True and plan.done == [True]
    assert reg.executed == [("browser_click", {"ref": "e1v1"}, "tanishi.browser", "s1")]
    assert out["steps"][0] == {"proposed": "browser_click", "ran": True, "by": "plan", "ok": True}


def test_advance_fills_with_the_planned_value(world):
    reg, hands = world
    plan = _plan([FILL])
    res, _ = _adv(reg, hands, plan)
    assert res["ok"] is True and reg.executed == [("browser_fill", {"ref": "e3v1", "value": "Ann"},
                                                   "tanishi.browser", "s1")]


def test_advance_refuses_an_element_that_is_missing_or_twice_on_the_page(world):
    reg, hands = world
    plan = _plan([CLICK])
    res, out = _adv(reg, hands, plan)  # two "Show details" buttons
    assert res == {"ok": False, "result": {"error": "the planned element is not on the page exactly once"}}
    assert out["steps"][0]["refused"] == "the planned element is not on the page exactly once" and plan.done == [False]
    hands.session.refs.clear()
    res, _ = _adv(reg, hands, plan)
    assert res["ok"] is False and reg.executed == []


def test_advance_reads_the_page_first_when_the_snapshot_is_stale(world):
    reg, hands = world
    hands.session.refs.pop("e2v1")
    hands.session.stale = True
    reg.session = hands.session
    plan = _plan([CLICK])
    res, _out = _adv(reg, hands, plan)
    assert [e[0] for e in reg.executed] == ["browser_snapshot", "browser_click"]
    assert reg.executed[0][1:] == ({}, "tanishi.browser", "s1") and res["ok"] is True


def test_advance_gives_up_when_the_page_cannot_be_read(world):
    reg, hands = world
    hands.session.stale = True
    reg.results["browser_snapshot"] = (False, "", "No page is open.")
    plan = _plan([CLICK])
    res, out = _adv(reg, hands, plan)
    assert res == {"ok": False, "result": {"error": "No page is open."}}
    assert out["steps"] == [{"proposed": "browser_click", "ran": False, "by": "plan", "refused": "no page to read"}]
    assert [e[0] for e in reg.executed] == ["browser_snapshot"]


def test_advance_skips_a_step_that_is_not_a_browser_step(world):
    reg, hands = world
    plan = _plan([{"tool": "say_hello"}, OPEN])
    res, out = _adv(reg, hands, plan)
    assert res is None and plan.done == [True, False] and reg.executed == []
    assert out["steps"] == [{"proposed": "say_hello", "ran": False, "by": "plan", "refused": "not a browser step"}]


# ---------------------------------------------------------------------------------------------- decoding

def test_decode_gives_json_back_as_data_and_errors_as_error():
    ok = types.SimpleNamespace(success=True, output='{"a": [1]}', error="")
    assert task_mod._decode(ok) == {"a": [1]}
    assert task_mod._decode(types.SimpleNamespace(success=True, output="plain text", error="")) == "plain text"
    assert task_mod._decode(types.SimpleNamespace(success=False, output='{"a": 1}', error="bad")) == {"error": "bad"}


def test_text_is_the_output_or_a_json_failure():
    assert task_mod._text(types.SimpleNamespace(success=True, output="out", error="")) == "out"
    assert json.loads(task_mod._text(types.SimpleNamespace(success=False, output="", error="bad"))) == {
        "failed": True, "error": "bad"}
