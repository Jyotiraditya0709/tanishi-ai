"""F06 optional re-run (tanishi.publisher.rerun): the tolerance rule, the decision rule, and the loopback-only Ollama
digest lookup.

A throwaway base repo with a bare origin and one published receipt; a deterministic fake executor; a fake
``urlopen`` for the Ollama lookup. No network, no model.
"""
from __future__ import annotations

import importlib
import io
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tanishi.publisher import publish
from tanishi.publisher.rerun import DEFAULT_TOLERANCE, RerunResult, ollama_digest, rerun

REPO_ROOT = Path(__file__).resolve().parents[2]
SEEDS = [41, 17, 29, 5, 33]
MODEL = {"name": "gemma3:4b", "digest": "sha256:" + "cd" * 32}
GATE = ["tanishi/observability/attribution.py", "tanishi/observability/causal.py"]
rerun_mod = importlib.import_module("tanishi.publisher.rerun")
# Appended to the base ref's copy of the gate in one test: it refuses any score above 0.9 and is otherwise the gate.
PICKY_GATE = b"""

_orig_is_real_gain = is_real_gain


def is_real_gain(baseline, candidate, min_effect=None):
    if max(list(baseline) + list(candidate)) > 0.9:
        raise ValueError("base gate refuses scores above 0.9")
    return _orig_is_real_gain(baseline, candidate, min_effect)
"""


@pytest.fixture(autouse=True)
def _git_env(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home" / ".tanishi"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "test@example.invalid")


def g(cwd: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=False)
    assert p.returncode == 0, f"git {' '.join(args)}: {p.stderr}"
    return p.stdout.strip()


def score(base: str, gain: float):
    def run_fn(arm: str, seed: int) -> float:
        return 0.5 + (seed % 7) * 0.001 + (0.0 if arm == base else gain)

    return run_fn


def make_accepted(tmp_path: Path, gate_suffix: bytes = b"") -> tuple[Path, str, str, str]:
    """(clone, receipt path relative to it, baseline sha, candidate sha) for one accepted receipt."""
    seed = tmp_path / "seed"
    for rel in GATE:
        (seed / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO_ROOT / rel, seed / rel)
    with open(seed / GATE[0], "ab") as f:
        f.write(gate_suffix)
    (seed / "build/exams").mkdir(parents=True)
    (seed / "build/exams/FR1-check.py").write_text("print('exam')\n")
    (seed / "build/exams/FR1-tasks.jsonl").write_text('{"task": 1}\n')
    manifest = {"entry": "FR1", "exam": ["build/exams/FR1-check.py"], "task_set": ["build/exams/FR1-tasks.jsonl"],
                "seeds": SEEDS, "model": MODEL}
    (seed / "build/exams/FR1.json").write_text(json.dumps(manifest))
    (seed / "app.txt").write_text("v0\n")
    g(tmp_path, "init", "-q", "-b", "main", str(seed))
    g(seed, "add", "-A")
    g(seed, "commit", "-q", "-m", "base")
    origin = tmp_path / "origin.git"
    g(tmp_path, "clone", "-q", "--bare", str(seed), str(origin))
    work = tmp_path / "work"
    g(tmp_path, "clone", "-q", str(origin), str(work))
    g(work, "checkout", "-q", "-b", "agent/fr1")
    base = g(work, "rev-parse", "origin/main")
    (work / "app.txt").write_text("v1\n")
    g(work, "commit", "-q", "-am", "candidate")
    cand = g(work, "rev-parse", "HEAD")
    path = Path(publish(repo=work, entry="FR1", model=MODEL, run_fn=score(base, 0.2)))
    rel = path.resolve().relative_to(work.resolve()).as_posix()
    return work, rel, base, cand


@pytest.fixture
def accepted(tmp_path):
    return make_accepted(tmp_path)


def test_default_tolerance_is_stated():
    assert DEFAULT_TOLERANCE == 0.05


@pytest.mark.parametrize("tol", [True, False, "0.1", None, -0.01, 1, 1.0, 2.5])
def test_a_tolerance_outside_0_to_1_is_refused(tmp_path, tol):
    with pytest.raises(ValueError, match="tolerance must be a number in"):
        rerun("x.json", run_fn=lambda a, s: 0.0, repo=tmp_path, tolerance=tol)


@pytest.mark.parametrize("tol", [0, 0.0, 0.5, 0.999])
def test_a_tolerance_in_0_to_1_is_taken_and_recorded_as_a_float(tmp_path, tol):
    res = rerun("x.json", run_fn=lambda a, s: 0.0, repo=tmp_path, tolerance=tol)
    assert isinstance(res, RerunResult) and res.tolerance == float(tol) and type(res.tolerance) is float
    assert not res.ok and res.problems and all(p.startswith("the receipt does not verify: ") for p in res.problems)
    assert res.decision is None and res.rows == []


def test_rerun_result_ok_means_no_problems():
    assert RerunResult(0.1).ok and RerunResult(0.1).problems == [] and RerunResult(0.1).rows == []
    assert not RerunResult(0.1, ["x"]).ok


def test_identical_scores_pass_even_at_tolerance_zero(accepted):
    work, rel, base, cand = accepted
    calls = []
    run_fn = score(base, 0.2)

    def recorded(arm, seed):
        calls.append((arm, seed))
        return run_fn(arm, seed)

    res = rerun(rel, run_fn=recorded, repo=work, base="origin/main", tolerance=0)
    assert res.ok, res.problems
    assert res.decision == "accepted"
    assert sorted(calls) == sorted((arm, s) for arm in (base, cand) for s in SEEDS) and len(calls) == 2 * len(SEEDS)
    assert [row["seed"] for row in res.rows] == SEEDS
    stored = json.loads((work / rel).read_text())["per_seed"]
    for row, st in zip(res.rows, stored):
        assert row["baseline"] == [st["baseline"], st["baseline"]]
        assert row["candidate"] == [st["candidate"], st["candidate"]]


def test_every_score_off_by_more_than_the_tolerance_is_named(accepted):
    work, rel, base, cand = accepted
    run_fn = score(base, 0.2)

    def shifted(arm, seed):
        # Only the candidate on seed 29 moves, by 0.1, and the gain stays real.
        return run_fn(arm, seed) + (0.1 if (arm == cand and seed == 29) else 0.0)

    res = rerun(rel, run_fn=shifted, repo=work, tolerance=0.05)
    assert res.decision == "accepted"
    assert len(res.problems) == 1
    assert res.problems[0].startswith("seed 29 candidate: re-run ") and res.problems[0].endswith("more than 0.05 apart")
    res = rerun(rel, run_fn=shifted, repo=work, tolerance=0.2)
    assert res.ok


def test_a_baseline_score_off_is_named_as_baseline(accepted):
    work, rel, base, _cand = accepted
    run_fn = score(base, 0.2)

    def shifted(arm, seed):
        return run_fn(arm, seed) - (0.03 if (arm == base and seed == 5) else 0.0)

    res = rerun(rel, run_fn=shifted, repo=work, tolerance=0.02)
    assert [p.split(":")[0] for p in res.problems] == ["seed 5 baseline"]


def test_a_flipped_decision_is_a_problem_even_within_tolerance(accepted):
    work, rel, base, _cand = accepted
    res = rerun(rel, run_fn=score(base, 0.0), repo=work, tolerance=0.5)
    assert res.decision == "rejected"
    assert res.problems == ["the re-run is rejected, the receipt says accepted"]


def test_scores_the_base_gate_refuses_are_a_problem_not_a_crash(tmp_path):
    work, rel, base, _cand = make_accepted(tmp_path, PICKY_GATE)
    assert rerun(rel, run_fn=score(base, 0.2), repo=work, tolerance=0.5).ok

    res = rerun(rel, run_fn=score(base, 0.45), repo=work, tolerance=0.5)
    assert not res.ok and res.decision is None and res.rows == []
    assert res.problems == ["the base ref's gate refuses these scores: base gate refuses scores above 0.9"]


# ---------------------------------------------------------------------------------------------------------------
# ollama_digest


class FakeOpen:
    def __init__(self, models):
        self.models = models
        self.urls: list[tuple[str, float]] = []

    def __call__(self, url, timeout):
        self.urls.append((url, timeout))
        return io.BytesIO(json.dumps({"models": self.models}).encode())


@pytest.fixture
def fake_open(monkeypatch):
    fake = FakeOpen([
        {"name": "gemma3:4b", "model": "gemma3:4b", "digest": "abc123"},
        {"name": "other:latest", "model": "other:latest", "digest": "sha256:fff"},
        {"name": "alias", "model": "real:7b", "digest": "sha256:777"},
    ])
    monkeypatch.setattr(rerun_mod.urllib.request, "urlopen", fake)
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    return fake


def test_ollama_digest_asks_the_local_tags_endpoint(fake_open):
    assert ollama_digest("gemma3:4b") == "sha256:abc123"
    assert fake_open.urls == [("http://127.0.0.1:11434/api/tags", 5.0)]


def test_ollama_digest_matches_latest_for_a_bare_name_and_keeps_a_prefix(fake_open):
    assert ollama_digest("other") == "sha256:fff"
    assert ollama_digest("other:latest") == "sha256:fff"
    assert ollama_digest("gemma3") is None
    assert ollama_digest("other:7b") is None
    assert ollama_digest("real:7b") == "sha256:777"


def test_ollama_digest_url_from_argument_then_environment(fake_open, monkeypatch):
    ollama_digest("gemma3:4b", base_url="http://localhost:9999/", timeout=1.5)
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://[::1]:8888//")
    ollama_digest("gemma3:4b")
    assert fake_open.urls == [("http://localhost:9999/api/tags", 1.5), ("http://[::1]:8888/api/tags", 5.0)]


@pytest.mark.parametrize("url", ["https://ollama.com", "http://10.0.0.2:11434", "http://example.invalid"])
def test_ollama_digest_refuses_a_non_local_server(fake_open, url):
    with pytest.raises(ValueError, match="refusing to ask a non-local Ollama"):
        ollama_digest("gemma3:4b", base_url=url)
    assert fake_open.urls == []


def test_ollama_digest_with_no_models_listed(monkeypatch):
    monkeypatch.setattr(rerun_mod.urllib.request, "urlopen", lambda url, timeout: io.BytesIO(b"{}"))
    assert ollama_digest("gemma3:4b", base_url="http://127.0.0.1:1") is None
