"""F20: the marked memory store. Fakes: the local model is `_ask_ollama` replaced by a function; no network."""
import json
import sqlite3

import pytest

from tanishi.core.privacy import CloudBlockedError
from tanishi.memory import store

T0 = "2026-01-01T00:00:00Z"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "core.db"))
    monkeypatch.delenv("DB_PATH", raising=False)
    monkeypatch.delenv("TANISHI_DB_PATH", raising=False)
    monkeypatch.setenv("OLLAMA_MODEL", "gemma3:4b")
    from tanishi import core
    monkeypatch.setattr(core, "_config", None, raising=False)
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


@pytest.mark.parametrize("bad", [
    {"epistemic": "sure"}, {"kind": "dream"}, {"source": ""}, {"observed_at": "yesterday"},
    {"expires_at": "2025-01-01T00:00:00Z"}, {"epistemic": "inferred"}, {"content": " "},
])
def test_invalid_memory_writes_nothing(home, bad):
    args = {"content": "Pip is a parrot", "kind": "semantic", "epistemic": "known", "source": "owner",
            "observed_at": T0} | bad
    content = args.pop("content")
    with pytest.raises(ValueError):
        store.remember(content, **args)
    assert rows(home, "SELECT * FROM memories") == []


def test_row_and_event_hold_what_was_passed(home):
    mid = mem("Zorbax keeps a parrot called Pip", expires_at="2099-01-01T00:00:00+00:00")
    r = rows(home, "SELECT * FROM memories")[0]
    assert (r["id"], r["kind"], r["epistemic"], r["source"], r["state"]) == (mid, "semantic", "known", "owner", "live")
    assert r["expires_at"].startswith("2099-01-01T00:00:00")
    events = rows(home, "SELECT kind, payload FROM events WHERE kind = 'memory_written'")
    assert len(events) == 1 and mid in events[0]["payload"]
    assert "parrot" not in events[0]["payload"]  # personal: no content in the event


def test_retrieve_marks_time_and_kinds(home):
    a = mem("Quillon keeps a parrot called Pip", kind="episodic")
    mem("Quillon wrote a long list of chores", kind="procedural")
    old = mem("Quillon parrot sits on the old perch", expires_at="2026-06-01T00:00:00Z")
    hits = store.retrieve("Which parrot does Quillon keep?")
    assert hits[0].id == a and hits[0].epistemic == "known" and hits[0].source == "owner"
    assert old not in [h.id for h in hits]
    early = store.retrieve("Quillon parrot perch", as_of="2026-03-01T00:00:00Z")
    assert old in [h.id for h in early]
    assert {h.kind for h in store.retrieve("Quillon", kinds=["procedural"])} == {"procedural"}
    assert store.retrieve("Quillon parrot", as_of="2025-01-01T00:00:00Z") == []


def test_no_conflict_means_no_rows(home):
    a = mem("Vexlor lives in Bergen", subject="Vexlor", predicate="lives in", object="Bergen")
    mem("Wimsy lives in Oslo", subject="Wimsy", predicate="lives in", object="Oslo")
    assert store.contradictions(a) == []
    assert rows(home, "SELECT * FROM memory_contradictions") == []
    assert rows(home, "SELECT * FROM events WHERE kind = 'memory_contradiction'") == []


def test_contradiction_is_kept_shown_and_never_overwritten(home):
    a = mem("Vexlor lives in Bergen", subject="Vexlor", predicate="lives in", object="Bergen")
    b = mem("Vexlor lives in Oslo", subject="Vexlor", predicate="lives in", object="Oslo")
    c = mem("Vexlor lives in Bergen too", subject="Vexlor", predicate="lives in", object="Bergen")
    d = mem("Wimsy lives in Oslo", subject="Wimsy", predicate="lives in", object="Oslo")
    states = {r["id"]: r["state"] for r in rows(home, "SELECT id, state FROM memories")}
    assert states == {a: "contested", b: "contested", c: "contested", d: "live"}
    assert {r["superseded_by"] for r in rows(home, "SELECT superseded_by FROM memories")} == {None}
    pairs = {(r["memory_id"], r["other_id"]) for r in rows(home, "SELECT * FROM memory_contradictions")}
    assert pairs == {tuple(sorted(p)) for p in [(a, b), (b, c)]}
    assert store.contradictions(a) == [b] and set(store.contradictions(b)) == {a, c}
    assert len(rows(home, "SELECT * FROM events WHERE kind = 'memory_contradiction'")) == 2
    assert all(r["event_id"] for r in rows(home, "SELECT event_id FROM memory_contradictions"))
    hit = next(h for h in store.retrieve("Vexlor lives") if h.id == b)
    assert set(hit.contradicts) == {a, c}


def test_windows_that_do_not_overlap_do_not_conflict(home):
    mem("Vexlor lived in Bergen", subject="Vexlor", predicate="lives in", object="Bergen",
        expires_at="2026-06-01T00:00:00Z")
    mem("Vexlor lives in Oslo", subject="Vexlor", predicate="lives in", object="Oslo",
        observed_at="2026-06-01T00:00:00Z")
    assert rows(home, "SELECT * FROM memory_contradictions") == []


def test_resolve_retires_the_loser_without_deleting(home):
    a = mem("Vexlor lives in Bergen", subject="Vexlor", predicate="lives in", object="Bergen")
    b = mem("Vexlor lives in Oslo", subject="Vexlor", predicate="lives in", object="Oslo")
    store.resolve_contradiction(a, b, "the owner corrected it", keep=b)
    states = {r["id"]: (r["state"], r["superseded_by"]) for r in rows(home, "SELECT * FROM memories")}
    assert states == {a: ("retired", b), b: ("live", None)}
    assert store.contradictions(b) == []


def fake_model(monkeypatch, fn):
    seen = []

    def ask(model, prompt):
        seen.append((model, prompt))
        return fn(prompt)
    monkeypatch.setattr(store, "_ask_ollama", ask)
    return seen


def test_answer_grounded_and_invented(home, monkeypatch):
    m = mem("Quillon keeps a parrot called Pip")
    fake_model(monkeypatch, lambda p: "Pip.")
    a = store.answer("What is the parrot of Quillon?")
    assert (a.epistemic, a.used, a.brain) == ("known", [m], "ollama:gemma3:4b") and "Pip" in a.text
    fake_model(monkeypatch, lambda p: "The answer is Zorglub.")
    a = store.answer("What colour is the parrot of Quillon?")
    assert a.epistemic == "unknown" and "don't know" in a.text and "Zorglub" not in a.text


def test_answer_takes_the_weakest_mark(home, monkeypatch):
    mem("Quillon keeps a parrot called Pip", epistemic="believed")
    fake_model(monkeypatch, lambda p: "Pip")
    assert store.answer("What is the parrot of Quillon?").epistemic == "believed"


def test_answer_on_gap_expiry_and_no_model(home, monkeypatch):
    mem("Who feeds the Quillon parrot is not recorded", epistemic="unknown")
    seen = fake_model(monkeypatch, lambda p: "Pip")
    a = store.answer("Who feeds the Quillon parrot?")
    assert a.epistemic == "unknown" and "don't know" in a.text and seen == []
    mem("Quillon has a hamster called Bun", expires_at="2026-02-01T00:00:00Z")
    assert store.answer("What is the hamster of Quillon?").epistemic == "unknown"
    mem("Quillon has a lizard called Gus")
    monkeypatch.setenv("OLLAMA_MODEL", "gpt-oss:120b-cloud")
    from tanishi import core
    monkeypatch.setattr(core, "_config", None, raising=False)
    a = store.answer("What is the lizard of Quillon?")
    assert a.epistemic == "unknown" and a.brain is None and seen == []


def test_answer_shows_both_sides_of_a_contradiction(home, monkeypatch):
    mem("Vexlor lives in Bergen", subject="Vexlor", predicate="lives in", object="Bergen")
    mem("Vexlor lives in Oslo", subject="Vexlor", predicate="lives in", object="Oslo")
    seen = fake_model(monkeypatch, lambda p: "Bergen")
    a = store.answer("Where does Vexlor live?")
    assert a.epistemic != "known" and "Bergen" in a.text and "Oslo" in a.text and seen == []


@pytest.mark.parametrize("brain", ["ollama:gpt-oss:120b-cloud", "claude-plan"])
def test_personal_memory_never_reaches_a_cloud_brain(home, monkeypatch, brain):
    mem("Quillon keeps a parrot called Pip")
    seen = fake_model(monkeypatch, lambda p: "Pip")
    with pytest.raises(CloudBlockedError):
        store.answer("What is the parrot of Quillon?", brain=brain)
    assert seen == []


def test_non_personal_memory_may_not_use_claude_plan_until_wired(home, monkeypatch):
    from tanishi.core.brain import NoModelAvailableError
    mem("The ferry leaves from Pier 9", personal=False)
    with pytest.raises(NoModelAvailableError):
        store.answer("Which pier does the ferry leave from?", brain="claude-plan")


def test_measure_retrieval_records_a_row_and_an_event(home, tmp_path):
    ids = {n: mem(f"{n} keeps a parrot called Pip") for n in ("Aldrin", "Borwick", "Cassidy")}
    path = tmp_path / "q.json"
    path.write_text(json.dumps({"k": 5, "questions": [
        {"id": f"q{i}", "question": f"Which parrot does {n} keep?", "kind": "semantic", "relevant": [mid]}
        for i, (n, mid) in enumerate(ids.items())]}))
    r = store.measure_retrieval(str(path), k=5)
    assert r.value == 1.0
    row = rows(home, "SELECT * FROM measurements")[0]
    meta = json.loads(row["meta"])
    assert (row["entry"], row["metric"], row["unit"], row["label"]) == ("F20", "retrieval_recall_at_k", "ratio", "heldout")
    assert meta["k"] == 5 and meta["per_kind"] == {"semantic": 1.0} and len(meta["questions"]) == 3
    assert rows(home, "SELECT kind FROM events WHERE id = ?", row["event_id"])[0]["kind"] == "measurement"
    bad = json.loads(path.read_text())
    for q in bad["questions"]:
        q["relevant"] = ["0" * 32]
    path.write_text(json.dumps(bad))
    assert store.measure_retrieval(str(path), k=5).value == 0.0


def test_chat_context_is_marked(home):
    mem("Quillon keeps a parrot called Pip", epistemic="believed")
    block = store.chat_context("What parrot does Quillon keep?")
    assert "believed" in block and "Pip" in block
    assert store.chat_context("Nothing matches zzyzx") == ""
