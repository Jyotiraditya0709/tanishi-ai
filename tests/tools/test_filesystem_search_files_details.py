"""tanishi.tools.filesystem: the details of search_files (F02 contract, plus its docstring).

- A pattern is matched as Path.rglob would: "**/" prefixes match at any depth.
- Hidden entries and the common build folders (node_modules, __pycache__, .venv, venv) are skipped.
- Without `text`, folders that match are found too; with `text`, only files are read, and each hit is
  "<path>:<line number>  <the line, stripped, cut to 100 characters>".
- At most `max_results` results, and the search stops there.
- A root it cannot read is a failure (kind "denied"); a file it cannot read is passed over; folders below the root
  it cannot read are named in the answer, five at most, then "and N more".
"""
import asyncio
import os
import stat

import pytest

from tanishi.tools import filesystem
from tanishi.tools.registry import ToolFailure

needs_permissions = pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0,
                                       reason="root reads everything")


@pytest.fixture(autouse=True)
def _temp_home(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / ".tanishi"))


@pytest.fixture
def locked(tmp_path):
    """Make paths unreadable; they are made readable again after the test so tmp_path can be removed."""
    paths = []

    def lock(path):
        path.chmod(0)
        paths.append(path)
        return path

    yield lock
    for path in paths:
        path.chmod(stat.S_IRWXU)


def search(directory, **kwargs):
    return asyncio.run(filesystem.search_files(str(directory), **kwargs))


def write(path, text="x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_a_double_star_prefix_matches_at_any_depth(tmp_path):
    write(tmp_path / "a.py")
    write(tmp_path / "sub" / "deep" / "b.py")
    out = search(tmp_path, pattern="**/*.py")
    assert out == "Found 2 results:\n  a.py\n  sub/deep/b.py"
    assert filesystem._matches(filesystem.Path("sub/b.py"), "**/*.py")
    assert filesystem._matches(filesystem.Path("b.py"), "**/**/*.py")


def test_hidden_and_build_folders_are_skipped_and_others_searched(tmp_path):
    for folder in (".hidden", "node_modules", "__pycache__", ".venv", "venv", "src"):
        write(tmp_path / folder / "m.py")
    write(tmp_path / ".secret.py")
    assert search(tmp_path, pattern="*.py") == "Found 1 results:\n  src/m.py"


def test_without_text_a_matching_folder_is_found(tmp_path):
    (tmp_path / "data").mkdir()
    write(tmp_path / "data.txt")
    assert search(tmp_path, pattern="data*") == "Found 2 results:\n  data\n  data.txt"


def test_with_text_only_files_are_read_and_a_hit_names_the_line(tmp_path):
    (tmp_path / "notes_dir").mkdir()
    write(tmp_path / "a_other.txt", "nothing here\n")
    write(tmp_path / "notes.txt", "first line\n   the Needle is here   \nneedle again\n")
    out = search(tmp_path, pattern="*", text="needle")
    assert out == "Found 1 results:\n  notes.txt:2  the Needle is here"


def test_a_hit_line_is_cut_to_100_characters(tmp_path):
    line = "needle " + "y" * 200
    write(tmp_path / "long.txt", line + "\n")
    out = search(tmp_path, pattern="*.txt", text="needle")
    assert out == f"Found 1 results:\n  long.txt:1  {line[:100]}"


def test_no_match_with_text_says_what_was_looked_for(tmp_path):
    write(tmp_path / "a.txt", "hello")
    assert search(tmp_path, pattern="*.txt", text="zzz") == f"No files matching '*.txt' containing 'zzz' in {tmp_path}"
    assert search(tmp_path, pattern="*.md") == f"No files matching '*.md' in {tmp_path}"


def test_at_most_max_results_in_one_folder(tmp_path):
    for name in ("a.py", "b.py", "c.py"):
        write(tmp_path / name)
    assert search(tmp_path, pattern="*.py", max_results=2) == "Found 2 results:\n  a.py\n  b.py"


def test_results_from_sub_folders_count_until_the_limit(tmp_path):
    write(tmp_path / "one" / "a.py")
    write(tmp_path / "two" / "b.py")
    write(tmp_path / "zz" / "c.py")
    assert search(tmp_path, pattern="*.py", max_results=2) == "Found 2 results:\n  one/a.py\n  two/b.py"


@needs_permissions
def test_the_search_stops_at_the_limit_and_walks_no_further(tmp_path, locked):
    write(tmp_path / "a.py")
    (tmp_path / "zz_later").mkdir()
    locked(tmp_path / "zz_later")
    assert search(tmp_path, pattern="*.py", max_results=1) == "Found 1 results:\n  a.py"


def test_a_non_matching_name_does_not_end_the_folder(tmp_path):
    write(tmp_path / "a.txt")
    write(tmp_path / "b.py")
    assert search(tmp_path, pattern="*.py") == "Found 1 results:\n  b.py"


def test_a_plain_answer_has_no_unreadable_note(tmp_path):
    write(tmp_path / "a.py")
    out = search(tmp_path, pattern="*.py")
    assert "could not be read" not in out


@needs_permissions
def test_an_unreadable_root_is_a_denied_failure(tmp_path, locked):
    root = tmp_path / "root"
    root.mkdir()
    locked(root)
    out = search(root)
    assert isinstance(out, ToolFailure) and out.kind == "denied"
    assert out == f"Permission denied: cannot read {root}"


@needs_permissions
def test_an_unreadable_file_is_passed_over_in_a_text_search(tmp_path, locked):
    write(tmp_path / "a.txt", "needle")
    locked(tmp_path / "a.txt")
    write(tmp_path / "b.txt", "needle")
    assert search(tmp_path, pattern="*.txt", text="needle") == "Found 1 results:\n  b.txt:1  needle"


@needs_permissions
@pytest.mark.parametrize("count, shown, more", [
    (1, "l1", ""),
    (5, "l1, l2, l3, l4, l5", ""),
    (6, "l1, l2, l3, l4, l5", " and 1 more"),
    (7, "l1, l2, l3, l4, l5", " and 2 more"),
])
def test_unreadable_folders_are_named_five_at_most(tmp_path, locked, count, shown, more):
    write(tmp_path / "a.py")
    for i in range(1, count + 1):
        (tmp_path / f"l{i}").mkdir()
        locked(tmp_path / f"l{i}")
    out = search(tmp_path, pattern="*.py")
    assert out == (f"Found 1 results:\n  a.py\n({count} folder(s) could not be read and were not searched: "
                   f"{shown}{more})")
