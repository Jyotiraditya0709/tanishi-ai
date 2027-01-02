"""F10 rehearsal: fast, direct tests for the details of tanishi/rehearsal (F09 rule 3).

Nothing here starts the Arena, a sandbox or a model server. The turn itself runs against a throwaway git clone with
a fake judge child process (`_run_judge`), a fake model digest and a fake loopback backend. Everything else in the
turn is real: F03's intake and gates, F06's receipt format and base-gate verdict, the event log and git.
"""
from __future__ import annotations

import dataclasses
import importlib
import importlib.util
import inspect
import io
import json
import os
import shutil
import subprocess
import sys
import typing
from pathlib import Path

import pytest

from tanishi.core_state import events
from tanishi.publisher import receipt as fmt
from tanishi.publisher.verify import verify

turn_mod = importlib.import_module("tanishi.rehearsal.turn")
cli_mod = importlib.import_module("tanishi.rehearsal.cli")
step_mod = importlib.import_module("tanishi.rehearsal.judge_step")
pkg_mod = importlib.import_module("tanishi.rehearsal")
judge_mod = importlib.import_module("tanishi.arena.judge")

REPO_ROOT = Path(__file__).resolve().parents[2]
DIGEST = "sha256:" + "ab" * 32
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_CONFIG_NOSYSTEM": "1"}
Usage, Failed = turn_mod.UsageError, turn_mod.RehearsalError


def cfg(name="c", system="sys", model="gemma3:4b", **options):
    return {"name": name, "model": model, "system": system, "options": options or {"temperature": 0.5}}


def write_cfg(path: Path, **kw) -> Path:
    path.write_text(json.dumps(cfg(**kw)))
    return path


def git(cwd, *args, check=True):
    p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=check)
    return p.stdout.strip()


# ------------------------------------------------------------------------------------------------- annotations


def test_annotations_resolve_to_the_documented_types():
    hints = typing.get_type_hints(turn_mod.parse_seeds)
    assert hints == {"text": str | None, "return": list[int]}
    hints = typing.get_type_hints(turn_mod.run_turn)
    pathlike = str | os.PathLike
    assert hints["repo"] == pathlike and hints["need"] == pathlike
    assert hints["heldout"] == pathlike and hints["baseline"] == pathlike
    assert hints["controls"] == typing.Sequence[pathlike] or hints["controls"] == turn_mod.Sequence[pathlike]
    assert hints["seeds"] == turn_mod.Sequence[int] | None
    assert hints["max_candidates"] is int and hints["model"] is str and hints["return"] is turn_mod.TurnResult
    assert typing.get_type_hints(step_mod.main)["argv"] == turn_mod.Sequence[str] | None
    assert typing.get_type_hints(cli_mod.main)["argv"] == turn_mod.Sequence[str] | None
    sig = inspect.signature(turn_mod.run_turn)
    assert [p.kind for p in sig.parameters.values()][:8] == [inspect.Parameter.KEYWORD_ONLY] * 8
    assert sig.parameters["controls"].default == () and sig.parameters["seeds"].default is None
    assert sig.parameters["max_candidates"].default == 1 and sig.parameters["model"].default == "gemma3:4b"


def test_the_judge_hook_the_rehearsal_relies_on_is_annotated_as_a_callable_or_none():
    copy = _fresh_copy(judge_mod)
    expected = "Callable[[str, int, runner.RunResult], None] | None"
    assert copy.judge.__annotations__["on_run"] == expected
    assert judge_mod.judge.__annotations__["on_run"] == expected
    assert inspect.signature(judge_mod.judge).parameters["on_run"].annotation == expected


def test_constants():
    t = turn_mod
    assert (t.KIND, t.ACTOR, t.STAGE_EVENT) == ("rehearsal", "rehearsal", "rehearsal_stage")
    assert t.STAGES == ("need", "exam", "build", "judge", "receipt", "publish")
    assert t.DEFAULT_SEEDS == (11, 12, 13, 14, 15) and t.DEFAULT_MODEL == "gemma3:4b"
    assert (t.DEFAULT_MAX_CANDIDATES, t.MAX_CANDIDATES, t.ENDPOINT) == (1, 4, "/api/chat")
    assert (t.BASE_BRANCH, t.BASE_REF, t.README_PATH) == ("main", "origin/main", "rehearsal/README.md")
    assert t.JUDGE_TIMEOUT_S == 1800
    assert pkg_mod.__all__ == ["DEFAULT_SEEDS", "RehearsalError", "TurnResult", "run_turn"]
    assert t.README.startswith("REHEARSAL\n\n# Rehearsal turns of the loop\n")
    assert issubclass(Failed, RuntimeError) and issubclass(Usage, ValueError)


def _fresh_copy(module):
    """Run the module's source again, as a second copy under another name, so its module-level lines run inside
    the test (the harness only selects tests that run a changed line). Nothing global is touched."""
    name = "_f10_copy_" + module.__name__.rsplit(".", 1)[-1]
    spec = importlib.util.spec_from_file_location(name, module.__file__)
    copy = importlib.util.module_from_spec(spec)
    sys.modules[name] = copy
    try:
        spec.loader.exec_module(copy)
    finally:
        sys.modules.pop(name, None)
    return copy


def test_a_fresh_copy_of_the_module_has_the_same_run_turn_annotations_and_frozen_records():
    copy = _fresh_copy(turn_mod)
    hints = typing.get_type_hints(copy.run_turn)
    assert hints["controls"] == copy.Sequence[str | os.PathLike] and hints["seeds"] == copy.Sequence[int] | None
    assert hints["repo"] == str | os.PathLike and hints["return"] is copy.TurnResult
    result = copy.TurnResult("t", "n", "e", "b", "tt", [])
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.turn_id = "x"
    cand = copy.Candidate("n", b"x", None, True)
    with pytest.raises(dataclasses.FrozenInstanceError):
        cand.name = "y"
    assert result == copy.TurnResult("t", "n", "e", "b", "tt", []) and hash(cand) == hash(copy.Candidate("n", b"x", None, True))


def test_turn_result_as_dict_is_the_cli_json():
    r = turn_mod.TurnResult("t", "n", "e", "b", "tt", ["r1", "r2"])
    assert r.as_dict() == {"turn_id": "t", "need_id": "n", "entry": "e", "branch": "b", "turn": "tt",
                           "receipts": ["r1", "r2"]}
    assert isinstance(r.as_dict()["receipts"], list) and r.as_dict()["receipts"] is not r.receipts
    cand = turn_mod.Candidate("n", b"x", None, True)
    assert cand.commit == ""


# ------------------------------------------------------------------------------------------------------ seeds


def test_parse_seeds_default_and_values():
    assert turn_mod.parse_seeds(None) == [11, 12, 13, 14, 15]
    assert turn_mod.parse_seeds("5,4,3,2,1") == [5, 4, 3, 2, 1]
    assert turn_mod.parse_seeds("0,1,2,3,4") == [0, 1, 2, 3, 4]
    top = judge_mod.SEED_LIMIT - 1
    assert turn_mod.parse_seeds(f"{top},1,2,3,4") == [top, 1, 2, 3, 4]


@pytest.mark.parametrize("text", ["1,2,3,4,x", "1,2,3,4,", "1,2,3,4,1.5", ""])
def test_parse_seeds_not_numbers(text):
    with pytest.raises(Usage, match="comma-separated whole numbers, got"):
        turn_mod.parse_seeds(text)


def test_parse_seeds_message_repeats_the_text():
    with pytest.raises(Usage) as e:
        turn_mod.parse_seeds("a,b")
    assert str(e.value) == "--seeds must be comma-separated whole numbers, got 'a,b'"


def test_parse_seeds_range_is_zero_to_limit_exclusive():
    with pytest.raises(Usage) as e:
        turn_mod.parse_seeds(f"{judge_mod.SEED_LIMIT},1,2,3,4")
    assert str(e.value) == f"every seed must be from 0 to {judge_mod.SEED_LIMIT - 1}"
    with pytest.raises(Usage, match="every seed must be from 0 to"):
        turn_mod.parse_seeds("-1,1,2,3,4")


def test_parse_seeds_repeat_and_minimum():
    with pytest.raises(Usage) as e:
        turn_mod.parse_seeds("1,2,3,4,4")
    assert str(e.value) == "a seed is repeated"
    with pytest.raises(Usage) as e:
        turn_mod.parse_seeds("1,2,3,4")
    assert str(e.value) == "the gate needs at least 5 distinct seeds, got 4"
    assert turn_mod.parse_seeds("1,2,3,4,5") == [1, 2, 3, 4, 5]  # exactly the minimum is enough


# ---------------------------------------------------------------------------------------------- the build stage


def test_propose_first_candidate_adds_the_brief_to_the_system_text():
    base = turn_mod.parse_config(json.dumps(cfg(system="Be brief.  \n", temperature=0.7, num_predict=16)).encode())
    out = turn_mod.propose(" Add numbers ", [" one ", "two"], base, 1)
    brief = "The need: Add numbers. Acceptance criteria: one; two."
    assert out == [{"name": "built-1", "model": "gemma3:4b", "system": "Be brief.\n\n" + brief,
                    "options": {"temperature": 0.7, "num_predict": 16}}]
    assert out[0]["options"] is not base.options


def test_propose_blank_system_is_just_the_brief_and_temperatures_cycle():
    base = turn_mod.parse_config(json.dumps(cfg(system="  ", temperature=0.7)).encode())
    out = turn_mod.propose("T", ["c"], base, 5)
    assert [o["name"] for o in out] == [f"built-{k}" for k in range(1, 6)]
    assert all(o["system"] == "The need: T. Acceptance criteria: c." for o in out)
    assert [o["options"]["temperature"] for o in out] == [0.7, 0.0, 0.3, 1.0, 0.7]
    assert all(o["model"] == "gemma3:4b" for o in out)
    assert turn_mod.propose("T", ["c"], base, 0) == []


def test_propose_adds_temperature_only_when_the_slot_has_one():
    base = turn_mod.parse_config(json.dumps({"name": "b", "model": "gemma3:4b", "system": "s", "options": {}}).encode())
    out = turn_mod.propose("T", ["c"], base, 4)
    assert [o["options"] for o in out] == [{}, {"temperature": 0.0}, {"temperature": 0.3}, {"temperature": 1.0}]


def test_config_bytes_and_json_bytes_format():
    assert turn_mod._config_bytes({"a": "é", "b": [1]}) == b'{\n  "a": "\xc3\xa9",\n  "b": [\n    1\n  ]\n}\n'
    assert turn_mod._json_bytes({"a": "é"}) == b'{\n  "a": "\xc3\xa9"\n}\n'
    with pytest.raises(ValueError):
        turn_mod._json_bytes({"a": float("nan")})


# ----------------------------------------------------------------------------------------------------- inputs


def test_read_need_accepts_and_returns_copies(tmp_path):
    p = tmp_path / "n.json"
    p.write_text(json.dumps({"title": "T", "criteria": ["a", "b"]}))
    assert turn_mod._read_need(p) == ("T", ["a", "b"])


@pytest.mark.parametrize("body", ["not json", "[]", '{"title": 1, "criteria": []}', '{"title": "T"}',
                                  '{"criteria": ["a"]}', '{"title": "T", "criteria": "a"}'])
def test_read_need_shape(tmp_path, body):
    p = tmp_path / "n.json"
    p.write_text(body)
    with pytest.raises(Usage):
        turn_mod._read_need(p)


def test_read_need_messages(tmp_path):
    p = tmp_path / "n.json"
    p.write_text("{oops")
    with pytest.raises(Usage, match=f"--need {p} is not a JSON file: "):
        turn_mod._read_need(p)
    with pytest.raises(Usage, match="is not a JSON file"):
        turn_mod._read_need(tmp_path / "missing.json")
    p.write_bytes(b"\xff\xfe")
    with pytest.raises(Usage, match="is not a JSON file"):
        turn_mod._read_need(p)
    p.write_text("[]")
    with pytest.raises(Usage) as e:
        turn_mod._read_need(p)
    assert str(e.value) == '--need must be {"title": str, "criteria": [str, ...]}'


def test_read_need_text_rules(tmp_path):
    p = tmp_path / "n.json"

    def need(title="T", criteria=("a",)):
        p.write_text(json.dumps({"title": title, "criteria": list(criteria)}))
        return p

    with pytest.raises(Usage, match=r"^--need: a need needs at least one acceptance criterion$"):
        turn_mod._read_need(need(criteria=()))
    with pytest.raises(Usage, match=r"^--need: the title is blank$"):
        turn_mod._read_need(need(title="  "))
    with pytest.raises(Usage, match=r"^--need: criterion 2 is blank$"):
        turn_mod._read_need(need(criteria=("a", " ")))
    with pytest.raises(Usage, match=r"^--need: criterion 1 must be text$"):
        turn_mod._read_need(need(criteria=(5,)))
    n = turn_mod.need_records.MAX_CRITERIA
    assert turn_mod._read_need(need(criteria=["c"] * n))[1] == ["c"] * n
    with pytest.raises(Usage, match=rf"^--need: at most {n} criteria per need$"):
        turn_mod._read_need(need(criteria=["c"] * (n + 1)))


def test_read_config(tmp_path):
    p = write_cfg(tmp_path / "c.json", name="x")
    data, c = turn_mod._read_config(p, "--baseline", "gemma3:4b")
    assert data == p.read_bytes() and c.name == "x" and c.model == "gemma3:4b"
    with pytest.raises(Usage) as e:
        turn_mod._read_config(tmp_path / "none.json", "--baseline", "gemma3:4b")
    assert str(e.value) == f"--baseline {tmp_path / 'none.json'} cannot be read: No such file or directory"
    bad = tmp_path / "bad.json"
    bad.write_text("[]")
    with pytest.raises(Usage, match=rf"^--control 1 {bad} is not a candidate config: "):
        turn_mod._read_config(bad, "--control 1", "gemma3:4b")
    with pytest.raises(Usage) as e:
        turn_mod._read_config(p, "--baseline", "other:1b")
    assert str(e.value) == (f"--baseline {p} names model 'gemma3:4b', but the turn's model is 'other:1b'; the "
                            "receipts record one model")


def _task_file(d: Path, name: str, tier="heldout"):
    (d / "tasks").mkdir(parents=True, exist_ok=True)
    (d / "tasks" / name).write_text(f"id: {name[:-5]}\nfamily: f\ntier: {tier}\nprompt: hi\n"
                                    "verifier: json.loads\ntimeout_s: 5\ntags: []\n")


def test_load_tasks(tmp_path):
    with pytest.raises(Usage) as e:
        turn_mod._load_tasks(tmp_path)
    assert str(e.value) == f"--heldout {tmp_path} has no tasks/*.yaml"
    _task_file(tmp_path, "b.yaml")
    _task_file(tmp_path, "a.yaml")
    (tmp_path / "tasks" / "skip.txt").write_text("x")
    assert [t.id for t in turn_mod._load_tasks(tmp_path)] == ["a", "b"]
    _task_file(tmp_path, "c.yaml", tier="public")
    with pytest.raises(Usage) as e:
        turn_mod._load_tasks(tmp_path)
    assert str(e.value) == "every --heldout task must be tier: heldout"
    (tmp_path / "tasks" / "c.yaml").write_text("{{{ not yaml")
    with pytest.raises(Usage) as e:
        turn_mod._load_tasks(tmp_path)
    assert str(e.value).startswith("--heldout task c.yaml cannot be loaded (") and str(e.value).endswith(")")


# ------------------------------------------------------------------------------------------------------- git


@pytest.fixture
def gitenv(monkeypatch):
    for k, v in GIT_ENV.items():
        monkeypatch.setenv(k, v)


def test_git_env_and_git_wrapper(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "1")
    monkeypatch.setenv("LC_ALL", "de_DE")
    env = turn_mod._git_env()
    assert env["GIT_TERMINAL_PROMPT"] == "0" and env["LC_ALL"] == "C"
    assert env["PATH"] == os.environ["PATH"]
    env["X"] = "1"
    assert "X" not in turn_mod._git_env()
    assert turn_mod._git(tmp_path, "rev-parse", "--is-inside-work-tree", check=False) == ""
    with pytest.raises(Failed) as e:
        turn_mod._git(tmp_path, "log", "-1", "--zzz")
    assert str(e.value).startswith("git log -1 failed (")
    assert "fatal" in str(e.value) or "unrecognized" in str(e.value) or "does not have any commits" in str(e.value)
    assert turn_mod._git(tmp_path, "init", "-q", "-b", "main") == ""
    (tmp_path / "f").write_text("a\n")
    assert turn_mod._git(tmp_path, "status", "--porcelain", "--untracked-files=all") == "?? f"  # stripped output


def test_git_error_text_is_clipped_to_800_chars(tmp_path, monkeypatch):
    class P:
        returncode = 3
        stderr = b"e" * 2000 + b"\xff"
        stdout = b""

    monkeypatch.setattr(turn_mod.subprocess, "run", lambda *a, **k: P())
    with pytest.raises(Failed) as e:
        turn_mod._git(tmp_path, "one", "two", "three")
    assert str(e.value) == "git one two failed (3): " + "e" * 800


def test_git_passes_timeout_and_repo(tmp_path, monkeypatch):
    seen = {}

    def fake(cmd, **kw):
        seen.update(cmd=cmd, **kw)

        class P:
            returncode = 0
            stderr = b""
            stdout = b"  out \n"

        return P()

    monkeypatch.setattr(turn_mod.subprocess, "run", fake)
    assert turn_mod._git(tmp_path, "a", "b") == "out"
    assert seen["cmd"] == ["git", "-C", str(tmp_path), "a", "b"] and seen["timeout"] == 300
    assert seen["capture_output"] is True and seen["check"] is False and seen["env"]["LC_ALL"] == "C"
    assert turn_mod._git_blob(tmp_path, "abc", "p/q") == b"  out \n"
    assert seen["cmd"] == ["git", "-C", str(tmp_path), "cat-file", "blob", "abc:p/q"] and seen["timeout"] == 60


def test_git_blob(tmp_path, gitenv):
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "f").write_bytes(b"  raw \n\n")
    git(tmp_path, "add", "f")
    git(tmp_path, "commit", "-q", "-m", "x")
    head = git(tmp_path, "rev-parse", "HEAD")
    assert turn_mod._git_blob(tmp_path, head, "f") == b"  raw \n\n"
    with pytest.raises(Failed) as e:
        turn_mod._git_blob(tmp_path, head, "nope")
    assert str(e.value) == f"git cannot read nope at {head[:12]}"


def test_commit_adds_ignored_files_and_returns_head(tmp_path, gitenv):
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / ".gitignore").write_text("*.log\n")
    (tmp_path / "a.log").write_text("x")
    (tmp_path / "other").write_text("y")
    head = turn_mod._commit(tmp_path, "subject\n\nbody\n", ["a.log"])
    assert head == git(tmp_path, "rev-parse", "HEAD") and len(head) == 40
    assert git(tmp_path, "show", "--name-only", "--format=%B", "HEAD").splitlines()[0] == "subject"
    assert git(tmp_path, "ls-tree", "-r", "--name-only", "HEAD") == "a.log"


def test_check_repo(tmp_path, gitenv):
    with pytest.raises(Usage) as e:
        turn_mod._check_repo(tmp_path / "missing")
    assert str(e.value) == f"--repo {tmp_path / 'missing'} is not a git clone"
    repo = tmp_path / "r"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "f").write_text("a")
    git(repo, "add", "f")
    git(repo, "commit", "-q", "-m", "x")
    sub = repo / "sub"
    sub.mkdir()
    with pytest.raises(Usage) as e:
        turn_mod._check_repo(sub)
    assert str(e.value) == f"--repo must be the root of a clone; {sub} is inside {repo.resolve()}"
    with pytest.raises(Usage) as e:
        turn_mod._check_repo(repo)
    assert str(e.value) == "--repo must have an origin remote"
    git(repo, "remote", "add", "origin", str(tmp_path))
    turn_mod._check_repo(repo)
    (repo / "u").write_text("new")  # untracked files count
    with pytest.raises(Usage) as e:
        turn_mod._check_repo(repo)
    assert str(e.value) == "--repo must have a clean tree (no changes, no untracked files)"
    (repo / "u").unlink()
    (repo / "f").write_text("changed")
    with pytest.raises(Usage, match="clean tree"):
        turn_mod._check_repo(repo)
    git(repo, "checkout", "-q", "f")
    git(repo, "checkout", "-q", "-b", "other")
    with pytest.raises(Usage) as e:
        turn_mod._check_repo(repo)
    assert str(e.value) == "--repo must have main checked out"
    git(repo, "checkout", "-q", "--detach")
    with pytest.raises(Usage, match="main checked out"):
        turn_mod._check_repo(repo)


# ------------------------------------------------------------------------------------------- small helpers


def test_add_commitment(tmp_path):
    rel = turn_mod.need_heldout.COMMITMENTS_PATH
    assert turn_mod._add_commitment(tmp_path, "N1", "s1") == rel
    path = tmp_path / rel
    src = turn_mod.need_heldout.SOURCE
    assert json.loads(path.read_text()) == {"commitments": {"N1": {"source": src, "sha256": "s1"}}}
    assert path.read_text().endswith("}\n")
    turn_mod._add_commitment(tmp_path, "N2", "s2")
    data = json.loads(path.read_text())
    assert list(data["commitments"]) == ["N2", "N1"]
    assert path.read_text() == json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    with pytest.raises(Failed) as e:
        turn_mod._add_commitment(tmp_path, "N1", "s3")
    assert str(e.value) == "exam: a commitment for N1 already exists"
    path.write_text(json.dumps({"other": 1, "commitments": {"F": {"source": "git"}}}))
    turn_mod._add_commitment(tmp_path, "N3", "s3")
    data = json.loads(path.read_text())
    assert data["other"] == 1 and list(data["commitments"]) == ["N3", "F"]
    path.write_text(json.dumps({"commitments": {"é": {"source": "git"}}}, ensure_ascii=False), encoding="utf-8")
    turn_mod._add_commitment(tmp_path, "N5", "s5")
    assert "é" in path.read_text(encoding="utf-8") and "\\u00e9" not in path.read_text(encoding="utf-8")
    fresh_repo = tmp_path / "not" / "yet" / "a" / "repo"  # parents are created
    assert turn_mod._add_commitment(fresh_repo, "N1", "s1") == rel and (fresh_repo / rel).is_file()
    path.write_text("{bad")
    with pytest.raises(Failed, match=rf"^exam: {rel} is not JSON: "):
        turn_mod._add_commitment(tmp_path, "N4", "s")
    for body in ("[]", '{"commitments": []}', "{}"):
        path.write_text(body)
        with pytest.raises(Failed) as e:
            turn_mod._add_commitment(tmp_path, "N4", "s")
        assert str(e.value) == f"exam: {rel} has no commitments object"


def test_write_makes_parents_and_returns_the_relative_path(tmp_path):
    assert turn_mod._write(tmp_path, "a/b/c.bin", b"\x00x") == "a/b/c.bin"
    assert (tmp_path / "a/b/c.bin").read_bytes() == b"\x00x"
    turn_mod._write(tmp_path, "a/b/c.bin", b"y")  # parents may exist
    assert (tmp_path / "a/b/c.bin").read_bytes() == b"y"


def test_judge_env_adds_to_pythonpath_and_keeps_the_rest(monkeypatch, tmp_path):
    monkeypatch.setenv("PYTHONPATH", "/a:/b")
    monkeypatch.setenv("KEEP_ME", "1")
    env = turn_mod._judge_env(tmp_path)
    assert env["PYTHONPATH"] == f"/a:/b{os.pathsep}{tmp_path}" and env["KEEP_ME"] == "1"
    monkeypatch.delenv("PYTHONPATH")
    assert turn_mod._judge_env(tmp_path)["PYTHONPATH"] == str(tmp_path)
    monkeypatch.setenv("PYTHONPATH", "")
    assert turn_mod._judge_env(tmp_path)["PYTHONPATH"] == str(tmp_path)
    assert os.environ["PYTHONPATH"] == ""


def test_run_judge_command_and_errors(tmp_path, monkeypatch):
    seen = {}
    out = tmp_path / "out.json"

    class P:
        returncode = 0
        stderr = b""

    def fake(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        out.write_text('{"decision": {"decision": "accepted"}}')
        return P()

    monkeypatch.setattr(turn_mod.subprocess, "run", fake)
    ho = tmp_path / "ho"
    res = turn_mod._run_judge("NID", tmp_path / "b.json", tmp_path / "c.json", ho, [3, 4, 5], out, tmp_path)
    assert res == {"decision": {"decision": "accepted"}}
    assert seen["cmd"] == [sys.executable, "-m", "tanishi.rehearsal.judge_step", "--need", "NID",
                           "--baseline", str(tmp_path / "b.json"), "--candidate", str(tmp_path / "c.json"),
                           "--tasks", str(ho / "tasks"), "--seeds", "3,4,5", "--out", str(out)]
    assert seen["cwd"] == tmp_path and seen["timeout"] == 1800 and seen["check"] is False
    assert seen["capture_output"] is True and seen["env"]["PYTHONPATH"].endswith(str(ho))
    out.unlink()
    P.returncode = 1
    P.stderr = b"x" * 3000 + b"TAIL"
    with pytest.raises(Failed) as e:
        turn_mod._run_judge("N", tmp_path / "b", tmp_path / "c", ho, [1], out, tmp_path)
    assert str(e.value) == ("judge: the judge ended with exit 1 and no verdict: " + "x" * 1496 + "TAIL")
    out.unlink()
    P.returncode = 0  # exit 0 but no output file: still no verdict
    monkeypatch.setattr(turn_mod.subprocess, "run", lambda *a, **k: P())
    with pytest.raises(Failed, match="exit 0 and no verdict"):
        turn_mod._run_judge("N", tmp_path / "b", tmp_path / "c", ho, [1], out, tmp_path)


def test_require_graded():
    ok = {"runs": [{"results": [{"error": None, "failure_kind": None}, {"error": "Other", "failure_kind": "agent"}]}]}
    turn_mod._require_graded(1, ok)
    turn_mod._require_graded(1, {})
    turn_mod._require_graded(1, {"runs": None})
    turn_mod._require_graded(1, {"runs": [{"results": None}, {}]})
    for bad in ({"error": "ModelUnreachable"}, {"error": "ModelError"}, {"error": "TimeoutError"},
                {"failure_kind": "verifier"}, {"failure_kind": "infra"}):
        with pytest.raises(Failed):
            turn_mod._require_graded(1, {"runs": [{"results": [bad]}]})
    result = {"runs": [{"results": [{"error": "ModelError"}, {"failure_kind": "infra"}, {"error": "ModelError"},
                                    {"error": None}]}]}
    with pytest.raises(Failed) as e:
        turn_mod._require_graded(7, result)
    assert str(e.value) == ("judge: attempt 7 has 3 run(s) that were not graded on the merits (ModelError, infra); "
                            "a rehearsal shows no verdict for it")


def test_verdict_matches():
    gate = {"real": True, "effect": 1.0, "noise": 0.1, "threshold": 0.2, "reason": "r"}
    same = {"real": True, "effect": 1.0, "noise": 0.1, "threshold": 0.2}
    assert turn_mod._verdict_matches({"verdict": same}, gate)
    for k, v in (("real", False), ("effect", 1.5), ("noise", 0.2), ("threshold", 0.3)):
        assert not turn_mod._verdict_matches({"verdict": {**same, k: v}}, gate), k
    assert turn_mod._verdict_matches({"verdict": {**same, "reason": "other"}}, gate)  # reason is not compared
    assert not turn_mod._verdict_matches({}, gate) and not turn_mod._verdict_matches({"verdict": None}, gate)


def test_stage_emits_a_labelled_event():
    turn_mod._stage("T1", "need")
    ev = list(events.iter_events("rehearsal_stage"))[-1]
    assert ev.payload == {"turn_id": "T1", "stage": "need", "status": "done", "kind": "rehearsal"}
    assert ev.actor == "rehearsal"


def test_copy_tree(tmp_path):
    src = tmp_path / "src"
    (src / "b" / "deep").mkdir(parents=True)
    (src / "empty").mkdir()
    (src / "top.txt").write_bytes(b"\x00top")
    (src / "b" / "deep" / "f.bin").write_bytes(b"deep")
    (src / "b" / "g.txt").write_bytes(b"g")
    os.chmod(src / "top.txt", 0o400)
    dst = tmp_path / "dst"
    turn_mod._copy_tree(src, dst)
    assert (dst / "top.txt").read_bytes() == b"\x00top"
    assert (dst / "b" / "deep" / "f.bin").read_bytes() == b"deep" and (dst / "b" / "g.txt").read_bytes() == b"g"
    assert (dst / "empty").is_dir()
    assert (os.stat(dst / "top.txt").st_mode & 0o777) == 0o644
    assert (os.stat(dst / "b" / "deep" / "f.bin").st_mode & 0o777) == 0o644
    with pytest.raises(Failed) as e:
        turn_mod._copy_tree(src, dst)
    assert str(e.value) == "publish: dst already exists"
    deep = tmp_path / "no" / "such" / "parent" / "dst"  # the parents are made
    turn_mod._copy_tree(src, deep)
    assert (deep / "b" / "deep" / "f.bin").read_bytes() == b"deep" and (deep / "empty").is_dir()
    outside = tmp_path / "outside.txt"
    outside.write_text("target")
    os.symlink(outside, src / "link")  # a link is copied as a link, never followed
    linked = tmp_path / "linked"
    turn_mod._copy_tree(src, linked)
    assert (linked / "link").is_symlink() and os.readlink(linked / "link") == str(outside)


def _rows_fixture(score_b=(0.25, 0.5), score_c=(1.0, 0.5)):
    base_cfg = turn_mod.parse_config(json.dumps(cfg(name="b", system="BS", temperature=0.1)).encode())
    cand = turn_mod.Candidate("built-1", b"", turn_mod.parse_config(json.dumps(cfg(name="c", system="CS")).encode()),
                              False, "cafe")
    seeds = [7, 8]

    def run(role, seed, scores):
        return {"role": role, "seed": seed, "results": [
            {"task_id": "q1", "seed": seed, "score": scores[0], "output": f"{role}{seed}a"},
            {"task_id": "q2", "seed": seed, "score": scores[1], "output": None}]}

    runs = [run("baseline", 7, score_b), run("baseline", 8, score_b), run("candidate", 7, score_c),
            run("candidate", 8, score_c)]
    return base_cfg, cand, seeds, {"runs": runs}


def test_transcript_rows_order_and_fields():
    base_cfg, cand, seeds, result = _rows_fixture()
    prompts = {"q1": "P1", "q2": "P2"}
    rows = turn_mod._transcript_rows(3, cand, "main123", base_cfg, result, seeds, prompts, [0.375, 0.375],
                                     [0.75, 0.75])
    assert [(r["arm"], r["seed"], r["task_id"]) for r in rows] == [
        ("baseline", 7, "q1"), ("baseline", 7, "q2"), ("baseline", 8, "q1"), ("baseline", 8, "q2"),
        ("candidate", 7, "q1"), ("candidate", 7, "q2"), ("candidate", 8, "q1"), ("candidate", 8, "q2")]
    assert rows[0] == {"attempt": 3, "arm": "baseline", "commit": "main123", "task_id": "q1", "seed": 7,
                       "endpoint": "/api/chat", "model": "gemma3:4b", "system": "BS", "prompt": "P1",
                       "options": {"temperature": 0.1, "seed": 7}, "reply": "baseline7a", "score": 0.25}
    assert list(rows[0]) == ["attempt", "arm", "commit", "task_id", "seed", "endpoint", "model", "system", "prompt",
                             "options", "reply", "score"]
    assert rows[1]["reply"] == "" and rows[1]["prompt"] == "P2" and rows[1]["score"] == 0.5
    assert rows[4]["commit"] == "cafe" and rows[4]["system"] == "CS" and rows[4]["score"] == 1.0
    assert rows[4]["options"] == {"temperature": 0.5, "seed": 7}


def test_transcript_rows_refusals():
    base_cfg, cand, seeds, result = _rows_fixture()
    prompts = {"q1": "P1", "q2": "P2"}
    args = (3, cand, "m", base_cfg)

    def call(res=result, prm=prompts, b=(0.375, 0.375), c=(0.75, 0.75), sd=seeds):
        return turn_mod._transcript_rows(*args, res, sd, prm, list(b), list(c))

    assert call()
    with pytest.raises(Failed) as e:
        call(sd=[7, 9], b=(0.375, 0.375), c=(0.75, 0.75))
    assert str(e.value) == "receipt: attempt 3 has no Arena run for the baseline at seed 9"
    with pytest.raises(Failed) as e:
        call(res={"runs": result["runs"][:3]})
    assert str(e.value) == "receipt: attempt 3 has no Arena run for the candidate at seed 8"
    with pytest.raises(Failed) as e:
        call(res={})
    assert "no Arena run for the baseline at seed 7" in str(e.value)
    with pytest.raises(Failed) as e:
        call(b=(0.375, 0.5))
    assert str(e.value) == "receipt: attempt 3: the baseline's rows at seed 8 do not average to the judge's score"
    with pytest.raises(Failed) as e:
        call(c=(0.75, 0.7))
    assert str(e.value) == "receipt: attempt 3: the candidate's rows at seed 8 do not average to the judge's score"
    with pytest.raises(Failed, match="unknown task or seed"):
        call(prm={"q1": "P1"})
    import copy
    wrong_seed = copy.deepcopy(result)
    wrong_seed["runs"][0]["results"][0]["seed"] = 99
    with pytest.raises(Failed, match="^receipt: attempt 3: an Arena row names an unknown task or seed$"):
        call(res=wrong_seed)
    empty = copy.deepcopy(result)
    empty["runs"][0]["results"] = []
    with pytest.raises(Failed, match="baseline's rows at seed 7 do not average"):
        call(res=empty)
    with pytest.raises(ValueError):
        call(b=(0.375,))  # one score for two seeds: zip is strict


# ------------------------------------------------------------------------------------------------------- cli


REQUIRED = ["--repo", "R", "--need", "N", "--heldout", "H", "--baseline", "B"]


@pytest.fixture
def cli_calls(monkeypatch):
    calls = []

    def fake(**kw):
        calls.append(kw)
        return turn_mod.TurnResult("t1", "n1", "rehearsal-t1", "rehearsal/t1", "rehearsal/t1/turn.json", ["r/a.json"])

    monkeypatch.setattr(cli_mod, "run_turn", fake)
    return calls


def test_cli_run_passes_every_option_through(cli_calls, capsys):
    rc = cli_mod.main(["run", *REQUIRED, "--control", "c1", "--control", "c2", "--seeds", "1,2,3,4,5",
                       "--max-candidates", "3", "--model", "m:1b"])
    out, err = capsys.readouterr()
    assert rc == 0
    kw = cli_calls[0]
    log = kw.pop("log")
    assert kw == {"repo": "R", "need": "N", "heldout": "H", "baseline": "B", "controls": ["c1", "c2"],
                  "seeds": [1, 2, 3, 4, 5], "max_candidates": 3, "model": "m:1b"}
    assert isinstance(kw["max_candidates"], int)
    assert out == json.dumps({"entry": "rehearsal-t1", "branch": "rehearsal/t1", "need_id": "n1",
                              "receipts": ["r/a.json"], "turn": "rehearsal/t1/turn.json", "turn_id": "t1"},
                              sort_keys=True) + "\n"
    assert err == ""
    log("hello")
    assert capsys.readouterr().err == "rehearsal: hello\n"


class _FlushCounter(io.StringIO):
    flushes = 0

    def flush(self):
        type(self).flushes += 1
        super().flush()


def test_cli_flushes_its_log_lines_and_its_result(cli_calls, monkeypatch):
    out, err = _FlushCounter(), _FlushCounter()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    _FlushCounter.flushes = 0
    assert cli_mod.main(["run", *REQUIRED]) == 0
    assert _FlushCounter.flushes == 1 and out.getvalue().endswith("}\n")  # the result line
    cli_calls[0]["log"]("msg")
    assert _FlushCounter.flushes == 2 and err.getvalue() == "rehearsal: msg\n"


def test_cli_defaults(cli_calls, capsys):
    assert cli_mod.main(["run", *REQUIRED]) == 0
    kw = cli_calls[0]
    kw.pop("log")
    assert kw == {"repo": "R", "need": "N", "heldout": "H", "baseline": "B", "controls": [],
                  "seeds": [11, 12, 13, 14, 15], "max_candidates": 1, "model": "gemma3:4b"}
    cli_mod.main(["run", *REQUIRED])
    assert cli_calls[1]["controls"] == [] and cli_calls[0]["controls"] is not cli_calls[1]["controls"]


@pytest.mark.parametrize("drop", ["--repo", "--need", "--heldout", "--baseline"])
def test_cli_each_required_option_is_required(cli_calls, capsys, drop):
    argv = list(REQUIRED)
    i = argv.index(drop)
    del argv[i:i + 2]
    with pytest.raises(SystemExit) as e:
        cli_mod.main(["run", *argv])
    assert e.value.code == 2 and drop in capsys.readouterr().err and not cli_calls


def test_cli_needs_a_subcommand_and_a_known_one(cli_calls, capsys):
    for argv in ([], ["walk", *REQUIRED]):
        with pytest.raises(SystemExit) as e:
            cli_mod.main(argv)
        assert e.value.code == 2
    assert "python -m tanishi.rehearsal" in capsys.readouterr().err
    assert not cli_calls


def test_cli_parser_texts():
    ap = cli_mod._parser()
    assert ap.prog == "python -m tanishi.rehearsal"
    assert ap.description == "A rehearsal of one loop turn on a synthetic need (local model only)."
    sub = next(a for a in ap._actions if a.dest == "cmd")
    assert sub.required is True
    run = sub.choices["run"]
    assert run.description == "Run one rehearsal turn: need, exam, build, judge, receipt, publish."
    helps = {a.dest: a.help for a in run._actions}
    assert sub._choices_actions[0].help == "run one full rehearsal turn and publish it under rehearsal/<turn_id>/"
    assert helps["repo"] == "git clone with main checked out, a clean tree and an origin"
    assert helps["need"] == 'synthetic need JSON: {"title": str, "criteria": [str, ...]}'
    assert helps["heldout"] == "held-out folder (tasks/*.yaml and their verifier package), outside every worktree of --repo"
    assert helps["baseline"] == "baseline candidate config (F04 format)"
    assert helps["control"] == "a seeded control config; repeat for more"
    assert helps["seeds"] == "comma-separated distinct gate seeds, at least 5 (default 11,12,13,14,15)"
    assert helps["max_candidates"] == ("how many candidates the build stage proposes, 1 to 4 (default 1)")
    assert helps["model"] == "local Ollama model the judge uses (default gemma3:4b)"
    by = {a.dest: a for a in run._actions}
    assert by["control"].default == [] and by["seeds"].default is None and by["max_candidates"].type is int
    assert by["max_candidates"].default == 1 and by["model"].default == "gemma3:4b"
    assert all(by[d].required for d in ("repo", "need", "heldout", "baseline"))
    assert not by["control"].required and not by["seeds"].required


def test_cli_usage_error_exits_2_and_says_refused(monkeypatch, capsys):
    def boom(**kw):
        raise Usage("bad input")

    monkeypatch.setattr(cli_mod, "run_turn", boom)
    assert cli_mod.main(["run", *REQUIRED]) == 2
    out, err = capsys.readouterr()
    assert out == "" and err == "rehearsal: refused: bad input\n"


def test_cli_turn_failure_exits_1_and_says_which(monkeypatch, capsys):
    def boom(**kw):
        raise Failed("judge: nope")

    monkeypatch.setattr(cli_mod, "run_turn", boom)
    assert cli_mod.main(["run", *REQUIRED]) == 1
    out, err = capsys.readouterr()
    assert out == "" and err == "rehearsal: the turn did not finish: judge: nope\n"


def test_cli_bad_seeds_are_a_usage_refusal_before_the_turn(cli_calls, capsys):
    assert cli_mod.main(["run", *REQUIRED, "--seeds", "1,2"]) == 2
    assert "refused: the gate needs at least 5 distinct seeds, got 2" in capsys.readouterr().err
    assert not cli_calls


def test_cli_reads_sys_argv_by_default(cli_calls, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["prog", "run", *REQUIRED])
    assert cli_mod.main() == 0 and len(cli_calls) == 1


def test_python_dash_m_entry_point(tmp_path):
    p = subprocess.run([sys.executable, "-m", "tanishi.rehearsal", "run", "--repo", str(tmp_path / "nope"), "--need",
                        "n", "--heldout", "h", "--baseline", "b"], capture_output=True, text=True, cwd=REPO_ROOT,
                       env={**os.environ, "PYTHONPATH": str(REPO_ROOT)}, check=False)
    assert p.returncode == 2 and p.stdout == ""
    assert "rehearsal: refused: --repo" in p.stderr and "is not a git clone" in p.stderr


# ----------------------------------------------------------------------------------------------- judge_step


class _Row:
    def __init__(self, task_id, seed, score, output, error=None, failure_kind=None):
        self.task_id, self.seed, self.score, self.output = task_id, seed, score, output
        self.error, self.failure_kind = error, failure_kind


class _Run:
    def __init__(self, run_id, score, results):
        self.run_id, self.score, self.results = run_id, score, results


class _Decision:
    decision = "accepted"
    payload = {"decision": "accepted", "reason": "because é", "attempt_id": "a1"}  # noqa: RUF012


STEP_ARGV = ["--need", "N1", "--baseline", "b.json", "--candidate", "c.json", "--tasks", "T", "--seeds", "1,2",
             "--out", "OUT"]


def test_judge_step_records_decision_and_every_run(tmp_path, monkeypatch, capsys):
    seen = {}

    def fake_judge(need, baseline, candidate, tasks, seeds, *, on_run):
        seen["args"] = (need, baseline, candidate, tasks, seeds)
        on_run("baseline", 1, _Run("r1", 0.5, [_Row("q1", 1, 0.5, "out é", None, None),
                                               _Row("q2", 1, 0.5, None, "ModelError", "infra")]))
        on_run("candidate", 2, _Run("r2", 1.0, []))
        return _Decision()

    monkeypatch.setattr(step_mod.judge_mod, "judge", fake_judge)
    out = tmp_path / "res.json"
    argv = [*STEP_ARGV[:-1], str(out)]
    assert step_mod.main(argv) == 0
    assert seen["args"] == ("N1", "b.json", "c.json", "T", "1,2")
    raw = out.read_text(encoding="utf-8")
    assert "é" in raw and "\\u00e9" not in raw
    assert json.loads(raw) == {
        "decision": _Decision.payload,
        "runs": [{"role": "baseline", "seed": 1, "run_id": "r1", "score": 0.5, "results": [
            {"task_id": "q1", "seed": 1, "score": 0.5, "output": "out é", "error": None, "failure_kind": None},
            {"task_id": "q2", "seed": 1, "score": 0.5, "output": None, "error": "ModelError",
             "failure_kind": "infra"}]},
            {"role": "candidate", "seed": 2, "run_id": "r2", "score": 1.0, "results": []}]}
    assert list(json.loads(raw)) == ["decision", "runs"]
    assert capsys.readouterr().err == "judge_step: accepted: because é\n"


def test_judge_step_refuses_nan_scores(tmp_path, monkeypatch):
    def fake_judge(*a, on_run):
        on_run("baseline", 1, _Run("r", float("nan"), []))
        return _Decision()

    monkeypatch.setattr(step_mod.judge_mod, "judge", fake_judge)
    with pytest.raises(ValueError):
        step_mod.main([*STEP_ARGV[:-1], str(tmp_path / "o.json")])


def test_judge_step_error_exits_1_without_a_file(tmp_path, monkeypatch, capsys):
    def boom(*a, on_run):
        raise RuntimeError("no gate")

    monkeypatch.setattr(step_mod.judge_mod, "judge", boom)
    out = tmp_path / "o.json"
    assert step_mod.main([*STEP_ARGV[:-1], str(out)]) == 1
    assert capsys.readouterr().err == "judge_step: error (RuntimeError: no gate)\n" and not out.exists()


@pytest.mark.parametrize("drop", ["--need", "--baseline", "--candidate", "--tasks", "--seeds", "--out"])
def test_judge_step_every_option_is_required(drop, capsys):
    argv = list(STEP_ARGV)
    i = argv.index(drop)
    del argv[i:i + 2]
    with pytest.raises(SystemExit) as e:
        step_mod.main(argv)
    assert e.value.code == 2 and drop in capsys.readouterr().err


def test_judge_step_prog_and_module_switches():
    assert step_mod.sys.dont_write_bytecode is True
    with pytest.raises(SystemExit):
        step_mod.main(["--help"])
    src = inspect.getsource(step_mod)
    assert 'prog="python -m tanishi.rehearsal.judge_step"' in src
    p = subprocess.run([sys.executable, "-m", "tanishi.rehearsal.judge_step", "--help"], capture_output=True,
                       text=True, cwd=REPO_ROOT, env={**os.environ, "PYTHONPATH": str(REPO_ROOT)}, check=False)
    assert p.returncode == 0 and "usage: python -m tanishi.rehearsal.judge_step" in p.stdout
    p = subprocess.run([sys.executable, "-m", "tanishi.rehearsal.judge_step"], capture_output=True, text=True,
                       cwd=REPO_ROOT, env={**os.environ, "PYTHONPATH": str(REPO_ROOT)}, check=False)
    assert p.returncode == 2  # __main__ exits with main's code (argparse refusal)


# ------------------------------------------------------------------------------------ a whole turn, fake judge

from tanishi.needs import heldout as need_heldout
from tanishi.observability import causal

BASE_SCORES = [0.25, 0.375, 0.25, 0.375, 0.25]
GOOD_SCORES = [0.75, 0.875, 0.75, 0.875, 0.75]
SEEDS5 = [21, 22, 23, 24, 25]


class Env:
    """A throwaway clone with `main` (holding the gate) and a bare origin, held-out tasks, and configs."""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        seed = tmp / "seed"
        for rel in fmt.GATE_PATHS:
            (seed / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(REPO_ROOT / rel, seed / rel)
        (seed / "build").mkdir()
        (seed / "build" / "HELDOUT_COMMITMENTS.json").write_text(
            '{\n  "commitments": {\n    "F00": {"source": "git"}\n  }\n}\n')
        (seed / "app.py").write_text("x = 1\n")
        git(tmp, "init", "-q", "-b", "main", str(seed))
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "seed")
        git(tmp, "clone", "-q", "--bare", str(seed), str(tmp / "origin.git"))
        git(tmp, "clone", "-q", str(tmp / "origin.git"), str(tmp / "repo"))
        self.repo = tmp / "repo"
        self.heldout = tmp / "heldout"
        for name, prompt in (("q1", "First question?"), ("q2", "Second question?")):
            (self.heldout / "tasks").mkdir(parents=True, exist_ok=True)
            (self.heldout / "tasks" / f"{name}.yaml").write_text(
                f"id: {name}\nfamily: arith\ntier: heldout\nprompt: {json.dumps(prompt)}\n"
                "verifier: json.loads\ntimeout_s: 30\ntags: [t]\n")
        (self.heldout / "salt.txt").write_text("salt é\n", encoding="utf-8")
        self.need = tmp / "need.json"
        self.need.write_text(json.dumps({"title": "Add two small numbers", "criteria": ["Last number is the sum", "Short"]}))
        self.baseline = write_cfg(tmp / "baseline.json", name="baseline", system="plain")
        self.good = write_cfg(tmp / "good.json", name="good", system="RIGHT")
        self.bad = write_cfg(tmp / "bad.json", name="bad", system="WRONG")
        self.judge_calls: list[dict] = []
        self.scripts: dict[str, list[float]] = {"good": GOOD_SCORES}

    def fake_judge(self, need_id, base_file, cand_file, heldout, seeds, out, work):
        cand_bytes = cand_file.read_bytes()
        name = json.loads(cand_bytes).get("name", "?")
        self.judge_calls.append({"need_id": need_id, "base": base_file.read_bytes(), "cand": cand_bytes,
                                 "heldout": heldout, "seeds": seeds, "out": out, "work": work,
                                 "base_name": base_file.name, "cand_name": cand_file.name})
        base = BASE_SCORES
        cand = self.scripts.get(name, BASE_SCORES)
        verdict = fmt.verdict_dict(causal.is_real_gain(base, cand))
        runs = []
        for role, vals in (("baseline", base), ("candidate", cand)):
            for seed, v in zip(seeds, vals, strict=True):
                runs.append({"role": role, "seed": seed, "run_id": f"{role}-{seed}", "score": v, "results": [
                    {"task_id": "q1", "seed": seed, "score": v - 0.125, "output": f"{name} {role} q1 é",
                     "error": None, "failure_kind": None},
                    {"task_id": "q2", "seed": seed, "score": v + 0.125, "output": None, "error": None,
                     "failure_kind": None}]})
        decision = {"decision": "accepted" if verdict["real"] else "rejected", "reason": "fake", "verdict": verdict,
                    "attempt_id": f"att-{len(self.judge_calls)}",
                    "scores": {"baseline": {str(s): v for s, v in zip(seeds, base)},
                               "candidate": {str(s): v for s, v in zip(seeds, cand)}}}
        return {"decision": decision, "runs": runs}


@pytest.fixture
def env(tmp_path, monkeypatch):
    for k, v in GIT_ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    e = Env(tmp_path)
    monkeypatch.setattr(turn_mod, "_run_judge", e.fake_judge)
    monkeypatch.setattr(turn_mod, "pick_loopback_backend", lambda trusted: object())
    monkeypatch.setattr(turn_mod, "ollama_digest", lambda model, base_url: DIGEST)
    return e


def go(e: Env, **kw):
    kw.setdefault("seeds", SEEDS5)
    return turn_mod.run_turn(repo=e.repo, need=e.need, heldout=e.heldout, baseline=e.baseline, **kw)


def test_a_whole_turn_leaves_the_documented_record(env, monkeypatch):
    seen = {}
    grants = []

    def digest(model, base_url):
        seen.update(model=model, base_url=base_url)
        return "sha256:cd"

    monkeypatch.setattr(turn_mod, "ollama_digest", digest)
    monkeypatch.setattr(turn_mod, "pick_loopback_backend", lambda trusted: grants.append(trusted))
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:4711")
    for c in (env.baseline, env.good, env.bad):
        write_cfg(c, name=c.stem, system=c.stem, model="tiny:1b")
    logs: list[str] = []
    res = go(env, controls=[env.good, env.bad], log=logs.append, model="tiny:1b")
    assert seen == {"model": "tiny:1b", "base_url": "http://127.0.0.1:4711"} and grants == [True]
    DIGEST = "sha256:cd"
    tid = res.turn_id
    assert len(tid) == 17 and tid[8] == "-" and tid[:8].isdigit() and int(tid[9:], 16) >= 0
    assert (res.entry, res.branch, res.turn) == (f"rehearsal-{tid}", f"rehearsal/{tid}", f"rehearsal/{tid}/turn.json")
    assert [r.rsplit("/", 1)[0] for r in res.receipts] == [f"rehearsal/{tid}/receipts"] * 3
    assert [r.split("/")[-1][:11] for r in res.receipts] == ["attempt-01-", "attempt-02-", "attempt-03-"]

    need_ev = [e for e in events.iter_events("need_recorded")]
    assert len(need_ev) == 1 and need_ev[0].payload["kind"] == "rehearsal" and need_ev[0].actor == "needs"
    assert need_ev[0].payload["query_cap"] == 5 and need_ev[0].payload["need_id"] == res.need_id
    assert need_ev[0].payload["criteria"] == ["Last number is the sum", "Short"]
    stages = [(e.payload["stage"], e.payload["turn_id"], e.payload["status"], e.payload["kind"])
              for e in events.iter_events("rehearsal_stage")]
    assert stages == [(s, tid, "done", "rehearsal") for s in turn_mod.STAGES]
    queries = [e.payload["purpose"] for e in events.iter_events("heldout_query")]
    assert queries == [f"rehearsal:{tid}:attempt-{i}" for i in (1, 2, 3)]
    order = [e.kind for e in events.iter_events() if e.kind in ("need_recorded", "need_build_started",
                                                                "heldout_query", "rehearsal_stage")]
    assert order == ["need_recorded", "rehearsal_stage", "need_build_started", "rehearsal_stage", "rehearsal_stage",
                     "heldout_query", "heldout_query", "heldout_query", "rehearsal_stage", "rehearsal_stage",
                     "rehearsal_stage"]

    assert logs[0] == f"need {res.need_id} recorded"
    assert logs[1] == f"exam committed on main at {git(env.repo, 'rev-parse', 'origin/main')[:12]} and pushed; build gate open"
    assert logs[2] == f"built 3 candidate commit(s) on rehearsal/{tid}"
    assert logs[3:] == ["judging attempt 1 (built-1)", "attempt 1: rejected", "judging attempt 2 (good)",
                        "attempt 2: accepted", "judging attempt 3 (bad)", "attempt 3: rejected",
                        f"published rehearsal/{tid}/turn.json on rehearsal/{tid}"]

    # the judge child is called once per attempt, with files from the committed blobs
    calls = env.judge_calls
    assert [c["need_id"] for c in calls] == [res.need_id] * 3
    assert all(c["seeds"] == SEEDS5 and c["heldout"] == env.heldout.resolve() for c in calls)
    assert [c["base_name"] for c in calls] == ["baseline.json"] * 3
    assert [c["cand_name"] for c in calls] == ["candidate-1.json", "candidate-2.json", "candidate-3.json"]
    assert [c["out"].name for c in calls] == ["judge-1.json", "judge-2.json", "judge-3.json"]
    assert all(c["work"] == c["out"].parent == Path(c["cand_name"]).parent or c["work"] == c["out"].parent
               for c in calls)
    assert calls[0]["base"] == env.baseline.read_bytes()
    assert calls[1]["cand"] == env.good.read_bytes() and calls[2]["cand"] == env.bad.read_bytes()
    assert json.loads(calls[0]["base"])["model"] == "tiny:1b"
    built = json.loads(calls[0]["cand"])
    assert built["name"] == "built-1" and built["system"] == (
        "baseline\n\nThe need: Add two small numbers. Acceptance criteria: Last number is the sum; Short.")
    assert calls[0]["cand"] == turn_mod._config_bytes(built)
    assert not calls[0]["work"].exists()  # the scratch folder is gone

    # the pushed branch, from a fresh clone
    clone = env.tmp / "fresh"
    git(env.tmp, "clone", "-q", "-b", res.branch, str(env.tmp / "origin.git"), str(clone))
    turn = json.loads((clone / res.turn).read_text())
    mainc = git(clone, "rev-parse", "origin/main")
    assert git(clone, "rev-parse", "origin/main") == turn["main_commit"] == mainc
    sha = need_heldout.folder_hash(env.heldout)
    assert list(turn) == ["kind", "turn_id", "need", "entry", "heldout_sha256", "config_path", "model", "seeds",
                          "stages", "attempts", "transcript", "cost_usd", "branch", "main_commit", "manifest",
                          "heldout", "endpoint", "counts"]
    assert turn["kind"] == "rehearsal" and turn["turn_id"] == tid and turn["entry"] == res.entry
    assert turn["need"] == {"need_id": res.need_id, "title": "Add two small numbers",
                            "criteria": ["Last number is the sum", "Short"], "created": turn["need"]["created"]}
    assert list(turn["need"]) == ["need_id", "title", "criteria", "created"]
    assert turn["heldout_sha256"] == sha and turn["config_path"] == f"rehearsal/{tid}/config.json"
    assert turn["model"] == {"name": "tiny:1b", "digest": DIGEST} and turn["seeds"] == SEEDS5
    assert turn["stages"] == [{"stage": s, "status": "done"} for s in turn_mod.STAGES]
    assert turn["transcript"] == f"rehearsal/{tid}/transcript.jsonl" and turn["cost_usd"] == 0
    assert turn["branch"] == res.branch and turn["manifest"] == f"build/exams/rehearsal-{tid}.json"
    assert turn["heldout"] == f"rehearsal/{tid}/heldout" and turn["endpoint"] == "/api/chat"
    assert turn["counts"] == {"built": 1, "controls": 2, "accepted": 1, "rejected": 2, "built_rejected": 1}
    att = turn["attempts"]
    assert [(a["attempt"], a["control"], a["decision"], a["name"], a["attempt_id"]) for a in att] == [
        (1, False, "rejected", "built-1", "att-1"), (2, True, "accepted", "good", "att-2"),
        (3, True, "rejected", "bad", "att-3")]
    assert [a["receipt"] for a in att] == res.receipts
    assert list(att[0]) == ["attempt", "receipt", "control", "decision", "name", "candidate_commit", "attempt_id",
                            "reason"]
    assert all(a["reason"] for a in att)
    log = git(clone, "log", "--format=%H %s", f"origin/main..{res.branch}").splitlines()
    assert len(log) == 5  # three candidates, receipts, publish (the exam commit is on main)
    # commits: exam on main first, then one per candidate, the receipts, the publication
    subjects = git(clone, "log", "--reverse", "--format=%s", f"{mainc}~1..{res.branch}").splitlines()
    label = f"REHEARSAL (rehearsal turn {tid})"
    assert subjects[0].startswith(f"{label}: exam first: held-out commitment, manifest {res.entry} and baseline config")
    assert subjects[1:] == [
        f"{label}: attempt 1, built candidate built-1", f"{label}: attempt 2, seeded control good",
        f"{label}: attempt 3, seeded control bad",
        f"{label}: 3 receipt(s), one per attempt (1 accepted, 2 rejected)",
        f"{label}: publish the held-out set, transcript, turn record and README"]
    body = git(clone, "log", "-1", "--format=%b", mainc)
    assert body == f"Synthetic need {res.need_id}. Held-out sha256 {sha}."
    cbody = git(clone, "log", "-1", "--format=%b", att[1]["candidate_commit"])
    assert cbody == f"Changes only rehearsal/{tid}/config.json."
    for a in att:
        files = git(clone, "show", "--name-only", "--format=", a["candidate_commit"]).splitlines()
        assert files == [f"rehearsal/{tid}/config.json"]
    assert git(clone, "show", f"{mainc}:rehearsal/{tid}/config.json") == env.baseline.read_text()

    # the exam on main
    manifest = json.loads(git(clone, "show", f"{mainc}:{turn['manifest']}"))
    assert manifest == {"entry": res.entry, "kind": "rehearsal", "turn_id": tid, "need_id": res.need_id,
                        "exam": [f"rehearsal/{tid}/exam.json"], "task_set": [f"rehearsal/{tid}/task_set.json"],
                        "seeds": SEEDS5, "model": {"name": "tiny:1b", "digest": DIGEST}}
    exam = json.loads(git(clone, "show", f"{mainc}:rehearsal/{tid}/exam.json"))
    assert list(exam) == ["kind", "turn_id", "entry", "need", "seeds", "model", "config_path", "judge", "attempts"]
    assert exam["attempts"] == {"built": 1, "controls": 2} and exam["seeds"] == SEEDS5
    assert exam["judge"] == "tanishi.arena.judge (F04), one verify_gain call per candidate"
    assert exam["need"] == turn["need"] and exam["config_path"] == turn["config_path"]
    tset = json.loads(git(clone, "show", f"{mainc}:rehearsal/{tid}/task_set.json"))
    assert tset == {"kind": "rehearsal", "need_id": res.need_id, "source": need_heldout.SOURCE,
                    "heldout_sha256": sha, "tasks": 2,
                    "rule": "F03 folder hash: sha256 of '<sha256>  <path>\\n' per file, sorted"}
    commitments = json.loads(git(clone, "show", f"{mainc}:build/HELDOUT_COMMITMENTS.json"))["commitments"]
    assert list(commitments) == [res.need_id, "F00"]

    # receipts: fields, links, and they verify
    prev = None
    for i, rel in enumerate(res.receipts, 1):
        raw = (clone / rel).read_bytes()
        r = json.loads(raw)
        assert raw == fmt.dumps(r)
        assert r["schema"] == fmt.SCHEMA and r["entry"] == res.entry and r["attempt"] == i and r["previous"] == prev
        assert r["candidate"]["commit"] == att[i - 1]["candidate_commit"] and r["baseline"]["commit"] == mainc
        assert r["exam"]["paths"] == [f"rehearsal/{tid}/exam.json"]
        assert r["task_set"]["paths"] == [f"rehearsal/{tid}/task_set.json"]
        assert r["gate"]["paths"] == list(fmt.GATE_PATHS)
        assert r["model"] == {"name": "tiny:1b", "digest": DIGEST} and r["seeds"] == SEEDS5
        assert r["per_seed"] == [{"seed": s, "baseline": b, "candidate": c} for s, b, c in zip(
            SEEDS5, BASE_SCORES, GOOD_SCORES if i == 2 else BASE_SCORES)]
        assert r["decision"] == ("accepted" if i == 2 else "rejected") and r["verdict"]["real"] is (i == 2)
        assert r["kind"] == "rehearsal" and r["created"].endswith("Z") and len(r["created"]) == 20
        assert r["rehearsal"] == {"turn_id": tid, "need_id": res.need_id, "control": i != 1,
                                  "config_path": f"rehearsal/{tid}/config.json"}
        assert r["candidate"]["sha256"] != r["baseline"]["sha256"]
        prev = fmt.sha256_bytes(raw)
        assert rel.endswith(f"attempt-{i:02d}-{att[i - 1]['candidate_commit'][:12]}.json")
        assert verify(rel, repo=clone, base="origin/main").ok

    # transcript and the published held-out copy
    rows = [json.loads(x) for x in (clone / turn["transcript"]).read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 3 * 2 * 5 * 2
    assert rows[0]["attempt"] == 1 and rows[0]["arm"] == "baseline" and rows[0]["prompt"] == "First question?"
    assert rows[1]["prompt"] == "Second question?" and rows[1]["reply"] == ""
    assert rows[0]["reply"] == "built-1 baseline q1 é"
    first = (clone / turn["transcript"]).read_text(encoding="utf-8").splitlines()[0]
    assert "é" in first and first.startswith('{"attempt": 1, "arm": "baseline", "commit": "' + mainc + '", "task_id": "q1"')
    assert (clone / turn["transcript"]).read_bytes().endswith(b"}\n")
    assert need_heldout.folder_hash(clone / turn["heldout"]) == sha
    assert (clone / turn["heldout"] / "salt.txt").read_text(encoding="utf-8") == "salt é\n"
    assert (clone / "rehearsal" / "README.md").read_text() == turn_mod.README
    tree = git(clone, "ls-tree", "-r", "--name-only", att[2]["candidate_commit"])
    assert f"rehearsal/{tid}/heldout/" not in tree
    assert git(clone, "status", "--porcelain") == ""
    assert git(env.repo, "symbolic-ref", "HEAD") == f"refs/heads/rehearsal/{tid}"
    assert git(env.repo, "rev-parse", "origin/main") == mainc


def test_four_candidates_unnamed_controls_and_the_seed_limits(env, tmp_path):
    unnamed = tmp_path / "unnamed.json"
    unnamed.write_text(json.dumps({"model": "gemma3:4b", "system": "zzz", "options": {}}))
    top = judge_mod.SEED_LIMIT - 1
    res = go(env, max_candidates=4, controls=[env.good, unnamed], seeds=[0, 1, 2, 3, top])
    assert env.judge_calls[0]["seeds"] == [0, 1, 2, 3, top]
    turn = json.loads(git(env.repo, "show", f"HEAD:{res.turn}"))
    assert [a["name"] for a in turn["attempts"]] == ["built-1", "built-2", "built-3", "built-4", "good", "control-2"]
    assert len(res.receipts) == 6
    assert turn["counts"] == {"built": 4, "controls": 2, "accepted": 1, "rejected": 5, "built_rejected": 4}
    assert [json.loads(c["cand"])["options"].get("temperature") for c in env.judge_calls[:4]] == [0.5, 0.0, 0.3, 1.0]
    assert next(iter(events.iter_events("need_recorded"))).payload["query_cap"] == 6
    log = git(env.repo, "log", "-1", "--format=%s", "HEAD~1")
    assert "6 receipt(s), one per attempt (1 accepted, 5 rejected)" in log


def _nothing_recorded(env):
    assert not list(events.iter_events("need_recorded"))
    assert git(env.repo, "rev-parse", "HEAD") == git(env.repo, "rev-parse", "origin/main")
    assert git(env.repo, "status", "--porcelain") == ""


@pytest.mark.parametrize("kw,text", [
    ({"max_candidates": 0}, "--max-candidates must be from 1 to 4"),
    ({"max_candidates": 5}, "--max-candidates must be from 1 to 4"),
    ({"max_candidates": "2"}, "--max-candidates must be from 1 to 4"),
    ({"max_candidates": 1.0}, "--max-candidates must be from 1 to 4"),
    ({"model": ""}, "--model must name a local model (not an Ollama cloud model)"),
    ({"model": "   "}, "--model must name a local model (not an Ollama cloud model)"),
    ({"model": "gpt-oss:120b-cloud"}, "--model must name a local model (not an Ollama cloud model)"),
    ({"model": None}, "--model must name a local model (not an Ollama cloud model)"),
    ({"seeds": [1, 2, 3]}, "the gate needs at least 5 distinct seeds, got 3"),
])
def test_run_turn_refuses_bad_options_before_anything(env, kw, text):
    with pytest.raises(Usage) as e:
        go(env, **kw)
    assert str(e.value) == text
    _nothing_recorded(env)


def test_run_turn_refuses_bad_inputs_before_anything(env, tmp_path):
    with pytest.raises(Usage, match="is not a git clone"):
        turn_mod.run_turn(repo=tmp_path / "nope", need=env.need, heldout=env.heldout, baseline=env.baseline)
    with pytest.raises(Usage, match="is not a JSON file"):
        turn_mod.run_turn(repo=env.repo, need=tmp_path / "nope.json", heldout=env.heldout, baseline=env.baseline)
    with pytest.raises(Usage) as e:
        turn_mod.run_turn(repo=env.repo, need=env.need, heldout=tmp_path / "nope", baseline=env.baseline)
    assert str(e.value) == f"--heldout {tmp_path / 'nope'} does not exist"
    with pytest.raises(Usage, match="--heldout: "):
        turn_mod.run_turn(repo=env.repo, need=env.need, heldout=env.repo / "build", baseline=env.baseline)
    empty = tmp_path / "empty"
    empty.mkdir()
    (empty / "f").write_text("x")
    with pytest.raises(Usage, match="has no tasks/"):
        turn_mod.run_turn(repo=env.repo, need=env.need, heldout=empty, baseline=env.baseline)
    with pytest.raises(Usage, match="--baseline .* cannot be read"):
        turn_mod.run_turn(repo=env.repo, need=env.need, heldout=env.heldout, baseline=tmp_path / "nope.json")
    with pytest.raises(Usage, match=r"--control 2 .* cannot be read"):
        go(env, controls=[env.good, tmp_path / "nope.json"])
    other = write_cfg(tmp_path / "other.json", name="other", model="x:1b")
    with pytest.raises(Usage, match=r"--control 2 .* names model 'x:1b', but the turn's model is 'gemma3:4b'"):
        go(env, controls=[env.good, other])
    _nothing_recorded(env)


def test_run_turn_refuses_duplicate_and_baseline_copies(env, tmp_path):
    twin = tmp_path / "twin.json"
    twin.write_bytes(env.good.read_bytes())
    with pytest.raises(Usage) as e:
        go(env, controls=[env.good, twin])
    assert str(e.value) == ("candidate 'good' is byte for byte the baseline or another candidate; every attempt "
                            "must be a different config")
    copy = tmp_path / "copy.json"
    copy.write_bytes(env.baseline.read_bytes())
    with pytest.raises(Usage, match="candidate 'baseline' is byte for byte"):
        go(env, controls=[copy])
    unnamed = tmp_path / "unnamed.json"
    unnamed.write_text(json.dumps({"model": "gemma3:4b", "system": "same", "options": {}}))
    unnamed2 = tmp_path / "unnamed2.json"
    unnamed2.write_text(json.dumps({"model": "gemma3:4b", "system": "same", "options": {}}))
    with pytest.raises(Usage, match="candidate 'control-2' is byte for byte"):
        go(env, controls=[unnamed, unnamed2])
    _nothing_recorded(env)


def test_run_turn_refuses_more_attempts_than_the_need_cap(env, monkeypatch):
    monkeypatch.setenv("TANISHI_JUDGE_MAX_PER_NEED", "2")
    with pytest.raises(Usage) as e:
        go(env, controls=[env.good, env.bad])
    assert str(e.value) == "3 attempts exceed the judge's per-need cap of 2"
    go(env, controls=[env.good])  # exactly at the cap is fine
    git(env.repo, "checkout", "-q", "main")  # the turn that ran left the clone on its branch
    monkeypatch.setenv("TANISHI_JUDGE_MAX_PER_NEED", "junk")
    with pytest.raises(Usage) as e:
        go(env)
    assert type(e.value) is Usage
    assert str(e.value) == "TANISHI_JUDGE_MAX_PER_NEED='junk' is not a whole number, so the attempt limit is unknown"


def test_heldout_errors_from_the_gate_helpers_are_usage_errors(env, monkeypatch):
    err = turn_mod.need_heldout.HeldoutError("no worktree")

    def boom(*a):
        raise err

    monkeypatch.setattr(turn_mod.need_heldout, "worktree_conflict", boom)
    with pytest.raises(Usage) as e:
        go(env)
    assert type(e.value) is Usage and str(e.value) == "--heldout: no worktree"
    monkeypatch.undo()
    monkeypatch.setattr(turn_mod.need_heldout, "worktree_conflict", lambda repo, folder: None)
    monkeypatch.setattr(turn_mod.need_heldout, "folder_hash", boom)
    with pytest.raises(Usage) as e:
        go(env)
    assert type(e.value) is Usage and str(e.value) == "--heldout: no worktree"
    monkeypatch.setattr(turn_mod.need_heldout, "folder_hash", lambda p: "0" * 64)
    monkeypatch.setattr(turn_mod.need_heldout, "worktree_conflict", lambda repo, folder: "it is inside")
    with pytest.raises(Usage) as e:
        go(env)
    assert str(e.value) == "--heldout: it is inside"


def test_run_turn_refuses_a_bad_endpoint_a_missing_sandbox_and_a_silent_model(env, monkeypatch):
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://example.com:9")
    with pytest.raises(Usage):
        go(env)
    monkeypatch.delenv("OLLAMA_BASE_URL")

    def none(trusted):
        raise turn_mod.SandboxUnavailable("no sandbox here")

    monkeypatch.setattr(turn_mod, "pick_loopback_backend", none)
    with pytest.raises(Usage) as e:
        go(env)
    assert str(e.value) == ("this machine cannot isolate the executor with a loopback grant, so no attempt could be "
                            "graded and nothing is started: no sandbox here")
    monkeypatch.setattr(turn_mod, "pick_loopback_backend", lambda trusted: None)

    def down(model, base_url):
        raise OSError("refused")

    monkeypatch.setattr(turn_mod, "ollama_digest", down)
    with pytest.raises(Usage) as e:
        go(env)
    assert str(e.value) == "the local Ollama at http://127.0.0.1:11434 cannot list its models (OSError)"
    monkeypatch.setattr(turn_mod, "ollama_digest", lambda model, base_url: "")
    with pytest.raises(Usage) as e:
        go(env)
    assert str(e.value) == "model 'gemma3:4b' is not installed in the local Ollama (it is never pulled)"
    _nothing_recorded(env)


def test_run_turn_refuses_a_heldout_folder_inside_the_repo(env):
    inside = env.repo / "ho"
    shutil.copytree(env.heldout, inside)
    git(env.repo, "add", "-A")
    git(env.repo, "commit", "-q", "-m", "ho")
    git(env.repo, "push", "-q", "origin", "main")
    with pytest.raises(Usage, match="^--heldout: "):
        turn_mod.run_turn(repo=env.repo, need=env.need, heldout=inside, baseline=env.baseline)


def test_a_judge_without_a_decision_fails_the_turn(env, monkeypatch):
    real = env.fake_judge

    def refused(*a):
        r = real(*a)
        r["decision"]["decision"] = "refused"
        r["decision"]["reason"] = "cap"
        return r

    monkeypatch.setattr(turn_mod, "_run_judge", refused)
    with pytest.raises(Failed) as e:
        go(env)
    assert str(e.value) == "judge: attempt 1 was not judged ('refused': 'cap'); a rehearsal refuses or drops nothing"
    assert [e.payload["stage"] for e in events.iter_events("rehearsal_stage")] == ["need", "exam", "build"]

    monkeypatch.setattr(turn_mod, "_run_judge", lambda *a: {"runs": []})
    git(env.repo, "checkout", "-q", "main")
    git(env.repo, "reset", "-q", "--hard", "origin/main")
    with pytest.raises(Failed, match=r"attempt 1 was not judged \(None: None\)"):
        go(env)


def test_an_ungraded_run_fails_the_turn(env, monkeypatch):
    real = env.fake_judge

    def ungraded(*a):
        r = real(*a)
        r["runs"][0]["results"][0]["error"] = "ModelUnreachable"
        return r

    monkeypatch.setattr(turn_mod, "_run_judge", ungraded)
    with pytest.raises(Failed, match=r"attempt 1 has 1 run\(s\) that were not graded"):
        go(env)


def test_missing_scores_fail_the_receipt_stage(env, monkeypatch):
    real = env.fake_judge
    for breakage in (lambda d: d["scores"]["baseline"].pop("23"), lambda d: d["scores"]["candidate"].pop("25"),
                     lambda d: d.update(scores={"baseline": 3, "candidate": 4})):
        def broken(*a, b=breakage):
            r = real(*a)
            b(r["decision"])
            return r

        monkeypatch.setattr(turn_mod, "_run_judge", broken)
        with pytest.raises(Failed) as e:
            go(env)
        assert str(e.value) == "receipt: the judge recorded no score for some seed of attempt 1"
        env.judge_calls.clear()
        git(env.repo, "checkout", "-q", "main")
        git(env.repo, "reset", "-q", "--hard", "origin/main")


def test_a_verdict_the_base_gate_does_not_share_fails_the_turn(env, monkeypatch):
    real = env.fake_judge

    def skewed(*a):
        r = real(*a)
        r["decision"]["verdict"]["effect"] = 9.0
        return r

    monkeypatch.setattr(turn_mod, "_run_judge", skewed)
    with pytest.raises(Failed, match=r"^receipt: attempt 1: the base gate's verdict \{.*\} is not the judge's$"):
        go(env)


def test_a_decision_against_the_gate_fails_the_turn(env, monkeypatch):
    real = env.fake_judge

    def flipped(*a):
        r = real(*a)
        r["decision"]["decision"] = "accepted"  # the verdict says not real
        return r

    monkeypatch.setattr(turn_mod, "_run_judge", flipped)
    with pytest.raises(Failed) as e:
        go(env)
    assert str(e.value) == "receipt: attempt 1: the judge's decision does not follow the gate's verdict"


def test_a_published_copy_that_does_not_hash_to_the_commitment_is_refused(env, monkeypatch):
    real = need_heldout.folder_hash
    monkeypatch.setattr(turn_mod.need_heldout, "folder_hash",
                        lambda p: "f" * 64 if "/rehearsal/" in os.fspath(p) else real(p))
    with pytest.raises(Failed) as e:
        go(env)
    assert str(e.value) == "publish: the published copy of the held-out folder does not hash to its commitment"
    assert [e.payload["stage"] for e in events.iter_events("rehearsal_stage")] == ["need", "exam", "build", "judge",
                                                                                  "receipt"]


def test_the_build_gate_refusal_is_a_turn_failure(env, monkeypatch):
    def refuse(need_id, **kw):
        raise turn_mod.need_gate.Refused(need_id, "because")

    monkeypatch.setattr(turn_mod.need_gate, "start_build", refuse)
    with pytest.raises(Failed) as e:
        go(env)
    assert str(e.value) == "exam: F03's build gate refused the build: because"
    assert isinstance(e.value.__cause__, turn_mod.need_gate.Refused)


def test_a_refused_held_out_query_is_a_turn_failure(env, monkeypatch):
    def refuse(need_id, **kw):
        raise turn_mod.need_gate.Refused(need_id, "cap reached")

    monkeypatch.setattr(turn_mod.need_gate, "begin_query", refuse)
    with pytest.raises(Failed) as e:
        go(env)
    assert str(e.value) == "judge: no held-out query for attempt 1: cap reached"
    assert not env.judge_calls


def test_a_need_record_that_cannot_be_read_back_is_a_turn_failure(env, monkeypatch):
    monkeypatch.setattr(turn_mod.need_records, "get", lambda need_id: None)
    with pytest.raises(Failed) as e:
        go(env)
    assert str(e.value) == "need: the need record cannot be read back from the Core State"


def test_record_need_is_f3s_record(env):
    rec = turn_mod._record_need("T", ["a", "b"], 7)
    assert list(rec) == ["need_id", "title", "criteria", "created", "query_cap", "record_sha256"]
    assert rec["query_cap"] == 7 and rec["title"] == "T" and rec["criteria"] == ["a", "b"]
    assert rec["record_sha256"] == turn_mod.need_records._record_hash({k: v for k, v in rec.items()
                                                                        if k != "record_sha256"})
    assert turn_mod.need_records.get(rec["need_id"]).query_cap == 7
    with pytest.raises(turn_mod.need_records.NeedError):
        turn_mod._record_need("T", ["a"], 0)


# ------------------------------------------------------------------------- a turn up to the judge, no git, fast


class _Stop(Exception):
    """Raised by the fake judge child: the stages before it have been seen."""


@pytest.fixture
def light(tmp_path, monkeypatch):
    """Everything run_turn does before the judge, with git and the gates replaced by recorders."""
    repo = tmp_path / "repo"
    repo.mkdir()
    heldout = tmp_path / "heldout"
    (heldout / "tasks").mkdir(parents=True)
    _task_file(heldout, "q1.yaml")
    _task_file(heldout, "q2.yaml")
    need = tmp_path / "need.json"
    need.write_text(json.dumps({"title": "Add", "criteria": ["one", "two"]}))
    baseline = write_cfg(tmp_path / "baseline.json", name="baseline", system="base")
    good = write_cfg(tmp_path / "good.json", name="good", system="RIGHT")
    unnamed = tmp_path / "unnamed.json"
    unnamed.write_text(json.dumps({"model": "gemma3:4b", "system": "zzz", "options": {}}))
    rec = {"git": [], "commits": [], "queries": [], "grants": [], "logs": [], "judged": []}
    hashes = iter(f"{i:040x}" for i in range(1, 99))

    blobs: dict[str, bytes] = {}

    def commit(repo_, message, paths):
        rec["commits"].append((message, list(paths)))
        h = next(hashes)
        for rel in paths:
            if rel.endswith("/config.json"):
                blobs[h] = (repo_ / rel).read_bytes()
        return h

    def git_(repo_, *args, check=True):
        rec["git"].append(args)
        return ""

    def judge(*a):
        rec["judged"].append(a)
        raise _Stop

    monkeypatch.setattr(turn_mod, "_check_repo", lambda r: None)
    monkeypatch.setattr(turn_mod.need_heldout, "worktree_conflict", lambda r, f: None)
    monkeypatch.setattr(turn_mod, "pick_loopback_backend", lambda trusted: rec["grants"].append(trusted))
    monkeypatch.setattr(turn_mod, "ollama_digest", lambda model, base_url: DIGEST)
    monkeypatch.setattr(turn_mod, "_commit", commit)
    monkeypatch.setattr(turn_mod, "_git", git_)
    monkeypatch.setattr(turn_mod, "_git_blob", lambda repo_, c, p: blobs.get(c, b"{}"))
    monkeypatch.setattr(turn_mod.need_gate, "start_build", lambda need_id, **kw: None)
    monkeypatch.setattr(turn_mod.need_gate, "begin_query",
                        lambda need_id, **kw: rec["queries"].append((need_id, kw["purpose"])))
    monkeypatch.setattr(turn_mod, "_run_judge", judge)
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)

    def run(**kw):
        return turn_mod.run_turn(repo=repo, need=need, heldout=heldout, baseline=baseline, log=rec["logs"].append,
                                 **kw)

    return {"run": run, "rec": rec, "good": good, "unnamed": unnamed, "repo": repo}


def test_the_stages_before_the_judge_name_every_attempt(light):
    rec = light["rec"]
    with pytest.raises(_Stop):
        light["run"](max_candidates=2, controls=[light["good"], light["unnamed"]], seeds=[1, 2, 3, 4, 5])
    stages = [e.payload for e in events.iter_events("rehearsal_stage")]
    assert [p["stage"] for p in stages] == ["need", "exam", "build"]
    tid = stages[0]["turn_id"]
    day, suffix = tid.split("-")
    assert len(day) == 8 and day.isdigit() and len(suffix) == 8 and int(suffix, 16) >= 0 and suffix == suffix.lower()
    assert rec["grants"] == [True]
    label = f"REHEARSAL (rehearsal turn {tid})"
    need_id = next(iter(events.iter_events("need_recorded"))).payload["need_id"]
    (exam_msg, exam_paths), *built = rec["commits"]
    assert exam_msg == (f"{label}: exam first: held-out commitment, manifest rehearsal-{tid} and baseline config\n\n"
                        f"Synthetic need {need_id}. Held-out sha256 {need_heldout.folder_hash(light['repo'].parent / 'heldout')}.\n")
    assert exam_paths == ["build/HELDOUT_COMMITMENTS.json", f"build/exams/rehearsal-{tid}.json",
                          f"rehearsal/{tid}/exam.json", f"rehearsal/{tid}/task_set.json",
                          f"rehearsal/{tid}/config.json"]
    cfg_path = f"rehearsal/{tid}/config.json"
    assert built == [
        (f"{label}: attempt 1, built candidate built-1\n\nChanges only {cfg_path}.\n", [cfg_path]),
        (f"{label}: attempt 2, built candidate built-2\n\nChanges only {cfg_path}.\n", [cfg_path]),
        (f"{label}: attempt 3, seeded control good\n\nChanges only {cfg_path}.\n", [cfg_path]),
        (f"{label}: attempt 4, seeded control control-2\n\nChanges only {cfg_path}.\n", [cfg_path])]
    main_commit = f"{1:040x}"
    assert rec["git"] == [("push", "-q", "origin", "refs/heads/main:refs/heads/main"),
                          ("checkout", "-q", "-b", f"rehearsal/{tid}", main_commit)]
    assert rec["logs"] == [f"need {need_id} recorded",
                           f"exam committed on main at {main_commit[:12]} and pushed; build gate open",
                           f"built 4 candidate commit(s) on rehearsal/{tid}",
                           "judging attempt 1 (built-1)"]
    assert rec["queries"] == [(need_id, f"rehearsal:{tid}:attempt-1")]
    assert len(rec["judged"]) == 1


def test_four_candidates_are_the_most_a_turn_may_build(light):
    with pytest.raises(_Stop):
        light["run"](max_candidates=4, seeds=[1, 2, 3, 4, 5])
    assert [m.split("attempt ")[1].split("\n")[0] for m, _ in light["rec"]["commits"][1:]] == [
        "1, built candidate built-1", "2, built candidate built-2", "3, built candidate built-3",
        "4, built candidate built-4"]
    with pytest.raises(Usage):
        light["run"](max_candidates=5)


def test_exactly_the_per_need_cap_of_attempts_is_allowed(light, monkeypatch):
    monkeypatch.setenv("TANISHI_JUDGE_MAX_PER_NEED", "2")
    with pytest.raises(_Stop):
        light["run"](controls=[light["good"]], seeds=[1, 2, 3, 4, 5])
    monkeypatch.setenv("TANISHI_JUDGE_MAX_PER_NEED", "1")
    with pytest.raises(Usage, match="2 attempts exceed the judge's per-need cap of 1"):
        light["run"](controls=[light["good"]], seeds=[1, 2, 3, 4, 5])


def test_receipts_turn_record_and_transcript_without_git(light, monkeypatch):
    fake = Env.__new__(Env)
    fake.judge_calls, fake.scripts = [], {"good": GOOD_SCORES}
    monkeypatch.setattr(turn_mod, "_run_judge", fake.fake_judge)
    monkeypatch.setattr(turn_mod, "ObjectStore", lambda repo: object())
    monkeypatch.setattr(fmt, "prefetch", lambda store, commits: None)
    monkeypatch.setattr(fmt, "tree_hash", lambda store, commit: "ab" * 32)
    monkeypatch.setattr(fmt, "file_set_hash", lambda store, commit, paths: "cd" * 32)
    monkeypatch.setattr(fmt, "judge", lambda store, base, b, c: fmt.verdict_dict(causal.is_real_gain(b, c)))
    res = light["run"](controls=[light["good"], light["unnamed"]], seeds=SEEDS5)
    repo = light["repo"]
    tid = res.turn_id
    commits = {f"{i:040x}" for i in range(1, 10)}
    assert len(res.receipts) == 3
    for i, rel in enumerate(res.receipts, 1):
        head, name = rel.rsplit("/", 1)
        assert head == f"rehearsal/{tid}/receipts" and name.startswith(f"attempt-0{i}-") and name.endswith(".json")
        digits = name[len(f"attempt-0{i}-"):-len(".json")]
        assert len(digits) == 12 and all(f"{n:040x}"[:12] == digits for n in [i + 1])  # i+1: the exam was commit 1
        assert (repo / rel).is_file()
    turn = json.loads((repo / res.turn).read_text())
    assert turn["cost_usd"] == 0 and type(turn["cost_usd"]) is int
    assert turn["counts"] == {"built": 1, "controls": 2, "accepted": 1, "rejected": 2, "built_rejected": 1}
    raw = (repo / turn["transcript"]).read_text(encoding="utf-8")
    first = raw.splitlines()[0]
    assert "é" in first and first.startswith('{"attempt": 1, "arm": "baseline", "commit": "' + f"{1:040x}" + '", "task_id": "q1"')
    assert list(json.loads(first)) == ["attempt", "arm", "commit", "task_id", "seed", "endpoint", "model", "system",
                                       "prompt", "options", "reply", "score"]
    assert commits  # the stub hands out 40-hex ids
    label = f"REHEARSAL (rehearsal turn {tid})"
    msgs = [m for m, _ in light["rec"]["commits"]]
    assert len(msgs) == 6
    assert msgs[4] == f"{label}: 3 receipt(s), one per attempt (1 accepted, 2 rejected)\n"
    assert msgs[5] == f"{label}: publish the held-out set, transcript, turn record and README\n"


def test_a_heldout_folder_that_does_not_exist_is_refused_before_anything(light):
    base = light["repo"].parent
    with pytest.raises(Usage) as e:
        turn_mod.run_turn(repo=light["repo"], need=base / "need.json", heldout=base / "nope", baseline=base / "baseline.json")
    assert str(e.value) == f"--heldout {base / 'nope'} does not exist"
    assert not list(events.iter_events("need_recorded")) and not light["rec"]["git"]
