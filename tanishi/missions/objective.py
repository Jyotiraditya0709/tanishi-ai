"""`python -m tanishi.missions start`: an objective file becomes a pending mission (F17's entry, docs/contracts/F17.md).

The file is either F16's objective JSON (`title`, `detail`, `deadline`, `commitment`, `origin`, `personal`) or plain
text, one objective in plain words. Planning is the runner's job (`python -m tanishi.missions run`): `start` only
stores the objective through F16 (`plans.store.create_objective`), so the done-check rule of F16 holds there, and
gives the mission its caps (D55).

Personal or not (D53): an objective is personal unless its owner says it is not. A JSON file says it with
`"personal": false`. A plain-text file says it with `--not-personal`, or by being an examiner's sealed objective:
`--origin heldout` (F17.md, "Brain": F17 objectives carry no personal data, so their steps may run `personal = 0` on
the Claude plan). `--personal` overrides both.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from tanishi.core_state import l3
from tanishi.missions.policy import DEFAULT_CAPS
from tanishi.missions.store import connect, tx

NOT_PERSONAL_ORIGINS = ("heldout",)  # examiner-written, sealed objectives with no personal data (F17.md)
BRAIN_CALL_CAP = 40.0  # calls to the Claude plan brain one objective may make (shared with the builders)
TITLE_CHARS = 160


def _title_of(text: str) -> str:
    """A short title: the first sentence (or line), clipped. The whole text is the objective's detail."""
    first = re.split(r"(?<=[.!?])\s+|\n", text.strip(), maxsplit=1)[0].strip()
    return first if len(first) <= TITLE_CHARS else first[:TITLE_CHARS - 1].rstrip() + "…"


def spec_from_file(path: str | Path, *, origin: str | None = None, personal: bool | None = None) -> dict[str, Any]:
    """F16's objective spec from a JSON or plain-text file. Raises ValueError for an empty or unreadable one."""
    raw = Path(path).read_text(encoding="utf-8")
    if not raw.strip():
        raise ValueError("the objective file is empty")
    spec: dict[str, Any] | None = None
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get("title"), str):
            spec = dict(data)
    except ValueError:
        pass
    if spec is None:
        text = raw.strip()
        spec = {"title": _title_of(text), "detail": text}
        if origin in NOT_PERSONAL_ORIGINS and personal is None:
            personal = False
    if origin is not None:
        spec["origin"] = origin
    if personal is not None:
        spec["personal"] = bool(personal)
    if not str(spec.get("title", "")).strip():
        raise ValueError("the objective needs a title")
    return spec


def start(path: str | Path, *, origin: str = "owner", personal: bool | None = None) -> str:
    """Store the objective as a `pending` mission with its caps. Returns the mission id."""
    from tanishi.plans import store as plans

    spec = spec_from_file(path, origin=origin, personal=personal)
    if (spec.get("origin") or "owner") not in plans.ORIGINS:
        raise ValueError(f"origin must be one of {plans.ORIGINS}")
    conn = connect()
    try:
        mid = plans.create_objective(conn, spec)
        ensure_caps(conn, mid)
    finally:
        conn.close()
    return mid


def ensure_caps(conn: Any, mission_id: str) -> None:
    """Give a mission without caps the default caps, as `budgets` rows (D55), plus a cap on plan-brain calls."""
    with tx(conn):
        have = {r[0] for r in conn.execute("SELECT resource FROM budgets WHERE mission_id=?", (mission_id,))}
        now = l3.now_iso()
        for resource, cap in {**DEFAULT_CAPS, "brain_calls": BRAIN_CALL_CAP}.items():
            if resource not in have:
                l3.insert(conn, l3.Budget(mission_id=mission_id, resource=l3.Resource(resource), cap=float(cap),
                                          updated_at=now))


__all__ = ["ensure_caps", "spec_from_file", "start"]
