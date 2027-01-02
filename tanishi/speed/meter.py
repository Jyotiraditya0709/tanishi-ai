"""Write F24's measurement rows (L3-shared.md, section 11) from what the runner saw.

One row per brain call (latency, with the token counts exactly as the brain returned them), and two per mission
attempt (latency and cost). Each row has a `measurement` event, whose id goes in `event_id`.
"""
from __future__ import annotations

import dataclasses
import json
import uuid
from typing import Any

from tanishi.capabilities import store
from tanishi.core_state import events, l3
from tanishi.speed.runner import MissionRun

ENTRY = "F24"
ACTOR = "l3.f24"


def mission_latency_ms(run: MissionRun) -> float | None:
    """From the first brain or tool request of the mission to the end of its submit."""
    if not run.calls and not run.tools:
        return None
    end = run.t_submit_end
    if end is None:  # no submit ran: the last thing that happened
        end = run.t_last
    return max(0.0, (end - run.t_first) * 1000.0)


def _rows(runs: list[MissionRun], *, arm: str, seed: int, label: str, workload: str) -> list[l3.Measurement]:
    base: dict[str, Any] = {"entry": ENTRY, "label": l3.MeasurementLabel(label), "workload": workload,
                            "arm": arm, "seed": seed}
    out: list[l3.Measurement] = []
    for run in runs:
        mid = run.mission.id
        for c in run.calls:
            out.append(l3.Measurement(
                ts=l3.now_iso(), metric="latency_ms", value=(c.t_end - c.t_start) * 1000.0, unit="ms",
                subject_kind="call", subject_id=uuid.uuid4().hex, brain=l3.CLAUDE_PLAN,
                meta={"mission_id": mid, "model": c.model, "input_tokens": c.usage.input_tokens,
                      "cache_creation_input_tokens": c.usage.cache_creation_input_tokens,
                      "cache_read_input_tokens": c.usage.cache_read_input_tokens,
                      "output_tokens": c.usage.output_tokens}, **base))
        lat = mission_latency_ms(run)
        if lat is not None:
            out.append(l3.Measurement(ts=l3.now_iso(), metric="latency_ms", value=lat, unit="ms",
                                      subject_kind="mission", subject_id=mid,
                                      meta={"brain_calls": len(run.calls), "tool_calls": len(run.tools)}, **base))
        if True:  # a mission that never reached the brain still has a cost row, 0
            out.append(l3.Measurement(ts=l3.now_iso(), metric="cost_usd", value=run.cost_usd, unit="usd",
                                      subject_kind="mission", subject_id=mid, **base))
    return out


def write(runs: list[MissionRun], *, arm: str, seed: int, label: str, workload: str) -> int:
    """Emit each row's event, then insert the row with that event's id. Returns the number of rows."""
    rows = _rows(runs, arm=arm, seed=seed, label=label, workload=workload)
    stamped = []
    for r in rows:  # every event first: emit() takes the database's write lock itself
        mission = r.meta.get("mission_id") if r.subject_kind == "call" else r.subject_id
        stamped.append(_with_event(r, events.emit("measurement", r.to_payload(), actor=ACTOR, session_id=mission)))
    conn = store.connect()
    try:
        for r in stamped:
            l3.insert(conn, r)
        conn.commit()
    finally:
        conn.close()
    return len(stamped)


def _with_event(r: l3.Measurement, event_id: int) -> l3.Measurement:
    return dataclasses.replace(r, event_id=event_id)


_ORIGIN = {"heldout": l3.MissionOrigin.HELDOUT, "rehearsal": l3.MissionOrigin.REHEARSAL}


def ensure_missions(missions: list, *, label: str) -> None:
    """One `missions` row per workload mission, because `capability_calls.mission_id` refers to it. Only the
    columns F12 needs to read it are set; an existing row is left alone."""
    now = l3.now_iso()
    conn = store.connect()
    try:
        for m in missions:
            if l3.get(conn, l3.Mission, m.id) is None:
                l3.insert(conn, l3.Mission(id=m.id, objective=m.objective, owner=l3.Owner.TANISHI,
                                           origin=_ORIGIN.get(label, l3.MissionOrigin.TEST), created_at=now,
                                           updated_at=now, state=l3.MissionState.RUNNING, started_at=now))
        conn.commit()
    finally:
        conn.close()


def finish_mission(run: MissionRun) -> None:
    """Move the mission to a terminal state and say so: `succeeded` only when its one delivery was confirmed by the
    tool's verify step, `failed` otherwise, with the reason. Emits a `mission_state` event."""
    if run.effect_ok:
        to, reason, report = l3.MissionState.SUCCEEDED, "delivered and verified", None
    else:
        why = run.error or ("the delivery was not confirmed" if run.effect_attempted else "no delivery was made")
        to, reason = l3.MissionState.FAILED, why
        report = l3.MissionReport(did=tuple(t.tool for t in run.tools), not_done=("deliver",), why=why)
    now = l3.now_iso()
    events.emit("mission_state", {"mission_id": run.mission.id, "from": "running", "to": str(to),
                                  "pause_code": None, "reason": reason[:300]}, actor=ACTOR, session_id=run.mission.id)
    conn = store.connect()
    try:
        conn.execute("UPDATE missions SET state = ?, updated_at = ?, finished_at = ?, report = ? WHERE id = ?",
                     (str(to), now, now, None if report is None else json.dumps(dataclasses.asdict(report)),
                      run.mission.id))
        conn.commit()
    finally:
        conn.close()
