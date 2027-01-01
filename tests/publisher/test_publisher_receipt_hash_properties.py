"""F06/F09 receipt hashing: Hypothesis properties that recompute the documented hashes on their own, with hashlib.

The F06 contract defines three hashes: the file-set hash (paths sorted by UTF-8 bytes, ``path NUL sha256(content) LF``
per path, sha256 of the concatenation), the tree hash (the file-set hash of every blob of a commit, symlinks with their
target as content) and ``previous`` (sha256 of the exact bytes of the attempt before). Every expected value below is
computed here from the bytes the test itself wrote, never by asking ``tanishi.publisher`` (comparing the publisher
with itself would not catch a publisher whose every sha256 is salted). Hypothesis is derandomized so a mutant gets
the same verdict on every run.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from tanishi.publisher import receipt as fmt
from tanishi.publisher._git import ObjectStore

PROPS = settings(
    derandomize=True,
    deadline=None,
    database=None,
    suppress_health_check=list(HealthCheck),
)


@pytest.fixture(autouse=True)
def _git_env(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home" / ".tanishi"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "test@example.invalid")


def independent_file_set_hash(contents: dict[str, bytes]) -> str:
    """The contract's file-set hash of ``{path: content}``, written from the contract text."""
    lines = b""
    for path in sorted(contents, key=lambda p: p.encode("utf-8")):
        lines += path.encode("utf-8") + b"\x00" + hashlib.sha256(contents[path]).hexdigest().encode("ascii") + b"\n"
    return hashlib.sha256(lines).hexdigest()


def _git(repo: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)
    assert p.returncode == 0, f"git {' '.join(args)}: {p.stderr}"
    return p.stdout.strip()


# Lower case only (macOS file systems fold case), a ".txt" suffix so a file name never equals a folder name.
_NAME = st.text(alphabet="abcxyz019-_é", min_size=1, max_size=6).map(lambda s: s + ".txt")
_FOLDER = st.sampled_from(["", "d/", "d/e/", "z/"])
_PATH = st.builds(lambda folder, name: folder + name, _FOLDER, _NAME)
_FILES = st.dictionaries(_PATH, st.binary(max_size=40), min_size=1, max_size=6)


@PROPS
@given(st.dictionaries(st.text(min_size=1, max_size=8), st.binary(max_size=64), min_size=1, max_size=8))
def test_file_set_hash_of_matches_an_independent_hashlib_recomputation(contents):
    digests = {p.encode("utf-8"): hashlib.sha256(c).hexdigest() for p, c in contents.items()}
    assert fmt.file_set_hash_of(digests) == independent_file_set_hash(contents)


@PROPS
@given(st.binary(max_size=256))
def test_sha256_bytes_is_plain_sha256(data):
    assert fmt.sha256_bytes(data) == hashlib.sha256(data).hexdigest()


@settings(PROPS, max_examples=8)
@given(_FILES, st.booleans(), st.data())
def test_tree_and_file_set_hashes_of_a_commit_match_the_bytes_written(files, with_link, data):
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp) / "r"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        for rel, content in files.items():
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (repo / rel).write_bytes(content)
        expected_tree = dict(files)
        if with_link:
            target = min(files)
            os.symlink(target, repo / "link.lnk")
            expected_tree["link.lnk"] = target.encode("utf-8")  # a symlink's content is its target
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "c")
        commit = _git(repo, "rev-parse", "HEAD")

        store = ObjectStore(repo)
        assert fmt.tree_hash(store, commit) == independent_file_set_hash(expected_tree)
        subset = data.draw(st.lists(st.sampled_from(sorted(files)), min_size=1, unique=True))
        assert fmt.file_set_hash(store, commit, subset) == independent_file_set_hash({p: files[p] for p in subset})


def _receipt_bytes(entry: str, attempt: int, previous: str | None, salt: int) -> bytes:
    body = {"schema": "tanishi.receipt/v1", "entry": entry, "attempt": attempt, "previous": previous, "n": salt}
    return (json.dumps(body, indent=salt % 3) + "\n").encode("utf-8")


@PROPS
@given(st.integers(min_value=1, max_value=6), st.integers(min_value=0, max_value=10**6))
def test_previous_is_the_sha256_of_the_exact_bytes_of_the_attempt_before(n, salt):
    history = []
    previous = None
    for attempt in range(1, n + 1):
        raw = _receipt_bytes("FX9", attempt, previous, salt + attempt)
        history.append((f"receipts/FX9/{attempt}.json", raw, json.loads(raw)))
        previous = hashlib.sha256(raw).hexdigest()
    by_attempt = fmt.check_history(list(reversed(history)), "FX9")
    assert sorted(by_attempt) == list(range(1, n + 1))

    # The same history with any one link pointing at the right bytes re-serialized (same JSON, other bytes) fails.
    if n >= 2:
        k = 1 + salt % (n - 1)  # the receipt whose successor is checked
        _name, raw, parsed = history[k - 1]
        other_bytes = (json.dumps(parsed, indent=4, sort_keys=True) + "\n\n").encode("utf-8")
        assert hashlib.sha256(other_bytes).hexdigest() != hashlib.sha256(raw).hexdigest()
        nxt_name, _nxt_raw, nxt = history[k]
        forged = dict(nxt, previous=hashlib.sha256(other_bytes).hexdigest())
        broken = list(history)
        broken[k] = (nxt_name, json.dumps(forged).encode(), forged)
        with pytest.raises(fmt.ReceiptError, match="previous"):
            fmt.check_history(broken, "FX9")
