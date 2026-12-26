"""F06 breaks: receipts the one-command verify accepts although D6 says it must not, and a publish that scores code
it does not commit.

Written by the F06 breaker (agent/break/f06) against PR #53 (agent/publish/f06 at 9807ed7). Each test fails on that
build and passes on a publisher that meets docs/contracts/F06.md and decision D6 (build/PROGRESS.md):
"verify reads its expected values from the base branch", "the scored code must be the committed code".

Every repo is a throwaway one under tmp_path, with a bare origin next to it. The base branch holds this tree's
`tanishi/publisher/` and gate files, so verify runs as `python -m tanishi.publisher verify` from a fresh clone, as the
contract says. Receipts are written by these tests from the public format, with their own hashlib implementation of
the documented hashes. Git runs with no global or system config. No network, no model.
"""
from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tanishi.observability.attribution import is_real_gain

REPO = Path(__file__).resolve().parents[2]
GATE = ["tanishi/observability/attribution.py", "tanishi/observability/causal.py"]
SEEDS = [41, 17, 29, 5, 33, 8]
MODEL = {"name": "gemma3:4b", "digest": "sha256:" + "ab" * 32}
MANIFEST = {
    "entry": "FX6",
    "exam": ["build/exams/FX6-check.py", "build/exams/FX6-notes.md"],
    "task_set": ["build/exams/FX6-tasks.jsonl"],
    "seeds": SEEDS,
    "model": MODEL,
}
BASE_SCORES = [0.5 + (s % 7) * 0.001 for s in SEEDS]
WEAK = [x + 0.002 for x in BASE_SCORES]      # no real gain
STRONG = [x + 0.2 for x in BASE_SCORES]      # a real gain


# ---------------------------------------------------------------------------------------------------------------------
# A throwaway world: base `main` with the product and one manifest, a bare origin, a working clone
# ---------------------------------------------------------------------------------------------------------------------


class World:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.home = tmp / "home"
        (self.home / ".tanishi").mkdir(parents=True)
        self.env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "TANISHI_HOME": str(self.home / ".tanishi"),
            "TANISHI_CORE_STATE_DB": str(self.home / ".tanishi" / "core_state.db"),
            "TMPDIR": str(tmp),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "f06-breaker",
            "GIT_AUTHOR_EMAIL": "f06-breaker@example.invalid",
            "GIT_COMMITTER_NAME": "f06-breaker",
            "GIT_COMMITTER_EMAIL": "f06-breaker@example.invalid",
            "PYTHONDONTWRITEBYTECODE": "1",
            "OLLAMA_BASE_URL": "http://127.0.0.1:9",
        }
        seed = tmp / "seed"
        seed.mkdir()
        for rel in ["tanishi/__init__.py", "tanishi/observability/__init__.py", *GATE]:
            (seed / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(REPO / rel, seed / rel)
        shutil.copytree(REPO / "tanishi" / "publisher", seed / "tanishi" / "publisher",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        exams = seed / "build" / "exams"
        exams.mkdir(parents=True)
        (exams / "FX6-check.py").write_text("raise SystemExit(1)\n")
        (exams / "FX6-notes.md").write_text("notes\n")
        (exams / "FX6-tasks.jsonl").write_text('{"id": 1}\n')
        (exams / "FX6.json").write_text(json.dumps(MANIFEST, indent=2) + "\n")
        (seed / "app.txt").write_text("v0\n")
        self.git(seed, "init", "-q", "-b", "main")
        self.git(seed, "add", "-A", "-f")
        self.git(seed, "commit", "-q", "-m", "base")
        self.origin = tmp / "origin.git"
        self.git(tmp, "clone", "-q", "--bare", str(seed), str(self.origin))
        self.work = tmp / "work"
        self.git(tmp, "clone", "-q", str(self.origin), str(self.work))
        self.clones = 0

    def git(self, cwd: Path, *args: str) -> str:
        p = subprocess.run(["git", *args], cwd=str(cwd), env=self.env, capture_output=True, text=True, timeout=60,
                           check=False)
        assert p.returncode == 0, f"git {' '.join(args)}: {p.stderr}"
        return p.stdout.strip()

    def head(self, ref: str = "HEAD") -> str:
        return self.git(self.work, "rev-parse", ref)

    def commit(self, files: dict[str, str | bytes], msg: str) -> str:
        for rel, data in files.items():
            p = self.work / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data if isinstance(data, bytes) else data.encode())
        self.git(self.work, "add", "-f", "--", *files)
        self.git(self.work, "commit", "-q", "-m", msg)
        return self.head()

    def verify(self, branch: str, receipt: str) -> tuple[int, str]:
        """`python -m tanishi.publisher verify <receipt>` in a fresh clone of `branch`, with its own tanishi/."""
        self.clones += 1
        clone = self.tmp / f"clone-{self.clones}"
        self.git(self.tmp, "clone", "-q", "--branch", branch, str(self.origin), str(clone))
        p = subprocess.run([sys.executable, "-m", "tanishi.publisher", "verify", receipt], cwd=str(clone),
                           env=self.env, capture_output=True, text=True, timeout=120, check=False)
        return p.returncode, (p.stdout + p.stderr).strip()

    # -- hashes, exactly as docs/contracts/F06.md defines them, through hashlib --------------------------------------

    def blobs(self, commit: str, paths: list[str] | None = None) -> dict[bytes, bytes]:
        out = subprocess.run(["git", "ls-tree", "-r", "-z", "--full-tree", commit], cwd=str(self.work),
                             env=self.env, capture_output=True, check=True).stdout
        entries = {}
        for rec in out.split(b"\0"):
            if rec:
                meta, path = rec.split(b"\t", 1)
                _mode, kind, oid = meta.split()
                if kind == b"blob":
                    entries[path] = oid.decode()
        if paths is not None:
            entries = {p.encode(): entries[p.encode()] for p in paths}
        return {p: subprocess.run(["git", "cat-file", "blob", oid], cwd=str(self.work), env=self.env,
                                  capture_output=True, check=True).stdout for p, oid in entries.items()}

    @staticmethod
    def file_set_hash(contents: dict[bytes, bytes]) -> str:
        h = hashlib.sha256()
        for path in sorted(contents):
            h.update(path + b"\0" + hashlib.sha256(contents[path]).hexdigest().encode() + b"\n")
        return h.hexdigest()

    def receipt(self, *, base: str, cand: str, attempt: int, previous: str | None, scores: list[float],
                manifest: dict | None = None, hashes_at: str | None = None) -> dict:
        m = manifest or MANIFEST
        at = hashes_at or base
        v = dataclasses.asdict(is_real_gain(list(BASE_SCORES), list(scores)))
        for k in ("effect", "noise", "threshold"):
            v[k] = float(v[k])
        return {
            "schema": "tanishi.receipt/v1",
            "entry": m["entry"],
            "attempt": attempt,
            "previous": previous,
            "candidate": {"commit": cand, "sha256": self.file_set_hash(self.blobs(cand))},
            "baseline": {"commit": base, "sha256": self.file_set_hash(self.blobs(base))},
            "exam": {"paths": list(m["exam"]), "sha256": self.file_set_hash(self.blobs(at, m["exam"]))},
            "task_set": {"paths": list(m["task_set"]), "sha256": self.file_set_hash(self.blobs(at, m["task_set"]))},
            "gate": {"paths": list(GATE), "sha256": self.file_set_hash(self.blobs(at, GATE))},
            "model": dict(m["model"]),
            "seeds": list(m["seeds"]),
            "per_seed": [{"seed": s, "baseline": b, "candidate": c}
                         for s, b, c in zip(m["seeds"], BASE_SCORES, scores)],
            "verdict": v,
            "decision": "accepted" if v["real"] else "rejected",
            "created": "2026-12-26T00:00:00Z",
        }


def dump(receipt: dict) -> bytes:
    return (json.dumps(receipt, indent=2) + "\n").encode()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


# ---------------------------------------------------------------------------------------------------------------------
# 1. The base ref: `origin/main` can name a ref the PR author controls
# ---------------------------------------------------------------------------------------------------------------------


def _forge_against_an_edited_manifest(w: World, branch: str) -> tuple[str, str]:
    """On `branch`: a commit that edits the manifest (another model digest), a candidate, and a receipt that is
    consistent with the edited manifest. Returns (edited-manifest commit, receipt path)."""
    edited = dict(MANIFEST, model={"name": MODEL["name"], "digest": "sha256:" + "cd" * 32})
    forged_base = w.commit({"build/exams/FX6.json": json.dumps(edited, indent=2) + "\n"}, "edit the manifest")
    cand = w.commit({"app.txt": "v1\n"}, "candidate")
    r = w.receipt(base=forged_base, cand=cand, attempt=1, previous=None, scores=STRONG, manifest=edited)
    path = "receipts/FX6/attempt-1.json"
    w.commit({path: dump(r)}, "receipt judged against the edited manifest")
    return forged_base, path


def test_a_tag_named_origin_main_does_not_become_the_base_verify_reads(world):
    """A PR author who can push a branch can push a tag. Git resolves `origin/main` as refs/tags/origin/main before
    refs/remotes/origin/main, and a clone fetches the tag. Verify then reads the manifest, exam, task set and gate
    from a commit the PR chose, so a receipt forged against an edited manifest verifies. D6: verify reads its
    expected values from the base branch."""
    w = world
    w.git(w.work, "checkout", "-q", "-b", "agent/x/fx6")
    forged_base, path = _forge_against_an_edited_manifest(w, "agent/x/fx6")
    w.git(w.work, "push", "-q", "origin", "agent/x/fx6")
    rc, out = w.verify("agent/x/fx6", path)
    assert rc == 1, f"precondition: without the tag the forgery is rejected, got exit {rc}: {out[-300:]}"

    w.git(w.work, "tag", "origin/main", forged_base)
    w.git(w.work, "push", "-q", "origin", "refs/tags/origin/main")
    rc, out = w.verify("agent/x/fx6", path)
    assert rc == 1, (
        "verify accepted a receipt judged against a manifest the PR edited, because a tag named origin/main "
        f"shadowed the remote base branch (exit {rc}): {out[-300:]}"
    )
    assert "Traceback" not in out


def test_a_pr_branch_named_origin_main_does_not_become_the_base_verify_reads(world):
    """The same hole through the branch name: a PR whose branch is called `origin/main`, checked out in a fresh clone
    (`git clone --branch origin/main`, or `gh pr checkout`), is a local refs/heads/origin/main, which git prefers to
    refs/remotes/origin/main. Verify then takes the PR's own head as the base."""
    w = world
    w.git(w.work, "checkout", "-q", "-b", "origin/main")
    _forged_base, path = _forge_against_an_edited_manifest(w, "origin/main")
    w.git(w.work, "push", "-q", "origin", "refs/heads/origin/main:refs/heads/origin/main")
    rc, out = w.verify("origin/main", path)
    assert rc == 1, (
        "verify accepted a receipt judged against a manifest the PR edited, because the PR's branch name "
        f"origin/main shadowed the remote base branch (exit {rc}): {out[-300:]}"
    )
    assert "Traceback" not in out


# ---------------------------------------------------------------------------------------------------------------------
# 2. The attempt history: receipts already on the base branch can be dropped by the PR
# ---------------------------------------------------------------------------------------------------------------------


def _base_with_a_rejected_attempt(w: World) -> tuple[str, bytes]:
    """main gains a rejected attempt-1 receipt for FX6 (as after an earlier PR). Returns (new base, its bytes)."""
    b0 = w.head("origin/main")
    w.git(w.work, "checkout", "-q", "-b", "earlier", "origin/main")
    cand = w.commit({"app.txt": "earlier try\n"}, "earlier candidate")
    r1 = dump(w.receipt(base=b0, cand=cand, attempt=1, previous=None, scores=WEAK))
    w.commit({"receipts/FX6/attempt-1.json": r1}, "FX6 attempt 1 (rejected)")
    w.git(w.work, "push", "-q", "origin", "HEAD:main")
    w.git(w.work, "fetch", "-q", "origin")
    return w.head("origin/main"), r1


@pytest.mark.parametrize("how", ["deleted", "relabelled"])
def test_a_pr_cannot_drop_an_attempt_receipt_that_is_on_the_base_branch(world, how):
    """The base branch holds a rejected attempt 1. The PR deletes that receipt (or rewrites its `entry` so it no
    longer counts) and publishes its acceptance as a fresh attempt 1 with previous null. Verify checks the chain only
    among the files the PR left in its own tree, so the attempt count resets: the PR's own copy of the history is
    trusted over the base branch's. The genuine continuation (attempt 2, previous = sha256 of the base receipt) is
    the control and must still verify."""
    w = world
    base, r1 = _base_with_a_rejected_attempt(w)

    w.git(w.work, "checkout", "-q", "-b", "agent/x/control", base)
    cand = w.commit({"app.txt": "v1\n"}, "candidate")
    good = w.receipt(base=base, cand=cand, attempt=2, previous=sha256(r1), scores=STRONG)
    w.commit({"receipts/FX6/attempt-2.json": dump(good)}, "FX6 attempt 2")
    w.git(w.work, "push", "-q", "origin", "agent/x/control")
    rc, out = w.verify("agent/x/control", "receipts/FX6/attempt-2.json")
    assert rc == 0, f"control: the genuine attempt 2 must verify, got exit {rc}: {out[-300:]}"

    w.git(w.work, "checkout", "-q", "-b", "agent/x/reset", base)
    if how == "deleted":
        w.git(w.work, "rm", "-q", "receipts/FX6/attempt-1.json")
        w.git(w.work, "commit", "-q", "-m", "tidy receipts")
    else:
        relabelled = dict(json.loads(r1), entry="FX6-retired")
        w.commit({"receipts/FX6/attempt-1.json": dump(relabelled)}, "retire an old receipt")
    cand = w.commit({"app.txt": "v1\n"}, "candidate")
    reset = w.receipt(base=base, cand=cand, attempt=1, previous=None, scores=STRONG)
    w.commit({"receipts/FX6/fresh-attempt-1.json": dump(reset)}, "FX6 attempt 1 again")
    w.git(w.work, "push", "-q", "origin", "agent/x/reset")
    rc, out = w.verify("agent/x/reset", "receipts/FX6/fresh-attempt-1.json")
    assert rc == 1, (
        f"verify accepted attempt 1 again after the PR {how} the attempt-1 receipt that is on the base branch "
        f"(exit {rc}): {out[-300:]}"
    )
    assert "Traceback" not in out


# ---------------------------------------------------------------------------------------------------------------------
# 3. publish: a dirty tree hidden from `git status` is scored, and the clean commit is what the receipt hashes
# ---------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_publish_refuses_a_change_hidden_from_git_status(world, monkeypatch, flag):
    """The contract: "If the working tree has uncommitted changes to tracked files, publish raises ... because the
    scored code would not be the committed code." Marking the changed file with `git update-index {flag}` hides it
    from `git status`, which is all the publisher asks. The executor then scores the uncommitted file while the
    receipt hashes and commits the clean candidate."""
    from tanishi.publisher import publish

    w = world
    for k, v in w.env.items():
        if k.startswith("GIT_") or k in ("HOME", "TANISHI_HOME", "TANISHI_CORE_STATE_DB"):
            monkeypatch.setenv(k, v)
    base = w.head("origin/main")
    w.git(w.work, "checkout", "-q", "-b", "agent/x/hidden")
    cand = w.commit({"app.txt": "committed\n"}, "candidate")
    (w.work / "app.txt").write_text("not committed: this is what the executor scores\n")
    w.git(w.work, "update-index", flag, "app.txt")
    assert w.git(w.work, "status", "--porcelain") == "", "precondition: git status shows nothing"

    scored = []

    def run_fn(arm: str, seed: int) -> float:
        scored.append((w.work / "app.txt").read_text())
        return BASE_SCORES[SEEDS.index(seed)] + (0.2 if arm == cand else 0.0)

    try:
        path = publish(repo=w.work, entry="FX6", model=dict(MODEL), run_fn=run_fn, base=base)
    except Exception:  # noqa: BLE001 - any refusal is correct here
        path = None
    assert path is None, (
        f"publish wrote {path} for {cand[:12]} although the tracked file app.txt differs from the commit "
        f"(hidden with {flag}); the executor scored {scored[:1]!r}"
    )
    assert w.head() == cand, "publish committed a receipt"


# ---------------------------------------------------------------------------------------------------------------------
# 4. An accepted receipt vouches for code that was committed after its candidate
# ---------------------------------------------------------------------------------------------------------------------


def test_an_accepted_receipt_does_not_vouch_for_code_committed_after_its_candidate(world):
    """The PR publishes an accepted receipt for candidate A, then commits code B that was never scored. Verify only
    asks that the candidate is an ancestor of HEAD, so the accepted receipt still verifies at a HEAD whose code is
    not the code the gate judged, and merging the PR merges B. A rejected earlier attempt followed by later
    commits is fine (the check needs that); an acceptance must cover HEAD's code, with nothing but receipt files
    committed after its candidate.

    Note for the lead: the contract's wording ("candidate.commit ... is HEAD or an ancestor of HEAD") permits this,
    so the contract needs the narrower rule for accepted receipts before a builder can fix it."""
    w = world
    base = w.head("origin/main")
    w.git(w.work, "checkout", "-q", "-b", "agent/x/later")
    cand = w.commit({"app.txt": "v1\n"}, "candidate")
    path = "receipts/FX6/attempt-1.json"
    w.commit({path: dump(w.receipt(base=base, cand=cand, attempt=1, previous=None, scores=STRONG))}, "receipt")
    w.git(w.work, "push", "-q", "origin", "agent/x/later")
    rc, out = w.verify("agent/x/later", path)
    assert rc == 0, f"control: the accepted receipt verifies at its own receipt commit, got exit {rc}: {out[-300:]}"

    w.commit({"app.txt": "never scored\n", "tanishi/unjudged.py": "VALUE = 1\n"}, "unjudged change after the receipt")
    w.git(w.work, "push", "-q", "origin", "agent/x/later")
    rc, out = w.verify("agent/x/later", path)
    assert rc == 1, (
        f"verify accepted an accepted receipt for {cand[:12]} at a HEAD that adds unscored code after it "
        f"(exit {rc}): {out[-300:]}"
    )
    assert "Traceback" not in out


# ---------------------------------------------------------------------------------------------------------------------
# Positive control for the whole file: a genuine receipt verifies, so the failures above are not a broken harness
# ---------------------------------------------------------------------------------------------------------------------


def test_harness_control_a_genuine_two_attempt_history_verifies(world):
    w = world
    base = w.head("origin/main")
    w.git(w.work, "checkout", "-q", "-b", "agent/x/genuine")
    ca = w.commit({"app.txt": "a\n"}, "candidate a")
    r1 = dump(w.receipt(base=base, cand=ca, attempt=1, previous=None, scores=WEAK))
    w.commit({"receipts/FX6/attempt-1.json": r1}, "receipt 1")
    cb = w.commit({"app.txt": "b\n"}, "candidate b")
    r2 = w.receipt(base=base, cand=cb, attempt=2, previous=sha256(r1), scores=STRONG)
    w.commit({"receipts/FX6/attempt-2.json": dump(r2)}, "receipt 2")
    w.git(w.work, "push", "-q", "origin", "agent/x/genuine")
    for path in ("receipts/FX6/attempt-1.json", "receipts/FX6/attempt-2.json"):
        rc, out = w.verify("agent/x/genuine", path)
        assert rc == 0, f"{path}: exit {rc}: {out[-300:]}"
    tampered = copy.deepcopy(r2)
    tampered["per_seed"][0]["candidate"] += 0.0005
    w.commit({"receipts/FX6/attempt-2.json": dump(tampered)}, "tampered")
    w.git(w.work, "push", "-q", "origin", "agent/x/genuine")
    rc, _ = w.verify("agent/x/genuine", "receipts/FX6/attempt-2.json")
    assert rc == 1
