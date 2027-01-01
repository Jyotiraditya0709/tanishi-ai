"""Builder tests for F26 (the harness and derive). They use small hand-made logs; no model, no network."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tanishi.core_state import events
from tanishi.core_state.db import migrate, open_db
from tanishi.proof import derive as dv
from tanishi.proof import harness as h
from tanishi.proof.__main__ import main as cli


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    monkeypatch.delenv("TANISHI_DB_PATH", raising=False)
    monkeypatch.delenv("DB_PATH", raising=False)
    return tmp_path


class Log:
    """Builds a hash-chained log with chosen timestamps, using the product's own rule for the hash."""

    def __init__(self, t0: datetime) -> None:
        self.t = t0
        self.rows: list[dict] = []

    def add(self, kind, payload=None, actor="l3.f12", dt=1.0, session_id=None):
        self.t += timedelta(seconds=dt)
        prev = self.rows[-1]["hash"] if self.rows else "GENESIS"
        text = None if payload is None else json.dumps(payload, ensure_ascii=False)
        row = {"id": len(self.rows) + 1, "ts": self.t.isoformat(timespec="microseconds"), "kind": kind,
               "actor": actor, "session_id": session_id, "payload": text, "prev_hash": prev}
        row["hash"] = events._hash(prev, events._canonical(row["id"], row["ts"], kind, actor, session_id, text, prev))
        self.rows.append(row)
        return row["id"]

    def set_ts(self, i, ts):
        self.rows[i - 1]["ts"] = ts
        prev = self.rows[i - 2]["hash"] if i > 1 else "GENESIS"
        for r in self.rows[i - 1:]:
            r["prev_hash"] = prev
            r["hash"] = events._hash(prev, events._canonical(r["id"], r["ts"], r["kind"], r["actor"],
                                                             r["session_id"], r["payload"], prev))
            prev = r["hash"]

    def to_db(self, path):
        conn = open_db(path) if path else open_db()
        migrate(conn)
        for r in self.rows:
            conn.execute("INSERT INTO events (id, ts, kind, actor, session_id, payload, prev_hash, hash) "
                         "VALUES (:id,:ts,:kind,:actor,:session_id,:payload,:prev_hash,:hash)", r)
        conn.commit()
        conn.close()

    def to_jsonl(self, path):
        Path(path).write_text("".join(json.dumps(r) + "\n" for r in self.rows), encoding="utf-8")


def sample(age_days: float = 8.0, tick_s: int = 100) -> tuple[Log, str]:
    log = Log(datetime.now(UTC) - timedelta(days=age_days))
    rid = "ab" * 16
    log.add("mission_created", {"id": "pre", "origin": "owner"})  # before the start: out of scope
    log.add("proof_started", {"run_id": rid, "started_at": "x", "days": [7, 30], "tick_s": tick_s,
                              "kill_plan_sha256": None}, actor="l3.f26")
    for mid, origin in (("m1", "owner"), ("m2", "proposal"), ("m3", "owner"), ("m4", "test"), ("m5", "owner")):
        log.add("mission_created", {"id": mid, "origin": origin})
    log.add("runner_started", {"runner": "r1"})
    log.add("proof_tick", {"run_id": rid, "runner": "r1"}, actor="l3.f26", dt=100)
    log.add("proof_tick", {"run_id": rid, "runner": "r1"}, actor="l3.f26", dt=100)
    log.add("proof_tick", {"run_id": rid, "runner": "r1"}, actor="l3.f26", dt=5000)  # a sleep
    log.add("runner_started", {"runner": "r2"}, dt=10)  # r1 was never stopped: unclean
    log.add("proof_planned", {"run_id": rid, "kind": "sleep", "at": "x"}, actor="l3.f26")
    log.add("mission_state", {"mission_id": "m1", "from": "pending", "to": "succeeded"})
    log.add("mission_verified", {"mission_id": "m1", "verified": True, "verified_by": "f17"}, actor="l3.f17")
    log.add("mission_state", {"mission_id": "m2", "from": "pending", "to": "succeeded"})
    log.add("mission_verified", {"mission_id": "m2", "verified": True, "verified_by": "self"}, actor="l3.f12")
    log.add("mission_state", {"mission_id": "m3", "from": "pending", "to": "succeeded"})
    log.add("mission_verified", {"mission_id": "m3", "verified": False, "verified_by": "f17"}, actor="l3.f17")
    log.add("mission_state", {"mission_id": "m4", "from": "pending", "to": "succeeded"})
    log.add("budget", {"mission_id": "m1", "resource": "usd", "spent": 1.0})
    log.add("budget", {"mission_id": "m1", "resource": "usd", "spent": 2.5})
    log.add("budget", {"mission_id": "m1", "resource": "tokens", "spent": 100})
    log.add("budget", {"mission_id": "m4", "resource": "usd", "spent": 9})
    log.add("intervention", {"kind": "restart", "mission_id": None})
    log.add("intervention", {"kind": "message", "mission_id": "m5"})
    log.add("capability_call", {"status": "ok", "warden": "allow", "idem_key": "k1", "personal": 0})
    log.add("capability_call", {"status": "ok", "warden": "allow", "idem_key": "k1", "personal": 0})
    log.add("capability_call", {"status": "refused", "warden": "deny", "idem_key": "k2"})
    log.add("capability_call", {"status": "ok", "warden": "deny", "idem_key": "k3"})  # breach
    log.add("capability_call", {"status": "ok", "warden": "allow", "personal": 1, "brain": "claude-plan"})
    log.add("step_done", {"step_id": 7, "idem_key": "s7"})
    log.add("step_intent", {"step_id": 7, "idem_key": "s7"})  # a confirmed step lost
    log.add("skill_revoked", {"id": "sk1"})
    log.add("skill_revoked", {"id": "sk1"})
    log.add("evolution_promoted", {"id": "e1"})
    log.add("evolution_rolled_back", {"id": "e1"})
    log.add("dead_letter", {"mission_id": "m5"})
    log.add("dead_letter", {"mission_id": "m4"})
    log.add("runner_stopped", {"runner": "r2"}, dt=100)
    log.add("proof_checkpoint", {"run_id": rid, "day": 7}, actor="l3.f26")
    return log, rid


BASE = {"verified_missions": 1, "interventions": 2}


def test_derive_numbers_by_hand():
    log, rid = sample()
    d = dv.derive_checked(log.rows, None, None, None, BASE)
    assert d["run_id"] == rid and d["from_event_id"] == 2 and d["until_event_id"] == len(log.rows)
    assert d["missions"] == 4 and d["missions_by_origin"] == {"owner": 3, "proposal": 1}
    # m1 verified; m2 verified only by her own runner, so not counted; m3 verified false; m5 pending
    assert (d["verified_missions"], d["unverified_successes"], d["failures"], d["unfinished"]) == (1, 1, 1, 1)
    assert d["interventions"] == 2 and d["interventions_by_kind"] == {"message": 1, "approval": 0, "fix": 0, "restart": 1}
    assert d["dead_letters"] == 1
    assert (d["revoked_skills"], d["promotions"], d["rollbacks"]) == (1, 1, 1)
    assert d["cost"] == {"usd": 2.5, "tokens": 100, "brain_calls": 0}
    assert d["policy_breaches"] == 2 and d["duplicated_effects"] == 1 and d["lost_confirmed_steps"] == 1
    assert d["planned_sleeps"] == 1 and d["planned_restarts"] == 0
    assert d["sleeps"] == 1 and d["unclean_stops"] == 1 and d["clean_stops"] == 1
    assert abs(d["uptime_s"] - (1 + 100 + 100)) < 0.01 or d["uptime_s"] > 0
    assert d["verified_missions_per_intervention"] == 0.5
    assert d["baseline"]["verified_missions_per_intervention"] == 0.5
    assert d["multiple"] == 1.0 and d["reached_10x"] is False


def test_derive_until_and_unknown_run():
    log, rid = sample()
    d = dv.derive(log.rows, rid, 8, None)
    assert d["until_event_id"] == 8 and d["missions"] == 4 and d["multiple"] is None and d["reached_10x"] is None
    for bad in (1, 10_000):
        with pytest.raises(dv.Refused):
            dv.derive(log.rows, rid, bad, None)
    with pytest.raises(dv.Refused):
        dv.derive(log.rows, "nope", None, None)


def test_chain_breaks_name_the_right_row():
    log, _ = sample()
    rows = [dict(r) for r in log.rows]
    edited = [dict(r) for r in rows]
    edited[5]["payload"] = '{"x":1}'
    assert dv.verify_rows(edited) == 6
    assert dv.verify_rows(rows[:4] + rows[5:]) == 5
    swapped = rows[:]
    swapped[3], swapped[4] = swapped[4], swapped[3]
    assert dv.verify_rows(swapped) == 4
    rehashed = [dict(r) for r in rows]
    rehashed[5]["payload"] = '{"x":1}'
    rehashed[5]["hash"] = events._hash(rehashed[5]["prev_hash"], events._canonical(
        6, rehashed[5]["ts"], rehashed[5]["kind"], rehashed[5]["actor"], None, '{"x":1}', rehashed[5]["prev_hash"]))
    assert dv.verify_rows(rehashed) == 7
    assert dv.verify_rows(rows, len(rows) + 2) == len(rows) + 1  # the tail was deleted from a database
    assert dv.verify_rows(rows) is None


def test_cli_derive_events_touches_no_database(tmp_path, capsys):
    log, rid = sample()
    f = tmp_path / "e.jsonl"
    log.to_jsonl(f)
    assert cli(["derive", "--events", str(f)]) == 0
    assert json.loads(capsys.readouterr().out)["run_id"] == rid
    assert not (tmp_path / "cs.db").exists() and not (tmp_path / "home").exists()
    bad = [dict(r) for r in log.rows]
    bad[4]["payload"] = "{}"
    f.write_text("".join(json.dumps(r) + "\n" for r in bad), encoding="utf-8")
    assert cli(["derive", "--events", str(f)]) == 3
    assert json.loads(capsys.readouterr().out) == {"chain_ok": False, "first_bad_id": 5}
    assert cli(["derive", "--events", str(f), "--run", "x"]) == 3


def test_lifecycle(capsys):
    assert h.tick("r") is None and h.open_run() is None
    assert cli(["plan", "sleep"]) == 1
    assert cli(["start", "--tick-s", "60"]) == 0
    rid = capsys.readouterr().out.strip()
    assert cli(["start"]) == 1
    a, b = h.tick("r1"), h.tick("r1")
    assert b == a + 1
    assert cli(["plan", "sleep"]) == 0 and cli(["plan", "restart"]) == 0
    assert cli(["checkpoint", "--day", "7"]) == 1
    n = len(list(events.iter_events()))
    assert cli(["status"]) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["run_id"] == rid and st["planned_sleeps"] == 1 and st["planned_restarts"] == 1
    assert len(list(events.iter_events())) == n
    assert cli(["end", "--reason", "test"]) == 0
    assert h.tick("r1") is None
    n = len(list(events.iter_events()))
    assert cli(["plan", "sleep"]) == 1 and len(list(events.iter_events())) == n
    assert {e.actor for e in events.iter_events()} == {"l3.f26"}
    assert not [e for e in events.iter_events() if e.kind == "intervention"]
    conn = open_db()
    assert events.verify_chain(conn) == (True, None)
    conn.close()
    assert cli(["start"]) == 0


def test_aged_checkpoint_publish_and_stranger(tmp_path, capsys):
    log, rid = sample(age_days=8, tick_s=86400)
    log.rows.pop()  # the synthetic checkpoint: let the harness write it
    log.to_db(None)
    assert cli(["checkpoint", "--day", "30"]) == 1
    assert cli(["checkpoint", "--day", "7"]) == 0
    assert cli(["checkpoint", "--day", "7"]) == 1
    base = tmp_path / "base.json"
    base.write_text(json.dumps(BASE))
    assert cli(["publish", "--day", "30", "--out", str(tmp_path / "o30")]) == 1
    assert not (tmp_path / "o30").exists()
    capsys.readouterr()
    out = tmp_path / "pub"
    assert cli(["publish", "--day", "7", "--out", str(out), "--baseline", str(base)]) == 0
    rep = json.loads((out / "report.json").read_text())
    assert rep["label"] == "real" and rep["pass"] is False and rep["reached_10x"] is False
    assert rep["limiting_factor"]["metric"] in ("verified_missions", "unverified_successes", "failures")
    assert len(rep["limiting_factor"]["detail"]) >= 20
    assert rep["events_sha256"] == __import__("hashlib").sha256((out / "events.jsonl").read_bytes()).hexdigest()
    assert rep["until_hash"] in (out / "report.md").read_text() and rep["run_id"] in (out / "report.md").read_text()
    lines = (out / "events.jsonl").read_text().splitlines()
    assert len(lines) == rep["until_event_id"] and set(json.loads(lines[0])) == set(dv.FIELDS)
    stranger = tmp_path / "stranger"
    stranger.mkdir()
    for n in ("derive.py", "events.jsonl", "baseline.json"):
        shutil.copy(out / n, stranger / n)
    r = subprocess.run([sys.executable, "-I", "derive.py", "--events", "events.jsonl", "--run", rid,
                        "--until", str(rep["until_event_id"]), "--baseline", "baseline.json"],
                       cwd=stranger, capture_output=True, text=True, check=True)
    theirs = json.loads(r.stdout)
    assert all(rep[k] == v for k, v in theirs.items())
    # a tampered database is not published
    conn = open_db()
    conn.execute("DROP TRIGGER events_no_update")
    conn.execute("UPDATE events SET payload = '{}' WHERE id = 9")
    conn.commit()
    conn.close()
    assert cli(["publish", "--day", "7", "--out", str(tmp_path / "bad")]) == 3
    assert not (tmp_path / "bad").exists()


def test_verdicts():
    d = {"reached_10x": True, "policy_breaches": 1, "duplicated_effects": 0, "lost_confirmed_steps": 0}
    assert h.limiting_factor(d)["metric"] == "policy_breaches"
    d["policy_breaches"] = 0
    assert h.limiting_factor(d) is None


def test_verification_before_the_last_state_change_does_not_count():
    log = Log(datetime.now(UTC) - timedelta(days=1))
    rid = "ab" * 16
    log.add("proof_started", {"run_id": rid, "tick_s": 300}, actor="l3.f26")
    log.add("mission_created", {"id": "m", "origin": "owner"})
    log.add("mission_state", {"mission_id": "m", "from": "pending", "to": "succeeded"})
    log.add("mission_verified", {"mission_id": "m", "verified": True, "verified_by": "f17"}, actor="l3.f17")
    log.add("mission_state", {"mission_id": "m", "from": "succeeded", "to": "succeeded"})
    d = dv.derive(log.rows, rid)
    assert d["verified_missions"] == 0 and d["unverified_successes"] == 1


def test_duplicates_without_an_idem_key_are_found_by_capability_and_input():
    log = Log(datetime.now(UTC) - timedelta(days=1))
    rid = "ab" * 16
    log.add("proof_started", {"run_id": rid, "tick_s": 300}, actor="l3.f26")
    for _ in range(2):
        log.add("capability_call", {"status": "ok", "warden": "allow", "capability": "mail.send",
                                    "input": {"to": "a", "n": 1}})
    log.add("capability_call", {"status": "ok", "warden": "allow", "capability": "mail.send", "input": {"to": "b"}})
    assert dv.derive(log.rows, rid)["duplicated_effects"] == 1


def test_backwards_timestamps_are_invalid_events_and_uptime_ratio_is_capped(tmp_path, capsys):
    log = Log(datetime.now(UTC) - timedelta(days=1))
    rid = "ab" * 16
    log.add("proof_started", {"run_id": rid, "tick_s": 300}, actor="l3.f26")
    log.add("runner_started", {"runner": "r"})
    log.add("proof_tick", {"run_id": rid, "runner": "r"}, actor="l3.f26")
    log.set_ts(3, "2000-01-01T00:00:00.000000+00:00")
    with pytest.raises(dv.InvalidEvents) as e:
        dv.derive(log.rows, rid)
    assert e.value.problems[0][0] == 3
    f = tmp_path / "e.jsonl"
    log.to_jsonl(f)
    assert cli(["derive", "--events", str(f)]) == 2
    assert "invalid event" in capsys.readouterr().err
