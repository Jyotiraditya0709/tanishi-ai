"""F04 rule-3 strengthener: one tiny test per private helper of tanishi.arena.judge.

Each test calls the helper directly (no database, no model, no child process), then checks the annotations that the
helper's signature line carries, so it finishes in milliseconds even on a loaded machine.
"""
from __future__ import annotations

import collections.abc
import json
import os
import typing

import pytest

from tanishi.arena import judge
from tanishi.arena import runner as arena_runner


def _hints(fn):
    return typing.get_type_hints(fn, localns=dict(vars(arena_runner)))


def test_config_reads_a_file_and_says_why_it_cannot(tmp_path):
    path = tmp_path / "c.json"
    path.write_text(json.dumps({"name": "n", "model": "gemma3:4b", "system": "s"}))
    sha, cfg, problem = judge._config(path, "baseline")
    assert len(sha) == 64 and cfg.model == "gemma3:4b" and problem is None
    assert judge._config(tmp_path / "missing.json", "candidate") == (
        None, None, "candidate config cannot be read (FileNotFoundError)")
    path.write_text("[1]")
    assert judge._config(str(path), "baseline")[2].startswith("baseline config is not a candidate config")
    hints = _hints(judge._config)
    assert hints["path"] == str | os.PathLike and hints["role"] is str


def test_seeds_accepts_a_list_or_text_and_refuses_the_rest():
    assert judge._seeds(None) == (list(judge.DEFAULT_SEEDS), None)
    assert judge._seeds("1,2,3,4,5") == ([1, 2, 3, 4, 5], None)
    assert judge._seeds([1, 2, 3, 4, 5]) == ([1, 2, 3, 4, 5], None)
    assert judge._seeds([1, 2, 3, 4, True])[1] == "every seed must be a plain int"
    assert judge._seeds([1, 2, 3, 4, "x"])[1] == "every seed must be a plain int"
    assert judge._seeds([1, 2, 3, 4, -1])[1].startswith("every seed must be a whole number from 0 to")
    assert "repeated" in judge._seeds([1, 2, 3, 4, 4])[1] and "at least" in judge._seeds([1, 2])[1]
    assert judge._seeds(5)[1].startswith("seeds must be a list of int seeds")
    assert _hints(judge._seeds)["seeds"] == collections.abc.Sequence[int] | str | None


def test_tasks_and_load_tasks_refuse_a_missing_or_empty_folder(tmp_path):
    assert judge._tasks(tmp_path / "nope") == ([], "the tasks folder does not exist, so there are no held-out tasks")
    assert judge._load_tasks(tmp_path) == ([], "the tasks folder holds no task files (*.yaml), so there are no held-out tasks")
    (tmp_path / "f.txt").write_text("x")
    assert judge._load_tasks(tmp_path / "f.txt")[1] == "--tasks must be a folder of held-out task files"
    assert _hints(judge._tasks)["tasks_dir"] == str | os.PathLike
    assert _hints(judge._load_tasks)["tasks_dir"] == str | os.PathLike


def test_counted_before_starts_at_zero_and_keeps_its_annotations():
    assert judge._counted_before(0, "need-x", None) == {"candidate": 0, "need": 0}
    assert _hints(judge._counted_before)["candidate_sha"] == str | None


@pytest.mark.parametrize("fn", ["judge", "main", "ollama_executor_for", "_config", "_seeds", "_tasks", "_load_tasks",
                                "_counted_before", "_caps", "_cap", "_stored_payload", "_decide", "_inside"])
def test_every_judge_function_has_annotations_that_resolve(fn):
    assert _hints(getattr(judge, fn))
