"""Need records in the Core State event log: intake, read-back and the per-need held-out query count.

A need is one `need_recorded` event (written with `events.emit`, so it sits in the hash chain) whose payload is

    {"need_id", "title", "criteria": [...], "created": ISO 8601 local time, "query_cap": int, "record_sha256"}

`record_sha256` is the sha256 of the canonical JSON of the other five fields, so a copy of a need can be checked
against its record. Nothing else stores needs: every process reads them back from the log.

Each charged held-out query is one `heldout_query` event with the need's id. `queries_used` counts those events.
Charging happens under an exclusive lock next to the Core State database, so two processes cannot both take the
last query under the cap.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from tanishi.core_state import events
from tanishi.core_state.db import migrate, open_db, resolve_path, tanishi_home

ACTOR = "needs"
KIND_RECORDED = "need_recorded"
KIND_BUILD_STARTED = "need_build_started"
KIND_BUILD_REFUSED = "need_build_refused"
KIND_QUERY = "heldout_query"
KIND_QUERY_REFUSED = "heldout_query_refused"

DEFAULT_QUERY_CAP = 5  # held-out queries per need when intake names none (decision D4)
MAX_TEXT = events.MAX_CHARS  # longer text would be clipped by the event log, so it would not be kept as given
MAX_CRITERIA = 100


class NeedError(ValueError):
    """A need that cannot be recorded as given. Nothing was written."""


class QueryCapReached(RuntimeError):
    """The need has used every held-out query its cap allows."""

    def __init__(self, used: int, cap: int) -> None:
        super().__init__(f"held-out query cap reached ({used}/{cap})")
        self.used = used
        self.cap = cap


@dataclass(frozen=True)
class Need:
    need_id: str
    title: str
    criteria: tuple[str, ...]
    created: str
    query_cap: int
    record_sha256: str

    def as_dict(self, queries_used: int | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {"need_id": self.need_id, "title": self.title, "criteria": list(self.criteria),
                               "created": self.created, "query_cap": self.query_cap,
                               "record_sha256": self.record_sha256}
        if queries_used is not None:
            out["queries_used"] = queries_used
            out["queries_left"] = max(0, self.query_cap - queries_used)
        return out


def _record_hash(record: dict[str, Any]) -> str:
    canonical = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _check_text(what: str, text: Any) -> str:
    if not isinstance(text, str):
        raise NeedError(f"{what} must be text")
    if not text.strip():
        raise NeedError(f"{what} is blank")
    if len(text) > MAX_TEXT:
        raise NeedError(f"{what} is longer than {MAX_TEXT} characters; the event log would clip it")
    if events.redact(text) != text:
        # The log redacts secret-shaped text and replaces unpaired surrogates; such text would not be kept as given,
        # and secrets never go into events.
        raise NeedError(f"{what} holds text the event log would not keep as given (a secret-shaped string or "
                        "an invalid character)")
    return text


def check_cap(query_cap: Any) -> int:
    if isinstance(query_cap, bool) or not isinstance(query_cap, int):
        raise NeedError("the query cap must be a whole number")
    if query_cap < 1:
        raise NeedError(f"the query cap must be at least 1, got {query_cap}")
    return query_cap


def new_need_id(now: datetime | None = None) -> str:
    stamp = (now or datetime.now().astimezone()).strftime("%Y%m%d")
    return f"need-{stamp}-{uuid.uuid4().hex[:16]}"


def add(title: str, criteria: Sequence[str], query_cap: int | None = None) -> Need:
    """Record one need and return it. Raises NeedError, writing nothing, when the title is blank, there is no
    criterion, a criterion is blank, or the cap is not a positive whole number."""
    title = _check_text("the title", title)
    if isinstance(criteria, (str, bytes)) or not isinstance(criteria, Sequence):
        raise NeedError("criteria must be a list of texts")
    crit = [_check_text(f"criterion {i}", c) for i, c in enumerate(criteria, 1)]
    if not crit:
        raise NeedError("a need needs at least one acceptance criterion")
    if len(crit) > MAX_CRITERIA:
        raise NeedError(f"at most {MAX_CRITERIA} criteria per need")
    cap = DEFAULT_QUERY_CAP if query_cap is None else check_cap(query_cap)
    now = datetime.now().astimezone()
    record = {"need_id": new_need_id(now), "title": title, "criteria": crit,
              "created": now.isoformat(timespec="seconds"), "query_cap": cap}
    record["record_sha256"] = _record_hash(record)
    events.emit(KIND_RECORDED, record, actor=ACTOR)
    return Need(record["need_id"], title, tuple(crit), record["created"], cap, record["record_sha256"])


def _from_payload(p: Any) -> Need | None:
    """A Need from a `need_recorded` payload, or None if the payload is not a well-formed need."""
    if not isinstance(p, dict):
        return None
    need_id, title, criteria, created, cap = (p.get(k) for k in ("need_id", "title", "criteria", "created",
                                                                   "query_cap"))
    if not (isinstance(need_id, str) and need_id and isinstance(title, str) and isinstance(created, str)
            and isinstance(criteria, list) and criteria and all(isinstance(c, str) for c in criteria)
            and isinstance(cap, int) and not isinstance(cap, bool) and cap >= 1):
        return None
    record = {"need_id": need_id, "title": title, "criteria": criteria, "created": created, "query_cap": cap}
    return Need(need_id, title, tuple(criteria), created, cap, _record_hash(record))


def all_needs() -> list[Need]:
    """Every recorded need, oldest first. If an id were ever recorded twice, the first record is the need."""
    seen: dict[str, Need] = {}
    for ev in events.iter_events(KIND_RECORDED):
        need = _from_payload(ev.payload)
        if need is not None and need.need_id not in seen:
            seen[need.need_id] = need
    return list(seen.values())


def get(need_id: str) -> Need | None:
    for ev in events.iter_events(KIND_RECORDED):
        need = _from_payload(ev.payload)
        if need is not None and need.need_id == need_id:
            return need
    return None


def query_counts() -> dict[str, int]:
    """{need_id: charged held-out queries} for every need that has any."""
    counts: dict[str, int] = {}
    for ev in events.iter_events(KIND_QUERY):
        nid = ev.payload.get("need_id") if isinstance(ev.payload, dict) else None
        if isinstance(nid, str):
            counts[nid] = counts.get(nid, 0) + 1
    return counts


def queries_used(need_id: str) -> int:
    return query_counts().get(need_id, 0)


def chain_ok() -> tuple[bool, int | None]:
    """Whether the Core State event log's hash chain verifies. Query counts are only as good as the log."""
    conn = open_db()
    try:
        migrate(conn)
        return events.verify_chain(conn)
    finally:
        conn.close()


def _lock_path() -> Path:
    db = resolve_path()
    if db == ":memory:":
        return tanishi_home() / "needs.lock"
    return Path(db + ".needs.lock")


@contextmanager
def _charge_lock() -> Iterator[None]:
    path = _lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # closing the descriptor releases the lock


def charge_query(need: Need, **detail: Any) -> int:
    """Charge one held-out query to `need` and return its number (1 for the first). Raises QueryCapReached,
    charging nothing, when the cap is already used up. The count and the charge happen under one lock."""
    with _charge_lock():
        used = queries_used(need.need_id)
        if used >= need.query_cap:
            raise QueryCapReached(used, need.query_cap)
        events.emit(KIND_QUERY, {**detail, "need_id": need.need_id, "query": used + 1, "query_cap": need.query_cap},
                    actor=ACTOR)
        return used + 1
