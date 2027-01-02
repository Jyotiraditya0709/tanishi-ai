"""F17 rule 3: tanishi.missions.verify (the independent verifier's one write) and the `python -m tanishi.missions` front
door (tanishi.missions.__main__): what they write, refuse, print and return."""
import json
import sys
import typing

import f17r3_kit as kit
import pytest

from tanishi.missions import __main__ as cli
from tanishi.missions import heartbeat, owner, verify
from tanishi.missions import objective as objective_mod
from tanishi.missions import serve as serve_mod
from tanishi.missions.store import connect


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    kit.fresh_db(tmp_path, monkeypatch)
    c = connect()
    yield c
    c.close()


def _mission(conn):
    return kit.new_mission(conn)


def _row(conn, mid):
    return conn.execute("SELECT verified, verified_by, verified_at, updated_at FROM missions WHERE id=?", (mid,)).fetchone()


def _events(conn, mid, kind):
    return [(r["actor"], json.loads(r["payload"])) for r in
            conn.execute("SELECT actor, payload FROM events WHERE session_id=? AND kind=? ORDER BY id", (mid, kind))]


# ---------------------------------------------------------------- verify.record


def test_record_writes_the_three_columns_and_the_event_together(conn):
    mid = _mission(conn)
    before = _row(conn, mid)
    assert before["verified"] is None and before["verified_by"] is None
    eid = verify.record(mid, True, "checker-7", actor="verifier.f17", conn=conn)
    row = _row(conn, mid)
    assert row["verified"] == 1 and row["verified_by"] == "checker-7" and row["verified_at"]
    assert row["updated_at"] == row["verified_at"]
    [(actor, payload)] = _events(conn, mid, "mission_verified")
    assert actor == "verifier.f17"
    assert payload == {"mission_id": mid, "verified": True, "verified_by": "checker-7", "verified_at": row["verified_at"]}
    assert conn.execute("SELECT id FROM events WHERE kind='mission_verified'").fetchone()[0] == eid and isinstance(eid, int)


def test_record_of_a_failed_verification_stores_zero(conn):
    mid = _mission(conn)
    verify.record(mid, False, "checker", actor="someone.else", conn=conn)
    assert _row(conn, mid)["verified"] == 0
    assert _events(conn, mid, "mission_verified")[0][1]["verified"] is False
    verify.record(mid, "yes", "checker", actor="someone.else", conn=conn)
    assert _row(conn, mid)["verified"] == 1
    assert _events(conn, mid, "mission_verified")[1][1]["verified"] is True
    verify.record(mid, 0, "checker", actor="someone.else", conn=conn)
    assert _row(conn, mid)["verified"] == 0


def test_record_needs_someone_named_as_the_checker(conn):
    mid = _mission(conn)
    for bad in ("", "   ", None, 5, b"x", ["a"]):
        with pytest.raises(ValueError, match="verified_by names who checked the deliverable"):
            verify.record(mid, True, bad, actor="verifier", conn=conn)
    assert _row(conn, mid)["verified"] is None and _events(conn, mid, "mission_verified") == []
    verify.record(mid, True, " x ", actor="verifier", conn=conn)
    assert _row(conn, mid)["verified_by"] == " x "


def test_record_refuses_the_runners_and_a_nameless_actor(conn):
    mid = _mission(conn)
    assert verify.RUNNER_ACTORS == ("l3.f12", "l3.f13", "l3.f16", "l3.f17")
    for bad in ("l3.f12", "l3.f13", "l3.f16", "l3.f17", "", "  ", None, 7, b"a"):
        with pytest.raises(verify.NotIndependent) as e:
            verify.record(mid, True, "checker", actor=bad, conn=conn)
        assert str(e.value) == f"{bad!r} runs missions and cannot verify one"
    assert _row(conn, mid)["verified"] is None and _events(conn, mid, "mission_verified") == []
    verify.record(mid, True, "checker", actor="l3.f18", conn=conn)  # another layer's name is not a runner's


def test_record_checks_the_checker_before_the_actor(conn):
    mid = _mission(conn)
    with pytest.raises(ValueError):
        verify.record(mid, True, "", actor="l3.f12", conn=conn)


def test_record_refuses_a_mission_that_does_not_exist(conn):
    with pytest.raises(verify.NotIndependent, match="no mission nope"):
        verify.record("nope", True, "checker", actor="verifier", conn=conn)
    assert conn.execute("SELECT count(*) FROM events WHERE kind='mission_verified'").fetchone()[0] == 0
    assert not conn.in_transaction


def test_record_refuses_an_actor_that_wrote_the_missions_own_state(conn):
    mid = _mission(conn)
    other = _mission(conn)
    kit.add_event(conn, mid, "mission_state", {"state": "running"}, actor="who.ran.it")
    kit.add_event(conn, other, "mission_created", {"x": 1}, actor="who.made.other")
    kit.add_event(conn, mid, "note", {"x": 1}, actor="a.noter")
    with pytest.raises(verify.NotIndependent) as e:
        verify.record(mid, True, "checker", actor="who.ran.it", conn=conn)
    assert str(e.value) == "who.ran.it wrote this mission's own state events"
    assert _row(conn, mid)["verified"] is None and _events(conn, mid, "mission_verified") == []
    verify.record(mid, True, "checker", actor="who.made.other", conn=conn)  # wrote another mission's events
    verify.record(mid, True, "checker", actor="a.noter", conn=conn)  # wrote some other kind of event here
    verify.record(other, True, "checker", actor="who.ran.it", conn=conn)


def test_record_is_all_or_nothing(conn, monkeypatch):
    mid = _mission(conn)

    def boom(*a, **k):
        raise RuntimeError("event log is down")

    monkeypatch.setattr(verify.events, "append", boom)
    with pytest.raises(RuntimeError):
        verify.record(mid, True, "checker", actor="verifier", conn=conn)
    assert _row(conn, mid)["verified"] is None and not conn.in_transaction
    monkeypatch.undo()
    verify.record(mid, True, "checker", actor="verifier", conn=conn)
    assert _row(conn, mid)["verified"] == 1


def test_record_opens_and_closes_its_own_connection_only_when_not_given_one(conn, monkeypatch):
    mid = _mission(conn)
    opened = []

    class Wrapped:
        def __init__(self, inner):
            self.inner, self.closed = inner, False

        def __getattr__(self, name):
            return getattr(self.inner, name)

        def close(self):
            self.closed = True

    def fake_connect():
        w = Wrapped(connect())
        opened.append(w)
        return w

    monkeypatch.setattr(verify, "connect", fake_connect)
    monkeypatch.setattr(verify, "tx", lambda c: verify_tx(c))
    from tanishi.missions.store import tx as real_tx

    def verify_tx(c):
        return real_tx(c.inner if isinstance(c, Wrapped) else c)

    verify.record(mid, True, "checker", actor="verifier")
    assert len(opened) == 1 and opened[0].closed is True
    verify.record(mid, True, "checker", actor="verifier2", conn=conn)
    assert len(opened) == 1  # the caller's own connection was used, and is still open
    assert conn.execute("SELECT 1").fetchone()[0] == 1


def test_record_takes_its_actor_and_connection_by_keyword_only():
    with pytest.raises(TypeError):
        verify.record("m", True, "checker", "actor")
    hints = typing.get_type_hints(verify.record)
    assert hints["conn"] is not None and hints["return"] is int
    assert issubclass(verify.NotIndependent, Exception) and verify.__all__ == ["NotIndependent", "record"]


# ---------------------------------------------------------------- objective


def test_objective_annotations_and_constants():
    for fn in (objective_mod.spec_from_file, objective_mod.start, objective_mod.ensure_caps, objective_mod._title_of):
        typing.get_type_hints(fn)
    assert objective_mod.TITLE_CHARS == 160 and objective_mod.BRAIN_CALL_CAP == 40.0
    assert objective_mod.NOT_PERSONAL_ORIGINS == ("heldout",)
    assert objective_mod.__all__ == ["ensure_caps", "spec_from_file", "start"]
    for fn in (objective_mod.spec_from_file, objective_mod.start):
        with pytest.raises(TypeError):
            fn("f.txt", "owner")


# ---------------------------------------------------------------- __main__


class Out:
    def __init__(self):
        self.text, self.flushes = "", 0

    def write(self, s):
        self.text += s
        return len(s)

    def flush(self):
        self.flushes += 1


@pytest.fixture
def streams(monkeypatch):
    """Call it inside the test: pytest's own capture swaps sys.stdout again when the test starts."""

    def install():
        out, err = Out(), Out()
        monkeypatch.setattr(sys, "stdout", out)
        monkeypatch.setattr(sys, "stderr", err)
        return out, err

    return install


def test_start_prints_the_mission_id_last_and_flushes(monkeypatch, streams):
    out, err = streams()
    seen = []
    monkeypatch.setattr(objective_mod, "start", lambda path, origin=None, personal=None: seen.append((path, origin, personal)) or "m-1")
    assert cli.main(["start", "--objective-file", "o.txt"]) == 0
    assert json.loads(out.text) == {"mission_id": "m-1"} and out.text.endswith("\n") and out.flushes >= 1
    assert seen == [("o.txt", "owner", None)] and err.text == ""
    cli.main(["start", "--objective-file", "o.txt", "--origin", "heldout", "--not-personal"])
    cli.main(["start", "--objective-file", "o.txt", "--personal"])
    assert seen[1:] == [("o.txt", "heldout", False), ("o.txt", "owner", True)]


def test_start_that_cannot_store_the_objective_says_so_and_returns_2(monkeypatch, streams):
    out, err = streams()
    for exc in (OSError("no such file"), ValueError("the objective file is empty")):
        def boom(*a, exc=exc, **k):
            raise exc

        monkeypatch.setattr(objective_mod, "start", boom)
        assert cli.main(["start", "--objective-file", "o.txt"]) == 2
        assert err.text.endswith(f"error: cannot start the objective: {exc}\n")
    assert out.text == ""

    def other(*a, **k):
        raise RuntimeError("a bug")

    monkeypatch.setattr(objective_mod, "start", other)
    with pytest.raises(RuntimeError):
        cli.main(["start", "--objective-file", "o.txt"])


def test_start_needs_a_file_and_one_personal_flag(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["start"])
    assert e.value.code == 2
    with pytest.raises(SystemExit) as e:
        cli.main(["start", "--objective-file", "o", "--personal", "--not-personal"])
    assert e.value.code == 2
    with pytest.raises(SystemExit) as e:
        cli.main([])
    assert e.value.code == 2
    with pytest.raises(SystemExit):
        cli.main(["nonsense"])


def test_start_stores_a_real_objective(tmp_path, monkeypatch, conn, capsys):
    f = tmp_path / "o.txt"
    f.write_text("Order a tea. Then write the file.")
    assert cli.main(["start", "--objective-file", str(f), "--origin", "heldout"]) == 0
    mid = json.loads(capsys.readouterr().out.strip().splitlines()[-1])["mission_id"]
    row = conn.execute("SELECT objective, origin FROM missions WHERE id=?", (mid,)).fetchone()
    assert (row["objective"], row["origin"]) == ("Order a tea.", "heldout")
    payload = _events(conn, mid, "objective_set")[0][1]
    assert payload["personal"] is False
    assert cli.main(["start", "--objective-file", str(tmp_path / "missing.txt")]) == 2
    assert "error: cannot start the objective:" in capsys.readouterr().err


def test_run_hands_over_to_the_runner(monkeypatch):
    calls = []
    monkeypatch.setattr(serve_mod, "main", lambda until_idle=False: calls.append(until_idle) or 17)
    assert cli.main(["run"]) == 17
    assert cli.main(["run", "--until-idle"]) == 17
    assert calls == [False, True]


class Closed:
    """connect() stand-in that hands out one object and records that it was closed."""

    def __init__(self):
        self.closed = 0

    def close(self):
        self.closed += 1


@pytest.fixture
def fake_conn(monkeypatch):
    c = Closed()
    monkeypatch.setattr(cli, "connect", lambda: c)
    return c


def test_owner_commands_pass_their_arguments_and_close_the_connection(monkeypatch, fake_conn, streams):
    out, err = streams()
    seen = []
    monkeypatch.setattr(owner, "message", lambda conn, mid, text: seen.append(("message", conn, mid, text)))
    monkeypatch.setattr(owner, "approve", lambda conn, mid, step: seen.append(("approve", conn, mid, step)))
    monkeypatch.setattr(owner, "restart", lambda conn, mid: seen.append(("restart", conn, mid)))
    monkeypatch.setattr(owner, "fix", lambda conn, mid, step, new: seen.append(("fix", conn, mid, step, new)))
    assert cli.main(["message", "m1", "hello there"]) == 0
    assert cli.main(["approve", "m1", "pay"]) == 0
    assert cli.main(["restart", "m1"]) == 0
    assert cli.main(["fix", "m1", "pay", "--input", '{"amount": 3}']) == 0
    assert seen == [("message", fake_conn, "m1", "hello there"), ("approve", fake_conn, "m1", "pay"),
                    ("restart", fake_conn, "m1"), ("fix", fake_conn, "m1", "pay", {"amount": 3})]
    assert fake_conn.closed == 4
    assert out.text == "" and err.text == ""


def test_fix_with_input_that_is_not_json_is_refused_before_anything_is_written(monkeypatch, fake_conn, streams):
    _out, err = streams()
    monkeypatch.setattr(owner, "fix", lambda *a: pytest.fail("fix must not run"))
    assert cli.main(["fix", "m1", "pay", "--input", "{not json"]) == 2
    assert err.text == "error: --input is not valid JSON\n" and fake_conn.closed == 1


def test_fix_accepts_any_json_value(monkeypatch, fake_conn, streams):
    _out, _err = streams()
    seen = []
    monkeypatch.setattr(owner, "fix", lambda conn, mid, step, new: seen.append(new))
    assert cli.main(["fix", "m1", "s", "--input", "[1, 2]"]) == 0 and seen == [[1, 2]]


def test_an_owner_error_or_an_unknown_key_is_printed_and_returns_2(monkeypatch, fake_conn, streams):
    _out, err = streams()
    def refuse(*a):
        raise owner.OwnerError("mission is not paused")

    monkeypatch.setattr(owner, "restart", refuse)
    assert cli.main(["restart", "m1"]) == 2
    assert err.text == "error: mission is not paused\n" and fake_conn.closed == 1

    def missing(*a):
        raise KeyError("m9")

    monkeypatch.setattr(owner, "approve", missing)
    err.text = ""
    assert cli.main(["approve", "m9", "s"]) == 2
    assert err.text == "error: 'm9'\n" and fake_conn.closed == 2

    def bug(*a):
        raise RuntimeError("bug")

    monkeypatch.setattr(owner, "message", bug)
    with pytest.raises(RuntimeError):
        cli.main(["message", "m1", "x"])
    assert fake_conn.closed == 3


def test_report_prints_the_report_as_json(monkeypatch, fake_conn, streams):
    out, _err = streams()
    monkeypatch.setattr(cli, "report_json", lambda conn, mid: {"id": mid, "text": "é", "conn": conn is fake_conn})
    assert cli.main(["report", "m1"]) == 0
    assert out.text == '{"id": "m1", "text": "é", "conn": true}\n' and fake_conn.closed == 1


def test_watchdog_once_scans_once_prints_and_does_not_wait(monkeypatch, fake_conn, streams):
    out, _err = streams()
    monkeypatch.setattr(heartbeat, "scan", lambda conn: [{"mission": "m1"}])
    monkeypatch.setattr(cli.time, "sleep", lambda s: pytest.fail("slept"))
    assert cli.main(["watchdog", "--once"]) == 0
    assert out.text == '[{"mission": "m1"}]\n' and out.flushes >= 1 and fake_conn.closed == 1


def test_watchdog_keeps_scanning_every_five_seconds_and_prints_only_what_it_finds(monkeypatch, fake_conn, streams):
    out, _err = streams()
    class Stop(Exception):
        pass

    replies = [[], [{"a": 1}], [], Stop()]
    slept = []

    def scan(conn):
        r = replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(heartbeat, "scan", scan)
    monkeypatch.setattr(cli.time, "sleep", lambda s: slept.append(s))
    with pytest.raises(Stop):
        cli.main(["watchdog"])
    assert out.text == '[]\n[{"a": 1}]\n' and slept == [5.0, 5.0, 5.0] and fake_conn.closed == 1
    assert out.flushes >= 2


def test_run_as_a_script_exits_with_the_code(monkeypatch):
    import runpy

    monkeypatch.setattr(serve_mod, "main", lambda until_idle=False: 5)
    monkeypatch.setattr(sys, "argv", ["tanishi.missions", "run"])
    with pytest.raises(SystemExit) as e:
        runpy.run_module("tanishi.missions.__main__", run_name="__main__")
    assert e.value.code == 5
