"""F13 rule 3: tanishi.missions.budget, the caps, reservations, retries on a busy database and the events they write.

Reservation logic runs on a real temporary Core State. The busy-database retry loop runs against a tiny stand-in for the
connection, with sleeping replaced by a recorder, so nothing here waits.
"""
import inspect
import json
import sqlite3
import typing

import pytest

from tanishi.core_state import l3
from tanishi.missions import budget, create_mission
from tanishi.missions.store import connect, tx

KW = inspect.Parameter.KEYWORD_ONLY
CAPS = {"seconds": 100, "tokens": 100, "usd": 1.0, "attempts": 5}


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    monkeypatch.setenv("TANISHI_GUARD", "0")


def mission(caps=None):
    return create_mission("b", [{"tool": "ok", "name": "a", "input": {}}], caps=caps or CAPS)


def q(sql, *a):
    c = connect()
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


def ev(mid, action=None):
    out = [json.loads(r[0]) for r in q("SELECT payload FROM events WHERE kind='budget' ORDER BY id")]
    return [e for e in out if e["mission_id"] == mid and (action is None or e["action"] == action)]


def row(mid, res):
    r = q("SELECT cap, reserved, spent FROM budgets WHERE mission_id=? AND resource=?", mid, res)[0]
    return tuple(r)


# ---------------------------------------------------------------- shapes

def test_public_calls_keep_their_keyword_only_options_and_real_annotations():
    for fn, names in ((budget.reserve, ("tokens", "usd", "seconds", "attempts", "brain_calls", "step_id", "conn")),
                      (budget.settle, ("tokens", "usd", "seconds", "attempts", "brain_calls", "conn")),
                      (budget.charge, ("step_id", "conn")), (budget.release, ("conn",))):
        params = inspect.signature(fn).parameters
        assert all(params[n].kind is KW for n in names), fn
        typing.get_type_hints(fn)
    for fn in (budget._emit, budget._transaction, budget.refuse_if_over):
        typing.get_type_hints(fn)
    assert typing.get_type_hints(budget.settle)["attempts"] == (int | None)
    assert typing.get_type_hints(budget.reserve)["step_id"] == (int | None)
    assert typing.get_type_hints(budget.charge)["conn"] == (sqlite3.Connection | None)
    assert typing.get_type_hints(budget._emit)["step_id"] == (int | None)


def test_exceeded_keeps_the_resource_and_a_default_or_given_message():
    e = budget.BudgetExceeded("usd")
    assert e.resource == "usd" and str(e) == "the usd cap would be exceeded"
    assert str(budget.BudgetExceeded("usd", "spent too much")) == "spent too much"


def test_amounts_default_to_nothing_and_reject_bad_numbers():
    assert budget._amounts() == {}
    assert budget._amounts(tokens=0, usd=0.0) == {}
    assert budget._amounts(tokens=5, usd=0.5) == {"tokens": 5.0, "usd": 0.5}
    for bad in (True, "5", None, float("nan"), float("inf"), -0.5, -1):
        with pytest.raises(ValueError):
            budget._amounts(tokens=bad)


def test_reserving_nothing_holds_nothing_and_charges_nothing():
    mid = mission({**CAPS, "brain_calls": 3})
    assert budget.reserve(mid) == {}
    assert ev(mid) == [] and all(row(mid, r)[1:] == (0.0, 0.0) for r in ("tokens", "usd", "seconds", "attempts"))


@pytest.mark.parametrize("bad", [True, "5", float("nan"), float("inf"), -0.5, -1])
def test_settle_rejects_bad_amounts_and_keeps_the_hold(bad):
    mid = mission()
    hold = budget.reserve(mid, tokens=10)
    for key in ("tokens", "usd", "seconds", "brain_calls"):
        with pytest.raises(ValueError):
            budget.settle(hold, **{key: bad})
    assert row(mid, "tokens") == (100.0, 10.0, 0.0)


def test_settle_with_no_amounts_charges_zero_and_frees_the_hold():
    mid = mission({**CAPS, "brain_calls": 3})
    hold = budget.reserve(mid, tokens=10, usd=0.2, seconds=5, attempts=1, brain_calls=1)
    assert set(hold) == {"tokens", "usd", "seconds", "attempts", "brain_calls"}
    budget.settle(hold)
    for res in ("tokens", "usd", "seconds", "brain_calls"):
        assert row(mid, res)[1:] == (0.0, 0.0), res
    assert row(mid, "attempts")[1:] == (0.0, 1.0)  # attempts=None charges what was reserved


def test_a_named_attempts_count_is_charged_instead_of_the_reserved_one():
    mid = mission()
    budget.settle(budget.reserve(mid, attempts=2), attempts=1)
    assert row(mid, "attempts")[1:] == (0.0, 1.0)


# ---------------------------------------------------------------- reserving

def test_reserve_writes_one_event_per_resource_with_the_hold_ids():
    mid = mission()
    hold = budget.reserve(mid, tokens=10, usd=0.5, step_id=None)
    got = {e["resource"]: e for e in ev(mid, "reserve")}
    assert set(got) == {"tokens", "usd"} == set(hold)
    for res, e in got.items():
        assert e["reservation_id"] == hold[res] and e["cap"] == CAPS[res]
    assert (got["tokens"]["amount"], got["tokens"]["reserved"], got["tokens"]["spent"]) == (10.0, 10.0, 0.0)


def test_a_plan_brain_without_a_cap_is_simply_not_held_but_with_one_it_is():
    mid = mission()
    assert budget.reserve(mid, brain_calls=1, tokens=5).keys() == {"tokens"}
    assert ev(mid, "refused") == []
    capped = mission({**CAPS, "brain_calls": 2})
    assert set(budget.reserve(capped, brain_calls=1)) == {"brain_calls"}
    assert row(capped, "brain_calls") == (2.0, 1.0, 0.0)
    budget.reserve(capped, brain_calls=1)
    with pytest.raises(budget.BudgetExceeded) as e:
        budget.reserve(capped, brain_calls=1)
    assert e.value.resource == "brain_calls"


def test_the_first_resource_that_does_not_fit_is_the_one_named_and_only_one_refusal_is_written():
    mid = mission()
    with pytest.raises(budget.BudgetExceeded) as e:
        budget.reserve(mid, tokens=101, usd=2.0, attempts=1)
    assert e.value.resource == "tokens"
    assert str(e.value) == "the tokens cap would be exceeded: spent 0 + reserved 0 + needed 101 is above the cap 100"
    refused = ev(mid, "refused")
    assert [r["resource"] for r in refused] == ["tokens"] and refused[0]["amount"] == 101.0
    assert row(mid, "attempts")[1] == 0.0  # the attempt that fitted was not kept


def test_a_resource_with_no_cap_row_is_refused_with_zeros_in_the_event():
    mid = mission()
    c = connect()
    c.execute("DELETE FROM budgets WHERE mission_id=? AND resource='usd'", (mid,))
    c.close()
    with pytest.raises(budget.BudgetExceeded) as e:
        budget.reserve(mid, usd=0.1)
    assert str(e.value) == "the usd cap would be exceeded: no cap was set"
    (r,) = ev(mid, "refused")
    assert (r["cap"], r["reserved"], r["spent"], r["amount"]) == (0.0, 0.0, 0.0, 0.1)
    assert r["step_id"] is None and r["reservation_id"] is None


def test_an_unknown_mission_is_a_key_error_and_writes_nothing():
    with pytest.raises(KeyError):
        budget.reserve("nope", tokens=1)
    assert q("SELECT count(*) FROM budget_reservations")[0][0] == 0


# ---------------------------------------------------------------- settling and releasing

def test_settle_and_release_events_name_what_was_charged_and_what_was_freed():
    mid = mission()
    h = budget.reserve(mid, tokens=40)
    budget.settle(h, tokens=25)
    (s,) = ev(mid, "settle")
    assert (s["resource"], s["amount"], s["reserved"], s["spent"], s["reservation_id"]) == \
        ("tokens", 25.0, 0.0, 25.0, h["tokens"])
    h2 = budget.reserve(mid, tokens=30)
    budget.release(h2)
    (r,) = ev(mid, "release")
    assert (r["amount"], r["reserved"], r["spent"]) == (30.0, 0.0, 25.0)
    assert row(mid, "tokens") == (100.0, 0.0, 25.0)  # a release never charges
    assert [x[0] for x in q("SELECT state FROM budget_reservations ORDER BY id")] == ["settled", "released"]
    assert ev(mid, "exhausted") == []
    budget.release(h2)  # already closed: left alone
    assert row(mid, "tokens") == (100.0, 0.0, 25.0)


def test_unknown_or_mismatched_reservations_are_key_errors():
    mid = mission()
    h = budget.reserve(mid, tokens=5)
    with pytest.raises(KeyError):
        budget.settle({"tokens": 99999})
    with pytest.raises(KeyError):
        budget.settle({"usd": h["tokens"]})
    with pytest.raises(KeyError):
        budget.release({"tokens": 99999})
    assert row(mid, "tokens")[1] == 5.0


def test_reaching_the_cap_writes_one_exhausted_event_and_not_a_second():
    mid = mission()
    a, b = budget.reserve(mid, tokens=50), budget.reserve(mid, tokens=50)
    budget.settle(a, tokens=100)
    (x,) = ev(mid, "exhausted")
    assert (x["resource"], x["amount"]) == ("tokens", 0.0)
    budget.settle(b, tokens=0)  # already at the cap: not exhausted a second time
    assert len(ev(mid, "exhausted")) == 1
    with pytest.raises(budget.BudgetExceeded):
        budget.reserve(mid, tokens=1)


def test_exhaustion_is_judged_with_the_float_tolerance_on_both_sides():
    eps = budget.EPS
    mid = mission({**CAPS, "usd": 1.0})
    h = budget.reserve(mid, usd=1.0 - eps)
    budget.settle(h, usd=1.0 - eps)  # exactly cap - EPS counts as used up
    assert len(ev(mid, "exhausted")) == 1
    mid2 = mission({**CAPS, "usd": 1.0})
    budget.charge(mid2, "usd", 1.0 - eps)
    tiny = budget.reserve(mid2, usd=1e-12)
    budget.settle(tiny, usd=0)  # was already at cap - EPS before this settle: no new event
    assert ev(mid2, "exhausted") == []
    mid3 = mission({**CAPS, "usd": 1.0})
    budget.settle(budget.reserve(mid3, usd=0.5), usd=0.5)
    assert ev(mid3, "exhausted") == []  # half way is not exhausted


def test_settling_an_already_closed_hold_is_refused():
    mid = mission()
    h = budget.reserve(mid, tokens=5)
    budget.settle(h, tokens=1)
    with pytest.raises(ValueError, match="already settled or released"):
        budget.settle(h, tokens=1)
    assert row(mid, "tokens") == (100.0, 0.0, 1.0)


# ---------------------------------------------------------------- charge and refuse_if_over

def test_charge_records_real_spend_and_only_real_spend():
    mid = mission()
    budget.charge(mid, "tokens", 0.5, step_id=None)
    assert row(mid, "tokens") == (100.0, 0.0, 0.5)
    (e,) = ev(mid, "settle")
    assert (e["amount"], e["spent"], e["reservation_id"]) == (0.5, 0.5, None)
    for nothing in (0, 0.0, -1, float("nan"), float("inf")):
        budget.charge(mid, "tokens", nothing)
    assert row(mid, "tokens") == (100.0, 0.0, 0.5) and len(ev(mid)) == 1
    budget.charge(mid, "brain_calls", 3)  # no such cap row: nothing to charge, nothing written
    assert len(ev(mid)) == 1
    budget.charge(mid, "tokens", 500)  # honest even past the cap
    assert row(mid, "tokens")[2] == 500.5


def test_refuse_if_over_names_the_used_up_resource_and_writes_the_refusal():
    mid = mission()
    c = connect()
    try:
        budget.refuse_if_over(c, mid, 7)  # nothing used up: silent
        assert ev(mid) == []
        budget.charge(mid, "usd", 5.0, conn=c)
        with pytest.raises(budget.BudgetExceeded) as e:
            budget.refuse_if_over(c, mid, 7)
    finally:
        c.close()
    assert e.value.resource == "usd"
    assert str(e.value) == "the usd cap is already used up: spent 5 + reserved 0 is above the cap 1"
    (r,) = ev(mid, "refused")
    assert (r["resource"], r["amount"], r["step_id"], r["reservation_id"]) == ("usd", 0.0, 7, None)
    # exactly at the cap is not over it
    mid2 = mission()
    budget.charge(mid2, "usd", 1.0)
    c2 = connect()
    try:
        budget.refuse_if_over(c2, mid2)
    finally:
        c2.close()


# ---------------------------------------------------------------- stale holds

def _step(c, mid, state, lease_until):
    sid = c.execute("SELECT id FROM mission_steps WHERE mission_id=?", (mid,)).fetchone()[0]
    c.execute("UPDATE mission_steps SET state=?, lease_until_ms=? WHERE id=?", (state, lease_until, sid))
    return sid


@pytest.mark.parametrize("state,spent", [("intent", 7.0), ("unknown", 7.0), ("claimed", 0.0), ("ready", 0.0)])
def test_release_stale_charges_a_step_that_may_have_acted_and_frees_the_rest(state, spent):
    mid = mission()
    c = connect()
    try:
        sid = _step(c, mid, state, 0)
        budget.reserve(mid, tokens=7, step_id=sid, conn=c)
        assert budget.release_stale(c) == 1
        assert row(mid, "tokens") == (100.0, 0.0, spent)
        assert ev(mid, "settle" if spent else "release")[-1]["amount"] == 7.0
        assert budget.release_stale(c) == 0
    finally:
        c.close()


def test_release_stale_leaves_a_live_runners_and_a_stepless_hold_alone():
    mid, other = mission(), mission()
    c = connect()
    try:
        sid = _step(c, mid, "claimed", l3.wall_ms() + 600_000)
        budget.reserve(mid, tokens=7, step_id=sid, conn=c)
        budget.reserve(other, tokens=9, conn=c)
        assert budget.release_stale(c) == 0
        assert row(mid, "tokens")[1] == 7.0 and row(other, "tokens")[1] == 9.0
    finally:
        c.close()


# ---------------------------------------------------------------- the transaction helper

def test_busy_is_true_for_locked_or_busy_only():
    for text, want in (("database is locked", True), ("database table is BUSY", True), ("locked", True),
                       ("busy", True), ("disk I/O error", False), ("", False)):
        assert budget._busy(sqlite3.OperationalError(text)) is want, text


class Scripted:
    """Stands in for a connection whose BEGIN IMMEDIATE fails `fails` times with `error`."""

    def __init__(self, fails, error="database is locked"):
        self.fails, self.error, self.begins, self.sql = fails, error, 0, []
        self.in_transaction = False

    def execute(self, sql, *a):
        self.sql.append(sql)
        if sql == "BEGIN IMMEDIATE":
            self.begins += 1
            if self.begins <= self.fails:
                raise sqlite3.OperationalError(self.error)
            self.in_transaction = True
        elif sql in ("COMMIT", "ROLLBACK"):
            self.in_transaction = False


@pytest.fixture
def sleeps(monkeypatch):
    got = []
    monkeypatch.setattr(budget.time, "sleep", lambda s: got.append(s))
    return got


def test_a_busy_database_is_retried_with_a_doubling_wait_capped_at_half_a_second(sleeps):
    c = Scripted(fails=3)
    assert budget._transaction(c, lambda cc: "done") == "done"
    assert c.begins == 4 and sleeps == pytest.approx([0.01, 0.02, 0.04])
    assert c.sql[-1] == "COMMIT"
    c = Scripted(fails=7)
    sleeps.clear()
    assert budget._transaction(c, lambda cc: 1) == 1
    assert sleeps == pytest.approx([0.01, 0.02, 0.04, 0.08, 0.16, 0.32, 0.5])


def test_it_gives_up_after_eight_tries_and_says_so(sleeps):
    c = Scripted(fails=99)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        budget._transaction(c, lambda cc: 1)
    assert c.begins == 8 and len(sleeps) == 7


def test_an_error_that_is_not_busy_is_raised_at_once(sleeps):
    c = Scripted(fails=99, error="disk I/O error")
    with pytest.raises(sqlite3.OperationalError, match="disk"):
        budget._transaction(c, lambda cc: 1)
    assert c.begins == 1 and sleeps == []


def test_work_that_fails_is_rolled_back_and_the_error_is_raised():
    c = connect()
    try:
        c.execute("CREATE TABLE IF NOT EXISTS scratch(x)")

        def work(cc):
            cc.execute("INSERT INTO scratch VALUES (1)")
            raise RuntimeError("no")

        with pytest.raises(RuntimeError):
            budget._transaction(c, work)
        assert not c.in_transaction
        assert c.execute("SELECT count(*) FROM scratch").fetchone()[0] == 0
    finally:
        c.close()


def test_inside_a_callers_transaction_failed_work_is_undone_but_the_callers_work_stays():
    c = connect()
    try:
        c.execute("CREATE TABLE IF NOT EXISTS scratch(x)")
        with tx(c):
            c.execute("INSERT INTO scratch VALUES (1)")

            def work(cc):
                cc.execute("INSERT INTO scratch VALUES (2)")
                raise RuntimeError("no")

            with pytest.raises(RuntimeError):
                budget._transaction(c, work)
            assert c.in_transaction
            assert [r[0] for r in c.execute("SELECT x FROM scratch")] == [1]
            budget._transaction(c, lambda cc: cc.execute("INSERT INTO scratch VALUES (3)"))  # the name was released
        assert sorted(r[0] for r in c.execute("SELECT x FROM scratch")) == [1, 3]
    finally:
        c.close()

