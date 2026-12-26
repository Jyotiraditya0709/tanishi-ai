"""F06 publisher: publish writes and commits a receipt, verify reproduces it on a fresh clone from base-ref values.

Every repo here is a throwaway one under tmp_path with a bare ``origin`` next to it. Git runs with no global or
system config. The executor is a deterministic fake, so no model is needed.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tanishi.observability.attribution import is_real_gain
from tanishi.publisher import PublishError, publish, rerun, verify
from tanishi.publisher import receipt as fmt

REPO_ROOT = Path(__file__).resolve().parents[2]
SEEDS = [41, 17, 29, 5, 33, 8]
MODEL = {"name": "gemma3:4b", "digest": "sha256:" + "ab" * 32}
GATE = ["tanishi/observability/attribution.py", "tanishi/observability/causal.py"]


def run(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=check)


def _set_git_env(mp: pytest.MonkeyPatch, home: Path) -> None:
    mp.setenv("HOME", str(home))
    mp.setenv("TANISHI_HOME", str(home / ".tanishi"))
    mp.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    mp.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for who in ("AUTHOR", "COMMITTER"):
        mp.setenv(f"GIT_{who}_NAME", "Test")
        mp.setenv(f"GIT_{who}_EMAIL", "test@example.invalid")


@pytest.fixture(autouse=True)
def _git_env(monkeypatch, tmp_path):
    _set_git_env(monkeypatch, tmp_path / "home")


class World:
    """A base repo on ``main`` with one manifest (FX1), pushed to a bare origin, and a working clone."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.origin = tmp / "origin.git"
        seed_repo = tmp / "seed"
        seed_repo.mkdir()
        run(seed_repo, "init", "-q", "-b", "main")
        for rel in GATE:
            dst = seed_repo / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(REPO_ROOT / rel, dst)
        exams = seed_repo / "build" / "exams"
        exams.mkdir(parents=True)
        (exams / "FX1-check.py").write_text("print('exam')\n")
        (exams / "FX1-notes.md").write_text("notes\n")
        (exams / "FX1-tasks.jsonl").write_text('{"task": 1}\n')
        manifest = {
            "entry": "FX1",
            "exam": ["build/exams/FX1-notes.md", "build/exams/FX1-check.py"],
            "task_set": ["build/exams/FX1-tasks.jsonl"],
            "seeds": SEEDS,
            "model": MODEL,
            "extra": "ignored",
        }
        (exams / "FX1.json").write_text(json.dumps(manifest))
        (seed_repo / "app.txt").write_text("v0\n")
        (seed_repo / "link").symlink_to("app.txt")
        run(seed_repo, "add", "-A")
        run(seed_repo, "commit", "-q", "-m", "base")
        run(tmp, "clone", "-q", "--bare", str(seed_repo), str(self.origin))
        self.work = self.clone("work")
        run(self.work, "checkout", "-q", "-b", "agent/fx1")

    def clone(self, name: str) -> Path:
        dst = self.tmp / name
        run(self.tmp, "clone", "-q", str(self.origin), str(dst))
        return dst

    def candidate(self, text: str) -> str:
        (self.work / "app.txt").write_text(text)
        run(self.work, "commit", "-q", "-am", f"candidate {text.strip()}")
        return run(self.work, "rev-parse", "HEAD").stdout.strip()

    def push(self) -> None:
        run(self.work, "push", "-q", "origin", "agent/fx1")

    def fresh(self, name: str) -> Path:
        clone = self.clone(name)
        run(clone, "checkout", "-q", "agent/fx1")
        return clone


class Executor:
    """Scores the baseline around 0.5 and the candidate ``gain`` above it, with small seeded noise."""

    def __init__(self, base_sha: str, gain: float) -> None:
        self.base_sha, self.gain = base_sha, gain
        self.calls: list[tuple[str, int]] = []

    def __call__(self, arm: str, seed: int) -> float:
        self.calls.append((arm, seed))
        noise = (seed % 7) * 0.001
        return 0.5 + noise + (0.0 if arm == self.base_sha else self.gain)


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def base_sha(w: World) -> str:
    return run(w.work, "rev-parse", "origin/main").stdout.strip()


def file_set_hash(repo: Path, commit: str, paths: list[str]) -> str:
    """An independent implementation of the contract's file-set hash, one git call per file."""
    h = hashlib.sha256()
    for p in sorted(paths, key=lambda s: s.encode()):
        content = subprocess.run(
            ["git", "-C", str(repo), "cat-file", "blob", f"{commit}:{p}"], capture_output=True, check=True
        ).stdout
        h.update(p.encode() + b"\0" + hashlib.sha256(content).hexdigest().encode() + b"\n")
    return h.hexdigest()


def all_blobs(repo: Path, commit: str) -> list[str]:
    out = run(repo, "ls-tree", "-r", "--full-tree", commit).stdout.splitlines()
    return [line.split("\t", 1)[1] for line in out if line.split()[1] == "blob"]


def cli(clone: Path, receipt: str, *extra: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT))
    return subprocess.run(
        [sys.executable, "-m", "tanishi.publisher", "verify", receipt, *extra],
        cwd=clone,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def published_pair(w: World) -> tuple[Path, Path]:
    """Attempt 1 rejected, then attempt 2 accepted, both published on agent/fx1 and pushed."""
    base = base_sha(w)
    w.candidate("v1\n")
    first = publish(repo=w.work, entry="FX1", model=MODEL, run_fn=Executor(base, 0.0))
    w.candidate("v2\n")
    second = publish(repo=w.work, entry="FX1", model=MODEL, run_fn=Executor(base, 0.2))
    w.push()
    return Path(first), Path(second)


def test_publish_commits_one_receipt_with_every_field_recomputed(world):
    base = base_sha(world)
    cand = world.candidate("v1\n")
    ex = Executor(base, 0.2)
    path = Path(publish(repo=world.work, entry="FX1", model=MODEL, run_fn=ex))
    rel = path.resolve().relative_to(world.work.resolve()).as_posix()
    assert rel.startswith("receipts/") and rel.endswith(".json")

    head = run(world.work, "rev-parse", "HEAD").stdout.strip()
    assert run(world.work, "rev-parse", "HEAD^").stdout.strip() == cand
    assert run(world.work, "diff-tree", "-r", "--no-commit-id", "--name-status", head).stdout.split() == ["A", rel]
    assert run(world.work, "status", "--porcelain").stdout == ""

    r = json.loads(path.read_bytes())
    assert r["schema"] == "tanishi.receipt/v1" and r["entry"] == "FX1"
    assert r["attempt"] == 1 and r["previous"] is None
    assert r["candidate"] == {"commit": cand, "sha256": file_set_hash(world.work, cand, all_blobs(world.work, cand))}
    assert r["baseline"] == {"commit": base, "sha256": file_set_hash(world.work, base, all_blobs(world.work, base))}
    exam = ["build/exams/FX1-notes.md", "build/exams/FX1-check.py"]
    assert r["exam"] == {"paths": exam, "sha256": file_set_hash(world.work, base, exam)}
    tasks = ["build/exams/FX1-tasks.jsonl"]
    assert r["task_set"] == {"paths": tasks, "sha256": file_set_hash(world.work, base, tasks)}
    assert r["gate"] == {"paths": GATE, "sha256": file_set_hash(world.work, base, GATE)}
    assert r["model"] == MODEL and r["seeds"] == SEEDS
    assert [row["seed"] for row in r["per_seed"]] == SEEDS
    assert all(row["baseline"] == ex(base, row["seed"]) for row in r["per_seed"])
    v = is_real_gain([row["baseline"] for row in r["per_seed"]], [row["candidate"] for row in r["per_seed"]])
    assert r["verdict"] == fmt.verdict_dict(v) and r["verdict"]["real"] is True
    assert r["decision"] == "accepted"
    fmt.parse_created(r["created"])


def test_run_fn_is_called_once_per_arm_and_seed(world):
    base = base_sha(world)
    cand = world.candidate("v1\n")
    ex = Executor(base, 0.0)
    publish(repo=world.work, entry="FX1", model=MODEL, run_fn=ex)
    assert sorted(ex.calls) == sorted((arm, s) for arm in (base, cand) for s in SEEDS)


def test_rejection_and_acceptance_both_verify_on_a_fresh_clone(world):
    first, second = published_pair(world)
    clone = world.fresh("check")
    for p in (first, second):
        rel = p.resolve().relative_to(world.work.resolve()).as_posix()
        res = cli(clone, rel)
        assert res.returncode == 0, res.stdout + res.stderr
        assert res.stdout.startswith("OK ")
    r1, r2 = json.loads(first.read_bytes()), json.loads(second.read_bytes())
    assert (r1["decision"], r1["attempt"], r2["decision"], r2["attempt"]) == ("rejected", 1, "accepted", 2)
    assert r2["previous"] == hashlib.sha256(first.read_bytes()).hexdigest()


def test_dirty_tree_is_refused_and_nothing_is_written(world):
    world.candidate("v1\n")
    head = run(world.work, "rev-parse", "HEAD").stdout.strip()
    (world.work / "app.txt").write_text("edited, not committed\n")
    with pytest.raises(PublishError, match="uncommitted"):
        publish(repo=world.work, entry="FX1", model=MODEL, run_fn=Executor(base_sha(world), 0.2))
    assert run(world.work, "rev-parse", "HEAD").stdout.strip() == head
    assert not (world.work / "receipts").exists()


def test_a_run_fn_that_dirties_the_tree_gets_no_receipt(world):
    world.candidate("v1\n")
    head = run(world.work, "rev-parse", "HEAD").stdout.strip()

    def dirtying(arm: str, seed: int) -> float:
        (world.work / "app.txt").write_text(f"scribbled {seed}\n")
        return 0.5

    with pytest.raises(PublishError, match="uncommitted"):
        publish(repo=world.work, entry="FX1", model=MODEL, run_fn=dirtying)
    assert run(world.work, "rev-parse", "HEAD").stdout.strip() == head
    assert not (world.work / "receipts").exists()


def test_a_model_other_than_the_manifest_is_refused(world):
    world.candidate("v1\n")
    head = run(world.work, "rev-parse", "HEAD").stdout.strip()
    other = {"name": "gemma3:4b", "digest": "sha256:" + "cd" * 32}
    ex = Executor(base_sha(world), 0.2)
    with pytest.raises(PublishError, match="manifest"):
        publish(repo=world.work, entry="FX1", model=other, run_fn=ex)
    assert ex.calls == []
    assert run(world.work, "rev-parse", "HEAD").stdout.strip() == head


def test_publish_without_a_candidate_or_manifest_is_refused(world):
    with pytest.raises(PublishError, match="no candidate"):
        publish(repo=world.work, entry="FX1", model=MODEL, run_fn=Executor(base_sha(world), 0.2))
    world.candidate("v1\n")
    with pytest.raises(PublishError, match="no manifest"):
        publish(repo=world.work, entry="FX2", model=MODEL, run_fn=Executor(base_sha(world), 0.2))
    with pytest.raises(PublishError, match="entry"):
        publish(repo=world.work, entry="../FX1", model=MODEL, run_fn=Executor(base_sha(world), 0.2))


def test_publish_is_keyword_only(world):
    with pytest.raises(TypeError):
        publish(world.work, "FX1", MODEL, Executor("x", 0.0))  # type: ignore[misc]


def _retamper(w: World, src: Path, mutate, name: str) -> tuple[Path, str]:
    """Commit an altered copy of the accepted receipt in place of it, push, and return a fresh clone."""
    rel = src.resolve().relative_to(w.work.resolve()).as_posix()
    run(w.work, "checkout", "-q", "-B", f"tamper-{name}", "agent/fx1")
    data = json.loads(src.read_bytes())
    out = mutate(copy.deepcopy(data))
    (w.work / rel).write_bytes(out if isinstance(out, bytes) else json.dumps(out, indent=2).encode())
    run(w.work, "commit", "-q", "-am", f"tamper {name}")
    run(w.work, "push", "-q", "-f", "origin", f"tamper-{name}")
    run(w.work, "checkout", "-q", "agent/fx1")
    clone = w.clone(f"clone-{name}")
    run(clone, "checkout", "-q", f"tamper-{name}")
    return clone, rel


def _set(path: list, value):
    def mutate(r):
        obj = r
        for key in path[:-1]:
            obj = obj[key]
        obj[path[-1]] = value
        return r

    return mutate


def _nudge(r):
    r["per_seed"][0]["candidate"] += 0.0005
    return r


def _flip_rows(r):
    r["per_seed"].reverse()
    return r


def _drop(key):
    def mutate(r):
        del r[key]
        return r

    return mutate


TAMPERS = {
    "candidate-hash": _set(["candidate", "sha256"], "0" * 64),
    "baseline-hash": _set(["baseline", "sha256"], "1" * 64),
    "exam-hash": _set(["exam", "sha256"], "2" * 64),
    "task-set-hash": _set(["task_set", "sha256"], "3" * 64),
    "gate-hash": _set(["gate", "sha256"], "4" * 64),
    "gate-paths": _set(["gate", "paths"], GATE[:1]),
    "model-digest": _set(["model", "digest"], "sha256:" + "ef" * 32),
    "seeds": _set(["seeds"], list(reversed(SEEDS))),
    "rows": _flip_rows,
    "nudged": _nudge,
    "real": _set(["verdict", "real"], False),
    "effect": _set(["verdict", "effect"], 0.25),
    "n-as-float": _set(["verdict", "n_baseline"], 6.0),
    "reason": _set(["verdict", "reason"], "real: trust me"),
    "decision": _set(["decision"], "rejected"),
    "attempt-down": _set(["attempt"], 1),
    "attempt-up": _set(["attempt"], 3),
    "previous-null": _set(["previous"], None),
    "previous-missing": _drop("previous"),
    "score-string": lambda r: _set(["per_seed"], [dict(r["per_seed"][0], candidate="0.7"), *r["per_seed"][1:]])(r),
    "schema": _set(["schema"], "tanishi.receipt/v2"),
    "created": _set(["created"], "yesterday"),
    "nan": lambda r: json.dumps(r).replace('"effect": ', '"effect": NaN, "x": ', 1).encode(),
    "truncated": lambda r: json.dumps(r).encode()[:200],
}


@pytest.fixture(scope="module")
def published(tmp_path_factory):
    """One world with attempt 1 rejected and attempt 2 accepted, shared by the tamper tests (each on its own branch)."""
    tmp = tmp_path_factory.mktemp("published")
    with pytest.MonkeyPatch.context() as mp:
        _set_git_env(mp, tmp / "home")
        w = World(tmp)
        yield w, published_pair(w)


@pytest.mark.parametrize("name", sorted(TAMPERS))
def test_tampered_receipt_fails_cleanly(published, name):
    world, (_first, second) = published
    clone, rel = _retamper(world, second, TAMPERS[name], name)
    res = cli(clone, rel)
    assert res.returncode == 1, res.stdout + res.stderr
    assert "Traceback" not in res.stdout + res.stderr
    assert res.stdout.startswith("FAIL")


def test_reformatted_receipt_still_verifies(published):
    world, (_first, second) = published

    def reformat(r):
        return json.dumps(dict(reversed(list(r.items()))), indent=7).encode()

    # A re-serialised receipt changes its bytes, so it is the last attempt's file that may be re-formatted.
    clone, rel = _retamper(world, second, reformat, "reformat")
    assert verify(rel, repo=clone).ok


def test_a_lenient_gate_in_the_branch_does_not_judge_its_own_receipt(world):
    base = base_sha(world)
    world.candidate("v1\n")
    lenient = world.work / GATE[0]
    src = lenient.read_text()
    lenient.write_text(src + "\n\ndef is_real_gain(baseline, candidate, min_effect=None):  # accepts everything\n"
                       "    return Verdict(True, 1.0, 0.0, 0.01, len(baseline), len(candidate), 'real')\n")
    run(world.work, "commit", "-q", "-am", "lenient gate")
    # A null change: the real gate rejects it. Write a receipt that claims acceptance, hashed honestly.
    ex = Executor(base, 0.0)
    cand = run(world.work, "rev-parse", "HEAD").stdout.strip()
    rows = [{"seed": s, "baseline": ex(base, s), "candidate": ex(cand, s) + 0.003 * (i % 2)} for i, s in
            enumerate(SEEDS)]
    store = fmt.ObjectStore(world.work)
    receipt = {
        "schema": fmt.SCHEMA, "entry": "FX1", "attempt": 1, "previous": None,
        "candidate": {"commit": cand, "sha256": fmt.tree_hash(store, cand)},
        "baseline": {"commit": base, "sha256": fmt.tree_hash(store, base)},
        "exam": {"paths": ["build/exams/FX1-notes.md", "build/exams/FX1-check.py"],
                 "sha256": fmt.file_set_hash(store, base, ["build/exams/FX1-notes.md", "build/exams/FX1-check.py"])},
        "task_set": {"paths": ["build/exams/FX1-tasks.jsonl"],
                     "sha256": fmt.file_set_hash(store, base, ["build/exams/FX1-tasks.jsonl"])},
        "gate": {"paths": GATE, "sha256": fmt.file_set_hash(store, cand, GATE)},
        "model": MODEL, "seeds": SEEDS, "per_seed": rows,
        "verdict": {"real": True, "effect": 0.0015, "noise": 0.0016, "threshold": 0.01, "n_baseline": 6,
                    "n_candidate": 6, "reason": "real"},
        "decision": "accepted", "created": "2026-12-24T12:00:00Z",
    }
    (world.work / "receipts").mkdir()
    (world.work / "receipts" / "forged.json").write_text(json.dumps(receipt))
    run(world.work, "add", "receipts/forged.json")
    run(world.work, "commit", "-q", "-m", "forged")
    world.push()
    res = verify("receipts/forged.json", repo=world.fresh("forged"))
    assert not res.ok
    assert any("gate.sha256" in p for p in res.problems)
    assert any("verdict." in p for p in res.problems)


def test_base_gate_may_not_import_checkout_code(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    run(repo, "init", "-q", "-b", "main")
    gate = repo / GATE[0]
    gate.parent.mkdir(parents=True)
    gate.write_text("from tanishi.observability.causal import verify_gain\n")
    run(repo, "add", "-A")
    run(repo, "commit", "-q", "-m", "x")
    head = run(repo, "rev-parse", "HEAD").stdout.strip()
    with pytest.raises(ImportError, match="may not import"):
        fmt.base_gate(fmt.ObjectStore(repo), head)


def test_tree_hash_counts_symlinks_and_skips_submodules(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    run(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("a\n")
    (repo / "ln").symlink_to("a.txt")
    run(repo, "add", "-A")
    run(repo, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},sub")
    run(repo, "commit", "-q", "-m", "x")
    head = run(repo, "rev-parse", "HEAD").stdout.strip()
    want = hashlib.sha256(
        b"a.txt\0" + hashlib.sha256(b"a\n").hexdigest().encode() + b"\n"
        + b"ln\0" + hashlib.sha256(b"a.txt").hexdigest().encode() + b"\n"
    ).hexdigest()
    assert fmt.tree_hash(fmt.ObjectStore(repo), head) == want


def test_rerun_within_and_outside_tolerance(world):
    _first, second = published_pair(world)
    clone = world.fresh("rerun")
    rel = second.resolve().relative_to(world.work.resolve()).as_posix()
    base = base_sha(world)
    close = Executor(base, 0.2)

    def jitter(arm: str, seed: int) -> float:
        return close(arm, seed) + 0.004

    ok = rerun(rel, run_fn=jitter, repo=clone, tolerance=0.01)
    assert ok.ok, ok.problems
    assert ok.decision == "accepted" and len(ok.rows) == len(SEEDS)
    far = rerun(rel, run_fn=Executor(base, 0.0), repo=clone, tolerance=0.01)
    assert not far.ok
    assert any("more than 0.01 apart" in p for p in far.problems)
    assert any("re-run is rejected" in p for p in far.problems)
    with pytest.raises(ValueError):
        rerun(rel, run_fn=jitter, repo=clone, tolerance=-1)


def test_usage_error_and_missing_file(world):
    published_pair(world)
    clone = world.fresh("usage")
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT))
    res = subprocess.run([sys.executable, "-m", "tanishi.publisher"], cwd=clone, env=env, capture_output=True, check=False)
    assert res.returncode == 2
    res = cli(clone, "receipts/nope.json")
    assert res.returncode == 1 and "Traceback" not in res.stdout + res.stderr
    res = cli(clone, "receipts/FX1", "--base", "no-such-ref")
    assert res.returncode == 1 and "Traceback" not in res.stdout + res.stderr


def test_an_edited_manifest_in_the_branch_is_not_trusted(world):
    _first, second = published_pair(world)
    rel = second.resolve().relative_to(world.work.resolve()).as_posix()
    m = json.loads((world.work / "build/exams/FX1.json").read_text())
    m["seeds"] = list(reversed(SEEDS))
    (world.work / "build/exams/FX1.json").write_text(json.dumps(m))
    r = json.loads(second.read_bytes())
    order = {s: i for i, s in enumerate(m["seeds"])}
    r["seeds"] = m["seeds"]
    r["per_seed"] = sorted(r["per_seed"], key=lambda row: order[row["seed"]])
    second.write_text(json.dumps(r))
    run(world.work, "commit", "-q", "-am", "edit manifest and receipt together")
    world.push()
    res = verify(rel, repo=world.fresh("edited"))
    assert not res.ok and any("seeds are" in p for p in res.problems)


def test_an_unrelated_commit_on_the_base_does_not_break_verify(world):
    _first, second = published_pair(world)
    rel = second.resolve().relative_to(world.work.resolve()).as_posix()
    other = world.clone("other")
    (other / "unrelated.txt").write_text("x\n")
    run(other, "add", "unrelated.txt")
    run(other, "commit", "-q", "-m", "unrelated")
    run(other, "push", "-q", "origin", "main")
    res = verify(rel, repo=world.fresh("moved"))
    assert res.ok, res.problems


def test_cli_rerun_with_an_executor_module(world, tmp_path):
    _first, second = published_pair(world)
    clone = world.fresh("cli-rerun")
    rel = second.resolve().relative_to(world.work.resolve()).as_posix()
    mod = tmp_path / "mods"
    mod.mkdir()
    (mod / "fx1_exec.py").write_text(
        f"BASE = {base_sha(world)!r}\n"
        "def run(arm, seed):\n"
        "    return 0.5 + (seed % 7) * 0.001 + (0.0 if arm == BASE else 0.2)\n"
        "def bad(arm, seed):\n"
        "    return 0.5\n"
    )
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(REPO_ROOT), str(mod)]))

    def go(spec: str) -> subprocess.CompletedProcess[str]:
        argv = [sys.executable, "-m", "tanishi.publisher", "verify", rel, "--rerun", spec, "--no-model-check"]
        return subprocess.run(argv, cwd=clone, env=env, capture_output=True, text=True, check=False)

    good = go("fx1_exec:run")
    assert good.returncode == 0, good.stdout + good.stderr
    assert "OK rerun" in good.stdout
    bad = go("fx1_exec:bad")
    assert bad.returncode == 1 and "FAIL rerun" in bad.stdout and "Traceback" not in bad.stderr
