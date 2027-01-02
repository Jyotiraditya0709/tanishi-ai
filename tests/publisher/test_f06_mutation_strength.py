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
import runpy
import shutil
import subprocess
import sys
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


def check_every_annotation() -> None:
    """Every annotation of the publisher's modules evaluates (a mutated ``|`` makes one raise)."""
    for mod in MODULES:
        for label, obj in _callables(mod):
            typing.get_type_hints(obj), label


@pytest.fixture
def world(tmp_path):
    check_every_annotation()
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
# One accepted receipt is published once for the module; each test works on its own copy of that checkout, so the
# tests stay small (the check judges a mutant with the fastest tests that run its line).

@pytest.fixture(scope="module")
def published(tmp_path_factory):
    with pytest.MonkeyPatch.context() as mp:
        home = tmp_path_factory.mktemp("home")
        mp.setenv("HOME", str(home))
        mp.setenv("TANISHI_HOME", str(home / ".tanishi"))
        mp.setenv("GIT_CONFIG_GLOBAL", os.devnull)
        mp.setenv("GIT_CONFIG_NOSYSTEM", "1")
        for who in ("AUTHOR", "COMMITTER"):
            mp.setenv(f"GIT_{who}_NAME", "Test")
            mp.setenv(f"GIT_{who}_EMAIL", "test@example.invalid")
        root = tmp_path_factory.mktemp("published")
        w = World(root)
        w.candidate("v1\n")
        receipt = w.publish(0.2)
        return root, receipt.relative_to(w.work)


class Copy:
    def __init__(self, published, tmp: Path) -> None:
        root, rel = published
        shutil.copytree(root, tmp / "c", symlinks=True)
        self.work = tmp / "c" / "work"
        self.path = self.work / rel
        self.base = run(self.work, "rev-parse", "origin/main").strip()

    def verify(self):
        return verify(self.path, repo=self.work, base="origin/main")


@pytest.fixture
def copy(published, tmp_path):
    check_every_annotation()
    return Copy(published, tmp_path)


def test_the_published_receipt_verifies(copy):
    assert copy.verify().ok


def test_reordered_seeds_are_a_problem_even_though_they_are_all_ints(copy):
    tamper(copy.path, lambda r: r.__setitem__("seeds", list(reversed(r["seeds"]))))
    problems = copy.verify().problems
    assert any(p.startswith("seeds are ") for p in problems), problems


def test_a_wrong_tree_hash_is_named_for_each_arm(copy):
    def both(r):
        r["candidate"]["sha256"] = "0" * 64
        r["baseline"]["sha256"] = "1" * 64

    tamper(copy.path, both)
    problems = copy.verify().problems
    assert any(p.startswith("candidate.sha256 is " + "0" * 64 + ", the tree of ") for p in problems), problems
    assert any(p.startswith("baseline.sha256 is " + "1" * 64 + ", the tree of ") for p in problems), problems


def test_nothing_is_said_about_code_after_a_candidate_that_is_not_in_the_history(copy):
    tree = run(copy.work, "rev-parse", f"{copy.base}^{{tree}}").strip()
    side = run(copy.work, "commit-tree", tree, "-p", copy.base, "-m", "side").strip()
    tamper(copy.path, lambda r: r["candidate"].__setitem__("commit", side))
    problems = copy.verify().problems
    assert any("is not HEAD or an ancestor of it" in p for p in problems), problems
    assert not any("after the accepted candidate" in p for p in problems), problems


def test_five_then_six_changed_files_after_the_candidate(copy):
    for n in (5, 6):
        for i in range(n):
            (copy.work / f"x{n}_{i}.py").write_text("x = 1\n")
        run(copy.work, "add", "-A")
        run(copy.work, "commit", "-q", "-m", f"{n} files after the receipt")
    lines = [p for p in copy.verify().problems if "after the accepted candidate" in p]
    assert len(lines) == 2, lines
    six, five = sorted(lines, key=lambda line: "x6_0" not in line)
    assert re.match(r"^commit [0-9a-f]{12} after the accepted candidate [0-9a-f]{12} changes ", five), five
    assert "x5_4.py;" in five and "more" not in five.split(";")[0], five
    assert "x6_4.py and 1 more;" in six and "x6_5.py," not in six, six


def test_a_tampered_exam_hash_is_named(copy):
    tamper(copy.path, lambda r: r["exam"].__setitem__("sha256", "0" * 64))
    problems = copy.verify().problems
    assert any(p.startswith("exam.sha256 is " + "0" * 64 + ", recomputed at the base ref it is ") for p in problems), problems


def test_a_score_that_is_not_a_number_is_named_even_when_the_other_is(copy):
    tamper(copy.path, lambda r: r["per_seed"][0].__setitem__("candidate", "bad"))
    problems = copy.verify().problems
    assert any("per_seed[0] scores must be finite JSON numbers, got" in p for p in problems), problems


def test_each_verdict_difference_is_reported_on_its_own(copy):
    def change(r):
        v = r["verdict"]
        keys = sorted(v)
        del v[keys[0]]
        v["zzz"] = 1
        r["verdict"]["real"] = 1 if v.get("real") is True else v.get("real")
        v[keys[-1] if keys[-1] != "zzz" else keys[-2]] = 12345.5

    r0 = json.loads(copy.path.read_bytes())
    keys = sorted(r0["verdict"])
    assert "real" in keys and keys[0] != "real"
    tamper(copy.path, change)
    problems = copy.verify().problems
    assert f"verdict has no {keys[0]} field" in problems
    assert "verdict has a field 'zzz' the gate does not give" in problems
    assert any(p.startswith("verdict.real is 1, the base ref's gate gives") for p in problems), problems
    other = keys[-1]
    assert any(p.startswith(f"verdict.{other} is 12345.5, ") for p in problems), problems


# ------------------------------------------------------------------ the functions behind the signatures, called

def test_cli_main_runs_and_is_annotated(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli_mod.main(["verify", "missing.json"]) == 1
    assert capsys.readouterr().out.startswith("FAIL missing.json")
    assert type(None) in typing.get_args(typing.get_type_hints(cli_mod.main)["argv"])


def test_running_the_package_as_a_script_exits_with_the_code_main_returns(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["publisher", "verify", "missing.json"])
    monkeypatch.delitem(sys.modules, "tanishi.publisher.__main__", raising=False)
    with pytest.raises(SystemExit) as stop:
        runpy.run_module("tanishi.publisher", run_name="__main__")
    assert stop.value.code == 1
    assert capsys.readouterr().out.startswith("FAIL missing.json")
    check_every_annotation()


def test_resolve_base_reads_root_refs_and_full_ref_names(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    run(repo, "init", "-q", "-b", "main")
    (repo / "f").write_text("x\n")
    run(repo, "add", "-A")
    run(repo, "commit", "-q", "-m", "one")
    oid = run(repo, "rev-parse", "HEAD").strip()
    (repo / ".git" / "ORIG_HEAD").write_text(oid + "\n")
    assert _git.resolve_base(repo, "ORIG_HEAD") == ("ORIG_HEAD", oid)
    with pytest.raises(_git.GitError, match="does not name a commit"):
        _git.resolve_base(repo, "FETCH_HEAD")
    assert _git.resolve_base(repo, "main") == ("refs/heads/main", oid)
    assert _git.resolve_base(repo, "refs/heads/main") == ("refs/heads/main", oid)
    assert _git.resolve_base(repo, oid) == (oid, oid)
    with pytest.raises(_git.GitError, match="there is no ref refs/heads/nope"):
        _git.resolve_base(repo, "refs/heads/nope")
    with pytest.raises(_git.GitError):
        _git.resolve_base(tmp_path, "refs/heads/main")
    assert _git._full_ref_commit(repo, "refs/heads/nope") is None
    check_every_annotation()


def test_git_helpers_run_outside_a_repository_and_are_annotated(tmp_path):
    proc = _git.git(tmp_path, "--version", input=None, check=False)
    assert proc.returncode == 0
    assert type(None) in typing.get_args(typing.get_type_hints(_git.git)["input"])
    assert _git._full_ref_commit(tmp_path, "refs/heads/nope") is None
    assert type(None) in typing.get_args(typing.get_type_hints(_git._full_ref_commit)["return"])
    with pytest.raises(_git.GitError):
        _git.merge_base(tmp_path, "a", "b")
    assert type(None) in typing.get_args(typing.get_type_hints(_git.merge_base)["return"])


def test_verify_and_publish_refuse_a_folder_that_is_no_checkout(tmp_path):
    result = verify("missing.json", repo=tmp_path)
    assert not result.ok and result.data is None
    with pytest.raises(PublishError, match="is not a git working tree"):
        publish(repo=tmp_path, entry="FX1", model=MODEL, run_fn=lambda arm, seed: 0.0)
    assert set(typing.get_args(typing.get_type_hints(verify)["receipt_path"])) == {str, Path}
    assert set(typing.get_args(typing.get_type_hints(verify)["repo"])) == {str, Path}
    assert set(typing.get_args(typing.get_type_hints(publish)["repo"])) == {str, Path}
    kw = inspect.Parameter.KEYWORD_ONLY
    assert inspect.signature(verify).parameters["repo"].kind is kw
    with pytest.raises(TypeError):
        verify("missing.json", ".")  # type: ignore[misc]
    with pytest.raises(TypeError):
        rerun_mod.rerun("missing.json", lambda a, s: 0.0)  # type: ignore[misc]


def test_recorder_get_and_next_attempt_and_entry_history_are_called_and_annotated(tmp_path):
    rec = publish_mod._Recorder(lambda arm, seed: 1, ("a", "b"), [1])
    assert rec("a", 1) == 1 and rec.get("a", 1) == 1
    assert set(typing.get_args(typing.get_type_hints(publish_mod._Recorder.get)["return"])) == {int, float}
    with pytest.raises(_git.GitError):
        publish_mod._next_attempt(_git.ObjectStore(tmp_path), "a" * 40, "b" * 40, "FX1")
    assert fmt.entry_history({}, {}, "FX1", fork=None) == []
    assert type(None) in typing.get_args(typing.get_type_hints(fmt.entry_history)["fork"])
    assert inspect.signature(fmt.entry_history).parameters["fork"].kind is inspect.Parameter.KEYWORD_ONLY
    with pytest.raises(TypeError):
        fmt.entry_history({}, {}, "FX1", {})  # type: ignore[misc]


def test_the_base_gate_loads_through_the_import_guard(tmp_path):
    repo = tmp_path / "g"
    (repo / "tanishi" / "observability").mkdir(parents=True)
    shutil.copyfile(REPO_ROOT / GATE[0], repo / GATE[0])
    run(repo, "init", "-q", "-b", "main")
    run(repo, "add", "-A")
    run(repo, "commit", "-q", "-m", "gate")
    gate = fmt.base_gate(_git.ObjectStore(repo), run(repo, "rev-parse", "HEAD").strip())
    assert callable(gate.is_real_gain)
    assert inspect.signature(fmt._guarded_import).parameters["level"].default == 0
    assert fmt._guarded_import("json").__name__ == "json"
    with pytest.raises(ImportError):
        fmt._guarded_import("tanishi.core_state")
    with pytest.raises(ImportError):
        fmt._guarded_import("json", level=1)
    with pytest.raises(ImportError):
        fmt._guarded_import("json", None, None, (), -1)


def test_rerun_and_ollama_digest_are_called_and_annotated(tmp_path):
    again = rerun_mod.rerun("missing.json", run_fn=lambda arm, seed: 0.0, repo=tmp_path)
    assert not again.ok and again.problems[0].startswith("the receipt does not verify")
    hints = typing.get_type_hints(rerun_mod.rerun)
    assert set(typing.get_args(hints["receipt_path"])) == {str, Path}
    assert set(typing.get_args(hints["repo"])) == {str, Path}
    with pytest.raises(ValueError, match="non-local Ollama"):
        rerun_mod.ollama_digest("gemma3:4b", base_url="http://example.invalid:11434")
    assert type(None) in typing.get_args(typing.get_type_hints(rerun_mod.ollama_digest)["base_url"])
    ret = typing.get_type_hints(publish_mod._next_attempt)["return"]
    assert typing.get_args(ret)[0] is int and type(None) in typing.get_args(typing.get_args(ret)[1])


def test_next_attempt_refuses_a_receipt_the_branch_deleted_since_it_forked(tmp_path):
    repo = tmp_path / "h"
    (repo / "receipts" / "FX1").mkdir(parents=True)
    run(repo, "init", "-q", "-b", "main")
    old = repo / OLD_RECEIPT
    old.write_text(json.dumps({"entry": "FX1", "attempt": 1, "previous": None}))
    run(repo, "add", "-A")
    run(repo, "commit", "-q", "-m", "base with a receipt")
    base = run(repo, "rev-parse", "HEAD").strip()
    store = _git.ObjectStore(repo)
    # Kept: the next attempt is 2 and it chains to the old receipt's hash.
    attempt, previous = publish_mod._next_attempt(store, base, base, "FX1")
    assert (attempt, previous) == (2, fmt.sha256_bytes(old.read_bytes()))
    run(repo, "checkout", "-q", "-b", "branch")
    run(repo, "rm", "-q", OLD_RECEIPT)
    run(repo, "commit", "-q", "-m", "drop it")
    head = run(repo, "rev-parse", "HEAD").strip()
    with pytest.raises(fmt.ReceiptError, match="the branch deletes receipts/FX1/FX1-attempt-1-aaaaaaaaaaaa.json"):
        publish_mod._next_attempt(_git.ObjectStore(repo), head, base, "FX1")
