"""F05 strengthener: focused tests of tanishi.loop.runner's small helpers and argument checks (flip rule 3, F09).

Pure and fast: text clipping, the number test, the private bytecode cache, seed and task list checks, and the
constructor's refusals. No run happens here except where a test says so.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tanishi.loop import runner as R


def test_clip_keeps_text_up_to_max_text_and_counts_the_rest():
    assert R.MAX_TEXT == 2000
    exact = "a" * R.MAX_TEXT
    assert R._clip(exact) == exact
    longer = "b" * (R.MAX_TEXT + 7)
    assert R._clip(longer) == "b" * R.MAX_TEXT + "... [7 more chars]"
    assert R._clip(12) == "12" and R._clip(None) == "None"


def test_why_names_the_exception_type_and_message():
    assert R._why(ValueError("bad seed")) == "ValueError: bad seed"
    assert R._why(KeyError("k")).startswith("KeyError: ")
    long = R._why(RuntimeError("x" * 5000))  # "RuntimeError: " is 14 chars, so 5014 in all
    assert long == ("RuntimeError: " + "x" * 5000)[:R.MAX_TEXT] + "... [3014 more chars]"


@pytest.mark.parametrize("x, ok", [(1, True), (0.5, True), (float("nan"), True), (True, False), (False, False),
                                   ("1", False), (None, False), (1j, False)])
def test_is_number_means_a_real_number_that_is_not_a_bool(x, ok):
    assert R._is_number(x) is ok


def test_private_bytecode_points_both_caches_at_a_new_dir_and_restores_an_unset_prefix(monkeypatch):
    monkeypatch.delenv("PYTHONPYCACHEPREFIX", raising=False)
    monkeypatch.setattr(sys, "pycache_prefix", None)
    with R._private_bytecode():
        prefix = os.environ["PYTHONPYCACHEPREFIX"]
        assert sys.pycache_prefix == prefix and Path(prefix).is_dir()
        assert Path(prefix).name.startswith("tanishi-loop-pyc-") and not os.listdir(prefix)
        Path(prefix, "planted.pyc").write_text("x")
    assert "PYTHONPYCACHEPREFIX" not in os.environ and sys.pycache_prefix is None
    assert not Path(prefix).exists()


def test_private_bytecode_restores_a_set_prefix_even_after_an_error(monkeypatch, tmp_path):
    monkeypatch.setenv("PYTHONPYCACHEPREFIX", str(tmp_path / "theirs"))
    monkeypatch.setattr(sys, "pycache_prefix", str(tmp_path / "sys-theirs"))
    with pytest.raises(RuntimeError), R._private_bytecode():
        first = os.environ["PYTHONPYCACHEPREFIX"]
        with R._private_bytecode():
            assert os.environ["PYTHONPYCACHEPREFIX"] != first
        assert os.environ["PYTHONPYCACHEPREFIX"] == first and sys.pycache_prefix == first
        raise RuntimeError("boom")
    assert os.environ["PYTHONPYCACHEPREFIX"] == str(tmp_path / "theirs")
    assert sys.pycache_prefix == str(tmp_path / "sys-theirs")


def test_private_bytecode_reaches_a_child_interpreter(tmp_path):
    mod = tmp_path / "m_strength_probe.py"
    mod.write_text("X = 1\n")
    with R._private_bytecode():
        subprocess.run([sys.executable, "-c", "import m_strength_probe"], cwd=tmp_path, check=True,
                       env={**os.environ, "PYTHONDONTWRITEBYTECODE": ""})
        prefix = os.environ["PYTHONPYCACHEPREFIX"]
        written = [p for p in Path(prefix).rglob("*.pyc")]
        assert written, "the child wrote its bytecode under the private prefix"
    assert not (tmp_path / "__pycache__").exists()


def test_nothing_is_an_empty_context():
    with R._nothing() as v:
        assert v is None


# ---------------------------------------------------------------- seeds and tasks


def test_seed_list_takes_five_distinct_plain_ints():
    assert R.MIN_SEEDS == 5
    assert R._seed_list("seeds", (1, 2, 3, 4, 5)) == [1, 2, 3, 4, 5]
    assert R._seed_list("seeds", [9, 8, 7, 6, 5, 4]) == [9, 8, 7, 6, 5, 4]


@pytest.mark.parametrize("seeds, words", [
    ([1, 2, 3, 4], "needs at least 5 seeds, got 4"),
    ([], "needs at least 5 seeds, got 0"),
    ([1, 2, 3, 4, 4, 5], "must not repeat"),
    ([1, 2, 3, 4, 5.0], "must hold plain ints"),
    ([1, 2, 3, 4, False], "must hold plain ints"),
    ("12345", "must be a list of ints"),
    (b"12345", "must be a list of ints"),
    ({1, 2, 3, 4, 5}, "must be a list of ints"),
    (None, "must be a list of ints"),
])
def test_seed_list_refusals_name_the_argument(seeds, words):
    with pytest.raises(ValueError) as info:
        R._seed_list("confirm_seeds", seeds)
    assert str(info.value).startswith("confirm_seeds ") and words in str(info.value)


def test_task_list_takes_distinct_non_blank_ids_and_empty_only_when_allowed():
    assert R._task_list("practice_tasks", ("a", "b")) == ["a", "b"]
    assert R._task_list("frontier_tasks", [], allow_empty=True) == []
    with pytest.raises(ValueError, match="frontier_tasks is empty"):
        R._task_list("frontier_tasks", [])


@pytest.mark.parametrize("tasks, words", [
    (["a", "a"], "must not repeat"),
    (["a", " "], "must hold non-empty str task ids"),
    (["a", 3], "must hold non-empty str task ids"),
    ("ab", "must be a list of task ids"),
    (b"ab", "must be a list of task ids"),
    ({"a"}, "must be a list of task ids"),
])
def test_task_list_refusals_name_the_argument(tasks, words):
    with pytest.raises(ValueError) as info:
        R._task_list("practice_tasks", tasks, allow_empty=True)
    assert str(info.value).startswith("practice_tasks ") and words in str(info.value)


# ---------------------------------------------------------------- the constructor


def _git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "f.txt").write_text("f\n")
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "base"]):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args], cwd=repo, check=True,
                       capture_output=True)
    return repo


def _kw(repo, **over):
    kw = {"repo": repo, "analyst": lambda f: {}, "proposer": lambda w, h: {}, "unit_tests": lambda w: True,
          "regression": lambda w: True, "scorer": lambda *a: 0.0, "sealed": lambda *a: 0.0,
          "practice_tasks": ["p"], "frontier_tasks": ["f"], "seeds": [1, 2, 3, 4, 5],
          "confirm_seeds": [6, 7, 8, 9, 10]}
    kw.update(over)
    return kw


def test_constructor_keeps_its_arguments_and_defaults_to_the_sandbox_workspace(tmp_path):
    repo = _git_repo(tmp_path)
    r = R.LoopRunner(**_kw(str(repo)))
    assert r.repo == repo.resolve() and r.workspace_factory is R.wsp.sandbox_workspace
    assert r.practice_tasks == ["p"] and r.frontier_tasks == ["f"]
    assert r.seeds == [1, 2, 3, 4, 5] and r.confirm_seeds == [6, 7, 8, 9, 10]
    def factory(repo):
        return None

    assert R.LoopRunner(**_kw(repo, workspace_factory=factory)).workspace_factory is factory


@pytest.mark.parametrize("name", ["analyst", "proposer", "unit_tests", "regression", "scorer", "sealed"])
def test_every_collaborator_must_be_callable(tmp_path, name):
    with pytest.raises(TypeError, match=f"^{name} must be callable$"):
        R.LoopRunner(**_kw(_git_repo(tmp_path), **{name: "not callable"}))


def test_workspace_factory_must_be_callable_or_none(tmp_path):
    with pytest.raises(TypeError, match="workspace_factory"):
        R.LoopRunner(**_kw(_git_repo(tmp_path), workspace_factory=3))


def test_overlapping_seed_sets_are_refused(tmp_path):
    with pytest.raises(ValueError, match="disjoint"):
        R.LoopRunner(**_kw(_git_repo(tmp_path), confirm_seeds=[5, 6, 7, 8, 9]))


def test_a_repo_without_a_commit_is_refused(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=empty, check=True)
    with pytest.raises(ValueError, match="not a git repository with a commit"):
        R.LoopRunner(**_kw(empty))
    with pytest.raises(ValueError, match="not a git repository with a commit"):
        R.LoopRunner(**_kw(tmp_path / "missing"))
