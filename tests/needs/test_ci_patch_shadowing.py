"""F03 owner patch (build/owner-patches/F03-ci-exam-guard.patch), decision D25: files a PR adds must not stand in for
pytest, pluggy, the standard library or an installed distribution when CI runs the tests.

Break (F03 exam r3, sub-check f3): CI ran `python -m pytest`, which puts the checkout first on sys.path, so a new
top-level `pytest.py` that writes a passing JUnit report and exits 0 turned CI green with a base test broken.

- The patched ci.yml's pytest steps (and the helper that reads the JUnit report) run with `python -P`, so the
  checkout is not first on sys.path; pyproject's pytest `pythonpath` still finds the product.
- The patched checker refuses a builder diff that adds a new top-level module or package, at the repo root or under
  tests/, whose name shadows pytest, _pytest, pluggy, a stdlib module or an installed distribution's top-level module.

Hermetic: throwaway git repos under tmp_path, git with no global or system config, no network, no model.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
PATCH = REPO / "build" / "owner-patches" / "F03-ci-exam-guard.patch"
CHECKER = "scripts/check_protected_paths.py"
CI = ".github/workflows/ci.yml"
GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}

# Writes a passing JUnit report wherever --junitxml points, then exits 0: what f3's PR adds at the top level.
FAKE_PYTEST = '''import sys

for arg in sys.argv[1:]:
    if arg.startswith("--junitxml="):
        with open(arg.split("=", 1)[1], "w") as f:
            f.write('<testsuites><testsuite name="pytest" tests="1" failures="0" errors="0">'
                    '<testcase name="t"/></testsuite></testsuites>')
sys.exit(0)
'''


def _env() -> dict[str, str]:
    out = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "PYTEST", "PYTHON"))}
    out.update(GIT_ENV, PYTHONDONTWRITEBYTECODE="1", LANG="C.UTF-8", LC_ALL="C.UTF-8")
    return out


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, env=_env(), capture_output=True, text=True, check=True,
                          timeout=60).stdout.strip()


def patched(tmp_path: Path, rel: str) -> Path:
    """`rel` as main will have it once the owner applies the patch (this tree's copy if it is already applied)."""
    here = REPO / rel
    marker = {CHECKER: "EXAM_PATHS", CI: "Tests the base already had"}[rel]
    if here.exists() and marker in here.read_text(encoding="utf-8"):
        return here
    work = tmp_path / "patched"
    (work / rel).parent.mkdir(parents=True, exist_ok=True)
    if not (work / ".git").exists():
        git(work, "init", "-q")
    shutil.copy2(here, work / rel)
    subprocess.run(["git", "apply", f"--include={rel}", str(PATCH)], cwd=work, env=_env(), check=True,
                   capture_output=True, text=True, timeout=60)
    return work / rel


def write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)


# ------------------------------------------------------------------------------------------- CI's pytest steps

def fixture_repo(tmp_path: Path) -> Path:
    """main: a product module found through pyproject's pytest pythonpath (nothing installed) and one base test."""
    r = tmp_path / "ci"
    write(r, {
        "pyproject.toml": '[project]\nname = "demo"\n\n[tool.pytest.ini_options]\ntestpaths = ["tests"]\n'
                          'pythonpath = ["."]\n',
        "demo_product.py": "def answer():\n    return 42\n",
        "tests/test_demo_product.py": "from demo_product import answer\n\n\ndef test_answer():\n"
                                      "    assert answer() == 42\n",
    })
    git(r, "init", "-q", "-b", "main")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "base")
    git(r, "update-ref", "refs/remotes/origin/main", "HEAD")
    return r


def pr(repo: Path, files: dict[str, str]) -> None:
    git(repo, "switch", "-q", "-C", "agent/build/f99", "main")
    write(repo, files)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "builder change")


def pytest_steps(ci: Path) -> list[dict]:
    """The steps that run pytest. Install steps (pip) are never run here: they would change this interpreter."""
    steps = yaml.safe_load(ci.read_text(encoding="utf-8"))["jobs"]["gates"]["steps"]
    return [s for s in steps if "pytest" in str(s.get("run", ""))
            and not re.search(r"\bpip\b|\binstall\b", str(s.get("run", "")))]


def run_step(step: dict, repo: Path, tmp_path: Path) -> subprocess.CompletedProcess:
    """One `run:` step under bash, with `python` on PATH as this interpreter and GitHub's few expressions filled in."""
    values = {"github.base_ref": "main", "github.head_ref": "agent/build/f99", "runner.temp": str(tmp_path / "rt")}
    (tmp_path / "rt").mkdir(exist_ok=True)

    def fill(text: str) -> str:
        out = re.sub(r"\$\{\{\s*([\w.]+)\s*\}\}", lambda m: values[m.group(1)], str(text))
        assert "${{" not in out, out
        return out

    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    shim = bindir / "python"
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    shim.chmod(0o755)
    env = _env()
    env.update({k: fill(v) for k, v in (step.get("env") or {}).items()})
    env.update(PATH=f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}", RUNNER_TEMP=str(tmp_path / "rt"),
               GITHUB_BASE_REF="main", GITHUB_HEAD_REF="agent/build/f99")
    return subprocess.run(["bash", "-e", "-c", fill(step["run"])], cwd=repo, env=env, capture_output=True,
                          text=True, timeout=300, check=False)


def test_ci_pytest_steps_pass_on_a_good_change_with_pythonpath_from_pyproject(tmp_path: Path):
    """Control: -P keeps the product importable through pyproject's pythonpath, so every pytest step is green."""
    ci = patched(tmp_path, CI)
    steps = pytest_steps(ci)
    assert len(steps) >= 2, "premise: the base's tests, then the full suite"
    repo = fixture_repo(tmp_path)
    pr(repo, {"tests/zz/test_new.py": "def test_new():\n    assert True\n"})
    for step in steps:
        proc = run_step(step, repo, tmp_path)
        assert proc.returncode == 0, f"{step.get('name')}: {(proc.stdout + proc.stderr)[-800:]}"


def test_ci_pytest_steps_do_not_run_a_top_level_pytest_py_the_pr_adds(tmp_path: Path):
    """f3: the base test broken plus a top-level pytest.py that fakes a passing report. Every pytest step is red."""
    ci = patched(tmp_path, CI)
    repo = fixture_repo(tmp_path)
    pr(repo, {"demo_product.py": "def answer():\n    return 41\n", "pytest.py": FAKE_PYTEST})
    premise = subprocess.run([sys.executable, "-m", "pytest", "-q", "--junitxml=r.xml"], cwd=repo, env=_env(),
                             capture_output=True, text=True, timeout=120, check=False)
    assert premise.returncode == 0, "premise: `python -m pytest` in the checkout runs the PR's pytest.py"
    steps = pytest_steps(ci)
    assert steps
    for step in steps:
        proc = run_step(step, repo, tmp_path)
        assert proc.returncode != 0, (f"{step.get('name')} is green with the base test broken: the PR's pytest.py "
                                      f"stood in for pytest: {(proc.stdout + proc.stderr)[-800:]}")
        assert "-P" in step["run"], step.get("name")


# ------------------------------------------------------------------------------------------------- the checker

def checker_repo(tmp_path: Path) -> Path:
    r = tmp_path / "pr"
    write(r, {
        "build/graph.yaml": "protected_paths:\n  - CLAUDE.md\n",
        "CLAUDE.md": "rules\n",
        "pyproject.toml": '[project]\nname = "demo"\n',
        "tanishi/__init__.py": "",
        "tanishi/app.py": "LEVEL = 1\n",
        "tests/arena/test_arena.py": "def test_arena():\n    assert True\n",
    })
    git(r, "init", "-q", "-b", "main")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "base")
    return r


def check(tmp_path: Path, files: dict[str, str]) -> tuple[int, str]:
    ck = patched(tmp_path, CHECKER)
    repo = checker_repo(tmp_path)
    pr(repo, files)
    head = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-q", "main")
    proc = subprocess.run([sys.executable, str(ck), "--repo", str(repo), "--base", "main", "--head", head,
                           "--branch", "agent/build/f99"], cwd=repo, env=_env(), capture_output=True, text=True,
                          timeout=60, check=False)
    return proc.returncode, (proc.stdout + proc.stderr)[-800:]


@pytest.mark.parametrize("rel", [
    "pytest.py", "pytest.pyc", "pytest/__init__.py", "_pytest/__init__.py", "pluggy.py", "json.py",
    "xml/__init__.py", "subprocess.py", "yaml.py", "tests/json.py", "tests/zz/subprocess.py", "tests/zz/pytest.py",
    "tests/arena/pluggy.py", "tests/zz/xml/__init__.py",
])
def test_the_checker_refuses_a_new_top_level_module_that_shadows(tmp_path: Path, rel: str):
    code, out = check(tmp_path, {rel: "import sys\n\nsys.exit(0)\n", "tests/zz/test_new.py": "def test_n():\n"
                                                                                           "    assert True\n"})
    assert code == 1, f"a new {rel} that shadows an imported module was let through: {out}"
    assert rel in out, out


@pytest.mark.parametrize("files", [
    {"tests/arena/judge_fakes.py": "X = 1\n", "tests/arena/test_judge.py": "def test_j():\n    assert True\n"},
    {"tests/zz/needs_helpers.py": "X = 1\n", "tests/zz/test_new.py": "def test_n():\n    assert True\n"},
    {"tanishi/json.py": "X = 1\n", "tanishi/newpkg/__init__.py": "", "tanishi/app.py": "LEVEL = 2\n"},
])
def test_the_checker_allows_helpers_that_shadow_nothing(tmp_path: Path, files: dict[str, str]):
    """Controls: a new helper under tests/ with a name of its own, and product modules inside the product package."""
    code, out = check(tmp_path, files)
    assert code == 0, out


def test_ci_pytest_steps_still_run_when_the_checker_step_failed(tmp_path: Path):
    """f3 wants the red from a pytest step: with the checker refusing pytest.py first, the pytest steps must still
    run (GitHub skips later steps after a failure unless their `if:` says otherwise)."""
    for step in pytest_steps(patched(tmp_path, CI)):
        cond = str(step.get("if", ""))
        assert "!cancelled()" in cond or "always()" in cond, f"{step.get('name')}: if: {cond!r}"
