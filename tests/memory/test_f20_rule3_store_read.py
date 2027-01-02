"""F20 rule 3: the read side of the memory store: stemming, tokens, BM25 scores, retrieval order, contradiction
partners. Pure functions are called directly with hand-made inputs; the rest uses a temporary Core State database."""
import sqlite3
from pathlib import Path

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


def mem(content, **kw):
    kw.setdefault("kind", "semantic")
    kw.setdefault("epistemic", "known")
    kw.setdefault("source", "owner")
    kw.setdefault("observed_at", T0)
    return store.remember(content, **kw)


# ---------------------------------------------------------------- _stem


@pytest.mark.parametrize("word,stem", [
    ("cities", "city"), ("dries", "dry"), ("fries", "fry"), ("lies", "lie"),
    ("ties", "tie"),  # four letters: too short for the -ies rule, so only the plural -s goes
    ("ies", "ies"), ("boxes", "box"), ("buses", "bus"), ("axes", "ax"),
    ("xes", "xes"), ("zes", "zes"),  # three letters: too short to strip
    ("yes", "yes"), ("gas", "gas"), ("bus", "bus"), ("is", "is"),
    ("cats", "cat"), ("dogs", "dog"), ("berths", "berth"),
    ("glass", "glass"), ("kiss", "kiss"), ("class", "class"),  # -ss is not a plural
    ("docking", "dock"), ("singing", "sing"), ("jumped", "jump"), ("lovely", "love"), ("fixedly", "fixed"),
    ("string", "string"), ("spring", "spring"), ("ring", "ring"),  # too short to lose -ing
    ("strings", "string"), ("baked", "baked"), ("hated", "hated"), ("early", "early"), ("ed", "ed"),
    ("waited", "wait"), ("harbours", "harbour"),
    ("walkeding", "walked"),  # only one suffix is removed
])
def test_stem_folds_one_form_per_word(word, stem):
    assert store._stem(word) == stem


# ---------------------------------------------------------------- _tokens


def test_tokens_keep_content_words_digits_and_two_letter_words():
    assert store._tokens("Q 7 qx zz The Harbour's 42 docks") == ["7", "qx", "zz", "harbour", "42", "dock"]


def test_tokens_drop_stop_words_one_letter_words_and_nothing_else():
    assert store._tokens("a b c") == []
    assert store._tokens(None) == []
    assert store._tokens("") == []
    assert store._tokens("The ferry called Osprey, named yes") == ["ferry", "osprey"]
    assert store._tokens("Caf\u00e9 \u2019s") == ["caf\u00e9"]


# ---------------------------------------------------------------- _bm25


class Row(dict):
    """A stand-in row: _bm25 only passes rows through."""


def _docs(*token_lists):
    return [(Row(i=i), list(t)) for i, t in enumerate(token_lists)]


def test_bm25_of_nothing_is_nothing():
    assert store._bm25({"alpha"}, []) == []
    assert store._bm25({"alpha"}, _docs(["beta"], ["gamma"])) == []
    assert store._bm25({"alpha"}, _docs([], [])) == []


def test_bm25_scores_match_the_okapi_formula_by_hand():
    docs = _docs(["alpha", "beta", "beta"], ["alpha", "gamma"], ["beta"], ["delta", "delta", "alpha", "epsilon", "zeta"])
    scored = store._bm25({"alpha", "beta", "omega"}, docs)
    assert [row["i"] for _, row in scored] == [0, 1, 2, 3]  # every document that shares a word, in order
    assert [s for s, _ in scored] == pytest.approx(
        [1.2732022440489557, 0.4014666810845267, 0.9371040094721048, 0.2672301437559544], rel=1e-12)


def test_bm25_single_document_is_the_log_of_four_thirds():
    import math

    ((score, _),) = store._bm25({"alpha"}, _docs(["alpha", "beta"]))
    assert score == pytest.approx(math.log(4 / 3), rel=1e-12)


def test_bm25_rewards_repeats_and_short_documents_and_rare_words():
    docs = _docs(["rare", "common"], ["common", "filler", "filler", "filler"], ["common", "common"])
    by = {row["i"]: s for s, row in store._bm25({"rare", "common"}, docs)}
    assert by[0] > by[2] > by[1]
    solo = {row["i"]: s for s, row in store._bm25({"common"}, _docs(["common"] * 3 + ["x"], ["common"] + ["y"] * 6, ["z"]))}
    assert solo[0] > solo[1] > 0 and 2 not in solo


# ---------------------------------------------------------------- retrieve


def test_retrieve_score_is_rounded_to_six_places(home):
    mem("Zorbax keeps parrots")
    (hit,) = store.retrieve("zorbax")
    assert hit.score == 0.287682  # ln(4/3) to six places: not five, not seven


def test_retrieve_returns_at_most_limit_and_nothing_for_a_limit_below_one(home):
    for i in range(3):
        mem(f"Lantern number {i} hangs in the boathouse")
    assert len(store.retrieve("lantern boathouse", limit=1)) == 1
    assert len(store.retrieve("lantern boathouse", limit=2)) == 2
    assert len(store.retrieve("lantern boathouse")) == 3
    assert store.retrieve("lantern boathouse", limit=0) == []
    assert store.retrieve("lantern boathouse", limit=-1) == []


def test_retrieve_with_no_room_does_not_even_open_the_database(home):
    assert store.retrieve("lantern", limit=0) == []
    assert store.retrieve("lantern", limit=-1) == []
    assert not (home / "core.db").exists()


def test_equally_good_memories_come_newest_first(home):
    old = mem("Kestrel docks at berth twelve", observed_at="2026-01-01T00:00:00Z")
    new = mem("Kestrel docks at berth twelve", observed_at="2026-03-01T00:00:00Z")
    mid = mem("Kestrel docks at berth twelve", observed_at="2026-02-01T00:00:00Z")
    hits = store.retrieve("Kestrel berth")
    assert [h.id for h in hits] == [new, mid, old]
    assert len({h.score for h in hits}) == 1


def test_a_better_score_beats_a_newer_date(home):
    best = mem("Kestrel berth twelve", observed_at="2026-01-01T00:00:00Z")
    worse = mem("Kestrel docks somewhere near the long grey pier", observed_at="2026-03-01T00:00:00Z")
    assert [h.id for h in store.retrieve("Kestrel berth twelve")] == [best, worse]


def test_retrieve_serves_only_what_is_valid_at_the_time_asked(home):
    a = mem("Vexlor lives in Bergen", observed_at="2026-01-01T00:00:00Z", expires_at="2026-06-01T00:00:00Z")
    b = mem("Vexlor lives in Oslo", observed_at="2026-06-01T00:00:00Z")
    assert [h.id for h in store.retrieve("Vexlor lives")] == [b]
    assert [h.id for h in store.retrieve("Vexlor lives", as_of="2026-03-01T00:00:00Z")] == [a]
    assert [h.id for h in store.retrieve("Vexlor lives", as_of="2026-06-01T00:00:00Z")] == [b]  # expiry is exclusive
    assert store.retrieve("Vexlor lives", as_of="2025-12-31T00:00:00Z") == []
    assert [h.id for h in store.retrieve("Vexlor lives", kinds=["semantic"])] == [b]
    assert store.retrieve("Vexlor lives", kinds=["episodic"]) == []
    with pytest.raises(ValueError):
        store.retrieve("Vexlor lives", kinds=["dream"])


def test_a_hit_carries_every_mark_of_its_memory(home):
    mid = mem("Vexlor lives in Bergen", subject="Vexlor", predicate="lives in", object="Bergen", confidence=0.8,
              personal=False, expires_at="2099-01-01T00:00:00Z")
    (hit,) = store.retrieve("Bergen")
    assert (hit.id, hit.kind, hit.epistemic, hit.source, hit.state, hit.confidence) == \
        (mid, "semantic", "known", "owner", "live", 0.8)
    assert (hit.subject, hit.predicate, hit.object, hit.personal, hit.contradicts) == \
        ("Vexlor", "lives in", "Bergen", False, [])
    assert hit.observed_at.startswith("2026-01-01") and hit.expires_at.startswith("2099-01-01")


# ---------------------------------------------------------------- partners


def _conflicting_trio(home):
    x = mem("Vexlor lives in Bergen", subject="Vexlor", predicate="lives in", object="Bergen",
            observed_at="2026-01-01T00:00:00Z", expires_at="2026-02-01T00:00:00Z")
    y = mem("Vexlor lives in Oslo", subject="Vexlor", predicate="lives in", object="Oslo")
    z = mem("Vexlor lives in Rome", subject="Vexlor", predicate="lives in", object="Rome")
    return x, y, z


def test_partners_skip_a_pair_whose_other_side_is_no_longer_valid_and_keep_the_rest(home):
    x, y, z = _conflicting_trio(home)
    # x expired on 1 February: the pair (x, y) is the oldest row, and the later pair (y, z) must still be read.
    assert store.contradictions(y) == [z]
    assert store.contradictions(z) == [y]
    assert store.contradictions(x) == []


def test_partners_at_an_earlier_time_include_the_memory_that_was_still_valid(home):
    x, y, z = _conflicting_trio(home)
    con = sqlite3.connect(home / "core.db")
    con.row_factory = sqlite3.Row
    try:
        got = store._partners(con, [x, y, z], "2026-01-15T00:00:00.000000+00:00")
    finally:
        con.close()
    assert sorted(got[x]) == sorted([y, z]) and sorted(got[y]) == sorted([x, z]) and sorted(got[z]) == sorted([x, y])


def test_partners_of_nothing_is_an_empty_map(home):
    mem("Something")
    con = sqlite3.connect(home / "core.db")
    con.row_factory = sqlite3.Row
    try:
        assert store._partners(con, []) == {}
        assert store._partners(con, ["no-such"]) == {"no-such": []}
    finally:
        con.close()


def test_a_hit_lists_the_ids_it_disagrees_with(home):
    a = mem("Vexlor lives in Bergen", subject="Vexlor", predicate="lives in", object="Bergen")
    b = mem("Vexlor lives in Oslo", subject="Vexlor", predicate="lives in", object="Oslo")
    hits = {h.id: h for h in store.retrieve("Vexlor lives")}
    assert hits[a].contradicts == [b] and hits[b].contradicts == [a]
    assert {h.state for h in hits.values()} == {"contested"}


def test_db_file_is_not_created_by_the_pure_helpers(home):
    store._stem("dogs")
    store._tokens("dogs")
    assert not Path(home / "core.db").exists()
