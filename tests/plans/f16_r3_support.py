"""Helpers for the rule-3 tests of tanishi.plans: a temp Core State, plans written by hand, fake contracts."""
import json
from types import SimpleNamespace

from tanishi.core_state import l3
from tanishi.missions.store import connect
from tanishi.plans import store


def check(**expect):
    return {"capability": "r", "args": {"k": 1}, "expect": expect or {"done": True}}


def T(key, cap="act", args=None, deps=(), title=None, check_=None, project=None, deadline=None):
    t = {"key": key, "capability": cap, "depends_on": list(deps), "done_check": check_ or check(done=True)}
    if args is not None:
        t["args"] = args
    if title is not None:
        t["title"] = title
    if project is not None:
        t["project"] = project
    if deadline is not None:
        t["deadline"] = deadline
    return t


def reply(tasks, projects=None, oc=None, drop=None):
    r = {"objective_check": oc or check(all="ok"), "tasks": tasks}
    if projects is not None:
        r["projects"] = projects
    if drop is not None:
        r["drop"] = drop
    return r


def contract(personal=True, idem=l3.Idempotency.PURE, version=3):
    return SimpleNamespace(personal=personal, idempotency=idem, version=version)


def patch_contracts(monkeypatch, mapping):
    monkeypatch.setattr("tanishi.capabilities.contract_for", lambda name: mapping.get(name))


def fresh(spec=None):
    conn = connect()
    mid = store.create_objective(conn, spec or {"title": "Get it done", "detail": "d", "commitment": "c"})
    return conn, mid


def planned(tasks, projects=None, brain=None, model=None, spec=None, **kw):
    conn, mid = fresh(spec)
    tasks_, projects_ = store.write_plan(conn, mid, reply(tasks, projects, **kw), brain, model)
    return conn, mid, tasks_, projects_


def q(conn, sql, *a):
    return conn.execute(sql, a).fetchall()


def events_of(conn, *kinds, mid=None):
    marks = ",".join("?" * len(kinds))
    rows = conn.execute(f"SELECT id, kind, actor, session_id, payload FROM events WHERE kind IN ({marks}) ORDER BY id", kinds).fetchall()
    return [(r["id"], r["kind"], r["actor"], r["session_id"], json.loads(r["payload"])) for r in rows
            if mid is None or r["session_id"] == mid]


def node_state(conn, node):
    return conn.execute("SELECT state FROM plan_nodes WHERE goal_id=?", (node,)).fetchone()[0]


def set_node(conn, node, state, reason=None):
    conn.execute("UPDATE plan_nodes SET state=?, drop_reason=? WHERE goal_id=?", (state, reason, node))


def step_id(conn, node):
    return conn.execute("SELECT id FROM mission_steps WHERE node_id=? ORDER BY id DESC", (node,)).fetchone()[0]


def set_step(conn, node, state, output=None, error=None, attempt=None):
    sid = step_id(conn, node)
    if state == "done":
        conn.execute("UPDATE mission_steps SET state='done', output=?, verification='{\"ok\":true}' WHERE id=?",
                     (None if output is None else json.dumps(output), sid))
    else:
        conn.execute("UPDATE mission_steps SET state=?, output=?, error=?, attempt=COALESCE(?, attempt) WHERE id=?",
                     (state, None if output is None else json.dumps(output), None if error is None else json.dumps(error),
                      attempt, sid))
    return sid


# ---------------------------------------------------------------- the runner, with a scripted planner

import concurrent.futures as cf  # noqa: E402

from tanishi.missions.runner import Step  # noqa: E402
from tanishi.plans import brain as brains  # noqa: E402
from tanishi.plans.engine import PlanRunner  # noqa: E402


class FakePlanner(brains.Planner):
    """Answers from a script: each item is a reply dict or an exception to raise; the last item repeats."""

    def __init__(self, replies, name="ollama:fake", model="fake"):
        self.replies = list(replies)
        self.requests = []
        self.name = name
        self.model = model

    def _ask(self, request):
        self.requests.append(json.loads(json.dumps(request)))
        item = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(item, BaseException):
            raise item
        return item


def step(**kw):
    base = {"id": 1, "mission_id": "m", "seq": 0, "node_id": "n", "capability": "act", "input": {}, "idem_key": "k", "fence": 1,
            "attempt": 1, "brain": None}
    base.update(kw)
    return Step(**base)


def done_future(value=None):
    f = cf.Future()
    f.set_result(value)
    return f


class Recorder:
    """A stand-in for a method: remembers its calls and returns `value`."""

    def __init__(self, value=None):
        self.calls = []
        self.value = value

    def __call__(self, *a, **kw):
        self.calls.append((a, kw))
        return self.value(*a, **kw) if callable(self.value) else self.value


def runner(conn, reg=None, planner=None, **kw):
    """A PlanRunner over `conn` that has not taken the lock and runs nothing by itself."""
    r = PlanRunner(reg if reg is not None else object(), planner=planner, **kw)
    r.conn = conn
    return r
