"""F09 property tests for the sandbox's path checks (tanishi.sandbox): refused names in any letter case, the
`.env.*` and `*.sqlite*` forms, and what checked_read_path grants and refuses. Hypothesis is pinned (derandomize) so
a mutant gets the same verdict on every run."""
from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

from hypothesis import example, given, settings
from hypothesis import strategies as st

from tanishi.sandbox import backends, checked_read_path
from tanishi.sandbox.backends import (
    GUARDED_DIRS,
    is_guarded_name,
    is_not_copied_name,
    is_refused_name,
    refused_under,
)

PINNED = settings(derandomize=True, max_examples=150, deadline=None, database=None)
FS_PINNED = settings(derandomize=True, max_examples=40, deadline=None, database=None)

_CHARS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-+ ~"
stem = st.text(alphabet=_CHARS, min_size=1, max_size=20)
tail = st.text(alphabet=_CHARS + ".", max_size=12)


def any_case(word: str):
    return st.lists(st.booleans(), min_size=len(word), max_size=len(word)).map(
        lambda ups: "".join(c.upper() if u else c.lower() for c, u in zip(word, ups)))


database_names = st.one_of(
    st.tuples(stem, any_case(".db")).map("".join),  # x.db, x.DB, x.Db
    st.tuples(stem, any_case(".sqlite"), tail).map("".join),  # x.sqlite, x.SQLite3, x.sqlite-wal, x.sqlite.bak
    st.tuples(st.just(""), any_case(".sqlite"), tail).map("".join),
)
guarded_names = st.one_of(
    st.sampled_from(GUARDED_DIRS).flatmap(any_case),
    any_case(".env"),
    st.tuples(any_case(".env."), tail).map("".join),  # .env.local, .ENV.prod, .env.
)
refused_names = st.one_of(database_names, guarded_names)
# Names with no dot and no guarded word: nothing about them is a guarded place or a database.
plain_names = stem.filter(lambda n: n.lower() not in GUARDED_DIRS)


def _model_refused(name: str) -> bool:
    n = name.lower()
    return n in GUARDED_DIRS or n == ".env" or n.startswith(".env.") or n.endswith(".db") or ".sqlite" in n


@PINNED
@given(name=database_names)
def test_database_names_are_refused_in_any_letter_case(name):
    assert is_refused_name(name), name
    assert is_not_copied_name(name), name


@PINNED
@given(name=guarded_names)
def test_guarded_names_are_guarded_refused_and_not_copied_in_any_letter_case(name):
    assert is_guarded_name(name), name
    assert is_refused_name(name), name
    assert is_not_copied_name(name), name


@PINNED
@given(name=plain_names)
def test_plain_names_are_neither_guarded_nor_refused(name):
    assert not is_guarded_name(name) and not is_refused_name(name), name
    assert not is_not_copied_name(name), name


@PINNED
@given(name=st.one_of(refused_names, plain_names, st.text(min_size=1, max_size=24)))
def test_refused_means_guarded_or_named_like_a_database(name):
    assert is_refused_name(name) == _model_refused(name), name
    assert is_refused_name(name) <= is_not_copied_name(name)  # never copied what is never readable
    assert is_not_copied_name(name) == (_model_refused(name) or name.lower() == ".git"
                                        or name.lower().startswith(".env")), name


@FS_PINNED
@given(name=refused_names)
def test_a_read_path_named_like_a_guarded_place_or_database_is_refused(name):
    with tempfile.TemporaryDirectory(prefix="f09-paths-") as d:
        p = Path(d) / name
        p.mkdir()
        try:
            checked_read_path(p)
        except ValueError:
            pass
        else:
            raise AssertionError(f"{name!r} was granted as a read path")


@FS_PINNED
@given(name=plain_names)
def test_a_plain_existing_folder_is_granted_as_its_resolved_path(name):
    with tempfile.TemporaryDirectory(prefix="f09-paths-") as d:
        p = Path(d) / name
        p.mkdir()
        assert checked_read_path(p) == str(p.resolve())


@FS_PINNED
@given(refused=st.lists(refused_names, min_size=1, max_size=4), plain=st.lists(plain_names, max_size=4))
def test_refused_under_finds_every_refused_entry_and_nothing_else(refused, plain):
    with tempfile.TemporaryDirectory(prefix="f09-paths-") as d:
        made: set[str] = set()
        for i, name in enumerate([*refused, *plain]):
            sub = Path(d) / f"d{i}"
            sub.mkdir()
            (sub / name).write_text("x")
            made.add(os.path.join(str(sub), name))
        want = {p for p in made if is_refused_name(os.path.basename(p))}
        assert set(refused_under(d)) == want
        assert len(want) >= len(refused)



_PROFILE_REGEXES = re.findall(r'\(regex #"(.*?)"\)', " ".join(backends._DARWIN_REFUSED))


@PINNED
@given(name=st.one_of(refused_names, plain_names, st.text(alphabet=_CHARS + ".", min_size=1, max_size=16)))
@example(name=".env.db")
@example(name=".ENV")
@example(name="X.SQLite-wal")
@example(name="Vault")
@example(name=".envrc")
@example(name="notes.DBX")
def test_the_macos_profile_refuses_exactly_the_refused_names(name):
    """The sandbox-exec profile's deny rules (regexes, case-insensitive by construction) agree with is_refused_name
    for an entry at any depth, file or folder."""
    assert len(_PROFILE_REGEXES) == 4
    for path in (f"/r/{name}", f"/r/deep/{name}", f"/r/{name}/inner.txt"):
        denied = any(re.search(rx, path) for rx in _PROFILE_REGEXES)
        n = name.lower()
        # `.env` and `.env.*` are refused as entries; below a folder only its guarded, *.db or *.sqlite* name counts
        folder_form = n in GUARDED_DIRS or n.endswith(".db") or ".sqlite" in n
        want = folder_form if path.endswith("/inner.txt") else is_refused_name(name)
        assert denied == want, (path, denied)
