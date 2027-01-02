"""F10's changes to the publisher (rehearsal receipts folder, what may follow an accepted rehearsal candidate).

Each test calls the changed function directly on throwaway git repos or stand-in files (F09 rule 3).
"""
from __future__ import annotations

import importlib
import json
import subprocess

import pytest

from tanishi.publisher import _git as git_mod
from tanishi.publisher import receipt as fmt

verify_mod = importlib.import_module("tanishi.publisher.verify")
TURN = "rehearsal/t1"
SIB = f"{TURN}/receipts"
ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_CONFIG_NOSYSTEM": "1"}


@pytest.fixture(autouse=True)
def _git_identity(monkeypatch):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout.strip()


def commit(root, files: dict[str, str | None], msg="c") -> str:
    for rel, text in files.items():
        p = root / rel
        if text is None:
            p.unlink()
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", msg)
    return git(root, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    return tmp_path


# ---------------------------------------------------------------------------------------- receipt.py


def test_rehearsal_receipts_dir_needs_the_folder_the_file_and_json():
    f = fmt.rehearsal_receipts_dir
    assert f("rehearsal/t1/receipts/a.json") == "rehearsal/t1/receipts"
    assert f("rehearsal/t1/receipts/d/e/a.json") == "rehearsal/t1/receipts"
    for bad in ("rehearsal/t1/receipts", "rehearsal/t1/receipts/", "rehearsal/t1/receipts.json", "rehearsal/t1/x/a.json",
                "rehearsal/receipts/a.json", "rehearsal//receipts/a.json", "rehearsal/t1/receipts//a.json",
                "rehearsal/t1/receipts/./a.json", "rehearsal/t1/receipts/../a.json", "other/t1/receipts/a.json",
                "rehearsal/t1/receipts/a.txt", ""):
        assert f(bad) is None, bad


def test_receipt_files_reads_both_folders_sorted_and_skips_non_files(tmp_path):
    for rel in ("receipts/b.json", "receipts/sub/a.json", "receipts/c.txt", "rehearsal/t1/receipts/z.json"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("{}")
    (tmp_path / "receipts" / "dir.json").mkdir()
    rel = lambda ps: [p.relative_to(tmp_path).as_posix() for p in ps]
    assert rel(fmt.receipt_files(tmp_path)) == ["receipts/b.json", "receipts/sub/a.json"]
    assert rel(fmt.receipt_files(tmp_path, SIB)) == ["receipts/b.json", "receipts/sub/a.json",
                                                    "rehearsal/t1/receipts/z.json"]
    assert rel(fmt.receipt_files(tmp_path, "nope")) == ["receipts/b.json", "receipts/sub/a.json"]


# ---------------------------------------------------------------------------------------- verify.py


class _Outside:
    def __init__(self, exc):
        self.exc = exc

    def resolve(self):
        raise self.exc


def test_rehearsal_dir_only_inside_the_clone(tmp_path):
    (tmp_path / SIB).mkdir(parents=True)
    inside = tmp_path / SIB / "a.json"
    inside.write_text("{}")
    assert verify_mod._rehearsal_dir(tmp_path, inside) == SIB
    assert verify_mod._rehearsal_dir(tmp_path, tmp_path / "receipts" / "a.json") is None
    outside = tmp_path.parent / "elsewhere" / SIB / "a.json"  # a path that is not under the clone at all
    assert verify_mod._rehearsal_dir(tmp_path, outside) is None
    assert verify_mod._rehearsal_dir(tmp_path, _Outside(OSError("gone"))) is None
    with pytest.raises(RuntimeError):  # anything else is not swallowed
        verify_mod._rehearsal_dir(tmp_path, _Outside(RuntimeError("loop")))


def test_after_candidate_ok_only_its_own_turn_and_receipts():
    ok = verify_mod._after_candidate_ok
    assert ok(b"receipts/x/a.json", None) and ok(b"receipts/x/a.json", SIB)
    assert ok(b"rehearsal/t1/receipts/a.json", SIB)
    assert not ok(b"rehearsal/t1/config.json", None)
    assert ok(b"rehearsal/t1/config.json", SIB) and ok(b"rehearsal/t1/transcript.jsonl", SIB)
    assert ok(b"rehearsal/t1/heldout/tasks/q.yaml", SIB) and ok(b"rehearsal/README.md", SIB)
    assert not ok(b"rehearsal/t2/config.json", SIB)  # another turn's folder
    assert not ok(b"rehearsal/t1x/config.json", SIB)
    assert not ok(b"rehearsal/other.md", SIB) and not ok(b"app.py", SIB) and not ok(b"tests/t.py", SIB)
    assert not ok(b"rehearsal/README.md", None)
    deep = "rehearsal/t9/sub/receipts"  # the turn folder is everything above the last segment
    assert ok(b"rehearsal/t9/sub/x", deep) and not ok(b"rehearsal/t9/x", deep)


class _Stub:
    def __init__(self, data=None, exc=None):
        self.data, self.exc = data, exc

    def read_bytes(self):
        if self.exc:
            raise self.exc
        return self.data


def test_turn_candidate_commits_skips_unreadable_receipts_and_keeps_going(tmp_path, monkeypatch):
    stubs = [_Stub(exc=OSError("denied")), _Stub(b"{not json"), _Stub(b"{}"), _Stub(b'{"candidate": 5}'),
             _Stub(b'{"candidate": {"commit": "c1"}}'), _Stub(b'{"candidate": {"commit": "c2"}}'),
             _Stub(b'{"candidate": {"commit": "c1"}}')]
    seen = []
    monkeypatch.setattr(verify_mod.fmt, "receipt_files", lambda root, extra: (seen.append((root, extra)), stubs)[1])
    assert verify_mod._turn_candidate_commits(tmp_path, SIB) == {"c1", "c2"}
    assert seen == [(tmp_path, SIB)]


def test_turn_candidate_commits_from_real_files(tmp_path):
    for name, body in (("a.json", {"candidate": {"commit": "c1"}}), ("b.json", {"candidate": {"commit": "c2"}})):
        (tmp_path / SIB).mkdir(parents=True, exist_ok=True)
        (tmp_path / SIB / name).write_text(json.dumps(body))
    (tmp_path / "receipts").mkdir()
    (tmp_path / "receipts" / "c.json").write_text(json.dumps({"candidate": {"commit": "c3"}}))
    assert verify_mod._turn_candidate_commits(tmp_path, SIB) == {"c1", "c2", "c3"}  # receipts/ counts too
    assert verify_mod._turn_candidate_commits(tmp_path, "nope") == {"c3"}


def test_code_after_candidate_lets_only_the_turns_own_candidates_change_config(repo):
    base = commit(repo, {"app.py": "1\n", f"{TURN}/config.json": "v0\n"})
    own = commit(repo, {f"{TURN}/config.json": "v1\n"}, "own candidate")
    stranger = commit(repo, {f"{TURN}/config.json": "v2\n"}, "not a candidate")
    record = commit(repo, {f"{TURN}/transcript.jsonl": "t\n", f"{TURN}/heldout/a": "h\n", "rehearsal/README.md": "r\n"},
                    "record")
    other_turn = commit(repo, {"rehearsal/t2/config.json": "x\n"}, "other turn")
    code = commit(repo, {"app.py": "2\n"}, "code")
    head = commit(repo, {f"{SIB}/a.json": "{}\n"}, "receipt")
    (repo / SIB / "r1.json").write_text(json.dumps({"candidate": {"commit": own}}))  # the receipts name `own`
    problems = verify_mod._code_after_candidate(repo, base, head, SIB)
    assert len(problems) == 3
    by = {p.split()[1]: p for p in problems}
    assert set(by) == {stranger[:12], other_turn[:12], code[:12]}
    assert f"changes {TURN}/config.json;" in by[stranger[:12]]
    assert by[other_turn[:12]].count("rehearsal/t2/config.json") == 1
    assert all(p.startswith(f"commit {p.split()[1]} after the accepted candidate {base[:12]} changes ") for p in problems)
    assert all(p.endswith("only receipts may follow it (and, for a rehearsal, its own turn's record)") for p in problems)
    assert own[:12] not in " ".join(problems) and record[:12] not in " ".join(problems)
    # without a rehearsal folder nothing but receipts may follow, config or not
    plain = verify_mod._code_after_candidate(repo, base, head, None)
    assert len(plain) == 6 and all(not p.endswith("record)") for p in plain)
    # a commit that changes config.json and is named by a receipt is fine; naming it later does not forgive others
    assert verify_mod._code_after_candidate(repo, base, own, SIB) == []
    assert len(verify_mod._code_after_candidate(repo, base, stranger, SIB)) == 1


def test_code_after_candidate_many_paths_are_counted(repo):
    base = commit(repo, {"app.py": "1\n"})
    files = {f"src/f{i}.py": "x\n" for i in range(7)}
    head = commit(repo, files)
    (problem,) = verify_mod._code_after_candidate(repo, base, head, None)
    assert "changes src/f0.py, src/f1.py, src/f2.py, src/f3.py, src/f4.py and 2 more;" in problem


def test_history_refuses_a_branch_that_deleted_a_receipt_it_forked_with(repo):
    a1 = json.dumps({"entry": "FX1", "attempt": 1}) + "\n"
    a2 = json.dumps({"entry": "FX1", "attempt": 2}) + "\n"
    base = commit(repo, {"receipts/FX1/a1.json": a1, "app.py": "1\n"})
    head = commit(repo, {"receipts/FX1/a1.json": None, "receipts/FX1/a2.json": a2}, "delete attempt 1")
    store = git_mod.ObjectStore(repo)
    file = repo / "receipts/FX1/a2.json"
    with pytest.raises(fmt.ReceiptError, match=r"the branch deletes receipts/FX1/a1\.json"):
        verify_mod._history(repo, store, base, head, file, a2.encode(), json.loads(a2), "FX1")
    # a branch that only adds keeps the base's receipts in the history
    head2 = commit(repo, {"receipts/FX1/a1.json": a1}, "restore")
    hist = verify_mod._history(repo, store, base, head2, file, a2.encode(), json.loads(a2), "FX1")
    assert [name for name, _raw, _p in hist] == ["receipts/FX1/a1.json", "receipts/FX1/a2.json"]
    # a file that is not in the tree yet is appended last under its own name
    loose = repo / "receipts/FX1/a3.json"
    a3 = json.dumps({"entry": "FX1", "attempt": 3})
    hist = verify_mod._history(repo, store, base, head2, loose, a3.encode(), json.loads(a3), "FX1")
    assert [name for name, _raw, _p in hist][-1] == str(loose) and len(hist) == 3


def test_code_after_candidate_decisions_without_git(tmp_path, monkeypatch):
    changes = {"c1": [b"rehearsal/t1/config.json"], "c2": [b"rehearsal/t1/config.json"],
               "c3": [b"rehearsal/t1/transcript.jsonl"], "c4": [b"rehearsal/t1/config.json", b"app.py"],
               "c5": [b"rehearsal/t2/config.json"], "c6": [b"rehearsal/t1/receipts/a.json"]}
    monkeypatch.setattr(verify_mod, "commits_between", lambda root, a, b: list(changes))
    monkeypatch.setattr(verify_mod, "paths_changed_by", lambda root, c: list(changes[c]))
    (tmp_path / SIB).mkdir(parents=True)
    (tmp_path / SIB / "r.json").write_text(json.dumps({"candidate": {"commit": "c1"}}))  # c1 is the turn's own
    problems = verify_mod._code_after_candidate(tmp_path, "base", "head", SIB)
    assert [p.split()[1] for p in problems] == ["c2", "c4", "c5"]
    assert problems[0].endswith(f"changes {TURN}/config.json; an accepted receipt covers only its candidate's code, "
                                "so only receipts may follow it (and, for a rehearsal, its own turn's record)")
    assert " changes app.py, rehearsal/t1/config.json;" in problems[1]
    assert " changes rehearsal/t2/config.json;" in problems[2]
    # no rehearsal folder: config.json is no different from any other file, nothing is special about c1
    plain = verify_mod._code_after_candidate(tmp_path, "base", "head", None)
    assert [p.split()[1] for p in plain] == ["c1", "c2", "c3", "c4", "c5", "c6"]
    assert "(and, for a rehearsal" not in plain[0]
