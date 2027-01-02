"""Write a mission and its steps in one transaction (F12).

Two step shapes are accepted, both stored the same way in `mission_steps`:

* `{"capability": str, "input": {...}}` (the runner's `submit` command): the steps run in order, each waiting for
  every lower `seq`.
* `{"tool": str, "input": {...}, "name": str, "after": [names]}` (F13): a step waits only for the steps it names.
  Each such step gets a goal and a plan node under the mission's objective goal, and `plan_deps` rows.

The idempotency key of every step is made here, once, and never changes.
"""
from __future__ import annotations

import math
import sqlite3
import uuid
from typing import Any

from tanishi.core_state import l3
from tanishi.missions.policy import DEFAULT_CAPS, step_policy
from tanishi.missions.store import connect, dumps, event, tx

CAP_RESOURCES = ("seconds", "tokens", "usd", "attempts")
OPTIONAL_CAPS = ("brain_calls",)


def _check_caps(caps: dict[str, Any]) -> dict[str, float]:
    if not isinstance(caps, dict):
        raise TypeError("caps must be a dict")
    unknown = set(caps) - set(CAP_RESOURCES) - set(OPTIONAL_CAPS)
    if unknown:
        raise ValueError(f"unknown cap(s): {sorted(unknown)}")
    missing = [r for r in CAP_RESOURCES if r not in caps]
    if missing:
        raise KeyError(f"missing cap(s): {missing}")
    out: dict[str, float] = {}
    for name, value in caps.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError(f"cap {name} must be a number")
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"cap {name} must be finite and not negative")
        out[name] = float(value)
    return out


def _normalise(steps: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    if not isinstance(steps, list) or not steps:
        raise ValueError("a mission needs at least one step")
    graph = any("tool" in s or "after" in s or "name" in s for s in steps if isinstance(s, dict))
    out, names = [], set()
    for i, s in enumerate(steps):
        if not isinstance(s, dict):
            raise TypeError(f"step {i} must be a dict")
        cap = s.get("tool", s.get("capability"))
        if not isinstance(cap, str) or not cap:
            raise ValueError(f"step {i} needs a capability (or tool) name")
        inp = s.get("input", {})
        if not isinstance(inp, dict):
            raise TypeError(f"step {i} input must be a dict")
        name = s.get("name", f"step{i}")
        if not isinstance(name, str) or not name or name in names:
            raise ValueError(f"step {i} needs a unique name")
        names.add(name)
        after = s.get("after", [])
        if not isinstance(after, list) or not all(isinstance(a, str) for a in after):
            raise TypeError(f"step {name}: after must be a list of step names")
        out.append({"name": name, "capability": cap, "input": inp, "after": after, "raw": s,
                    "policy": step_policy(name, s)})
    for s in out:
        for a in s["after"]:
            if a not in names or a == s["name"]:
                raise ValueError(f"step {s['name']} waits for unknown or its own step {a!r}")
    _assert_acyclic(out)
    return out, graph


def _assert_acyclic(steps: list[dict[str, Any]]) -> None:
    deps = {s["name"]: set(s["after"]) for s in steps}
    done: set[str] = set()
    while deps:
        ready = [n for n, d in deps.items() if d <= done]
        if not ready:
            raise ValueError("steps wait for each other in a circle")
        for n in ready:
            done.add(n)
            del deps[n]


def create_mission(objective: str, steps: list[dict[str, Any]], *, caps: dict[str, Any] | None = None,
                   origin: str = "test", owner: str = "user", done_check: l3.DoneCheck | None = None,
                   proposal_id: str | None = None, deadline_at: str | None = None,
                   conn: sqlite3.Connection | None = None) -> str:
    """Write a `pending` mission, its `ready` steps and (with `caps`) its budgets, in one transaction. Returns its id.

    Everything is checked first, so a bad step or cap stores nothing. `objective` is what was asked in plain words,
    never text copied from a conversation. A `conn` from `store.connect()` may be given to write inside the
    caller's own connection.
    """
    if not isinstance(objective, str) or not objective.strip():
        raise ValueError("objective must be a non-empty string")
    plan, graph = _normalise(steps)
    if caps is None and any(k in x for x in steps for k in ("name", "retries", "estimate", "timeout_s")):
        # a plan written with F13's keys states its limits; leaving them out is a mistake, not a choice
        raise TypeError("caps are required: a mission needs caps on seconds, tokens, usd and attempts")
    cap_values = _check_caps(caps) if caps is not None else dict(DEFAULT_CAPS)  # D55: every mission has caps
    origin_v, owner_v = l3.MissionOrigin(origin), l3.Owner(owner)
    mission_id = uuid.uuid4().hex
    own = conn is None
    c = connect() if own else conn
    try:
        now = l3.now_iso()
        goal_id = uuid.uuid4().hex if graph else None
        mission = l3.Mission(id=mission_id, objective=objective, owner=owner_v, origin=origin_v, created_at=now,
                             updated_at=now, proposal_id=proposal_id, done_check=done_check, deadline_at=deadline_at,
                             goal_id=goal_id)
        with tx(c):
            if goal_id:
                _objective_goal(c, goal_id, mission, now)
            l3.insert(c, mission)
            for resource, cap in cap_values.items():
                l3.insert(c, l3.Budget(mission_id=mission_id, resource=l3.Resource(resource), cap=cap, updated_at=now))
            nodes: dict[str, str] = {}
            for seq, s in enumerate(plan):
                node_id = _plan_node(c, mission, s, nodes, now) if graph else None
                l3.insert(c, l3.MissionStep(
                    mission_id=mission_id, seq=seq, capability=s["capability"], input=s["input"],
                    idem_key=uuid.uuid4().hex, created_at=now, updated_at=now, node_id=node_id,
                    personal=bool(s["raw"].get("personal", True)), brain=s["raw"].get("brain"),
                    model=s["raw"].get("model")))
            if graph:
                for s in plan:
                    for a in s["after"]:
                        c.execute("INSERT INTO plan_deps(node_id, depends_on) VALUES (?, ?)",
                                  (nodes[s["name"]], nodes[a]))
            event(c, "mission_created", mission.to_payload(), mission_id)
        return mission_id
    finally:
        if own:
            c.close()


def _objective_goal(c: sqlite3.Connection, gid: str, mission: l3.Mission, now: str) -> None:
    c.execute("INSERT INTO goals(id, parent_id, owner, title, rank, status, created_at) VALUES (?,?,?,?,?,?,?)",
              (gid, None, mission.owner.value, mission.objective[:200], 0.5, "plan", now))


def _plan_node(c: sqlite3.Connection, mission: l3.Mission, step: dict[str, Any], nodes: dict[str, str],
               now: str) -> str:
    gid = uuid.uuid4().hex
    c.execute("INSERT INTO goals(id, parent_id, owner, title, rank, status, created_at) VALUES (?,?,?,?,?,?,?)",
              (gid, mission.goal_id, mission.owner.value, step["name"][:200], 0.5, "plan", now))
    c.execute("INSERT INTO plan_nodes(goal_id, mission_id, kind, capability, done_check, state, plan_version, "
              "created_at, updated_at, commitment) VALUES (?,?,?,?,?,?,?,?,?,?)",
              (gid, mission.id, "task", step["capability"],
               dumps({"kind": "step_verified", "spec": {}, "written_at": now}), "planned", 1, now, now,
               dumps(step["policy"])))
    nodes[step["name"]] = gid
    return gid
