"""Re-derive every published F26 number from the hash-chained event log alone.

Standard library only, and no import from `tanishi`: `publish` copies this very file, byte for byte, next to
`events.jsonl` so a stranger can run

    python -I derive.py --events events.jsonl --run RUN --until N --baseline baseline.json

and get the same JSON the harness published. Tables are never read, only the `events` rows. The numbers are
defined in docs/contracts/F26.md ("The numbers, defined on the log alone").

Exit codes: 0 numbers printed; 2 refused (unknown run, bad --until, bad baseline, unreadable input);
3 the hash chain is broken (prints {"chain_ok": false, "first_bad_id": N} and no numbers).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from itertools import pairwise
from pathlib import Path
from typing import Any

GENESIS = "GENESIS"
FIELDS = ("id", "ts", "kind", "actor", "session_id", "payload", "prev_hash", "hash")
SCOPE_ORIGINS = ("owner", "proposal")
INTERVENTION_KINDS = ("message", "approval", "fix", "restart")
STEP_AFTER_DONE = frozenset({"step_intent", "step_unknown", "step_resolved", "step_paused", "step_failed",
                             "step_dropped"})
DEFAULT_TICK_S = 300
MIN_TICK_S, MAX_TICK_S = 1, 86400


class Refused(Exception):
    """The request cannot be answered (exit 2)."""


class InvalidEvents(Refused):
    """The chain verifies but some events in the window cannot be read as numbers (exit 2, named)."""

    def __init__(self, problems: list[tuple[int, str, str]]) -> None:
        self.problems = problems
        shown = "; ".join(f"#{i} {k}: {why}" for i, k, why in problems[:5])
        super().__init__(f"{len(problems)} invalid event(s): {shown}")


class BrokenChain(Exception):
    def __init__(self, first_bad_id: int) -> None:
        super().__init__(f"chain broken at id {first_bad_id}")
        self.first_bad_id = first_bad_id


# ---------------------------------------------------------------------------------------------- the chain

def _canonical(row: dict[str, Any]) -> str:
    body = {k: row[k] for k in FIELDS if k != "hash"}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _hash(prev_hash: str, canonical: str) -> str:
    return hashlib.sha256((prev_hash + canonical).encode("utf-8")).hexdigest()


def verify_rows(rows: list[dict[str, Any]], sqlite_seq: int | None = None) -> int | None:
    """None if the chain is intact, else the id of the first missing or broken row (as events.verify_chain)."""
    expected_prev, last_id = GENESIS, 0
    for row in rows:
        try:
            id_ = row["id"]
            if type(id_) is not int or id_ != last_id + 1:
                return last_id + 1
            prev_hash = row["prev_hash"]
            if not isinstance(prev_hash, str) or prev_hash != expected_prev:
                return id_
            if row["payload"] is not None and not isinstance(row["payload"], str):
                return id_
            digest = _hash(prev_hash, _canonical(row))
            if row["hash"] != digest:
                return id_
        except (KeyError, TypeError, ValueError):
            return last_id + 1
        expected_prev, last_id = digest, id_
    if sqlite_seq is not None and sqlite_seq != last_id:
        return min(sqlite_seq, last_id) + 1
    return None


def load_jsonl(path: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        with open(path, encoding="utf-8", newline="") as f:
            for line in f:
                line = line.rstrip("\r\n")
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    obj = None
                if not isinstance(obj, dict):  # an unreadable line is a broken row at its position
                    obj = {"id": None}
                rows.append(obj)
    except OSError as exc:
        raise Refused(f"cannot read {path}: {exc.strerror or exc}") from exc
    return rows


def load_db(path: str) -> tuple[list[dict[str, Any]], int]:
    if not Path(path).is_file():
        raise Refused(f"no such database: {path}")
    try:
        conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise Refused(f"cannot open {path}: {exc}") from exc
    try:
        conn.row_factory = None
        conn.execute("BEGIN")
        cols = ", ".join(FIELDS)
        rows = [dict(zip(FIELDS, r, strict=True)) for r in conn.execute(f"SELECT {cols} FROM events ORDER BY id")]
        seq_row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'events'").fetchone()
    except sqlite3.Error as exc:
        raise Refused(f"cannot read events from {path}: {exc}") from exc
    finally:
        conn.close()
    return rows, (seq_row[0] if seq_row else 0)


# ---------------------------------------------------------------------------------------------- helpers

def _time(ts: Any) -> datetime:
    dt = datetime.fromisoformat(str(ts))
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _payload(row: dict[str, Any]) -> dict[str, Any]:
    text = row.get("payload")
    if not isinstance(text, str):
        return {}
    try:
        obj = json.loads(text)
    except ValueError:
        return {}
    return obj if isinstance(obj, dict) else {}


def _key(value: Any) -> Any:
    """A hashable stand-in for a payload value used as an identifier."""
    return json.dumps(value, sort_keys=True) if isinstance(value, (dict, list)) else value


def _truthy_flag(value: Any) -> bool:
    return value is True or (type(value) is int and value == 1)


def load_baseline(path: str | None) -> dict[str, Any] | None:
    if path is None:
        return None
    try:
        with open(path, encoding="utf-8") as f:
            obj = json.load(f)
    except (OSError, ValueError) as exc:
        raise Refused(f"cannot read baseline {path}") from exc
    if obj is None:
        return None
    if not isinstance(obj, dict):
        raise Refused("baseline must be an object with integer verified_missions and interventions")
    for k in ("verified_missions", "interventions"):
        if type(obj.get(k)) is not int or obj[k] < 0:
            raise Refused(f"baseline.{k} must be a non-negative integer")
    return {"verified_missions": obj["verified_missions"], "interventions": obj["interventions"]}


def _finite(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _invalid_events(window: list[dict[str, Any]]) -> list[tuple[int, str, str]]:
    """Events in the window that cannot be used: a ts that is not ISO 8601 or goes backwards, a tick_s out of
    range, a budget `spent` that is not a finite number. A chain-valid log never crashes derive."""
    bad: list[tuple[int, str, str]] = []
    prev: datetime | None = None
    for row in window:
        try:
            t = _time(row["ts"])
        except (ValueError, TypeError, OverflowError):
            bad.append((row["id"], row["kind"], "ts is not ISO 8601"))
            continue
        if prev is not None and t < prev:
            bad.append((row["id"], row["kind"], "ts goes backwards"))
        else:
            prev = t
        kind = row["kind"]
        if kind == "proof_started":
            ts_ = _payload(row).get("tick_s")
            if ts_ is not None and not (_finite(ts_) and MIN_TICK_S <= ts_ <= MAX_TICK_S):
                bad.append((row["id"], kind, f"tick_s outside {MIN_TICK_S}..{MAX_TICK_S}"))
        elif kind == "budget":
            p = _payload(row)
            if p.get("resource") in ("usd", "tokens", "brain_calls") and not _finite(p.get("spent")):
                bad.append((row["id"], kind, "spent is not a finite number"))
    return bad


# ---------------------------------------------------------------------------------------------- derive

def derive(rows: list[dict[str, Any]], run: str | None = None, until: int | None = None,
           baseline: dict[str, Any] | None = None) -> dict[str, Any]:
    """The numbers for one run's window. `rows` must already have passed verify_rows. Raises Refused."""
    started: dict[str, dict[str, Any]] = {}
    last_started: str | None = None
    for row in rows:
        if row["kind"] == "proof_started":
            rid = _payload(row).get("run_id")
            if isinstance(rid, str) and rid not in started:
                started[rid] = row
            if isinstance(rid, str):
                last_started = rid
    run_id = run if run is not None else last_started
    if run_id is None or run_id not in started:
        raise Refused("no such run" if run is not None else "no proof_started in the log")
    start_row = started[run_id]
    from_id = start_row["id"]
    last_id = rows[-1]["id"] if rows else 0
    if until is None:
        until = last_id
        for row in rows:
            if row["id"] > from_id and row["kind"] == "proof_ended" and _payload(row).get("run_id") == run_id:
                until = row["id"]
                break
    if type(until) is not int or until < from_id or until > last_id:
        raise Refused("--until is outside the run's events")
    until_row = rows[until - 1]
    window = rows[from_id - 1:until]
    problems = _invalid_events(window)
    if problems:
        raise InvalidEvents(problems)
    started_at, until_at = _time(start_row["ts"]), _time(until_row["ts"])
    tick_s = _payload(start_row).get("tick_s")
    tick_s = tick_s if tick_s is not None else DEFAULT_TICK_S
    max_gap = timedelta(seconds=2 * tick_s)
    window_s = (until_at - started_at).total_seconds()

    # Missions in scope, their state, verification, cost.
    scope: dict[Any, str] = {}
    writers: dict[Any, set[str]] = {}
    earlier = {_key(_payload(r).get("id")) for r in rows[:from_id - 1] if r["kind"] == "mission_created"}
    for row in window:
        if row["kind"] == "mission_created":
            p = _payload(row)
            mid = _key(p.get("id"))
            writers.setdefault(mid, set()).add(row["actor"])
            if p.get("origin") in SCOPE_ORIGINS and mid not in scope and mid not in earlier:
                scope[mid] = p["origin"]
        elif row["kind"] == "mission_state":
            writers.setdefault(_key(_payload(row).get("mission_id")), set()).add(row["actor"])
    final: dict[Any, str] = {}
    verification: dict[Any, Any] = {}
    budget: dict[tuple[Any, str], Any] = {}
    for row in window:
        kind = row["kind"]
        if kind not in ("mission_state", "mission_verified", "budget"):
            continue
        p = _payload(row)
        mid = _key(p.get("mission_id"))
        if mid not in scope:
            continue
        if kind == "mission_state":
            final[mid] = p.get("to")
            verification.pop(mid, None)  # a verdict given before the last state change is about an older state
        elif kind == "mission_verified":
            if row["actor"] not in writers.get(mid, set()):
                verification[mid] = ("v", p.get("verified"))
        else:
            resource = p.get("resource")
            if resource in ("usd", "tokens", "brain_calls"):
                budget[(mid, resource)] = p.get("spent")
    verified = failures = unverified = unfinished = 0
    for mid in scope:
        state = final.get(mid, "pending")
        ver = verification.get(mid)
        if state == "succeeded":
            if ver is not None and ver[1] is True:
                verified += 1
            elif ver is not None and ver[1] is False:
                failures += 1
            else:
                unverified += 1
        elif state in ("failed", "cancelled"):
            failures += 1
        else:
            unfinished += 1

    def _num(v: Any) -> float:
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0

    cost = {"usd": sum(_num(v) for (m, r), v in budget.items() if r == "usd"),
            "tokens": round(sum(_num(v) for (m, r), v in budget.items() if r == "tokens")),
            "brain_calls": round(sum(_num(v) for (m, r), v in budget.items() if r == "brain_calls"))}

    interventions_by_kind = dict.fromkeys(INTERVENTION_KINDS, 0)
    interventions = dead_letters = clean_stops = unclean_stops = planned_sleeps = planned_restarts = 0
    skills: set[Any] = set()
    promoted: set[Any] = set()
    rolled: set[Any] = set()
    policy = 0
    ok_calls: dict[Any, int] = {}
    done_count: dict[Any, int] = {}
    done_seen: dict[Any, bool] = {}
    lost: set[Any] = set()
    marks: dict[Any, list[datetime]] = {}

    # The runner that is live when the window opens comes from the events before it.
    live: Any = None
    for row in rows[:from_id - 1]:
        if row["kind"] == "runner_started":
            live = _key(_payload(row).get("runner"))
        elif row["kind"] == "runner_stopped" and _key(_payload(row).get("runner")) == live:
            live = None

    for row in window:
        kind = row["kind"]
        p = _payload(row)
        if kind == "intervention":
            interventions += 1
            k = p.get("kind")
            if k in interventions_by_kind:
                interventions_by_kind[k] += 1
        elif kind == "dead_letter":
            if _key(p.get("mission_id")) in scope:
                dead_letters += 1
        elif kind == "skill_revoked":
            skills.add(_key(p.get("id")))
        elif kind == "evolution_promoted":
            promoted.add(_key(p.get("id")))
        elif kind == "evolution_rolled_back":
            rolled.add(_key(p.get("id")))
        elif kind == "policy_breach":
            policy += 1
        elif kind == "capability_call":
            warden, status = p.get("warden"), p.get("status")
            if (warden == "deny" and status != "refused") or warden == "off" \
                    or (_truthy_flag(p.get("personal")) and p.get("brain") == "claude-plan"):
                policy += 1
            if status == "ok":
                if p.get("idem_key") not in (None, ""):
                    k = _key(p["idem_key"])
                    ok_calls[k] = ok_calls.get(k, 0) + 1
                elif p.get("input") is not None:  # no key: the same capability on the same input
                    k = ("call", _key(p.get("capability")), json.dumps(p["input"], sort_keys=True))
                    ok_calls[k] = ok_calls.get(k, 0) + 1
        elif kind == "step_done":
            k = _key(p["idem_key"]) if p.get("idem_key") not in (None, "") else ("step", _key(p.get("step_id")))
            done_count[k] = done_count.get(k, 0) + 1
            done_seen[_key(p.get("step_id"))] = True
        elif kind in STEP_AFTER_DONE:
            sid = _key(p.get("step_id"))
            if done_seen.get(sid):
                lost.add(sid)
        elif kind == "proof_planned" and p.get("run_id") == run_id:
            if p.get("kind") == "sleep":
                planned_sleeps += 1
            elif p.get("kind") == "restart":
                planned_restarts += 1
        if kind == "runner_started":
            r = _key(p.get("runner"))
            if live is not None and live != r:
                unclean_stops += 1
            live = r
            marks.setdefault(r, []).append(_time(row["ts"]))
        elif kind == "runner_stopped":
            r = _key(p.get("runner"))
            clean_stops += 1
            if live == r:
                live = None
            marks.setdefault(r, []).append(_time(row["ts"]))
        elif kind == "proof_tick" and p.get("run_id") == run_id:
            r = _key(p.get("runner"))
            if live is None:
                live = r
            marks.setdefault(r, []).append(_time(row["ts"]))

    uptime = timedelta()
    sleeps = 0
    for times in marks.values():
        for a, b in pairwise(times):
            gap = b - a
            if gap <= max_gap:
                uptime += gap
            else:
                sleeps += 1
    uptime_s = uptime.total_seconds()
    duplicated = {k for k, n in ok_calls.items() if n > 1} | {k for k, n in done_count.items() if n > 1}

    ratio_f = Fraction(verified, max(interventions, 1))
    ratio = float(ratio_f)
    base_out = None
    multiple = None
    reached: bool | None = None
    if baseline is not None:
        bratio_f = Fraction(baseline["verified_missions"], max(baseline["interventions"], 1))
        bratio = float(bratio_f)
        base_out = {"verified_missions": baseline["verified_missions"], "interventions": baseline["interventions"],
                    "verified_missions_per_intervention": bratio}
        multiple = float(ratio_f / bratio_f) if bratio_f > 0 else None
        reached = bool(bratio_f > 0 and ratio_f >= 10 * bratio_f)  # exact: no float division decides this

    by_origin = {o: sum(1 for v in scope.values() if v == o) for o in SCOPE_ORIGINS}
    return {
        "chain_ok": True,
        "run_id": run_id,
        "from_event_id": from_id,
        "until_event_id": until,
        "until_hash": until_row["hash"],
        "started_at": start_row["ts"],
        "until_at": until_row["ts"],
        "window_s": window_s,
        "missions": len(scope),
        "missions_by_origin": by_origin,
        "verified_missions": verified,
        "failures": failures,
        "unverified_successes": unverified,
        "unfinished": unfinished,
        "interventions": interventions,
        "interventions_by_kind": interventions_by_kind,
        "dead_letters": dead_letters,
        "revoked_skills": len(skills),
        "promotions": len(promoted),
        "rollbacks": len(rolled),
        "cost": cost,
        "uptime_s": uptime_s,
        "uptime_ratio": min(1.0, uptime_s / window_s) if window_s > 0 else 0,
        "sleeps": sleeps,
        "planned_sleeps": planned_sleeps,
        "planned_restarts": planned_restarts,
        "clean_stops": clean_stops,
        "unclean_stops": unclean_stops,
        "policy_breaches": policy,
        "duplicated_effects": len(duplicated),
        "lost_confirmed_steps": len(lost),
        "verified_missions_per_intervention": ratio,
        "baseline": base_out,
        "multiple": multiple,
        "reached_10x": reached,
    }


def derive_checked(rows: list[dict[str, Any]], sqlite_seq: int | None, run: str | None = None,
                   until: int | None = None, baseline: dict[str, Any] | None = None) -> dict[str, Any]:
    """verify_rows, then derive. Raises BrokenChain or Refused."""
    bad = verify_rows(rows, sqlite_seq)
    if bad is not None:
        raise BrokenChain(bad)
    return derive(rows, run, until, baseline)


def dumps(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False)


# ---------------------------------------------------------------------------------------------- command line

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="derive.py", description="Re-derive the F26 numbers from the event log.")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--events", help="events.jsonl (as exported by `publish`)")
    src.add_argument("--db", help="a Core State database (the events table only is read)")
    ap.add_argument("--run", help="run id (default: the last proof_started)")
    ap.add_argument("--until", type=int, help="last event id of the window")
    ap.add_argument("--baseline", help="baseline.json with integer verified_missions and interventions")
    args = ap.parse_args(argv)
    try:
        baseline = load_baseline(args.baseline)
        if args.events is not None:
            rows, seq = load_jsonl(args.events), None
        else:
            rows, seq = load_db(args.db)
        result = derive_checked(rows, seq, args.run, args.until, baseline)
    except BrokenChain as exc:
        print(dumps({"chain_ok": False, "first_bad_id": exc.first_bad_id}))
        return 3
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    except (ValueError, TypeError, OverflowError, KeyError, ArithmeticError) as exc:
        print(f"refused: the log cannot be read ({type(exc).__name__}: {exc})", file=sys.stderr)
        return 2
    print(dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
