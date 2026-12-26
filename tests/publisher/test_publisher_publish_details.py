"""F06 publisher details (tanishi.publisher.publish): refusals, the recorded scores, and the one-file receipt commit.

A throwaway base repo with a bare origin and a working clone, git with no global or system config, a deterministic
fake executor. No network, no model.
"""
from __future__ import annotations

import importlib
import json
import os
import shutil
import subprocess
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest

from tanishi.publisher import PublishError, publish
from tanishi.publisher import receipt as fmt

REPO_ROOT = Path(__file__).resolve().parents[2]
SEEDS = [41, 17, 29, 5, 33]
MODEL = {"name": "gemma3:4b", "digest": "sha256:" + "ef" * 32}
GATE = ["tanishi/observability/attribution.py", "tanishi/observability/causal.py"]
# Appended to the base ref's gate in one test: the base gate then calls every result real, unlike the checkout's.
LENIENT_GATE = b"""

_orig_is_real_gain = is_real_gain


def is_real_gain(baseline, candidate, min_effect=None):
    v = _orig_is_real_gain(baseline, candidate, min_effect)
    return Verdict(True, v.effect, v.noise, v.threshold, v.n_baseline, v.n_candidate, "lenient: " + v.reason)
"""
PICKY_GATE = b"""

_orig_is_real_gain = is_real_gain


def is_real_gain(baseline, candidate, min_effect=None):
    raise ValueError("this base gate refuses every score")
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


def make_work(tmp_path: Path, gate_suffix: bytes = b"") -> tuple[Path, str]:
    """A working clone on branch agent/fp1 with one candidate commit; returns (clone, baseline sha)."""
    seed = tmp_path / "seed"
    for rel in GATE:
        (seed / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO_ROOT / rel, seed / rel)
    with open(seed / GATE[0], "ab") as f:
        f.write(gate_suffix)
    (seed / "build/exams").mkdir(parents=True)
    (seed / "build/exams/FP1-check.py").write_text("print('exam')\n")
    (seed / "build/exams/FP1-tasks.jsonl").write_text('{"task": 1}\n')
    manifest = {"entry": "FP1", "exam": ["build/exams/FP1-check.py"], "task_set": ["build/exams/FP1-tasks.jsonl"],
                "seeds": SEEDS, "model": MODEL}
    (seed / "build/exams/FP1.json").write_text(json.dumps(manifest))
    (seed / "app.txt").write_text("v0\n")
    g(tmp_path, "init", "-q", "-b", "main", str(seed))
    g(seed, "add", "-A")
    g(seed, "commit", "-q", "-m", "base")
    origin = tmp_path / "origin.git"
    g(tmp_path, "clone", "-q", "--bare", str(seed), str(origin))
    work = tmp_path / "work"
    g(tmp_path, "clone", "-q", str(origin), str(work))
    g(work, "checkout", "-q", "-b", "agent/fp1")
    base = g(work, "rev-parse", "origin/main")
    (work / "app.txt").write_text("v1\n")
    g(work, "commit", "-q", "-am", "candidate")
    return work, base


@pytest.fixture
def work(tmp_path):
    return make_work(tmp_path)


def score(base: str, gain: float):
    def run_fn(arm: str, seed: int):
        return 0.5 + (seed % 7) * 0.001 + (0.0 if arm == base else gain)

    return run_fn


def test_publish_names_its_receipt_after_entry_attempt_and_candidate(work):
    repo, base = work
    cand = g(repo, "rev-parse", "HEAD")
    path = Path(publish(repo=repo, entry="FP1", model=MODEL, run_fn=score(base, 0.0)))
    assert path.is_absolute()
    rel = path.relative_to(repo.resolve()).as_posix()
    assert rel == f"receipts/FP1/FP1-attempt-1-{cand[:12]}.json"
    assert g(repo, "log", "-1", "--format=%B") == f"FP1: receipt for attempt 1 (rejected)\n\nCandidate {cand}."
    assert g(repo, "rev-parse", "HEAD^") == cand
    assert g(repo, "status", "--porcelain") == ""
    assert path.read_bytes() == fmt.dumps(json.loads(path.read_bytes()))


def test_publish_finds_the_repo_root_from_a_subfolder(work):
    repo, base = work
    (repo / "sub").mkdir()
    (repo / "sub" / "keep.txt").write_text("k")
    g(repo, "add", "sub")
    g(repo, "commit", "-q", "-m", "sub")
    path = Path(publish(repo=repo / "sub", entry="FP1", model=MODEL, run_fn=score(base, 0.0)))
    assert path.parent.resolve() == (repo / "receipts" / "FP1").resolve()


def test_run_fn_must_be_callable(work):
    repo, _base = work
    with pytest.raises(PublishError, match="run_fn must be callable"):
        publish(repo=repo, entry="FP1", model=MODEL, run_fn=None)


def test_publish_outside_a_git_tree_is_refused(tmp_path):
    (tmp_path / "plain").mkdir()
    with pytest.raises(PublishError, match="is not a git working tree"):
        publish(repo=tmp_path / "plain", entry="FP1", model=MODEL, run_fn=lambda a, s: 0.5)


@pytest.mark.parametrize(
    ("model", "entry", "match"),
    [({"name": "m"}, "FP1", r"model\.digest"), (MODEL, "F P1", "entry must be")],
)
def test_a_bad_model_or_entry_is_refused(work, model, entry, match):
    repo, base = work
    head = g(repo, "rev-parse", "HEAD")
    with pytest.raises(PublishError, match=match):
        publish(repo=repo, entry=entry, model=model, run_fn=score(base, 0.2))
    assert g(repo, "rev-parse", "HEAD") == head


def test_an_unknown_base_is_refused(work):
    repo, base = work
    with pytest.raises(PublishError, match="there is no ref refs/remotes/origin/nope here"):
        publish(repo=repo, entry="FP1", model=MODEL, run_fn=score(base, 0.2), base="refs/remotes/origin/nope")


def test_the_model_is_recorded_as_given_and_compared_with_the_manifest(work):
    repo, base = work
    with pytest.raises(PublishError, match="the executor used .* but the manifest for FP1 names"):
        publish(repo=repo, entry="FP1", model={"name": "gemma3:4b", "digest": "sha256:00"}, run_fn=score(base, 0.2))
    path = publish(repo=repo, entry="FP1", model=dict(MODEL, extra="dropped"), run_fn=score(base, 0.2))
    assert json.loads(Path(path).read_text())["model"] == MODEL


def test_scores_are_kept_exactly_as_returned(work):
    repo, base = work

    def run_fn(arm, seed):
        if arm == base:
            return 1 if seed == 41 else 0.5
        return Fraction(3, 4)

    r = json.loads(Path(publish(repo=repo, entry="FP1", model=MODEL, run_fn=run_fn)).read_text())
    rows = {row["seed"]: row for row in r["per_seed"]}
    assert rows[41]["baseline"] == 1 and type(rows[41]["baseline"]) is int
    assert rows[17]["baseline"] == 0.5
    assert all(row["candidate"] == 0.75 and type(row["candidate"]) is float for row in r["per_seed"])
    assert [row["seed"] for row in r["per_seed"]] == SEEDS


def test_an_accepted_receipt_says_accepted_in_the_commit_message(work):
    repo, base = work
    publish(repo=repo, entry="FP1", model=MODEL, run_fn=score(base, 0.3))
    assert g(repo, "log", "-1", "--format=%s") == "FP1: receipt for attempt 1 (accepted)"


def test_a_checkout_gate_that_disagrees_with_the_base_gate_is_refused(tmp_path):
    repo, base = make_work(tmp_path, LENIENT_GATE)
    head = g(repo, "rev-parse", "HEAD")
    with pytest.raises(PublishError, match="the checked-out gate gave .* but the base ref's gate gives"):
        publish(repo=repo, entry="FP1", model=MODEL, run_fn=score(base, 0.0))
    assert g(repo, "rev-parse", "HEAD") == head and not (repo / "receipts").exists()


def test_a_base_gate_that_refuses_the_scores_is_a_publish_error(tmp_path):
    repo, base = make_work(tmp_path, PICKY_GATE)
    with pytest.raises(PublishError, match="refuses these scores: this base gate refuses every score"):
        publish(repo=repo, entry="FP1", model=MODEL, run_fn=score(base, 0.2))
    assert not (repo / "receipts").exists()


def test_head_moving_during_scoring_is_refused(work):
    repo, base = work
    moved = []

    def run_fn(arm, seed):
        if not moved:
            g(repo, "commit", "-q", "--allow-empty", "-m", "sneaked in")
            moved.append(True)
        return score(base, 0.2)(arm, seed)

    with pytest.raises(PublishError, match="HEAD moved while the arms were scored"):
        publish(repo=repo, entry="FP1", model=MODEL, run_fn=run_fn)
    assert not (repo / "receipts").exists()


def test_an_untracked_file_does_not_make_the_tree_dirty(work):
    repo, base = work
    (repo / "scratch.txt").write_text("untracked")
    path = publish(repo=repo, entry="FP1", model=MODEL, run_fn=score(base, 0.2))
    assert Path(path).exists() and (repo / "scratch.txt").exists()
    assert g(repo, "show", "--name-only", "--format=", "HEAD").splitlines() == [
        Path(path).resolve().relative_to(repo.resolve()).as_posix()
    ]


def test_the_dirty_message_names_the_changed_files(work):
    repo, base = work
    (repo / "app.txt").write_text("edited\n")
    with pytest.raises(PublishError, match=r"uncommitted changes to tracked files \(app\.txt\)"):
        publish(repo=repo, entry="FP1", model=MODEL, run_fn=score(base, 0.2))


def test_hidden_tracked_files_are_named(work):
    repo, base = work
    g(repo, "update-index", "--skip-worktree", "app.txt")
    with pytest.raises(PublishError, match=r"hidden from git status .* \(app\.txt\)"):
        publish(repo=repo, entry="FP1", model=MODEL, run_fn=score(base, 0.2))


def test_an_existing_receipt_file_is_not_overwritten(work):
    repo, base = work
    cand = g(repo, "rev-parse", "HEAD")
    target = repo / "receipts" / "FP1" / f"FP1-attempt-1-{cand[:12]}.json"
    target.parent.mkdir(parents=True)
    os.symlink("nowhere", target)  # untracked, so the tree is still clean
    with pytest.raises(PublishError, match="already exists; nothing was committed"):
        publish(repo=repo, entry="FP1", model=MODEL, run_fn=score(base, 0.2))
    assert g(repo, "rev-parse", "HEAD") == cand and os.readlink(target) == "nowhere"


def test_a_failed_commit_leaves_nothing_behind(work):
    repo, base = work
    cand = g(repo, "rev-parse", "HEAD")
    # A pre-existing index.lock makes git add fail.
    git_dir = Path(g(repo, "rev-parse", "--absolute-git-dir"))

    def run_fn(arm, seed):
        (git_dir / "index.lock").write_text("")
        return score(base, 0.2)(arm, seed)

    with pytest.raises(PublishError, match="could not commit the receipt"):
        publish(repo=repo, entry="FP1", model=MODEL, run_fn=run_fn)
    (git_dir / "index.lock").unlink()
    assert g(repo, "rev-parse", "HEAD") == cand
    assert list((repo / "receipts").rglob("*.json")) == []
    assert g(repo, "status", "--porcelain", "--untracked-files=all") == ""


def test_the_second_attempt_links_to_the_first(work):
    repo, base = work
    first = Path(publish(repo=repo, entry="FP1", model=MODEL, run_fn=score(base, 0.0)))
    (repo / "app.txt").write_text("v2\n")
    g(repo, "commit", "-q", "-am", "v2")
    second = Path(publish(repo=repo, entry="FP1", model=MODEL, run_fn=score(base, 0.2)))
    r2 = json.loads(second.read_text())
    assert r2["attempt"] == 2 and r2["previous"] == fmt.sha256_bytes(first.read_bytes())
    assert "-attempt-2-" in second.name


# ---------------------------------------------------------------------------------------------------------------
# The score recorder publish wraps run_fn in, and the messages that name files

publish_mod = importlib.import_module("tanishi.publisher.publish")


def test_the_recorder_refuses_arms_and_seeds_outside_the_manifest_and_repeats():
    calls = []

    def run_fn(arm, seed):
        calls.append((arm, seed))
        return 0.5

    rec = publish_mod._Recorder(run_fn, ("a" * 40, "b" * 40), [1, 2, 3, 4, 5])
    assert rec("a" * 40, 1) == 0.5 and rec("b" * 40, 5) == 0.5
    with pytest.raises(PublishError, match="outside the manifest"):
        rec("c" * 40, 1)
    with pytest.raises(PublishError, match="outside the manifest"):
        rec("a" * 40, 6)
    with pytest.raises(PublishError, match=f"asked for {'a' * 12} seed 1 twice"):
        rec("a" * 40, 1)
    assert calls == [("a" * 40, 1), ("b" * 40, 5)]


def test_the_recorder_keeps_ints_and_floats_and_converts_other_numbers():
    values = {1: 1, 2: 0.25, 3: Fraction(1, 8), 4: Decimal("Infinity"), 5: True}
    rec = publish_mod._Recorder(lambda arm, seed: values[seed], ("a" * 40, "b" * 40), list(values))
    for s in values:
        rec("a" * 40, s)
    assert rec.get("a" * 40, 1) == 1 and type(rec.get("a" * 40, 1)) is int
    assert type(rec.get("a" * 40, 2)) is float
    assert rec.get("a" * 40, 3) == 0.125 and type(rec.get("a" * 40, 3)) is float
    assert rec.get("a" * 40, 5) == 1.0 and type(rec.get("a" * 40, 5)) is float
    with pytest.raises(PublishError, match=f"score for {'a' * 12} seed 4 is not finite"):
        rec.get("a" * 40, 4)


def test_at_most_five_dirty_files_are_named(work):
    repo, base = work
    names = [f"f{i}.txt" for i in range(6)]
    for n in names:
        (repo / n).write_text("x")
    g(repo, "add", "-A")
    g(repo, "commit", "-q", "-m", "six files")
    for n in names:
        (repo / n).write_text("changed")
    with pytest.raises(PublishError, match=r"tracked files \(f0\.txt, f1\.txt, f2\.txt, f3\.txt, f4\.txt\); "):
        publish(repo=repo, entry="FP1", model=MODEL, run_fn=score(base, 0.2))
    for n in names:
        g(repo, "update-index", "--assume-unchanged", n)
    with pytest.raises(PublishError, match=r"skip-worktree \(f0\.txt, f1\.txt, f2\.txt, f3\.txt, f4\.txt\); "):
        publish(repo=repo, entry="FP1", model=MODEL, run_fn=score(base, 0.2))


def test_a_one_letter_dirty_file_is_named(work):
    repo, base = work
    (repo / "b").write_text("x")
    g(repo, "add", "b")
    g(repo, "commit", "-q", "-m", "b")
    (repo / "b").write_text("y")
    with pytest.raises(PublishError, match=r"tracked files \(b\); "):
        publish(repo=repo, entry="FP1", model=MODEL, run_fn=score(base, 0.2))


def test_a_staged_rename_names_the_new_path_only(work):
    repo, base = work
    (repo / "abc").write_text("some content that stays the same\n" * 4)
    g(repo, "add", "abc")
    g(repo, "commit", "-q", "-m", "abc")
    g(repo, "mv", "abc", "xyz.txt")
    with pytest.raises(PublishError, match=r"tracked files \(xyz\.txt\); "):
        publish(repo=repo, entry="FP1", model=MODEL, run_fn=score(base, 0.2))


def test_a_hook_that_changes_the_receipt_commit_is_caught(work):
    repo, base = work
    git_dir = Path(g(repo, "rev-parse", "--absolute-git-dir"))
    hook = git_dir / "hooks" / "post-commit"
    hook.parent.mkdir(exist_ok=True)
    # Amend the receipt commit once to add a second file: the parent stays the candidate, the file list does not.
    hook.write_text(
        "#!/bin/sh\n"
        f'[ -f "{git_dir}/amended" ] && exit 0\n'
        f'touch "{git_dir}/amended"\n'
        "echo extra > extra.txt && git add extra.txt && git commit -q --amend --no-edit --no-verify\n"
    )
    hook.chmod(0o755)
    with pytest.raises(PublishError, match="is not exactly one added file on the candidate"):
        publish(repo=repo, entry="FP1", model=MODEL, run_fn=score(base, 0.2))


def test_a_hook_that_adds_a_commit_after_the_receipt_is_caught(work):
    repo, base = work
    git_dir = Path(g(repo, "rev-parse", "--absolute-git-dir"))
    hook = git_dir / "hooks" / "post-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(
        "#!/bin/sh\n"
        f'[ -f "{git_dir}/added" ] && exit 0\n'
        f'touch "{git_dir}/added"\n'
        "git commit -q --allow-empty -m after --no-verify\n"
    )
    hook.chmod(0o755)
    with pytest.raises(PublishError, match="is not exactly one added file on the candidate"):
        publish(repo=repo, entry="FP1", model=MODEL, run_fn=score(base, 0.2))
