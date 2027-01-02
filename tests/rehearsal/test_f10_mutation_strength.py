"""F10 rehearsal: fast, direct tests for the details of tanishi/rehearsal (F09 rule 3).

Nothing here starts the Arena, a sandbox or a model server. The turn itself runs against a throwaway git clone with
a fake judge child process (`_run_judge`), a fake model digest and a fake loopback backend. Everything else in the
turn is real: F03's intake and gates, F06's receipt format and base-gate verdict, the event log and git.
"""
from __future__ import annotations

import importlib
import inspect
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
    assert hints == {"text": typing.Optional[str], "return": list[int]}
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
    assert str(e.value).startswith(f"--baseline {tmp_path / 'none.json'} cannot be read: ")
    assert "No such file" in str(e.value)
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
