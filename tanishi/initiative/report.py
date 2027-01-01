"""The weekly report: what happened in a window, read from the event log and the tables."""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from tanishi.core_state import events
from tanishi.initiative.needs import OPEN_MISSION  # noqa: F401 - documents which states are "open"
from tanishi.initiative.policy import RESOURCES
from tanishi.initiative.propose import _cost_of, connect
from tanishi.initiative.timeutil import iso, parse

SCHEMA = "tanishi.weekly_report/v1"


def _in(ts: Any, since: datetime, until: datetime) -> bool:
    t = parse(ts)
    return t is not None and since <= t < until


def build(since: datetime, until: datetime, since_text: str | None = None, until_text: str | None = None) -> dict:
    conn = connect()
    try:
        conn.row_factory = sqlite3.Row
        ok, _ = events.verify_chain(conn)
        ev_rows = [r for r in conn.execute("SELECT id, ts, kind FROM events ORDER BY id") if _in(r["ts"], since, until)]
        by_kind: dict[str, int] = {}
        for r in ev_rows:
            by_kind[r["kind"]] = by_kind.get(r["kind"], 0) + 1
        props = [r for r in conn.execute("SELECT id, source, cost, state, created_at FROM proposals ORDER BY created_at, id")
                 if _in(r["created_at"], since, until)]
        by_source: dict[str, int] = {}
        spend = dict.fromkeys(RESOURCES, 0.0)
        for p in props:
            by_source[p["source"]] = by_source.get(p["source"], 0) + 1
            if p["state"] == "started":
                for k, v in _cost_of(p["cost"]).items():
                    spend[k] += v
        miss = [r for r in conn.execute("SELECT id, state, origin, created_at FROM missions ORDER BY created_at, id")
                if _in(r["created_at"], since, until)]
        m_state: dict[str, int] = {}
        for m in miss:
            m_state[m["state"]] = m_state.get(m["state"], 0) + 1
        letters = conn.execute("SELECT created_at, resolved_at FROM dead_letters").fetchall()
        new = sum(1 for d in letters if _in(d["created_at"], since, until))
        open_at = 0
        for d in letters:
            made = parse(d["created_at"])
            res = parse(d["resolved_at"]) if d["resolved_at"] is not None else None
            if made is not None and made < until and (d["resolved_at"] is None or res is None or res >= until):
                open_at += 1
        started = [p["id"] for p in props if p["state"] == "started"]
        waiting = [p["id"] for p in props if p["state"] == "waiting"]
        report = {
            "schema": SCHEMA,
            "since": since_text or iso(since),
            "until": until_text or iso(until),
            "events": {"count": len(ev_rows), "first_id": ev_rows[0]["id"] if ev_rows else None,
                       "last_id": ev_rows[-1]["id"] if ev_rows else None, "by_kind": by_kind},
            "chain_ok": bool(ok),
            "proposals": {"created": [p["id"] for p in props], "started": started, "waiting": waiting,
                          "by_source": by_source},
            "missions": {"created": len(miss), "by_state": m_state,
                         "started_from_proposals": [m["id"] for m in miss if m["origin"] == "proposal"]},
            "dead_letters": {"new": new, "open_at_until": open_at},
            "spend_estimate": {"usd": spend["usd"], "tokens": int(spend["tokens"]), "seconds": spend["seconds"]},
        }
    finally:
        conn.close()
    report["text"] = _text(report)
    return report


def _text(r: dict) -> str:
    ev, pr, mi, dl, sp = r["events"], r["proposals"], r["missions"], r["dead_letters"], r["spend_estimate"]
    lines = [
        f"Report for {r['since']} up to {r['until']}.",
        f"{ev['count']} events were logged; the event log {'checks out' if r['chain_ok'] else 'FAILS its chain check'}.",
        f"I made {len(pr['created'])} proposals: {len(pr['started'])} started on their own, "
        f"{len(pr['waiting'])} are waiting for you.",
        f"{mi['created']} missions were created, {len(mi['started_from_proposals'])} of them from my proposals.",
        f"{dl['new']} new dead letters; {dl['open_at_until']} were still open at the end.",
        f"Estimated spend of what I started: {sp['tokens']} tokens, {sp['seconds']:.0f} seconds, ${sp['usd']:.2f}.",
    ]
    return "\n".join(lines)


def write(report: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)
