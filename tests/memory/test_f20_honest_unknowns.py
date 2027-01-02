"""F20 fix: the product, not the model, decides that memory does not know. Fake model: always confident."""
import pytest

from tanishi.memory import store

T0 = "2026-01-01T00:00:00Z"
MEMORIES = [
    ("The harbour pilot Marlowe docks the trawler Kestrel at berth 12", "episodic"),
    ("Quillon the gardener waters the fern every Tuesday morning", "procedural"),
    ("The ferry Osprey leaves Tarn Pier at 7:40 on weekdays", "temporal"),
    ("The bakery on Mill Street is owned by Brannoch", "semantic"),
    ("Tovin keeps a lantern in the boathouse", "semantic"),
]


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "core.db"))
    monkeypatch.delenv("DB_PATH", raising=False)
    monkeypatch.delenv("TANISHI_DB_PATH", raising=False)
    monkeypatch.setenv("OLLAMA_MODEL", "gemma3:4b")
    from tanishi import core
    monkeypatch.setattr(core, "_config", None, raising=False)
    for c, k in MEMORIES:
        store.remember(c, kind=k, epistemic="known", source="owner", observed_at=T0)


@pytest.fixture
def confident_model(monkeypatch):
    """A model that always quotes the best-matching memory as if it answered, whatever was asked."""
    def reply(model, prompt):
        lines = [ln[2:].split("] ", 1)[1] for ln in prompt.split("MEMORIES:\n")[1].split("\n\nQUESTION")[0].splitlines()
                 if ln.startswith("- [")]
        return lines[0] + "."
    monkeypatch.setattr(store, "_ask_ollama", reply)


@pytest.mark.parametrize("question", [
    "What colour is the trawler Kestrel?",
    "Who is the captain of the ferry Osprey?",
    "How much does bread cost at the bakery on Mill Street?",
    "What does Tovin keep in the attic?",
    "Which day does Quillon prune the roses?",
    "Who built the boathouse?",
])
def test_attribute_memory_lacks_is_unknown_even_if_model_is_confident(confident_model, question):
    a = store.answer(question)
    assert a.epistemic == "unknown"
    assert "don't know" in a.text


@pytest.mark.parametrize("question,word", [
    ("Where is the trawler Kestrel docked?", "berth"),
    ("When does the ferry Osprey leave?", "7:40"),
    ("Who owns the bakery on Mill Street?", "Brannoch"),
    ("What does Tovin keep in the boathouse?", "lantern"),
])
def test_answerable_questions_stay_known(confident_model, question, word):
    a = store.answer(question)
    assert a.epistemic == "known" and word in a.text and a.used


def test_expired_record_is_unknown_even_if_model_is_confident(confident_model):
    store.remember("The kiln Varo runs at 900 degrees", kind="semantic", epistemic="known", source="owner",
                   observed_at=T0, expires_at="2026-02-01T00:00:00Z")
    a = store.answer("How hot does the kiln Varo run?")
    assert a.epistemic == "unknown" and "don't know" in a.text


def test_no_model_call_is_needed_to_say_unknown(monkeypatch):
    def boom(model, prompt):
        raise AssertionError("the model must not be asked")
    monkeypatch.setattr(store, "_ask_ollama", boom)
    a = store.answer("Where does the zeppelin Quorn land?")
    assert a.epistemic == "unknown"
