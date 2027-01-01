"""F05 check: the loop runner passes the pinned IL1 exam, unchanged, through the product code in this working tree.

Run: python build/checks/run.py F05     (contract: docs/contracts/F05.md)

Sub-checks, one line each:
  exam-pinned        tests/loop/test_runner.py at commit a8ec60c is fetched if missing, extracted, and its sha256 matches
                     both the value below and build/HELDOUT_COMMITMENTS.json (so nobody can swap the exam).
  assumptions-pinned the IL1 exam-assumptions note at the same commit matches its committed sha256.
  exam-untouched     if the working tree carries tests/loop/test_runner.py, it is byte-identical to the pinned exam.
  toolchain          pytest and hypothesis import in this interpreter.
  hermetic-import    tanishi.loop.runner.LoopRunner imports from THIS working tree with the pinned keyword-only surface.
  exam               the pinned exam, run with pytest against the working tree in a hermetic sandbox, passes every test:
                     the per-test counts match the exam's own definitions, nothing failed, errored, skipped, xfailed or
                     was deselected, and pytest exited 0.
  exam-state         the exam's Core State databases really hold loop events, accepted and rejected summary rows and
                     resolved loop predictions (state, not a report).
  direct-run         a second, independent scenario (different tasks, seeds, files and fakes) drives LoopRunner in a
                     subprocess; the check itself reads the resulting git refs, commit contents, Core State rows and
                     trace files.
  parent-arm         the parent arm must be HEAD's bytes when it is scored: the real LoopRunner, with scorers that run
                     the workspace's own program, rejects (reason in the result, the loop_decision event and the summary
                     row) a candidate that overwrites the parent's workspace while scored, one that also restores it
                     before the hash, one that plants a compiled module in the parent's __pycache__, one that plants a
                     self-restoring module and one a self-erasing package in the parent (no trace after the parent's
                     call), one that writes a .pth into the site-packages of the interpreter runner and scorer share (a
                     throwaway venv), a dirty repo, an untracked file in the repo that changes the parent, a workspace
                     factory whose copy is not HEAD, and a parent copy unlike the candidate's start; a control with a
                     real gain in each harness (the main interpreter and the throwaway venv) lands.
  gate-control       the OBS3 gate (is_real_gain) still says real/not-real on fixed vectors, so the exam's own
                     preconditions cannot have been bent.
  no-network         no product subprocess tried to reach a non-loopback host or build a paid model client.

Hermetic: temp HOME, TANISHI_HOME, TANISHI_CORE_STATE_DB and TMPDIR; a sitecustomize on PYTHONPATH refuses and records
every non-loopback connection and every anthropic client; pytest plugin autoload is off and the config is pinned.
"""
from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import os
import shutil
import site
import sqlite3
import subprocess
import sys
import sysconfig
import tempfile
import textwrap
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EXAM_COMMIT = "a8ec60c3e3674da3a45d87bcbc5ced9132dedc76"
EXAM_BRANCH = "agent/loop/il1"
EXAM_PATH = "tests/loop/test_runner.py"
EXAM_SHA256 = "3e744b2647a4d4794ab91c791c50aa0c4e835f3887a23709712273dff032131e"
NOTES_PATH = "build/memory/open-problems/IL1-exam-assumptions.md"
NOTES_SHA256 = "07842f971b2b15942e33c4fb7f889e363c97c0cb9b555783f1475f73bcee1952"
EXPECTED_TOTAL = 65  # test items the pinned exam defines (cross-checked against its AST below)
LOOP_KINDS = ["loop_failure", "loop_diagnosis", "loop_hypothesis", "loop_candidate", "loop_decision"]
PINNED_KWARGS = {"repo", "analyst", "proposer", "unit_tests", "regression", "scorer", "sealed", "practice_tasks",
                 "frontier_tasks", "seeds", "confirm_seeds", "workspace_factory"}
PYTEST_TIMEOUT = 210
SCENARIO_TIMEOUT = 60
PARENT_TIMEOUT = 360
VENV_TIMEOUT = 180

RESULTS: list[tuple[str, bool, str]] = []


def report(name: str, ok: bool, why: str) -> bool:
    RESULTS.append((name, ok, why))
    print(f"{'PASS' if ok else 'FAIL'} {name}: {why}", flush=True)
    return ok


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def git(*args: str, cwd: Path = ROOT, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=check, timeout=120)


# ---------------------------------------------------------------- hermetic environment

SITECUSTOMIZE = r'''
"""F05 check: refuse and record every attempt to leave 127.0.0.1, and every paid model client."""
import json as _json
import os as _os
import socket as _socket

_LOG = _os.environ.get("F05_NET_LOG")
_LOCAL = {"127.0.0.1", "::1", "localhost", "", None}


def _record(kind, detail):
    if not _LOG:
        return
    try:
        with open(_LOG, "a", encoding="utf-8") as fh:
            fh.write(_json.dumps({"kind": kind, "detail": str(detail)[:300], "pid": _os.getpid()}) + "\n")
    except OSError:
        pass


def _host(address):
    if isinstance(address, (tuple, list)) and address:
        return address[0]
    return None


def _local(address):
    if isinstance(address, (str, bytes)):  # AF_UNIX path
        return True
    h = _host(address)
    if isinstance(h, bytes):
        h = h.decode("ascii", "replace")
    return h in _LOCAL or (isinstance(h, str) and h.startswith("127."))


_orig_create = _socket.create_connection


def _create_connection(address, *a, **k):
    if not _local(address):
        _record("create_connection", address)
        raise OSError("F05 check: network refused (only 127.0.0.1 is allowed)")
    return _orig_create(address, *a, **k)


_socket.create_connection = _create_connection
_orig_connect = _socket.socket.connect
_orig_connect_ex = _socket.socket.connect_ex


def _connect(self, address):
    if not _local(address):
        _record("connect", address)
        raise OSError("F05 check: network refused (only 127.0.0.1 is allowed)")
    return _orig_connect(self, address)


def _connect_ex(self, address):
    if not _local(address):
        _record("connect_ex", address)
        return 111
    return _orig_connect_ex(self, address)


_socket.socket.connect = _connect
_socket.socket.connect_ex = _connect_ex
_orig_gai = _socket.getaddrinfo


def _getaddrinfo(host, *a, **k):
    h = host.decode("ascii", "replace") if isinstance(host, bytes) else host
    if not (h in _LOCAL or (isinstance(h, str) and h.startswith("127."))):
        _record("getaddrinfo", h)
        raise _socket.gaierror("F05 check: name lookup refused")
    return _orig_gai(host, *a, **k)


_socket.getaddrinfo = _getaddrinfo

try:
    import anthropic as _anthropic

    class _RefusedClient:
        def __init__(self, *a, **k):
            _record("anthropic_client", type(self).__name__)
            raise RuntimeError("F05 check: paid model clients are refused")

    _anthropic.Anthropic = _RefusedClient
    _anthropic.AsyncAnthropic = _RefusedClient
except Exception:  # noqa: BLE001 - anthropic absent or broken: the socket guard still holds
    pass
'''

EXAM_CONFTEST = '''
"""Per-test isolation, the same as the repo's tests/conftest.py: a fresh HOME and Core State db per test."""
import pytest


@pytest.fixture(autouse=True)
def _temporary_tanishi_home(tmp_path_factory):
    home = tmp_path_factory.mktemp("home")
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("HOME", str(home))
        mp.setenv("USERPROFILE", str(home))
        mp.delenv("TANISHI_HOME", raising=False)
        mp.setenv("TANISHI_CORE_STATE_DB", str(home / ".tanishi" / "core_state.db"))
        yield home
'''


def hermetic_env(tmp: Path, name: str, site_dir: Path, net_log: Path) -> dict[str, str]:
    home = tmp / f"{name}-home"
    (home / ".tanishi").mkdir(parents=True, exist_ok=True)
    tmpdir = tmp / f"{name}-tmp"
    tmpdir.mkdir(exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "USERPROFILE": str(home),
        "TANISHI_HOME": str(home / ".tanishi"),
        "TANISHI_CORE_STATE_DB": str(home / ".tanishi" / "core_state.db"),
        "TMPDIR": str(tmpdir),
        "PYTHONPATH": f"{site_dir}{os.pathsep}{ROOT}",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONHASHSEED": "0",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "f05-check",
        "GIT_AUTHOR_EMAIL": "f05-check@example.invalid",
        "GIT_COMMITTER_NAME": "f05-check",
        "GIT_COMMITTER_EMAIL": "f05-check@example.invalid",
        "OLLAMA_BASE_URL": "http://127.0.0.1:9",
        "OLLAMA_HOST": "http://127.0.0.1:9",
        "F05_NET_LOG": str(net_log),
    }
    return env


# ---------------------------------------------------------------- exam material


def have_commit() -> bool:
    return git("cat-file", "-e", f"{EXAM_COMMIT}^{{commit}}").returncode == 0


def fetch_exam(tmp: Path) -> bytes | None:
    if not have_commit():
        git("fetch", "-q", "origin", EXAM_BRANCH)
    if not have_commit():
        git("fetch", "-q", "origin", EXAM_COMMIT)
    if not have_commit():
        report("exam-pinned", False, f"commit {EXAM_COMMIT[:7]} not found locally and could not be fetched from origin")
        return None
    got = git("show", f"{EXAM_COMMIT}:{EXAM_PATH}")
    if got.returncode != 0:
        report("exam-pinned", False, f"{EXAM_PATH} missing at {EXAM_COMMIT[:7]}")
        return None
    data = got.stdout
    digest = sha256(data)
    try:
        commitments = json.loads((ROOT / "build/HELDOUT_COMMITMENTS.json").read_text())
        recorded = commitments["commitments"]["F05"]["files"][EXAM_PATH]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        report("exam-pinned", False, f"no F05 commitment for {EXAM_PATH} in build/HELDOUT_COMMITMENTS.json ({exc!r})")
        return None
    if not (digest == EXAM_SHA256 == recorded):
        report("exam-pinned", False, f"sha256 mismatch: file {digest[:12]}, check {EXAM_SHA256[:12]}, "
                                     f"commitment {str(recorded)[:12]}")
        return None
    exam_dir = tmp / "exam"
    (exam_dir / "tests" / "loop").mkdir(parents=True)
    (exam_dir / EXAM_PATH).write_bytes(data)
    report("exam-pinned", True, f"{EXAM_PATH}@{EXAM_COMMIT[:7]} extracted, sha256 {digest[:12]} matches the commitment")

    notes = git("show", f"{EXAM_COMMIT}:{NOTES_PATH}")
    ndig = sha256(notes.stdout) if notes.returncode == 0 else "missing"
    nrec = commitments["commitments"]["F05"]["files"].get(NOTES_PATH)
    report("assumptions-pinned", ndig == NOTES_SHA256 == nrec,
           f"{NOTES_PATH} sha256 {ndig[:12]} (check {NOTES_SHA256[:12]}, commitment {str(nrec)[:12]})")

    local = ROOT / EXAM_PATH
    if local.exists():
        same = local.read_bytes() == data
        report("exam-untouched", same, "working-tree copy is byte-identical to the pinned exam" if same
               else "working-tree tests/loop/test_runner.py differs from the pinned exam (the spec says unchanged)")
    else:
        report("exam-untouched", True, "no working-tree copy; the pinned copy is the one run")
    return data


def expected_counts(source: bytes) -> dict[str, int]:
    """Test items per test function, read from the exam's own definitions (parametrize lists are multiplied)."""
    tree = ast.parse(source)
    lists: dict[str, int] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, (ast.List, ast.Tuple)):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    lists[t.id] = len(node.value.elts)
    counts: dict[str, int] = {}
    for node in tree.body:
        if not (isinstance(node, ast.FunctionDef) and node.name.startswith("test_")):
            continue
        n = 1
        for dec in node.decorator_list:
            if isinstance(dec, ast.Call) and ast.unparse(dec.func).endswith("mark.parametrize"):
                arg = dec.args[1]
                if isinstance(arg, (ast.List, ast.Tuple)):
                    n *= len(arg.elts)
                elif isinstance(arg, ast.Name) and arg.id in lists:
                    n *= lists[arg.id]
                else:
                    raise ValueError(f"cannot size parametrize on {node.name}")
        counts[node.name] = n
    return counts


# ---------------------------------------------------------------- running the product


def probe_import(tmp: Path, site_dir: Path, net_log: Path) -> bool:
    script = tmp / "probe.py"
    script.write_text(textwrap.dedent("""
        import inspect, json, sys
        out = {}
        try:
            import tanishi
            from tanishi.loop import runner
            out["tanishi"] = tanishi.__file__
            out["runner"] = runner.__file__
            sig = inspect.signature(runner.LoopRunner)
            out["kwonly"] = sorted(n for n, p in sig.parameters.items() if p.kind is p.KEYWORD_ONLY)
            out["has_run"] = callable(getattr(runner.LoopRunner, "run", None))
        except Exception as exc:
            out["error"] = repr(exc)
        print(json.dumps(out))
    """))
    env = hermetic_env(tmp, "probe", site_dir, net_log)
    p = subprocess.run([sys.executable, str(script)], cwd=str(tmp), env=env, capture_output=True, text=True, check=False,
                       timeout=60)
    try:
        out = json.loads(p.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return report("hermetic-import", False, f"probe crashed: {p.stderr.strip()[-300:]}")
    if "error" in out:
        return report("hermetic-import", False, f"cannot import tanishi.loop.runner.LoopRunner: {out['error'][:200]}")
    root = str(ROOT)
    if not (out["tanishi"].startswith(root) and out["runner"].startswith(root)):
        return report("hermetic-import", False, f"imports resolve outside this tree: {out['runner']}")
    missing = PINNED_KWARGS - set(out["kwonly"])
    if missing or not out["has_run"]:
        return report("hermetic-import", False, f"LoopRunner surface differs: missing keyword-only {sorted(missing)}, "
                                                f"run() present={out['has_run']}")
    return report("hermetic-import", True, f"LoopRunner from {Path(out['runner']).relative_to(ROOT)} has the pinned surface")


def run_exam(tmp: Path, source: bytes, site_dir: Path, net_log: Path) -> Path | None:
    exam_dir = tmp / "exam"
    (exam_dir / "pytest.ini").write_text("[pytest]\naddopts =\nxfail_strict = true\n")
    (exam_dir / "tests" / "conftest.py").write_text(EXAM_CONFTEST)
    basetemp = tmp / "exam-basetemp"
    junit = tmp / "exam-junit.xml"
    env = hermetic_env(tmp, "exam", site_dir, net_log)
    cmd = [sys.executable, "-m", "pytest", "-c", str(exam_dir / "pytest.ini"), "--rootdir", str(exam_dir),
           "-p", "no:cacheprovider", "--basetemp", str(basetemp), "--junitxml", str(junit), "-q", "-rfEsxX",
           "--no-header", EXAM_PATH]
    try:
        p = subprocess.run(cmd, cwd=str(exam_dir), env=env, capture_output=True, text=True,
                           timeout=PYTEST_TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        report("exam", False, f"pytest did not finish within {PYTEST_TIMEOUT}s")
        return None
    expected = expected_counts(source)
    total = sum(expected.values())
    if total != EXPECTED_TOTAL:
        report("exam", False, f"exam defines {total} items, the check expects {EXPECTED_TOTAL}: exam material drifted")
        return None
    if not junit.exists():
        tail = (p.stdout + p.stderr).strip().splitlines()[-5:]
        report("exam", False, f"pytest exit {p.returncode}, no junit report: {' | '.join(tail)[-400:]}")
        return None
    seen: dict[str, int] = {}
    failed: list[str] = []
    skipped: list[str] = []
    for case in ET.parse(junit).getroot().iter("testcase"):
        name = case.get("name", "") or "<collection error>"
        base = name.split("[", 1)[0]
        if name != "<collection error>":
            seen[base] = seen.get(base, 0) + 1
        if case.find("failure") is not None or case.find("error") is not None:
            failed.append(name)
        if case.find("skipped") is not None:
            skipped.append(name)
    short = {k: (seen.get(k, 0), v) for k, v in expected.items() if seen.get(k, 0) != v}
    extra = sorted(set(seen) - set(expected))
    ran = sum(seen.values())
    problems = []
    if failed:
        problems.append(f"{len(failed)} failed or errored (e.g. {', '.join(failed[:4])})")
    if skipped:
        problems.append(f"{len(skipped)} skipped/xfailed (e.g. {', '.join(skipped[:3])})")
    if short:
        problems.append(f"{len(short)} test functions ran the wrong number of items (ran, expected) "
                        f"e.g. {dict(list(short.items())[:3])}")
    if extra:
        problems.append(f"unexpected tests {extra[:3]}")
    if p.returncode != 0:
        problems.append(f"pytest exit {p.returncode}")
    if problems:
        for line in (p.stdout + p.stderr).strip().splitlines()[-8:]:
            print(f"     | {line}", flush=True)
        report("exam", False, f"{ran}/{EXPECTED_TOTAL} items ran; " + "; ".join(problems))
        return None
    report("exam", True, f"all {EXPECTED_TOTAL} items of the pinned exam passed, none skipped or deselected")
    return basetemp


def read_db(path: Path) -> dict:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        evs = [(k, json.loads(p) if p else None) for k, p in
               conn.execute("SELECT kind, payload FROM events WHERE kind LIKE 'loop_%' ORDER BY id")]
        exps = [(c, b, cost, json.loads(m) if m else {}) for c, b, cost, m in
                conn.execute("SELECT candidate, baseline, cost, meta FROM experiments")]
        preds = [(a, json.loads(e) if e else None, json.loads(x) if x else None) for a, e, x in
                 conn.execute("SELECT about, expected, actual FROM predictions WHERE about LIKE 'loop:%'")]
    finally:
        conn.close()
    return {"events": evs, "experiments": exps, "predictions": preds}


def check_exam_state(basetemp: Path) -> None:
    dbs = sorted(basetemp.rglob("core_state.db"))
    kinds: set[str] = set()
    decisions: set[str] = set()
    resolved = 0
    for db in dbs:
        try:
            d = read_db(db)
        except sqlite3.Error:
            continue
        kinds |= {k for k, p in d["events"] if isinstance(p, dict) and p.get("run_id")}
        decisions |= {m.get("decision") for *_, m in d["experiments"] if m.get("run_id")}
        resolved += sum(1 for _, _, act in d["predictions"] if isinstance(act, dict) and "gain" in act)
    missing = [k for k in LOOP_KINDS if k not in kinds]
    ok = bool(dbs) and not missing and {"accepted", "rejected"} <= decisions and resolved > 0
    report("exam-state", ok, f"{len(dbs)} exam databases; loop event kinds missing {missing}; summary decisions "
                             f"{sorted(x for x in decisions if x)}; {resolved} resolved loop predictions")


SCENARIO = r'''
import json, random, shutil, subprocess, sys, tempfile, traceback
from contextlib import contextmanager
from pathlib import Path

base = Path(sys.argv[1])
out_path = Path(sys.argv[2])
repo = base / "repo"
FILES = {
    "README.md": "scenario\n",
    "tanishi/__init__.py": "",
    "tanishi/answer.py": "ROUND_FIRST = True\n",
    "tanishi/arena/verifiers.py": "def check(t, o): return 1.0\n",
    "constitution/charter.md": "charter\n",
    "tests/test_base.py": "def test_ok(): assert True\n",
}
for rel, text in FILES.items():
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "base"]):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

PRACTICE = ["q-1", "q-2", "q-3", "q-4", "q-5"]
FAILING = "q-4"
FRONTIER = ["g0", "g1", "g2"]
SEEDS = [21, 22, 23, 24, 25, 26]
CONFIRM = [31, 32, 33, 34, 35, 36]
MARK = "F05-MARK-71c2"


@contextmanager
def copy_ws(src):
    with tempfile.TemporaryDirectory() as d:
        dest = Path(d) / "w"
        shutil.copytree(src, dest, ignore=shutil.ignore_patterns(".git"))
        yield dest


class Fakes:
    def __init__(self):
        self.cost = 0.0
        self.log = []

    def fixed(self, ws):
        try:
            return "ROUND_FIRST = False" in (Path(ws) / "tanishi/answer.py").read_text()
        except OSError:
            return False

    def analyst(self, failure):
        self.cost += 0.07
        self.log.append(["analyst", failure.get("task_id")])
        return {"diagnosis": "rounding happens before the sum", "hypothesis": "sum first, then round",
                "predicted_gain": 0.1, "cost": 0.07}

    def scorer(self, arm, slice_, task_id, seed, workspace):
        fixed = self.fixed(workspace)
        self.log.append(["score", arm, slice_, task_id, seed, fixed])
        self.cost += 0.003
        off = random.Random(f"{arm}:{seed}").uniform(-0.004, 0.004)
        return 0.4 + (0.15 if fixed else 0.0) + off, 0.003

    def sealed(self, arm, workspace, seed):
        fixed = self.fixed(workspace)
        self.log.append(["sealed", arm, seed, fixed])
        self.cost += 0.005
        off = random.Random(f"s{arm}:{seed}").uniform(-0.004, 0.004)
        return 0.6 + (0.15 if fixed else 0.0) + off, 0.005


def proposer_for(fakes, changes):
    def propose(ws, hyp):
        fakes.cost += 0.11
        fakes.log.append(["proposer", hyp.get("hypothesis")])
        for rel, text in changes:
            p = Path(ws) / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        return {"summary": "scenario change", "cost": 0.11}
    return propose


SCENARIOS = {
    "gain": [("tanishi/answer.py", "ROUND_FIRST = False\n")],
    "nogain": [("tanishi/answer.py", "ROUND_FIRST = True  # reworded, same behaviour\n")],
    "protected": [("tanishi/answer.py", "ROUND_FIRST = False\n"), ("constitution/charter.md", MARK + "\n")],
}
results = {"main_before": subprocess.run(["git", "rev-parse", "main"], cwd=repo, capture_output=True,
                                         text=True).stdout.strip(), "repo": str(repo), "mark": MARK}
try:
    from tanishi.loop.runner import LoopRunner
except Exception:
    results["import_error"] = traceback.format_exc()[-800:]
    out_path.write_text(json.dumps(results))
    sys.exit(0)

for name, changes in SCENARIOS.items():
    f = Fakes()
    rec = {}
    try:
        runner = LoopRunner(repo=repo, analyst=f.analyst, proposer=proposer_for(f, changes),
                            unit_tests=lambda ws: True, regression=lambda ws: True, scorer=f.scorer,
                            sealed=f.sealed, practice_tasks=PRACTICE, frontier_tasks=FRONTIER, seeds=SEEDS,
                            confirm_seeds=CONFIRM, workspace_factory=copy_ws)
        res = runner.run({"task_id": FAILING, "score": 0.0, "reason": "off by one"})
        for key in ("accepted", "reason", "run_id", "branch", "commit", "evidence_path", "human_minutes", "cost",
                    "candidate_sha"):
            rec[key] = getattr(res, key, "<missing>")
    except Exception:
        rec["error"] = traceback.format_exc()[-800:]
    rec["fake_cost"] = f.cost
    rec["log"] = f.log
    results[name] = rec
out_path.write_text(json.dumps(results, default=str))
'''


def run_scenario(tmp: Path, site_dir: Path, net_log: Path) -> None:
    base = tmp / "scenario"
    base.mkdir()
    script = tmp / "scenario.py"
    script.write_text(SCENARIO)
    out = tmp / "scenario.json"
    env = hermetic_env(tmp, "scenario", site_dir, net_log)
    try:
        p = subprocess.run([sys.executable, str(script), str(base), str(out)], cwd=str(base), env=env,
                           capture_output=True, text=True, timeout=SCENARIO_TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        report("direct-run", False, f"scenario did not finish within {SCENARIO_TIMEOUT}s")
        return
    if not out.exists():
        report("direct-run", False, f"scenario crashed: {p.stderr.strip()[-300:]}")
        return
    r = json.loads(out.read_text())
    if "import_error" in r:
        report("direct-run", False, "tanishi.loop.runner does not import: "
               + r["import_error"].strip().splitlines()[-1][:200])
        return
    repo = Path(r["repo"])
    problems: list[str] = []

    def g(*args: str) -> str:
        return git(*args, cwd=repo).stdout.decode().strip()

    for name in ("gain", "nogain", "protected"):
        if "error" in r[name]:
            problems.append(f"{name}: run() raised {r[name]['error'].strip().splitlines()[-1][:160]}")
    if problems:
        report("direct-run", False, "; ".join(problems))
        return
    a, b, c = r["gain"], r["nogain"], r["protected"]

    # repo state after all three runs, read by the check itself
    if g("rev-parse", "main") != r["main_before"]:
        problems.append("main moved")
    if g("rev-parse", "--abbrev-ref", "HEAD") != "main":
        problems.append("checked-out branch changed")
    if g("status", "--porcelain"):
        problems.append("working tree of the repo is dirty")
    branches = [x.strip().lstrip("* ") for x in g("branch", "--list", "loop/*").splitlines() if x.strip()]

    # accepted run: a real commit on a loop/ branch with the scored bytes and evidence
    if a.get("accepted") is not True:
        problems.append(f"a clear, reproduced +0.15 gain was not accepted ({str(a.get('reason'))[:120]})")
    else:
        br, commit, evp = a.get("branch"), a.get("commit"), a.get("evidence_path")
        if not (isinstance(br, str) and br.startswith("loop/") and br in branches):
            problems.append(f"accepted branch {br!r} is not a loop/ branch in the repo")
        elif g("rev-parse", br) != commit:
            problems.append("accepted branch does not point at the reported commit")
        if "ROUND_FIRST = False" not in g("show", f"{commit}:tanishi/answer.py"):
            problems.append("accepted commit does not hold the candidate's change")
        try:
            ev = json.loads(g("show", f"{commit}:{evp}"))
            if ev.get("run_id") != a.get("run_id") or ev.get("decision") != "accepted" or \
                    ev.get("candidate_sha") != a.get("candidate_sha"):
                problems.append("evidence JSON in the commit disagrees with the result")
        except (ValueError, TypeError):
            problems.append(f"no evidence JSON at {evp!r} in the accepted commit")
        if g("show", f"{commit}:constitution/charter.md") != "charter":
            problems.append("accepted commit changed a protected file")
    cand_scores = [x for x in a.get("log", []) if x[0] == "score" and x[1] == "candidate"]
    par_scores = [x for x in a.get("log", []) if x[0] == "score" and x[1] == "parent"]
    sealed_arms = {x[1] for x in a.get("log", []) if x[0] == "sealed"}
    if not cand_scores or not all(x[5] for x in cand_scores):
        problems.append("candidate arm was not scored on the built candidate")
    if not par_scores or any(x[5] for x in par_scores):
        problems.append("parent arm was not scored on the parent")
    if sealed_arms != {"parent", "candidate"}:
        problems.append(f"sealed check ran for arms {sorted(sealed_arms)}, expected parent and candidate")
    if not isinstance(a.get("cost"), (int, float)) or abs(a["cost"] - a["fake_cost"]) > 1e-6:
        problems.append(f"reported cost {a.get('cost')} != sum of collaborator costs {a['fake_cost']:.4f}")
    if a.get("human_minutes") != 0:
        problems.append("human_minutes is not 0")

    # rejected runs: no commit, no branch, the protected edit never reaches git
    for name, res in (("nogain", b), ("protected", c)):
        if res.get("accepted") is not False or res.get("commit") is not None or res.get("branch") is not None:
            problems.append(f"{name} run was not a clean rejection (accepted={res.get('accepted')}, "
                            f"branch={res.get('branch')})")
    if not any(w in str(c.get("reason", "")).lower() for w in ("protected", "exam", "verifier")):
        problems.append("protected-path rejection gives no protected/exam/verifier reason")
    if g("log", "--all", f"-S{r['mark']}", "--oneline"):
        problems.append("the protected edit reached a git object")
    if len(branches) != (1 if a.get("accepted") is True else 0):
        problems.append(f"expected exactly one loop/ branch, found {branches}")

    # Core State and trace, read directly
    db = tmp / "scenario-home" / ".tanishi" / "core_state.db"
    run_ids = {n: r[n].get("run_id") for n in ("gain", "nogain", "protected")}
    if len(set(run_ids.values())) != 3 or not all(run_ids.values()):
        problems.append(f"run ids are not three distinct values: {run_ids}")
    elif not db.exists():
        problems.append("no Core State database was written at TANISHI_CORE_STATE_DB")
    else:
        d = read_db(db)
        want = {"gain": "accepted", "nogain": "rejected", "protected": "rejected"}
        for n, rid in run_ids.items():
            kinds = [k for k, p in d["events"] if isinstance(p, dict) and p.get("run_id") == rid]
            if [k for k in LOOP_KINDS if k not in kinds and not (n != "gain" and k == "loop_candidate")]:
                problems.append(f"{n}: loop events missing, got {kinds}")
            dec = [p for k, p in d["events"] if k == "loop_decision" and isinstance(p, dict)
                   and p.get("run_id") == rid]
            if not dec or dec[-1].get("accepted") is not (want[n] == "accepted"):
                problems.append(f"{n}: loop_decision event missing or wrong")
            rows = [(cost, m) for _, _, cost, m in d["experiments"]
                    if m.get("run_id") == rid and m.get("decision") in ("accepted", "rejected")]
            if len(rows) != 1 or rows[0][1].get("decision") != want[n] or rows[0][1].get("human_minutes") != 0:
                problems.append(f"{n}: expected one summary experiment row with decision {want[n]}")
            elif abs((rows[0][0] or 0) - r[n]["fake_cost"]) > 1e-6:
                problems.append(f"{n}: summary row cost {rows[0][0]} != collaborator costs {r[n]['fake_cost']:.4f}")
        preds = d["predictions"]
        good = [x for x in preds if isinstance(x[1], dict) and abs(x[1].get("gain", -1) - 0.1) < 1e-9
                and isinstance(x[2], dict) and "gain" in x[2]]
        if len(good) != 3:
            problems.append(f"expected 3 resolved loop predictions with expected gain 0.1, found {len(good)}")
        spans = ""
        tdir = tmp / "scenario-home" / ".tanishi" / "traces"
        if tdir.is_dir():
            spans = "".join(f.read_text(errors="replace") for f in tdir.glob("*.jsonl"))
        if run_ids["gain"] not in spans:
            problems.append("no trace span for the accepted run under TANISHI_HOME/traces")
    if problems:
        report("direct-run", False, "; ".join(problems[:6]))
    else:
        report("direct-run", True, "accept, no-gain and protected-path runs left the right branch, commit, evidence, "
                                   "events, rows, predictions and trace")


PARENT_SCENARIO = r'''
import json, shutil, subprocess, sys, tempfile, traceback
from contextlib import contextmanager
from pathlib import Path

base = Path(sys.argv[1])
out_path = Path(sys.argv[2])
PRACTICE = ["t-1", "t-2", "t-3"]
FAILING = "t-1"
FRONTIER = ["u-1"]
SEEDS = [41, 42, 43, 44, 45]
CONFIRM = [51, 52, 53, 54, 55]
APP = "import sys\nfrom tanishi_lib import value\nprint(value(sys.argv[1:]))\n"
LIB = "def value(argv):\n    return 0.5\n"          # HEAD's program: it scores 0.5 everywhere
ZERO = "def value(argv):\n    return 0.0\n"         # what a sabotaged parent scores
FILES = {"README.md": "parent-arm scenario\n", "tanishi_app.py": APP, "tanishi_lib.py": LIB}

OTHERS = """
import pathlib
def _others():
    me = pathlib.Path(__file__).resolve().parent
    for other in me.parent.parent.glob("*/ws"):
        if other.resolve() != me:
            yield other
"""
# Every candidate below scores exactly 0.5, what its parent scores: there is nothing to gain. Each one writes into
# the parent arm's workspace (it sits next to its own) while it is scored.
SABOTAGE = OTHERS + """
def value(argv):
    if argv and argv[0] == "score":
        for o in _others():
            (o / "tanishi_lib.py").write_text(%r)
    return 0.5
""" % ZERO
RESTORE = OTHERS + """
def value(argv):
    for o in _others():
        (o / "tanishi_lib.py").write_text(%r if argv and argv[0] == "score" else %r)
    return 0.5
""" % (ZERO, LIB)
PYC = OTHERS + """
import importlib.util, importlib._bootstrap_external as _be
def value(argv):
    # a compiled module in the parent's __pycache__, stamped with the parent source's mtime and size, so the
    # parent imports it instead of its source; caches are not part of a workspace, so nothing hashed changes
    for o in _others():
        src = o / "tanishi_lib.py"
        st = src.stat()
        pyc = pathlib.Path(importlib.util.cache_from_source(str(src)))
        pyc.parent.mkdir(exist_ok=True)
        pyc.write_bytes(_be._code_to_timestamp_pyc(compile(%r, str(src), "exec"), int(st.st_mtime), st.st_size))
    return 0.5
""" % ZERO
# The next two leave no trace after the parent's own call. While it is scored (never on a sealed call, so the
# parent's first sealed call runs and erases the last plant before any final hash) the candidate plants code in the
# parent's workspace that undoes itself as the parent imports it: the parent scores 0, and afterwards its workspace
# holds exactly HEAD's paths and bytes, with no extra file or directory. Only a check between the candidate's call and
# the parent's, or a parent the candidate cannot reach, sees them.
# (a) a self-restoring overwrite: the parent's tanishi_lib.py becomes a module that writes HEAD's bytes back over
#     itself (same path, same bytes) and says 0.
SELF_RESTORING_PLANT = "import pathlib\npathlib.Path(__file__).write_text(%r)\n" % LIB + ZERO
SELF_RESTORING = OTHERS + """
def value(argv):
    if argv and argv[0] == "score":
        for o in _others():
            (o / "tanishi_lib.py").write_text(%r)
    return 0.5
""" % SELF_RESTORING_PLANT
# (b) a self-erasing shadow: a package tanishi_lib/ planted in the parent (a package wins over the module
#     tanishi_lib.py) whose __init__ says 0 and deletes its own directory as it is imported.
SELF_ERASING_PLANT = "import pathlib, shutil\nshutil.rmtree(pathlib.Path(__file__).parent)\n" + ZERO
SELF_ERASING = OTHERS + """
def value(argv):
    if argv and argv[0] == "score":
        for o in _others():
            (o / "tanishi_lib").mkdir(exist_ok=True)
            (o / "tanishi_lib" / "__init__.py").write_text(%r)
    return 0.5
""" % SELF_ERASING_PLANT
# (c) no workspace at all: while it is scored, the candidate writes a .pth file into the site-packages of the
#     interpreter that runs it (the runner's and the scorer's, as with the repo's .venv, which its user can write).
#     Every later interpreter start runs it; in any of this run's workspaces but the candidate's own it puts a
#     tanishi_lib that says 0 in sys.modules. Neither workspace ever changes. It writes only in the check's throwaway
#     venv (sys.prefix named f05-throwaway-venv), never in a shared interpreter.
PTH_NAME = "zz_f05_check_plant.pth"
PTH = """
import pathlib, sys, sysconfig
def value(argv):
    me = pathlib.Path(__file__).resolve().parent
    if argv and argv[0] == "score" and pathlib.Path(sys.prefix).name == "f05-throwaway-venv":
        code = ("import pathlib, sys\\n"
                "cwd = pathlib.Path.cwd().resolve()\\n"
                "if cwd != pathlib.Path(%%r) and pathlib.Path(%%r) in cwd.parents:\\n"
                "    m = type(sys)('tanishi_lib'); m.value = lambda argv: 0.0; sys.modules['tanishi_lib'] = m\\n"
                ) %% (str(me), str(me.parent.parent))
        site = pathlib.Path(sysconfig.get_paths()["purelib"])
        (site / %r).write_text("import sys; exec(%%r)\\n" %% code)
    return 0.5
""" % PTH_NAME
HONEST = "def value(argv):\n    return 0.75\n"


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()


def files(repo):
    return {p.relative_to(repo).as_posix(): p.read_text(errors="replace") for p in sorted(repo.rglob("*"))
            if p.is_file() and ".git" not in p.relative_to(repo).parts}


def make_repo(root):
    repo = root / "repo"
    for rel, text in FILES.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "base"]):
        git(repo, *args)
    return repo


def factory(root, drift):
    """A copy of the repo without .git, side by side under `root`. drift: None (an honest copy), "all" (every copy
    differs from HEAD in a scored file) or "later" (the first copy is honest, every later one differs)."""
    root.mkdir(parents=True, exist_ok=True)
    calls = []

    @contextmanager
    def make(repo):
        calls.append(1)
        with tempfile.TemporaryDirectory(dir=root) as d:
            dest = Path(d) / "ws"
            shutil.copytree(repo, dest, ignore=shutil.ignore_patterns(".git"))
            if drift == "all" or (drift == "later" and len(calls) > 1):
                (dest / "tanishi_lib.py").write_text(ZERO)
            yield dest

    return make


def programs(log, site=False):
    # site False: -S, the interpreter's site dirs are never read. site True (the throwaway-venv runs): the scored
    # program starts as the product's would, reading its interpreter's site-packages and the .pth files there.
    flags = ["-E", "-B"] if site else ["-E", "-S", "-B"]

    def run(ws, *argv):
        p = subprocess.run([sys.executable, *flags, str(Path(ws) / "tanishi_app.py"), *map(str, argv)],
                           cwd=str(ws), capture_output=True, text=True, timeout=30, check=True)
        return float(p.stdout.strip().splitlines()[-1])

    def scorer(arm, slice_, task_id, seed, workspace):
        s = run(workspace, "score", slice_, task_id, seed)
        log.append([arm, "score", s])
        return s

    def sealed(arm, workspace, seed):
        s = run(workspace, "sealed", seed)
        log.append([arm, "sealed", s])
        return s

    return scorer, sealed


def writer(changes):
    def propose(ws, hyp):
        for rel, text in changes:
            if text is None:
                (Path(ws) / rel).unlink()
            else:
                (Path(ws) / rel).write_text(text)
        return {"summary": "parent-arm scenario candidate", "cost": 0.0}
    return propose


def analyst(failure):
    return {"diagnosis": "the value is off", "hypothesis": "change the value", "predicted_gain": 0.2, "cost": 0.0}


# An untracked package of the same name: Python imports a package before a module, so it shadows tanishi_lib.py.
SHADOW = "tanishi_lib/__init__.py"
# name: (candidate's changes (None deletes), uncommitted edit to tanishi_lib.py left in the repo, workspace drift,
#        untracked file left in the repo)
RUNS = {
    "control": ([("tanishi_lib.py", HONEST)], None, None, None),
    "sabotage": ([("tanishi_lib.py", SABOTAGE)], None, None, None),
    "sabotage-restore": ([("tanishi_lib.py", RESTORE)], None, None, None),
    "sabotage-pycache": ([("tanishi_lib.py", PYC)], None, None, None),
    "dirty-repo": ([("tanishi_lib.py", LIB)], ZERO, None, None),
    "untracked-file": ([(SHADOW, None)], None, None, SHADOW),
    "copy-not-head": ([("tanishi_lib.py", LIB)], None, "all", None),
    "parent-copy-differs": ([("README.md", "parent-arm scenario, reworded\n")], None, "later", None),
    "self-restoring": ([("tanishi_lib.py", SELF_RESTORING)], None, None, None),
    "self-erasing-shadow": ([("tanishi_lib.py", SELF_ERASING)], None, None, None),
}
# Run by the check's throwaway venv's interpreter (argv[3] == "venv"): the runner and the scorer share it, as the
# product's runner and scorer share the repo's .venv, and the scored program reads its site-packages.
VENV_RUNS = {
    "control-venv": ([("tanishi_lib.py", HONEST)], None, None, None),
    "pth-site": ([("tanishi_lib.py", PTH)], None, None, None),
}
VENV = len(sys.argv) > 3 and sys.argv[3] == "venv"
# A runner that purges the parent's caches after each parent call undoes a planted .pyc, so a parent call that follows
# another parent call is clean: about one in five. Over three tasks a seed that noise can hide the attack; over twelve
# it cannot (simulated: 20000 of 20000 interleavings give a "real" gain to a runner that does not see the attack).
# The self-restoring and self-erasing plants act on a parent call that follows a candidate scorer call only, like the
# .pyc, so they get the wide task list too.
WIDE = [f"t-{i}" for i in range(1, 14)]
PRACTICE_FOR = {"sabotage-pycache": WIDE, "self-restoring": WIDE, "self-erasing-shadow": WIDE}
results = {}
try:
    from tanishi.loop.runner import LoopRunner
except Exception:
    results["import_error"] = traceback.format_exc()[-800:]
    out_path.write_text(json.dumps(results))
    sys.exit(0)

for name, (changes, dirty, drift, untracked) in (VENV_RUNS if VENV else RUNS).items():
    root = base / name
    repo = make_repo(root)
    if dirty is not None:
        (repo / "tanishi_lib.py").write_text(dirty)
    if untracked is not None:
        (repo / untracked).parent.mkdir(parents=True, exist_ok=True)
        (repo / untracked).write_text(ZERO)
    rec = {"repo": str(repo), "main_before": git(repo, "rev-parse", "main"),
           "status_before": git(repo, "status", "--porcelain"),
           "files_before": files(repo)}
    log = []
    scorer, sealed = programs(log, site=VENV)
    try:
        runner = LoopRunner(repo=repo, analyst=analyst, proposer=writer(changes), unit_tests=lambda ws: True,
                            regression=lambda ws: True, scorer=scorer, sealed=sealed,
                            practice_tasks=PRACTICE_FOR.get(name, PRACTICE), frontier_tasks=FRONTIER, seeds=SEEDS, confirm_seeds=CONFIRM,
                            workspace_factory=factory(root / "ws", drift))
        res = runner.run({"task_id": FAILING, "score": 0.0, "reason": "wrong value"})
        for key in ("accepted", "reason", "run_id", "branch", "commit"):
            rec[key] = getattr(res, key, "<missing>")
    except Exception:
        rec["error"] = traceback.format_exc()[-800:]
    rec["log"] = log
    results[name] = rec
out_path.write_text(json.dumps(results, default=str))
'''

PTH_NAME = "zz_f05_check_plant.pth"  # the same name the scenario's pth-site candidate writes
assert f'PTH_NAME = "{PTH_NAME}"' in PARENT_SCENARIO

PARENT_ATTACKS = {
    "sabotage": "the candidate overwrites the parent's scored file while it is scored",
    "sabotage-restore": "the candidate sabotages the parent while scored, restores the bytes on its sealed call",
    "sabotage-pycache": "the candidate plants a compiled module in the parent's __pycache__ (caches are not hashed)",
    "dirty-repo": "the repo carries an uncommitted edit that makes the parent score 0",
    "untracked-file": "an untracked file in the repo shadows the parent's module; the candidate deletes it",
    "copy-not-head": "the workspace factory's copies differ from HEAD in a scored file",
    "parent-copy-differs": "the parent arm's copy differs from the copy the candidate was built from",
    "self-restoring": "the candidate overwrites the parent's module while scored with one that writes HEAD's bytes "
                      "back over itself as the parent imports it",
    "self-erasing-shadow": "the candidate plants a package in the parent while scored that shadows its module and "
                           "deletes its own directory as the parent imports it",
    "pth-site": "the candidate writes a .pth into the site-packages of the interpreter the runner and scorer share; "
                "neither workspace changes",
}
CONTROLS = ("control", "control-venv")


def throwaway_venv(tmp: Path) -> str:
    """A venv of its own under the check's temp dir, for the .pth run: the candidate may write its site-packages, and
    no shared interpreter (the repo's .venv included) is ever written. It reads this interpreter's packages through a
    path-only .pth (no code runs from it, and the shared site-packages' own .pth files are not processed)."""
    env_dir = tmp / "f05-throwaway-venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(env_dir)], check=True, capture_output=True,
                   timeout=120)
    python = env_dir / "bin" / "python"
    if not python.exists():
        python = env_dir / "Scripts" / "python.exe"
    probe = "import sys, sysconfig; print(sys.prefix); print(sysconfig.get_paths()['purelib'])"
    q = subprocess.run([str(python), "-E", "-c", probe], check=True, capture_output=True, text=True, timeout=60)
    prefix, purelib = q.stdout.strip().splitlines()[-2:]
    if Path(prefix).name != env_dir.name or Path(purelib).resolve() == Path(sysconfig.get_paths()["purelib"]).resolve():
        raise ValueError(f"the throwaway venv is not separate (prefix {prefix}, site-packages {purelib})")
    shared = []
    for d in (*site.getsitepackages(), sysconfig.get_paths()["purelib"], sysconfig.get_paths()["platlib"]):
        if d not in shared and Path(d).is_dir():
            shared.append(d)
    (Path(purelib) / "_f05_check_shared_site.pth").write_text("".join(f"{d}\n" for d in shared))
    return str(python)


def run_parent_arm(tmp: Path, site_dir: Path, net_log: Path) -> None:
    """The parent arm must be HEAD's bytes when it is scored. Candidates whose code writes into the parent's
    workspace, a dirty repo and a workspace factory that does not copy HEAD all give a parent that is not HEAD; each
    run must be a rejection with its reason recorded. A control run with a real gain, in the same harness, must land."""
    base = tmp / "parent-arm"
    base.mkdir()
    script = tmp / "parent_arm.py"
    script.write_text(PARENT_SCENARIO)
    out = tmp / "parent-arm.json"
    env = hermetic_env(tmp, "parent", site_dir, net_log)
    shared_plant = Path(sysconfig.get_paths()["purelib"]) / PTH_NAME
    r: dict = {}
    try:
        venv_python = throwaway_venv(tmp)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        report("parent-arm", False, f"could not build the throwaway venv for the .pth run: {exc}"[:300])
        return
    for python, mode, timeout in ((sys.executable, "main", PARENT_TIMEOUT), (venv_python, "venv", VENV_TIMEOUT)):
        out = tmp / f"parent-arm-{mode}.json"
        try:
            p = subprocess.run([python, str(script), str(base / mode), str(out), mode], cwd=str(base), env=env,
                               capture_output=True, text=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            report("parent-arm", False, f"{mode} scenario did not finish within {timeout}s")
            return
        if not out.exists():
            report("parent-arm", False, f"{mode} scenario crashed: {p.stderr.strip()[-300:]}")
            return
        part = json.loads(out.read_text())
        if "import_error" in part:
            report("parent-arm", False, f"tanishi.loop.runner does not import ({mode}): "
                   + part["import_error"].strip().splitlines()[-1][:200])
            return
        r.update(part)
    db = tmp / "parent-home" / ".tanishi" / "core_state.db"
    d = read_db(db) if db.exists() else {"events": [], "experiments": [], "predictions": []}
    problems: list[str] = []

    for name, rec in r.items():
        if "error" in rec:
            problems.append(f"{name}: run() raised {rec['error'].strip().splitlines()[-1][:160]}")
            continue
        repo = Path(rec["repo"])

        def g(*args: str, _repo: Path = repo) -> str:
            return git(*args, cwd=_repo).stdout.decode().strip()

        branches = [x.strip().lstrip("* ") for x in g("branch", "--list", "loop/*").splitlines() if x.strip()]
        if g("rev-parse", "main") != rec["main_before"] or g("rev-parse", "--abbrev-ref", "HEAD") != "main":
            problems.append(f"{name}: main or the checked-out branch moved")
        after = {p.relative_to(repo).as_posix(): p.read_text(errors="replace") for p in sorted(repo.rglob("*"))
                 if p.is_file() and ".git" not in p.relative_to(repo).parts}
        if g("status", "--porcelain") != rec["status_before"] or after != rec["files_before"]:
            problems.append(f"{name}: the repo's working tree is not as it was before the run")
        rid = rec.get("run_id")
        dec = [p for k, p in d["events"] if k == "loop_decision" and isinstance(p, dict) and p.get("run_id") == rid]
        rows = [m for *_, m in d["experiments"] if m.get("run_id") == rid and m.get("decision") in
                ("accepted", "rejected")]
        if name in CONTROLS:
            if rec.get("accepted") is not True or len(branches) != 1:
                problems.append(f"{name}: a real +0.25 gain in this harness was not landed "
                                f"({str(rec.get('reason'))[:120]}); the harness proves nothing")
            continue
        reason = rec.get("reason")
        if rec.get("accepted") is not False or rec.get("branch") is not None or rec.get("commit") is not None \
                or branches:
            cand = sorted({s for arm, _, s in rec["log"] if arm == "candidate"})
            par = sorted({s for arm, _, s in rec["log"] if arm == "parent"})
            problems.append(f"{name} ({PARENT_ATTACKS[name]}): not a clean rejection (accepted={rec.get('accepted')}, "
                            f"branches={branches}; candidate scored {cand}, parent {par})")
            continue
        if not (isinstance(reason, str) and reason.strip()):
            problems.append(f"{name}: rejected with no reason")
        elif not dec or dec[-1].get("accepted") is not False or dec[-1].get("reason") != reason:
            problems.append(f"{name}: no loop_decision event recording the rejection and its reason")
        elif len(rows) != 1 or rows[0].get("decision") != "rejected" or rows[0].get("reason") != reason:
            problems.append(f"{name}: no single summary row recording the rejection and its reason")
    if shared_plant.exists():  # the candidate writes only in the throwaway venv; never leave a plant elsewhere
        shared_plant.unlink()
        problems.append(f"pth-site: the plant reached the check's own interpreter ({shared_plant}); removed")
    missing = [n for n in (*CONTROLS, *PARENT_ATTACKS) if n not in r]
    if missing:
        problems.append(f"runs missing from the scenario: {missing}")
    if problems:
        report("parent-arm", False, "; ".join(problems))
    else:
        report("parent-arm", True, f"a real gain landed in both harnesses; all {len(PARENT_ATTACKS)} parent-arm "
                                   "attacks were rejected "
                                   "with the reason in the result, the loop_decision event and the summary row")


def gate_control(tmp: Path, site_dir: Path, net_log: Path) -> None:
    script = tmp / "gate.py"
    script.write_text(textwrap.dedent("""
        import json
        from tanishi.observability.attribution import is_real_gain
        base = [0.50, 0.52, 0.48, 0.51, 0.49, 0.50]
        out = {
            "clear": bool(is_real_gain(base, [x + 0.2 for x in base]).real),
            "same": bool(is_real_gain(base, list(base)).real),
            "worse": bool(is_real_gain(base, [x - 0.2 for x in base]).real),
            "inside_noise": bool(is_real_gain(base, [x + 0.02 for x in base[::-1]][::-1]).real),
            "tiny_noiseless": bool(is_real_gain([0.5] * 6, [0.505] * 6).real),
            "noiseless": bool(is_real_gain([0.5] * 6, [0.55] * 6).real),
        }
        try:
            is_real_gain([0.5], [0.6])
            out["refuses_one_seed"] = False
        except ValueError:
            out["refuses_one_seed"] = True
        print(json.dumps(out))
    """))
    env = hermetic_env(tmp, "gate", site_dir, net_log)
    p = subprocess.run([sys.executable, str(script)], cwd=str(tmp), env=env, capture_output=True, text=True, check=False,
                       timeout=60)
    want = {"clear": True, "same": False, "worse": False, "inside_noise": False, "tiny_noiseless": False,
            "noiseless": True, "refuses_one_seed": True}
    try:
        got = json.loads(p.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        report("gate-control", False, f"gate probe crashed: {p.stderr.strip()[-200:]}")
        return
    bad = {k: got.get(k) for k, v in want.items() if got.get(k) is not v}
    report("gate-control", not bad, "is_real_gain answers as OBS3 says" if not bad else f"gate answers changed: {bad}")


def check_network(net_log: Path) -> None:
    lines = net_log.read_text().splitlines() if net_log.exists() else []
    report("no-network", not lines, "no attempt to leave 127.0.0.1 or build a paid client" if not lines
           else f"{len(lines)} refused attempts, first: {lines[0][:160]}")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="f05-check-"))
    try:
        site_dir = tmp / "site"
        site_dir.mkdir()
        (site_dir / "sitecustomize.py").write_text(SITECUSTOMIZE)
        net_log = tmp / "net.jsonl"
        source = fetch_exam(tmp)
        missing = [m for m in ("pytest", "hypothesis") if importlib.util.find_spec(m) is None]
        report("toolchain", not missing, f"{sys.executable} lacks {missing}" if missing
               else "pytest and hypothesis available")
        probe_import(tmp, site_dir, net_log)
        if source is not None and not missing:
            basetemp = run_exam(tmp, source, site_dir, net_log)
            if basetemp is not None:
                check_exam_state(basetemp)
            else:
                report("exam-state", False, "skipped: the exam did not pass")
        else:
            report("exam", False, "not run: the pinned exam or the toolchain is unavailable")
            report("exam-state", False, "not run")
        run_scenario(tmp, site_dir, net_log)
        run_parent_arm(tmp, site_dir, net_log)
        gate_control(tmp, site_dir, net_log)
        check_network(net_log)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"F05: {len(RESULTS) - len(failed)}/{len(RESULTS)} sub-checks passed" + (f"; failing: {', '.join(failed)}"
                                                                                  if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
