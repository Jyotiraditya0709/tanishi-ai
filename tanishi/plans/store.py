"""What F16 writes to the Core State: the objective, the plan on the goal tree, replans and their markers.

Every write is one `BEGIN IMMEDIATE` transaction with its events (tanishi.missions.store.tx). Tables: `goals` (the
tree), `plan_nodes`, `plan_deps`, `mission_steps`, `missions` (L3-shared sections 1, 2 and 6).

The brain's key for a task is not a column. It lives in the `nodes` map of the `plan_written` and `plan_replanned`
events (`{key: node_id}`, session_id = the mission id), so a restart can rebuild it by replaying them in order.
Other markers: `objective_set` (the objective file, before any brain call), `plan_information` (what `inform` was
told) and `replan_handled` (`{ref}`: a failure or a piece of information that was already put to the brain).
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any

from tanishi.core_state import events, l3
from tanishi.missions.store import dumps, tx

ACTOR = "l3.f16"
ORIGINS = ("owner", "test", "heldout", "rehearsal")


def ev(conn: sqlite3.Connection, kind: str, payload: dict[str, Any], mission_id: str) -> int:
    return events.append(conn, kind, payload, ACTOR, mission_id)


def _check_dict(spec: Any) -> dict[str, Any]:
    return {"capability": spec.get("capability"), "args": spec.get("args") or {}, "expect": spec.get("expect") or {}}


# ---------------------------------------------------------------- the objective


def create_objective(conn: sqlite3.Connection, spec: dict[str, Any]) -> str:
    """The objective goal, its mission (`pending`) and the `objective_set` event, in one transaction."""
    now, mid, gid = l3.now_iso(), uuid.uuid4().hex, uuid.uuid4().hex
    origin = spec.get("origin") or "owner"
    with tx(conn):
        conn.execute("INSERT INTO goals(id, parent_id, owner, title, rank, status, created_at) VALUES (?,?,?,?,?,?,?)",
                     (gid, spec.get("parent_goal_id"), "user", spec["title"], 0.5, "plan", now))
        mission = l3.Mission(id=mid, objective=spec["title"], owner=l3.Owner.USER, origin=l3.MissionOrigin(origin),
                             created_at=now, updated_at=now, goal_id=gid, deadline_at=spec.get("deadline"))
        l3.insert(conn, mission)
        ev(conn, "mission_created", mission.to_payload(), mid)
        ev(conn, "objective_set", {"mission_id": mid, "title": spec["title"], "detail": spec.get("detail"),
                                   "deadline": spec.get("deadline"), "commitment": spec.get("commitment"),
                                   "personal": bool(spec.get("personal", False))}, mid)
    return mid


def load_objective(conn: sqlite3.Connection, mid: str) -> dict[str, Any] | None:
    m = conn.execute("SELECT * FROM missions WHERE id=?", (mid,)).fetchone()
    if m is None:
        return None
    row = conn.execute("SELECT payload FROM events WHERE session_id=? AND kind='objective_set' ORDER BY id LIMIT 1",
                       (mid,)).fetchone()
    payload = json.loads(row[0]) if row else {}
    return {"id": mid, "title": payload.get("title", m["objective"]), "detail": payload.get("detail"),
            "deadline": payload.get("deadline", m["deadline_at"]), "commitment": payload.get("commitment"),
            "personal": bool(payload.get("personal")), "goal_id": m["goal_id"], "state": m["state"],
            "pause_code": m["pause_code"], "plan_version": m["plan_version"]}


def _events(conn: sqlite3.Connection, mid: str, kinds: tuple[str, ...]) -> list[tuple[int, str, dict]]:
    marks = ",".join("?" * len(kinds))
    rows = conn.execute(f"SELECT id, kind, payload FROM events WHERE session_id=? AND kind IN ({marks}) ORDER BY id",
                        (mid, *kinds)).fetchall()
    return [(r[0], r[1], json.loads(r[2])) for r in rows]


def load_keys(conn: sqlite3.Connection, mid: str) -> tuple[dict[str, str], dict[str, str]]:
    """(task key -> its current node, project key -> its node), by replaying plan_written and plan_replanned."""
    keys: dict[str, str] = {}
    projects: dict[str, str] = {}
    for _id, _kind, p in _events(conn, mid, ("plan_written", "plan_replanned")):
        keys.update(p.get("nodes") or {})
        projects.update(p.get("projects") or {})
    return keys, projects


def handled_refs(conn: sqlite3.Connection, mid: str) -> dict[str, bool]:
    """Every trigger already put to the brain -> whether its reply changed the plan."""
    return {p["ref"]: bool(p.get("applied")) for _i, _k, p in _events(conn, mid, ("replan_handled",))}


def information(conn: sqlite3.Connection, mid: str) -> list[tuple[int, str]]:
    return [(i, p.get("text", "")) for i, _k, p in _events(conn, mid, ("plan_information",))]


# ---------------------------------------------------------------- nodes


def _add(conn: sqlite3.Connection, mission: sqlite3.Row, reply: dict[str, Any], version: int, proj_keys: dict[str, str],
         now: str) -> tuple[dict[str, str], dict[str, str]]:
    """Insert the reply's new projects and tasks (goals row, plan node, step). Returns (new tasks, new projects)."""
    from tanishi.capabilities import contract_for

    mid, root = mission["id"], mission["goal_id"]
    new_projects: dict[str, str] = {}
    for p in reply.get("projects") or []:
        if p["key"] in proj_keys or p["key"] in new_projects:
            continue
        gid = uuid.uuid4().hex
        conn.execute("INSERT INTO goals(id, parent_id, owner, title, rank, status, created_at) VALUES (?,?,?,?,?,?,?)",
                     (gid, root, "user", p.get("title") or p["key"], 0.5, "plan", now))
        conn.execute("INSERT INTO plan_nodes(goal_id, mission_id, kind, state, deadline_at, commitment, plan_version, "
                     "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                     (gid, mid, "project", "planned", p.get("deadline"), p.get("commitment"), version, now, now))
        new_projects[p["key"]] = gid
    all_projects = {**proj_keys, **new_projects}
    seq = conn.execute("SELECT COALESCE(MAX(seq), -1) + 1 FROM mission_steps WHERE mission_id=?", (mid,)).fetchone()[0]
    new_tasks: dict[str, str] = {}
    for t in reply.get("tasks") or []:
        gid = uuid.uuid4().hex
        parent = all_projects.get(t.get("project")) or root
        conn.execute("INSERT INTO goals(id, parent_id, owner, title, rank, status, created_at) VALUES (?,?,?,?,?,?,?)",
                     (gid, parent, "user", t.get("title") or t["key"], 0.5, "plan", now))
        check = {"kind": "capability", "spec": t["done_check"], "written_at": now}
        conn.execute("INSERT INTO plan_nodes(goal_id, mission_id, kind, capability, done_check, state, deadline_at, "
                     "plan_version, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (gid, mid, "task", t["capability"], dumps(check), "planned", t.get("deadline"), version, now, now))
        c = contract_for(t["capability"])
        l3.insert(conn, l3.MissionStep(
            mission_id=mid, seq=seq, node_id=gid, capability=t["capability"], input=t.get("args") or {},
            idem_key=uuid.uuid4().hex, created_at=now, updated_at=now,
            contract_version=c.version if c else None, personal=c.personal if c else True))
        seq += 1
        new_tasks[t["key"]] = gid
    return new_tasks, new_projects


def _link(conn: sqlite3.Connection, tasks: list[dict[str, Any]], new_tasks: dict[str, str], keys: dict[str, str]) -> None:
    for t in tasks:
        for d in t.get("depends_on") or []:
            dep = new_tasks.get(d) or keys.get(d)
            if dep and dep != new_tasks[t["key"]]:
                conn.execute("INSERT OR IGNORE INTO plan_deps(node_id, depends_on) VALUES (?, ?)",
                             (new_tasks[t["key"]], dep))


def write_plan(conn: sqlite3.Connection, mid: str, reply: dict[str, Any], brain: str | None) -> tuple[dict[str, str], dict[str, str]]:
    """Store the first plan. The objective's done-check is stored in the same transaction, before any act can start."""
    now = l3.now_iso()
    with tx(conn):
        mission = conn.execute("SELECT * FROM missions WHERE id=?", (mid,)).fetchone()
        tasks, projects = _add(conn, mission, reply, 1, {}, now)
        _link(conn, reply["tasks"], tasks, {})
        conn.execute("UPDATE missions SET done_check=?, plan_version=1, updated_at=? WHERE id=?",
                     (dumps({"kind": "capability", "spec": reply["objective_check"], "written_at": now}), now, mid))
        ev(conn, "plan_written", {"mission_id": mid, "plan_version": 1, "brain": brain, "nodes": tasks,
                                  "projects": projects, "objective_check": _check_dict(reply["objective_check"])}, mid)
    return tasks, projects


def _facts(conn: sqlite3.Connection, node: str, rev: dict[str, str]) -> dict[str, Any]:
    r = conn.execute("SELECT n.state, n.capability, n.done_check, n.deadline_at, g.title, "
                     "(SELECT input FROM mission_steps s WHERE s.node_id = n.goal_id ORDER BY s.id DESC LIMIT 1) AS args "
                     "FROM plan_nodes n JOIN goals g ON g.id = n.goal_id WHERE n.goal_id=?", (node,)).fetchone()
    deps = [rev[d[0]] for d in conn.execute("SELECT depends_on FROM plan_deps WHERE node_id=?", (node,)) if d[0] in rev]
    spec = json.loads(r["done_check"])["spec"] if r["done_check"] else None
    return {"state": r["state"], "capability": r["capability"], "done_check": spec, "title": r["title"],
            "args": json.loads(r["args"]) if r["args"] else {}, "deadline": r["deadline_at"], "depends_on": sorted(deps)}


def apply_replan(conn: sqlite3.Connection, mid: str, reply: dict[str, Any], *, keys: dict[str, str],
                 projects: dict[str, str], brain: str | None, why: dict[str, Any], ref: str) -> dict[str, Any]:
    """Apply a valid replan reply in one transaction and mark its trigger handled.

    A new key is added. The key of a task that is `planned` or `failed` is replaced: a planned node is dropped with a
    reason, a failed node stays failed (it is history), and the key now means the new node. A node that is running or
    done is left alone. Returns {applied, nodes, projects, dropped}; the caller updates its key maps from them.
    """
    now = l3.now_iso()
    rev = {v: k for k, v in keys.items()}
    with tx(conn):
        mission = conn.execute("SELECT * FROM missions WHERE id=?", (mid,)).fetchone()
        frm, to = mission["plan_version"], mission["plan_version"] + 1
        add: list[dict[str, Any]] = []
        replaced: dict[str, str] = {}  # old node -> key
        for t in reply.get("tasks") or []:
            old = keys.get(t["key"])
            if old is not None:
                f = _facts(conn, old, rev)
                if f["state"] in ("done", "running", "dropped"):
                    continue
                same = (f["state"] == "planned" and f["capability"] == t["capability"] and f["args"] == (t.get("args") or {})
                        and f["done_check"] == t["done_check"] and f["title"] == (t.get("title") or t["key"])
                        and f["depends_on"] == sorted(t.get("depends_on") or []))
                if same:
                    continue
                replaced[old] = t["key"]
            add.append(t)
        dropped: list[str] = []

        def drop(node: str, reason: str) -> None:
            conn.execute("UPDATE plan_nodes SET state='dropped', drop_reason=?, updated_at=? WHERE goal_id=?", (reason, now, node))
            for s in conn.execute("SELECT id, seq, capability FROM mission_steps WHERE node_id=? AND state='ready'", (node,)).fetchall():
                conn.execute("UPDATE mission_steps SET state='dropped', updated_at=?, finished_at=? WHERE id=?", (now, now, s["id"]))
                ev(conn, "step_dropped", {"step_id": s["id"], "mission_id": mid, "seq": s["seq"], "capability": s["capability"],
                                          "reason": reason}, mid)
            ev(conn, "task_dropped", {"mission_id": mid, "node_id": node, "reason": reason}, mid)
            dropped.append(node)

        for d in reply.get("drop") or []:
            node = keys.get(d["key"])
            if node is None or node in dropped:
                continue
            if _facts(conn, node, rev)["state"] in ("planned", "failed"):
                drop(node, d["reason"])
        for old in replaced:
            if old not in dropped and conn.execute("SELECT state FROM plan_nodes WHERE goal_id=?", (old,)).fetchone()[0] == "planned":
                drop(old, f"replaced by the plan of version {to}")
        new_tasks, new_projects = _add(conn, mission, {**reply, "tasks": add}, to, projects, now)
        merged = {**keys, **new_tasks}
        _link(conn, add, new_tasks, merged)
        for old, key in replaced.items():  # what waited for the old node now waits for its replacement
            new = new_tasks[key]
            conn.execute("UPDATE OR IGNORE plan_deps SET depends_on=? WHERE depends_on=? AND node_id IN "
                         "(SELECT goal_id FROM plan_nodes WHERE state='planned')", (new, old))
            conn.execute("DELETE FROM plan_deps WHERE depends_on=? AND node_id IN "
                         "(SELECT goal_id FROM plan_nodes WHERE state='planned')", (old,))
        applied = bool(new_tasks or new_projects or dropped)
        if applied:
            conn.execute("UPDATE missions SET plan_version=?, updated_at=? WHERE id=?", (to, now, mid))
            ev(conn, "plan_replanned", {"mission_id": mid, "from_version": frm, "to_version": to, "why": why,
                                        "brain": brain, "nodes": new_tasks, "projects": new_projects, "dropped": dropped}, mid)
        ev(conn, "replan_handled", {"mission_id": mid, "ref": ref, "applied": applied}, mid)
    return {"applied": applied, "nodes": new_tasks, "projects": new_projects, "dropped": dropped}


def mark_handled(conn: sqlite3.Connection, mid: str, ref: str, *, applied: bool = False, error: str | None = None) -> None:
    with tx(conn):
        ev(conn, "replan_handled", {"mission_id": mid, "ref": ref, "applied": applied, "error": error}, mid)


# ---------------------------------------------------------------- reading the plan back


def known_deps(conn: sqlite3.Connection, keys: dict[str, str]) -> dict[str, list[str]]:
    rev = {v: k for k, v in keys.items()}
    out: dict[str, list[str]] = {}
    for key, node in keys.items():
        out[key] = [rev[d[0]] for d in conn.execute("SELECT depends_on FROM plan_deps WHERE node_id=?", (node,))
                    if d[0] in rev]
    return out


_STATUS = {"planned": "pending", "running": "running", "done": "done", "failed": "failed", "dropped": "dropped"}


def snapshot(conn: sqlite3.Connection, mid: str, keys: dict[str, str]) -> dict[str, Any]:
    """The current plan as the brain sees it: the objective check and every task with its status."""
    rev = {v: k for k, v in keys.items()}
    m = conn.execute("SELECT done_check FROM missions WHERE id=?", (mid,)).fetchone()
    check = json.loads(m["done_check"])["spec"] if m and m["done_check"] else None
    tasks = []
    for key, node in keys.items():
        f = _facts(conn, node, rev)
        item = {"key": key, "title": f["title"], "status": _STATUS[f["state"]], "capability": f["capability"],
                "args": f["args"], "done_check": f["done_check"], "depends_on": f["depends_on"]}
        if f["state"] == "failed":
            item["error"] = failure_text(conn, node)
        if f["state"] == "dropped":
            item["drop_reason"] = conn.execute("SELECT drop_reason FROM plan_nodes WHERE goal_id=?", (node,)).fetchone()[0]
        tasks.append(item)
    return {"objective_check": check, "tasks": tasks}


def failure_text(conn: sqlite3.Connection, node: str) -> str:
    r = conn.execute("SELECT error FROM mission_steps WHERE node_id=? AND error IS NOT NULL ORDER BY id DESC LIMIT 1",
                     (node,)).fetchone()
    try:
        return str(json.loads(r[0]).get("message", "")) if r else ""
    except ValueError:
        return ""
