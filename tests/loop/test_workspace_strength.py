"""F05 strengthener: focused tests of tanishi.loop.workspace, from its docstrings (flip rule 3, F09 mutation tooling).

Each test pins one documented behaviour of a workspace helper: which paths are protected, exam or harness paths and
why, what tidy/purge/foreign/prune/fingerprint see and change, what a manifest reads, how a diff names its ops,
what the digest covers and how describe() spends its text budget. Pure filesystem work under tmp_path; no git, no db.
"""
from __future__ import annotations

import hashlib
import os
from contextlib import contextmanager
from pathlib import Path

import pytest

from tanishi.loop import workspace as W

Change, Entry = W.Change, W.Entry


def add(path, data=b"x", mode=W.MODE_FILE):
    return Change(path, "add", Entry(mode, data))


def put(root: Path, rel: str, data: str = "x") -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(data)
    return p


# ---------------------------------------------------------------- Entry.blob_id


def test_blob_id_is_gits_blob_hash_in_either_object_format():
    data = b"hello\n"
    assert Entry(W.MODE_FILE, data).blob_id() == hashlib.sha1(b"blob 6\0hello\n").hexdigest()
    assert Entry(W.MODE_FILE, data).blob_id("sha256") == hashlib.sha256(b"blob 6\0hello\n").hexdigest()
    assert Entry(W.MODE_FILE, b"").blob_id() == "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"


# ---------------------------------------------------------------- fold, _matches, forbidden


def test_fold_is_nfkc_casefold_with_forward_slashes():
    assert W.fold("CONSTITUTION\\Rules.MD") == "constitution/rules.md"
    assert W.fold("ｗａｒｄｅｎ/x") == "warden/x"


@pytest.mark.parametrize("path, rules, expected", [
    ("CLAUDE.md", ["CLAUDE.md"], True),            # a file rule: the path itself
    ("claude.md", ["CLAUDE.md"], True),            # in any letter case
    ("CLAUDE.md.bak", ["CLAUDE.md"], False),       # a file rule is not a prefix
    ("CLAUDE.md/x", ["CLAUDE.md"], False),         # nor a directory
    ("warden/policy.py", ["warden/"], True),       # a directory rule: anything under it
    ("warden", ["warden/"], True),                 # and the directory's own name
    ("wardens/policy.py", ["warden/"], False),     # a longer name is another directory
    ("app/warden/x.py", ["warden/"], False),       # rules are anchored at the root
    ("a.py", ["b.py", "a.py"], True),              # any rule of several
    ("c.py", ["b.py", "a.py"], False),
    ("c.py", [], False),
])
def test_matches_file_rules_exactly_and_directory_rules_as_prefixes(path, rules, expected):
    assert W._matches(path, rules) is expected


@pytest.mark.parametrize("path, words", [
    ("constitution/rules.md", "protected path constitution/rules.md (add)"),
    ("CLAUDE.md", "protected path CLAUDE.md (add)"),
    ("tests/test_x.py", "exam or verifier path tests/test_x.py (add)"),
    ("tanishi/loop/runner.py", "exam or verifier path tanishi/loop/runner.py (add)"),
    ("tanishi/sandbox/core.py", "exam or verifier path"),
    ("tanishi/observability/experiments.py", "exam or verifier path"),
    ("conftest.py", "exam harness path conftest.py (add): it changes how the protected suite runs"),
    ("a/b/conftest.py", "exam harness path a/b/conftest.py"),
    ("a/b/sitecustomize.py", "exam harness path"),
    ("a/b/evil.pth", "exam harness path"),
    ("a/b/EVIL.PTH", "exam harness path"),
    ("_pytest/x.py", "exam harness path"),
    ("a/b/_pytest/x.py", "exam harness path"),
    ("a/pluggy/b/c/x.py", "exam harness path"),
    ("pyproject.toml", "exam harness path"),
    ("setup.cfg", "exam harness path"),
    (".git/config", "protected git control path .git/config (add)"),
    ("a/b/.git/hooks/pre-commit", "protected git control path"),
    (".gitattributes", "protected git control path"),
    (".gitmodules", "protected git control path"),
])
def test_forbidden_names_why_each_path_may_not_land(path, words):
    out = W.forbidden([add(path)])
    assert len(out) == 1 and words in out[0]


@pytest.mark.parametrize("path", [
    "app/core.py", "a/b/c.py", "a/b/c/d.py", "docs/pytest_notes.md", "a/b/my_conftest.py", "a/pth/x.py",
    "a/b/c.pth.txt", "gitnotes/x", "a/.github_like/x", "pyproject.toml.bak", "sub/pyproject.toml",
    "tests_like/x.py", "wardens/x.py",
])
def test_forbidden_allows_ordinary_paths(path):
    assert W.forbidden([add(path)]) == []


def test_forbidden_allows_an_ordinary_delete_and_an_ordinary_mode_change():
    assert W.forbidden([Change("app/old.py", "delete", None)]) == []
    assert W.forbidden([Change("app/run.sh", "mode", Entry(W.MODE_EXEC, b"#!/bin/sh\n"))]) == []


def test_forbidden_refuses_a_link_anywhere_and_any_op_on_a_protected_path():
    out = W.forbidden([add("app/link.py", b"../warden/x.py", W.MODE_LINK)])
    assert out == ["protected: symlink app/link.py (add); a candidate may not add or change links"]
    assert W.forbidden([Change("warden/x.py", "delete", None)]) == ["protected path warden/x.py (delete)"]
    assert W.forbidden([Change("warden/x.py", "mode", Entry(W.MODE_EXEC, b""))]) == [
        "protected path warden/x.py (mode)"]


def test_forbidden_takes_extra_protected_paths_and_reports_every_offender_in_order():
    changes = [add("app/ok.py"), add("secret/x"), add("tests/t.py"), add("CLAUDE.md")]
    assert W.forbidden(changes, ["secret/"]) == [
        "protected path secret/x (add)", "exam or verifier path tests/t.py (add)", "protected path CLAUDE.md (add)"]
    assert W.forbidden([add("secret/x")]) == []


# ---------------------------------------------------------------- purge_caches, _empty_dirs, tidy, foreign


def test_purge_caches_removes_every_cache_dir_at_any_depth_and_keeps_sources(tmp_path):
    put(tmp_path, "a/b/__pycache__/m.pyc")
    put(tmp_path, "a/.pytest_cache/v")
    put(tmp_path, ".hypothesis/x")
    put(tmp_path, "a/b/m.py")
    W.purge_caches(tmp_path)
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")) == ["a", "a/b", "a/b/m.py"]


def test_purge_caches_unlinks_a_linked_cache_and_never_follows_a_link(tmp_path):
    outside = tmp_path / "outside"
    put(outside, "__pycache__/keep.pyc")
    put(outside, "kept.txt")
    ws = tmp_path / "ws"
    put(ws, "a/m.py")
    os.symlink(outside, ws / "a" / "__pycache__")
    os.symlink(outside, ws / "linked")
    W.purge_caches(ws)
    assert not os.path.lexists(ws / "a" / "__pycache__")
    assert (ws / "linked").is_symlink()
    assert (outside / "__pycache__" / "keep.pyc").exists() and (outside / "kept.txt").exists()


def test_empty_dirs_lists_only_empty_trees_deepest_first_and_never_the_root(tmp_path):
    (tmp_path / "e1" / "e2" / "e3").mkdir(parents=True)
    put(tmp_path, "full/sub/f.txt")
    (tmp_path / "full" / "empty").mkdir()
    (tmp_path / "linkonly").mkdir()
    os.symlink(tmp_path / "full", tmp_path / "linkonly" / "to_full")
    got = [p.relative_to(tmp_path).as_posix() for p in W._empty_dirs(tmp_path)]
    assert sorted(got) == ["e1", "e1/e2", "e1/e2/e3", "full/empty"]
    assert got.index("e1/e2/e3") < got.index("e1/e2") < got.index("e1")
    assert W._empty_dirs(tmp_path / "e1" / "e2" / "e3") == []


def test_empty_dirs_does_not_follow_links_into_empty_directories(tmp_path):
    outside = tmp_path / "outside"
    (outside / "hollow").mkdir(parents=True)
    ws = tmp_path / "ws"
    put(ws, "f.txt")
    os.symlink(outside, ws / "link")
    assert W._empty_dirs(ws) == []


def test_tidy_removes_caches_then_the_directories_they_leave_empty(tmp_path):
    put(tmp_path, "pkg/__pycache__/m.pyc")
    (tmp_path / "e" / "f").mkdir(parents=True)
    put(tmp_path, "keep/m.py")
    W.tidy(tmp_path)
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")) == ["keep", "keep/m.py"]
    assert tmp_path.exists()


def test_foreign_lists_caches_and_empty_directories_without_touching_them(tmp_path):
    put(tmp_path, "a/m.py")
    put(tmp_path, "a/__pycache__/m.pyc")
    (tmp_path / "a" / "__pycache__" / "inner").mkdir()
    put(tmp_path, "a/__pycache__/__pycache__/deep.pyc")
    (tmp_path / ".pytest_cache").mkdir()
    (tmp_path / "z" / "y").mkdir(parents=True)
    got = W.foreign(tmp_path)
    assert got == [".pytest_cache", "a/__pycache__", "z", "z/y"]
    assert (tmp_path / "a" / "__pycache__" / "m.pyc").exists() and (tmp_path / "z" / "y").is_dir()


def test_foreign_is_empty_for_a_tidy_workspace_and_accepts_a_str_root(tmp_path):
    put(tmp_path, "a/b/m.py")
    assert W.foreign(str(tmp_path)) == []


# ---------------------------------------------------------------- fingerprint


def test_fingerprint_lists_every_path_by_relative_name_caches_included(tmp_path):
    put(tmp_path, "a/b/m.py")
    put(tmp_path, "a/__pycache__/m.pyc")
    fp = W.fingerprint(str(tmp_path))
    assert [row[0] for row in fp] == [".", "a", "a/__pycache__", "a/__pycache__/m.pyc", "a/b", "a/b/m.py"]
    st = os.lstat(tmp_path / "a" / "b" / "m.py")
    row = {r[0]: r for r in fp}["a/b/m.py"]
    assert row == ("a/b/m.py", st.st_mode, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def test_fingerprint_is_stable_untouched_and_moves_on_any_touch(tmp_path):
    p = put(tmp_path, "a/m.py", "one")
    first = W.fingerprint(tmp_path)
    assert W.fingerprint(tmp_path) == first
    st = os.stat(p)
    p.write_text("two")
    p.write_text("one")
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))  # bytes and mtime put back: ctime still moved
    assert W.fingerprint(tmp_path) != first
    second = W.fingerprint(tmp_path)
    (tmp_path / "a" / "__pycache__").mkdir()
    assert W.fingerprint(tmp_path) != second


def test_fingerprint_does_not_descend_through_a_link(tmp_path):
    outside = tmp_path / "outside"
    put(outside, "x.txt")
    ws = tmp_path / "ws"
    put(ws, "f.txt")
    os.symlink(outside, ws / "link")
    assert [r[0] for r in W.fingerprint(ws)] == [".", "f.txt", "link"]


# ---------------------------------------------------------------- prune, manifest, diff, digest


def test_prune_deletes_exactly_the_paths_not_kept_then_tidies(tmp_path):
    put(tmp_path, "keep/a.py")
    put(tmp_path, "gone/b.py")
    put(tmp_path, "keep/c.log")
    gone = W.prune(str(tmp_path), ["keep/a.py"])
    assert sorted(gone) == ["gone/b.py", "keep/c.log"]
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")) == ["keep", "keep/a.py"]
    assert W.prune(tmp_path, ["keep/a.py"]) == []


def test_manifest_reads_files_links_and_modes_and_skips_caches(tmp_path):
    put(tmp_path, "a/plain.txt", "p")
    run = put(tmp_path, "a/run.sh", "#!/bin/sh\n")
    os.chmod(run, 0o755)
    os.chmod(tmp_path / "a/plain.txt", 0o644)
    put(tmp_path, "a/__pycache__/x.pyc", "c")
    put(tmp_path, "z/.mypy_cache/x", "c")
    (tmp_path / "d").mkdir()
    os.symlink("a/plain.txt", tmp_path / "flink")
    os.symlink("a", tmp_path / "dlink")
    m = W.manifest(str(tmp_path))
    assert list(m) == ["a/plain.txt", "a/run.sh", "dlink", "flink"]
    assert m["a/plain.txt"] == Entry(W.MODE_FILE, b"p")
    assert m["a/run.sh"] == Entry(W.MODE_EXEC, b"#!/bin/sh\n")
    assert m["flink"] == Entry(W.MODE_LINK, b"a/plain.txt")
    assert m["dlink"] == Entry(W.MODE_LINK, b"a")


def test_manifest_counts_only_the_owner_execute_bit(tmp_path):
    p = put(tmp_path, "g.sh", "x")
    os.chmod(p, 0o654)  # group and other may execute, the owner may not
    assert W.manifest(tmp_path)["g.sh"].mode == W.MODE_FILE
    os.chmod(p, 0o744)
    assert W.manifest(tmp_path)["g.sh"].mode == W.MODE_EXEC


def test_manifest_refuses_a_fifo(tmp_path):
    put(tmp_path, "ok.txt")
    os.mkfifo(tmp_path / "pipe")
    with pytest.raises(ValueError, match="pipe is neither a file nor a link"):
        W.manifest(tmp_path)


def test_diff_names_add_edit_delete_and_mode_sorted_by_path():
    before = {"b": Entry(W.MODE_FILE, b"1"), "c": Entry(W.MODE_FILE, b"1"), "d": Entry(W.MODE_FILE, b"1"),
              "e": Entry(W.MODE_FILE, b"same")}
    after = {"a": Entry(W.MODE_FILE, b"new"), "b": Entry(W.MODE_FILE, b"2"), "d": Entry(W.MODE_EXEC, b"1"),
             "e": Entry(W.MODE_FILE, b"same")}
    got = W.diff(before, after)
    assert [(c.path, c.op) for c in got] == [("a", "add"), ("b", "edit"), ("c", "delete"), ("d", "mode")]
    assert got[0].entry == after["a"] and got[1].entry == after["b"] and got[2].entry is None
    assert got[3].entry == after["d"]
    assert W.diff(before, dict(before)) == []


def test_digest_covers_paths_modes_and_bytes_and_ignores_insertion_order():
    a = {"x": Entry(W.MODE_FILE, b"1"), "y": Entry(W.MODE_FILE, b"2")}
    assert W.digest(a) == W.digest({"y": a["y"], "x": a["x"]})
    assert len(W.digest(a)) == 64
    assert W.digest(a) != W.digest({**a, "x": Entry(W.MODE_EXEC, b"1")})
    assert W.digest(a) != W.digest({**a, "x": Entry(W.MODE_FILE, b"3")})
    assert W.digest(a) != W.digest({"z": a["x"], "y": a["y"]})
    expected = hashlib.sha256()
    for path in ("x", "y"):
        expected.update(b"1:%s 100644 %s\n" % (path.encode(), hashlib.sha256(a[path].data).hexdigest().encode()))
    assert W.digest(a) == expected.hexdigest()


# ---------------------------------------------------------------- describe


def test_describe_gives_path_op_mode_size_and_text():
    out = W.describe([add("a.py", b"hi"), Change("b.py", "delete", None), add("bin", b"\xff\xfe", W.MODE_EXEC)])
    assert out == [{"path": "a.py", "op": "add", "mode": W.MODE_FILE, "bytes": 2, "text": "hi"},
                   {"path": "b.py", "op": "delete"},
                   {"path": "bin", "op": "add", "mode": W.MODE_EXEC, "bytes": 2, "text": None}]


def test_describe_spends_one_text_budget_across_changes():
    out = W.describe([add("a", b"abcd"), add("b", b"efgh"), add("c", b"ijkl")], max_chars=6)
    assert [o["text"] for o in out] == ["abcd", "ef", ""]
    assert "clipped" not in out[0] and out[1]["clipped"] == 2 and out[2]["clipped"] == 4
    exact = W.describe([add("a", b"abcdef"), add("b", b"g")], max_chars=6)
    assert exact[0]["text"] == "abcdef" and "clipped" not in exact[0]
    assert exact[1]["text"] == "" and exact[1]["clipped"] == 1


def test_describe_default_budget_is_twenty_thousand_chars():
    text = "a" * 20000
    assert "clipped" not in W.describe([add("a", text.encode())])[0]
    over = W.describe([add("a", (text + "bc").encode())])[0]
    assert over["clipped"] == 2 and len(over["text"]) == 20000


# ---------------------------------------------------------------- sandbox_workspace


def test_sandbox_workspace_yields_the_sandboxs_working_copy(monkeypatch, tmp_path):
    from tanishi import sandbox

    seen = {}

    class FakeSandbox:
        def __init__(self, **kw):
            seen.update(kw)
            self.workdir = tmp_path / "copy"

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            seen["closed"] = True
            return False

    monkeypatch.setattr(sandbox, "Sandbox", FakeSandbox)
    with W.sandbox_workspace(tmp_path / "repo") as ws:
        assert ws == tmp_path / "copy"
    assert seen == {"worktree": tmp_path / "repo", "trusted": False, "closed": True}


def test_sandbox_workspace_without_a_working_copy_raises(monkeypatch, tmp_path):
    from tanishi import sandbox

    @contextmanager
    def no_copy(**kw):
        class S:
            workdir = None
        yield S()

    monkeypatch.setattr(sandbox, "Sandbox", no_copy)
    with pytest.raises(RuntimeError, match="without a working copy"), W.sandbox_workspace(tmp_path):
        pass
