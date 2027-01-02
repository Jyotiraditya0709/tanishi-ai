"""F07 strengthener (rule 3): exact behaviour of the small text and memory helpers F07 added.

Covers tanishi.memory.relevance, tanishi.core.chat_context, tanishi.memory.manager, tanishi.memory.auto_learn,
tanishi.skills.skill_feedback and tanishi.voice._deps. Every expectation is a value worked out by hand. The fixtures
are invented sentences about pets and buildings, never anyone's own words."""
from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
import math
import re
import sqlite3
import sys
import typing
from pathlib import Path

import pytest

relevance = importlib.import_module("tanishi.memory.relevance")
chat_context = importlib.import_module("tanishi.core.chat_context")
manager = importlib.import_module("tanishi.memory.manager")
auto_learn = importlib.import_module("tanishi.memory.auto_learn")
skill_feedback = importlib.import_module("tanishi.skills.skill_feedback")
deps = importlib.import_module("tanishi.voice._deps")


# ---------------------------------------------------------------- tanishi.memory.relevance


@pytest.mark.parametrize("word, folded", [
    ("parrot's", "parrot"),   # possessive
    ("ox's", "ox"),           # too short for the plural rule to do the job by accident
    ("ox’s", "ox"),           # typographic apostrophe
    ("parrots'", "parrot"),
    ("bus''s", "bus"),        # only one possessive suffix is taken off
    ("cries", "cry"),         # ies -> y needs more than four letters
    ("pies", "pie"),          # four letters: plain plural
    ("ponies", "pony"),
    ("boxes", "box"),         # es after s, x or z
    ("axes", "ax"),
    ("buses", "bus"),
    ("xes", "xes"),           # three letters: left alone
    ("boxer", "boxer"),       # a word that is not a plural
    ("cats", "cat"),
    ("bus", "bus"),           # three letters: left alone
    ("glass", "glass"),       # ss is not a plural
    ("boat", "boat"),
    ("Parrot", "parrot"),
    ("don't", "dont"),
])
def test_fold_gives_one_form_per_word(word, folded):
    assert relevance._fold(word) == folded


def test_content_words_drop_stop_words_short_words_and_folded_stop_words():
    assert relevance.content_words("What is my parrot's name?") == {"parrot", "name"}
    assert relevance.content_words("ox") == {"ox"}          # two letters are kept
    assert relevance.content_words("x") == set()            # one letter is not
    assert relevance.content_words("tells") == set()        # folds to the stop word "tell"
    assert relevance.content_words("Parrots and ponies") == {"parrot", "pony"}
    assert relevance.content_words("") == set()
    assert relevance.content_words(None) == set()


def test_rank_scores_by_rarity_and_rounds_to_four_places():
    docs = ["parrot", "parrot", "cat"]
    ranked = relevance.rank("parrot", docs, 5)
    # n = 3 documents, the word is in 2 of them: log(1 + 3/2) = 0.91629...
    assert ranked == [(0, 0.9163), (1, 0.9163)]


def test_rank_counts_document_frequency_only_from_documents_that_hold_the_word():
    docs = ["parrot alpha", "beta gamma", "parrot alpha beta", "delta"]
    ranked = relevance.rank("parrot alpha", docs, 5)
    n = 4
    expected = round(math.log(1 + n / 2) * 2, 4)
    assert ranked == [(0, expected), (2, expected)]


def test_rank_puts_the_rarer_match_first_and_keeps_document_order_on_ties():
    docs = ["common", "common rare", "common", "rare"]
    ranked = relevance.rank("common rare", docs, 10)
    indexes = [i for i, _ in ranked]
    # doc 1 holds both words, doc 3 the rarer one, docs 0 and 2 only the common one (in their own order)
    assert indexes == [1, 3, 0, 2]
    scores = [s for _, s in ranked]
    assert scores == sorted(scores, reverse=True)


def test_rank_skips_unrelated_documents_and_keeps_looking_after_them():
    assert relevance.rank("parrot", ["cat", "dog", "parrot"], 3) == [(2, round(math.log(1 + 3 / 1), 4))]


def test_rank_limit_and_empty_query():
    docs = ["parrot a", "parrot b", "parrot c"]
    assert [i for i, _ in relevance.rank("parrot", docs, 1)] == [0]
    assert [i for i, _ in relevance.rank("parrot", docs, 2)] == [0, 1]
    assert relevance.rank("the and of", docs, 3) == []


def test_rank_with_a_limit_of_zero_or_less_does_not_look_at_the_documents():
    class Untouchable:
        def __iter__(self):
            raise AssertionError("the documents were read")

        def __len__(self):
            raise AssertionError("the documents were read")

    assert relevance.rank("parrot", Untouchable(), 0) == []
    assert relevance.rank("parrot", Untouchable(), -3) == []


def test_best_matches_default_limit_is_eight():
    docs = [f"parrot number {i}" for i in range(12)]
    assert len(relevance.best_matches("parrot", docs)) == 8
    assert inspect.signature(relevance.best_matches).parameters["limit"].default == 8
    assert relevance.best_matches("parrot", iter(docs), 2) == docs[:2]


# ---------------------------------------------------------------- tanishi.core.chat_context


class _FakeMemory:
    def __init__(self, facts=(), error=None):
        self.facts = list(facts)
        self.error = error
        self.calls = []

    def relevant(self, query, limit=8):
        self.calls.append((query, limit))
        if self.error:
            raise self.error
        return self.facts


class _Fact:
    def __init__(self, content):
        self.content = content


def test_saved_facts_constants_and_annotations():
    assert chat_context.SAVED_FACTS_LIMIT == 8
    assert inspect.signature(chat_context.saved_facts_context).parameters["limit"].default == 8
    manager_cls = manager.MemoryManager
    hints = typing.get_type_hints(chat_context.saved_facts_context, localns={"MemoryManager": manager_cls})
    assert hints["memory"] == typing.Optional[manager_cls]  # noqa: UP045 (the source writes X | None)
    assert hints["limit"] is int and hints["return"] is str


def test_saved_facts_context_asks_memory_with_the_default_limit_and_formats_the_block():
    mem = _FakeMemory([_Fact("  The shed is blue  "), _Fact("   "), _Fact("Tea is in the tin")])
    block = chat_context.saved_facts_context(mem, "what colour is the shed")
    assert mem.calls == [("what colour is the shed", 8)]
    assert block.splitlines() == [chat_context.SAVED_FACTS_HEADER, chat_context.SAVED_FACTS_RULE,
                                  "- The shed is blue", "- Tea is in the tin"]
    chat_context.saved_facts_context(mem, "shed", limit=3)
    assert mem.calls[-1] == ("shed", 3)


def test_saved_facts_context_gives_nothing_without_memory_or_a_real_query():
    mem = _FakeMemory([_Fact("The shed is blue")])
    assert chat_context.saved_facts_context(None, "shed") == ""
    assert chat_context.saved_facts_context(mem, "   ") == ""
    assert chat_context.saved_facts_context(mem, "") == ""
    assert chat_context.saved_facts_context(mem, None) == ""
    assert mem.calls == []                                  # memory is not even asked
    assert chat_context.saved_facts_context(_FakeMemory([]), "shed") == ""
    assert chat_context.saved_facts_context(_FakeMemory([_Fact("  ")]), "shed") == ""


def test_saved_facts_context_survives_a_memory_that_cannot_be_read_and_logs_no_text(caplog):
    mem = _FakeMemory(error=RuntimeError("SECRET-FACT-TEXT"))
    with caplog.at_level(logging.WARNING, logger=chat_context.logger.name):
        assert chat_context.saved_facts_context(mem, "shed") == ""
    assert "RuntimeError" in caplog.text
    assert "SECRET-FACT-TEXT" not in caplog.text


# ---------------------------------------------------------------- tanishi.memory.manager


def _mm(tmp_path: Path):
    return manager.MemoryManager(tmp_path / "mem.db")


def _entry(i, content, tags=None):
    return manager.MemoryEntry(id=i, content=content, category="fact", tags=list(tags or []))


def test_memory_constants_and_defaults():
    assert manager.RELEVANCE_SCAN == 5000
    assert inspect.signature(manager.MemoryManager.relevant).parameters["limit"].default == 8


def test_new_memory_id_has_a_twelve_character_suffix():
    assert re.fullmatch(r"mem_\d{8}_\d{6}_[0-9a-f]{12}", manager.new_memory_id())
    assert re.fullmatch(r"auto_\d{8}_\d{6}_[0-9a-f]{12}", manager.new_memory_id("auto"))


def test_relevant_default_limit_is_eight(tmp_path):
    mm = _mm(tmp_path)
    for i in range(11):
        mm.remember(_entry(f"m{i}", f"the parrot number {i}"))
    assert len(mm.relevant("parrot")) == 8
    assert len(mm.relevant("parrot", limit=1)) == 1
    assert len(mm.relevant("parrot", limit=2)) == 2


def test_relevant_finds_a_fact_by_its_tags_too(tmp_path):
    mm = _mm(tmp_path)
    mm.remember(_entry("a", "plain words", tags=["zebra"]))
    mm.remember(_entry("b", "other words"))
    assert [m.id for m in mm.relevant("zebra")] == ["a"]


def test_relevant_does_no_database_work_for_a_zero_limit_or_a_blank_query(tmp_path):
    mm = _mm(tmp_path)
    mm.db_path = tmp_path / "no-such-folder" / "mem.db"     # opening this fails, so any database read raises
    assert mm.relevant("parrot", limit=0) == []
    assert mm.relevant("parrot", limit=-1) == []
    assert mm.relevant("   ") == []
    assert mm.relevant("") == []
    assert mm.relevant(None) == []
    with pytest.raises(sqlite3.OperationalError):
        mm.relevant("parrot", limit=1)


def test_relevant_reads_only_the_newest_relevance_scan_rows(tmp_path, monkeypatch):
    mm = _mm(tmp_path)
    mm.remember(_entry("old", "parrot oldest", ))
    mm.remember(_entry("mid", "parrot middle"))
    mm.remember(_entry("new", "parrot newest"))
    monkeypatch.setattr(manager, "RELEVANCE_SCAN", 2)
    assert {m.id for m in mm.relevant("parrot")} == {"mid", "new"}


def test_session_history_rows_have_all_four_fields_in_order(tmp_path):
    mm = _mm(tmp_path)
    mm.log_message("s1", "user", "first line", "")
    mm.log_message("s1", "assistant", "second line", "claude-x")
    mm.log_message("s2", "user", "elsewhere")
    rows = mm.get_session_history("s1")
    assert [(r["role"], r["content"], r["model_used"]) for r in rows] == [
        ("user", "first line", ""), ("assistant", "second line", "claude-x")]
    assert all(set(r) == {"role", "content", "timestamp", "model_used"} for r in rows)
    assert all(re.match(r"\d{4}-\d\d-\d\dT", r["timestamp"]) for r in rows)
    assert [r["content"] for r in mm.get_session_history("s1", limit=1)] == ["second line"]


# ---------------------------------------------------------------- tanishi.memory.auto_learn


@pytest.mark.parametrize("reply, text", [
    ('```json\n[{"content": "a"}]\n```', '[{"content": "a"}]'),
    ("```json\nnothing here\n```", "nothing here"),                  # the fence's inside, not the fence
    ("```\n[1, 2]\n```", "[1, 2]"),
    ('Sure: [{"content": "a"}] hope that helps', '[{"content": "a"}]'),
    ("[1] trailing", "[1]"),                                         # the array starts at the very first character
    ("[1]x", "[1]"),
    ("  [1]  ", "[1]"),
    ("abc]", "abc]"),                                                # a lone closing bracket is not an array
    ("] then [", "] then ["),                                        # the brackets are the wrong way round
    ("no brackets", "no brackets"),
])
def test_json_array_text(reply, text):
    assert auto_learn._json_array_text(reply) == text


def test_extract_and_store_needs_to_be_enabled_and_to_have_a_local_model(tmp_path):
    asked = []

    async def chat(prompt):
        asked.append(prompt)
        return '[{"content": "The shed is painted blue", "category": "fact"}]'

    message = "The shed at the back of the garden is painted blue"
    off = auto_learn.AutoMemory(_mm(tmp_path), local_chat=chat)
    off.enabled = False
    assert asyncio.run(off.extract_and_store(message, "Noted.")) == []
    none_chat = auto_learn.AutoMemory(_mm(tmp_path), local_chat=None)
    assert asyncio.run(none_chat.extract_and_store(message, "Noted.")) == []
    assert asked == []
    on = auto_learn.AutoMemory(_mm(tmp_path), local_chat=chat)
    stored = asyncio.run(on.extract_and_store(message, "Noted."))
    assert [m.content for m in stored] == ["The shed is painted blue"] and len(asked) == 1


# ---------------------------------------------------------------- tanishi.skills.skill_feedback

C, X, N = skill_feedback.CONFIRMED, skill_feedback.CORRECTED, skill_feedback.NONE


@pytest.mark.parametrize("message, expected", [
    ("That's PERFECT", C),
    ("that is correct", C),
    ("Well Done", C),
    ("WRONG answer", X),
    ("No, it was the other one", X),
    ("Perfect, but can you also add more", N),        # praise with a reservation
    ("PERFECT however", N),
    ("Perfect?", N),                                  # a question
    ("Thanks", N),
    ("", N),
    ("   ", N),
    (None, N),
])
def test_verdict_cases(message, expected):
    assert skill_feedback.verdict(message) == expected


def test_verdict_length_limit_is_two_hundred_characters():
    assert skill_feedback.MAX_VERDICT_CHARS == 200
    at_limit = "perfect " + "a" * (200 - len("perfect "))
    assert len(at_limit) == 200 and skill_feedback.verdict(at_limit) == C
    assert skill_feedback.verdict(at_limit + "a") == N
    assert skill_feedback.verdict("perfect " + "a" * 400) == N


def test_the_patterns_ignore_case_and_allow_layout_whitespace():
    for pattern in (skill_feedback._CORRECTION, skill_feedback._RESERVATION, skill_feedback._CONFIRMATION):
        assert pattern.flags & re.IGNORECASE and pattern.flags & re.VERBOSE
    assert skill_feedback._RESERVATION.search("Almost")
    assert skill_feedback._CONFIRMATION.search("SPOT  ON")
    assert skill_feedback._CORRECTION.search("MADE  IT  UP")


# ---------------------------------------------------------------- tanishi.voice._deps


def test_require_numpy_says_how_to_install_when_numpy_is_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "numpy", None)
    with pytest.raises(deps.VoiceDependencyError) as caught:
        deps.require_numpy("Listening")
    assert caught.value.name == "numpy"
    assert str(caught.value).startswith("Listening needs numpy, which is not installed. Install it with: pip install numpy")
    assert isinstance(caught.value.__cause__, ImportError)


def test_require_numpy_returns_the_module_when_present(monkeypatch):
    fake = object()
    monkeypatch.setitem(sys.modules, "numpy", fake)
    assert deps.require_numpy("Listening") is fake
