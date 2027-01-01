"""F03 builder tests: the manifest hash, the commitment read from the base ref, the worktree check and the gate."""
import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest
from needs_helpers import commit_commitment, git, make_heldout, make_repo

from tanishi.core_state import events
from tanishi.needs import gate, heldout, records


def kinds(kind, need_id):
    return [e.payload for e in events.iter_events(kind) if e.payload.get("need_id") == need_id]


@pytest.fixture
def setup(tmp_path):
    repo = make_repo(tmp_path / "repo")
    held = make_heldout(tmp_path / "held")
    need = records.add("ship the thing", ["it works"], query_cap=2)
    commit_commitment(repo, need.need_id, heldout.folder_hash(held))
    return repo, held, need


# ---------------------------------------------------------------- the manifest rule

def test_folder_hash_matches_sha256sum_lines(tmp_path):
    held = make_heldout(tmp_path / "h", {"b.txt": "b", "a/z.txt": "z", "a b/ü.txt": "u", "C.txt": "C"})
    lines = b""
    for rel in sorted(["b.txt", "a/z.txt", "a b/ü.txt", "C.txt"], key=lambda p: p.encode()):
        lines += hashlib.sha256((held / rel).read_bytes()).hexdigest().encode() + b"  " + rel.encode() + b"\n"
    assert heldout.folder_hash(held) == hashlib.sha256(lines).hexdigest()


def test_empty_folder_hashes_to_the_empty_manifest(tmp_path):
    (tmp_path / "e").mkdir()
    assert heldout.folder_hash(tmp_path / "e") == hashlib.sha256(b"").hexdigest()


@pytest.mark.parametrize("make", ["file_link", "dir_link", "fifo"])
def test_a_link_or_special_file_makes_the_folder_unhashable(tmp_path, make):
    held = make_heldout(tmp_path / "h")
    if make == "file_link":
        os.symlink(held / "salt", held / "again")
    elif make == "dir_link":
        os.symlink(held / "tasks", held / "more")
    else:
        os.mkfifo(held / "pipe")
    with pytest.raises(heldout.HeldoutError):
        heldout.folder_hash(held)


def test_one_byte_rename_or_new_file_changes_the_hash(tmp_path):
    held = make_heldout(tmp_path / "h")
    base = heldout.folder_hash(held)
    (held / "salt").write_text("c0ffef\n")
    edited = heldout.folder_hash(held)
    (held / "salt").rename(held / "salt2")
    renamed = heldout.folder_hash(held)
    (held / "x").write_text("")
    added = heldout.folder_hash(held)
    assert len({base, edited, renamed, added}) == 4


# ---------------------------------------------------------------- the gate

def test_build_starts_and_records_the_hash(setup):
    repo, held, need = setup
    opened = gate.start_build(need.need_id, repo=repo, heldout=held)
    assert opened.sha256 == heldout.folder_hash(held)
    started = kinds(records.KIND_BUILD_STARTED, need.need_id)
    assert [s["heldout_sha256"] for s in started] == [opened.sha256]
    assert started[0]["base_commit"] == git(repo, "rev-parse", "main")


def test_commitment_on_another_branch_or_only_in_the_working_tree_is_refused(tmp_path):
    repo = make_repo(tmp_path / "repo")
    held = make_heldout(tmp_path / "held")
    need = records.add("t", ["c"])
    git(repo, "checkout", "-q", "-b", "agent/x/f99")
    commit_commitment(repo, need.need_id, heldout.folder_hash(held), branch="agent/x/f99")
    with pytest.raises(gate.Refused, match="no held-out commitment"):
        gate.start_build(need.need_id, repo=repo, heldout=held)
    git(repo, "checkout", "-q", "main")
    (repo / "build/HELDOUT_COMMITMENTS.json").write_text(
        git(repo, "show", "agent/x/f99:build/HELDOUT_COMMITMENTS.json"))
    with pytest.raises(gate.Refused, match="no held-out commitment"):
        gate.start_build(need.need_id, repo=repo, heldout=held)
    # The same check against the branch that holds it passes: only the base ref counts.
    assert gate.start_build(need.need_id, repo=repo, heldout=held, base="agent/x/f99").sha256
    assert len(kinds(records.KIND_BUILD_REFUSED, need.need_id)) == 2


def test_a_commitment_of_another_source_is_refused(tmp_path):
    repo = make_repo(tmp_path / "repo")
    held = make_heldout(tmp_path / "held")
    with pytest.raises(heldout.HeldoutError, match="not a 'heldout-dir'"):
        heldout.committed_sha256(repo, "F05", git(repo, "rev-parse", "main"))
    assert heldout.folder_hash(held)


def test_changed_folder_then_restored(setup):
    repo, held, need = setup
    (held / "salt").write_text("tampered\n")
    with pytest.raises(gate.Refused, match="hashes to"):
        gate.start_build(need.need_id, repo=repo, heldout=held)
    (held / "salt").write_text("c0ffee\n")
    gate.start_build(need.need_id, repo=repo, heldout=held)


def test_changed_commitment_on_main_is_refused(setup):
    repo, held, need = setup
    commit_commitment(repo, need.need_id, "f" * 64)
    with pytest.raises(gate.Refused, match="hashes to"):
        gate.start_build(need.need_id, repo=repo, heldout=held)


@pytest.mark.parametrize("where", ["main_checkout", "linked_worktree", "symlink_in", "holds_repo"])
def test_folder_a_worktree_can_reach_is_refused_even_with_a_matching_hash(tmp_path, where):
    repo = make_repo(tmp_path / "repo")
    need = records.add("t", ["c"])
    if where == "main_checkout":
        held = make_heldout(repo / "private" / "held")
    elif where == "linked_worktree":
        git(repo, "worktree", "add", "-q", str(tmp_path / "wt"), "-b", "side")
        held = make_heldout(tmp_path / "wt" / "held")
    elif where == "symlink_in":
        inside = make_heldout(repo / "private" / "held")
        held = tmp_path / "outside"
        os.symlink(inside, held)
    else:
        held = tmp_path
    try:
        sha = heldout.folder_hash(held)
    except heldout.HeldoutError:
        sha = "0" * 64  # holds_repo: the repo's own .git makes it unhashable; the worktree check comes first anyway
    commit_commitment(repo, need.need_id, sha)
    with pytest.raises(gate.Refused, match="worktree"):
        gate.start_build(need.need_id, repo=repo, heldout=held)


def test_empty_folder_and_unknown_need_and_bad_base_are_refused(setup, tmp_path):
    repo, held, need = setup
    (tmp_path / "empty").mkdir()
    commit_commitment(repo, need.need_id, hashlib.sha256(b"").hexdigest())
    with pytest.raises(gate.Refused, match="holds no file"):
        gate.start_build(need.need_id, repo=repo, heldout=tmp_path / "empty")
    with pytest.raises(gate.Refused, match="no need"):
        gate.start_build("need-unknown", repo=repo, heldout=held)
    with pytest.raises(gate.Refused, match="base ref"):
        gate.start_build(need.need_id, repo=repo, heldout=held, base="--output=x")
    with pytest.raises(gate.Refused, match="does not name a commit"):
        gate.start_build(need.need_id, repo=repo, heldout=held, base="nope")
    assert kinds(records.KIND_BUILD_REFUSED, "need-unknown")[0]["reason"]


def test_a_broken_event_chain_refuses_the_gate(setup):
    repo, held, need = setup
    from tanishi.core_state.db import open_db

    conn = open_db()
    try:
        with conn:
            for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='events'").fetchall():
                conn.execute(f'DROP TRIGGER "{name}"')
            conn.execute("UPDATE events SET payload = replace(payload, 'ship', 'skip') WHERE kind = 'need_recorded'")
    finally:
        conn.close()
    with pytest.raises(gate.Refused, match="does not verify"):
        gate.begin_query(need.need_id, repo=repo, heldout=held)


# ---------------------------------------------------------------- the query cap

def test_queries_are_charged_and_capped_per_need(setup, tmp_path):
    repo, held, need = setup
    other = records.add("other", ["c"], query_cap=1)
    commit_commitment(repo, other.need_id, heldout.folder_hash(held))
    assert gate.begin_query(need.need_id, repo=repo, heldout=held).number == 1
    assert gate.begin_query(need.need_id, repo=repo, heldout=held).number == 2
    with pytest.raises(gate.Refused, match=r"cap reached \(2/2\)"):
        gate.begin_query(need.need_id, repo=repo, heldout=held)
    assert gate.begin_query(other.need_id, repo=repo, heldout=held).number == 1
    assert records.queries_used(need.need_id) == 2 and records.queries_used(other.need_id) == 1
    refused = kinds(records.KIND_QUERY_REFUSED, need.need_id)
    assert refused[-1]["query_cap"] == 2 and refused[-1]["queries_used"] == 2


def test_a_refused_gate_charges_nothing(setup):
    repo, held, need = setup
    (held / "new").write_text("x")
    with pytest.raises(gate.Refused):
        gate.begin_query(need.need_id, repo=repo, heldout=held)
    assert records.queries_used(need.need_id) == 0


def test_concurrent_queries_never_overrun_the_cap(setup):
    repo, held, need = setup
    code = ("import sys\nfrom tanishi.needs import gate\n"
            "try:\n    gate.begin_query(sys.argv[1], repo=sys.argv[2], heldout=sys.argv[3])\n"
            "except gate.Refused:\n    sys.exit(1)\n")
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2])}
    procs = [subprocess.Popen([sys.executable, "-c", code, need.need_id, str(repo), str(held)], env=env)
             for _ in range(6)]
    results = [p.wait(timeout=120) for p in procs]
    assert results.count(0) == 2
    assert records.queries_used(need.need_id) == 2
