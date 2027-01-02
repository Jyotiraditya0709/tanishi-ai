"""F20 rule 3: answering, the brain choice, the Ollama call, the grounding check, measuring and the chat block.

Fakes: `store._ask_ollama` (a function), `store.httpx.post` (a recorder) and `store.retrieve` (canned hits) where a
test needs them. No network, no model."""
import inspect
import json
import logging
import sqlite3

import pytest

from tanishi import core
from tanishi.memory import store

T0 = "2026-01-01T00:00:00Z"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "core.db"))
    monkeypatch.delenv("DB_PATH", raising=False)
    monkeypatch.delenv("TANISHI_DB_PATH", raising=False)
    monkeypatch.setenv("OLLAMA_MODEL", "gemma3:4b")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://localhost:11434")
    monkeypatch.setattr(core, "_config", None, raising=False)
    monkeypatch.setattr(store, "_REPAIRED", set())
    return tmp_path


def reset_config(monkeypatch):
    monkeypatch.setattr(core, "_config", None, raising=False)


def mem(content, **kw):
    kw.setdefault("kind", "semantic")
    kw.setdefault("epistemic", "known")
    kw.setdefault("source", "owner")
    kw.setdefault("observed_at", T0)
    return store.remember(content, **kw)


def hit(id, content, *, score=1.0, epistemic="known", personal=True, contradicts=(), subject=None, predicate=None,
        object=None, source="owner"):
    return store.Hit(id=id, kind="semantic", epistemic=epistemic, content=content, source=source,
                     observed_at="2026-01-01T00:00:00.000000+00:00", expires_at=None, score=score,
                     contradicts=list(contradicts), subject=subject, predicate=predicate, object=object,
                     personal=personal)


# ---------------------------------------------------------------- answer: which hits reach the model


def test_answer_keeps_the_hits_within_half_the_best_score(monkeypatch):
    hits = [hit("a", "Alpha memory text", score=10.0), hit("b", "Bravo memory text", score=5.0),
            hit("c", "Charlie memory text", score=4.99)]
    monkeypatch.setattr(store, "retrieve", lambda q, limit: hits)
    seen = []
    monkeypatch.setattr(store, "_ask_ollama", lambda model, prompt: seen.append(prompt) or "I don't know.")
    a = store.answer("what is there")
    assert a.epistemic == "unknown"
    (prompt,) = seen
    assert "Alpha memory text" in prompt and "Bravo memory text" in prompt  # exactly half is kept
    assert "Charlie memory text" not in prompt


def test_answer_uses_the_best_first_hit_for_the_cut_not_the_last(monkeypatch):
    hits = [hit("a", "Alpha memory text", score=8.0), hit("b", "Bravo memory text", score=1.0)]
    monkeypatch.setattr(store, "retrieve", lambda q, limit: hits)
    seen = []
    monkeypatch.setattr(store, "_ask_ollama", lambda model, prompt: seen.append(prompt) or "I don't know.")
    store.answer("what is there")
    assert "Bravo memory text" not in seen[0] and "Alpha memory text" in seen[0]


def test_answer_asks_for_at_most_five_memories(monkeypatch):
    asked = []
    monkeypatch.setattr(store, "retrieve", lambda q, limit: asked.append(limit) or [])
    a = store.answer("anything")
    assert asked == [5] and a.epistemic == "unknown" and a.used == [] and a.brain is None
    assert a.text == "I don't know. Nothing I remember bears on that."


def test_answer_turns_a_model_failure_into_unknown(monkeypatch, caplog):
    mem("Quillon keeps a parrot called Pip")

    def down(model, prompt):
        raise RuntimeError("the model is down")
    monkeypatch.setattr(store, "_ask_ollama", down)
    with caplog.at_level(logging.WARNING, logger=store.logger.name):
        a = store.answer("What is the parrot of Quillon?")
    assert a == store.Answer("unknown", "I don't know. The local model could not be reached.", [], None)
    assert "RuntimeError" in caplog.text and "Pip" not in caplog.text


def test_answer_reports_the_brain_it_used(monkeypatch):
    mem("Quillon keeps a parrot called Pip")
    monkeypatch.setattr(store, "_ask_ollama", lambda model, prompt: "Pip")
    a = store.answer("What is the parrot of Quillon?")
    assert a.brain == "ollama:gemma3:4b" and a.epistemic == "known" and a.text == "Pip"


# ---------------------------------------------------------------- _choose_brain


def test_choose_brain_default_is_the_configured_local_model(monkeypatch):
    assert store._choose_brain(None) == ("gemma3:4b", False)
    monkeypatch.setenv("OLLAMA_MODEL", "gpt-oss:120b-cloud")
    reset_config(monkeypatch)
    assert store._choose_brain(None) == (None, False)
    monkeypatch.setenv("OLLAMA_MODEL", "gemma3:4b")
    monkeypatch.setenv("OLLAMA_BASE_URL", "https://ollama.com")
    reset_config(monkeypatch)
    assert store._choose_brain(None) == (None, False)


def test_choose_brain_named_is_local_only_on_this_machine_with_an_untagged_model(monkeypatch):
    assert store._choose_brain("claude-plan") == (None, True)
    assert store._choose_brain("ollama:llama3:8b") == ("llama3:8b", False)
    assert store._choose_brain("ollama:minimax-m2:cloud") == ("minimax-m2:cloud", True)
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://203.0.113.9:11434")
    reset_config(monkeypatch)
    assert store._choose_brain("ollama:llama3:8b") == ("llama3:8b", True)
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    reset_config(monkeypatch)
    assert store._choose_brain("ollama:llama3:8b") == ("llama3:8b", False)


# ---------------------------------------------------------------- retrieve_ids and the conflict answer


def test_retrieve_ids_gives_score_zero_in_the_order_given_and_skips_invalid(home):
    a = mem("Alpha fact")
    b = mem("Bravo fact")
    gone = mem("Expired fact", observed_at="2025-01-01T00:00:00Z", expires_at="2025-02-01T00:00:00Z")
    got = store.retrieve_ids([b, a, b, gone, "no-such"])
    assert [h.id for h in got] == [b, a]
    assert all(h.score == 0.0 and isinstance(h.score, float) for h in got)
    assert store.retrieve_ids([]) == []


def test_conflict_answer_shows_both_sides_word_for_word():
    a = hit("a", "Vexlor lives in Bergen", object="Bergen", source="owner")
    b = hit("b", "Vexlor moved", object="Oslo", source="file:[notes].md", epistemic="believed")
    c = hit("c", "Vexlor lives in Rome", object=None)
    d = hit("d", "Vexlor\nlives   nowhere", object="")
    answer = store._conflict_answer([a, b, c, d])
    assert answer.epistemic == "believed" and answer.used == ["a", "b", "c", "d"] and answer.brain is None
    assert answer.text == (
        "My memories disagree, so I can't say which is right:\n"
        "- Vexlor lives in Bergen [known, source owner, observed 2026-01-01]\n"
        "- Vexlor moved (Oslo) [believed, source file:(notes).md, observed 2026-01-01]\n"
        "- Vexlor lives in Rome [known, source owner, observed 2026-01-01]\n"
        "- Vexlor lives nowhere [known, source owner, observed 2026-01-01]")


def test_flat_has_no_newlines_or_brackets():
    assert store._flat(None) == "" and store._flat("a\n[b]\t c") == "a (b) c"


# ---------------------------------------------------------------- _ask_ollama


class Resp:
    def __init__(self, body, status_ok=True):
        self.body, self.status_ok = body, status_ok

    def raise_for_status(self):
        if not self.status_ok:
            raise RuntimeError("bad status")

    def json(self):
        return self.body


@pytest.fixture
def post(monkeypatch):
    sent = []
    box = {"resp": Resp({"message": {"content": "  an answer \n"}})}

    def fake(url, **kw):
        sent.append((url, kw))
        return box["resp"]
    monkeypatch.setattr(store.httpx, "post", fake)
    return sent, box


def test_ask_ollama_posts_one_non_streaming_chat_message(post, monkeypatch):
    sent, _ = post
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://localhost:11434/")
    reset_config(monkeypatch)
    assert store._ask_ollama("gemma3:4b", "the prompt") == "an answer"
    (url, kw), = sent
    assert url == "http://localhost:11434/api/chat" and kw["timeout"] == 60.0
    assert kw["json"] == {"model": "gemma3:4b", "stream": False, "messages": [{"role": "user", "content": "the prompt"}]}


@pytest.mark.parametrize("base", ["https://ollama.com", "http://192.0.2.7:11434", "http://localhost.evil.example"])
def test_ask_ollama_refuses_a_host_that_is_not_this_machine(post, monkeypatch, base):
    sent, _ = post
    monkeypatch.setenv("OLLAMA_BASE_URL", base)
    reset_config(monkeypatch)
    with pytest.raises(PermissionError):
        store._ask_ollama("gemma3:4b", "a personal memory")
    assert sent == []


@pytest.mark.parametrize("body", [{"message": None}, {}, {"message": {}}, {"message": {"content": 5}},
                                  {"message": {"content": None}}])
def test_ask_ollama_needs_text_in_the_reply(post, body):
    _, box = post
    box["resp"] = Resp(body)
    with pytest.raises(TypeError, match="the model sent no text"):
        store._ask_ollama("gemma3:4b", "p")


def test_ask_ollama_passes_on_an_http_error(post):
    _, box = post
    box["resp"] = Resp({"message": {"content": "x"}}, status_ok=False)
    with pytest.raises(RuntimeError, match="bad status"):
        store._ask_ollama("gemma3:4b", "p")


def test_ask_ollama_accepts_an_empty_reply_as_text(post):
    _, box = post
    box["resp"] = Resp({"message": {"content": "   "}})
    assert store._ask_ollama("gemma3:4b", "p") == ""


# ---------------------------------------------------------------- _checked_answer


def check(question, reply, evidence):
    return store._checked_answer(question, reply, evidence, "ollama:m")


BAKERY = hit("bk", "Brannoch owns the bakery on Mill Street")
LANTERN = hit("ln", "Tovin keeps a lantern in the boathouse")


def test_a_bare_answer_word_is_accepted_and_cites_only_the_memory_it_came_from():
    a = check("Who possesses the bakery?", "Brannoch.", [BAKERY, LANTERN])
    assert (a.epistemic, a.text, a.used, a.brain) == ("known", "Brannoch.", ["bk"], "ollama:m")


def test_a_restated_question_the_memories_cannot_answer_is_unknown():
    a = check("What colour is the bakery?", "The bakery is on Mill Street.", [BAKERY])
    assert a.epistemic == "unknown" and a.used == [] and "Nothing I remember answers that" in a.text


def test_a_reply_that_says_it_does_not_know_is_unknown():
    for reply in ("I don't know.", "I do not know", "I can’t say", "It cannot tell"):
        assert check("Who owns the bakery?", reply, [BAKERY]).epistemic == "unknown"


def test_a_reply_with_words_no_memory_has_is_unknown():
    assert check("Who owns the bakery?", "Brannoch and Zorglub.", [BAKERY]).epistemic == "unknown"
    assert check("Who owns the bakery?", "Please.", [BAKERY]).epistemic == "unknown"  # nothing but stop words


def test_a_reply_that_adds_a_negation_the_memory_lacks_is_unknown_even_for_a_negated_question():
    memory = hit("l", "The lantern is lit")
    assert check("Is the lantern lit?", "The lantern is not lit.", [memory]).epistemic == "unknown"
    assert check("Is the lantern not lit?", "The lantern is not lit.", [memory]).epistemic == "unknown"


def test_a_negated_reply_on_a_negated_memory_is_a_grounded_answer():
    memory = hit("l", "The lantern is not lit")
    a = check("Is the lantern not lit?", "The lantern is not lit.", [memory])
    assert (a.epistemic, a.used) == ("known", ["l"])
    a = check("Is the lantern lit?", "The lantern is not lit.", [memory])
    assert a.epistemic == "known"


def test_a_reply_that_drops_the_negation_of_its_memory_is_unknown():
    memory = hit("l", "The lantern is not lit")
    assert check("Is the lantern lit?", "The lantern is lit.", [memory]).epistemic == "unknown"


def test_a_long_reply_is_cut_at_five_hundred_characters():
    reply = ("lantern " * 100).strip()
    a = check("Where", reply, [LANTERN])
    assert a.epistemic == "known" and len(a.text) == 500 and a.text == reply[:500]
    short = check("Where", "lantern", [LANTERN])
    assert short.text == "lantern"


def test_the_answer_is_only_as_strong_as_the_weakest_memory_it_used():
    strong = hit("s", "The lantern hangs in the boathouse", epistemic="known")
    weak = hit("w", "The lantern hangs near the pier", epistemic="believed")
    assert check("Where", "lantern boathouse pier", [strong, weak]).epistemic == "believed"
    mid = hit("m", "The lantern hangs near the pier", epistemic="inferred")
    assert check("Where", "lantern boathouse pier", [strong, mid]).epistemic == "inferred"


# ---------------------------------------------------------------- _covers


@pytest.mark.parametrize("word,terms,expected", [
    ("cat", {"cat"}, True),  # an exact match needs no length
    ("dog", {"cat"}, False),
    ("harbour", {"harbor"}, True),  # a shared five-letter start
    ("harbor", {"harbour"}, True),
    ("berth", {"berths"}, True),  # the word is exactly five letters
    ("dock", {"docking"}, False),  # four letters: only an exact match counts
    ("bert", {"berth"}, False),
    ("berths", {"berth"}, True),  # the term is exactly five letters
    ("berths", {"bert"}, False),  # a four-letter term is never a prefix match
    ("barnacle", {"barnstorm"}, False),  # four letters shared is not enough
    ("barnstorm", {"barnacle"}, False),
    ("docking", {"docks"}, False),
    ("alphabet", {"alpha", "zzzzz"}, True),
    ("zzzzzz", {"alpha", "beta1"}, False),
    ("harbour", set(), False),
])
def test_covers_allows_a_shared_five_letter_start(word, terms, expected):
    assert store._covers(word, terms) is expected


# ---------------------------------------------------------------- measure_retrieval


def questions_file(tmp_path, spec):
    path = tmp_path / "questions.json"
    path.write_text(json.dumps(spec))
    return str(path)


@pytest.mark.parametrize("k", [0, -1, True, 1.0, "5", None])
def test_measure_retrieval_needs_a_positive_integer_k(home, k):
    path = questions_file(home, {"questions": []})
    with pytest.raises(ValueError, match="k must be a positive integer"):
        store.measure_retrieval(path, k=k)


def test_measure_retrieval_accepts_k_of_one(home):
    a = mem("Kestrel docks at berth twelve")
    path = questions_file(home, {"questions": [{"id": "q1", "question": "Kestrel berth", "kind": "semantic",
                                                "relevant": [a]}]})
    assert store.measure_retrieval(path, k=1).value == 1.0


def test_measure_retrieval_is_the_mean_recall_and_records_how_to_recompute_it(home):
    a = mem("Kestrel docks at berth twelve")
    b = mem("Osprey leaves Tarn Pier", kind="temporal")
    spec = {"k": 5, "questions": [
        {"id": "q1", "question": "Kestrel berth", "kind": "semantic", "relevant": [a, "missing-id"]},
        {"id": "q2", "question": "Osprey pier", "kind": "temporal", "relevant": [b]},
        {"id": "q3", "question": "Kestrel", "kind": "semantic", "relevant": [a]},
    ]}
    path = questions_file(home, spec)
    m = store.measure_retrieval(path)
    assert m.value == pytest.approx((0.5 + 1.0 + 1.0) / 3)
    assert m.per_kind == {"semantic": pytest.approx(0.75), "temporal": 1.0}
    assert m.k == 5 and [q["id"] for q in m.questions] == ["q1", "q2", "q3"]
    assert m.questions[0]["retrieved"] == [a]
    con = sqlite3.connect(home / "core.db")
    con.row_factory = sqlite3.Row
    try:
        row = con.execute("SELECT * FROM measurements WHERE id = ?", (m.measurement_id,)).fetchone()
        assert (row["entry"], row["metric"], row["label"], row["unit"]) == ("F20", "retrieval_recall_at_k", "heldout", "ratio")
        assert row["value"] == pytest.approx(m.value) and row["event_id"] == m.event_id and m.event_id is not None
        meta = json.loads(row["meta"])
        assert meta["k"] == 5 and meta["per_kind"] == {"semantic": 0.75, "temporal": 1.0}
        import hashlib
        import pathlib
        assert meta["question_set_sha256"] == hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()
    finally:
        con.close()


def test_measure_retrieval_reads_a_bare_list_and_an_empty_set_is_zero(home):
    assert store.measure_retrieval(questions_file(home, [])).value == 0.0
    assert store.measure_retrieval(questions_file(home, {"questions": []})).per_kind == {}
    a = mem("Kestrel docks at berth twelve")
    bare = [{"id": "q", "question": "Kestrel", "kind": "semantic", "relevant": [a]}]
    assert store.measure_retrieval(questions_file(home, bare)).value == 1.0


@pytest.mark.parametrize("relevant", [[], None])
def test_a_question_without_relevant_memories_is_refused_and_nothing_is_recorded(home, relevant):
    path = questions_file(home, [{"id": "q9", "question": "Kestrel", "kind": "semantic", "relevant": relevant}])
    with pytest.raises(ValueError, match="q9"):
        store.measure_retrieval(path)
    assert not (home / "core.db").exists() or sqlite3.connect(home / "core.db").execute(
        "SELECT count(*) FROM measurements").fetchone()[0] == 0


def test_measure_retrieval_signature():
    assert inspect.signature(store.measure_retrieval).parameters["k"].kind is inspect.Parameter.KEYWORD_ONLY


# ---------------------------------------------------------------- chat_context


def test_chat_context_is_a_header_a_rule_and_one_line_per_memory(home):
    mem("Tovin keeps a [red] lantern\nin the boathouse", source="file:notes.md")
    text = store.chat_context("lantern")
    lines = text.split("\n")
    assert lines[0] == store.CHAT_HEADER and lines[1] == store.CHAT_RULE
    assert lines[2:] == ["- [known; source file:notes.md; 2026-01-01] Tovin keeps a (red) lantern in the boathouse"]


def test_chat_context_flags_a_memory_that_disagrees_with_another(home):
    mem("Vexlor lives in Bergen", subject="Vexlor", predicate="lives in", object="Bergen")
    mem("Vexlor lives in Oslo", subject="Vexlor", predicate="lives in", object="Oslo")
    mem("Tovin keeps a lantern")
    flagged = store.chat_context("Vexlor lives")
    assert flagged.count("; disagrees with another memory]") == 2
    assert "- [known; source owner; 2026-01-01; disagrees with another memory] Vexlor lives in Bergen" in flagged
    plain = store.chat_context("lantern")
    assert "disagrees" not in plain and "- [known; source owner; 2026-01-01] Tovin keeps a lantern" in plain


def test_chat_context_is_empty_without_a_match_or_when_the_store_cannot_be_read(home, monkeypatch, caplog):
    assert store.chat_context("lantern") == ""

    def broken(query, limit):
        raise RuntimeError("secret personal text")
    monkeypatch.setattr(store, "retrieve", broken)
    with caplog.at_level(logging.WARNING, logger=store.logger.name):
        assert store.chat_context("lantern") == ""
    assert "RuntimeError" in caplog.text and "secret personal text" not in caplog.text


def test_chat_context_reads_at_most_five_memories_by_default(monkeypatch):
    asked = []
    monkeypatch.setattr(store, "retrieve", lambda q, limit: asked.append(limit) or [])
    store.chat_context("lantern")
    store.chat_context("lantern", limit=2)
    assert asked == [5, 2]


def test_a_failing_measurement_write_raises_its_own_error_and_records_nothing(home, monkeypatch):
    a = mem("Kestrel docks at berth twelve")
    path = questions_file(home, [{"id": "q", "question": "Kestrel", "kind": "semantic", "relevant": [a]}])

    def broken(conn, record):
        raise RuntimeError("disk trouble")
    monkeypatch.setattr(store.l3, "insert", broken)
    with pytest.raises(RuntimeError, match="disk trouble"):
        store.measure_retrieval(path)
    con = sqlite3.connect(home / "core.db")
    try:
        assert con.execute("SELECT count(*) FROM measurements").fetchone()[0] == 0
    finally:
        con.close()
