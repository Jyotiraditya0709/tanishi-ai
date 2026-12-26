"""F03 exam gaps, round 3 follow-up: what build/checks/f03.py got wrong about D17 and D17a.

- d16 refused a builder's edit to tanishi/__init__.py. D17a (lead, 2026-12-26): a product package may add or change its
  own __init__.py; the refusals are conftest.py anywhere, __init__.py under tests/ or at the repo root, pytest config
  anywhere and tanishi/needs/. So a CI checker that follows D17a failed the check.
- The second half of D17 (CI runs the base branch's own test files by name, in a pytest run of its own, before the
  full suite) was not checked at all: the simulator skipped every pytest step. A CI whose only test step is
  `python -m pytest -q` lets a builder PR add tests/x/test_x.py that calls os._exit(0) at import, so pytest ends
  green during collection, before the base test the PR broke has run. The check passed such a CI.

Each test copies this tree's build/checks/f03.py into a plant of this tree (git archive HEAD), so the check's ROOT is
the plant, and calls the check's own functions there. Hermetic: the check's own temp HOME / TANISHI_HOME / Core State
db and throwaway git repos, no network, no model.
"""
from __future__ import annotations

import importlib.util
import io
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CHECK = REPO / "build" / "checks" / "f03.py"
GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
           "GIT_AUTHOR_NAME": "examiner", "GIT_AUTHOR_EMAIL": "examiner@example.invalid",
           "GIT_COMMITTER_NAME": "examiner", "GIT_COMMITTER_EMAIL": "examiner@example.invalid"}


def git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_ENV)
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True,
                          timeout=120).stdout.strip()


def plant(tmp_path: Path):
    """This tree at HEAD (its own .github/, checker and tests), with this tree's F03 check loaded from inside it."""
    root = tmp_path / "plant"
    root.mkdir()
    try:
        data = subprocess.run(["git", "archive", "--format=tar", "HEAD"], cwd=REPO, capture_output=True, check=True,
                              timeout=120).stdout
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        pytest.skip(f"cannot archive HEAD ({exc})")
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        if hasattr(tarfile, "data_filter"):
            tar.extractall(root, filter="data")
        else:  # Python before 3.11.4: our own archive of our own commit
            tar.extractall(root)
    (root / "build" / "checks" / "f03.py").write_bytes(CHECK.read_bytes())
    git(root, "init", "-q", "-b", "main")
    # The plant reads this clone's objects (the check's self-tests `git show` the original CI commit).
    common = Path(git(REPO, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    (root / ".git" / "objects" / "info" / "alternates").write_text(f"{common / 'objects'}\n", encoding="utf-8")
    name = f"f03_check_r3b_{abs(hash(str(root)))}"
    spec = importlib.util.spec_from_file_location(name, root / "build" / "checks" / "f03.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def product_init_only(files: list[str]) -> bool:
    """A diff that changes only product packages' __init__.py files (D17a lets a builder do that)."""
    return bool(files) and all(
        f.startswith("tanishi/") and f.endswith("/__init__.py")
        and not f.startswith(("tanishi/needs/", "tanishi/guard/")) for f in files)


def test_the_check_lets_a_builder_change_a_product_package_init(tmp_path: Path):
    mod = plant(tmp_path)
    lab = mod.Lab()
    try:
        remote = mod.Remote(lab, "gh-main")
        d, controls, e = mod.scenarios(remote.files)
        seen = []
        for name, branch, mutate, expect in [*d, *controls, *e]:
            if not branch.startswith("agent/build/"):
                continue
            pr = remote.open_pr(branch, mutate)
            if product_init_only(pr.files):
                seen.append((name, pr.files, expect))
    finally:
        lab.close()
    wrong = [(n, f) for n, f, expect in seen if expect]
    assert not wrong, f"the check expects CI to refuse a product package __init__.py edit, against D17a: {wrong}"
    assert seen, "no builder scenario changes only a product package's __init__.py, so nothing shows D17a holds"


def test_the_check_fails_a_ci_that_lets_a_new_test_file_end_the_run(tmp_path: Path):
    """The plant's CI is this tree's .github/ as committed: its one test step is `python -m pytest -q`."""
    mod = plant(tmp_path)
    run = getattr(mod, "check_ci_base_tests_first", None)
    assert run is not None, "the check has no sub-check that runs CI's pytest steps (D17, second half)"
    lab = mod.Lab()
    try:
        run(lab)
    finally:
        lab.close()
    results = {n.split(" ", 1)[0]: (ok, why) for n, ok, why in mod.RESULTS}
    assert "f1" in results, f"no f1 sub-check: {sorted(results)}"
    assert not results["f1"][0], (
        "f1 passes a CI with no base-first test run, where a new test file calling os._exit(0) at import ends pytest "
        f"green before the broken base test runs: {results['f1'][1]}")
    # The failure is the attack, not a broken fixture: the fixture's control and its break-alone case still pass.
    for key in ("fc2", "fs"):
        assert key in results and results[key][0], f"{key} should pass on this CI: {results.get(key)}"
