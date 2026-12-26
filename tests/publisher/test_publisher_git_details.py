"""F06 git plumbing details (tanishi.publisher._git): refs, ancestry, changed paths, hidden files, trees and blobs.

Small throwaway git repos under tmp_path, git with no global or system config. No network.
"""
from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from tanishi.publisher import _git
from tanishi.publisher._git import (
    Entry,
    GitError,
    ObjectStore,
    commit_exists,
    commits_between,
    git,
    hidden_tracked_files,
    is_ancestor,
    ls_tree,
    merge_base,
    paths_changed_by,
    resolve_base,
    resolve_commit,
    toplevel,
)


@pytest.fixture(autouse=True)
def _git_env(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "test@example.invalid")


def g(repo: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)
    assert p.returncode == 0, f"git {' '.join(args)}: {p.stderr}"
    return p.stdout.strip()


def commit_file(repo: Path, rel: str, text: str, msg: str = "c") -> str:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(text)
    g(repo, "add", "-A")
    g(repo, "commit", "-q", "-m", msg)
    return g(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path) -> Path:
    r = tmp_path / "r"
    r.mkdir()
    g(r, "init", "-q", "-b", "main")
    commit_file(r, "a.txt", "a\n", "one")
    return r


def test_git_returns_bytes_and_raises_with_stderr(repo):
    out = git(repo, "rev-parse", "--show-toplevel")
    assert isinstance(out.stdout, bytes) and out.returncode == 0
    with pytest.raises(GitError, match=r"^git cat-file -t nope failed: fatal: "):
        git(repo, "cat-file", "-t", "nope")
    assert git(repo, "cat-file", "-t", "nope", check=False).returncode != 0


def test_git_error_without_stderr_names_the_exit_code(repo):
    with pytest.raises(GitError, match=r"^git diff --quiet --no-index x y failed: exit 1$"):
        (repo / "x").write_text("1")
        (repo / "y").write_text("2")
        git(repo, "diff", "--quiet", "--no-index", "x", "y")


def test_git_env_is_fixed_for_plumbing(monkeypatch):
    monkeypatch.delenv("LC_ALL", raising=False)
    env = _git._env()
    assert env["GIT_PAGER"] == "cat" and env["GIT_TERMINAL_PROMPT"] == "0" and env["LC_ALL"] == "C"
    monkeypatch.setenv("LC_ALL", "C.UTF-8")
    assert _git._env()["LC_ALL"] == "C.UTF-8"


def test_git_passes_input(repo):
    data = b"hello\n"
    out = git(repo, "hash-object", "--stdin", input=data).stdout.decode().strip()
    want = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
    assert out == want


def test_toplevel_from_a_subfolder(repo):
    (repo / "sub").mkdir()
    assert toplevel(repo / "sub") == Path(g(repo, "rev-parse", "--show-toplevel"))


def test_resolve_commit(repo):
    head = g(repo, "rev-parse", "HEAD")
    assert resolve_commit(repo, "HEAD") == head
    assert resolve_commit(repo, "main") == head
    assert resolve_commit(repo, head[:10]) == head
    tree = g(repo, "rev-parse", "HEAD^{tree}")
    with pytest.raises(GitError, match="does not name a commit here"):
        resolve_commit(repo, tree)
    with pytest.raises(GitError, match="does not name a commit here"):
        resolve_commit(repo, "no-such-ref")
    for bad in ("", "-x", "a\nb", "a\0b", None, 5):
        with pytest.raises(GitError, match="not a usable ref"):
            resolve_commit(repo, bad)


def test_resolve_commit_refuses_a_tree_or_blob(repo):
    blob = g(repo, "rev-parse", "HEAD:a.txt")
    with pytest.raises(GitError, match="does not name a commit"):
        resolve_commit(repo, blob)


def test_resolve_base_full_ids_full_refs_and_short_names(repo):
    head = g(repo, "rev-parse", "HEAD")
    assert resolve_base(repo, head) == (head, head)
    assert resolve_base(repo, "refs/heads/main") == ("refs/heads/main", head)
    assert resolve_base(repo, "main") == ("refs/heads/main", head)
    with pytest.raises(GitError, match="there is no ref refs/heads/nope here"):
        resolve_base(repo, "refs/heads/nope")
    with pytest.raises(GitError, match="'nope' does not name a commit here"):
        resolve_base(repo, "nope")
    for bad in ("", "-main", "a\nb", "a\0b", None):
        with pytest.raises(GitError, match="not a usable ref"):
            resolve_base(repo, bad)


def test_resolve_base_refuses_a_short_name_two_refs_answer_to(repo):
    g(repo, "tag", "main")
    with pytest.raises(GitError, match="ambiguous: refs/heads/main, refs/tags/main all exist"):
        resolve_base(repo, "main")
    assert resolve_base(repo, "refs/tags/main")[0] == "refs/tags/main"


def test_resolve_base_finds_remote_heads_and_fetch_head(repo, tmp_path):
    head = g(repo, "rev-parse", "HEAD")
    g(repo, "update-ref", "refs/remotes/origin/HEAD", head)
    assert resolve_base(repo, "origin") == ("refs/remotes/origin/HEAD", head)
    # FETCH_HEAD-like root refs count only when the file exists.
    with pytest.raises(GitError, match="does not name a commit"):
        resolve_base(repo, "ORIG_HEAD")
    # A branch called ORIG_HEAD with no ORIG_HEAD file: only the branch answers.
    g(repo, "branch", "ORIG_HEAD")
    assert resolve_base(repo, "ORIG_HEAD") == ("refs/heads/ORIG_HEAD", head)
    g(repo, "branch", "-D", "ORIG_HEAD")
    g(repo, "update-ref", "ORIG_HEAD", head)
    assert resolve_base(repo, "ORIG_HEAD") == ("ORIG_HEAD", head)
    # Both the file and a branch of that name: ambiguous.
    g(repo, "branch", "ORIG_HEAD")
    with pytest.raises(GitError, match="ambiguous: ORIG_HEAD, refs/heads/ORIG_HEAD"):
        resolve_base(repo, "ORIG_HEAD")


def test_resolve_base_takes_a_full_ref_to_an_annotated_tag(repo):
    head = g(repo, "rev-parse", "HEAD")
    g(repo, "tag", "-a", "-m", "t", "v1")
    assert resolve_base(repo, "refs/tags/v1") == ("refs/tags/v1", head)


def test_full_ref_commit(repo):
    head = g(repo, "rev-parse", "HEAD")
    assert _git._full_ref_commit(repo, "refs/heads/main") == head
    assert _git._full_ref_commit(repo, "refs/heads/nope") is None
    assert _git._full_ref_commit(repo, "refs/heads") is None


def test_merge_base_and_ancestry(repo):
    one = g(repo, "rev-parse", "HEAD")
    g(repo, "checkout", "-q", "-b", "side")
    two = commit_file(repo, "b.txt", "b")
    g(repo, "checkout", "-q", "main")
    three = commit_file(repo, "c.txt", "c")
    assert merge_base(repo, two, three) == one
    assert is_ancestor(repo, one, two) and is_ancestor(repo, one, one)
    assert not is_ancestor(repo, two, three) and not is_ancestor(repo, two, one)
    with pytest.raises(GitError):
        is_ancestor(repo, "0" * 40, one)
    assert commits_between(repo, one, two) == [two]
    assert commits_between(repo, two, two) == []
    assert set(commits_between(repo, two, three)) == {three}


def test_merge_base_of_unrelated_histories_is_none(repo):
    g(repo, "checkout", "-q", "--orphan", "other")
    g(repo, "rm", "-q", "-rf", ".")
    lone = commit_file(repo, "z.txt", "z")
    assert merge_base(repo, "main", lone) is None
    with pytest.raises(GitError):
        merge_base(repo, "main", "no-such")


def test_commits_between_refuses_garbage(repo, monkeypatch):
    real = _git.git

    def fake(r, *args, **kw):
        if args and args[0] == "rev-list":
            return subprocess.CompletedProcess(args, 0, b"zz\n", b"")
        return real(r, *args, **kw)

    monkeypatch.setattr(_git, "git", fake)
    with pytest.raises(GitError, match="git rev-list gave 'zz'"):
        commits_between(repo, "a", "b")


def test_paths_changed_by(repo):
    root = g(repo, "rev-parse", "HEAD")
    assert paths_changed_by(repo, root) == [b"a.txt"]
    nxt = commit_file(repo, "d/b c.txt", "b")
    assert paths_changed_by(repo, nxt) == [b"d/b c.txt"]
    (repo / "a.txt").unlink()
    g(repo, "add", "-A")
    g(repo, "commit", "-q", "-m", "rm")
    assert paths_changed_by(repo, g(repo, "rev-parse", "HEAD")) == [b"a.txt"]


def test_paths_changed_by_a_merge_lists_each_parents_changes(repo):
    g(repo, "checkout", "-q", "-b", "side")
    commit_file(repo, "s.txt", "s")
    g(repo, "checkout", "-q", "main")
    commit_file(repo, "m.txt", "m")
    g(repo, "merge", "-q", "--no-edit", "side")
    changed = paths_changed_by(repo, g(repo, "rev-parse", "HEAD"))
    assert set(changed) == {b"s.txt", b"m.txt"}


def test_hidden_tracked_files(repo):
    commit_file(repo, "b.txt", "b")
    assert hidden_tracked_files(repo) == []
    g(repo, "update-index", "--assume-unchanged", "a.txt")
    assert hidden_tracked_files(repo) == ["a.txt"]
    g(repo, "update-index", "--no-assume-unchanged", "a.txt")
    g(repo, "update-index", "--skip-worktree", "b.txt")
    assert hidden_tracked_files(repo) == ["b.txt"]
    commit_file(repo, "z", "one-letter name")
    g(repo, "update-index", "--assume-unchanged", "z")
    g(repo, "update-index", "--skip-worktree", "a.txt")
    assert sorted(hidden_tracked_files(repo)) == ["a.txt", "b.txt", "z"]


def test_commit_exists(repo):
    head = g(repo, "rev-parse", "HEAD")
    assert commit_exists(repo, head)
    assert not commit_exists(repo, g(repo, "rev-parse", "HEAD:a.txt"))  # a blob
    assert not commit_exists(repo, "0" * 40)
    assert not commit_exists(repo, head[:12])
    assert not commit_exists(repo, "HEAD")


def test_ls_tree_lists_blobs_links_and_submodules(repo):
    os.symlink("a.txt", repo / "link")
    (repo / "d").mkdir()
    (repo / "d" / "x.sh").write_text("#!/bin/sh\n")
    (repo / "d" / "x.sh").chmod(0o755)
    g(repo, "add", "-A")
    g(repo, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},sub")
    g(repo, "commit", "-q", "-m", "more")
    tree = ls_tree(repo, "HEAD")
    assert set(tree) == {b"a.txt", b"link", b"d/x.sh", b"sub"}
    assert tree[b"a.txt"] == Entry("100644", "blob", g(repo, "rev-parse", "HEAD:a.txt"))
    assert tree[b"link"].mode == "120000" and tree[b"link"].type == "blob"
    assert tree[b"d/x.sh"].mode == "100755"
    assert tree[b"sub"] == Entry("160000", "commit", "1" * 40)
    # From a subfolder the tree is still the full tree.
    assert set(ls_tree(repo / "d", "HEAD")) == set(tree)


def test_ls_tree_refuses_an_odd_line(repo, monkeypatch):
    real = _git.git

    def fake(r, *args, **kw):
        if args and args[0] == "ls-tree":
            return subprocess.CompletedProcess(args, 0, b"100644 blob abc\0", b"")
        return real(r, *args, **kw)

    monkeypatch.setattr(_git, "git", fake)
    with pytest.raises(GitError, match="unexpected ls-tree line"):
        ls_tree(repo, "HEAD")


def test_object_store_reads_blobs_in_one_batch(repo):
    commit_file(repo, "b.bin", "")
    (repo / "c.bin").write_bytes(b"x\ny\n\0z")
    g(repo, "add", "-A")
    g(repo, "commit", "-q", "-m", "bin")
    store = ObjectStore(repo)
    tree = store.tree("HEAD")
    assert store.tree("HEAD") is tree
    oids = {p: e.oid for p, e in tree.items()}
    blobs = store.read_blobs([oids[b"c.bin"], oids[b"a.txt"], oids[b"b.bin"], oids[b"a.txt"]])
    assert blobs == {oids[b"c.bin"]: b"x\ny\n\0z", oids[b"a.txt"]: b"a\n", oids[b"b.bin"]: b""}
    assert list(blobs) == [oids[b"c.bin"], oids[b"a.txt"], oids[b"b.bin"]]
    assert store.read_blobs([]) == {}
    sha = store.blob_sha256([oids[b"a.txt"], oids[b"c.bin"]])
    assert sha == {oids[b"a.txt"]: hashlib.sha256(b"a\n").hexdigest(),
                   oids[b"c.bin"]: hashlib.sha256(b"x\ny\n\0z").hexdigest()}
    assert store.file_at("HEAD", "c.bin") == b"x\ny\n\0z"


def test_object_store_refusals(repo):
    store = ObjectStore(repo)
    tree_oid = g(repo, "rev-parse", "HEAD^{tree}")
    with pytest.raises(GitError, match="not an object id: 'HEAD'"):
        store.read_blobs(["HEAD"])
    with pytest.raises(GitError, match=f"{tree_oid} is a tree, not a blob"):
        store.read_blobs([tree_oid])
    with pytest.raises(GitError, match="unexpected header"):
        store.read_blobs(["0" * 40])  # missing object
    with pytest.raises(GitError, match="nope.txt is not a file at"):
        store.file_at("HEAD", "nope.txt")
    g(repo, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},sub")
    g(repo, "commit", "-q", "-m", "submodule")
    with pytest.raises(GitError, match="^sub is not a file at"):
        ObjectStore(repo).file_at("HEAD", "sub")
    commit_file(repo, "d/x.txt", "x")
    with pytest.raises(GitError, match="d is not a file at"):
        ObjectStore(repo).file_at("HEAD", "d")


def test_object_store_detects_a_short_or_truncated_batch(repo, monkeypatch):
    store = ObjectStore(repo)
    oid = store.tree("HEAD")[b"a.txt"].oid
    real = _git.git

    def answer(out: bytes):
        def fake(r, *args, **kw):
            if args[:2] == ("cat-file", "--batch"):
                return subprocess.CompletedProcess(args, 0, out, b"")
            return real(r, *args, **kw)

        return fake

    monkeypatch.setattr(_git, "git", answer(b""))
    with pytest.raises(GitError, match="ended early"):
        store.read_blobs([oid])
    monkeypatch.setattr(_git, "git", answer(f"{oid} blob 2\na\n".encode()[:-1]))
    with pytest.raises(GitError, match="short read"):
        store.read_blobs([oid])
    monkeypatch.setattr(_git, "git", answer(f"{oid} blob 2\na\nX".encode()))
    with pytest.raises(GitError, match="short read"):
        store.read_blobs([oid])
    monkeypatch.setattr(_git, "git", answer(f"{oid} blob 1 extra\na\n".encode()))
    with pytest.raises(GitError, match="unexpected header"):
        store.read_blobs([oid])
    other = "f" * 40
    monkeypatch.setattr(_git, "git", answer(f"{other} blob 2\na\n\n".encode()))
    with pytest.raises(GitError, match="unexpected header"):
        store.read_blobs([oid])


def test_oid_pattern_takes_sha1_and_sha256_ids():
    assert _git._OID.match("a" * 40) and _git._OID.match("a" * 64)
    assert not _git._OID.match("a" * 39) and not _git._OID.match("a" * 50) and not _git._OID.match("A" * 40)


def test_root_ref_pattern():
    for name in ("FETCH_HEAD", "ORIG_HEAD", "MERGE_HEAD"):
        assert _git._ROOT_REF.match(name)
    for name in ("main", "origin/HEAD", "head", "X_HEADY"):
        assert not _git._ROOT_REF.match(name)


def _fake_git(monkeypatch, command: str, rc: int, out: bytes) -> None:
    real = _git.git

    def fake(r, *args, **kw):
        if args and args[0] == command:
            return subprocess.CompletedProcess(args, rc, out, b"")
        return real(r, *args, **kw)

    monkeypatch.setattr(_git, "git", fake)


@pytest.mark.parametrize(
    ("rc", "line"),
    [
        (1, "{oid} refs/heads/main"),  # git failed, whatever it printed
        (0, "{oid}"),  # no name
        (0, "{oid} refs/heads/other"),  # another ref
        (0, "zz refs/heads/main"),  # not an object id
    ],
)
def test_full_ref_commit_trusts_only_a_clean_answer(repo, monkeypatch, rc, line):
    oid = g(repo, "rev-parse", "HEAD")
    _fake_git(monkeypatch, "show-ref", rc, (line.format(oid=oid) + "\n").encode())
    assert _git._full_ref_commit(repo, "refs/heads/main") is None


def test_full_ref_commit_takes_a_clean_answer(repo, monkeypatch):
    oid = g(repo, "rev-parse", "HEAD")
    _fake_git(monkeypatch, "show-ref", 0, f"{oid} refs/heads/main\n".encode())
    assert _git._full_ref_commit(repo, "refs/heads/main") == oid


@pytest.mark.parametrize(("rc", "out"), [(1, "{oid}"), (0, "not-an-oid")])
def test_resolve_commit_trusts_only_a_clean_answer(repo, monkeypatch, rc, out):
    oid = g(repo, "rev-parse", "HEAD")
    _fake_git(monkeypatch, "rev-parse", rc, (out.format(oid=oid) + "\n").encode())
    with pytest.raises(GitError, match="does not name a commit here"):
        resolve_commit(repo, "main")


@pytest.mark.parametrize(("rc", "out"), [(1, "{oid}"), (2, "{oid}"), (0, "zz"), (0, "")])
def test_merge_base_raises_on_an_unclean_answer(repo, monkeypatch, rc, out):
    oid = g(repo, "rev-parse", "HEAD")
    _fake_git(monkeypatch, "merge-base", rc, (out.format(oid=oid) + "\n").encode())
    with pytest.raises(GitError):
        merge_base(repo, "a", "b")


def test_merge_base_none_only_for_exit_1_and_no_output(repo, monkeypatch):
    _fake_git(monkeypatch, "merge-base", 1, b"")
    assert merge_base(repo, "a", "b") is None


def test_read_blobs_an_empty_header_line(repo, monkeypatch):
    oid = ObjectStore(repo).tree("HEAD")[b"a.txt"].oid
    _fake_git(monkeypatch, "cat-file", 0, b"\n")
    with pytest.raises(GitError, match="unexpected header"):
        ObjectStore(repo).read_blobs([oid])
