"""F20 rule 3: the write side of the memory store, checked by return values, rows and events. Fakes: none but
`store.emit` (made to fail, to leave a memory with no event) and `beliefs.add_belief` (a recording wrapper)."""
import dataclasses
import inspect
import json
import logging
import sqlite3
import time
import typing

import pytest

from tanishi.memory import store

T0 = "2026-01-01T00:00:00Z"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "core.db"))
    monkeypatch.delenv("DB_PATH", raising=False)
    monkeypatch.delenv("TANISHI_DB_PATH", raising=False)
    monkeypatch.setattr(store, "_REPAIRED", set())
    return tmp_path


def rows(home, sql, *args):
    c = sqlite3.connect(home / "core.db")
    c.row_factory = sqlite3.Row
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()


def mem(content, **kw):
    kw.setdefault("kind", "semantic")
    kw.setdefault("epistemic", "known")
    kw.setdefault("source", "owner")
    kw.setdefault("observed_at", T0)
    return store.remember(content, **kw)


def triple(content, s, p, o, **kw):
    return mem(content, subject=s, predicate=p, object=o, **kw)


# ---------------------------------------------------------------- constants, defaults, annotations


def test_constants_have_their_documented_values():
    assert store.DEFAULT_CONFIDENCE == {"known": 0.95, "believed": 0.6, "inferred": 0.5, "unknown": 0.0}
    assert store._STRENGTH == {"known": 3, "inferred": 2, "believed": 1, "unknown": 0}
    assert store.ANSWER_HITS == 5
    assert store.MODEL_TIMEOUT_S == 60.0
    assert store.DONT_KNOW == "I don't know."


def test_dataclasses_are_frozen_and_default_as_documented():
    hit = store.Hit(id="i", kind="semantic", epistemic="known", content="c", source="s", observed_at=T0,
                    expires_at=None, score=1.0)
    assert (hit.contradicts, hit.state, hit.confidence, hit.subject, hit.predicate, hit.object, hit.personal) == \
        ([], "live", 0.0, None, None, None, True)
    assert isinstance(hit.confidence, float)
    answer = store.Answer("unknown", "t", [], None)
    measurement = store.RetrievalMeasurement(value=0.0, per_kind={}, k=5, questions=[], measurement_id=1, event_id=None)
    for obj, field in ((hit, "id"), (answer, "text"), (measurement, "k")):
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(obj, field, "changed")


def test_public_signatures_are_keyword_only_where_documented():
    with pytest.raises(TypeError):
        store.remember("x", "semantic", "known", "owner", T0)  # kind, epistemic, source, observed_at are keyword-only
    with pytest.raises(TypeError):
        store.retrieve("x", ["semantic"])
    with pytest.raises(TypeError):
        store.answer("x", "claude-plan")
    with pytest.raises(TypeError):
        store.resolve_contradiction("a", "b", "why", "a")
    with pytest.raises(TypeError):
        store.measure_retrieval("nowhere.json", 5)
    params = inspect.signature
    assert params(store.retrieve).parameters["limit"].default == 5
    assert params(store.measure_retrieval).parameters["k"].default == 5
    assert params(store.remember).parameters["personal"].default is True
    assert params(store.remember).parameters["confidence"].default is None


@pytest.mark.parametrize("name", ["_emit", "_norm", "_overlap", "remember", "resolve_contradiction", "_tokens",
                                  "retrieve", "_partners", "answer", "_choose_brain", "_flat", "measure_retrieval"])
def test_annotations_resolve_to_real_types(name):
    # The module postpones annotations; resolving them here is what makes a broken `X | None` fail a test.
    hints = typing.get_type_hints(getattr(store, name))
    assert hints
    for hint in hints.values():
        assert "&" not in repr(hint)


def test_union_annotations_are_unions_with_none():
    assert typing.get_type_hints(store._emit)["return"] == (int | None)
    assert typing.get_type_hints(store._norm)["text"] == (str | None)
    assert typing.get_type_hints(store._norm)["return"] == (str | None)
    assert typing.get_type_hints(store._overlap)["a_to"] == (str | None)
    assert typing.get_type_hints(store.remember)["expires_at"] == (str | None)
    assert typing.get_type_hints(store.remember)["confidence"] == (float | None)
    assert typing.get_type_hints(store.resolve_contradiction)["keep"] == (str | None)
    assert typing.get_type_hints(store.retrieve)["kinds"] == (list[str] | None)
    assert typing.get_type_hints(store._partners)["when"] == (str | None)
    assert typing.get_type_hints(store.answer)["brain"] == (str | None)
    assert typing.get_type_hints(store._choose_brain)["return"] == tuple[str | None, bool]
    assert typing.get_type_hints(store._flat)["text"] == (str | None)


# ---------------------------------------------------------------- _emit, _instant, _overlap


def test_emit_returns_the_event_id_and_fails_open(monkeypatch):
    monkeypatch.setattr(store, "emit", lambda kind, payload, actor: 41)
    assert store._emit("k", {}) == 41

    def down(kind, payload, actor):
        raise RuntimeError("the event log is down")
    monkeypatch.setattr(store, "emit", down)
    assert store._emit("k", {"content": "personal"}) is None


@pytest.fixture
def zone(monkeypatch):
    """A machine clock that is not UTC, so a naive time is told apart from a UTC one."""
    monkeypatch.setenv("TZ", "Asia/Kolkata")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_instant_is_utc_text_for_every_accepted_form(zone):
    assert store._instant("2026-01-01T00:00:00Z", "x") == "2026-01-01T00:00:00.000000+00:00"
    assert store._instant("2026-01-01T00:00:00z", "x") == "2026-01-01T00:00:00.000000+00:00"
    assert store._instant("  2026-03-04T05:06:07Z  ", "x") == "2026-03-04T05:06:07.000000+00:00"
    assert store._instant("2026-01-01T02:00:00+02:00", "x") == "2026-01-01T00:00:00.000000+00:00"
    assert store._instant("2026-01-01T00:30:00-05:00", "x") == "2026-01-01T05:30:00.000000+00:00"
    assert store._instant("2026-01-01T10:00:00", "x") == "2026-01-01T10:00:00.000000+00:00"  # naive means UTC
    assert store._instant("2026-01-01", "x") == "2026-01-01T00:00:00.000000+00:00"
    assert store._instant("2026-01-01T00:00:00.5Z", "x") == "2026-01-01T00:00:00.500000+00:00"


@pytest.mark.parametrize("value", [None, 5, "", "   ", b"2026-01-01"])
def test_instant_refuses_a_missing_or_non_text_value(value):
    with pytest.raises(ValueError) as e:
        store._instant(value, "when")
    assert str(e.value) == "when must be an ISO 8601 date or time"


@pytest.mark.parametrize("value", ["yesterday", "2026-13-45", "Z", "z"])
def test_instant_refuses_unparseable_text_and_names_the_value(value):
    with pytest.raises(ValueError) as e:
        store._instant(value, "when")
    assert str(e.value) == f"when must be an ISO 8601 date or time, got {value!r}"


def test_overlap_is_half_open_on_both_sides():
    assert store._overlap("a", "c", "b", "d") is True
    assert store._overlap("b", "d", "a", "c") is True
    assert store._overlap("a", "b", "b", "c") is False  # they touch at b and share no instant
    assert store._overlap("b", "c", "a", "b") is False
    assert store._overlap("a", "c", "a", "c") is True
    assert store._overlap("a", "d", "b", "c") is True  # one inside the other
    assert store._overlap("b", "c", "a", "d") is True
    assert store._overlap("a", None, "z", None) is True  # two open ends
    assert store._overlap("a", None, "b", "c") is True
    assert store._overlap("b", "c", "a", None) is True
    assert store._overlap("a", "b", "c", None) is False
    assert store._overlap("c", None, "a", "b") is False


def test_norm_folds_case_space_and_unicode():
    assert store._norm(None) is None
    assert store._norm("  Bergen \n City ") == "bergen city"
    assert store._norm("e\u0301") == "\u00e9"


# ---------------------------------------------------------------- remember: validation


@pytest.mark.parametrize("bad", [
    {"expires_at": T0},  # not after observed_at
    {"epistemic": "inferred", "derived_from": None},
    {"epistemic": "inferred", "derived_from": []},
    {"epistemic": "inferred", "derived_from": [""]},
    {"epistemic": "inferred", "derived_from": [5]},
    {"epistemic": "inferred", "derived_from": ["ok", 5]},
    {"epistemic": "inferred", "derived_from": "abcdef"},
    {"derived_from": "abcdef"},
    {"derived_from": [5]},
    {"derived_from": ["ok", None]},
    {"subject": 5}, {"predicate": 5}, {"object": 5}, {"subject": b"x"},
    {"confidence": -0.5}, {"confidence": 1.5}, {"confidence": 2}, {"confidence": True}, {"confidence": "0.5"},
    {"confidence": None, "epistemic": "sure"},
])
def test_invalid_memory_is_refused_and_nothing_is_written(home, bad):
    with pytest.raises(ValueError):
        mem("Pip is a parrot", **bad)
    assert rows(home, "SELECT * FROM memories") == []


@pytest.mark.parametrize("good", [
    {"confidence": 0.0}, {"confidence": 1.0}, {"confidence": 1}, {"confidence": 0},
    {"derived_from": []}, {"derived_from": ["some-id"]},
    {"epistemic": "inferred", "derived_from": ["some-id"]},
    {"subject": "s", "predicate": "p", "object": "o"},
    {"subject": "", "predicate": "", "object": ""},
])
def test_valid_memory_is_accepted_and_keeps_what_was_given(home, good):
    mid = mem("Pip is a parrot", **good)
    row = rows(home, "SELECT * FROM memories")[0]
    assert row["id"] == mid
    if "confidence" in good:
        assert row["confidence"] == float(good["confidence"])


def test_an_expiry_one_microsecond_after_the_observation_is_allowed(home):
    mem("Short lived", observed_at="2026-01-01T00:00:00.000000Z", expires_at="2026-01-01T00:00:00.000001Z")
    assert len(rows(home, "SELECT * FROM memories")) == 1


def test_default_confidence_follows_the_mark(home):
    for epistemic, expected in (("known", 0.95), ("believed", 0.6), ("unknown", 0.0)):
        mem(f"A {epistemic} thing", epistemic=epistemic)
    got = {r["epistemic"]: r["confidence"] for r in rows(home, "SELECT * FROM memories")}
    assert got == {"known": 0.95, "believed": 0.6, "unknown": 0.0}
    mem("An inferred thing", epistemic="inferred", derived_from=["x"])
    assert rows(home, "SELECT confidence FROM memories WHERE epistemic = 'inferred'")[0][0] == 0.5


# ---------------------------------------------------------------- repair of lost events


def _payloads(home, kind):
    return [json.loads(r["payload"]) for r in rows(home, "SELECT payload FROM events WHERE kind = ? ORDER BY id", kind)]


def _lose_the_events(monkeypatch):
    real = store.emit

    def down(*a, **k):
        raise RuntimeError("killed before the event")
    monkeypatch.setattr(store, "emit", down)
    return real


def test_repair_writes_the_events_a_killed_process_never_wrote(home, monkeypatch, caplog):
    real = _lose_the_events(monkeypatch)
    a = triple("Vexlor lives in Bergen", "Vexlor", "lives in", "Bergen")
    b = triple("Vexlor lives in Oslo", "Vexlor", "lives in", "Oslo")
    assert rows(home, "SELECT * FROM events WHERE kind IN ('memory_written', 'memory_contradiction')") == []
    assert rows(home, "SELECT event_id FROM memory_contradictions")[0][0] is None
    monkeypatch.setattr(store, "emit", real)
    monkeypatch.setattr(store, "_REPAIRED", set())
    with caplog.at_level(logging.WARNING, logger=store.logger.name):
        c = mem("Plain note")
    assert "repaired 2 memory_written and 1 memory_contradiction events" in caplog.text
    written = _payloads(home, "memory_written")
    assert [p["id"] for p in written] == [a, b, c]  # the late ones first, oldest first
    assert [p.get("late") for p in written] == [True, True, None]
    assert all("content" not in p for p in written)  # personal memory carries no text in an event
    late = _payloads(home, "memory_contradiction")
    assert len(late) == 1 and late[0]["late"] is True
    assert rows(home, "SELECT event_id FROM memory_contradictions")[0][0] is not None


def test_repair_logs_a_gap_even_when_only_one_kind_of_event_was_lost(home, monkeypatch, caplog):
    real = _lose_the_events(monkeypatch)
    a = mem("Lonely note")
    monkeypatch.setattr(store, "emit", real)
    monkeypatch.setattr(store, "_REPAIRED", set())
    with caplog.at_level(logging.WARNING, logger=store.logger.name):
        mem("Another note")
    assert "repaired 1 memory_written and 0 memory_contradiction events" in caplog.text
    assert _payloads(home, "memory_written")[0]["id"] == a


def test_repair_is_silent_when_nothing_was_lost_and_runs_once_per_database(home, monkeypatch, caplog):
    with caplog.at_level(logging.WARNING, logger=store.logger.name):
        mem("First")
        mem("Second")
    assert "repaired" not in caplog.text
    real = _lose_the_events(monkeypatch)
    lost = mem("Lost after the first repair")
    monkeypatch.setattr(store, "emit", real)
    mem("Third")  # the database is already in _REPAIRED, so the lost event is left for the next process
    assert lost not in {p["id"] for p in _payloads(home, "memory_written")}


def test_repair_leaves_the_pair_unmarked_when_its_event_cannot_be_written(home, monkeypatch):
    _lose_the_events(monkeypatch)
    triple("Vexlor lives in Bergen", "Vexlor", "lives in", "Bergen")
    triple("Vexlor lives in Oslo", "Vexlor", "lives in", "Oslo")
    monkeypatch.setattr(store, "_REPAIRED", set())
    mem("Still down")  # repair runs, emit still fails
    assert rows(home, "SELECT event_id FROM memory_contradictions")[0][0] is None


# ---------------------------------------------------------------- contradictions found on write


def test_same_triple_different_object_contradicts_and_both_become_contested(home):
    a = triple("Vexlor lives in Bergen", "Vexlor", "lives in", "Bergen")
    b = triple("Vexlor lives in Oslo", " vexlor ", "LIVES  IN", "Oslo")
    pair = rows(home, "SELECT * FROM memory_contradictions")
    assert len(pair) == 1 and (pair[0]["memory_id"], pair[0]["other_id"]) == tuple(sorted((a, b)))
    assert {r["id"]: r["state"] for r in rows(home, "SELECT id, state FROM memories")} == {a: "contested", b: "contested"}
    assert store.contradictions(a) == [b]


def test_the_same_object_is_not_a_contradiction(home):
    triple("Vexlor lives in Bergen", "Vexlor", "lives in", "Bergen")
    triple("Vexlor is from Bergen", "vexlor", "lives in", " BERGEN ")
    assert rows(home, "SELECT * FROM memory_contradictions") == []


@pytest.mark.parametrize("other", [
    {"subject": "Mira", "predicate": "lives in", "object": "Oslo"},
    {"subject": "Vexlor", "predicate": "works in", "object": "Oslo"},
])
def test_a_different_subject_or_predicate_is_not_a_contradiction(home, other):
    triple("Vexlor lives in Bergen", "Vexlor", "lives in", "Bergen")
    mem("Somewhere else", **other)
    assert rows(home, "SELECT * FROM memory_contradictions") == []


def test_a_gap_or_a_retired_memory_is_not_contradicted(home):
    a = triple("Vexlor lives in Bergen", "Vexlor", "lives in", "Bergen")
    triple("Vexlor's home is not recorded", "Vexlor", "lives in", "Oslo", epistemic="unknown")
    assert rows(home, "SELECT * FROM memory_contradictions") == []  # a new gap contradicts nothing
    triple("Vexlor lives in Bergen again", "Vexlor", "lives in", "Rome", epistemic="unknown")
    b = triple("Vexlor lives in Oslo", "Vexlor", "lives in", "Oslo")
    c = triple("Vexlor lives in Rome", "Vexlor", "lives in", "Rome")
    pairs = {(r["memory_id"], r["other_id"]) for r in rows(home, "SELECT * FROM memory_contradictions")}
    assert pairs == {tuple(sorted(p)) for p in ((a, b), (a, c), (b, c))}  # the gaps are in none of them
    store.resolve_contradiction(a, b, "owner corrected", keep=a)
    d = triple("Vexlor lives in Paris", "Vexlor", "lives in", "Paris")
    now = {(r["memory_id"], r["other_id"]) for r in rows(home, "SELECT * FROM memory_contradictions")}
    assert not any(b in p and d in p for p in now)  # b is retired: d does not contradict it


def test_an_unknown_memory_with_a_full_triple_contradicts_nothing(home):
    triple("Vexlor lives in Bergen", "Vexlor", "lives in", "Bergen")
    u = triple("Vexlor might live in Oslo", "Vexlor", "lives in", "Oslo", epistemic="unknown")
    assert rows(home, "SELECT * FROM memory_contradictions") == []
    assert rows(home, "SELECT state FROM memories WHERE id = ?", u)[0][0] == "live"


@pytest.mark.parametrize("partial", [
    {"subject": "Vexlor", "predicate": "lives in"},  # no object
    {"subject": "Vexlor", "object": "Oslo"},  # no predicate
    {"predicate": "lives in", "object": "Oslo"},  # no subject
    {"subject": "", "predicate": "lives in", "object": "Oslo"},
    {"subject": "Vexlor", "predicate": "", "object": "Oslo"},
])
def test_a_memory_without_a_full_triple_contradicts_nothing(home, partial):
    triple("Vexlor lives in Bergen", "Vexlor", "lives in", "Bergen")
    triple("Other", "", "lives in", "Rome")
    triple("Other two", "Vexlor", "", "Rome")
    mem("Partial", **partial)
    assert rows(home, "SELECT * FROM memory_contradictions") == []


def test_an_empty_subject_never_contradicts_another_empty_subject(home):
    triple("one", "", "lives in", "Bergen")
    triple("two", "", "lives in", "Oslo")
    assert rows(home, "SELECT * FROM memory_contradictions") == []


def test_an_empty_object_is_a_value_and_contradicts_a_different_one(home):
    triple("Vexlor has no pet name", "Vexlor", "pet", "")
    triple("Vexlor's pet is Pip", "Vexlor", "pet", "Pip")
    assert len(rows(home, "SELECT * FROM memory_contradictions")) == 1


def test_contradiction_events_point_back_at_the_pair(home):
    a = triple("Vexlor lives in Bergen", "Vexlor", "lives in", "Bergen")
    b = triple("Vexlor lives in Oslo", "Vexlor", "lives in", "Oslo")
    events = _payloads(home, "memory_contradiction")
    assert len(events) == 1 and {events[0]["memory_id"], events[0]["other_id"]} == {a, b}
    assert rows(home, "SELECT event_id FROM memory_contradictions")[0][0] is not None


# ---------------------------------------------------------------- the belief link


@pytest.fixture
def belief_calls(monkeypatch):
    from tanishi.core_state import beliefs

    calls = []
    real = beliefs.add_belief

    def spy(*args):
        calls.append(args)
        return real(*args)
    monkeypatch.setattr(beliefs, "add_belief", spy)
    return calls


def _belief_id(home, mid):
    return rows(home, "SELECT belief_id FROM memories WHERE id = ?", mid)[0][0]


def test_a_semantic_triple_becomes_a_belief(home, belief_calls):
    mid = triple("Vexlor lives in Bergen", "Vexlor", "lives in", "Bergen", confidence=0.7, source="file:notes.md")
    assert belief_calls == [("Vexlor", "lives in", "Bergen", 0.7, "file:notes.md")]
    assert _belief_id(home, mid) is not None
    assert len(rows(home, "SELECT * FROM beliefs")) == 1


def test_a_triple_with_an_empty_object_still_becomes_a_belief(home, belief_calls):
    mid = triple("Vexlor has no pet name", "Vexlor", "pet", "")
    assert belief_calls == [("Vexlor", "pet", "", 0.95, "owner")]
    assert _belief_id(home, mid) is not None


@pytest.mark.parametrize("kw", [
    {"kind": "episodic"}, {"kind": "procedural"}, {"kind": "temporal"}, {"kind": "failure"},
    {"epistemic": "unknown"},
])
def test_only_a_semantic_memory_that_is_not_a_gap_becomes_a_belief(home, belief_calls, kw):
    mid = triple("Vexlor lives in Bergen", "Vexlor", "lives in", "Bergen", **kw)
    assert belief_calls == [] and _belief_id(home, mid) is None


@pytest.mark.parametrize("partial", [
    {"subject": "Vexlor", "predicate": "lives in"},
    {"subject": "Vexlor", "object": "Bergen"},
    {"predicate": "lives in", "object": "Bergen"},
    {"subject": "", "predicate": "lives in", "object": "Bergen"},
    {"subject": "Vexlor", "predicate": "", "object": "Bergen"},
    {},
])
def test_a_memory_without_a_full_triple_does_not_become_a_belief(home, belief_calls, partial):
    mid = mem("Vexlor lives in Bergen", **partial)
    assert belief_calls == [] and _belief_id(home, mid) is None


def test_a_failing_belief_never_fails_the_memory(home, monkeypatch, caplog):
    from tanishi.core_state import beliefs

    def broken(*args):
        raise RuntimeError("beliefs are down")
    monkeypatch.setattr(beliefs, "add_belief", broken)
    with caplog.at_level(logging.WARNING, logger=store.logger.name):
        mid = triple("Vexlor lives in Bergen", "Vexlor", "lives in", "Bergen")
    assert _belief_id(home, mid) is None and "could not link a belief" in caplog.text
    assert "RuntimeError" in caplog.text and "Bergen" not in caplog.text


OLD = {"observed_at": "2025-01-01T00:00:00Z", "expires_at": "2025-06-01T00:00:00Z"}


@pytest.mark.parametrize("peer,linked", [
    (("Vexlor", "lives in", "Oslo", OLD), False),  # same subject and predicate, other object, another time: no belief
    (("Mira", "lives in", "Oslo", OLD), True),  # another subject
    (("Vexlor", "works in", "Oslo", OLD), True),  # another predicate
    (("Vexlor", "lives in", "Bergen", OLD), True),  # the same object
    (("Vexlor", "lives in", "Oslo", {}), True),  # another object at the same time: a contradiction, and a belief
])
def test_a_belief_is_linked_unless_the_value_held_at_another_time(home, belief_calls, peer, linked):
    s, p, o, window = peer
    triple("Earlier fact", s, p, o, **window)
    belief_calls.clear()
    mid = triple("Vexlor lives in Bergen", "Vexlor", "lives in", "Bergen")
    assert (_belief_id(home, mid) is not None) is linked
    assert len(belief_calls) == (1 if linked else 0)


def test_a_retired_or_gap_peer_does_not_block_the_belief(home, belief_calls):
    triple("Earlier gap", "Vexlor", "lives in", "Oslo", epistemic="unknown", **OLD)
    mid = triple("Vexlor lives in Bergen", "Vexlor", "lives in", "Bergen")
    assert _belief_id(home, mid) is not None


# ---------------------------------------------------------------- resolve_contradiction


def _pair(home):
    a = triple("Vexlor lives in Bergen", "Vexlor", "lives in", "Bergen")
    b = triple("Vexlor lives in Oslo", "Vexlor", "lives in", "Oslo")
    return a, b


@pytest.mark.parametrize("resolution", [None, 5, "", "   "])
def test_a_resolution_must_be_text_and_nonblank(home, resolution):
    a, b = _pair(home)
    with pytest.raises(ValueError) as e:
        store.resolve_contradiction(a, b, resolution)
    assert "needs a resolution" in str(e.value)
    assert rows(home, "SELECT state FROM memory_contradictions")[0][0] == "open"


def test_keep_must_be_one_of_the_pair(home):
    a, b = _pair(home)
    with pytest.raises(ValueError, match="keep must be one of the two memories"):
        store.resolve_contradiction(a, b, "why", keep="not-an-id")
    assert rows(home, "SELECT state FROM memory_contradictions")[0][0] == "open"
    store.resolve_contradiction(b, a, "why", keep=None)  # either order, no winner
    assert rows(home, "SELECT state, resolution FROM memory_contradictions")[0][:] == ("resolved", "why")
    assert {r["state"] for r in rows(home, "SELECT state FROM memories")} == {"live"}  # neither retired, both back live


def test_resolving_the_same_pair_twice_is_a_lookup_error(home):
    a, b = _pair(home)
    store.resolve_contradiction(a, b, "first", keep=a)
    with pytest.raises(LookupError):
        store.resolve_contradiction(a, b, "second")
    with pytest.raises(LookupError):
        store.resolve_contradiction("no-such", "other", "x")


def test_a_memory_in_another_open_contradiction_stays_contested(home):
    a = triple("Vexlor lives in Bergen", "Vexlor", "lives in", "Bergen")
    b = triple("Vexlor lives in Oslo", "Vexlor", "lives in", "Oslo")
    c = triple("Vexlor lives in Rome", "Vexlor", "lives in", "Rome")
    store.resolve_contradiction(a, b, "a and b settled")  # c still disagrees with both
    assert {r["id"]: r["state"] for r in rows(home, "SELECT id, state FROM memories")} == \
        {a: "contested", b: "contested", c: "contested"}
    store.resolve_contradiction(a, c, "a and c settled", keep=c)
    states = {r["id"]: r["state"] for r in rows(home, "SELECT id, state FROM memories")}
    assert states[a] == "retired" and states[c] == "contested" and states[b] == "contested"
    store.resolve_contradiction(b, c, "last", keep=b)
    states = {r["id"]: (r["state"], r["superseded_by"]) for r in rows(home, "SELECT id, state, superseded_by FROM memories")}
    assert states == {a: ("retired", c), b: ("live", None), c: ("retired", b)}


# ---------------------------------------------------------------- a write that fails is not kept


def test_a_failing_write_raises_its_own_error_and_leaves_no_row_or_event(home, monkeypatch):
    mem("Already here")
    events_before = len(rows(home, "SELECT * FROM events"))

    def broken(conn, record):
        raise RuntimeError("disk trouble")
    monkeypatch.setattr(store.l3, "insert", broken)
    with pytest.raises(RuntimeError, match="disk trouble"):
        mem("Never stored")
    assert [r["content"] for r in rows(home, "SELECT content FROM memories")] == ["Already here"]
    assert len(rows(home, "SELECT * FROM events")) == events_before
