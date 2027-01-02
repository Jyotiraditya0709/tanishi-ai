"""What counts as a need (docs/contracts/F19.md), found by reading the Core State. Read only.

Rows that belong together are one situation: a union-find over goal, mission, step, dead-letter and
measurement-series nodes. A proposal is about one situation, so one situation gets at most one open proposal.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from tanishi.initiative.policy import Policy
from tanishi.initiative.timeutil import parse

PRIORITY = ("dead_letter", "failed_task", "deadline", "goal", "performance")
OPEN_MISSION = ("pending", "running", "paused")
HIGHER_BETTER_UNITS = {"ratio", "score"}
LOWER_BETTER_UNITS = {"ms", "s", "usd", "tokens"}
HIGHER_BETTER_METRICS = {"success_rate", "score", "verified_missions", "throughput_per_hour"}
LOWER_BETTER_METRICS = {"latency_ms", "cost_usd", "tokens", "interventions", "duplicated_effects"}
_CLIP = 120


HELD_PAUSES = ("emergency_stop", "budget")  # decision D42: never a self-started replacement for these


def held_marker(pause_code: str) -> str:
    """A capability no policy allows: the proposal can only wait for the owner, and its reason names the pause."""
    return f"paused:{pause_code}"


@dataclass
class Need:
    kind: str
    nodes: list[str]
    evidence: list[dict[str, Any]]
    capabilities: list[str]
    objective: str
    value: float
    basis: str
    goal_id: str | None = None  # the goal a mission for it should hang under
    dead_letters: list[int] = field(default_factory=list)


@dataclass
class Situation:
    root: str
    needs: list[Need]


class _Union:
    def __init__(self) -> None:
        self.parent: dict[str, str] = {}

    def find(self, x: str) -> str:
        self.parent.setdefault(x, x)
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != root:
            self.parent[x], x = root, self.parent[x]
        return root

    def join(self, a: str, *rest: str) -> None:
        ra = self.find(a)
        for b in rest:
            rb = self.find(b)
            if ra != rb:
                self.parent[rb] = ra


def _clip(text: Any) -> str:
    one = " ".join(str(text or "").split())
    return one[:_CLIP]


def _series_key(r: sqlite3.Row) -> str:
    return json.dumps([r["entry"], r["metric"], r["subject_kind"], r["subject_id"], r["workload"]])


def evidence_node(item: dict[str, Any], series_of: dict[int, str]) -> str | None:
    kind, ref = item.get("kind"), item.get("ref")
    if kind in ("goal", "plan_node"):
        return f"g:{ref}"
    if kind == "mission":
        return f"m:{ref}"
    if kind == "step":
        return f"s:{ref}"
    if kind == "dead_letter":
        return f"d:{ref}"
    if kind == "measurement":
        try:
            return "ser:" + series_of[int(ref)]
        except (KeyError, TypeError, ValueError):
            return f"x:{ref}"
    return None


def _caps(*names: Any) -> list[str]:
    return sorted({n for n in names if isinstance(n, str) and n})


def detect(conn: sqlite3.Connection, policy: Policy, now: datetime) -> list[Situation]:
    """Every unblocked situation that holds at least one need, as of `now`."""
    conn.row_factory = sqlite3.Row
    uf = _Union()
    horizon = now + timedelta(hours=policy.deadline_horizon_hours)
    back24 = now - timedelta(hours=24)
    lookback = now - timedelta(days=policy.lookback_days)

    goals = conn.execute("SELECT id, title, rank, status, created_at FROM goals").fetchall()
    missions = conn.execute(
        "SELECT id, objective, goal_id, proposal_id, state, pause_code, deadline_at, created_at, finished_at "
        "FROM missions"
    ).fetchall()
    steps = conn.execute("SELECT id, mission_id, capability, state FROM mission_steps").fetchall()
    letters = conn.execute(
        "SELECT id, mission_id, step_id, capability, reason_code, resolved_at FROM dead_letters").fetchall()
    nodes = conn.execute(
        "SELECT goal_id, mission_id, capability, state, deadline_at FROM plan_nodes").fetchall()
    meas = conn.execute(
        "SELECT id, ts, entry, metric, value, unit, subject_kind, subject_id, workload, label FROM measurements"
    ).fetchall()
    proposals = conn.execute("SELECT id, evidence, state FROM proposals").fetchall()

    for m in missions:
        if m["goal_id"]:
            uf.join(f"g:{m['goal_id']}", f"m:{m['id']}")
    for s in steps:
        uf.join(f"m:{s['mission_id']}", f"s:{s['id']}")
    for d in letters:
        uf.join(f"m:{d['mission_id']}", f"s:{d['step_id']}", f"d:{d['id']}")
    for n in nodes:
        uf.join(f"m:{n['mission_id']}", f"g:{n['goal_id']}")
    series_of = {r["id"]: _series_key(r) for r in meas}
    for m in missions:
        if m["proposal_id"]:
            uf.join(f"p:{m['proposal_id']}", f"m:{m['id']}")
    blocked_ids: list[str] = []
    for p in proposals:
        if p["state"] == "expired":
            continue
        uf.join(f"p:{p['id']}")
        try:
            items = json.loads(p["evidence"])
        except (TypeError, ValueError):
            items = []
        for it in items if isinstance(items, list) else []:
            if isinstance(it, dict):
                node = evidence_node(it, series_of)
                if node:
                    uf.join(f"p:{p['id']}", node)
        blocked_ids.append(f"p:{p['id']}")

    steps_of: dict[str, list[sqlite3.Row]] = {}
    for s in steps:
        steps_of.setdefault(s["mission_id"], []).append(s)
    nodes_of: dict[str, list[sqlite3.Row]] = {}
    for n in nodes:
        nodes_of.setdefault(n["mission_id"], []).append(n)
    by_goal: dict[str, list[sqlite3.Row]] = {}
    for m in missions:
        if m["goal_id"]:
            by_goal.setdefault(m["goal_id"], []).append(m)

    mission_by_id = {m["id"]: m for m in missions}

    def mission_caps(mid: str) -> list[str]:
        caps = [s["capability"] for s in steps_of.get(mid, []) if s["state"] != "dropped"]
        caps += [n["capability"] for n in nodes_of.get(mid, []) if n["state"] != "dropped"]
        m = mission_by_id.get(mid)
        if m is not None and m["state"] == "paused" and m["pause_code"] in HELD_PAUSES:
            caps.append(held_marker(m["pause_code"]))
        return _caps(*caps) or ["plan"]

    found: list[Need] = []

    # Standing goals.
    for g in goals:
        if g["status"] != "active":
            continue
        mine = by_goal.get(g["id"], [])
        if any(m["state"] in OPEN_MISSION for m in mine):
            continue
        recent_win = False
        for m in mine:
            fin = parse(m["finished_at"])
            if m["state"] == "succeeded" and fin is not None and lookback <= fin <= now + timedelta(days=1):
                recent_win = True
        if recent_win:
            continue
        rank = g["rank"] if isinstance(g["rank"], (int, float)) and g["rank"] == g["rank"] else 0.5
        found.append(Need(
            "goal", [f"g:{g['id']}"], [{"kind": "goal", "ref": g["id"]}], ["plan"],
            f"Make progress on the standing goal: {_clip(g['title']) or g['id']}",
            round(3.0 + 6.0 * min(max(float(rank), 0.0), 1.0), 3),
            "standing goal with no open mission and no success in the look-back window; value 3 plus 6 times its rank",
            goal_id=g["id"]))

    # Deadlines: missions and plan nodes.
    for m in missions:
        if m["state"] not in OPEN_MISSION:
            continue
        dl = parse(m["deadline_at"])
        if dl is None or not (back24 <= dl <= horizon):
            continue
        left = (dl - now).total_seconds() / 3600.0
        span = max(policy.deadline_horizon_hours, 1.0)
        urgency = 1.0 - min(max(left, 0.0), span) / span
        found.append(Need(
            "deadline", [f"m:{m['id']}"], [{"kind": "mission", "ref": m["id"]}], mission_caps(m["id"]),
            f"Meet the deadline of mission: {_clip(m['objective'])}",
            round(5.0 + 5.0 * urgency, 3),
            f"open mission whose deadline is {left:.1f} hours away; value 5 plus 5 times how close it is",
            goal_id=m["goal_id"]))
    for n in nodes:
        if n["state"] not in ("planned", "running"):
            continue
        dl = parse(n["deadline_at"])
        if dl is None or not (back24 <= dl <= horizon):
            continue
        found.append(Need(
            "deadline", [f"g:{n['goal_id']}", f"m:{n['mission_id']}"],
            [{"kind": "plan_node", "ref": n["goal_id"]}], _caps(n["capability"]) or ["plan"],
            f"Meet the deadline of plan task {n['goal_id']}", 6.0,
            "open plan node whose deadline falls inside the horizon; flat value 6"))

    # Failed tasks.
    for m in missions:
        if m["state"] != "failed":
            continue
        fin = parse(m["finished_at"])
        if fin is None or not (lookback <= fin <= now + timedelta(days=1)):
            continue
        created = parse(m["created_at"])
        later = [o for o in by_goal.get(m["goal_id"] or "", []) if o["id"] != m["id"]
                 and o["state"] in (*OPEN_MISSION, "succeeded")
                 and (parse(o["created_at"]) or datetime.min.replace(tzinfo=UTC)) > (created or fin)]
        if later:
            continue
        failed_steps = [s for s in steps_of.get(m["id"], []) if s["state"] == "failed"]
        ev = [{"kind": "mission", "ref": m["id"]}] + [{"kind": "step", "ref": s["id"]} for s in failed_steps[:3]]
        found.append(Need(
            "failed_task", [f"m:{m['id']}"], ev,
            _caps(*mission_caps(m["id"]), *[s["capability"] for s in failed_steps]),
            f"Retry or repair the failed mission: {_clip(m['objective'])}", 7.0,
            "mission failed inside the look-back window and nothing later covers its goal; flat value 7",
            goal_id=m["goal_id"]))

    # Dead letters.
    for d in letters:
        if d["resolved_at"] is not None:
            continue
        found.append(Need(
            "dead_letter", [f"d:{d['id']}"], [{"kind": "dead_letter", "ref": d["id"]}], _caps(d["capability"]),
            f"Resolve the dead letter on capability {d['capability']} ({_clip(d['reason_code'])})", 6.5,
            "unresolved dead letter: a step reached failed and nothing has dealt with it; flat value 6.5",
            dead_letters=[d["id"]]))

    found.extend(_performance(meas, policy, now))

    groups: dict[str, list[Need]] = {}
    for need in found:
        uf.join(need.nodes[0], *need.nodes[1:])
    blocked = {uf.find(b) for b in blocked_ids}
    for need in found:
        root = uf.find(need.nodes[0])
        if root in blocked:
            continue
        groups.setdefault(root, []).append(need)
    out = [Situation(root, sorted(ns, key=lambda n: PRIORITY.index(n.kind))) for root, ns in groups.items()]
    out.sort(key=lambda s: -max(n.value for n in s.needs))
    return out


def _performance(meas: list[sqlite3.Row], policy: Policy, now: datetime) -> list[Need]:
    recent_from = now - timedelta(days=7)
    earlier_from = now - timedelta(days=28)
    series: dict[str, list[tuple[datetime, sqlite3.Row]]] = {}
    for r in meas:
        if r["label"] != "real":
            continue
        ts = parse(r["ts"])
        if ts is None or ts > now or ts <= earlier_from:
            continue
        series.setdefault(_series_key(r), []).append((ts, r))
    needs: list[Need] = []
    for key, rows in series.items():
        recent = sorted((x for x in rows if x[0] > recent_from), key=lambda x: x[0])
        earlier = sorted((x for x in rows if x[0] <= recent_from), key=lambda x: x[0])
        if len(recent) < 3 or len(earlier) < 3:
            continue
        unit, metric = recent[-1][1]["unit"], recent[-1][1]["metric"]
        if unit in HIGHER_BETTER_UNITS or (unit not in LOWER_BETTER_UNITS and metric in HIGHER_BETTER_METRICS):
            sign = 1.0
        elif unit in LOWER_BETTER_UNITS or metric in LOWER_BETTER_METRICS:
            sign = -1.0
        else:
            continue
        mr = sum(x[1]["value"] for x in recent) / len(recent)
        me = sum(x[1]["value"] for x in earlier) / len(earlier)
        worse = (me - mr) * sign  # positive when the recent mean is worse
        rel = worse / max(abs(me), 1e-12)
        if not rel > policy.performance_drop:
            continue
        r0 = recent[-1][1]
        needs.append(Need(
            "performance", ["ser:" + key],
            [{"kind": "measurement", "ref": r0["id"]}, {"kind": "measurement", "ref": earlier[-1][1]["id"]}],
            ["research"],
            f"Investigate the drop in {r0['metric']} for {r0['entry']} ({_clip(r0['workload'] or r0['subject_id'])})",
            round(4.0 + min(rel, 1.0) * 5.0, 3),
            f"{r0['metric']} got worse by {rel * 100:.1f} percent (recent mean {mr:.4g}, earlier mean {me:.4g}); "
            "value 4 plus 5 times the relative drop, capped"))
    return needs


def evidence_capabilities(conn: sqlite3.Connection, evidence: list[dict[str, Any]]) -> tuple[list[str], list[int], str | None]:
    """(capabilities, open dead-letter ids, goal id) recomputed from what a proposal cites.

    Used to finish a proposal a killed pass left undecided, when its `proposal_made` event never got written.
    """
    caps: set[str] = set()
    letters: list[int] = []
    goal_id: str | None = None

    def of_mission(mid: Any) -> None:
        nonlocal goal_id
        m = conn.execute("SELECT goal_id, state, pause_code FROM missions WHERE id = ?", (mid,)).fetchone()
        found = [r[0] for r in conn.execute("SELECT capability FROM mission_steps WHERE mission_id = ? "
                                            "AND state <> 'dropped'", (mid,))]
        found += [r[0] for r in conn.execute("SELECT capability FROM plan_nodes WHERE mission_id = ? "
                                             "AND state <> 'dropped'", (mid,))]
        if m is not None:
            goal_id = goal_id or m[0]
            if m[1] == "paused" and m[2] in HELD_PAUSES:
                found.append(held_marker(m[2]))
        caps.update(_caps(*found) or ["plan"])

    for it in evidence:
        kind, ref = it.get("kind"), it.get("ref")
        if kind == "dead_letter":
            r = conn.execute("SELECT capability, resolved_at FROM dead_letters WHERE id = ?", (ref,)).fetchone()
            if r is not None:
                caps.add(r[0])
                if r[1] is None:
                    letters.append(int(ref))
        elif kind == "step":
            r = conn.execute("SELECT capability FROM mission_steps WHERE id = ?", (ref,)).fetchone()
            if r is not None:
                caps.add(r[0])
        elif kind == "mission":
            of_mission(ref)
        elif kind in ("goal", "plan_node"):
            p = conn.execute("SELECT mission_id, capability FROM plan_nodes WHERE goal_id = ?", (ref,)).fetchone()
            if p is not None:
                caps.add(p[1] or "plan")
            elif kind == "goal":
                caps.add("plan")
                goal_id = goal_id or str(ref)
        elif kind == "measurement":
            caps.add("research")
    return sorted(caps), letters, goal_id
