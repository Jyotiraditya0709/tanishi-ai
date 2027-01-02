"""Direct tests of tanishi.plans.validate: every refusal sentence, boundary and reading of a deadline."""
import typing
from datetime import UTC, datetime, timedelta, timezone

import pytest

from tanishi.plans import validate
from tanishi.plans.validate import MAX_TASKS, parse_ts, problems

CAT = {"r", "act"}
RO = {"r"}
GOOD_CHECK = {"capability": "r", "args": {}, "expect": {"done": True}}


def task(key="a", **kw):
    t = {"key": key, "capability": "act", "done_check": dict(GOOD_CHECK)}
    t.update(kw)
    return t


def plan(**kw):
    r = {"objective_check": dict(GOOD_CHECK), "tasks": [task()]}
    r.update(kw)
    return r


def P(reply, mode="plan", catalog=CAT, deadline=None, **kw):
    kw.setdefault("readonly", RO)
    return problems(reply, mode=mode, catalog=catalog, deadline=deadline, **kw)


def test_annotations_resolve():
    for fn in (validate.parse_ts, validate._check_spec, validate.problems, validate._deadline):
        assert typing.get_type_hints(fn)


def test_problems_signature_is_keyword_only_after_reply():
    assert P(plan()) == []
    assert problems(plan(), mode="plan", catalog=CAT, deadline=None) == []
    with pytest.raises(TypeError):
        problems(plan(), "plan", CAT, None)
    with pytest.raises(TypeError):
        problems(plan(), "plan", catalog=CAT, deadline=None)
    assert problems(reply=plan(), mode="plan", catalog=CAT, deadline=None) == []


def test_max_tasks_constant():
    assert MAX_TASKS == 500


def test_parse_ts():
    assert parse_ts(5) is None and parse_ts(None) is None and parse_ts([]) is None
    assert parse_ts("") is None and parse_ts("   ") is None and parse_ts("not a time") is None
    naive = parse_ts("2030-01-02T03:04:05")
    assert naive == datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC) and naive.utcoffset() == timedelta(0)
    off = parse_ts("2030-01-02T03:04:05+05:30")
    assert off.utcoffset() == timedelta(hours=5, minutes=30) and off == datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    assert parse_ts("  2030-01-02T03:04:05Z  ") == datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)


def test_reply_not_object():
    for bad in ([], "x", None, 3):
        assert P(bad) == ["the reply must be a JSON object"]


def test_objective_check_required_in_plan_only():
    assert P(plan(objective_check=None)) == ["the plan has no objective_check"]
    assert P(plan(objective_check={})) == ["the plan has no objective_check"]
    r = plan()
    del r["objective_check"]
    assert P(r) == ["the plan has no objective_check"]
    assert P(r, mode="replan") == []
    assert P(plan(objective_check="x"), mode="replan") == []  # a replan's objective_check is not looked at


def test_check_spec_sentences():
    assert P(plan(objective_check=[1])) == ["objective_check must be an object with capability, args and expect"]
    assert P(plan(objective_check={"capability": 5, "expect": {"a": 1}})) == ["objective_check has no capability"]
    assert P(plan(objective_check={"capability": "", "expect": {"a": 1}})) == ["objective_check has no capability"]
    assert P(plan(objective_check={"expect": {"a": 1}})) == ["objective_check has no capability"]
    assert P(plan(objective_check={"capability": "zz", "expect": {"a": 1}})) == [
        "objective_check names capability 'zz', which is not in the catalog"]
    assert P(plan(objective_check={"capability": "act", "expect": {"a": 1}})) == [
        "objective_check names capability 'act', which acts: a done-check may only read"]
    assert P(plan(objective_check={"capability": "act", "expect": {"a": 1}}), readonly=None) == []
    assert P(plan(objective_check={"capability": "r", "args": [1], "expect": {"a": 1}})) == ["objective_check: args must be an object"]
    assert P(plan(objective_check={"capability": "r", "args": {"x": 1}, "expect": {"a": 1}})) == []
    assert P(plan(objective_check={"capability": "r", "expect": {"a": 1}})) == []  # args may be left out
    msg = "objective_check has no expect: say which keys of the output must have which values"
    assert P(plan(objective_check={"capability": "r"})) == [msg]
    assert P(plan(objective_check={"capability": "r", "expect": {}})) == [msg]
    assert P(plan(objective_check={"capability": "r", "expect": "done"})) == [msg]
    assert P(plan(objective_check={"capability": "r", "expect": ["done"]})) == [msg]
    assert P(plan(objective_check={"capability": "zz", "args": 1})) == [
        "objective_check names capability 'zz', which is not in the catalog", "objective_check: args must be an object", msg]


def test_tasks_shape():
    assert P(plan(tasks="x")) == ["tasks must be a list"]
    assert P(plan(objective_check=None, tasks="x")) == ["the plan has no objective_check", "tasks must be a list"]
    assert P(plan(tasks=[])) == ["the plan has no tasks"]
    r = plan()
    del r["tasks"]
    assert P(r) == ["the plan has no tasks"]
    assert P(r, mode="replan") == []
    assert P(plan(tasks=[]), mode="replan") == []


def test_task_count_limit_boundary():
    tasks = [task(f"t{i}") for i in range(MAX_TASKS)]
    assert P(plan(tasks=tasks)) == []
    assert P(plan(tasks=[*tasks, task("extra")])) == [f"the plan would hold more than {MAX_TASKS} tasks"]
    known = {f"k{i}": [] for i in range(10)}
    assert P(plan(tasks=tasks[: MAX_TASKS - 10]), known_deps=known) == []
    assert P(plan(tasks=tasks[: MAX_TASKS - 9]), known_deps=known) == [f"the plan would hold more than {MAX_TASKS} tasks"]
    # the limit message comes back together with what was found before it, and nothing after it
    out = P(plan(objective_check=None, tasks=[*tasks, task("extra")]))
    assert out == ["the plan has no objective_check", f"the plan would hold more than {MAX_TASKS} tasks"]
    assert P({"tasks": [*tasks, task("extra")], "projects": "x"}, mode="replan") == [f"the plan would hold more than {MAX_TASKS} tasks"]


def test_projects():
    assert P(plan(projects="x")) == ["projects must be a list"]
    assert P(plan(projects={"key": "p"})) == ["projects must be a list"]
    assert P(plan(projects=None)) == []
    assert P(plan(projects=[])) == []
    bad = "every project needs a key"
    assert P(plan(projects=["p"])) == [bad]
    assert P(plan(projects=[{"title": "p"}])) == [bad]
    assert P(plan(projects=[{"key": 5}])) == [bad]
    assert P(plan(projects=[{"key": ""}])) == [bad]
    assert P(plan(projects=[{"key": "p"}, {"key": 7}, {"key": "q"}, None]), ) == [bad, bad]
    # a bad project does not stop the good ones after it from being known and checked
    r = plan(projects=[{"key": 1}, {"key": "p", "deadline": "soon"}], tasks=[task(project="p")])
    assert P(r) == [bad, "project p has a deadline that is not ISO 8601"]
    assert P(plan(projects=[{"key": "p"}], tasks=[task(project="p")])) == []
    assert P(plan(projects=[1, {"key": "p"}], tasks=[task(project="p")])) == [bad]


def test_task_keys():
    assert P(plan(tasks=["x"])) == ["task number 1 has no key"]
    assert P(plan(tasks=[task("a"), {"capability": "act"}, task("b")])) == ["task number 2 has no key"]
    assert P(plan(tasks=[task("a"), task("b"), {"key": 3}, None])) == ["task number 3 has no key", "task number 4 has no key"]
    assert P(plan(tasks=[{"key": ""}])) == ["task number 1 has no key"]
    assert P(plan(tasks=[{"key": 9, "capability": "act"}, task("b")])) == ["task number 1 has no key"]
    assert P(plan(tasks=[{"key": ["a"]}])) == ["task number 1 has no key"]
    assert P(plan(tasks=[task("a"), task("a")])) == ["task a appears twice"]
    assert P(plan(tasks=[task("a"), task("b"), task("a"), task("b")])) == ["task a appears twice", "task b appears twice"]


def test_task_fields():
    assert P(plan(tasks=[task(capability=None)])) == ["task a has no capability"]
    assert P(plan(tasks=[task(capability=4)])) == ["task a has no capability"]
    assert P(plan(tasks=[task(capability="")])) == ["task a has no capability"]
    t = task()
    del t["capability"]
    assert P(plan(tasks=[t])) == ["task a has no capability"]
    assert P(plan(tasks=[task(capability="zz")])) == ["task a names capability 'zz', which is not in the catalog"]
    assert P(plan(tasks=[task(args=[1])])) == ["task a: args must be an object"]
    assert P(plan(tasks=[task(args={"x": 1})])) == []
    assert P(plan(tasks=[task()])) == []  # no args at all is fine
    t = task()
    del t["done_check"]
    assert P(plan(tasks=[t])) == ["task a has no done_check"]
    assert P(plan(tasks=[task(done_check={})])) == ["task a has no done_check"]
    assert P(plan(tasks=[task(done_check=None)])) == ["task a has no done_check"]
    assert P(plan(tasks=[task(done_check="x")])) == ["task a done_check must be an object with capability, args and expect"]
    assert P(plan(tasks=[task(done_check={"capability": "act", "expect": {"a": 1}})])) == [
        "task a done_check names capability 'act', which acts: a done-check may only read"]
    assert P(plan(tasks=[task(done_check={"capability": "r"})])) == [
        "task a done_check has no expect: say which keys of the output must have which values"]


def test_depends_on():
    assert P(plan(tasks=[task("a", depends_on="b")])) == ["task a: depends_on must be a list of keys"]
    assert P(plan(tasks=[task("a", depends_on=[1])])) == ["task a: depends_on must be a list of keys"]
    assert P(plan(tasks=[task("a", depends_on=["b", 2]), task("b")])) == ["task a: depends_on must be a list of keys"]
    assert P(plan(tasks=[task("a", depends_on=None)])) == ["task a: depends_on must be a list of keys"]
    assert P(plan(tasks=[task("a", depends_on=[]), task("b", depends_on=["a"])])) == []
    assert P(plan(tasks=[task("a", depends_on=["zz"])])) == ["task a depends on 'zz', which does not exist"]
    assert P(plan(tasks=[task("a", depends_on=["zz", "yy"])])) == [
        "task a depends on 'zz', which does not exist", "task a depends on 'yy', which does not exist"]
    assert P(plan(tasks=[task("a", depends_on=[1, "zz"])])) == ["task a: depends_on must be a list of keys"]  # dropped, not checked further
    # a replan may name tasks already in the plan, and a task it replaces
    assert P({"tasks": [task("n", depends_on=["old"])]}, mode="replan", known_deps={"old": []}) == []
    assert P({"tasks": [task("n", depends_on=["old"])]}, mode="replan") == ["task n depends on 'old', which does not exist"]


def test_cycles():
    cyc = "the dependencies form a cycle"
    assert P(plan(tasks=[task("a", depends_on=["b"]), task("b", depends_on=["a"])])) == [cyc]
    assert P(plan(tasks=[task("a", depends_on=["a"])])) == [cyc]
    assert P(plan(tasks=[task("a", depends_on=["c"]), task("b", depends_on=["a"]), task("c", depends_on=["b"]), task("d")])) == [cyc]
    assert P(plan(tasks=[task("a"), task("b", depends_on=["a"]), task("c", depends_on=["a", "b"])])) == []
    # a cycle through a task already in the plan
    assert P({"tasks": [task("n", depends_on=["old"])]}, mode="replan", known_deps={"old": ["n"]}) == [cyc]
    assert P({"tasks": [task("n", depends_on=["old"])]}, mode="replan", known_deps={"old": ["gone"]}) == []
    assert validate._cyclic({}) is False
    assert validate._cyclic({"a": set()}) is False
    assert validate._cyclic({"a": {"b"}, "b": set()}) is False
    assert validate._cyclic({"a": {"x"}}) is False  # a key that is not in the graph is not a cycle
    assert validate._cyclic({"a": {"b"}, "b": {"a"}}) is True
    assert validate._cyclic({"a": {"b"}, "b": {"c"}, "c": {"b"}}) is True
    assert validate._cyclic({"a": {"b", "c"}, "b": {"c"}, "c": set()}) is False


def test_task_project_reference():
    assert P(plan(tasks=[task(project="p")])) == ["task a names project 'p', which does not exist"]
    assert P(plan(tasks=[task(project="p")]), known_projects={"p"}) == []
    assert P(plan(tasks=[task(project=None)])) == []
    assert P(plan(tasks=[task(project="p")], projects=[{"key": "p"}])) == []
    assert P(plan(tasks=[task(project="q")], projects=[{"key": "p"}])) == ["task a names project 'q', which does not exist"]


def test_drops():
    bad = "every drop needs a key and a reason"
    assert P(plan(drop="x")) == ["drop must be a list"]
    assert P(plan(drop=[{"key": "a", "reason": "no longer wanted"}])) == []
    assert P(plan(drop=[])) == []
    assert P(plan(drop=["a"])) == [bad]
    assert P(plan(drop=[{"reason": "r"}])) == [bad]
    assert P(plan(drop=[{"key": 3, "reason": "r"}])) == [bad]
    assert P(plan(drop=[{"key": "", "reason": "r"}])) == [bad]
    assert P(plan(drop=[{"key": "a"}])) == [bad]
    assert P(plan(drop=[{"key": "a", "reason": 5}])) == [bad]
    assert P(plan(drop=[{"key": "a", "reason": "   "}])) == [bad]
    assert P(plan(drop=[{"key": "a", "reason": ""}])) == [bad]
    assert P(plan(drop=[{"key": "a", "reason": "ok"}, {"key": "b"}, 7, {"key": "c", "reason": "ok"}])) == [bad, bad]
    assert P({"drop": [{"key": "a", "reason": "r"}]}, mode="replan") == []


def test_deadlines():
    lim = "2030-01-01T00:00:00+00:00"
    at = task(deadline=lim)
    assert P(plan(tasks=[at]), deadline=lim) == []  # equal to the objective's deadline is allowed
    late = task(deadline="2030-01-01T00:00:01+00:00")
    assert P(plan(tasks=[late]), deadline=lim) == ["task a has a deadline later than the objective's deadline"]
    assert P(plan(tasks=[task(deadline="2029-12-31T23:59:59+00:00")]), deadline=lim) == []
    assert P(plan(tasks=[late])) == []  # the objective has no deadline: nothing to exceed
    assert P(plan(tasks=[late]), deadline="") == []
    assert P(plan(tasks=[task(deadline="tomorrow")]), deadline=lim) == ["task a has a deadline that is not ISO 8601"]
    assert P(plan(tasks=[task(deadline="tomorrow")])) == ["task a has a deadline that is not ISO 8601"]
    assert P(plan(tasks=[task(deadline=5)])) == ["task a has a deadline that is not ISO 8601"]
    assert P(plan(tasks=[task(deadline=None)]), deadline=lim) == []
    # an offset is honoured, a missing one is UTC
    assert P(plan(tasks=[task(deadline="2030-01-01T05:00:00+06:00")]), deadline=lim) == []
    assert P(plan(tasks=[task(deadline="2030-01-01T00:00:00")]), deadline=lim) == []
    assert P(plan(tasks=[task(deadline="2029-12-31T23:00:00-02:00")]), deadline=lim) == [
        "task a has a deadline later than the objective's deadline"]
    # a deadline of the objective that is not a time limits nothing
    assert P(plan(tasks=[late]), deadline="garbage") == []
    r = plan(projects=[{"key": "p", "deadline": "2031-01-01T00:00:00+00:00"}])
    assert P(r, deadline=lim) == ["project p has a deadline later than the objective's deadline"]
    assert P(plan(projects=[{"key": "p", "deadline": "2030-01-01T00:00:00+00:00"}]), deadline=lim) == []


def test_deadline_helper_directly():
    out = []
    validate._deadline({"deadline": "2030-06-01T00:00:00+00:00"}, "x", parse_ts("2030-01-01T00:00:00+00:00"), out)
    assert out == ["x has a deadline later than the objective's deadline"]
    out = []
    validate._deadline({}, "x", None, out)
    validate._deadline({"deadline": "2030-06-01T00:00:00+00:00"}, "x", None, out)
    assert out == []
    validate._deadline({"deadline": "nope"}, "x", None, out)
    assert out == ["x has a deadline that is not ISO 8601"]
