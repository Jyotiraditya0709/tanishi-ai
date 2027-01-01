"""The honest stop (F13): what a mission did, what it did not do, and why, read from the stored state.

One item per step, each beginning with the step's name. `did` is exactly the steps whose tool succeeded and was
verified (`done`); `not_done` is every other step. Nothing here is written by the runner's memory of what it meant
to do: every word comes from `mission_steps`, `dead_letters` and the plan's dependencies.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from tanishi.core_state import l3

# How a cap is named in a report, so the words a reader looks for ("token", "money", "time", "attempt") are there.
RESOURCE_WORDS = {"tokens": "tokens", "usd": "usd (money, cost)", "seconds": "seconds (time)",
                  "attempts": "attempts", "brain_calls": "brain calls"}


def _error(text: str | None) -> dict[str, Any]:
    try:
        d = json.loads(text) if text else {}
    except ValueError:
        d = {}
    return d if isinstance(d, dict) else {}


def step_graph(conn: sqlite3.Connection, mission_id: str) -> dict[int, tuple[str, list[int]]]:
    """{step id: (state, ids of the steps it waits for)}. A step with a plan node waits for the nodes it depends on;
    one without waits for every lower seq (F12)."""
    steps = conn.execute("SELECT id, seq, node_id, state FROM mission_steps WHERE mission_id = ? ORDER BY seq",
                         (mission_id,)).fetchall()
    by_node = {r["node_id"]: r["id"] for r in steps if r["node_id"]}
    graph: dict[int, tuple[str, list[int]]] = {}
    for r in steps:
        if r["node_id"]:
            rows = conn.execute("SELECT depends_on FROM plan_deps WHERE node_id = ?", (r["node_id"],)).fetchall()
            deps = [by_node[d["depends_on"]] for d in rows if d["depends_on"] in by_node]
        else:
            deps = [o["id"] for o in steps if o["seq"] < r["seq"]]
        graph[r["id"]] = (r["state"], deps)
    return graph


def build_report(conn: sqlite3.Connection, mission_id: str) -> l3.MissionReport:
    steps = conn.execute(
        "SELECT s.id, s.seq, s.node_id, s.state, s.error, s.attempt, g.title FROM mission_steps s "
        "LEFT JOIN goals g ON g.id = s.node_id WHERE s.mission_id = ? ORDER BY s.seq", (mission_id,)).fetchall()
    name = {r["id"]: (r["title"] or f"step{r['seq']}") for r in steps}
    by_node = {r["node_id"]: r["id"] for r in steps if r["node_id"]}
    deps: dict[int, list[int]] = {}
    for r in steps:
        if r["node_id"]:
            rows = conn.execute("SELECT depends_on FROM plan_deps WHERE node_id = ?", (r["node_id"],)).fetchall()
            deps[r["id"]] = [by_node[d["depends_on"]] for d in rows if d["depends_on"] in by_node]
        else:
            deps[r["id"]] = [o["id"] for o in steps if o["seq"] < r["seq"]]
    dead = {d["step_id"]: d for d in conn.execute(
        "SELECT step_id, reason_code, reason, attempts FROM dead_letters WHERE mission_id = ?", (mission_id,))}
    state = {r["id"]: r["state"] for r in steps}

    did: list[str] = []
    not_done: list[str] = []
    roots: list[str] = []
    for r in steps:
        sid, n, st = r["id"], name[r["id"]], r["state"]
        if st == "done":
            did.append(f"{n}: done and verified")
            continue
        waits = [name[d] for d in deps[sid] if state[d] != "done"]
        err = _error(r["error"])
        if st == "failed":
            d = dead.get(sid)
            if d is not None and d["reason_code"] == "budget":
                item = f"{n}: not run, a cap stopped it: {d['reason']}"
            elif d is not None and d["reason_code"] == "retries_exhausted":
                item = f"{n}: dead-lettered after {d['attempts']} attempts (retries used up): {d['reason']}"
            elif d is not None:
                item = f"{n}: dead-lettered ({d['reason_code']}) after {d['attempts']} attempts: {d['reason']}"
            else:
                item = f"{n}: failed: {err.get('message', 'no reason recorded')}"
            roots.append(item)
        elif st == "dropped" and err.get("kind") == "budget":
            item = f"{n}: {err.get('message', 'not run: a cap stopped it')}"
            roots.append(item)
        elif st == "paused" and err.get("kind") == "needs_approval":
            item = f"{n}: waiting for the owner's approval; it has not been called"
            roots.append(item)
        elif st == "paused":
            item = f"{n}: outcome unknown, it may have happened and cannot be looked up; the owner is needed"
            roots.append(item)
        elif st in ("claimed", "intent", "unknown"):
            item = f"{n}: outcome unknown, it may have happened (stuck or still being looked up)"
            roots.append(item)
        elif waits:
            item = f"{n}: not run, it waited on {', '.join(waits)}"
        else:
            item = f"{n}: not run yet"
        not_done.append(item)
    why = "; ".join(roots) if roots else ("; ".join(not_done) if not_done else "")
    return l3.MissionReport(did=tuple(did), not_done=tuple(not_done), why=why)


def report_json(conn: sqlite3.Connection, mission_id: str) -> dict[str, Any]:
    m = conn.execute("SELECT state, pause_reason FROM missions WHERE id = ?", (mission_id,)).fetchone()
    if m is None:
        raise KeyError(f"unknown mission {mission_id}")
    rep = build_report(conn, mission_id)
    why = rep.why
    if m["state"] != "succeeded" and not why:
        why = m["pause_reason"] or f"the mission is {m['state']}"
    return {"mission_id": mission_id, "state": m["state"], "did": list(rep.did), "not_done": list(rep.not_done),
            "why": why}
