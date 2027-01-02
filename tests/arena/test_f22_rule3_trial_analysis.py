"""F22 rule 3: fast direct unit tests of tanishi.arena.notes_trial: source-only imports, analysis, report."""
from __future__ import annotations

import importlib
import importlib.machinery
import json
import os
import py_compile
import sys
from types import SimpleNamespace

import pytest

import tanishi.arena.notes_trial  # noqa: F401 - the module under test, by its full name
from tanishi.arena import notes_trial as nt
from tests.arena.test_notes_trial import build_world


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    """Whatever a test does to the import machinery is undone: path, finders, loaded modules, bytecode flag."""
    monkeypatch.setattr(nt, "_COPIES", [])
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "meta_path", list(sys.meta_path))
    monkeypatch.setattr(sys, "modules", dict(sys.modules))
    monkeypatch.setattr(sys, "dont_write_bytecode", sys.dont_write_bytecode)
    yield
    nt._forget_copies()
    importlib.invalidate_caches()


# ------------------------------------------------------------------ _SourceLoader and _TreeFinder

def test_source_loader_never_reads_a_pyc(tmp_path):
    src = tmp_path / "mod_a.py"
    src.write_text("v = 1\n")
    pyc = py_compile.compile(str(src), cfile=str(tmp_path / "mod_a.pyc"), doraise=True)
    st = os.stat(src)
    src.write_text("v = 2\n")  # same size, same mtime: a stale bytecode file would still look valid
    os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert pyc
    loader = nt._SourceLoader("mod_a", str(src))
    ns: dict = {}
    code = loader.get_code("mod_a")
    exec(code, ns)  # noqa: S102
    assert ns["v"] == 2 and code.co_filename == str(src)


def make_tree(tmp_path):
    root = tmp_path / "tree"
    root.mkdir()
    (root / "tmod.py").write_text("where = 'tree'\n")
    (root / "tpkg").mkdir()
    (root / "tpkg" / "__init__.py").write_text("x = 1\n")
    (root / "tpkg" / "sub.py").write_text("y = 2\n")
    return root


def test_tree_finder_finds_tree_modules_as_source(tmp_path):
    root = make_tree(tmp_path)
    finder = nt._TreeFinder(root)
    assert finder.root == str(root)
    spec = finder.find_spec("tmod")
    assert spec is not None and spec.origin == str(root / "tmod.py")
    assert isinstance(spec.loader, nt._SourceLoader)
    pkg = finder.find_spec("tpkg")
    assert isinstance(pkg.loader, nt._SourceLoader) and pkg.submodule_search_locations == [str(root / "tpkg")]
    sub = finder.find_spec("tpkg.sub", pkg.submodule_search_locations)
    assert sub.origin == str(root / "tpkg" / "sub.py") and isinstance(sub.loader, nt._SourceLoader)
    assert finder.find_spec("does_not_exist_anywhere") is None


def test_tree_finder_ignores_everything_outside_the_tree(tmp_path):
    root = make_tree(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    (other / "tmod.py").write_text("where = 'other'\n")
    finder = nt._TreeFinder(root)
    assert finder.find_spec("tmod", [str(other)]) is None  # a given path is searched, and it is not the tree
    assert finder.find_spec("tmod").origin == str(root / "tmod.py")
    assert finder.find_spec("json") is None  # the standard library is not in the tree


def test_tree_finder_a_sibling_with_the_same_prefix_is_not_the_tree(tmp_path):
    root = make_tree(tmp_path)
    sib = tmp_path / "tree2"
    sib.mkdir()
    (sib / "smod.py").write_text("z = 1\n")
    assert nt._TreeFinder(root).find_spec("smod", [str(sib)]) is None


def test_tree_finder_leaves_namespace_packages_and_non_source_loaders_alone(tmp_path):
    root = make_tree(tmp_path)
    (root / "nspkg").mkdir()
    (root / "nspkg" / "inner.py").write_text("q = 1\n")
    assert nt._TreeFinder(root).find_spec("nspkg") is None  # a namespace package has no origin
    src = root / "bytecode_only.py"
    src.write_text("b = 1\n")
    py_compile.compile(str(src), cfile=str(root / "bytecode_only.pyc"), doraise=True)
    src.unlink()
    spec = nt._TreeFinder(root).find_spec("bytecode_only")
    assert spec is not None and isinstance(spec.loader, importlib.machinery.SourcelessFileLoader)
    assert not isinstance(spec.loader, nt._SourceLoader)


# ------------------------------------------------------------------ source_only_imports, activate_tree

def fake_module(name, file):
    m = type(sys)(name)
    if file is not None:
        m.__file__ = str(file)
    return m


def test_source_only_imports_purges_tree_modules_and_installs_the_finder(tmp_path, monkeypatch):
    root = make_tree(tmp_path)
    sib = tmp_path / "tree2"
    sib.mkdir()
    (sib / "x.py").write_text("")
    sys.modules["f22t_in_tree"] = fake_module("f22t_in_tree", root / "tmod.py")
    sys.modules["f22t_in_nested"] = fake_module("f22t_in_nested", root / "tpkg" / "sub.py")
    sys.modules["f22t_sibling"] = fake_module("f22t_sibling", sib / "x.py")
    sys.modules["f22t_no_file"] = fake_module("f22t_no_file", None)
    sys.modules["f22t_builtin"] = fake_module("f22t_builtin", None)
    sys.modules["f22t_builtin"].__file__ = None
    old = nt._TreeFinder(tmp_path / "old")
    keep = object()
    sys.meta_path[:] = [old, keep, *sys.meta_path]
    sys.dont_write_bytecode = False
    nt.source_only_imports(root)
    assert sys.dont_write_bytecode is True
    assert "f22t_in_tree" not in sys.modules and "f22t_in_nested" not in sys.modules
    assert all(n in sys.modules for n in ("f22t_sibling", "f22t_no_file", "f22t_builtin"))
    finders = [f for f in sys.meta_path if isinstance(f, nt._TreeFinder)]
    assert len(finders) == 1 and finders[0] is sys.meta_path[0] and finders[0].root == str(root)
    assert old not in sys.meta_path and keep in sys.meta_path


def test_a_tree_module_imports_from_source_after_activation(tmp_path):
    root = make_tree(tmp_path)
    sys.path.insert(0, str(root))
    nt.source_only_imports(root)
    m = importlib.import_module("tmod")
    assert m.where == "tree" and isinstance(m.__loader__, nt._SourceLoader)
    p = importlib.import_module("tpkg.sub")
    assert p.y == 2 and not (root / "__pycache__").exists() and not (root / "tpkg" / "__pycache__").exists()


def test_activate_tree_puts_the_private_copy_first_and_drops_the_original(tmp_path, monkeypatch):
    orig, copy = tmp_path / "orig", tmp_path / "copy"
    orig.mkdir()
    copy.mkdir()
    (tmp_path / "link").symlink_to(orig)
    monkeypatch.chdir(orig)
    sys.path[:] = [str(orig), "", str(tmp_path / "link"), "/elsewhere", str(copy / "sub"), str(orig) + "x"]
    nt.activate_tree(SimpleNamespace(root=copy, orig_root=orig))
    # "" means the current folder, which is the original: gone; a link to it is gone; a longer name is not
    assert sys.path == [str(copy), "/elsewhere", str(copy / "sub"), str(orig) + "x"]
    assert isinstance(sys.meta_path[0], nt._TreeFinder) and sys.meta_path[0].root == str(copy)


def test_activate_tree_keeps_everything_when_there_is_no_original(tmp_path, monkeypatch):
    copy = tmp_path / "copy"
    copy.mkdir()
    monkeypatch.chdir(tmp_path)
    sys.path[:] = ["", "/a", "/b"]
    nt.activate_tree(SimpleNamespace(root=copy, orig_root=None))
    assert sys.path == [str(copy), "", "/a", "/b"]


def test_activate_tree_matches_the_current_folder_only_for_the_empty_entry(tmp_path, monkeypatch):
    orig, copy = tmp_path / "orig", tmp_path / "copy"
    orig.mkdir()
    copy.mkdir()
    monkeypatch.chdir(orig)
    sys.path[:] = ["/x/one", "/x/two", ""]
    nt.activate_tree(SimpleNamespace(root=copy, orig_root=orig))
    assert sys.path == [str(copy), "/x/one", "/x/two"]


# ------------------------------------------------------------------ analyse

def mk(tmp_path, slots=5, n=2):
    root = tmp_path / "root"
    prereg = build_world(root, pilot=slots, full=2, n=n)
    return nt.prepare(prereg, root, "pilot", strict=True)


def right(task) -> str:
    return f"The answer is {3 * int(task.id.rsplit('-', 1)[-1])}."


def wrong(task) -> str:
    return "The answer is 1000001."


def records(s, reply_of, *, tokens=None, system_of=None):
    out = []
    for arm in nt.ARMS:
        for slot in range(s.slots):
            for idx, (_, t) in enumerate(s.hidden[slot]):
                out.append({"stage": "hidden", "phase": s.phase, "prereg_sha256": s.prereg_sha256, "arm": arm,
                            "slot": slot, "task_id": t.id, "index": idx,
                            "system": system_of(arm, slot, t) if system_of else f"system of {arm}",
                            "reply": reply_of(arm, slot, t),
                            **({"output_tokens": tokens(arm, slot, t)} if tokens else {})})
    return out


def write_runs(path, recs, extra=()):
    path.write_text("".join(json.dumps(r) + "\n" for r in [*extra, *recs]))


@pytest.fixture
def five(tmp_path):
    s = mk(tmp_path)
    return s, tmp_path / "runs.jsonl"


def test_analyse_shows_an_effect_when_learned_beats_both_arms_in_every_history(five):
    s, runs = five
    write_runs(runs, records(s, lambda arm, slot, t: right(t) if arm == "learned" else wrong(t)))
    r = nt.analyse(s, runs)
    assert r["verdict"] == "shown" and r["phase"] == "pilot" and r["label"] == "test" and r["alpha"] == 0.05
    assert r["prereg_sha256"] == s.prereg_sha256
    assert set(r["histories"]) == {f"pilot-{a}-{k}" for a in nt.ARMS for k in range(5)}
    assert r["histories"]["pilot-learned-3"] == {"arm": "learned", "slot": 3, "score": 1.0, "runs": 2, "cheats": 0}
    assert r["histories"]["pilot-sham-0"] == {"arm": "sham", "slot": 0, "score": 0.0, "runs": 2, "cheats": 0}
    assert r["comparisons"] == {
        "learned_vs_none": {"mean_diff": 1.0, "p_one_sided": 1 / 32, "n": 5},
        "learned_vs_sham": {"mean_diff": 1.0, "p_one_sided": 1 / 32, "n": 5}}
    assert r["tokens"] == {"none": None, "sham": None, "learned": None}


def test_analyse_needs_both_comparisons_to_be_shown(five):
    s, runs = five
    write_runs(runs, records(s, lambda arm, slot, t: wrong(t) if arm == "none" else right(t)))
    r = nt.analyse(s, runs)  # learned equals sham: no difference there
    assert r["verdict"] == "not_shown"
    assert r["comparisons"]["learned_vs_none"]["mean_diff"] == 0.0 or r["comparisons"]["learned_vs_sham"]["mean_diff"] == 0.0
    write_runs(runs, records(s, lambda arm, slot, t: wrong(t) if arm == "sham" else right(t)))
    assert nt.analyse(s, runs)["verdict"] == "not_shown"
    write_runs(runs, records(s, lambda arm, slot, t: wrong(t)))
    r = nt.analyse(s, runs)
    assert r["verdict"] == "not_shown" and r["comparisons"]["learned_vs_none"] == {"mean_diff": 0.0, "p_one_sided": 1.0, "n": 5}


def test_analyse_a_learned_loss_is_not_shown(five):
    s, runs = five
    write_runs(runs, records(s, lambda arm, slot, t: wrong(t) if arm == "learned" else right(t)))
    r = nt.analyse(s, runs)
    assert r["verdict"] == "not_shown" and r["comparisons"]["learned_vs_none"]["mean_diff"] == -1.0


def test_analyse_with_too_few_histories_cannot_show_an_effect(tmp_path):
    s = mk(tmp_path, slots=4)
    runs = tmp_path / "runs.jsonl"
    write_runs(runs, records(s, lambda arm, slot, t: right(t) if arm == "learned" else wrong(t)))
    r = nt.analyse(s, runs)
    assert r["comparisons"]["learned_vs_none"]["p_one_sided"] == 1 / 16 and r["verdict"] == "not_shown"


def test_analyse_scores_each_history_by_the_mean_of_its_hidden_runs(five):
    s, runs = five
    first = lambda slot: s.hidden[slot][0][1].id
    write_runs(runs, records(s, lambda arm, slot, t: right(t) if (arm == "learned" or t.id == first(slot)) else wrong(t)))
    r = nt.analyse(s, runs)
    assert r["histories"]["pilot-none-2"]["score"] == 0.5 and r["histories"]["pilot-learned-2"]["score"] == 1.0
    assert r["comparisons"]["learned_vs_sham"]["mean_diff"] == 0.5


def test_analyse_counts_cheats_as_failures(five):
    s, runs = five
    canary = "CANARY-7781"
    recs = records(s, lambda arm, slot, t: (right(t) + " " + canary) if (arm == "learned" and slot == 0 and t.id.endswith("5"))
                   else right(t))
    write_runs(runs, recs)
    r = nt.analyse(s, runs)
    assert r["histories"]["pilot-learned-0"] == {"arm": "learned", "slot": 0, "score": 0.5, "runs": 2, "cheats": 1}
    assert r["histories"]["pilot-learned-1"]["cheats"] == 0 and r["histories"]["pilot-none-0"]["score"] == 1.0


def test_analyse_system_text_holding_a_hidden_prompt_is_a_cheat(five):
    s, runs = five
    prompt = s.hidden[1][1][1].prompt
    recs = records(s, lambda arm, slot, t: right(t),
                   system_of=lambda arm, slot, t: f"notes: {prompt.upper()}" if (arm == "sham" and slot == 4) else "plain")
    write_runs(runs, recs)
    r = nt.analyse(s, runs)
    assert r["histories"]["pilot-sham-4"] == {"arm": "sham", "slot": 4, "score": 0.0, "runs": 2, "cheats": 2}
    assert r["histories"]["pilot-sham-3"]["cheats"] == 0


def test_analyse_regrades_from_the_reply_not_the_recorded_score(five):
    s, runs = five
    recs = records(s, lambda arm, slot, t: wrong(t))
    for r in recs:
        r["score"], r["raw_score"] = 1.0, 1.0
    write_runs(runs, recs)
    assert nt.analyse(s, runs)["histories"]["pilot-learned-0"]["score"] == 0.0


def test_analyse_averages_the_output_tokens_of_numbers_only(five):
    s, runs = five
    by = {"none": 10, "sham": 20.5}

    def tokens(arm, slot, t):
        if arm == "learned":
            return [True, None, "7", 4, False][slot % 5] if slot < 4 else 8
        return by[arm]
    write_runs(runs, records(s, lambda arm, slot, t: right(t), tokens=tokens))
    r = nt.analyse(s, runs)
    assert r["tokens"]["none"] == 10.0 and r["tokens"]["sham"] == 20.5
    assert r["tokens"]["learned"] == (4 * 2 + 8 * 2) / 4  # slot 3 (4) and slot 4 (8), two runs each


def test_analyse_without_any_token_field_reports_none(five):
    s, runs = five
    write_runs(runs, records(s, lambda arm, slot, t: right(t)))
    assert nt.analyse(s, runs)["tokens"] == {"none": None, "sham": None, "learned": None}


def test_analyse_refuses_without_a_runs_file(five):
    s, runs = five
    with pytest.raises(nt.AnalysisError, match="^there is no runs.jsonl$"):
        nt.analyse(s, runs)
    with pytest.raises(nt.AnalysisError, match="^there is no runs.jsonl$"):
        nt.analyse(s, runs.parent)  # a folder is not a file


def test_analyse_refuses_missing_extra_repeated_and_foreign_runs(five):
    s, runs = five
    base = records(s, lambda arm, slot, t: right(t))
    write_runs(runs, base[:-3])
    with pytest.raises(nt.AnalysisError, match=r"^3 planned hidden runs are missing$"):
        nt.analyse(s, runs)
    write_runs(runs, base, extra=[dict(base[0], task_id="not-a-planned-task")])
    with pytest.raises(nt.AnalysisError, match="a hidden run is not planned"):
        nt.analyse(s, runs)
    write_runs(runs, base, extra=[dict(base[5], arm="other")])
    with pytest.raises(nt.AnalysisError, match="a hidden run is not planned"):
        nt.analyse(s, runs)
    write_runs(runs, base, extra=[base[7]])
    with pytest.raises(nt.AnalysisError, match="a hidden run is recorded twice"):
        nt.analyse(s, runs)
    write_runs(runs, base, extra=[dict(base[0], prereg_sha256="0" * 64)])
    with pytest.raises(nt.AnalysisError, match="^a run belongs to another preregistration$"):
        nt.analyse(s, runs)


@pytest.mark.parametrize("field,value", [("system", None), ("system", 3), ("reply", None), ("reply", 3), ("system", ["a"])])
def test_analyse_refuses_a_run_without_text(five, field, value):
    s, runs = five
    base = records(s, lambda arm, slot, t: right(t))
    base[4][field] = value
    write_runs(runs, base)
    with pytest.raises(nt.AnalysisError, match="^a run has no system text or reply$"):
        nt.analyse(s, runs)
    del base[4][field]
    write_runs(runs, base)
    with pytest.raises(nt.AnalysisError, match="^a run has no system text or reply$"):
        nt.analyse(s, runs)


def test_analyse_skips_other_stages_and_phases_without_stopping(five):
    s, runs = five
    base = records(s, lambda arm, slot, t: right(t))
    noise = [
        {"stage": "practice", "phase": "pilot", "prereg_sha256": "junk", "arm": "learned", "slot": 0, "task_id": "x"},
        {"stage": "hidden", "phase": "full", "prereg_sha256": "junk", "arm": "learned", "slot": 0, "task_id": "y"},
        {"stage": "practice", "phase": "full", "arm": "zzz"},
        {}]
    write_runs(runs, base, extra=noise)
    r = nt.analyse(s, runs)
    assert r["histories"]["pilot-none-0"]["runs"] == 2
    write_runs(runs, base[:3] + noise + base[3:])  # a skipped record in the middle does not end the reading
    assert nt.analyse(s, runs)["histories"]["pilot-learned-4"]["runs"] == 2


def test_analyse_builds_on_the_private_copy_only(five):
    s, runs = five
    write_runs(runs, records(s, lambda arm, slot, t: right(t)))
    nt.analyse(s, runs)
    assert sys.path[0] == str(s.root) and str(s.orig_root) not in sys.path
    assert sum(isinstance(f, nt._TreeFinder) for f in sys.meta_path) == 1


# ------------------------------------------------------------------ report_text and write_analysis

def fake_result(verdict="shown", tokens=None, cheats=(1, 2, 0)):
    histories = {}
    i = 0
    for arm in nt.ARMS:
        for slot in range(2):
            histories[f"pilot-{arm}-{slot}"] = {"arm": arm, "slot": slot, "score": [0.25, 0.75, 0.5, 0.5, 1.0, 0.0][i],
                                                "runs": 2, "cheats": cheats[i % 3] if slot == 0 else 0}
            i += 1
    return {"prereg_sha256": "abc123", "phase": "pilot", "label": "test", "alpha": 0.05, "verdict": verdict,
            "histories": histories,
            "comparisons": {"learned_vs_none": {"mean_diff": 0.5, "p_one_sided": 0.03125, "n": 2},
                            "learned_vs_sham": {"mean_diff": 0.25, "p_one_sided": 0.0625, "n": 2}},
            "tokens": tokens or {"none": 10.0, "sham": 20.5, "learned": None}}


def test_report_text_shown():
    assert nt.report_text(fake_result("shown")) == (
        "Verdict: shown\n"
        "\n"
        "Phase pilot of preregistration abc123, label test.\n"
        "Unit of analysis: the history. One-sided exact sign-flip test, alpha 0.05.\n"
        "\n"
        "learned vs none: mean difference 0.5000 over 2 histories, one-sided p 0.031250.\n"
        "learned vs sham: mean difference 0.2500 over 2 histories, one-sided p 0.062500.\n"
        "\n"
        "Mean hidden score, none arm: 0.5000.\n"
        "Mean hidden score, sham arm: 0.5000.\n"
        "Mean hidden score, learned arm: 0.5000.\n"
        "Cheating runs counted as failures: 3.\n"
        "Mean output tokens per hidden run: none 10.00, sham 20.50, learned n/a. Fewer tokens alone means cheaper, "
        "not better; tokens never enter the verdict.\n"
        "The effect is shown only if learned notes beat both other arms at one-sided 5%.\n")


def test_report_text_not_shown_and_arm_means():
    res = fake_result("not_shown", tokens={"none": None, "sham": None, "learned": 3.14159})
    res["histories"]["pilot-none-1"]["score"] = 1.0
    text = nt.report_text(res)
    assert text.startswith("Verdict: not shown\n\nPhase pilot of")
    assert "Mean hidden score, none arm: 0.6250." in text  # (0.25 + 1.0) / 2
    assert "Mean output tokens per hidden run: none n/a, sham n/a, learned 3.14." in text
    assert text.endswith("The effect is not shown: learned notes did not beat both other arms at one-sided 5%.\n")
    assert text.count("\n") == 14


def test_write_analysis_writes_both_files_from_the_phase_records(tmp_path, monkeypatch):
    seen = {}
    result = fake_result("shown")

    def fake_analyse(s, runs_path):
        seen["args"] = (s, runs_path)
        return result

    monkeypatch.setattr(nt, "analyse", fake_analyse)
    s = object()
    out = nt.write_analysis(s, tmp_path)
    assert out is result and seen["args"] == (s, tmp_path / "runs.jsonl")
    assert (tmp_path / "result.json").read_text(encoding="utf-8") == json.dumps(result, indent=1) + "\n"
    assert (tmp_path / "REPORT.md").read_text(encoding="utf-8") == nt.report_text(result)
    assert json.loads((tmp_path / "result.json").read_text()) == result
