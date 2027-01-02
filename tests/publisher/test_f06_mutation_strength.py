"""F06 publisher: extra tests that pin down details of the publisher's changed code (F09 rule 3).

Throwaway git repos under tmp_path, git with no global config, a deterministic fake executor. Where a git answer
cannot be produced by real git (a malformed ``ls-files`` record), ``git`` is replaced by a small fake.
"""
from __future__ import annotations

import dataclasses
import importlib
import inspect
import json
import os
import re
import shutil
import subprocess
import typing
from pathlib import Path

import pytest

from tanishi.publisher import PublishError, _git, publish, verify
from tanishi.publisher import receipt as fmt

# The package re-exports functions under the module names, so take the modules from sys.modules.
cli_mod = importlib.import_module("tanishi.publisher.__main__")
publish_mod = importlib.import_module("tanishi.publisher.publish")
rerun_mod = importlib.import_module("tanishi.publisher.rerun")
verify_mod = importlib.import_module("tanishi.publisher.verify")

REPO_ROOT = Path(__file__).resolve().parents[2]
SEEDS = [41, 17, 29, 5, 33, 8]
MODEL = {"name": "gemma3:4b", "digest": "sha256:" + "ab" * 32}
GATE = ["tanishi/observability/attribution.py", "tanishi/observability/causal.py"]
OLD_RECEIPT = "receipts/FX1/FX1-attempt-1-aaaaaaaaaaaa.json"


def run(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout


@pytest.fixture(autouse=True)
def _git_env(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home" / ".tanishi"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "test@example.invalid")


class World:
    def __init__(self, tmp: Path, *, base_receipt: bool = False) -> None:
        seed = tmp / "seed"
        seed.mkdir()
        run(seed, "init", "-q", "-b", "main")
        for rel in GATE:
            dst = seed / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(REPO_ROOT / rel, dst)
        exams = seed / "build" / "exams"
        exams.mkdir(parents=True)
        (exams / "FX1-check.py").write_text("print('exam')\n")
        (exams / "FX1-tasks.jsonl").write_text('{"task": 1}\n')
        (exams / "FX1.json").write_text(json.dumps({
            "entry": "FX1", "exam": ["build/exams/FX1-check.py"], "task_set": ["build/exams/FX1-tasks.jsonl"],
            "seeds": SEEDS, "model": MODEL,
        }))
        (seed / "app.txt").write_text("v0\n")
        if base_receipt:
            (seed / "receipts" / "FX1").mkdir(parents=True)
            (seed / OLD_RECEIPT).write_text(json.dumps({"entry": "FX1", "attempt": 1, "previous": None}))
        run(seed, "add", "-A")
        run(seed, "commit", "-q", "-m", "base")
        origin = tmp / "origin.git"
        run(tmp, "clone", "-q", "--bare", str(seed), str(origin))
        self.work = tmp / "work"
        run(tmp, "clone", "-q", str(origin), str(self.work))
        run(self.work, "checkout", "-q", "-b", "agent/fx1")
        self.base = run(self.work, "rev-parse", "origin/main").strip()

    def candidate(self, text: str) -> str:
        (self.work / "app.txt").write_text(text)
        run(self.work, "commit", "-q", "-am", f"candidate {text.strip()}")
        return run(self.work, "rev-parse", "HEAD").strip()

    def executor(self, gain: float):
        base = self.base

        def fn(arm: str, seed: int) -> float:
            return 0.5 + (seed % 7) * 0.001 + (0.0 if arm == base else gain)

        return fn

    def publish(self, gain: float = 0.2) -> Path:
        return Path(publish(repo=self.work, entry="FX1", model=MODEL, run_fn=self.executor(gain)))

    def verify(self, path: Path):
        return verify(path, repo=self.work, base="origin/main")


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def tamper(path: Path, change) -> None:
    r = json.loads(path.read_bytes())
    change(r)
    path.write_bytes(fmt.dumps(r))


# ------------------------------------------------------------------ signatures and annotations

MODULES = [_git, publish_mod, fmt, rerun_mod, verify_mod, cli_mod]


def _callables(mod):
    for name, obj in vars(mod).items():
        if getattr(obj, "__module__", None) != mod.__name__:
            continue
        if inspect.isfunction(obj):
            yield f"{mod.__name__}.{name}", obj
        elif inspect.isclass(obj):
            yield f"{mod.__name__}.{name}", obj
            for mname, m in vars(obj).items():
                fn = m.fget if isinstance(m, property) else m
                if inspect.isfunction(fn):
                    yield f"{mod.__name__}.{name}.{mname}", fn


@pytest.mark.parametrize("mod", MODULES, ids=lambda m: m.__name__)
def test_every_annotation_of_a_module_is_a_real_type(mod):
    seen = 0
    for label, obj in _callables(mod):
        try:
            typing.get_type_hints(obj)
        except Exception as exc:  # noqa: BLE001
            pytest.fail(f"{label} has an annotation that does not evaluate: {exc!r}")
        seen += 1
    assert seen > 0


def test_optional_annotations_allow_none():
    cases = [
        (_git.git, "input"), (_git._full_ref_commit, "return"), (_git.merge_base, "return"),
        (fmt.entry_history, "fork"), (cli_mod.main, "argv"), (rerun_mod.ollama_digest, "base_url"),
    ]
    for fn, key in cases:
        assert type(None) in typing.get_args(typing.get_type_hints(fn)[key]), (fn, key)
    assert set(typing.get_args(typing.get_type_hints(publish_mod._Recorder.get)["return"])) == {int, float}
    assert set(typing.get_args(typing.get_type_hints(verify_mod.verify)["receipt_path"])) == {str, Path}
    assert set(typing.get_args(typing.get_type_hints(publish_mod.publish)["repo"])) == {str, Path}


def test_keyword_only_parameters_stay_keyword_only():
    kw = inspect.Parameter.KEYWORD_ONLY
    pos = inspect.Parameter.POSITIONAL_OR_KEYWORD
    v = inspect.signature(verify).parameters
    assert v["receipt_path"].kind is pos and v["repo"].kind is kw and v["base"].kind is kw
    r = inspect.signature(rerun_mod.rerun).parameters
    assert r["receipt_path"].kind is pos
    assert all(r[n].kind is kw for n in ("run_fn", "repo", "base", "tolerance"))
    e = inspect.signature(fmt.entry_history).parameters
    assert e["entry"].kind is pos and e["fork"].kind is kw
    p = inspect.signature(publish).parameters
    assert all(q.kind is kw for q in p.values())
    with pytest.raises(TypeError):
        verify("receipt.json", ".")  # type: ignore[misc]
    with pytest.raises(TypeError):
        fmt.entry_history({}, {}, "FX1", {})  # type: ignore[misc]


def test_the_gate_import_guard_allows_plain_imports_and_refuses_the_checkout():
    assert inspect.signature(fmt._guarded_import).parameters["level"].default == 0
    assert fmt._guarded_import("json").__name__ == "json"
    for name in ("tanishi", "tanishi.core_state"):
        with pytest.raises(ImportError):
            fmt._guarded_import(name)
    with pytest.raises(ImportError):
        fmt._guarded_import("json", level=1)
    with pytest.raises(ImportError):
        fmt._guarded_import("json", None, None, (), -1)


def test_frozen_records_refuse_assignment():
    entry = _git.Entry("100644", "blob", "a" * 40)
    with pytest.raises(dataclasses.FrozenInstanceError):
        entry.oid = "b" * 40  # type: ignore[misc]
    m = fmt.Manifest("FX1", ["e"], ["t"], [1, 2, 3, 4, 5], dict(MODEL))
    with pytest.raises(dataclasses.FrozenInstanceError):
        m.entry = "FX2"  # type: ignore[misc]


# ------------------------------------------------------------------ _git with faked and failing git

def _fake_git(stdout: bytes):
    def fake(repo, *args, input=None, check=True):
        return subprocess.CompletedProcess(["git", *args], 0, stdout=stdout, stderr=b"")

    return fake


def test_hidden_tracked_files_skips_malformed_records_and_goes_on(monkeypatch):
    out = b"\0".join([
        b"h ", b"H  ", b"hXbad", b"h", b"S skipped.txt", b"h hidden.txt", b"H shown.txt", b"",
    ])
    monkeypatch.setattr(_git, "git", _fake_git(out))
    assert _git.hidden_tracked_files(Path(".")) == ["skipped.txt", "hidden.txt"]


def test_hidden_tracked_files_does_not_invent_an_empty_path(monkeypatch):
    monkeypatch.setattr(_git, "git", _fake_git(b"h \0"))
    assert _git.hidden_tracked_files(Path(".")) == []


def test_ls_tree_ignores_empty_records_wherever_they_are(monkeypatch):
    rec = b"100644 blob " + b"a" * 40 + b"\tone.txt"
    rec2 = b"100755 blob " + b"b" * 40 + b"\ttwo.txt"
    monkeypatch.setattr(_git, "git", _fake_git(b"\0" + rec + b"\0\0" + rec2 + b"\0"))
    tree = _git.ls_tree(Path("."), "c" * 40)
    assert sorted(tree) == [b"one.txt", b"two.txt"]
    assert tree[b"two.txt"] == _git.Entry("100755", "blob", "b" * 40)


def test_merge_base_and_is_ancestor_keep_gits_own_error_text(world):
    with pytest.raises(_git.GitError, match="Not a valid object name"):
        _git.merge_base(world.work, "no-such-ref", "HEAD")
    with pytest.raises(_git.GitError, match="Not a valid object name"):
        _git.is_ancestor(world.work, "no-such-ref", "HEAD")


def test_merge_base_and_is_ancestor_fall_back_when_git_says_nothing(monkeypatch):
    def fake(repo, *args, input=None, check=True):
        return subprocess.CompletedProcess(["git", *args], 128, stdout=b"", stderr=b"")

    monkeypatch.setattr(_git, "git", fake)
    with pytest.raises(_git.GitError, match="^git merge-base failed$"):
        _git.merge_base(Path("."), "a", "b")
    with pytest.raises(_git.GitError, match="^git merge-base failed$"):
        _git.is_ancestor(Path("."), "a", "b")


def test_a_missing_file_is_named_with_exactly_twelve_characters_of_the_commit(world):
    store = _git.ObjectStore(world.work)
    with pytest.raises(_git.GitError) as exc:
        store.file_at(world.base, "nope.txt")
    assert str(exc.value) == f"nope.txt is not a file at {world.base[:12]}"
    with pytest.raises(fmt.ReceiptError) as exc2:
        fmt.file_set_hash(store, world.base, ["nope.txt"])
    assert str(exc2.value) == f"nope.txt is not a file at {world.base[:12]}"


# ------------------------------------------------------------------ publish

def test_a_second_attempt_goes_into_the_entrys_existing_folder(world):
    world.candidate("v1\n")
    first = world.publish(0.0)
    world.candidate("v2\n")
    second = world.publish(0.2)
    assert first.parent == second.parent and first != second
    assert json.loads(second.read_bytes())["attempt"] == 2


def test_a_branch_that_deletes_a_receipt_it_forked_with_is_refused(tmp_path):
    w = World(tmp_path, base_receipt=True)
    assert (w.work / OLD_RECEIPT).is_file()
    run(w.work, "rm", "-q", OLD_RECEIPT)
    run(w.work, "commit", "-q", "-m", "drop the old receipt")
    w.candidate("v1\n")
    with pytest.raises(PublishError, match="deletes receipts/FX1/FX1-attempt-1-aaaaaaaaaaaa.json"):
        w.publish()
    assert run(w.work, "status", "--porcelain") == ""


def test_a_failed_commit_leaves_no_receipt_even_when_the_file_is_already_gone(world, monkeypatch):
    world.candidate("v1\n")
    real = publish_mod.git

    def fake(root, *args, **kw):
        if args[0] == "commit":
            (Path(root) / args[-1]).unlink()
            raise _git.GitError("the hook said no")
        return real(root, *args, **kw)

    monkeypatch.setattr(publish_mod, "git", fake)
    with pytest.raises(PublishError, match="could not commit the receipt: the hook said no"):
        world.publish()
    assert not (world.work / "receipts").exists() or not list((world.work / "receipts").rglob("*.json"))


def _receipt_commit_refusal(world, monkeypatch, wrong: str):
    world.candidate("v1\n")
    real = publish_mod.git

    def fake(root, *args, **kw):
        if wrong == "parent" and args[0] == "rev-parse" and args[1].endswith("^"):
            return subprocess.CompletedProcess(list(args), 0, stdout=b"1" * 40 + b"\n", stderr=b"")
        if wrong == "files" and args[0] == "diff-tree":
            return subprocess.CompletedProcess(list(args), 0, stdout=b"A\0other.txt\0", stderr=b"")
        return real(root, *args, **kw)

    monkeypatch.setattr(publish_mod, "git", fake)
    with pytest.raises(PublishError) as exc:
        world.publish()
    return str(exc.value), run(world.work, "rev-parse", "HEAD").strip()


@pytest.mark.parametrize("wrong", ["parent", "files"])
def test_a_receipt_commit_that_is_not_one_added_file_on_the_candidate_is_refused(world, monkeypatch, wrong):
    message, head = _receipt_commit_refusal(world, monkeypatch, wrong)
    assert message == f"the receipt commit {head[:12]} is not exactly one added file on the candidate"


# ------------------------------------------------------------------ verify

def test_reordered_seeds_are_a_problem_even_though_they_are_all_ints(world):
    world.candidate("v1\n")
    path = world.publish()
    assert world.verify(path).ok
    tamper(path, lambda r: r.__setitem__("seeds", list(reversed(r["seeds"]))))
    problems = world.verify(path).problems
    assert any(p.startswith("seeds are ") for p in problems), problems


def test_a_wrong_tree_hash_is_named_for_each_arm(world):
    world.candidate("v1\n")
    path = world.publish()
    tamper(path, lambda r: r["candidate"].__setitem__("sha256", "0" * 64))
    problems = world.verify(path).problems
    assert any(p.startswith("candidate.sha256 is " + "0" * 64 + ", the tree of ") for p in problems), problems
    assert not any("baseline.sha256" in p for p in problems)
    path2 = world.publish(0.2) if False else None  # noqa: F841
    tamper(path, lambda r: (r["candidate"].__setitem__("sha256", r["baseline"]["sha256"]),
                            r["baseline"].__setitem__("sha256", "1" * 64)))
    problems = world.verify(path).problems
    assert any(p.startswith("baseline.sha256 is " + "1" * 64 + ", the tree of ") for p in problems), problems


def test_a_commit_that_is_not_in_the_clone_gets_no_tree_hash_line(world):
    world.candidate("v1\n")
    path = world.publish()
    tamper(path, lambda r: r["candidate"].__setitem__("commit", "2" * 40))
    problems = world.verify(path).problems
    assert any("candidate commit " + "2" * 40 + " is not in this clone" in p for p in problems), problems
    assert not any("hashes to" in p for p in problems), problems
    assert not any("after the accepted candidate" in p for p in problems), problems


def test_nothing_is_said_about_code_after_a_candidate_that_is_not_in_the_history(world):
    world.candidate("v1\n")
    path = world.publish()
    tree = run(world.work, "rev-parse", f"{world.base}^{{tree}}").strip()
    side = run(world.work, "commit-tree", tree, "-p", world.base, "-m", "side").strip()
    tamper(path, lambda r: r["candidate"].__setitem__("commit", side))
    problems = world.verify(path).problems
    assert any("is not HEAD or an ancestor of it" in p for p in problems), problems
    assert not any("after the accepted candidate" in p for p in problems), problems


def _code_after_accepted(world, count: int) -> list[str]:
    world.candidate("v1\n")
    path = world.publish()
    for i in range(count):
        (world.work / f"extra{i}.py").write_text("x = 1\n")
    run(world.work, "add", "-A")
    run(world.work, "commit", "-q", "-m", "code after the receipt")
    return world.verify(path).problems


def test_six_changed_files_after_the_candidate_show_five_and_one_more(world):
    problems = _code_after_accepted(world, 6)
    line = next(p for p in problems if "after the accepted candidate" in p)
    assert "extra4.py and 1 more;" in line and "extra5.py," not in line, line


def test_five_changed_files_after_the_candidate_are_all_shown(world):
    problems = _code_after_accepted(world, 5)
    line = next(p for p in problems if "after the accepted candidate" in p)
    assert "extra4.py;" in line and "more" not in line.split("changes", 1)[1].split(";")[0], line


def test_the_twelve_character_commit_names_in_messages(world):
    problems = _code_after_accepted(world, 1)
    line = next(p for p in problems if "after the accepted candidate" in p)
    assert re.match(r"^commit [0-9a-f]{12} after the accepted candidate [0-9a-f]{12} changes ", line), line
