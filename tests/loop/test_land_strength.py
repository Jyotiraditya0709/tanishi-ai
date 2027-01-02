"""F05 strengthener: focused tests of tanishi.loop.land (git plumbing), from its docstrings (flip rule 3, F09).

Each test pins one documented behaviour: the environment git runs with, the error a failed command raises, HEAD,
the object format, the tree listing, dirty and untracked paths, `show`, the commit identity and landing a candidate
on a new branch without leaving an index file behind. Throwaway repos under tmp_path only.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

import pytest

from tanishi.loop import land as L
from tanishi.loop.workspace import MODE_EXEC, MODE_FILE, MODE_LINK, Change, Entry


def sh(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args], cwd=repo,
                          capture_output=True, text=True, check=True).stdout.strip()


def make(tmp_path: Path, files: dict[str, str], *, fmt: str = "sha1", name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    for rel, text in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    sh(repo, "init", "-q", "-b", "main", f"--object-format={fmt}")
    sh(repo, "add", "-A")
    sh(repo, "commit", "-q", "-m", "base")
    return repo


@pytest.fixture
def repo(tmp_path):
    return make(tmp_path, {"a.txt": "a\n", "dir/b.txt": "b\n"})


# ---------------------------------------------------------------- _env and git


def test_env_drops_every_variable_that_relocates_git_and_keeps_the_rest(monkeypatch):
    for k in L._LOCATING:
        monkeypatch.setenv(k, "/elsewhere")
    monkeypatch.setenv("TANISHI_LAND_PROBE", "kept")
    env = L._env()
    assert not set(env) & L._LOCATING
    assert env["TANISHI_LAND_PROBE"] == "kept"
    assert env["LC_ALL"] == "C" and env["GIT_TERMINAL_PROMPT"] == "0"
    assert L._env({"GIT_INDEX_FILE": "/x", "LC_ALL": "fr"}) | {} == {**env, "GIT_INDEX_FILE": "/x", "LC_ALL": "fr"}
    assert L._env({}) == env


def test_git_ignores_a_git_dir_in_the_environment(repo, tmp_path, monkeypatch):
    other = make(tmp_path, {"z.txt": "z\n"}, name="other")
    mine, theirs = sh(repo, "rev-parse", "HEAD"), sh(other, "rev-parse", "HEAD")
    assert mine != theirs
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    assert L.head(repo) == mine


def test_git_returns_stripped_stdout_and_feeds_input(repo):
    oid = L.git(repo, "hash-object", "--stdin", input=b"hello\n")
    assert oid == "ce013625030ba8dba906f756967f9e9ca394464a"


def test_a_failed_git_command_raises_with_its_name_code_and_clipped_stderr(repo):
    with pytest.raises(L.GitError) as info:
        L.git(repo, "show", "HEAD:" + "n" * 900)
    msg = str(info.value)
    prefix = "git show failed (128): "
    assert msg.startswith(prefix)
    assert len(msg) == len(prefix) + 500


# ---------------------------------------------------------------- reading the repo


def test_head_and_object_format(repo, tmp_path):
    assert L.head(repo) == sh(repo, "rev-parse", "HEAD")
    assert L.object_format(repo) == "sha1"
    r256 = make(tmp_path, {"x": "x\n"}, fmt="sha256", name="r256")
    assert L.object_format(r256) == "sha256" and len(L.head(r256)) == 64
    (tmp_path / "plain").mkdir()
    assert L.object_format(tmp_path / "plain") == "sha1"
    with pytest.raises(L.GitError):
        L.head(tmp_path / "plain")


def test_tree_lists_every_blob_and_link_with_mode_and_id_but_no_submodule(tmp_path):
    repo = make(tmp_path, {"a.txt": "a\n", "d/e/f.txt": "f\n", "tab\there.txt": "t\n", "run.sh": "#!/bin/sh\n"})
    os.chmod(repo / "run.sh", 0o755)
    os.symlink("a.txt", repo / "link")
    sh(repo, "add", "-A")
    sub = sh(repo, "rev-parse", "HEAD")
    sh(repo, "update-index", "--add", "--cacheinfo", f"160000,{sub},vendored")
    sh(repo, "commit", "-q", "-m", "more")
    t = L.tree(repo, "HEAD")
    assert sorted(t) == ["a.txt", "d/e/f.txt", "link", "run.sh", "tab\there.txt"]
    assert t["a.txt"] == (MODE_FILE, sh(repo, "rev-parse", "HEAD:a.txt"))
    assert t["run.sh"][0] == MODE_EXEC and t["link"][0] == MODE_LINK


def test_dirty_names_tracked_changes_only(repo):
    assert L.dirty(repo) == []
    (repo / "a.txt").write_text("changed\n")
    sh(repo, "add", "a.txt")  # staged, so the first status line starts with "M " (see the run note on dirty())
    (repo / "dir/b.txt").unlink()
    (repo / "new.txt").write_text("untracked\n")
    assert sorted(L.dirty(repo)) == ["a.txt", "dir/b.txt"]


def test_untracked_lists_files_git_does_not_ignore(repo):
    assert L.untracked(repo) == []
    (repo / ".gitignore").write_text("*.log\n")
    (repo / "x.log").write_text("ignored\n")
    (repo / "sub").mkdir()
    (repo / "sub/new.py").write_text("n\n")
    assert sorted(L.untracked(repo)) == [".gitignore", "sub/new.py"]


def test_show_returns_text_or_none(repo):
    assert L.show(repo, "HEAD:a.txt") == "a"
    assert L.show(repo, "HEAD:missing.txt") is None


# ---------------------------------------------------------------- identity


def test_identity_takes_the_environment_then_the_repo_config_then_the_default(repo, monkeypatch):
    for role in ("AUTHOR", "COMMITTER"):
        for f in ("NAME", "EMAIL"):
            monkeypatch.delenv(f"GIT_{role}_{f}", raising=False)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    assert L._identity(repo) == {"GIT_AUTHOR_NAME": L.DEFAULT_NAME, "GIT_AUTHOR_EMAIL": L.DEFAULT_EMAIL,
                                 "GIT_COMMITTER_NAME": L.DEFAULT_NAME, "GIT_COMMITTER_EMAIL": L.DEFAULT_EMAIL}
    sh(repo, "config", "user.name", "Repo Person")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "env@example.org")
    assert L._identity(repo) == {"GIT_AUTHOR_NAME": "Repo Person", "GIT_COMMITTER_NAME": "Repo Person",
                                 "GIT_COMMITTER_EMAIL": L.DEFAULT_EMAIL}


# ---------------------------------------------------------------- land


def test_land_commits_changes_and_extra_files_on_a_new_branch_and_leaves_no_index(repo, tmp_path, monkeypatch):
    tmpd = tmp_path / "tmpd"
    tmpd.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmpd))
    head = L.head(repo)
    changes = [Change("a.txt", "edit", Entry(MODE_FILE, b"A\n")), Change("dir/b.txt", "delete", None),
               Change("bin/run", "add", Entry(MODE_EXEC, b"#!/bin/sh\n"))]
    commit = L.land(repo, head, changes, {"build/loop/e.json": b"{}\n"}, "loop/x", "subject\n\nbody\n")
    assert os.listdir(tmpd) == []
    assert sh(repo, "rev-parse", "loop/x") == commit and sh(repo, "rev-parse", f"{commit}^") == head
    t = L.tree(repo, commit)
    assert sorted(t) == ["a.txt", "bin/run", "build/loop/e.json"]
    assert t["bin/run"][0] == MODE_EXEC and t["build/loop/e.json"][0] == MODE_FILE
    assert sh(repo, "show", f"{commit}:a.txt") == "A"
    assert sh(repo, "log", "-1", "--format=%B", commit) == "subject\n\nbody"
    assert L.head(repo) == head and L.dirty(repo) == [] and (repo / "a.txt").read_text() == "a\n"


def test_land_works_in_a_sha256_repo(tmp_path):
    repo = make(tmp_path, {"a.txt": "a\n", "b.txt": "b\n"}, fmt="sha256")
    head = L.head(repo)
    commit = L.land(repo, head, [Change("b.txt", "delete", None)], {}, "loop/y", "m")
    assert sorted(L.tree(repo, commit)) == ["a.txt"]


def test_land_refuses_a_bad_branch_name_and_leaves_no_branch(repo):
    with pytest.raises(L.GitError, match="check-ref-format"):
        L.land(repo, L.head(repo), [], {}, "loop/bad..name", "m")
    assert sh(repo, "branch", "--list", "loop/*") == ""
