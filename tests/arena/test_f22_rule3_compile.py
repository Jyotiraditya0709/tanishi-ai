"""F22 rule 3: direct unit tests of tanishi.arena.notes_f21_compile.learn_step (F21's compiler is faked)."""
from __future__ import annotations

import json
from pathlib import Path

import tanishi.arena.notes_f21_compile  # noqa: F401 - the module under test, by its full name
from tanishi.arena import notes_f21_compile as nc
from tanishi.compiler import learn


def setup(monkeypatch, tmp_path, ids):
    seen = {}

    def fake_compile(mission, baseline):
        seen["mission"], seen["baseline"] = mission, baseline
        return ids

    def fake_mission_of(context, record):
        seen["mission_args"] = (context, record)
        return {"the": "mission"}

    def fake_kept(db):
        seen["db"] = db
        return ["kept note"]

    monkeypatch.setattr(learn, "compile_mission", fake_compile)
    monkeypatch.setattr(nc, "mission_of", fake_mission_of)
    monkeypatch.setattr(nc, "kept_notes", fake_kept)
    home = tmp_path / "hist"
    ctx = {"workdir": str(home / "work" / "deep"), "baseline": str(tmp_path / "base")}
    return ctx, seen, home / "work" / "deep"


def test_learns_nothing_records_why(monkeypatch, tmp_path):
    ctx, seen, work = setup(monkeypatch, tmp_path, [])
    record = {"run_key": "rk1", "family": "fam", "reason": "r" * 300}
    out = nc.learn_step(ctx, record, ["old"])
    assert out == ["kept note"]
    assert seen["db"] == work.parent / "core_state.db" and isinstance(seen["db"], Path)
    assert seen["mission"] == {"the": "mission"} and seen["mission_args"] == (ctx, record)
    assert seen["baseline"] == Path(ctx["baseline"]) and isinstance(seen["baseline"], Path)
    lines = (work / "failures.jsonl").read_text().split("\n")
    assert lines[-1] == "" and len(lines) == 2
    row = json.loads(lines[0])
    assert row == {"run_key": "rk1", "step": "compile", "error": "nothing learned from this run: " + "r" * 200}
    assert json.loads((work / "candidates.json").read_text()) == {"candidates": [], "family": "fam"}


def test_reason_is_empty_text_when_missing_and_history_is_appended(monkeypatch, tmp_path):
    ctx, _, work = setup(monkeypatch, tmp_path, [])
    nc.learn_step(ctx, {"run_key": "a", "family": "f"}, [])
    nc.learn_step(ctx, {"run_key": "b", "family": "f", "reason": None}, [])
    nc.learn_step(ctx, {"run_key": "c", "family": "f", "reason": "short"}, [])
    rows = [json.loads(x) for x in (work / "failures.jsonl").read_text().splitlines()]
    assert [r["run_key"] for r in rows] == ["a", "b", "c"]
    assert [r["error"] for r in rows] == ["nothing learned from this run: ", "nothing learned from this run: ",
                                          "nothing learned from this run: short"]


def test_learned_ids_are_reported_and_no_failure_row(monkeypatch, tmp_path):
    ctx, _, work = setup(monkeypatch, tmp_path, ("id1", "id2"))
    out = nc.learn_step(ctx, {"run_key": "k", "family": "fam", "reason": "x"}, [])
    assert out == ["kept note"]
    assert not (work / "failures.jsonl").exists()
    assert json.loads((work / "candidates.json").read_text()) == {"candidates": ["id1", "id2"], "family": "fam"}


def test_reason_exactly_two_hundred_chars_kept_whole(monkeypatch, tmp_path):
    ctx, _, work = setup(monkeypatch, tmp_path, [])
    nc.learn_step(ctx, {"run_key": "k", "family": "f", "reason": "".join(chr(97 + i % 26) for i in range(201))}, [])
    err = json.loads((work / "failures.jsonl").read_text())["error"].removeprefix("nothing learned from this run: ")
    assert err == "".join(chr(97 + i % 26) for i in range(200))
