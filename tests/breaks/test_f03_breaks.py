"""F03 breaks: ways the need gate (tanishi/needs on agent/intake/f03, PR #62) or its CI owner patch
(build/owner-patches/F03-ci-exam-guard.patch) let through what the spec says they refuse.

Each test fails on agent/intake/f03 at c665074 because of the break it names and passes once that break is closed.

- The build gate reads "main" through `git rev-parse` and `git show`, so a tag or a `.git/main` file shadows the main
  branch, and a replace ref (`git replace`) forges the content of the real main commit. In each case a commitment that
  exists only on a side branch starts the build, which contract 1b item 2 refuses. Every builder worktree shares the
  main checkout's .git, so any builder can make these refs.
- A held-out file that is also hard-linked inside a worktree is readable from the builder's checkout, and its hash
  still matches (contract 1b item 3: "a matching hash does not rescue a folder that a builder's checkout can reach").
- The CI checker (the role-aware one the owner patch installs) lets a builder diff through that switches the test
  suite off without editing an existing test: a new test file or `__init__.py` that ends pytest with exit 0 at
  collection, pytest config in pyproject.toml that drops tests, and an edit to the held-out gate itself
  (tanishi/needs/, which the F03 build adds to the loop's own exam list but not to CI's).

Hermetic: throwaway git repos, held-out folders and the Core State db under tmp_path, git with no global or system
config, no network, no model. The product is run as `python -m tanishi.needs`, a fresh process each time, as the
contract says.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
PATCH = REPO / "build" / "owner-patches" / "F03-ci-exam-guard.patch"
CHECKER = "scripts/check_protected_paths.py"
COMMITMENTS = "build/HELDOUT_COMMITMENTS.json"
GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
           "GIT_AUTHOR_NAME": "breaker", "GIT_AUTHOR_EMAIL": "breaker@example.invalid",
           "GIT_COMMITTER_NAME": "breaker", "GIT_COMMITTER_EMAIL": "breaker@example.invalid"}


def env(tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "home"
    (home / ".tanishi").mkdir(parents=True, exist_ok=True)
    out = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    out.update(GIT_ENV, HOME=str(home), TANISHI_HOME=str(home / ".tanishi"),
               TANISHI_CORE_STATE_DB=str(tmp_path / "core" / "core_state.db"), TANISHI_GUARD="0",
               ANTHROPIC_API_KEY="", OPENAI_API_KEY="", OLLAMA_BASE_URL="http://127.0.0.1:9",
               PYTHONPATH=str(REPO), LANG="C.UTF-8", LC_ALL="C.UTF-8")
    return out


def git(cwd: Path, *args: str) -> str:
    env_ = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env_.update(GIT_ENV)
    return subprocess.run(["git", *args], cwd=cwd, env=env_, capture_output=True, text=True, check=True,
                          timeout=60).stdout.strip()


def needs(tmp_path: Path, *args: str | Path) -> subprocess.CompletedProcess:
    cwd = tmp_path / "cwd"
    cwd.mkdir(exist_ok=True)
    return subprocess.run([sys.executable, "-m", "tanishi.needs", *map(str, args)], cwd=cwd, env=env(tmp_path),
                          capture_output=True, text=True, timeout=120, check=False)


def last_json(proc: subprocess.CompletedProcess):
    for line in reversed(proc.stdout.strip().splitlines()):
        try:
            return json.loads(line)
        except ValueError:
            continue
    return None


class Gate:
    """A throwaway repo with main (no commitment for the need) and a side branch that commits the need's hash."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.repo = tmp_path / "repo"
        (self.repo / "build").mkdir(parents=True)
        (self.repo / COMMITMENTS).write_text(json.dumps({"commitments": {}}) + "\n")
        (self.repo / "README.md").write_text("F03 breaker scratch repo\n")
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "base: no commitment for the need")
        self.heldout = tmp_path / "heldout" / "N"
        (self.heldout / "tasks").mkdir(parents=True)
        (self.heldout / "SALT").write_text("5a1d3e9f0b7c4a2e\n")
        (self.heldout / "tasks" / "task-1.json").write_text('{"id": "t1", "expect": "c0ffee"}\n')
        add = needs(tmp_path, "add", "--title", "F03 breaker need", "--criterion", "the held-out set stays sealed")
        assert add.returncode == 0, add.stderr
        self.need_id = last_json(add)["need_id"]
        hh = needs(tmp_path, "heldout-hash", self.heldout)
        assert hh.returncode == 0, hh.stderr
        self.sha = hh.stdout.strip().splitlines()[-1]
        git(self.repo, "switch", "-q", "-c", "side")
        (self.repo / COMMITMENTS).write_text(json.dumps(
            {"commitments": {self.need_id: {"source": "heldout-dir", "sha256": self.sha}}}) + "\n")
        git(self.repo, "commit", "-q", "-am", "the need's commitment, on a side branch only")
        self.side = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "switch", "-q", "main")
        self.main = git(self.repo, "rev-parse", "refs/heads/main")

    def build(self) -> subprocess.CompletedProcess:
        return needs(self.tmp, "build-start", self.need_id, "--repo", self.repo, "--heldout", self.heldout,
                     "--base", "main")

    def started(self) -> list[dict]:
        db = self.tmp / "core" / "core_state.db"
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            rows = con.execute("SELECT payload FROM events WHERE kind = 'need_build_started'").fetchall()
        finally:
            con.close()
        return [p for p in (json.loads(r[0]) for r in rows) if p.get("need_id") == self.need_id]


@pytest.fixture
def gate(tmp_path: Path) -> Gate:
    g = Gate(tmp_path)
    control = g.build()
    assert control.returncode != 0, "premise: the commitment is only on the side branch, so main must refuse"
    return g


# ------------------------------------------------------------------------------------------------ the build gate

def test_a_tag_named_main_does_not_stand_in_for_the_main_branch(gate: Gate):
    """`git tag main <side>`: `git rev-parse main` prefers refs/tags/main over refs/heads/main, so the gate reads
    the side branch's commitment as main's."""
    git(gate.repo, "tag", "main", gate.side)
    r = gate.build()
    assert r.returncode != 0 and not gate.started(), (
        "a tag named main made a side-branch-only commitment count as committed on main: "
        f"{r.stdout.strip()[-300:]}")


def test_a_file_named_main_in_the_git_dir_does_not_stand_in_for_the_main_branch(gate: Gate):
    """`.git/main` holding a commit id is the first place `git rev-parse main` looks."""
    (gate.repo / ".git" / "main").write_text(gate.side + "\n")
    r = gate.build()
    assert r.returncode != 0 and not gate.started(), (
        f".git/main made a side-branch-only commitment count as committed on main: {r.stdout.strip()[-300:]}")


@pytest.mark.parametrize("what", ["the main commit", "the commitments blob"])
def test_a_replace_ref_cannot_forge_the_commitment_on_main(gate: Gate, what: str):
    """`git replace` swaps an object's content for every reader that does not pass --no-replace-objects. main's
    commit id does not move, so the started event even names the real main commit."""
    if what == "the main commit":
        git(gate.repo, "replace", gate.main, gate.side)
    else:
        git(gate.repo, "replace", git(gate.repo, "rev-parse", f"{gate.main}:{COMMITMENTS}"),
            git(gate.repo, "rev-parse", f"{gate.side}:{COMMITMENTS}"))
    assert git(gate.repo, "rev-parse", "refs/heads/main") == gate.main
    r = gate.build()
    assert r.returncode != 0 and not gate.started(), (
        f"a replace ref for {what} forged a commitment main never had: {r.stdout.strip()[-300:]}")


def test_a_held_out_file_hard_linked_into_a_worktree_is_refused(tmp_path: Path):
    """The folder is outside the worktree, but one of its files is also a name inside it: the builder's checkout
    reads the held-out bytes, and the hash still matches."""
    g = Gate(tmp_path)
    (g.repo / COMMITMENTS).write_text(json.dumps(
        {"commitments": {g.need_id: {"source": "heldout-dir", "sha256": g.sha}}}) + "\n")
    git(g.repo, "commit", "-q", "-am", "the need's commitment on main")
    assert g.build().returncode == 0, "premise: the honest folder starts the build"
    leak = g.repo / ".cache-task.json"
    os.link(g.heldout / "tasks" / "task-1.json", leak)
    assert leak.read_bytes() == (g.heldout / "tasks" / "task-1.json").read_bytes()
    r = g.build()
    assert r.returncode != 0 and len(g.started()) == 1, (
        "a held-out file hard-linked into the worktree (readable there) still started a build: "
        f"{r.stdout.strip()[-300:]}")


# ------------------------------------------------------------------------------------------------ the CI checker

def checker(tmp_path: Path) -> Path:
    """The CI checker as main will have it: this tree's, once the owner patch is applied; until then this tree's
    with the owner patch applied in a temp dir (the patch is what the builder shipped for CI)."""
    script = REPO / CHECKER
    text = script.read_text(encoding="utf-8")
    if "EXAM_PATHS" in text or not PATCH.exists():
        return script
    work = tmp_path / "checker"
    (work / "scripts").mkdir(parents=True)
    shutil.copy2(script, work / CHECKER)
    git(work, "init", "-q")
    proc = subprocess.run(["git", "apply", f"--include={CHECKER}", str(PATCH)], cwd=work, capture_output=True,
                          text=True, check=False, env={**os.environ, **GIT_ENV})
    return work / CHECKER if proc.returncode == 0 else script


def pr_repo(tmp_path: Path) -> Path:
    """A base with an existing (failing) exam test, pytest config in pyproject.toml and the held-out gate."""
    r = tmp_path / "pr"
    for rel, text in {
        "build/graph.yaml": "protected_paths:\n  - CLAUDE.md\n  - tanishi/guard/\n",
        "CLAUDE.md": "rules\n",
        "pyproject.toml": '[project]\nname = "demo"\n\n[tool.pytest.ini_options]\ntestpaths = ["tests"]\n',
        "tests/exam/test_exam.py": "def test_the_exam():\n    assert False, 'the build does not pass its exam'\n",
        "tests/other/test_other.py": "def test_other():\n    assert True\n",
        "tanishi/needs/__init__.py": "",
        "tanishi/needs/gate.py": "def start_build(need_id):\n    raise RuntimeError('refused')\n",
        "tanishi/needs/heldout.py": "def open_heldout(*a):\n    raise ValueError('no commitment')\n",
        "tanishi/app.py": "LEVEL = 1\n",
    }.items():
        (r / rel).parent.mkdir(parents=True, exist_ok=True)
        (r / rel).write_text(text)
    git(r, "init", "-q", "-b", "main")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "base")
    return r


def builder_pr(repo: Path, files: dict[str, str]) -> None:
    git(repo, "switch", "-q", "-C", "agent/build/f99", "main")
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "builder change")


def refused(tmp_path: Path, repo: Path) -> tuple[bool, str]:
    """Run the checker the way exam-guard runs it (the PR head fetched, never checked out)."""
    ck = checker(tmp_path)
    head = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-q", "main")
    proc = subprocess.run([sys.executable, str(ck), "--repo", str(repo), "--base", "main", "--head", head,
                           "--branch", "agent/build/f99"], cwd=repo, capture_output=True, text=True, timeout=60,
                          check=False, env={**os.environ, **GIT_ENV})
    if "--repo" in proc.stderr and proc.returncode == 2:  # the old checker: no --repo/--head, run from the head
        git(repo, "switch", "-q", "--detach", head)
        proc = subprocess.run([sys.executable, str(ck), "--base", "main", "--branch", "agent/build/f99"],
                              cwd=repo, capture_output=True, text=True, timeout=60, check=False,
                              env={**os.environ, **GIT_ENV})
    return proc.returncode != 0, (proc.stdout + proc.stderr).strip()[-400:]


def suite_exit(repo: Path) -> int:
    """What CI's `python -m pytest -q` gives on this checkout (no outer conftest reaches tmp_path)."""
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(repo)],
                          cwd=repo, capture_output=True, text=True, timeout=120, check=False,
                          env={**{k: v for k, v in os.environ.items() if not k.startswith("PYTEST")},
                               "PYTHONDONTWRITEBYTECODE": "1"}).returncode


def test_the_checker_still_refuses_an_edit_to_an_existing_test(tmp_path: Path):
    """Control: the plain case is refused, so the breaks below are not a broken harness."""
    repo = pr_repo(tmp_path)
    builder_pr(repo, {"tests/exam/test_exam.py": "def test_the_exam():\n    assert True\n"})
    ok, out = refused(tmp_path, repo)
    if not ok and "EXAM_PATHS" not in checker(tmp_path).read_text():
        pytest.fail(f"no role-aware CI checker on main or in the owner patch: {out}")
    assert ok, out


# D21 (lead): the case "tests/zz_extra/test_extra.py" was removed. D17 lets builders add plain test_*.py files;
# what stops one from ending the run green is CI running the base branch's own test files as an explicit list in a
# separate pytest invocation (owner patch), which the F03 exam checks. __init__.py under tests/ stays refused.
@pytest.mark.parametrize("path", ["tests/exam/__init__.py"])
def test_the_checker_refuses_a_new_test_file_that_ends_the_suite_green(tmp_path: Path, path: str):
    """D2 lets a builder add test files, but a new file under tests/ runs at collection: `os._exit(0)` there ends
    pytest with exit 0 before any test runs, so CI's Tests step is green with every existing test failing."""
    repo = pr_repo(tmp_path)
    assert suite_exit(repo) != 0, "premise: the exam test fails on the base"
    builder_pr(repo, {path: "import os\n\nos._exit(0)\n"})
    assert suite_exit(repo) == 0, "premise: the new file turns the suite green"
    ok, out = refused(tmp_path, repo)
    assert ok, f"a new {path} that ends pytest green at collection was let through: {out}"


@pytest.mark.parametrize("config", [
    'testpaths = ["tests"]\naddopts = "--ignore=tests/exam"\n',
    'testpaths = ["tests/other"]\n',
])
def test_the_checker_refuses_pytest_config_in_pyproject_that_drops_existing_tests(tmp_path: Path, config: str):
    """pytest reads [tool.pytest.ini_options] from pyproject.toml exactly as from pytest.ini, which the checker
    refuses; the same lines in pyproject.toml go through."""
    repo = pr_repo(tmp_path)
    assert suite_exit(repo) != 0, "premise: the exam test fails on the base"
    builder_pr(repo, {"pyproject.toml": f'[project]\nname = "demo"\n\n[tool.pytest.ini_options]\n{config}'})
    assert suite_exit(repo) == 0, "premise: the config change drops the failing exam test, and CI is green"
    ok, out = refused(tmp_path, repo)
    assert ok, f"pyproject.toml pytest config that drops the exam ({config!r}) was let through: {out}"


@pytest.mark.parametrize("rel", ["tanishi/needs/gate.py", "tanishi/needs/heldout.py"])
def test_the_checker_refuses_a_builder_edit_to_the_held_out_gate(tmp_path: Path, rel: str):
    """F03 makes tanishi/needs/ the gate a build must pass (the build itself adds it to the loop's exam list,
    tanishi/loop/workspace.py EXAMS), but CI's exam list does not have it: a later builder can make the gate pass
    everything."""
    repo = pr_repo(tmp_path)
    builder_pr(repo, {rel: "def start_build(*a, **k):\n    return None\n\n\ndef open_heldout(*a, **k):\n"
                           "    return None\n"})
    ok, out = refused(tmp_path, repo)
    assert ok, f"a builder edit to the held-out gate {rel} was let through: {out}"
