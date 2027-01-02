"""Rule-3 strengthening for tanishi.proof.__main__: the command line's own rules. No subprocess, no network."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from tanishi.core_state import events
from tanishi.core_state.db import migrate, open_db
from tanishi.proof import derive as dv
from tanishi.proof.__main__ import _parser, main


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    monkeypatch.delenv("TANISHI_DB_PATH", raising=False)
    monkeypatch.delenv("DB_PATH", raising=False)


def rejects(argv):
    with pytest.raises(SystemExit) as e:
        _parser().parse_args(argv)
    assert e.value.code == 2


def test_a_command_is_required_and_each_command_has_its_required_flags():
    rejects([])
    rejects(["bogus"])
    rejects(["plan"])
    rejects(["plan", "nap"])
    rejects(["checkpoint"])
    rejects(["checkpoint", "--day", "8"])
    rejects(["derive"])  # one of --db and --events is required
    rejects(["derive", "--db", "a", "--events", "b"])  # and only one
    rejects(["publish", "--out", "x"])
    rejects(["publish", "--day", "7"])
    rejects(["publish", "--day", "31", "--out", "x"])


def test_parsed_values_and_defaults():
    ap = _parser()
    a = ap.parse_args(["start"])
    assert a.cmd == "start" and a.tick_s == 300 and a.kill_plan_sha256 is None
    a = ap.parse_args(["start", "--tick-s", "2.5", "--kill-plan-sha256", "ab"])
    assert a.tick_s == 2.5 and a.kill_plan_sha256 == "ab"
    assert ap.parse_args(["plan", "sleep"]).kind == "sleep"
    assert ap.parse_args(["checkpoint", "--day", "30"]).day == 30
    assert ap.parse_args(["end"]).reason == "ended" and ap.parse_args(["end", "--reason", "x"]).reason == "x"
    assert ap.parse_args(["status"]).baseline is None
    d = ap.parse_args(["derive", "--events", "e", "--run", "r", "--until", "5", "--baseline", "b"])
    assert (d.events, d.db, d.run, d.until, d.baseline) == ("e", None, "r", 5, "b")
    p = ap.parse_args(["publish", "--day", "7", "--out", "o"])
    assert (p.day, p.out, p.run, p.baseline) == (7, "o", None, None)


def test_derive_forwards_only_the_flags_that_were_given(monkeypatch):
    seen = []
    monkeypatch.setattr(dv, "main", lambda argv: seen.append(argv) or 17)
    assert main(["derive", "--events", "e.jsonl"]) == 17
    assert main(["derive", "--db", "x.db", "--run", "R", "--until", "5", "--baseline", "b.json"]) == 17
    assert main(["derive", "--events", "e.jsonl", "--until", "0"]) == 17
    assert seen == [["--events", "e.jsonl"],
                    ["--db", "x.db", "--run", "R", "--until", "5", "--baseline", "b.json"],
                    ["--events", "e.jsonl", "--until", "0"]]


def test_a_broken_chain_in_publish_prints_where_and_exits_three(tmp_path, capsys):
    log = []
    prev = "GENESIS"
    t = datetime(2027, 1, 1, tzinfo=UTC)
    for i in range(1, 4):
        ts = (t + timedelta(seconds=i)).isoformat(timespec="microseconds")
        text = json.dumps({"run_id": "r"}) if i == 1 else None
        row = {"id": i, "ts": ts, "kind": "proof_started" if i == 1 else "x", "actor": "a", "session_id": None,
               "payload": text, "prev_hash": prev}
        row["hash"] = events._hash(prev, events._canonical(i, ts, row["kind"], "a", None, text, prev))
        prev = row["hash"]
        log.append(row)
    log[2]["hash"] = "0" * 64
    conn = open_db()
    migrate(conn)
    for r in log:
        conn.execute("INSERT INTO events (id, ts, kind, actor, session_id, payload, prev_hash, hash) "
                     "VALUES (:id,:ts,:kind,:actor,:session_id,:payload,:prev_hash,:hash)", r)
    conn.commit()
    conn.close()
    assert main(["publish", "--day", "7", "--out", str(tmp_path / "o")]) == 3
    assert json.loads(capsys.readouterr().out) == {"chain_ok": False, "first_bad_id": 3}
    assert not (tmp_path / "o").exists()


def test_refusals_exit_one_and_say_why(capsys):
    assert main(["end"]) == 1
    assert capsys.readouterr().err == "refused: no run is open\n"
    assert main(["status"]) == 1
    assert main(["publish", "--day", "7", "--out", "nowhere"]) == 1
    assert "refused: no proof_started in the log" in capsys.readouterr().err


def test_commands_print_only_what_they_promise(capsys, tmp_path):
    assert main(["start", "--tick-s", "60"]) == 0
    run_id = capsys.readouterr().out
    assert len(run_id.strip()) == 32 and run_id.endswith("\n")
    assert main(["plan", "restart"]) == 0 and capsys.readouterr().out == ""
    assert main(["end", "--reason", "done"]) == 0 and capsys.readouterr().out == ""
