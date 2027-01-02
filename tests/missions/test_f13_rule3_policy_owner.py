"""F13 rule 3: tanishi.missions.policy (what a step promises) and tanishi.missions.owner (the owner's commands).

Policy is pure, so it is tested directly (a tiny fake for the connection where the SQL would matter). Owner runs on a
real temporary Core State and a temporary TANISHI_HOME; its inbox rules are checked on real files.
"""
import inspect
import json
import os
import stat
import typing

import pytest

from tanishi.missions import create_mission, owner, policy
from tanishi.missions.store import connect

CAPS = {"seconds": 100, "tokens": 1000, "usd": 1.0, "attempts": 20}
KW = inspect.Parameter.KEYWORD_ONLY


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    monkeypatch.setenv("TANISHI_GUARD", "0")


@pytest.fixture
def conn():
    c = connect()
    yield c
    c.close()


# ---------------------------------------------------------------- policy

def test_signatures_keep_their_keyword_only_options_and_real_annotations():
    assert inspect.signature(policy._number).parameters["integer"].kind is KW
    for fn in (owner.message, owner.approve, owner.fix, owner.restart):
        assert inspect.signature(fn).parameters["channel"].kind is KW
    assert typing.get_type_hints(policy.parse)["text"] == (str | None)
    assert typing.get_type_hints(policy.load)["node_id"] == (str | None)
    assert typing.get_type_hints(policy.save)["node_id"] == (str | None)
    assert typing.get_type_hints(owner._record)["mission_id"] == (str | None)
    assert typing.get_type_hints(owner._reopen)["only"] == (int | None)


def test_default_caps_are_these_finite_values():
    assert policy.DEFAULT_CAPS == {"seconds": 3600.0, "tokens": 200_000.0, "usd": 1.0, "attempts": 100.0}


def test_dump_is_sorted_compact_and_keeps_a_zero_timeout():
    pol = policy.Policy(retries=2, estimate={"tokens": 5.0}, timeout_s=30.0, approved=True, base=3)
    assert pol.dump() == '{"approved":true,"base":3,"estimate":{"tokens":5.0},"retries":2,"timeout_s":30.0}'
    assert policy.Policy(timeout_s=0.0).dump() == '{"approved":false,"base":0,"timeout_s":0.0}'
    assert policy.Policy().dump() == '{"approved":false,"base":0}'
    assert policy.Policy(retries=0).dump() == '{"approved":false,"base":0,"retries":0}'


def test_parse_survives_bad_text_and_round_trips():
    for bad in (None, "", "{not json", "[1, 2]", "3"):
        assert policy.parse(bad) == policy.Policy()
    pol = policy.Policy(retries=1, estimate={"usd": 0.5}, timeout_s=9.0, approved=True, base=2)
    assert policy.parse(pol.dump()) == pol


def test_number_accepts_only_real_non_negative_finite_numbers():
    assert policy._number("x", 3) == 3.0
    for bad in ("s", None, [1]):
        with pytest.raises(TypeError):
            policy._number("x", bad)
    with pytest.raises(TypeError):
        policy._number("x", True)
    with pytest.raises(ValueError):
        policy._number("x", -1)
    with pytest.raises(ValueError):
        policy._number("x", float("inf"))
    assert policy._number("x", 2.0, integer=True) == 2.0
    with pytest.raises(ValueError):
        policy._number("x", 2.5, integer=True)


def test_step_policy_retries_must_be_whole_and_timeouts_above_zero():
    assert policy.step_policy("a", {"retries": 3})["retries"] == 3
    with pytest.raises(ValueError):
        policy.step_policy("a", {"retries": 2.5})
    with pytest.raises(ValueError):
        policy.step_policy("a", {"timeout_s": 0})
    assert policy.step_policy("a", {"timeout_s": 0.5})["timeout_s"] == 0.5


class FakeConn:
    """Answers every query with one canned row, and remembers the SQL."""

    def __init__(self, row):
        self.row, self.sql = row, []

    def execute(self, sql, params=()):
        self.sql.append(sql)
        return self

    def fetchone(self):
        return self.row


def _step_policy_row(payload):
    return (payload if isinstance(payload, str) else json.dumps(payload),)


def test_load_without_a_node_reads_the_latest_step_policy_event():
    good = {"step_id": 1, "policy": {"retries": 4, "approved": True, "base": 1}}
    got = policy.load(FakeConn(_step_policy_row(good)), 1, None)
    assert (got.retries, got.approved, got.base) == (4, True, 1)
    assert policy.load(FakeConn(None), 1, None) == policy.Policy()


@pytest.mark.parametrize("payload", ["{not json", {"step_id": 1}, [1, 2], 5])
def test_load_treats_a_damaged_step_policy_event_as_no_policy(payload):
    assert policy.load(FakeConn(_step_policy_row(payload)), 1, None) == policy.Policy()


def test_load_with_a_node_reads_its_commitment():
    c = FakeConn((policy.Policy(retries=7).dump(),))
    assert policy.load(c, 9, "node").retries == 7 and "plan_nodes" in c.sql[0]
    assert policy.load(FakeConn(None), 9, "node") == policy.Policy()


# ---------------------------------------------------------------- owner

def _mission(steps=None):
    return create_mission("t", steps or [{"tool": "ok", "name": "a", "input": {}}], caps=CAPS)


def _step_id(conn, mid, seq=0):
    return conn.execute("SELECT id FROM mission_steps WHERE mission_id=? AND seq=?", (mid, seq)).fetchone()[0]


def _interventions(conn, mid):
    return [r[0] for r in conn.execute("SELECT kind FROM interventions WHERE mission_id=? ORDER BY id", (mid,))]


def _inbox(tmp_path, mid=None):
    d = tmp_path / "home" / "inbox"
    return d if mid is None else d / f"{mid}.jsonl"


def _mode(p):
    return stat.S_IMODE(os.lstat(p).st_mode)


def test_a_first_message_makes_a_private_inbox_and_keeps_the_words_as_typed(tmp_path, conn, monkeypatch):
    chmods = []
    real = os.chmod
    monkeypatch.setattr(os, "chmod", lambda *a, **k: chmods.append(a) or real(*a, **k))
    mid = _mission()
    owner.message(conn, mid, "caf\u00e9 first")
    owner.message(conn, mid, "second")
    assert _mode(_inbox(tmp_path)) == 0o700 and _mode(_inbox(tmp_path, mid)) == 0o600
    assert chmods == []  # a directory made private is not chmodded again
    text = _inbox(tmp_path, mid).read_text(encoding="utf-8")
    assert "caf\u00e9 first" in text and "\\u" not in text
    assert [json.loads(x)["text"] for x in text.splitlines()] == ["caf\u00e9 first", "second"]
    assert _interventions(conn, mid) == ["message", "message"]
    payloads = [r[0] for r in conn.execute("SELECT payload FROM events WHERE kind='intervention'")]
    assert all("caf" not in p and "second" not in p for p in payloads)


def test_an_empty_message_is_refused_and_counts_for_nothing(conn, tmp_path):
    mid = _mission()
    with pytest.raises(owner.OwnerError):
        owner.message(conn, mid, "   ")
    assert _interventions(conn, mid) == [] and not _inbox(tmp_path).exists()


@pytest.mark.parametrize("mode", [0o755, 0o701, 0o710, 0o770, 0o707])
def test_an_inbox_others_can_reach_is_made_private_before_use(tmp_path, conn, mode):
    _inbox(tmp_path).mkdir(parents=True)
    os.chmod(_inbox(tmp_path), mode)
    mid = _mission()
    owner.message(conn, mid, "hello")
    assert _mode(_inbox(tmp_path)) == 0o700
    assert _interventions(conn, mid) == ["message"]


@pytest.mark.parametrize("mode", [0o644, 0o601, 0o610])
def test_a_words_file_others_can_reach_is_refused_and_nothing_is_counted(tmp_path, conn, mode):
    mid = _mission()
    d = _inbox(tmp_path)
    d.mkdir(parents=True, mode=0o700)
    f = _inbox(tmp_path, mid)
    f.write_text("")
    os.chmod(f, mode)
    with pytest.raises(owner.OwnerError, match="not private"):
        owner.message(conn, mid, "secret words")
    assert f.read_text() == "" and _interventions(conn, mid) == []
    assert conn.execute("SELECT count(*) FROM events WHERE kind='intervention'").fetchone()[0] == 0


def test_a_symlinked_words_file_is_never_followed(tmp_path, conn):
    mid = _mission()
    d = _inbox(tmp_path)
    d.mkdir(parents=True, mode=0o700)
    target = tmp_path / "elsewhere.txt"
    target.write_text("")
    _inbox(tmp_path, mid).symlink_to(target)
    with pytest.raises(owner.OwnerError, match="cannot be opened safely"):
        owner.message(conn, mid, "secret words")
    assert target.read_text() == "" and _interventions(conn, mid) == []


def test_files_of_another_user_are_refused_and_their_folder_is_left_alone(tmp_path, conn, monkeypatch):
    mid = _mission()
    d = _inbox(tmp_path)
    d.mkdir(parents=True)
    os.chmod(d, 0o755)
    me = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: me + 1)
    with pytest.raises(owner.OwnerError):
        owner.message(conn, mid, "words")
    assert _mode(d) == 0o755  # not ours to chmod
    assert _interventions(conn, mid) == []
    # a private file of ours still counts as not ours when the caller is someone else
    os.chmod(d, 0o700)
    _inbox(tmp_path, mid).write_text("")
    os.chmod(_inbox(tmp_path, mid), 0o600)
    with pytest.raises(owner.OwnerError, match="not private"):
        owner.message(conn, mid, "words")


def _set_step(conn, sid, state, error=None):
    conn.execute("UPDATE mission_steps SET state=?, error=?, verification=? WHERE id=?",
                 (state, error, '{"ok": true}' if state == "done" else None, sid))


def _policy_of(conn, mid):
    return policy.parse(conn.execute("SELECT commitment FROM plan_nodes WHERE mission_id=?", (mid,)).fetchone()[0])


def test_approve_works_on_a_ready_step_and_on_one_waiting_for_approval(conn):
    mid = _mission()
    sid = _step_id(conn, mid)
    owner.approve(conn, mid, "a")
    assert _policy_of(conn, mid).approved is True
    assert conn.execute("SELECT state FROM mission_steps WHERE id=?", (sid,)).fetchone()[0] == "ready"
    _set_step(conn, sid, "paused", json.dumps({"kind": "needs_approval"}))
    owner.approve(conn, mid, "a")
    assert conn.execute("SELECT state, error FROM mission_steps WHERE id=?", (sid,)).fetchone()[:] == ("ready", None)
    assert _interventions(conn, mid) == ["approval", "approval"]


@pytest.mark.parametrize("state,error", [("done", None), ("failed", None), ("dropped", None),
                                         ("paused", json.dumps({"kind": "unknown_outcome"})), ("paused", None)])
def test_approve_refuses_a_step_that_is_not_waiting_for_an_approval(conn, state, error):
    mid = _mission()
    sid = _step_id(conn, mid)
    _set_step(conn, sid, state, error)
    with pytest.raises(owner.OwnerError, match="not waiting for an approval"):
        owner.approve(conn, mid, "a")
    assert _interventions(conn, mid) == [] and _policy_of(conn, mid).approved is False


def test_restart_makes_a_failed_planned_step_planned_again_with_the_step_dropped_for_it(conn):
    mid = _mission([{"tool": "ok", "name": "a", "input": {}}, {"tool": "ok", "name": "b", "input": {}, "after": ["a"]}])
    a, b = _step_id(conn, mid, 0), _step_id(conn, mid, 1)
    _set_step(conn, a, "failed")
    _set_step(conn, b, "dropped", json.dumps({"kind": "blocked"}))
    conn.execute("UPDATE plan_nodes SET state='failed' WHERE goal_id=(SELECT node_id FROM mission_steps WHERE id=?)", (a,))
    conn.execute("UPDATE plan_nodes SET state='dropped', drop_reason='a step it needed failed' WHERE goal_id=(SELECT node_id FROM mission_steps WHERE id=?)", (b,))
    conn.execute("UPDATE missions SET state='failed' WHERE id=?", (mid,))
    owner.restart(conn, mid)
    states = dict(conn.execute("SELECT seq, state FROM mission_steps WHERE mission_id=?", (mid,)).fetchall())
    assert states == {0: "ready", 1: "ready"}
    assert {r[0] for r in conn.execute("SELECT state FROM plan_nodes WHERE mission_id=?", (mid,))} == {"planned"}
    assert conn.execute("SELECT state FROM missions WHERE id=?", (mid,)).fetchone()[0] == "running"
    assert _interventions(conn, mid) == ["restart"]


def test_restart_of_a_mission_with_steps_that_have_no_plan_node_still_reopens_them(conn):
    mid = create_mission("t", [{"capability": "ok", "input": {}}], caps=CAPS)
    sid = _step_id(conn, mid)
    _set_step(conn, sid, "failed")
    conn.execute("UPDATE missions SET state='failed' WHERE id=?", (mid,))
    owner.restart(conn, mid)
    assert conn.execute("SELECT state FROM mission_steps WHERE id=?", (sid,)).fetchone()[0] == "ready"
    assert policy.load(conn, sid, None).base == 0
