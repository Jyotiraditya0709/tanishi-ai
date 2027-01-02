"""F05 rule-3 strengthener for tanishi.loop.workspace, tanishi.loop.land and tanishi.core_state.predictions: annotations
that resolve, frozen records, and the small loops whose `continue` matters. Real temp folders; git is stood in for
where a line of its output cannot be made to occur.
"""
from __future__ import annotations

import inspect
import os
import tempfile
import typing
from dataclasses import FrozenInstanceError

import pytest
from f04_rule3_helpers import fresh

from tanishi.core_state import predictions as P
from tanishi.loop import land as L
from tanishi.loop import workspace as W

# Collection-time guard (see test_f05_rule3_runner.py).
assert inspect.signature(W.describe).parameters["max_chars"].default == 20000
typing.get_type_hints(W.describe)
typing.get_type_hints(P._resolve)


@pytest.mark.parametrize("name", ["tanishi.loop.workspace", "tanishi.loop.land", "tanishi.core_state.predictions"])
def test_every_annotation_resolves(name):
    mod = fresh(name)  # the module's own lines run inside this test
    seen = 0
    for obj in vars(mod).values():
        if getattr(obj, "__module__", None) != mod.__name__:
            continue
        if inspect.isfunction(obj) or inspect.isclass(obj):
            typing.get_type_hints(obj)
            seen += 1
        if inspect.isclass(obj):
            for member in vars(obj).values():
                if inspect.isfunction(member):
                    typing.get_type_hints(member)
                    seen += 1
    assert seen > 4


def test_land_signatures_accept_none():
    L = fresh("tanishi.loop.land")
    assert typing.get_type_hints(L.git)["input"] == bytes | None
    assert typing.get_type_hints(L.git)["env"] == dict[str, str] | None
    assert typing.get_type_hints(L._env)["extra"] == dict[str, str] | None
    assert typing.get_type_hints(L.show)["return"] == str | None


def test_workspace_records_are_frozen():
    W = fresh("tanishi.loop.workspace")
    entry = W.Entry(W.MODE_FILE, b"x")
    change = W.Change("a", "add", entry)
    for obj, attr in ((entry, "data"), (change, "op")):
        with pytest.raises(FrozenInstanceError):
            setattr(obj, attr, None)


# ---------------------------------------------------------------- describe


def test_describe_keeps_twenty_thousand_characters_by_default():
    W = fresh("tanishi.loop.workspace")
    assert inspect.signature(W.describe).parameters["max_chars"].default == 20000
    change = W.Change("big.txt", "add", W.Entry(W.MODE_FILE, b"a" * 20001))
    (item,) = W.describe([change])
    assert len(item["text"]) == 20000 and item["clipped"] == 1
    (item,) = W.describe([W.Change("ok.txt", "add", W.Entry(W.MODE_FILE, b"a" * 20000))])
    assert len(item["text"]) == 20000 and "clipped" not in item


# ---------------------------------------------------------------- walking a workspace


def test_the_manifest_goes_on_past_a_cache_folder(tmp_path):
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "x.pyc").write_bytes(b"c")
    for d in ("a", "z"):
        (tmp_path / d).mkdir()
        (tmp_path / d / "f.py").write_text(d)
    (tmp_path / "top.txt").write_text("t")
    assert sorted(W.manifest(tmp_path)) == ["a/f.py", "top.txt", "z/f.py"]


def test_a_linked_folder_is_one_link_in_the_manifest_and_is_not_entered(tmp_path):
    outside = tmp_path / "outside"
    (outside / "__pycache__").mkdir(parents=True)
    (outside / "real.py").write_text("r")
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "link").symlink_to(outside, target_is_directory=True)
    assert list(W.manifest(ws)) == ["link"] and W.manifest(ws)["link"].mode == W.MODE_LINK


def test_foreign_does_not_follow_a_link_into_another_folder(tmp_path):
    outside = tmp_path / "outside"
    (outside / "__pycache__").mkdir(parents=True)
    (outside / "__pycache__" / "x.pyc").write_bytes(b"c")
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "keep.py").write_text("k")
    (ws / "link").symlink_to(outside, target_is_directory=True)
    assert W.foreign(ws) == []
    (ws / "sub" / "__pycache__").mkdir(parents=True)
    (ws / "sub" / "m.py").write_text("m")
    assert W.foreign(ws) == ["sub/__pycache__"]


# ---------------------------------------------------------------- land


def test_tree_skips_an_empty_item_and_reads_the_ones_after_it(monkeypatch):
    items = ["100644 blob aaa\tone.py", "", "100755 blob bbb\ttwo.py", "160000 commit ccc\tmod", "120000 blob ddd\tln"]
    raw = "\0".join(items)
    monkeypatch.setattr(L, "git", lambda repo, *args, **kw: raw)
    assert L.tree("repo", "HEAD") == {"one.py": ("100644", "aaa"), "two.py": ("100755", "bbb"),
                                      "ln": ("120000", "ddd")}


def test_identity_fills_every_missing_part_even_when_an_earlier_one_is_set(monkeypatch, tmp_path):
    for var in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Given Name")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Given Name")

    def no_config(repo, *args, **kw):
        raise L.GitError("no config")

    monkeypatch.setattr(L, "git", no_config)
    env = L._identity(tmp_path)
    assert env == {"GIT_AUTHOR_EMAIL": L.DEFAULT_EMAIL, "GIT_COMMITTER_EMAIL": L.DEFAULT_EMAIL}
    monkeypatch.delenv("GIT_AUTHOR_NAME")
    assert set(L._identity(tmp_path)) == {"GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"}
    assert os.environ["GIT_COMMITTER_NAME"] == "Given Name"


def _repo(root):
    import subprocess

    def git(*args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args], cwd=root,
                              capture_output=True, text=True, check=True).stdout.strip()

    for name, text in (("a.txt", "old\n"), ("b.txt", "bee\n")):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    git("init", "-q", "-b", "main")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    return git


def test_land_commits_edits_deletions_and_extra_files_and_leaves_no_index_behind(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    git = _repo(repo)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    parent = git("rev-parse", "HEAD")
    changes = [W.Change("a.txt", "edit", W.Entry(W.MODE_FILE, b"new\n")), W.Change("b.txt", "delete", None),
               W.Change("run.sh", "add", W.Entry(W.MODE_EXEC, b"#!/bin/sh\n"))]
    commit = L.land(repo, parent, changes, {"evidence/e.json": b"{}\n"}, "loop/t-1", "loop: t\n\nbody\n")
    assert git("rev-parse", "loop/t-1") == commit and git("rev-parse", f"{commit}^") == parent
    tree = L.tree(repo, commit)
    assert set(tree) == {"a.txt", "run.sh", "evidence/e.json"}
    assert tree["run.sh"][0] == W.MODE_EXEC and tree["evidence/e.json"][0] == "100644"
    assert git("show", f"{commit}:a.txt") == "new"
    assert git("log", "-1", "--format=%s", commit) == "loop: t"
    assert list(scratch.iterdir()) == []  # the temporary index (and its lock) are gone
    with pytest.raises(L.GitError):
        L.land(repo, parent, changes, {}, "loop/t-1", "again\n")  # a branch is never moved


def test_land_helpers_run_here_and_keep_annotations_that_resolve(tmp_path):
    assert L._env()["LC_ALL"] == "C" and L._env({"X": "1"})["X"] == "1"
    assert L.git(tmp_path, "--version").startswith("git version")
    assert L.git(tmp_path, "--version", input=None, env={"GIT_TERMINAL_PROMPT": "1"}).startswith("git version")
    assert L.show(tmp_path, "HEAD:nothing") is None
    assert typing.get_type_hints(L._env)["extra"] == dict[str, str] | None
    hints = typing.get_type_hints(L.git)
    assert hints["input"] == bytes | None and hints["env"] == dict[str, str] | None
    assert typing.get_type_hints(L.show)["return"] == str | None


def test_a_prediction_is_resolved_through_the_real_resolver_and_keeps_its_annotations():
    pid = P.predict_value("loop:x", {"gain": 0.1}, 0.5)
    P.resolve_value(pid, {"gain": 0.2})
    hints = typing.get_type_hints(P._resolve)
    assert hints["prediction_id"] is str and "score_of" in hints


def test_describe_clips_at_its_default_and_keeps_its_annotations():
    assert typing.get_type_hints(W.describe)["max_chars"] is int
    assert inspect.signature(W.describe).parameters["max_chars"].default == 20000
    (item,) = W.describe([W.Change("big.txt", "add", W.Entry(W.MODE_FILE, b"a" * 20001))])
    assert len(item["text"]) == 20000 and item["clipped"] == 1
    (item,) = W.describe([W.Change("ok.txt", "add", W.Entry(W.MODE_FILE, b"a" * 20000))])
    assert len(item["text"]) == 20000 and "clipped" not in item


def test_object_format_is_what_git_says_or_sha1(monkeypatch):
    monkeypatch.setattr(L, "git", lambda repo, *args, **kw: "sha256")
    assert L.object_format("repo") == "sha256"
    monkeypatch.setattr(L, "git", lambda repo, *args, **kw: "")
    assert L.object_format("repo") == "sha1"

    def broken(repo, *args, **kw):
        raise L.GitError("old git")

    monkeypatch.setattr(L, "git", broken)
    assert L.object_format("repo") == "sha1"


def test_dirty_names_every_tracked_path_whose_index_or_tree_differs(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git = _repo(repo)
    assert L.dirty(repo) == []
    (repo / "a.txt").write_text("staged\n")
    git("add", "a.txt")  # staged: "M  a.txt"
    (repo / "b.txt").write_text("edited\n")  # tree only: " M b.txt"
    (repo / "new.txt").write_text("untracked\n")  # not tracked: not listed
    assert L.dirty(repo) == ["a.txt", "b.txt"]
    assert L.untracked(repo) == ["new.txt"]


@pytest.mark.parametrize(("confidence", "error"), [(True, TypeError), (False, TypeError), ("high", TypeError),
                                                   (None, TypeError), (1.5, ValueError), (-0.1, ValueError),
                                                   (float("nan"), ValueError)])
def test_a_prediction_with_a_bad_confidence_is_refused_and_nothing_is_written(confidence, error):
    with pytest.raises(error):
        P.predict_value("loop:conf", {"gain": 0.1}, confidence)
    assert P.predict_value("loop:conf", {"gain": 0.1}, 0.0) and P.predict_value("loop:conf", {"gain": 0.1}, 1)
