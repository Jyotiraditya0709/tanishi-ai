"""F19 rule 3: tanishi/initiative/report.py, windows, counts, spend, open dead letters, text and the atomic write."""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tanishi.core_state import events
from tanishi.core_state.db import migrate, open_db
from tanishi.initiative import report
from tanishi.initiative.report import SCHEMA, _in, _text, build, write

T0 = datetime(2027, 3, 1, 12, 0, 0, tzinfo=UTC)
SINCE, UNTIL = T0, T0 + timedelta(days=7)
HR = timedelta(hours=1)


def at(delta: timedelta) -> str:
    return (T0 + delta).isoformat(timespec="microseconds")


@pytest.fixture
def conn() -> sqlite3.Connection:
    c = open_db()
    migrate(c)
    yield c
    c.close()


def proposal(c: sqlite3.Connection, source: str, state: str, when: str, cost: dict | str | None = None) -> str:
    pid = uuid.uuid4().hex
    c.execute("INSERT INTO proposals (id, source, objective, evidence, expected_value, cost, in_policy, in_budget,"
              " state, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
              (pid, source, "o", "[]", 1.0, cost if isinstance(cost, str) else json.dumps(cost or {}), 1, 1, state, when))
    c.commit()
    return pid


def mission(c: sqlite3.Connection, state: str, origin: str, when: str) -> str:
    mid = uuid.uuid4().hex
    pid = proposal(c, "goal", "waiting", "2001-01-01T00:00:00+00:00") if origin == "proposal" else None
    c.execute("INSERT INTO missions (id, objective, owner, origin, state, created_at, updated_at, proposal_id)"
              " VALUES (?,?,?,?,?,?,?,?)", (mid, "obj", "user", origin, state, when, when, pid))
    c.commit()
    return mid


def letter(c: sqlite3.Connection, created: str, resolved: str | None) -> int:
    mid = mission(c, "succeeded", "test", at(-30 * HR))
    sid = c.execute("INSERT INTO mission_steps (mission_id, seq, capability, input, idem_key, state, created_at,"
                    " updated_at) VALUES (?,?,?,?,?,?,?,?)",
                    (mid, 0, "plan", "{}", uuid.uuid4().hex, "failed", at(-30 * HR), at(-30 * HR))).lastrowid
    cur = c.execute("INSERT INTO dead_letters (mission_id, step_id, capability, reason_code, reason, attempts,"
                    " created_at, resolved_at, resolution) VALUES (?,?,?,?,?,?,?,?,?)",
                    (mid, sid, "plan", "retries_exhausted", "x", 1, created, resolved,
                     "dropped" if resolved else None))
    c.commit()
    return cur.lastrowid


def test_in_window_is_half_open_and_needs_a_real_time() -> None:
    a, b = T0, T0 + HR
    assert _in(a.isoformat(), a, b) is True          # since is inclusive
    assert _in((b - timedelta(microseconds=1)).isoformat(), a, b) is True
    assert _in(b.isoformat(), a, b) is False         # until is exclusive
    assert _in((a - timedelta(microseconds=1)).isoformat(), a, b) is False
    assert _in("garbage", a, b) is False and _in(None, a, b) is False


def test_schema_constant() -> None:
    assert SCHEMA == "tanishi.weekly_report/v1"


def test_empty_state(conn: sqlite3.Connection) -> None:
    far = datetime(2001, 1, 1, tzinfo=UTC)
    data = build(far, far + HR)
    assert data["events"] == {"count": 0, "first_id": None, "last_id": None, "by_kind": {}}
    assert data["proposals"] == {"created": [], "started": [], "waiting": [], "by_source": {}}
    assert data["missions"] == {"created": 0, "by_state": {}, "started_from_proposals": []}
    assert data["dead_letters"] == {"new": 0, "open_at_until": 0}
    assert data["spend_estimate"] == {"usd": 0.0, "tokens": 0, "seconds": 0.0}
    assert all(isinstance(data["spend_estimate"][k], float) for k in ("usd", "seconds"))
    assert isinstance(data["spend_estimate"]["tokens"], int)
    assert data["chain_ok"] is True and data["schema"] == SCHEMA


def test_window_texts_are_used_verbatim_else_rendered(conn: sqlite3.Connection) -> None:
    data = build(SINCE, UNTIL, "the start", "the end")
    assert (data["since"], data["until"]) == ("the start", "the end")
    data = build(SINCE, UNTIL)
    assert data["since"] == "2027-03-01T12:00:00.000000+00:00"
    assert data["until"] == "2027-03-08T12:00:00.000000+00:00"
    data = build(SINCE, UNTIL, "only since")
    assert (data["since"], data["until"]) == ("only since", "2027-03-08T12:00:00.000000+00:00")
    data = build(SINCE, UNTIL, None, "only until")
    assert (data["since"], data["until"]) == ("2027-03-01T12:00:00.000000+00:00", "only until")


def test_events_counts_and_ids(conn: sqlite3.Connection) -> None:
    ids = [events.emit(kind, {"n": i}, actor="t") for i, kind in enumerate(["a", "b", "a", "c", "a"])]
    data = build(datetime.now(UTC) - 100 * HR, datetime.now(UTC) + 100 * HR)
    ev = data["events"]
    assert ev["count"] == len(ids) and ev["by_kind"] == {"a": 3, "b": 1, "c": 1}
    assert ev["first_id"] == ids[0] and ev["last_id"] == ids[-1]
    assert ids[0] < ids[1] < ids[2] < ids[-1]
    assert data["chain_ok"] is True
    one = events.emit("z", {}, actor="t")
    assert build(datetime.now(UTC) - 100 * HR, datetime.now(UTC) + 100 * HR)["events"]["last_id"] == one


def test_event_window_edges_use_the_logged_time(conn: sqlite3.Connection) -> None:
    eid = events.emit("edge", {}, actor="t")
    ts = datetime.fromisoformat(conn.execute("SELECT ts FROM events WHERE id = ?", (eid,)).fetchone()[0])
    tick = timedelta(microseconds=1)
    assert build(ts, ts + tick)["events"]["count"] == 1               # since inclusive
    assert build(ts - tick, ts)["events"]["count"] == 0               # until exclusive
    assert build(ts + tick, ts + 2 * tick)["events"]["count"] == 0
    assert build(ts, ts)["events"]["count"] == 0


def test_a_broken_chain_is_reported(conn: sqlite3.Connection) -> None:
    for i in range(3):
        events.emit("k", {"i": i}, actor="t")
    conn.execute("DROP TRIGGER events_no_update")
    conn.execute("UPDATE events SET payload = '{\"i\": 99}' WHERE id = 2")
    conn.commit()
    data = build(datetime.now(UTC) - HR, datetime.now(UTC) + HR)
    assert data["chain_ok"] is False
    assert "FAILS its chain check" in data["text"] and "checks out" not in data["text"]


def test_proposals_sources_spend_and_order(conn: sqlite3.Connection) -> None:
    p3 = proposal(conn, "goal", "started", at(3 * HR), {"usd": 0.5, "tokens": 10, "seconds": 2.5})
    p1 = proposal(conn, "goal", "started", at(1 * HR), {"usd": 1.0, "tokens": 20, "seconds": 5.0})
    p2 = proposal(conn, "deadline", "waiting", at(2 * HR), {"usd": 100.0, "tokens": 9999, "seconds": 9999.0})
    p4 = proposal(conn, "goal", "declined", at(4 * HR), {"usd": 100.0})
    proposal(conn, "goal", "started", at(-1 * HR), {"usd": 77.0})                      # before the window
    proposal(conn, "goal", "started", at(7 * 24 * HR), {"usd": 77.0})                  # exactly until: outside
    proposal(conn, "performance", "started", "garbage", {"usd": 77.0})                 # no usable time
    data = build(SINCE, UNTIL)
    pr = data["proposals"]
    assert pr["created"] == [p1, p2, p3, p4]
    assert pr["started"] == [p1, p3] and pr["waiting"] == [p2]
    assert pr["by_source"] == {"goal": 3, "deadline": 1}
    assert data["spend_estimate"] == {"usd": 1.5, "tokens": 30, "seconds": 7.5}


def test_a_single_proposal_counts_once_and_bad_cost_is_zero(conn: sqlite3.Connection) -> None:
    proposal(conn, "research", "started", at(HR), "null")
    proposal(conn, "research", "started", at(2 * HR), "[1, 2]")
    proposal(conn, "research", "started", at(3 * HR), {"usd": None, "tokens": 5})
    data = build(SINCE, UNTIL)
    assert data["proposals"]["by_source"] == {"research": 3}
    assert data["spend_estimate"] == {"usd": 0.0, "tokens": 5, "seconds": 0.0}


def test_missions_by_state_and_the_ones_from_proposals(conn: sqlite3.Connection) -> None:
    m1 = mission(conn, "pending", "proposal", at(1 * HR))
    mission(conn, "pending", "owner", at(2 * HR))
    mission(conn, "failed", "owner", at(3 * HR))
    m4 = mission(conn, "pending", "proposal", at(4 * HR))
    mission(conn, "succeeded", "proposal", at(-5 * HR))        # outside the window
    mission(conn, "succeeded", "proposal", at(7 * 24 * HR))    # exactly until: outside
    data = build(SINCE, UNTIL)
    assert data["missions"]["created"] == 4
    assert data["missions"]["by_state"] == {"pending": 3, "failed": 1}
    assert data["missions"]["started_from_proposals"] == [m1, m4]


def test_dead_letters_new_and_open_at_until(conn: sqlite3.Connection) -> None:
    letter(conn, at(-10 * HR), None)                     # made before, never resolved: open
    letter(conn, at(-10 * HR), at(-5 * HR))              # resolved before the window even began: not open
    letter(conn, at(-10 * HR), at(2 * HR))               # resolved inside the window: not open
    letter(conn, at(-10 * HR), at(8 * 24 * HR))          # resolved after until: open
    letter(conn, at(-10 * HR), UNTIL.isoformat())        # resolved exactly at until: still open at until
    letter(conn, at(-10 * HR), "garbage")                # resolution time unreadable: counted open
    letter(conn, at(1 * HR), None)                       # new and open
    letter(conn, at(3 * HR), at(4 * HR))                 # new, resolved inside: not open
    letter(conn, UNTIL.isoformat(), None)                # made exactly at until: not yet there
    letter(conn, at(9 * 24 * HR), None)                  # made after until
    letter(conn, "garbage", None)                        # unreadable creation time
    data = build(SINCE, UNTIL)
    assert data["dead_letters"] == {"new": 2, "open_at_until": 5}


def test_dead_letter_new_window_edges(conn: sqlite3.Connection) -> None:
    letter(conn, SINCE.isoformat(), None)
    letter(conn, (SINCE - timedelta(microseconds=1)).isoformat(), None)
    assert build(SINCE, UNTIL)["dead_letters"]["new"] == 1


def test_text_is_exact() -> None:
    r = {"since": "S", "until": "U", "chain_ok": True,
         "events": {"count": 12}, "proposals": {"created": [1, 2, 3], "started": [1], "waiting": [2, 3]},
         "missions": {"created": 4, "started_from_proposals": ["a", "b"]},
         "dead_letters": {"new": 5, "open_at_until": 2},
         "spend_estimate": {"usd": 1.234, "tokens": 77, "seconds": 59.6}}
    assert _text(r) == (
        "Report for S up to U.\n"
        "12 events were logged; the event log checks out.\n"
        "I made 3 proposals: 1 started on their own, 2 are waiting for you.\n"
        "4 missions were created, 2 of them from my proposals.\n"
        "5 new dead letters; 2 were still open at the end.\n"
        "Estimated spend of what I started: 77 tokens, 60 seconds, $1.23.")
    r["chain_ok"] = False
    assert "12 events were logged; the event log FAILS its chain check." in _text(r)


def test_built_report_carries_its_text(conn: sqlite3.Connection) -> None:
    proposal(conn, "goal", "started", at(HR), {"usd": 2.0, "tokens": 3, "seconds": 4.0})
    data = build(SINCE, UNTIL)
    assert data["text"] == _text({k: v for k, v in data.items() if k != "text"})
    assert "1 proposals: 1 started on their own, 0 are waiting" in data["text"]
    assert "3 tokens, 4 seconds, $2.00." in data["text"]


def test_write_is_atomic_sorted_indented_and_makes_parents(tmp_path: Path) -> None:
    path = tmp_path / "a" / "b" / "r.json"
    doc = {"b": 1, "a": {"y": [1, 2], "x": 2}}
    write(doc, path)
    assert path.read_text(encoding="utf-8") == json.dumps(doc, indent=2, sort_keys=True)
    assert path.read_text().startswith('{\n  "a": {')
    assert [p.name for p in path.parent.iterdir()] == ["r.json"]       # no temp file left behind
    write({"second": True}, path)                                      # the folder exists now, and it is replaced
    assert json.loads(path.read_text()) == {"second": True}
    assert [p.name for p in path.parent.iterdir()] == ["r.json"]


def test_write_keeps_the_old_file_if_the_new_one_cannot_be_encoded(tmp_path: Path) -> None:
    path = tmp_path / "r.json"
    write({"ok": 1}, path)
    with pytest.raises(TypeError):
        write({"bad": object()}, path)
    assert json.loads(path.read_text()) == {"ok": 1}
    assert report.write is write
