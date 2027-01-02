"""F17 rule 3: tanishi.missions.objective (an objective file becomes a pending mission with its caps)."""
import json
import typing

import f17r3_kit as kit
import pytest

from tanishi.missions import objective
from tanishi.missions.policy import DEFAULT_CAPS
from tanishi.missions.store import connect
from tanishi.plans import store as plans


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    kit.fresh_db(tmp_path, monkeypatch)
    c = connect()
    yield c
    c.close()


def write(tmp_path, text, name="o.txt"):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


# ---------------------------------------------------------------- the title


def test_the_title_is_the_first_sentence_or_line():
    t = objective._title_of
    assert t("Order a tea. Then write the file.") == "Order a tea."
    assert t("Is it done? Yes. Really!") == "Is it done?"
    assert t("Go now! Later.") == "Go now!"
    assert t("First line\nSecond line. More") == "First line"
    assert t("  \n  Hello there. World") == "Hello there."
    assert t("One. Two. Three.") == "One."
    assert t("No sentence end here") == "No sentence end here"
    assert t("3.5 is a number. Yes") == "3.5 is a number."
    assert t("A single sentence.") == "A single sentence."
    assert t("a.b c") == "a.b c"


def test_the_title_is_clipped_to_160_characters_with_an_ellipsis():
    t = objective._title_of
    assert t("x" * 160) == "x" * 160
    assert t("x" * 161) == "x" * 159 + "…" and len(t("x" * 161)) == 160
    assert t("x" * 500) == "x" * 159 + "…"
    assert t("a" * 158 + " " + "b" * 10) == "a" * 158 + "…"  # the cut falls on a space: it is trimmed before the dots
    assert t("y" * 159) == "y" * 159
    assert len(t("é" * 300)) == 160


# ---------------------------------------------------------------- the spec


def test_a_plain_text_file_is_one_objective_in_plain_words(tmp_path):
    p = write(tmp_path, "  Order a tea. Then write the file.\n")
    spec = objective.spec_from_file(p)
    assert spec == {"title": "Order a tea.", "detail": "Order a tea. Then write the file."}
    assert objective.spec_from_file(str(p), origin="owner") == {**spec, "origin": "owner"}


def test_an_empty_file_is_refused(tmp_path):
    for text in ("", "   \n\t "):
        with pytest.raises(ValueError, match="the objective file is empty"):
            objective.spec_from_file(write(tmp_path, text))
    with pytest.raises(OSError):
        objective.spec_from_file(tmp_path / "missing.txt")


def test_a_json_objective_keeps_its_own_fields(tmp_path):
    data = {"title": "Ship it", "detail": "d", "deadline": "2030-01-01T00:00:00+00:00", "commitment": "c", "personal": False,
            "origin": "test"}
    p = write(tmp_path, json.dumps(data))
    spec = objective.spec_from_file(p)
    assert spec == data and spec is not data
    assert objective.spec_from_file(p, origin="heldout")["origin"] == "heldout"
    assert objective.spec_from_file(p, personal=True)["personal"] is True
    assert objective.spec_from_file(p, personal=False)["personal"] is False
    assert objective.spec_from_file(write(tmp_path, json.dumps({"title": "T"}), "b.json"), personal=0) == {"title": "T", "personal": False}
    assert objective.spec_from_file(write(tmp_path, json.dumps({"title": "T"}), "c.json")) == {"title": "T"}


def test_json_without_a_title_is_read_as_plain_words(tmp_path):
    for text in ('{"note": 1}', '{"title": 5, "detail": "x"}', '[1, 2]', '"just a string"', '12', 'null', '{broken'):
        spec = objective.spec_from_file(write(tmp_path, text))
        assert spec == {"title": objective._title_of(text), "detail": text}, text


def test_a_json_title_must_not_be_blank(tmp_path):
    for title in ("", "   ", "\n"):
        with pytest.raises(ValueError, match="the objective needs a title"):
            objective.spec_from_file(write(tmp_path, json.dumps({"title": title, "detail": "d"})))


def test_an_examiners_sealed_objective_is_not_personal_unless_the_owner_says_so(tmp_path):
    p = write(tmp_path, "Read the price list at http://127.0.0.1:9. Order one.")
    assert objective.spec_from_file(p, origin="heldout")["personal"] is False
    assert objective.spec_from_file(p, origin="heldout", personal=True)["personal"] is True
    assert objective.spec_from_file(p, origin="heldout", personal=False)["personal"] is False
    assert "personal" not in objective.spec_from_file(p, origin="owner")
    assert "personal" not in objective.spec_from_file(p, origin="test")
    assert "personal" not in objective.spec_from_file(p)
    assert objective.spec_from_file(p, origin="owner", personal=False)["personal"] is False
    assert objective.NOT_PERSONAL_ORIGINS == ("heldout",)
    # a JSON file says it for itself: its origin does not make it non-personal
    j = write(tmp_path, json.dumps({"title": "T"}), "j.json")
    assert "personal" not in objective.spec_from_file(j, origin="heldout")


# ---------------------------------------------------------------- start and the caps


def _caps(conn, mid):
    return {r[0]: r[1] for r in conn.execute("SELECT resource, cap FROM budgets WHERE mission_id=?", (mid,))}


def test_start_stores_a_pending_mission_with_the_default_caps_and_the_brain_cap(conn, tmp_path):
    mid = objective.start(write(tmp_path, "Order a tea. Then write the file."))
    row = conn.execute("SELECT objective, origin, state FROM missions WHERE id=?", (mid,)).fetchone()
    assert (row["objective"], row["origin"], row["state"]) == ("Order a tea.", "owner", "pending")
    assert _caps(conn, mid) == {**{k: float(v) for k, v in DEFAULT_CAPS.items()}, "brain_calls": 40.0}
    obj = plans.load_objective(conn, mid)
    assert obj["title"] == "Order a tea." and obj["detail"] == "Order a tea. Then write the file." and obj["personal"] is True


def test_start_passes_the_origin_and_personal_flag_on(conn, tmp_path):
    p = write(tmp_path, "Read http://127.0.0.1:9. Done.")
    mid = objective.start(p, origin="heldout")
    assert conn.execute("SELECT origin FROM missions WHERE id=?", (mid,)).fetchone()[0] == "heldout"
    assert plans.load_objective(conn, mid)["personal"] is False
    mid2 = objective.start(p, origin="heldout", personal=True)
    assert plans.load_objective(conn, mid2)["personal"] is True
    mid3 = objective.start(p, origin="test", personal=False)
    assert plans.load_objective(conn, mid3)["personal"] is False
    assert conn.execute("SELECT origin FROM missions WHERE id=?", (mid3,)).fetchone()[0] == "test"


def test_start_refuses_an_origin_nobody_knows_and_stores_nothing(conn, tmp_path):
    with pytest.raises(ValueError, match="origin must be one of"):
        objective.start(write(tmp_path, "Order a tea."), origin="stranger")
    assert conn.execute("SELECT count(*) FROM missions").fetchone()[0] == 0
    for origin in plans.ORIGINS:
        objective.start(write(tmp_path, f"Order a tea {origin}."), origin=origin)
    assert conn.execute("SELECT count(*) FROM missions").fetchone()[0] == len(plans.ORIGINS)


def test_start_of_an_empty_file_stores_nothing(conn, tmp_path):
    with pytest.raises(ValueError):
        objective.start(write(tmp_path, " "))
    assert conn.execute("SELECT count(*) FROM missions").fetchone()[0] == 0


def test_ensure_caps_gives_each_missing_cap_once_and_leaves_the_others(conn, tmp_path):
    mid = objective.start(write(tmp_path, "Order a tea."))
    conn.execute("UPDATE budgets SET cap=5 WHERE mission_id=? AND resource='seconds'", (mid,))
    conn.execute("DELETE FROM budgets WHERE mission_id=? AND resource IN ('usd', 'brain_calls')", (mid,))
    objective.ensure_caps(conn, mid)
    caps = _caps(conn, mid)
    assert caps["seconds"] == 5.0 and caps["usd"] == float(DEFAULT_CAPS["usd"]) and caps["brain_calls"] == 40.0
    objective.ensure_caps(conn, mid)
    assert conn.execute("SELECT count(*) FROM budgets WHERE mission_id=?", (mid,)).fetchone()[0] == len(DEFAULT_CAPS) + 1
    assert not conn.in_transaction


def test_ensure_caps_on_a_mission_that_has_them_all_writes_nothing(conn, tmp_path):
    mid = objective.start(write(tmp_path, "Order a tea."))
    before = conn.execute("SELECT count(*) FROM events").fetchone()[0]
    objective.ensure_caps(conn, mid)
    assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == before


def test_start_closes_its_connection(conn, tmp_path, monkeypatch):
    closed = []

    class Wrapped:
        def __init__(self, inner):
            self.inner = inner

        def __getattr__(self, name):
            return getattr(self.inner, name)

        def close(self):
            closed.append(1)
            self.inner.close()

    monkeypatch.setattr(objective, "connect", lambda: Wrapped(connect()))
    monkeypatch.setattr(objective, "tx", lambda c: _tx(c))
    from tanishi.missions.store import tx as real_tx

    def _tx(c):
        return real_tx(c.inner if isinstance(c, Wrapped) else c)

    monkeypatch.setattr(plans, "tx", lambda c: real_tx(c.inner if isinstance(c, Wrapped) else c))
    objective.start(write(tmp_path, "Order a tea."))
    assert closed == [1]


def test_the_origin_and_personal_flag_are_keywords_and_the_signatures_evaluate(conn, tmp_path):
    p = write(tmp_path, "Order a tea.")
    with pytest.raises(TypeError):
        objective.spec_from_file(p, "owner")
    with pytest.raises(TypeError):
        objective.start(p, "owner")
    for fn in (objective.spec_from_file, objective.start, objective.ensure_caps, objective._title_of):
        hints = typing.get_type_hints(fn)
        assert hints
    assert objective.__all__ == ["ensure_caps", "spec_from_file", "start"]
