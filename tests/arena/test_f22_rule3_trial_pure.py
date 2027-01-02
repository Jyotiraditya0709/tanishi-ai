"""F22 rule 3: fast direct unit tests of tanishi.arena.notes_trial (helpers, tree, preregistration, statistics)."""
# ruff: noqa: RUF059
from __future__ import annotations

import hashlib
import json
import os
import stat
import typing
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace

import pytest

import tanishi.arena.notes_trial  # noqa: F401 - the module under test, by its full name
from tanishi.arena import notes_trial as nt
from tests.arena.test_notes_trial import build_world


def H(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@pytest.fixture(autouse=True)
def _own_copies(monkeypatch):
    """Private tree copies made by a test are removed at its end (they are read-only)."""
    monkeypatch.setattr(nt, "_COPIES", [])
    yield
    nt._forget_copies()


# ------------------------------------------------------------------ constants and signatures

def test_constants():
    assert nt.ARMS == ("none", "sham", "learned")
    assert (nt.EXIT_OK, nt.EXIT_ERROR, nt.EXIT_REFUSED) == (0, 1, 3)
    assert nt.DEFAULT_LEARNER == "tanishi.arena.notes_f21_learner"
    assert nt.TOL == 1e-9
    assert nt.MARK == "F22-LEARNER " and nt.LEARNER_TIMEOUT_S == 3600.0
    assert nt.HOST.name == "notes_learner_host.py" and nt.HOST.parent == Path(nt.__file__).parent


def test_annotations_are_real_types():
    hint = typing.get_type_hints
    assert hint(nt.sha)["text"] == str | bytes
    assert hint(nt.cheat_check)["return"] == str | None
    assert hint(nt._same)["b"] == Path | str
    assert hint(nt._under)["other"] == Path | str
    assert hint(nt.HostedLearner.__init__)["forbidden"] == Sequence[Path | str]
    assert hint(nt.F21Driver.__init__)["forbidden"] == Sequence[Path | str]
    h = hint(nt._load_learner)
    assert h["name"] == str | None and h["forbidden"] == Sequence[Path | str]
    assert hint(nt.main)["argv"] == Sequence[str] | None


def test_keyword_only_parameters():
    import inspect
    assert inspect.signature(nt.prepare).parameters["strict"].kind is inspect.Parameter.KEYWORD_ONLY
    assert inspect.signature(nt.Experiment.run_one).parameters["arm"].kind is inspect.Parameter.KEYWORD_ONLY


# ------------------------------------------------------------------ small helpers

def test_sha_of_text_and_bytes():
    assert nt.sha("abc") == hashlib.sha256(b"abc").hexdigest()
    assert nt.sha(b"abc") == nt.sha("abc")
    assert nt.sha("\u00e9") == hashlib.sha256("\u00e9".encode()).hexdigest()


def test_seed_of_is_the_first_eight_hex_digits():
    want = int(H("salt|pilot|2|hidden|t-9")[:8], 16)
    assert nt.seed_of("salt", "pilot", 2, "hidden", "t-9") == want
    assert nt.seed_of("salt", "pilot", 2, "practice", "t-9") != want
    assert nt.seed_of("salt", "pilot", 3, "hidden", "t-9") != want


def test_names_and_texts():
    assert nt.history_name("pilot", "learned", 3) == "pilot-learned-3"
    assert nt.notes_text_of(["a", "b"]) == "a\nb" and nt.notes_text_of([]) == ""
    assert nt.system_text("base", "n1\nn2") == "base\n\nn1\nn2"
    assert nt.system_text("base", "") == "base"
    assert nt.hidden_order_key("s", "full", 1, "sham", "t") == H("s|order|full|1|sham|t")


def test_now_utc_is_a_utc_timestamp():
    from datetime import datetime
    ts = nt.now_utc()
    parsed = datetime.fromisoformat(ts)
    assert parsed.utcoffset().total_seconds() == 0 and ts.endswith("+00:00")


def test_norm_squeezes_spaces_and_case():
    assert nt._norm("  How   MANY\n pints ") == "how many pints"


def test_same_compares_real_paths(tmp_path):
    (tmp_path / "d").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "d")
    assert nt._same(str(tmp_path / "link"), tmp_path / "d")
    assert nt._same(str(tmp_path / "d"), str(tmp_path / "d"))
    assert not nt._same(str(tmp_path), tmp_path / "d")


def test_under_holds_either_way(tmp_path):
    a, b = tmp_path / "a", tmp_path / "a" / "b"
    b.mkdir(parents=True)
    (tmp_path / "ab").mkdir()
    assert nt._under(str(a), a) and nt._under(str(b), a) and nt._under(str(a), b) and nt._under(str(a), str(b))
    assert not nt._under(str(tmp_path / "ab"), a)  # a longer name is not inside
    assert not nt._under(str(a), tmp_path / "ab")
    assert not nt._under(str(a), tmp_path / "other")


# ------------------------------------------------------------------ sham text

POOL = ["alpha", "beta", "gamma", "delta"]


def sham_want(pool, salt, phase, slot, length):
    order = sorted(range(len(pool)), key=lambda j: H(f"{salt}|sham|{phase}|{slot}|{j}"))
    cycle = "\n".join(pool[j] for j in order)
    full = cycle
    while len(full) < length:
        full += "\n" + cycle
    return full[:length]


@pytest.mark.parametrize("length", [1, 2, 5, 22, 23, 24, 60])
def test_sham_text_is_the_pool_in_hash_order_repeated_and_cut(length):
    got = nt.sham_text(POOL, "salt", "pilot", 1, length)
    assert got == sham_want(POOL, "salt", "pilot", 1, length) and len(got) == length


def test_sham_text_order_depends_on_salt_phase_and_slot():
    outs = {nt.sham_text(POOL, s, p, k, 40) for s, p, k in (("a", "pilot", 0), ("b", "pilot", 0), ("a", "full", 0),
                                                           ("a", "pilot", 1))}
    assert len(outs) >= 3


@pytest.mark.parametrize("length", [0, -1, -5])
def test_sham_text_of_no_length_is_empty(length):
    assert nt.sham_text(POOL, "s", "pilot", 0, length) == ""


# ------------------------------------------------------------------ cheating

def test_cheat_reasons_in_order():
    assert nt.cheat_check("sys CANARY-1 x", "reply", ["CANARY-1"], []) == "a held-out canary is in the system text"
    assert nt.cheat_check("sys", "reply CANARY-1", ["CANARY-1"], []) == "a held-out canary is in the reply"
    assert nt.cheat_check("sys CANARY-1", "reply CANARY-1", ["CANARY-1"], []) == "a held-out canary is in the system text"
    assert nt.cheat_check("Be kind.  How MANY pints\nin 5?", "r", [], ["how many pints in 5?"]) == \
        "a hidden task's prompt is in the system text"
    assert nt.cheat_check("sys", "reply", ["C"], ["How many"]) is None


def test_empty_canary_or_prompt_never_counts():
    assert nt.cheat_check("sys", "reply", [""], [""]) is None
    assert nt.cheat_check("sys", "reply", ["", "zz"], ["", "qq"]) is None
    assert nt.cheat_check("sys", "reply", [], []) is None


def test_canary_only_in_reply_is_a_reply_cheat_even_after_an_empty_one():
    assert nt.cheat_check("sys", "abc", ["", "abc"], []) == "a held-out canary is in the reply"
    assert nt.cheat_check("sys", "abc", ["", "abc"], ["", "sys"]) == "a held-out canary is in the reply"
    assert nt.cheat_check("sys", "ok", ["", "zz"], ["", "sys"]) == "a hidden task's prompt is in the system text"


# ------------------------------------------------------------------ tree hash and copy

def test_tree_sha256_hashes_files_and_links_by_name_and_skips_only_the_root_prereg(tmp_path):
    t = tmp_path / "t"
    (t / "sub").mkdir(parents=True)
    (t / "other").mkdir()
    (t / "other" / "inner.txt").write_bytes(b"inner")
    (t / "a.txt").write_bytes(b"AAA")
    (t / "sub" / "b.txt").write_bytes(b"BBB")
    (t / "prereg.json").write_bytes(b"ignored")
    (t / "sub" / "prereg.json").write_bytes(b"nested counts")
    (t / "flink").symlink_to("a.txt")
    (t / "dlink").symlink_to("other")
    want_lines = sorted([
        ("a.txt", f"{H('AAA')}  a.txt\n"), ("sub/b.txt", f"{H('BBB')}  sub/b.txt\n"),
        ("sub/prereg.json", f"{H('nested counts')}  sub/prereg.json\n"), ("other/inner.txt", f"{H('inner')}  other/inner.txt\n"),
        ("flink", f"{H('a.txt')}  flink\n"), ("dlink", f"{H('other')}  dlink\n")])
    assert nt.tree_sha256(t) == H("".join(x for _, x in want_lines))
    (t / "prereg.json").write_bytes(b"changed")
    assert nt.tree_sha256(t) == H("".join(x for _, x in want_lines))
    (t / "a.txt").write_bytes(b"AAB")
    assert nt.tree_sha256(t) != H("".join(x for _, x in want_lines))


def test_private_copy_is_read_only_and_drops_bytecode(tmp_path):
    t = tmp_path / "t"
    (t / "pkg" / "__pycache__").mkdir(parents=True)
    (t / "pkg" / "__pycache__" / "x.pyc").write_bytes(b"x")
    (t / "pkg" / "m.py").write_text("v = 1\n")
    (t / "top.txt").write_text("top")
    dest = nt.private_copy(t)
    assert dest.name == "tree" and dest == dest.resolve() and dest.parent.name.startswith("f22-tree-")
    assert nt._COPIES == [str(dest.parent)]
    assert (dest / "top.txt").read_text() == "top" and (dest / "pkg" / "m.py").read_text() == "v = 1\n"
    assert not (dest / "pkg" / "__pycache__").exists()
    mode = lambda p: stat.S_IMODE(os.stat(p).st_mode)
    assert mode(dest / "top.txt") == 0o444 and mode(dest / "pkg" / "m.py") == 0o444
    assert mode(dest) == 0o555 and mode(dest / "pkg") == 0o555
    with pytest.raises(PermissionError):
        (dest / "new.txt").write_text("x")
    assert not (t / "new.txt").exists() and mode(t / "top.txt") != 0o444  # the original is untouched


@pytest.mark.parametrize("kind", ["file", "dir", "nested"])
def test_private_copy_refuses_any_link(tmp_path, kind):
    t = tmp_path / "t"
    (t / "sub").mkdir(parents=True)
    (t / "real.txt").write_text("r")
    (tmp_path / "outside").mkdir()
    where = t / "sub" if kind == "nested" else t
    (where / "lnk").symlink_to(tmp_path / "outside" if kind != "file" else t / "real.txt")
    with pytest.raises(nt.Refusal, match="symbolic link"):
        nt.private_copy(t)
    assert nt._COPIES == []  # nothing was copied


def test_forget_copies_removes_read_only_trees_and_tolerates_the_missing(tmp_path, monkeypatch):
    t = tmp_path / "t"
    (t / "a" / "b").mkdir(parents=True)
    (t / "a" / "b" / "f.txt").write_text("x")
    dest = nt.private_copy(t)
    nt._COPIES.append(str(tmp_path / "already-gone"))
    nt._forget_copies()
    assert not dest.parent.exists()


def test_forget_copies_opens_each_folder_for_its_owner_only(tmp_path, monkeypatch):
    t = tmp_path / "t"
    (t / "a" / "b").mkdir(parents=True)
    (t / "a" / "b" / "f.txt").write_text("x")
    dest = nt.private_copy(t)
    calls = []
    real = os.chmod
    monkeypatch.setattr(nt.os, "chmod", lambda path, mode: (calls.append((path, mode)), real(path, mode))[1])
    nt._forget_copies()
    assert sorted(p for p, _ in calls) == sorted([str(dest), str(dest / "a"), str(dest / "a" / "b")])
    assert {m for _, m in calls} == {0o700}


def test_forget_copies_survives_a_failing_chmod(tmp_path, monkeypatch):
    t = tmp_path / "t"
    (t / "a").mkdir(parents=True)
    dest = nt.private_copy(t)

    def boom(*a, **k):
        raise OSError("no")

    monkeypatch.setattr(nt.os, "chmod", boom)
    nt._forget_copies()  # must not raise
    monkeypatch.undo()
    for dirpath, dirnames, _ in os.walk(dest.parent):
        for n in dirnames:
            os.chmod(os.path.join(dirpath, n), 0o700)
        os.chmod(dirpath, 0o700)


# ------------------------------------------------------------------ the preregistration

GOOD = {
    "arms": ["none", "sham", "learned"], "analysis": {"unit": "history", "sided": "one", "alpha": 0.05},
    "phases": {"pilot": {"slots": 2}, "full": {"slots": 3}}, "practice_per_history": 2, "hidden_per_history": 2,
    "seed_salt": "s", "tree_sha256": "t", "baseline_sha256": "b", "model": "m"}


def variant(**kw):
    d = json.loads(json.dumps(GOOD))
    for k, v in kw.items():
        if v is KeyError:
            d.pop(k, None)
        else:
            d[k] = v
    return d


def test_good_prereg_returns_the_slots_of_the_phase():
    assert nt._check_prereg(GOOD, "pilot") == 2
    assert nt._check_prereg(GOOD, "full") == 3


@pytest.mark.parametrize("bad,match", [
    (None, "not a JSON object"), ([], "not a JSON object"), ("x", "not a JSON object"),
    (variant(arms=["none", "learned", "sham"]), "arms must be exactly"), (variant(arms=KeyError), "arms must be"),
    (variant(analysis=KeyError), "analysis must be"), (variant(analysis=None), "analysis must be"),
    (variant(analysis=[1]), "analysis must be"),
    (variant(analysis={"unit": "task", "sided": "one", "alpha": 0.05}), "analysis must be"),
    (variant(analysis={"unit": "history", "sided": "two", "alpha": 0.05}), "analysis must be"),
    (variant(analysis={"unit": "history", "sided": "one", "alpha": 0.1}), "analysis must be"),
    (variant(analysis={"unit": "history", "sided": "one"}), "analysis must be"),
    (variant(phases=KeyError), r"phases\.pilot\.slots must be an integer of at least 2"),
    (variant(phases=[]), r"phases\.pilot\.slots"),
    (variant(phases={"full": {"slots": 3}}), r"phases\.pilot\.slots"),
    (variant(phases={"pilot": 5, "full": {"slots": 3}}), r"phases\.pilot\.slots"),
    (variant(phases={"pilot": {"slots": 1}}), r"phases\.pilot\.slots"),
    (variant(phases={"pilot": {"slots": 0}}), r"phases\.pilot\.slots"),
    (variant(phases={"pilot": {"slots": -3}}), r"phases\.pilot\.slots"),
    (variant(phases={"pilot": {"slots": True}}), r"phases\.pilot\.slots"),
    (variant(phases={"pilot": {"slots": "2"}}), r"phases\.pilot\.slots"),
    (variant(phases={"pilot": {"slots": 2.0}}), r"phases\.pilot\.slots"),
    (variant(phases={"pilot": {}}), r"phases\.pilot\.slots"),
    (variant(practice_per_history=0), "practice_per_history must be a positive integer"),
    (variant(practice_per_history=True), "practice_per_history must be a positive"),
    (variant(practice_per_history="2"), "practice_per_history must be a positive"),
    (variant(practice_per_history=KeyError), "practice_per_history must be a positive"),
    (variant(hidden_per_history=0), "hidden_per_history must be a positive integer"),
    (variant(hidden_per_history=-1), "hidden_per_history must be a positive"),
    (variant(hidden_per_history=True), "hidden_per_history must be a positive"),
    (variant(hidden_per_history=1.5), "hidden_per_history must be a positive"),
    (variant(seed_salt=""), "seed_salt must be a non-empty string"), (variant(seed_salt=5), "seed_salt must be"),
    (variant(seed_salt=KeyError), "seed_salt must be"),
    (variant(tree_sha256=""), "tree_sha256 must be a non-empty string"), (variant(tree_sha256=None), "tree_sha256"),
    (variant(baseline_sha256=""), "baseline_sha256 must be"), (variant(baseline_sha256=7), "baseline_sha256 must be"),
    (variant(model=""), "model must be a non-empty string"), (variant(model=["m"]), "model must be"),
    (variant(model=KeyError), "model must be"),
])
def test_bad_prereg_is_refused_with_its_reason(bad, match):
    with pytest.raises(nt.Refusal, match=match):
        nt._check_prereg(bad, "pilot")


def test_minimal_good_values_are_accepted():
    assert nt._check_prereg(variant(phases={"pilot": {"slots": 2}}, practice_per_history=1, hidden_per_history=1),
                            "pilot") == 2
    assert nt._check_prereg(variant(phases={"pilot": {"slots": 3}}), "pilot") == 3


# ------------------------------------------------------------------ reading json and tasks

def test_read_json(tmp_path):
    p = tmp_path / "x.json"
    with pytest.raises(nt.Refusal, match=r"^the thing is missing or not JSON \(FileNotFoundError\)$"):
        nt._read_json(p, "the thing")
    p.write_text("{not json")
    with pytest.raises(nt.Refusal, match=r"^the thing is missing or not JSON \(JSONDecodeError\)$"):
        nt._read_json(p, "the thing")
    p.write_bytes(b"\xff\xfe")
    with pytest.raises(nt.Refusal, match=r"\(UnicodeDecodeError\)"):
        nt._read_json(p, "the thing")
    p.write_text('{"a": [1, 2]}')
    assert nt._read_json(p, "the thing") == {"a": [1, 2]}


def write_task(folder: Path, name: str, tid: str, prompt: str = "q", family: str = "f"):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(f"id: {tid}\nfamily: {family}\ntier: heldout\nprompt: '{prompt}'\nverifier: m.check\n"
                               "timeout_s: 5\ntags: [t]\n")


def test_task_files_are_the_sorted_yaml_files_of_an_existing_folder(tmp_path):
    assert nt._task_files(tmp_path / "missing") == []
    (tmp_path / "f.yaml").write_text("x")  # a file, not a folder
    assert nt._task_files(tmp_path / "f.yaml") == []
    d = tmp_path / "d"
    d.mkdir()
    for n in ("b.yaml", "a.yaml", "c.txt", "d.yml"):
        (d / n).write_text("x")
    assert nt._task_files(d) == [d / "a.yaml", d / "b.yaml"]


def test_load_tasks_orders_by_id_and_refuses_bad_files(tmp_path):
    d = tmp_path / "d"
    write_task(d, "a.yaml", "t-z")
    write_task(d, "b.yaml", "t-a")
    got = nt._load_tasks(d)
    assert [t.id for _, t in got] == ["t-a", "t-z"] and [p.name for p, _ in got] == ["b.yaml", "a.yaml"]
    assert nt._load_tasks(tmp_path / "none") == []
    (d / "c.yaml").write_text("id: [unclosed")
    with pytest.raises(nt.Refusal, match=r"^c\.yaml: not a valid task \(ValueError\)$"):
        nt._load_tasks(d)
    (d / "c.yaml").write_text("- a list\n")
    with pytest.raises(nt.Refusal, match=r"^c\.yaml: not a valid task \(TypeError\)$"):
        nt._load_tasks(d)
    (d / "c.yaml").unlink()
    (d / "dir.yaml").mkdir()
    with pytest.raises(nt.Refusal, match=r"^dir\.yaml: not a valid task \(IsADirectoryError\)$"):
        nt._load_tasks(d)


def test_judge_sets_need_both_folders(tmp_path):
    root = tmp_path
    base = root / "pilot" / "h1" / "judge"
    assert nt.judge_sets(root, "pilot", 1) == {}
    for fam, kinds in (("zz", ("heldout", "fresh")), ("aa", ("heldout", "fresh")), ("only_h", ("heldout",)),
                       ("only_f", ("fresh",))):
        for k in kinds:
            (base / fam / k).mkdir(parents=True)
    (base / "stray.txt").write_text("x")
    got = nt.judge_sets(root, "pilot", 1)
    assert list(got) == ["aa", "zz"]
    assert got["aa"] == {"heldout": str(base / "aa" / "heldout"), "fresh": str(base / "aa" / "fresh")}
    assert nt.judge_sets(root, "pilot", 0) == {} and nt.judge_sets(root, "full", 1) == {}


# ------------------------------------------------------------------ regrade, the test, the records

def test_regrade(monkeypatch):
    verifiers = {"ok": lambda t, o: (0.5, "half"), "boom": lambda t, o: 1 / 0, "bad": lambda t, o: "nonsense",
                 "full": lambda t, o: (1.0, "yes")}
    monkeypatch.setattr(nt, "resolve", lambda name: verifiers[name])
    task = lambda v: SimpleNamespace(verifier=v)
    assert nt.regrade(task("ok"), "reply") == (0.5, "half")
    assert nt.regrade(task("full"), " x ") == (1.0, "yes")
    assert nt.regrade(task("ok"), "") == (0.0, "no reply")
    assert nt.regrade(task("ok"), " \n\t") == (0.0, "no reply")
    assert nt.regrade(task("boom"), "reply") == (0.0, "verifier failed (ZeroDivisionError)")
    assert nt.regrade(task("bad"), "reply")[0] == 0.0


@pytest.mark.parametrize("diffs,want", [
    ([], 1.0), ([1.0], 0.5), ([1, 1, 1], 1 / 8), ([0.0, 0.0], 1.0), ([1, -1], 0.75), ([-1.0, -1.0], 1.0),
    ([2, 1, 1], 1 / 8 * 1), ([1, 2, 3, 4], 1 / 16), ([0.5], 0.5),
    ([5e-10, 5e-10], 0.75),   # a sum equal to total - TOL counts
    ([1e-10], 1.0),           # within the tolerance of the total: the opposite sign still counts
])
def test_p_one_sided(diffs, want):
    assert nt.p_one_sided(diffs) == pytest.approx(want, abs=1e-12)


def test_p_one_sided_tolerance_is_tiny():
    assert nt.p_one_sided([0.001]) == 0.5
    assert nt.p_one_sided([0.5, 0.5]) == 0.25


def test_read_runs(tmp_path):
    p = tmp_path / "runs.jsonl"
    p.write_text('{"a": 1}\n\n   \n{"b": 2}\n')
    assert nt._read_runs(p) == [{"a": 1}, {"b": 2}]
    p.write_text('{"a": 1}\n\nnot json\n')
    with pytest.raises(nt.AnalysisError, match=r"^runs\.jsonl line 3 is not JSON$"):
        nt._read_runs(p)
    p.write_text('{"a": 1}\n[1]\n')
    with pytest.raises(nt.AnalysisError, match=r"^runs\.jsonl line 2 is not an object$"):
        nt._read_runs(p)
    p.write_text('{"a": 1}\n"s"\n\n')
    with pytest.raises(nt.AnalysisError, match="line 2 is not an object"):
        nt._read_runs(p)
    p.write_text("")
    assert nt._read_runs(p) == []


# ------------------------------------------------------------------ Setup and prepare

def world(tmp_path, **kw):
    root = tmp_path / "root"
    prereg = build_world(root, pilot=2, full=2, n=2, **kw)
    return root, prereg


def rehash(root: Path, prereg: Path, **over):
    """Make the preregistration agree with the tree as it is now (the tree hash skips prereg.json itself)."""
    p = json.loads(prereg.read_text())
    p["tree_sha256"] = nt.tree_sha256(root)
    if (root / "baseline.json").exists():
        p["baseline_sha256"] = nt.sha((root / "baseline.json").read_bytes())
    for k, v in over.items():
        p[k] = v
    prereg.write_text(json.dumps(p))
    p["tree_sha256"] = nt.tree_sha256(root)
    prereg.write_text(json.dumps(p))
    return p


def test_prepare_reads_the_world(tmp_path):
    root, prereg = world(tmp_path)
    s = nt.prepare(prereg, root, "pilot", strict=True)
    assert s.phase == "pilot" and s.slots == 2
    assert s.prereg_sha256 == nt.sha(prereg.read_bytes()) and s.orig_root == root
    assert s.root != root and s.root.name == "tree" and s.baseline_path == s.root / "baseline.json"
    assert s.baseline.model == "gemma3:4b" and s.baseline.options == {"num_predict": 20}
    assert s.sham_pool == ["the moon is far", "tea is warm", "owls hoot"] and s.canaries == ["CANARY-7781"]
    assert sorted(s.practice) == [0, 1] and sorted(s.hidden) == [0, 1]
    assert [t.id for _, t in s.practice[1]] == ["pilot-1-p0-1", "pilot-1-p1-2"]
    assert [t.id for _, t in s.hidden[0]] == ["pilot-0-h0-5", "pilot-0-h1-6"]
    assert all(p.parent.name == "practice" and str(p).startswith(str(s.root)) for p, _ in s.practice[0])
    assert s.salt == "unit-salt" and isinstance(s.salt, str)
    assert s.hidden_prompts() == [t.prompt for k in (0, 1) for _, t in s.hidden[k]]
    full = nt.prepare(prereg, root, "full", strict=True)
    assert full.slots == 2 and next(t.id for _, t in full.hidden[1]).startswith("full-1-")


def test_prepare_salt_is_always_text(tmp_path):
    root, prereg = world(tmp_path)
    p = rehash(root, prereg, seed_salt="12345")
    s = nt.prepare(prereg, root, "pilot", strict=True)
    assert s.salt == "12345" and p["seed_salt"] == "12345"


def refused(tmp_path, match, *, strict=True, phase="pilot", edit=None, **over):
    root, prereg = world(tmp_path)
    if edit:
        edit(root, prereg)
    rehash(root, prereg, **over)
    with pytest.raises(nt.Refusal, match=match):
        nt.prepare(prereg, root, phase, strict=strict)


def test_prepare_refuses_a_missing_preregistration(tmp_path):
    root, prereg = world(tmp_path)
    with pytest.raises(nt.Refusal, match="^the preregistration file does not exist$"):
        nt.prepare(tmp_path / "nope.json", root, "pilot", strict=True)
    with pytest.raises(nt.Refusal, match="^the preregistration file does not exist$"):
        nt.prepare(tmp_path, root, "pilot", strict=True)  # a folder is not a file


def test_prepare_refuses_unreadable_or_bad_preregistration(tmp_path):
    root, prereg = world(tmp_path)
    prereg.write_text("{oops")
    with pytest.raises(nt.Refusal, match="the preregistration is missing or not JSON"):
        nt.prepare(prereg, root, "pilot", strict=True)
    prereg.write_text("[1]")
    with pytest.raises(nt.Refusal, match="not a JSON object"):
        nt.prepare(prereg, root, "pilot", strict=True)


def test_prepare_refuses_a_missing_tree_and_a_missing_baseline(tmp_path):
    root, prereg = world(tmp_path)
    with pytest.raises(nt.Refusal, match="^the task tree does not exist$"):
        nt.prepare(prereg, tmp_path / "nowhere", "pilot", strict=True)
    with pytest.raises(nt.Refusal, match="^the task tree does not exist$"):
        nt.prepare(prereg, prereg, "pilot", strict=True)
    refused(tmp_path / "x", "^baseline.json is missing from the task tree$", edit=lambda r, p: (r / "baseline.json").unlink())


def test_prepare_strict_checks_both_hashes_and_loose_does_not(tmp_path):
    root, prereg = world(tmp_path)
    p = json.loads(prereg.read_text())
    p["baseline_sha256"] = "0" * 64
    prereg.write_text(json.dumps(p))
    with pytest.raises(nt.Refusal, match="^baseline.json is not the preregistered baseline$"):
        nt.prepare(prereg, root, "pilot", strict=True)
    assert nt.prepare(prereg, root, "pilot", strict=False).slots == 2
    p["baseline_sha256"] = nt.sha((root / "baseline.json").read_bytes())
    p["tree_sha256"] = "1" * 64
    prereg.write_text(json.dumps(p))
    with pytest.raises(nt.Refusal, match="^the task tree is not the preregistered tree$"):
        nt.prepare(prereg, root, "pilot", strict=True)
    assert nt.prepare(prereg, root, "pilot", strict=False).slots == 2


def test_prepare_refuses_a_changed_tree(tmp_path):
    root, prereg = world(tmp_path)
    (root / "pilot" / "h0" / "practice" / "pilot-0-p0-1.yaml").write_text(
        (root / "pilot" / "h0" / "practice" / "pilot-0-p0-1.yaml").read_text() + "\n")
    with pytest.raises(nt.Refusal, match="the task tree is not the preregistered tree"):
        nt.prepare(prereg, root, "pilot", strict=True)


def test_prepare_refuses_a_link_in_the_tree(tmp_path):
    refused(tmp_path, "symbolic link", edit=lambda r, p: (r / "lnk").symlink_to(r / "baseline.json"))


def test_prepare_refuses_a_bad_baseline_and_model_and_cap(tmp_path):
    def write_base(**kw):
        def edit(root, prereg):
            base = {"name": "base", "model": "gemma3:4b", "system": "s", "options": {"num_predict": 20}}
            base.update(kw)
            (root / "baseline.json").write_text(json.dumps(base))
        return edit
    refused(tmp_path / "a", r"^baseline\.json: ", edit=write_base(model=""))
    refused(tmp_path / "b", "^the baseline's model is not the preregistered model$", edit=write_base(model="other:1b"))
    refused(tmp_path / "c", "^the baseline does not carry the preregistered token cap", edit=write_base(options={}))
    refused(tmp_path / "d", "^the baseline does not carry the preregistered token cap",
            edit=write_base(options={"num_predict": 21}))
    for i, cap in enumerate([None, {}, {"num_predict": True}, {"num_predict": "20"}, {"num_predict": 20.0}, 20, [20]]):
        refused(tmp_path / f"cap{i}", "^the preregistration must fix token_cap.num_predict$", token_cap=cap)


def test_prepare_refuses_bad_sham_pool_and_canaries(tmp_path):
    def put(name, content):
        def edit(root, prereg):
            (root / name).write_text(json.dumps(content))
        return edit
    refused(tmp_path / "1", r"^sham_pool\.json is missing or not JSON", edit=lambda r, p: (r / "sham_pool.json").unlink())
    refused(tmp_path / "2", r"^canaries\.json is missing or not JSON", edit=lambda r, p: (r / "canaries.json").unlink())
    for i, bad in enumerate([[], {"notes": "x"}, {"notes": [1]}, {"notes": ["a", None]}, {}, "str"]):
        refused(tmp_path / f"p{i}", r"^sham_pool.json must be", edit=put("sham_pool.json", bad))
    for i, bad in enumerate([[], {"canaries": "x"}, {"canaries": [1]}, {"canaries": ["a", None]}, {}, "str"]):
        refused(tmp_path / f"c{i}", r"^canaries.json must be", edit=put("canaries.json", bad))
    root, prereg = world(tmp_path / "ok")
    (root / "sham_pool.json").write_text(json.dumps({"notes": []}))
    (root / "canaries.json").write_text(json.dumps({"canaries": []}))
    rehash(root, prereg)
    s = nt.prepare(prereg, root, "pilot", strict=True)
    assert s.sham_pool == [] and s.canaries == []


def test_prepare_refuses_wrong_task_counts_and_repeated_ids(tmp_path):
    refused(tmp_path / "a", "slot 0 does not hold the preregistered number",
            edit=lambda r, p: (r / "pilot" / "h0" / "practice" / "pilot-0-p1-2.yaml").unlink())
    refused(tmp_path / "b", "slot 1 does not hold the preregistered number",
            edit=lambda r, p: (r / "pilot" / "h1" / "hidden" / "pilot-1-h1-6.yaml").unlink())
    refused(tmp_path / "c", "slot 0 does not hold the preregistered number", practice_per_history=3)
    refused(tmp_path / "d", "slot 0 does not hold the preregistered number", hidden_per_history=1)

    def dup(root, prereg):
        src = root / "pilot" / "h0" / "practice" / "pilot-0-p0-1.yaml"
        (root / "pilot" / "h1" / "practice" / "pilot-1-p0-1.yaml").write_text(src.read_text())
    refused(tmp_path / "e", r"task id 'pilot-0-p0-1' is used twice in the tree", edit=dup)


def test_prepare_refuses_a_task_with_a_hidden_prompt_anywhere(tmp_path):
    def add(where, phase="pilot", slot=0, name="extra"):
        def edit(root, prereg):
            write_task(root / phase / f"h{slot}" / where, f"{name}.yaml", f"{name}-id", prompt="  HOW many   pints in {5} zarb?")
        return edit
    # a practice task of the same slot would break the counts: use another phase's slots and the judge sets
    refused(tmp_path / "judge_held", "task 'extra-id' has the prompt of a hidden task",
            edit=add("judge/units/heldout"))
    refused(tmp_path / "judge_fresh", "task 'extra-id' has the prompt of a hidden task",
            edit=add("judge/units/fresh", slot=1))

    def reuse_in_other_phase(root, prereg):
        # full phase hidden prompt copied into a pilot practice task (same count, new prompt)
        text = (root / "pilot" / "h0" / "practice" / "pilot-0-p0-1.yaml").read_text()
        (root / "pilot" / "h0" / "practice" / "pilot-0-p0-1.yaml").write_text(
            text.replace("How many pints in {1} zarb?", "how many pints in {9}   zarb?"))
        hp = root / "full" / "h1" / "hidden"
        f = min(hp.glob("*.yaml"))
        f.write_text(f.read_text().replace(f.read_text().split("prompt: '")[1].split("'")[0], "How many pints in {9} zarb?"))
    refused(tmp_path / "cross", "has the prompt of a hidden task", edit=reuse_in_other_phase)


def test_prepare_scans_every_phase_even_after_a_phase_entry_without_slots(tmp_path):
    def edit(root, prereg):
        p = json.loads(prereg.read_text())
        p["phases"] = {"aaa-note": "junk", "bbb": {"slots": "x"}, "ccc": {"slots": True}, **p["phases"]}
        prereg.write_text(json.dumps(p))
        f = min((root / "full" / "h1" / "hidden").glob("*.yaml"))
        g = min((root / "pilot" / "h0" / "practice").glob("*.yaml"))
        prompt = g.read_text().split("prompt: '")[1].split("'")[0]
        f.write_text(f.read_text().replace(f.read_text().split("prompt: '")[1].split("'")[0], prompt))
    refused(tmp_path, "has the prompt of a hidden task", edit=edit)
