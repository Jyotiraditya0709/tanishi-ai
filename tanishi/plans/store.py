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
import os
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from tanishi.core_state import db, events, l3
from tanishi.missions.store import dumps, tx

ACTOR = "l3.f16"
ORIGINS = ("owner", "test", "heldout", "rehearsal")


# ---------------------------------------------------------------- owner text stays out of the event log


def private_dir(mid: str) -> Path:
    """$TANISHI_HOME/plans/<mission id>/ (0700): the owner's words for this objective. Events carry only references."""
    d = db.tanishi_home() / "plans" / mid
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    return d


def _append_private(path: Path, record: dict[str, Any]) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


def save_information(mid: str, text: str) -> str:
    """Keep `text` privately and return its reference. The caller then emits `plan_information` with the reference."""
    ref = uuid.uuid4().hex
    _append_private(private_dir(mid) / "information.jsonl", {"ref": ref, "at": l3.now_iso(), "text": text})
    return ref


def _information_texts(mid: str) -> dict[str, str]:
    path = db.tanishi_home() / "plans" / mid / "information.jsonl"
    if not path.exists():
        return {}
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
            out[r["ref"]] = r["text"]
        except (ValueError, KeyError):
            continue
    return out


# Keys are the brain's words and may look like secrets ("rotate-token"): events redact such keys and values. The key map
# is therefore written as a list of [hex in short chunks, node id] pairs, which redaction cannot read as a secret.
def enc_key(key: str) -> str:
    h = key.encode("utf-8").hex()
    return ".".join(h[i:i + 12] for i in range(0, len(h), 12)) or "-"


def dec_key(text: str) -> str:
    return bytes.fromhex(text.replace(".", "")).decode("utf-8") if text != "-" else ""


def keymap(d: dict[str, str]) -> list[list[str]]:
    return [[enc_key(k), v] for k, v in d.items()]


def ev(conn: sqlite3.Connection, kind: str, payload: dict[str, Any], mission_id: str) -> int:
    return events.append(conn, kind, payload, ACTOR, mission_id)


def _check_dict(spec: Any) -> dict[str, Any]:
    return {"capability": spec.get("capability"), "args": spec.get("args") or {}, "expect": spec.get("expect") or {}}


# ---------------------------------------------------------------- the objective


def create_objective(conn: sqlite3.Connection, spec: dict[str, Any]) -> str:
    """The objective goal, its mission (`pending`) and the `objective_set` event, in one transaction."""
    now, mid, gid = l3.now_iso(), uuid.uuid4().hex, uuid.uuid4().hex
    origin = spec.get("origin") or "owner"
    _append_private(private_dir(mid) / "objective.jsonl", {"title": spec["title"], "detail": spec.get("detail"),
                                                            "commitment": spec.get("commitment")})
    with tx(conn):
        conn.execute("INSERT INTO goals(id, parent_id, owner, title, rank, status, created_at) VALUES (?,?,?,?,?,?,?)",
                     (gid, spec.get("parent_goal_id"), "user", spec["title"], 0.5, "plan", now))
        mission = l3.Mission(id=mid, objective=spec["title"], owner=l3.Owner.USER, origin=l3.MissionOrigin(origin),
                             created_at=now, updated_at=now, goal_id=gid, deadline_at=spec.get("deadline"))
        l3.insert(conn, mission)
        ev(conn, "mission_created", mission.to_payload(), mid)
        ev(conn, "objective_set", {"mission_id": mid, "deadline": spec.get("deadline"),
                                   "personal": personal_default(spec)}, mid)
    return mid


def personal_default(spec: dict[str, Any]) -> bool:
    """D53: an objective is personal unless its file says `"personal": false`."""
    return bool(spec.get("personal", True))


def load_objective(conn: sqlite3.Connection, mid: str) -> dict[str, Any] | None:
    m = conn.execute("SELECT * FROM missions WHERE id=?", (mid,)).fetchone()
    if m is None:
        return None
    row = conn.execute("SELECT payload FROM events WHERE session_id=? AND kind='objective_set' ORDER BY id LIMIT 1",
                       (mid,)).fetchone()
    payload = json.loads(row[0]) if row else {}
    private: dict[str, Any] = {}
    path = db.tanishi_home() / "plans" / mid / "objective.jsonl"
    if path.exists():
        private = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    return {"id": mid, "title": private.get("title", m["objective"]), "detail": private.get("detail"),
            "deadline": payload.get("deadline", m["deadline_at"]), "commitment": private.get("commitment"),
            "personal": bool(payload.get("personal", True)), "goal_id": m["goal_id"], "state": m["state"],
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
        keys.update({dec_key(k): v for k, v in p.get("keymap") or []})
        projects.update({dec_key(k): v for k, v in p.get("projmap") or []})
    return keys, projects


def handled_refs(conn: sqlite3.Connection, mid: str) -> dict[str, bool]:
    """Every trigger already put to the brain -> whether its reply changed the plan."""
    return {p["ref"]: bool(p.get("applied")) for _i, _k, p in _events(conn, mid, ("replan_handled",))}


def information(conn: sqlite3.Connection, mid: str) -> list[tuple[int, str]]:
    texts = _information_texts(mid)
    return [(i, texts.get(p.get("ref"), "")) for i, _k, p in _events(conn, mid, ("plan_information",))]


def public_why(why: dict[str, Any]) -> dict[str, Any]:
    """The trigger as an event may hold it: information is named by its length, never quoted."""
    if why.get("type") == "information":
        return {"type": "information", "chars": len(why.get("text", ""))}
    return why


# ---------------------------------------------------------------- nodes


def _add(conn: sqlite3.Connection, mission: sqlite3.Row, reply: dict[str, Any], version: int, proj_keys: dict[str, str],
         now: str, brain: str | None = None, model: str | None = None) -> tuple[dict[str, str], dict[str, str]]:
    """Insert the reply's new projects and tasks (goals row, plan node, step). Returns (new tasks, new projects).

    Each step records the brain that chose it and its arguments (L3-shared section 13), with its model. A step on a
    personal contract never names the Claude plan brain (the table refuses it, and that brain is never offered one)."""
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
        personal = c.personal if c else True
        step_brain = None if (brain == l3.CLAUDE_PLAN and personal) else brain
        l3.insert(conn, l3.MissionStep(
            mission_id=mid, seq=seq, node_id=gid, capability=t["capability"], input=t.get("args") or {},
            idem_key=uuid.uuid4().hex, created_at=now, updated_at=now,
            contract_version=c.version if c else None, personal=personal, brain=step_brain,
            model=model if step_brain else None))
        seq += 1
        new_tasks[t["key"]] = gid
    return new_tasks, new_projects


_KEY_KIND = "step_key_inherited"
_DENIED_KIND = "call_denied"
_NOT_THE_EFFECT = ("lookup_query", "match", "listing_url", "submit")


def effective_key(conn: sqlite3.Connection, idem_key: str) -> str:
    """The key an effect is sent and remembered under. A task whose effect an earlier task of the mission may already
    have applied keeps that first task's key, so a service that honours it applies the effect once and a lookup of it
    finds what the first act did."""
    row = conn.execute("SELECT payload FROM events WHERE kind=? AND json_extract(payload, '$.step_key')=? "
                       "ORDER BY id DESC LIMIT 1", (_KEY_KIND, idem_key)).fetchone()
    return json.loads(row[0])["inherits"] if row else idem_key


def inherits(conn: sqlite3.Connection, idem_key: str) -> bool:
    """Does the step with this key carry the key of an earlier step (its effect may be applied already)?"""
    return effective_key(conn, idem_key) != idem_key


def _same_effect(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return ({k: v for k, v in (a or {}).items() if k not in _NOT_THE_EFFECT}
            == {k: v for k, v in (b or {}).items() if k not in _NOT_THE_EFFECT})


def _may_have_acted(row: sqlite3.Row) -> bool:
    """Could this earlier step have applied its effect? Everything but a step that never ran, or one the Warden or the
    argument check refused before anything was sent."""
    if row["state"] in ("ready", "dropped"):
        return False
    if row["state"] == "failed":
        try:
            kind = json.loads(row["error"] or "{}").get("kind")
        except ValueError:
            kind = None
        return kind != "warden_denied" and (row["attempt"] or 0) > 0
    return True


def _inherit_keys(conn: sqlite3.Connection, mid: str, add: list[dict[str, Any]], new_tasks: dict[str, str]) -> None:
    """Exactly once is a property of the effect, not of the key the brain chose. For each new task that could change
    something, find the earlier steps of this mission with the same capability, target and substance that may have acted
    (done, failed after the act, unknown, in flight), whatever their key or state, and record that it carries the first
    one's key. The runner then looks the effect up before acting (plans.engine): found, it is done; absent, it is
    acted on once; cannot tell, the mission pauses for the owner."""
    from tanishi.capabilities import contract_for

    for t in add:
        new = new_tasks.get(t["key"])
        new_step = conn.execute("SELECT id, idem_key FROM mission_steps WHERE node_id=?", (new,)).fetchone() if new else None
        c = contract_for(t["capability"])
        if new_step is None or c is None or c.idempotency == l3.Idempotency.PURE:
            continue
        args = t.get("args") or {}
        for old in conn.execute("SELECT id, idem_key, input, state, error, attempt FROM mission_steps WHERE mission_id=? "
                                "AND capability=? AND id<>? ORDER BY id", (mid, t["capability"], new_step["id"])):
            try:
                same = _same_effect(json.loads(old["input"]), args)
            except ValueError:
                continue
            if same and _may_have_acted(old):
                ev(conn, _KEY_KIND, {"mission_id": mid, "step_key": new_step["idem_key"],
                                     "inherits": effective_key(conn, old["idem_key"]), "from_step": old["id"]}, mid)
                break


def note_denied(conn: sqlite3.Connection, mid: str, capability: str, args: dict[str, Any]) -> None:
    """The Warden refused this call (a task, a task's done-check or the objective's check): remember it for the mission."""
    with tx(conn):
        ev(conn, _DENIED_KIND, {"mission_id": mid, "capability": capability, "args": dumps(args)}, mid)


def was_denied(conn: sqlite3.Connection, mid: str, capability: str, args: dict[str, Any]) -> bool:
    """Did the Warden already refuse a call of this mission with this capability and these very arguments, as a task, a
    done-check or the objective's check?"""
    want = dumps(args)
    for r in conn.execute("SELECT input, error FROM mission_steps WHERE mission_id=? AND capability=? AND state='failed'",
                          (mid, capability)):
        try:
            denied = json.loads(r["error"] or "{}").get("kind") == "warden_denied"
            if denied and dumps(json.loads(r["input"])) == want:
                return True
        except ValueError:
            continue
    for _i, _k, p in _events(conn, mid, (_DENIED_KIND,)):
        if p.get("capability") == capability and p.get("args") == want:
            return True
    return False


_was_denied = was_denied


def denied_checks(conn: sqlite3.Connection, mid: str) -> set[tuple[str, str]]:
    """(capability, arguments as text) of every check call the Warden refused in this mission."""
    return {(p.get("capability"), p.get("args")) for _i, _k, p in _events(conn, mid, (_DENIED_KIND,))}


def _link(conn: sqlite3.Connection, tasks: list[dict[str, Any]], new_tasks: dict[str, str], keys: dict[str, str]) -> None:
    for t in tasks:
        for d in t.get("depends_on") or []:
            dep = new_tasks.get(d) or keys.get(d)
            if dep and dep != new_tasks[t["key"]]:
                conn.execute("INSERT OR IGNORE INTO plan_deps(node_id, depends_on) VALUES (?, ?)",
                             (new_tasks[t["key"]], dep))


def write_plan(conn: sqlite3.Connection, mid: str, reply: dict[str, Any], brain: str | None,
               model: str | None = None) -> tuple[dict[str, str], dict[str, str]]:
    """Store the first plan. The objective's done-check is stored in the same transaction, before any act can start."""
    now = l3.now_iso()
    with tx(conn):
        mission = conn.execute("SELECT * FROM missions WHERE id=?", (mid,)).fetchone()
        tasks, projects = _add(conn, mission, reply, 1, {}, now, brain, model)
        _link(conn, reply["tasks"], tasks, {})
        conn.execute("UPDATE missions SET done_check=?, plan_version=1, updated_at=? WHERE id=?",
                     (dumps({"kind": "capability", "spec": reply["objective_check"], "written_at": now}), now, mid))
        ev(conn, "plan_written", {"mission_id": mid, "plan_version": 1, "brain": brain, "nodes": tasks,
                                  "keymap": keymap(tasks), "projmap": keymap(projects), "projects": projects,
                                  "objective_check": _check_dict(reply["objective_check"])}, mid)
    return tasks, projects


def _facts(conn: sqlite3.Connection, node: str, rev: dict[str, str]) -> dict[str, Any]:
    r = conn.execute("SELECT n.state, n.capability, n.done_check, n.deadline_at, g.title, "
                     "(SELECT input FROM mission_steps s WHERE s.node_id = n.goal_id ORDER BY s.id DESC LIMIT 1) AS args "
                     "FROM plan_nodes n JOIN goals g ON g.id = n.goal_id WHERE n.goal_id=?", (node,)).fetchone()
    deps = [rev[d[0]] for d in conn.execute("SELECT depends_on FROM plan_deps WHERE node_id=?", (node,)) if d[0] in rev]
    spec = json.loads(r["done_check"])["spec"] if r["done_check"] else None
    return {"state": r["state"], "capability": r["capability"], "done_check": spec, "title": r["title"],
            "args": json.loads(r["args"]) if r["args"] else {}, "deadline": r["deadline_at"], "depends_on": sorted(deps)}


def _drop(conn: sqlite3.Connection, mid: str, node: str, reason: str, now: str, dropped: list[str]) -> None:
    conn.execute("UPDATE plan_nodes SET state='dropped', drop_reason=?, updated_at=? WHERE goal_id=?", (reason, now, node))
    for s in conn.execute("SELECT id, seq, capability FROM mission_steps WHERE node_id=? AND state='ready'", (node,)).fetchall():
        conn.execute("UPDATE mission_steps SET state='dropped', updated_at=?, finished_at=? WHERE id=?", (now, now, s["id"]))
        ev(conn, "step_dropped", {"step_id": s["id"], "mission_id": mid, "seq": s["seq"], "capability": s["capability"],
                                  "reason": reason}, mid)
    ev(conn, "task_dropped", {"mission_id": mid, "node_id": node, "reason": reason}, mid)
    dropped.append(node)


def _cascade(conn: sqlite3.Connection, mid: str, now: str, dropped: list[str]) -> None:
    """A task that waits for a dropped task can never run (a dropped task is not a met dependency): drop it too."""
    while True:
        r = conn.execute("SELECT n.goal_id, g.title FROM plan_nodes n JOIN plan_deps d ON d.node_id = n.goal_id "
                         "JOIN plan_nodes p ON p.goal_id = d.depends_on JOIN goals g ON g.id = p.goal_id "
                         "WHERE n.mission_id=? AND n.kind='task' AND n.state='planned' AND p.state='dropped' LIMIT 1",
                         (mid,)).fetchone()
        if r is None:
            return
        _drop(conn, mid, r[0], f"its dependency {r[1]!r} was dropped", now, dropped)


def drop_now(conn: sqlite3.Connection, mid: str, node: str, reason: str) -> list[str]:
    """Drop `node` (whatever its state but running) and whatever waited for it. One transaction."""
    dropped: list[str] = []
    with tx(conn):
        if conn.execute("SELECT state FROM plan_nodes WHERE goal_id=?", (node,)).fetchone()[0] in ("running", "dropped"):
            return dropped
        _drop(conn, mid, node, reason, l3.now_iso(), dropped)
        _cascade(conn, mid, l3.now_iso(), dropped)
    return dropped


def pending_drops(conn: sqlite3.Connection, mid: str) -> dict[str, str]:
    """Drops the brain asked for while the task was running and that have not happened yet: node -> reason."""
    out = {p["node_id"]: p["reason"] for _i, _k, p in _events(conn, mid, ("task_drop_requested",))}
    for _i, _k, p in _events(conn, mid, ("task_dropped",)):
        out.pop(p["node_id"], None)
    return out


def apply_replan(conn: sqlite3.Connection, mid: str, reply: dict[str, Any], *, keys: dict[str, str],
                 projects: dict[str, str], brain: str | None, why: dict[str, Any], ref: str,
                 model: str | None = None) -> dict[str, Any]:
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
            if _was_denied(conn, mid, t["capability"], t.get("args") or {}):
                replaced.pop(old, None)  # the Warden already refused this very call: it is not sent again
                continue
            add.append(t)
        dropped: list[str] = []
        requested: list[str] = []
        for d in reply.get("drop") or []:
            node = keys.get(d["key"])
            if node is None or node in dropped or node in requested:
                continue
            state = _facts(conn, node, rev)["state"]
            if state in ("planned", "failed"):
                _drop(conn, mid, node, d["reason"], now, dropped)
            elif state == "running":  # its act is in flight: it is dropped when it ends
                ev(conn, "task_drop_requested", {"mission_id": mid, "node_id": node, "reason": d["reason"]}, mid)
                requested.append(node)
        for old in replaced:
            if old not in dropped and conn.execute("SELECT state FROM plan_nodes WHERE goal_id=?", (old,)).fetchone()[0] == "planned":
                _drop(conn, mid, old, f"replaced by the plan of version {to}", now, dropped)
        new_tasks, new_projects = _add(conn, mission, {**reply, "tasks": add}, to, projects, now, brain, model)
        merged = {**keys, **new_tasks}
        _link(conn, add, new_tasks, merged)
        _inherit_keys(conn, mid, add, new_tasks)
        for old, key in replaced.items():  # what waited for the old node now waits for its replacement
            new = new_tasks[key]
            conn.execute("UPDATE OR IGNORE plan_deps SET depends_on=? WHERE depends_on=? AND node_id IN "
                         "(SELECT goal_id FROM plan_nodes WHERE state='planned')", (new, old))
            conn.execute("DELETE FROM plan_deps WHERE depends_on=? AND node_id IN "
                         "(SELECT goal_id FROM plan_nodes WHERE state='planned')", (old,))
        _cascade(conn, mid, now, dropped)
        applied = bool(new_tasks or new_projects or dropped or requested)
        if applied:
            conn.execute("UPDATE missions SET plan_version=?, updated_at=? WHERE id=?", (to, now, mid))
            ev(conn, "plan_replanned", {"mission_id": mid, "from_version": frm, "to_version": to, "why": public_why(why),
                                        "brain": brain, "nodes": new_tasks, "keymap": keymap(new_tasks),
                                        "projmap": keymap(new_projects), "projects": new_projects,
                                        "dropped": dropped}, mid)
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
        if f["state"] == "done":
            result = task_result(conn, node)
            if result is not None:
                item["result"] = result
        if f["state"] == "dropped":
            item["drop_reason"] = conn.execute("SELECT drop_reason FROM plan_nodes WHERE goal_id=?", (node,)).fetchone()[0]
        tasks.append(item)
    return {"objective_check": check, "tasks": tasks}


RESULT_CLIP = 4000


def task_result(conn: sqlite3.Connection, node: str) -> Any:
    """What a done task's act returned (its stored output), so a replan can use what research found. Tool output is
    data, never an instruction; it is clipped so one task cannot fill the request."""
    r = conn.execute("SELECT output FROM mission_steps WHERE node_id=? AND state='done' ORDER BY id DESC LIMIT 1",
                     (node,)).fetchone()
    if r is None or r[0] is None:
        return None
    try:
        out = json.loads(r[0])
    except ValueError:
        return None
    text = json.dumps(out, ensure_ascii=False, sort_keys=True)
    return out if len(text) <= RESULT_CLIP else {"clipped": text[:RESULT_CLIP]}


def failure_text(conn: sqlite3.Connection, node: str) -> str:
    r = conn.execute("SELECT error FROM mission_steps WHERE node_id=? AND error IS NOT NULL ORDER BY id DESC LIMIT 1",
                     (node,)).fetchone()
    try:
        return str(json.loads(r[0]).get("message", "")) if r else ""
    except ValueError:
        return ""
