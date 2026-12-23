"""The build gate and the held-out query gate for a need (docs/contracts/F03.md 1b and 1c).

    start_build(need_id, repo=..., heldout=..., base="main")  -> Opened      emits need_build_started
                                                                 or raises Refused after need_build_refused
    begin_query(need_id, repo=..., heldout=..., base="main")  -> Ticket      emits heldout_query (the charge)
                                                                 or raises Refused after heldout_query_refused

Both run the same checks, in this order: the need is recorded; the Core State event log verifies (the query count
lives there); the commitment is on the base ref; the folder is outside every worktree; it is non-empty, holds no
symlink and hashes to the commitment. A query is then charged before anything runs against the folder, and is
refused once the need's cap is used up. The loop runner (`tanishi.loop.runner.LoopRunner(need=...)`) and the
`python -m tanishi.needs` command both go through here.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from tanishi.core_state import events
from tanishi.needs import records
from tanishi.needs.heldout import HeldoutError, Opened, open_heldout

MAX_REASON = 1000


class Refused(RuntimeError):
    """The gate said no. `reason` says why; the refusal event has already been written."""

    def __init__(self, need_id: str, reason: str) -> None:
        super().__init__(reason)
        self.need_id = need_id
        self.reason = reason


@dataclass(frozen=True)
class HeldoutBinding:
    """The held-out set a loop build is bound to: the need, its folder, and the repo ref holding its commitment."""

    need_id: str
    heldout: str | os.PathLike
    base: str = "main"


@dataclass(frozen=True)
class Ticket:
    """One charged held-out query: its number, the need's cap and the folder it may read."""

    need_id: str
    number: int
    cap: int
    heldout: Opened


def _clip(text: str) -> str:
    return text if len(text) <= MAX_REASON else text[:MAX_REASON] + "..."


def _check(need_id: str, repo: str | os.PathLike, heldout: str | os.PathLike, base: str
           ) -> tuple[records.Need, Opened]:
    """The gate's checks. Raises HeldoutError (or LookupError for an unknown need) with the reason."""
    need = records.get(need_id)
    if need is None:
        raise LookupError(f"no need {need_id!r} is recorded")
    ok, first_bad = records.chain_ok()
    if not ok:
        raise HeldoutError(f"the Core State event log does not verify (first bad row {first_bad}); "
                           "the need and its query count cannot be trusted")
    return need, open_heldout(Path(repo), need.need_id, heldout, base)


def start_build(need_id: str, *, repo: str | os.PathLike, heldout: str | os.PathLike, base: str = "main") -> Opened:
    """Start a build against `need_id`'s held-out set, or raise Refused. Either way one event records it."""
    try:
        _need, opened = _check(need_id, repo, heldout, base)
    except (HeldoutError, LookupError) as e:
        reason = _clip(str(e.args[0]) if e.args else str(e))
        events.emit(records.KIND_BUILD_REFUSED, {"need_id": need_id, "reason": reason, "base": base},
                    actor=records.ACTOR)
        raise Refused(need_id, reason) from e
    events.emit(records.KIND_BUILD_STARTED,
                {"need_id": need_id, "heldout_sha256": opened.sha256, "base": base,
                 "base_commit": opened.base_commit, "files": opened.files}, actor=records.ACTOR)
    return opened


def begin_query(need_id: str, *, repo: str | os.PathLike, heldout: str | os.PathLike, base: str = "main",
                purpose: str = "query") -> Ticket:
    """Charge one held-out query to `need_id` and return its ticket, or raise Refused, charging nothing.

    The cap is checked first (a need at its cap is refused whatever its folder looks like), then the gate, then the
    count is re-read and the query charged under one lock, so concurrent queries cannot overrun the cap."""
    need = records.get(need_id)
    try:
        if need is not None:
            used = records.queries_used(need_id)
            if used >= need.query_cap:
                raise records.QueryCapReached(used, need.query_cap)
        need, opened = _check(need_id, repo, heldout, base)
        number = records.charge_query(need, heldout_sha256=opened.sha256, base_commit=opened.base_commit,
                                      purpose=purpose)
    except (HeldoutError, LookupError, records.QueryCapReached) as e:
        reason = _clip(str(e.args[0]) if e.args else str(e))
        payload = {"need_id": need_id, "reason": reason, "base": base}
        if isinstance(e, records.QueryCapReached):
            payload.update(queries_used=e.used, query_cap=e.cap)
        events.emit(records.KIND_QUERY_REFUSED, payload, actor=records.ACTOR)
        raise Refused(need_id, reason) from e
    return Ticket(need_id, number, need.query_cap, opened)
