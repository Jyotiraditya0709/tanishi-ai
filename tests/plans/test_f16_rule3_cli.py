"""Direct tests of tanishi.plans.cli (and tanishi.plans.__main__): argument checks, exit codes, the inform path."""
import json
import runpy
import sqlite3
import sys

import pytest

from tanishi.core_state import db
from tanishi.missions.safety import UnsafeSQLite, sqlite_is_fixed
from tanishi.missions.store import connect
from tanishi.plans import cli, store
from tanishi.plans.cli import USAGE_ERROR, _load_spec, _parser, main

needs_sqlite = pytest.mark.skipif(not sqlite_is_fixed(tuple(sqlite3.sqlite_version_info[:3])),
                                  reason="SQLite can corrupt WAL: the runner refuses to start")


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    monkeypatch.setenv("TANISHI_GUARD", "0")


def test_usage_error_code_and_annotations():
    import typing
    assert USAGE_ERROR == 2
    assert typing.get_type_hints(main)["argv"] == typing.Optional[list[str]]  # noqa: UP045
    assert typing.get_type_hints(cli.l3_errors)


def test_parser_shapes():
    p = _parser()
    a = p.parse_args(["pursue", "--objective", "f.json"])
    assert (a.command, a.objective, a.max_parallel) == ("pursue", "f.json", 4)
    a = p.parse_args(["pursue", "--objective", "f.json", "--max-parallel", "9"])
    assert a.max_parallel == 9 and isinstance(a.max_parallel, int)
    a = p.parse_args(["resume", "abc"])
    assert (a.command, a.objective_id, a.max_parallel) == ("resume", "abc", 4)
    assert p.parse_args(["resume", "abc", "--max-parallel", "2"]).max_parallel == 2
    a = p.parse_args(["inform", "abc", "--text", "hello"])
    assert (a.command, a.objective_id, a.text) == ("inform", "abc", "hello")
    for bad in ([], ["pursue"], ["inform", "abc"], ["resume"], ["nosuch"], ["pursue", "--objective", "f", "--max-parallel", "x"]):
        with pytest.raises(SystemExit) as e:
            p.parse_args(bad)
        assert e.value.code == 2
    assert p.prog == "python -m tanishi.plans"


def test_main_parse_errors_and_exit_codes(monkeypatch, capsys):
    assert main([]) == 2
    assert main(["bogus"]) == 2
    assert main(["pursue"]) == 2
    assert main(["inform", "x"]) == 2
    assert main(["--help"]) == 0
    capsys.readouterr()

    class P:
        def __init__(self, code):
            self.code = code

        def parse_args(self, argv):
            raise SystemExit(self.code)

    for code, want in ((0, 0), (None, 0), (7, 7), ("boom", 1), (1, 1), (3, 3)):
        monkeypatch.setattr(cli, "_parser", lambda c=code: P(c))
        assert main(["x"]) == want and isinstance(main(["x"]), int)


def _spec_file(tmp_path, data, name="o.json"):
    p = tmp_path / name
    p.write_text(data if isinstance(data, str) else json.dumps(data))
    return str(p)


def test_load_spec_accepts(tmp_path):
    ok = {"title": "T", "deadline": "2030-01-01T00:00:00+00:00", "origin": "test", "extra": 1}
    assert _load_spec(_spec_file(tmp_path, ok)) == ok
    assert _load_spec(_spec_file(tmp_path, {"title": "T"})) == {"title": "T"}  # no deadline, no origin
    assert _load_spec(_spec_file(tmp_path, {"title": "T", "deadline": None, "origin": None}))["title"] == "T"
    assert _load_spec(_spec_file(tmp_path, {"title": "T", "origin": ""}))["title"] == "T"
    for origin in store.ORIGINS:
        assert _load_spec(_spec_file(tmp_path, {"title": "T", "origin": origin}))["origin"] == origin


def test_load_spec_refuses(tmp_path):
    def bad(data, text):
        with pytest.raises(ValueError) as e:
            _load_spec(_spec_file(tmp_path, data))
        assert str(e.value) == text

    bad([1], "the objective file must hold a JSON object")
    bad("3", "the objective file must hold a JSON object")
    bad({}, "the objective needs a title")
    bad({"title": 5}, "the objective needs a title")
    bad({"title": "   "}, "the objective needs a title")
    bad({"title": ""}, "the objective needs a title")
    bad({"title": "T", "deadline": "soon"}, "deadline must be ISO 8601 with an offset")
    bad({"title": "T", "deadline": 5}, "deadline must be ISO 8601 with an offset")
    bad({"title": "T", "origin": "mars"}, f"origin must be one of {store.ORIGINS}")
    with pytest.raises(ValueError):
        _load_spec(_spec_file(tmp_path, "{not json"))
    with pytest.raises(OSError):
        _load_spec(str(tmp_path / "missing.json"))


def test_registry_is_the_given_one_or_the_runners(monkeypatch):
    sentinel = object()
    assert cli._registry(sentinel) is sentinel
    import tanishi.runner.__main__ as rm
    first, second = object(), object()
    monkeypatch.setattr(rm, "_build_registry", lambda: (first, second))
    assert cli._registry(None) is first


class FakeRunner:
    made = []
    result = 0
    raises = None

    def __init__(self, registry, max_parallel=4):
        self.registry, self.max_parallel, self.calls = registry, max_parallel, []
        FakeRunner.made.append(self)

    def pursue(self, spec):
        self.calls.append(("pursue", spec))
        if FakeRunner.raises:
            raise FakeRunner.raises
        return FakeRunner.result

    def resume(self, mid):
        self.calls.append(("resume", mid))
        if FakeRunner.raises:
            raise FakeRunner.raises
        return FakeRunner.result


@pytest.fixture
def fake_runner(monkeypatch):
    import tanishi.plans.engine as engine
    FakeRunner.made, FakeRunner.result, FakeRunner.raises = [], 0, None
    monkeypatch.setattr(engine, "PlanRunner", FakeRunner)
    return FakeRunner


def test_pursue_reads_the_file_and_hands_it_to_the_runner(tmp_path, fake_runner):
    reg = object()
    f = _spec_file(tmp_path, {"title": "T", "detail": "d"})
    fake_runner.result = 5
    assert main(["pursue", "--objective", f], registry=reg) == 5
    r = fake_runner.made[0]
    assert r.registry is reg and r.max_parallel == 4 and r.calls == [("pursue", {"title": "T", "detail": "d"})]
    assert main(["pursue", "--objective", f, "--max-parallel", "7"], registry=reg) == 5
    assert fake_runner.made[1].max_parallel == 7
    fake_runner.result = 0
    assert main(["pursue", "--objective", f], registry=reg) == 0


def test_pursue_refuses_an_unreadable_objective(tmp_path, fake_runner, capsys):
    reg = object()
    assert main(["pursue", "--objective", str(tmp_path / "nope.json")], registry=reg) == 2
    err = capsys.readouterr().err
    assert err.startswith("cannot read the objective: ") and "nope.json" in err
    assert main(["pursue", "--objective", _spec_file(tmp_path, "{bad")], registry=reg) == 2
    assert "cannot read the objective: " in capsys.readouterr().err
    assert main(["pursue", "--objective", _spec_file(tmp_path, {"title": ""})], registry=reg) == 2
    assert capsys.readouterr().err == "cannot read the objective: the objective needs a title\n"
    assert fake_runner.made == []  # the runner is not even made


def test_resume_goes_to_the_runner(fake_runner):
    reg = object()
    fake_runner.result = 4
    assert main(["resume", "obj1", "--max-parallel", "3"], registry=reg) == 4
    r = fake_runner.made[0]
    assert r.calls == [("resume", "obj1")] and r.max_parallel == 3 and r.registry is reg
    main(["resume", "obj1"], registry=reg)
    assert fake_runner.made[1].max_parallel == 4


def test_pursue_builds_the_registry_when_none_is_given(tmp_path, fake_runner, monkeypatch):
    import tanishi.runner.__main__ as rm
    built = object()
    monkeypatch.setattr(rm, "_build_registry", lambda: (built, {}))
    main(["pursue", "--objective", _spec_file(tmp_path, {"title": "T"})])
    assert fake_runner.made[0].registry is built


def test_unsafe_sqlite_is_exit_3_with_the_last_line(tmp_path, fake_runner, capsys):
    f = _spec_file(tmp_path, {"title": "T"})
    fake_runner.raises = UnsafeSQLite("first line\nSQLite 3.1 can corrupt")
    assert main(["pursue", "--objective", f], registry=object()) == 3
    assert capsys.readouterr().err == "SQLite 3.1 can corrupt\n"
    assert main(["resume", "x"], registry=object()) == 3
    assert capsys.readouterr().err == "SQLite 3.1 can corrupt\n"
    fake_runner.raises = UnsafeSQLite()
    assert main(["resume", "x"], registry=object()) == 3
    assert capsys.readouterr().err == "UnsafeSQLite\n"
    fake_runner.raises = UnsafeSQLite("a\nb\nc")
    assert main(["resume", "x"], registry=object()) == 3
    assert capsys.readouterr().err == "c\n"
    fake_runner.raises = RuntimeError("other")
    with pytest.raises(RuntimeError):
        main(["resume", "x"], registry=object())


def test_l3_errors():
    assert cli.l3_errors() == (UnsafeSQLite,)


def _objective(spec=None):
    conn = connect()
    try:
        return store.create_objective(conn, spec or {"title": "Get it done", "detail": "d", "commitment": "c"})
    finally:
        conn.close()


def _events(*kinds):
    conn = db.open_db()
    try:
        marks = ",".join("?" * len(kinds))
        return conn.execute(f"SELECT kind, actor, session_id, payload FROM events WHERE kind IN ({marks}) ORDER BY id", kinds).fetchall()
    finally:
        conn.close()


@needs_sqlite
def test_inform_unknown_objective(capsys):
    assert cli._inform("nosuch", "hi") == 2
    cap = capsys.readouterr()
    assert cap.err == "no objective nosuch\n" and cap.out == ""
    assert main(["inform", "nosuch", "--text", "hi"]) == 2


@needs_sqlite
@pytest.mark.parametrize("state", ["succeeded", "failed", "cancelled"])
def test_inform_ended_objective(state, capsys):
    mid = _objective()
    conn = connect()
    conn.execute("UPDATE missions SET state=? WHERE id=?", (state, mid))
    conn.close()
    assert cli._inform(mid, "hi") == 1
    assert capsys.readouterr().err == f"objective {mid} has ended ({state})\n"
    assert _events("plan_information") == []


@needs_sqlite
@pytest.mark.parametrize("state", ["pending", "running", "paused"])
def test_inform_live_objective_records_text_privately(state, tmp_path):
    mid = _objective()
    if state != "pending":
        conn = connect()
        conn.execute("UPDATE missions SET state=?, pause_code=? WHERE id=?", (state, "plan_limit" if state == "paused" else None, mid))
        conn.close()
    text = "the owner's new wish (secret words)"
    assert main(["inform", mid, "--text", text]) == 0
    info = _events("plan_information")
    assert len(info) == 1 and info[0][1] == store.ACTOR and info[0][2] == mid
    p = json.loads(info[0][3])
    assert set(p) == {"mission_id", "ref", "chars"} and p["mission_id"] == mid and p["chars"] == len(text)
    assert text not in info[0][3]
    iv = _events("intervention")
    assert len(iv) == 1 and iv[0][1] == store.ACTOR and iv[0][2] == mid
    assert json.loads(iv[0][3]) == {"kind": "message", "channel": "cli", "mission_id": mid,
                                    "detail": "information given to a running objective"}
    saved = (tmp_path / "home" / "plans" / mid / "information.jsonl").read_text()
    rec = json.loads(saved.splitlines()[0])
    assert rec["ref"] == p["ref"] and rec["text"] == text
    conn = connect()
    try:
        assert store.information(conn, mid) == [(conn.execute("SELECT id FROM events WHERE kind='plan_information'").fetchone()[0], text)]
    finally:
        conn.close()


@needs_sqlite
def test_module_main_runs_cli_main_only_as_main(monkeypatch):
    mid = _objective()
    monkeypatch.setattr(sys, "argv", ["prog", "inform", mid, "--text", "hello"])
    with pytest.raises(SystemExit) as e:
        runpy.run_module("tanishi.plans.__main__", run_name="__main__")
    assert e.value.code == 0
    assert len(_events("plan_information")) == 1
    monkeypatch.setattr(sys, "argv", ["prog", "inform", "nosuch", "--text", "hello"])
    with pytest.raises(SystemExit) as e:
        runpy.run_module("tanishi.plans.__main__", run_name="__main__")
    assert e.value.code == 2
    # imported under another name it does nothing
    monkeypatch.setattr(sys, "argv", ["prog", "inform", mid, "--text", "again"])
    runpy.run_module("tanishi.plans.__main__", run_name="tanishi.plans.notmain")
    assert len(_events("plan_information")) == 1
