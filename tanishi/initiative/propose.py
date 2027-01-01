"""One proposal pass: find needs, write a proposal for each unblocked situation, decide it in the same pass.

A proposal inside policy and budget starts (one `missions` row, origin `proposal`); any other waits for the owner.
Order of writes for one proposal: row (state proposed) and commit, `proposal_made`, then the decision and its
mission in one transaction, then `proposal_decided` (with `mission_id` when started). A pass that finds a proposal
still `proposed` (a crash between the steps) decides it first.
"""
from __future__ import annotations

import fcntl
import json
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from tanishi.core_state import events, l3
from tanishi.core_state.db import migrate, open_db, tanishi_home
from tanishi.initiative.needs import Need, Situation, detect
from tanishi.initiative.policy import RESOURCES, Policy
from tanishi.initiative.timeutil import iso, parse

ACTOR = "l3.f19"
COST_BY_KIND: dict[str, l3.CostEstimate] = {
    "goal": l3.CostEstimate(usd=0.0, tokens=40_000, seconds=1800.0, brain_calls=4),
    "deadline": l3.CostEstimate(usd=0.0, tokens=60_000, seconds=1200.0, brain_calls=5),
    "failed_task": l3.CostEstimate(usd=0.0, tokens=40_000, seconds=900.0, brain_calls=3),
    "dead_letter": l3.CostEstimate(usd=0.0, tokens=20_000, seconds=600.0, brain_calls=2),
    "performance": l3.CostEstimate(usd=0.0, tokens=30_000, seconds=900.0, brain_calls=3),
}


@dataclass
class PassResult:
    made: list[str]
    started: list[str]
    waiting: list[str]


def connect() -> sqlite3.Connection:
    conn = open_db()
    try:
        migrate(conn)
        conn.execute("PRAGMA busy_timeout = 30000")
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def pass_lock() -> Iterator[None]:
    """One pass at a time across processes (a daemon and a `scan` must not both propose the same need)."""
    home = tanishi_home()
    home.mkdir(parents=True, exist_ok=True)
    with open(home / "initiative.lock", "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _cost_of(text: str) -> dict[str, float]:
    try:
        raw = json.loads(text)
    except (TypeError, ValueError):
        raw = {}
    return {r: float(raw.get(r) or 0) for r in RESOURCES} if isinstance(raw, dict) else dict.fromkeys(RESOURCES, 0.0)


def spend_in_window(conn: sqlite3.Connection, at: datetime, policy: Policy) -> dict[str, float]:
    """Summed cost of her started proposals whose decided_at is in (at - window, at]."""
    start = at - timedelta(hours=policy.window_hours)
    total = dict.fromkeys(RESOURCES, 0.0)
    for row in conn.execute("SELECT cost, decided_at FROM proposals WHERE state = 'started'"):
        when = parse(row[1])
        if when is not None and start < when <= at:
            for r, v in _cost_of(row[0]).items():
                total[r] += v
    return total


def fits_budget(conn: sqlite3.Connection, at: datetime, cost: l3.CostEstimate, policy: Policy) -> bool:
    spent = spend_in_window(conn, at, policy)
    mine = {"usd": cost.usd, "tokens": cost.tokens, "seconds": cost.seconds}
    return all(spent[r] + mine[r] <= cap for r, cap in policy.caps.items())


def _merge(sit: Situation) -> tuple[str, list[dict], list[str], list[int], str | None, float, str, str]:
    top = sit.needs[0]
    evidence: list[dict] = []
    seen: set[tuple[str, str]] = set()
    caps: set[str] = set()
    letters: list[int] = []
    goal_id = None
    for n in sit.needs:
        for it in n.evidence:
            key = (it["kind"], str(it["ref"]))
            if key not in seen:
                seen.add(key)
                evidence.append(it)
        caps.update(n.capabilities)
        letters.extend(n.dead_letters)
        goal_id = goal_id or n.goal_id
    value = max(n.value for n in sit.needs)
    basis = top.basis if len(sit.needs) == 1 else top.basis + f" (same situation also holds {len(sit.needs) - 1} more need(s))"
    objective = top.objective
    return objective, evidence, sorted(caps), letters, goal_id, value, basis, top.kind


def _emit_made(p: l3.Proposal, caps: list[str]) -> None:
    payload = p.to_payload()
    payload["capabilities"] = caps
    events.emit(l3.EventKind.PROPOSAL_MADE.value, payload, actor=ACTOR)


def _decide(conn: sqlite3.Connection, pid: str, caps: list[str], letters: list[int], goal_id: str | None,
            policy: Policy, trigger: str) -> str:
    """Decide proposal `pid` now. Returns its new state."""
    row = conn.execute("SELECT * FROM proposals WHERE id = ?", (pid,)).fetchone()
    prop = l3.Proposal.from_row(row)
    at = datetime.now(UTC)
    in_policy = bool(caps) and all(c in policy.allowed_capabilities for c in caps)
    in_budget = fits_budget(conn, at, prop.cost, policy)
    start = in_policy and in_budget
    stamp = iso(at)
    if in_policy and in_budget:
        reason = f"inside policy and budget (found by a {trigger} pass)"
    elif not in_policy:
        outside = sorted(c for c in caps if c not in policy.allowed_capabilities) or ["(none listed)"]
        reason = "waits for the owner: capability outside policy: " + ", ".join(outside)
    else:
        reason = "waits for the owner: the budget for this window is used up"
    mission_id = None
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "UPDATE proposals SET in_policy = ?, in_budget = ?, state = ?, decided_by = 'auto', decided_at = ?, "
            "reason = ? WHERE id = ? AND state = 'proposed'",
            (int(in_policy), int(in_budget), "started" if start else "waiting", stamp, reason, pid))
        if start:
            mission_id = uuid.uuid4().hex
            mission = l3.Mission(
                id=mission_id, objective=prop.objective, owner=l3.Owner.TANISHI, origin=l3.MissionOrigin.PROPOSAL,
                created_at=stamp, updated_at=stamp, goal_id=goal_id, proposal_id=pid)
            l3.insert(conn, mission)
            if letters:
                conn.executemany(
                    "UPDATE dead_letters SET resolution = 'proposal', resolved_at = ? "
                    "WHERE id = ? AND resolved_at IS NULL", [(stamp, i) for i in letters])
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    decided = l3.Proposal.from_row(conn.execute("SELECT * FROM proposals WHERE id = ?", (pid,)).fetchone())
    payload = decided.to_payload()
    payload["capabilities"] = caps
    if mission_id:
        payload["mission_id"] = mission_id
    events.emit(l3.EventKind.PROPOSAL_DECIDED.value, payload, actor=ACTOR)
    if mission_id:
        events.emit(l3.EventKind.MISSION_CREATED.value, mission.to_payload(), actor=ACTOR, session_id=mission_id)
    return decided.state.value


def _leftovers(conn: sqlite3.Connection, policy: Policy, trigger: str) -> list[str]:
    """Proposals a crashed pass left in `proposed`: decide them now, so none stays undecided."""
    done: list[str] = []
    for (pid,) in conn.execute("SELECT id FROM proposals WHERE state = 'proposed' ORDER BY created_at").fetchall():
        caps: list[str] | None = None
        for (payload,) in conn.execute(
                "SELECT payload FROM events WHERE kind = 'proposal_made' AND actor = ? ORDER BY id DESC", (ACTOR,)):
            try:
                data = json.loads(payload)
            except (TypeError, ValueError):
                continue
            if data.get("id") == pid:
                caps = [c for c in data.get("capabilities", []) if isinstance(c, str)]
                break
        if caps is None:
            row = l3.Proposal.from_row(conn.execute("SELECT * FROM proposals WHERE id = ?", (pid,)).fetchone())
            caps = []
            _emit_made(row, caps)
        _decide(conn, pid, caps, [], None, policy, trigger)
        done.append(pid)
    return done


def run_pass(policy: Policy, trigger: str) -> PassResult:
    """One pass over the Core State. Every proposal it makes is decided before it returns."""
    result = PassResult([], [], [])
    with pass_lock():
        conn = connect()
        try:
            conn.row_factory = sqlite3.Row
            _leftovers(conn, policy, trigger)
            now = datetime.now(UTC)
            for sit in detect(conn, policy, now):
                objective, evidence, caps, letters, goal_id, value, basis, kind = _merge(sit)
                pid = uuid.uuid4().hex
                prop = l3.Proposal(
                    id=pid, source=l3.ProposalSource(kind), objective=objective, evidence=evidence,
                    expected_value=value, value_basis=basis, cost=COST_BY_KIND[kind], in_policy=False,
                    in_budget=False, created_at=iso(datetime.now(UTC)))
                l3.insert(conn, prop)
                conn.commit()
                _emit_made(prop, caps)
                state = _decide(conn, pid, caps, letters, goal_id, policy, trigger)
                result.made.append(pid)
                (result.started if state == "started" else result.waiting).append(pid)
        finally:
            conn.close()
    return result
