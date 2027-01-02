"""F09 check, "Proof the tests are strong". Run it as `python build/checks/run.py F09` (no arguments).

Spec (build/FEATURES.json) with decision D8: mutation testing on the gate (tanishi/observability/causal.py,
attribution.py), the sandbox (tanishi/sandbox/) and the policy path (tanishi/guard/client.py, the Warden gate in
tanishi/tools/registry.py, tanishi/safety_switch.py, tanishi/core/privacy.py) leaves no surviving mutant without a
recorded, specific explanation in the ledger (docs/mutation/ledger.json); security-relevant code (privacy, guard, path
checks, receipt hashing) has Hypothesis property tests. Contract for builders: docs/contracts/F09.md.

How it works. The mutation tool is cosmic-ray (pinned below), installed into its own venv outside the project
(F09_TOOLS_DIR, default <tmp>/tanishi-f09-tools); it only writes mutants. Everything else runs the real product code:
private byte copies of this checkout (never the checkout itself, so protected files are mutated only in a copy), a
throwaway venv that sees the project's packages but not its editable install, temp HOME/TANISHI_HOME/Core State per
worker, and a sitecustomize that refuses any connection outside 127.0.0.1. In order:
  1. baseline: the repo's tests that name a module under test, and the examiner's held-out tests, run unmutated and
     traced (which test runs which line, child processes included). Both must be green.
  2. every mutant of every module under test runs against the repo's tests that execute its lines; a survivor then
     runs against the examiner's tests. Controls run in the same queue, the same way: neutral rewrites (no behaviour
     change) must survive, hand-made canary bugs must be killed, and the property tests of each security area must
     kill that area's canaries on their own.
  3. every survivor needs a ledger entry with a verdict that fits the facts and a specific reason; a survivor the
     examiner's tests kill, a stale entry or a generic reason fails.
Each mutant gets at most 20 s of baseline test time (fastest first), except a mutant on an import-time line (module
level, or run only while the module is imported), which then runs every test of its module (class Selector).
Mutation runs are slow: up to about 60 minutes (F09_DEADLINE_MIN, default 55, bounds the mutant queue; a mutant that
did not run fails the check). F09_ONLY=<comma list of module paths or substrings> limits the modules for development
and makes the check FAIL. F09_WORKERS sets the parallelism. F09_REPORT names the JSON report with every mutant.

Verifier mode, `--changed BASE..HEAD` (or F09_CHANGED=BASE..HEAD, for run.py): flip rule 3 for one entry. Only the
product lines (tanishi/**/*.py, never tests or build/) that the range adds or changes are mutated, judged the same way
(repo tests naming the module, held-out tests where they run the line, the same ledger and reason rules; stale entries
only on the range's lines; one neutral rewrite per module; no canaries or property-test checks). Exit 0 means every
survivor in that changed code is explained; it never makes the F09 entry itself pass.

Exit 0 only when every sub-check passes. One line per sub-check.
"""
from __future__ import annotations

import ast
import bisect
import concurrent.futures
import difflib
import hashlib
import json
import keyword
import os
import queue
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
START = time.monotonic()

TOOL = "cosmic-ray"
TOOL_VERSION = "8.9.0"
# The tool and every one of its dependencies, pinned exactly; installed with --no-deps so nothing floats.
TOOL_PINS = [
    "cosmic-ray==8.9.0", "aiohappyeyeballs==2.7.1", "aiohttp==3.14.5", "aiosignal==1.4.0", "anybadge==1.18.0",
    "attrs==26.1.0", "click==8.5.1", "decorator==5.3.2", "exit-codes==1.3.0", "frozenlist==1.8.0", "gitdb==4.0.12",
    "GitPython==3.2.1", "idna==3.22", "markdown-it-py==4.4.0", "mdurl==0.1.2", "multidict==7.3.0", "packaging==26.4",
    "parso==0.8.8", "propcache==0.5.4", "Pygments==2.21.1", "rich==15.0.0", "smmap==5.0.3", "SQLAlchemy==2.1.10",
    "stevedore==5.10.0", "toml==0.10.2", "typing_extensions==4.16.0", "yarl==1.25.1", "yattag==1.16.1",
]
# One mutation per operator site (mutmut-like), not cosmic-ray's full cross product: boundaries, negations, swaps.
_BIN = "Add_Sub Sub_Add Mul_Div Div_Mul FloorDiv_Div Mod_FloorDiv Pow_Mul BitAnd_BitOr BitOr_BitAnd BitXor_BitOr " \
       "LShift_RShift RShift_LShift"
_CMP = "Lt_LtE LtE_Lt Gt_GtE GtE_Gt Lt_GtE GtE_Lt Gt_LtE LtE_Gt Eq_NotEq NotEq_Eq Is_IsNot IsNot_Is"
OPERATORS = ([f"core/ReplaceBinaryOperator_{o}" for o in _BIN.split()]
             + [f"core/ReplaceComparisonOperator_{o}" for o in _CMP.split()]
             + ["core/AddNot", "core/ExceptionReplacer", "core/NumberReplacer", "core/ReplaceAndWithOr",
                "core/ReplaceOrWithAnd", "core/ReplaceTrueWithFalse", "core/ReplaceFalseWithTrue",
                "core/ReplaceBreakWithContinue", "core/ReplaceContinueWithBreak", "core/ZeroIterationForLoop",
                "core/RemoveDecorator", "core/ReplaceUnaryOperator_Delete_Not", "core/ReplaceUnaryOperator_USub_UAdd"])

HELDOUT = Path(os.environ.get("F09_HELDOUT_DIR", "/Users/jmishra/Personal/tanishi-heldout/F09"))
HELDOUT_TREE_SHA256 = "fad8a9a1703a6906308936ccf765426279b5886ccf1c4c6b8563e09e935a6e68"
LEDGER_REL = "docs/mutation/ledger.json"
LEDGER_SCHEMA = "tanishi.mutation-ledger/v1"
VERDICTS = ("equivalent", "accepted", "platform", "unreachable")
PLATFORM_WORDS = ("linux", "macos", "darwin", "windows", "docker", "landlock", "seccomp", "sandbox-exec", "kernel",
                  "x86_64", "aarch64", "arm64", "platform", "posix")
GENERIC = re.compile(
    r"^(this is |it is |it's )?(an? )?(equivalent( mutant)?|no (real |behaviou?r(al)? |observable |functional |"
    r"semantic )?(change|difference|effect)|harmless|irrelevant|not (important|relevant|needed|testable|reachable|"
    r"tested)|cannot be (killed|tested)|can't be (killed|tested)|untestable|false positive|n/?a|todo|tbd|ok|fine|"
    r"same (behaviou?r|result|output)|does ?n[o']t matter|unimportant|trivial|no impact|safe)[\s.!]*$")
PLACEHOLDER = re.compile(r"\b(TODO|TBD|FIXME|XXX|lorem|placeholder)\b", re.IGNORECASE)
TEMPLATE_LIMIT = 5
# Per mutant, the tests that run its line, fastest first, up to this much baseline test time (seconds).
BUDGET_S = 20.0

# Modules under test. `mention`: a test file that names one of these is one of the repo's tests for the module.
TARGETS = [
    {"rel": "tanishi/observability/causal.py", "group": "gate", "mention": ["tanishi.observability.causal"]},
    {"rel": "tanishi/observability/attribution.py", "group": "gate",
     "mention": ["tanishi.observability.attribution", "tanishi.observability.causal"]},
    {"rel": "tanishi/sandbox/", "group": "sandbox", "mention": ["tanishi.sandbox"]},
    {"rel": "tanishi/guard/client.py", "group": "policy", "mention": ["tanishi.guard"]},
    {"rel": "tanishi/tools/registry.py", "group": "policy", "mention": ["tanishi.tools.registry", "ToolRegistry"],
     "scope": "gate"},
    {"rel": "tanishi/safety_switch.py", "group": "policy", "mention": ["tanishi.safety_switch"],
     "missing": "F01 has not landed: tanishi/safety_switch.py does not exist, and F09 covers it"},
    {"rel": "tanishi/core/privacy.py", "group": "policy", "mention": ["tanishi.core.privacy"]},
]
RECEIPT_MENTION = ["tanishi.publisher"]

# Security areas that need Hypothesis property tests. `api`: names a property test must use (plus every public
# function of the area's modules); `canaries`: bugs the area's property tests must catch on their own.
AREAS = [
    {"name": "privacy", "mention": ["tanishi.core.privacy"], "modules": ["tanishi/core/privacy.py"],
     "api": ["cloud_block_reason", "ensure_cloud_allowed"], "canaries": ["privacy-always-allowed"]},
    {"name": "guard", "mention": ["tanishi.guard", "tanishi.safety_switch"],
     "modules": ["tanishi/guard/client.py", "tanishi/safety_switch.py"],
     "api": ["check", "check_spend", "record_spend", "Decision"], "canaries": ["guard-deny-becomes-allow"]},
    {"name": "path checks", "mention": ["tanishi.sandbox"],
     "modules": ["tanishi/sandbox/backends.py", "tanishi/sandbox/core.py"],
     "api": ["checked_read_path", "is_guarded_name", "is_refused_name", "is_not_copied_name", "refused_under",
             "read_paths", "worktree"], "canaries": ["path-db-not-refused", "path-anything-readable"]},
    {"name": "receipt hashing", "mention": RECEIPT_MENTION, "modules": ["tanishi/publisher"],
     "api": [], "canaries": ["receipt-hash-changed"]},
]

RESULTS: list[tuple[str, bool, str]] = []


def report(name: str, ok: bool, why: str) -> bool:
    RESULTS.append((name, ok, why))
    print(f"{'PASS' if ok else 'FAIL'} {name}: {why}", flush=True)
    return ok


def detail(text: str) -> None:
    print(f"    {text}", flush=True)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def clip(text: str, n: int = 140) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 3] + "..."


# ---------------------------------------------------------------------------------------------------------------------
# Harness files, written to a temp folder that is first on PYTHONPATH of every test process.
# ---------------------------------------------------------------------------------------------------------------------

SITECUSTOMIZE = r'''
"""F09 harness: outside network is refused in every test process; in the traced baseline, executed lines of the
modules under test are recorded per test (f09_tracer)."""
import json as _json
import os as _os
import socket as _socket

_LOG = _os.environ.get("F09_NETLOG", "")
_LOCAL = {"127.0.0.1", "::1", "localhost", "0:0:0:0:0:0:0:1", "::ffff:127.0.0.1", "", "0.0.0.0"}


def _note(rec):
    if _LOG:
        try:
            with open(_LOG, "a", encoding="utf-8") as fh:
                fh.write(_json.dumps(dict(rec, pid=_os.getpid()), default=str) + "\n")
        except OSError:
            pass


def _local(host):
    if host is None:
        return True
    if isinstance(host, (bytes, bytearray)):
        host = bytes(host).decode("utf-8", "replace")
    h = str(host).strip().strip("[]").lower()
    return h in _LOCAL or h.startswith("127.")


_real_gai = _socket.getaddrinfo


def _f09_getaddrinfo(host, *args, **kwargs):
    if not _local(host):
        _note({"kind": "dns", "host": str(host)})
        raise _socket.gaierror(_socket.EAI_NONAME, "F09 harness refused an outside lookup")
    return _real_gai(host, *args, **kwargs)


_socket.getaddrinfo = _f09_getaddrinfo
_real_connect = _socket.socket.connect
_real_connect_ex = _socket.socket.connect_ex


def _outside(sock, addr):
    if sock.family not in (_socket.AF_INET, _socket.AF_INET6):
        return False
    host = addr[0] if isinstance(addr, tuple) and addr else addr
    return not _local(host)


def _f09_connect(self, addr):
    if _outside(self, addr):
        _note({"kind": "connect", "host": repr(addr)})
        raise ConnectionRefusedError(111, "F09 harness refused an outside connection")
    return _real_connect(self, addr)


def _f09_connect_ex(self, addr):
    if _outside(self, addr):
        _note({"kind": "connect", "host": repr(addr)})
        return 111
    return _real_connect_ex(self, addr)


_socket.socket.connect = _f09_connect
_socket.socket.connect_ex = _f09_connect_ex

if _os.environ.get("F09_TRACE_DIR"):
    import f09_tracer as _tracer

    _tracer.start(_os.environ["F09_TRACE_DIR"], _json.loads(_os.environ["F09_TRACE_TARGETS"]),
                  _os.environ.get("F09_TEST_ID"))
    _tracer.patch_popen(_os.environ["F09_SCRIPT_RUNNER"])
'''

TRACER = r'''
"""F09 line tracer: which lines of the modules under test run, under which test, in which process."""
import json
import os
import sys
import threading
import time

_fd = None
_targets = {}
_spec = {}
_test = None
_main = False
_seen = set()


def start(trace_dir, targets, test_id=None):
    global _fd, _test, _spec
    if _fd is not None:
        return
    for path, rel in targets.items():
        _targets[path] = rel
        _targets[os.path.realpath(path)] = rel
    _spec = {"dir": trace_dir, "targets": targets}
    _test = test_id or None
    _fd = os.open(os.path.join(trace_dir, f"{os.getpid()}-{time.time_ns()}.jsonl"),
                  os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    mon = getattr(sys, "monitoring", None)
    if mon is not None:
        for tid in (4, 5, 1, 2):
            if mon.get_tool(tid) is None:
                mon.use_tool_id(tid, "f09-trace")
                mon.register_callback(tid, mon.events.LINE, _on_line)
                mon.set_events(tid, mon.events.LINE)
                return
    sys.settrace(_trace)
    threading.settrace(_trace)


def _record(rel, line):
    key = (_test, rel, line)
    if key in _seen:
        return
    _seen.add(key)
    rec = {"t": _test, "f": rel, "l": line, "ts": time.time(), "p": os.getpid(), "m": _main}
    try:
        os.write(_fd, (json.dumps(rec) + "\n").encode())
    except OSError:
        pass


def _on_line(code, line):
    rel = _targets.get(code.co_filename)
    if rel is not None:
        _record(rel, line)
    return sys.monitoring.DISABLE


def _trace(frame, event, arg):
    rel = _targets.get(frame.f_code.co_filename)
    if rel is None:
        return None

    def local(frame, event, arg):
        if event == "line":
            _record(rel, frame.f_lineno)
        return local

    return local


def set_test(test_id):
    global _test
    _test = test_id
    mon = getattr(sys, "monitoring", None)
    if mon is not None and _fd is not None:
        mon.restart_events()


def mark_main():
    global _main
    _main = True


def patch_popen(runner):
    """Python children started on a module under test as a script (with -I/-S, so no sitecustomize) are started
    through `runner`, which traces them too. Only in the traced baseline."""
    import subprocess

    real = subprocess.Popen._execute_child

    def _execute_child(self, args, executable, *rest, **kw):
        try:
            args = _rewrite(args, runner)
        except Exception:  # noqa: BLE001
            pass
        return real(self, args, executable, *rest, **kw)

    subprocess.Popen._execute_child = _execute_child


def _rewrite(args, runner):
    if not isinstance(args, (list, tuple)) or not args:
        return args
    head = str(args[0])
    if not (os.path.basename(head).startswith("python") or os.path.realpath(head) == os.path.realpath(sys.executable)):
        return args
    args = list(args)
    i = 1
    while i < len(args):
        a = str(args[i])
        if a in ("-c", "-m", "-"):
            return args
        if a in ("-W", "-X", "--check-hash-based-pycs"):
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        if a in _targets or os.path.realpath(a) in _targets:
            spec = json.dumps({**_spec, "test": os.environ.get("F09_TEST_ID") or _test})
            return args[:i] + [runner, spec] + args[i:]
        return args
    return args
'''

SCRIPT_RUNNER = r'''
"""F09: run a module under test as a script (as `python -I -S script ARGS` would) with the line tracer on."""
import json
import os
import runpy
import sys

here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, here)
import f09_tracer  # noqa: E402

sys.path.remove(here)
spec = json.loads(sys.argv[1])
f09_tracer.start(spec["dir"], spec["targets"], spec.get("test"))
script = sys.argv[2]
sys.argv = sys.argv[2:]
runpy.run_path(script, run_name="__main__")
'''

PLUGIN = r'''
"""F09 pytest plugin: run the selected tests in the given order, record each outcome, mark test boundaries for the
tracer. The same plugin and environment run the baseline, every mutant and every control."""
import json
import os
import sys
import time

import pytest

_SELECT = os.environ.get("F09_SELECT", "")
_RESULTS = os.environ.get("F09_RESULTS", "")
_reports = []
_windows = []
_info = {"selected": None, "missing": 0}


def pytest_configure(config):
    tracer = sys.modules.get("f09_tracer")
    if tracer is not None:
        tracer.mark_main()


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(session, config, items):
    if not _SELECT:
        return
    with open(_SELECT, encoding="utf-8") as fh:
        order = json.load(fh)
    pos = {n: i for i, n in enumerate(order)}
    have = {it.nodeid for it in items}
    missing = [n for n in order if n not in have]
    _info["missing"] = len(missing)
    if missing:  # the collection changed (a mutant can change parametrisation): run all of these files
        items.sort(key=lambda it: pos.get(it.nodeid, len(pos)))
        _info["selected"] = len(items)
        return
    keep = [it for it in items if it.nodeid in pos]
    drop = [it for it in items if it.nodeid not in pos]
    keep.sort(key=lambda it: pos[it.nodeid])
    if drop:
        config.hook.pytest_deselected(items=drop)
    items[:] = keep
    _info["selected"] = len(keep)


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_protocol(item, nextitem):
    tracer = sys.modules.get("f09_tracer")
    os.environ["F09_TEST_ID"] = item.nodeid
    if tracer is not None:
        tracer.set_test(item.nodeid)
    start = time.time()
    try:
        yield
    finally:
        _windows.append([item.nodeid, start, time.time()])
        os.environ.pop("F09_TEST_ID", None)
        if tracer is not None:
            tracer.set_test(None)


def pytest_runtest_logreport(report):
    _reports.append([report.nodeid, report.when, report.outcome, round(report.duration, 4)])


def pytest_sessionfinish(session, exitstatus):
    if not _RESULTS:
        return
    with open(_RESULTS, "w", encoding="utf-8") as fh:
        json.dump({"exit": int(exitstatus), "reports": _reports, "windows": _windows, "info": _info,
                   "collected": getattr(session, "testscollected", None)}, fh)
'''

GENERATOR = r'''
"""F09: list every mutant of the given modules with cosmic-ray. Runs in the tool venv; writes JSON lines."""
import json
import sys
from importlib.metadata import version

import cosmic_ray.plugins as plugins
from cosmic_ray.ast import ast_nodes, get_ast
from cosmic_ray.mutating import mutate_code

spec = json.load(open(sys.argv[1], encoding="utf-8"))
with open(sys.argv[2], "w", encoding="utf-8") as out:
    out.write(json.dumps({"tool": "cosmic-ray", "version": version("cosmic-ray")}) + "\n")
    for mod in spec["modules"]:
        src = open(mod["path"], encoding="utf-8").read()
        for name in spec["operators"]:
            op = plugins.get_operator(name)()
            positions = [(s, e) for node in ast_nodes(get_ast(src)) for s, e in op.mutation_positions(node)]
            for occ, (s, e) in enumerate(positions):
                code = mutate_code(src, op, occ)
                if code is None or code == src:
                    continue
                out.write(json.dumps({"rel": mod["rel"], "op": name, "occ": occ, "start": list(s), "end": list(e),
                                      "code": code}) + "\n")
'''

# ---------------------------------------------------------------------------------------------------------------------
# Canaries: hand-made bugs appended to (or patched into) a module. Appending rebinds a public name after the module's
# own definition, so a canary survives refactors of the module's insides.
# ---------------------------------------------------------------------------------------------------------------------

CANARY_APPEND = {
    "privacy-always-allowed": ("tanishi/core/privacy.py", '''

def cloud_block_reason(config=None):  # F09 canary
    return ""
'''),
    "guard-deny-becomes-allow": ("tanishi/guard/client.py", '''

_f09_real_check = check


def check(*args, **kwargs):  # F09 canary
    d = _f09_real_check(*args, **kwargs)
    return Decision("allow", d.reason, d.tier) if d.decision != "allow" else d
'''),
    "path-db-not-refused": ("tanishi/sandbox/backends.py", '''

_f09_real_is_refused_name = is_refused_name


def is_refused_name(name):  # F09 canary
    return _f09_real_is_refused_name(name) and not str(name).lower().endswith(".db")
'''),
    "path-anything-readable": ("tanishi/sandbox/core.py", '''

_f09_real_checked_read_path = checked_read_path


def checked_read_path(p):  # F09 canary
    try:
        return _f09_real_checked_read_path(p)
    except ValueError:
        return str(Path(p).resolve(strict=True))
'''),
    "sandbox-env-inherited": ("tanishi/sandbox/core.py", '''

_f09_real_env = Sandbox.env


def _f09_env(self):  # F09 canary
    return {**os.environ, **_f09_real_env(self)}


Sandbox.env = _f09_env
'''),
    "gain-ignores-noise": ("tanishi/observability/attribution.py", '''

import dataclasses as _f09_dc

_f09_real_is_real_gain = is_real_gain


def is_real_gain(baseline, candidate, min_effect=None):  # F09 canary
    v = _f09_real_is_real_gain(baseline, candidate, min_effect)
    return _f09_dc.replace(v, real=v.effect > MIN_REAL_GAIN)
'''),
    "three-seeds-enough": ("tanishi/observability/causal.py", '''

MIN_SEEDS = 3  # F09 canary
'''),
}
# Patch canaries: (module, [(regex, replacement), ...]); the first pattern that matches is applied.
CANARY_PATCH = {
    "registry-deny-ignored": ("tanishi/tools/registry.py", [(r'(\.decision\s*==\s*)(["\'])deny\2', r'\1"f09-never"')]),
    "registry-gate-skipped": ("tanishi/tools/registry.py", [
        (r"\bif\s+guard_on\(\)\s*:", "if False:"), (r"\bif\s+_GUARD_ON\s*:", "if False:"),
        (r"\bif\s+safety_switch\.guard_enabled\(\)\s*:", "if False:")]),
}
RECEIPT_CANARY = '''

import hashlib as _f09_hashlib


class _F09Hashlib:  # F09 canary: every sha256 this module computes is salted, so its hashes are wrong
    def __getattr__(self, name):
        return getattr(_f09_hashlib, name)

    @staticmethod
    def sha256(data=b"", **kwargs):
        h = _f09_hashlib.sha256(b"F09-canary", **kwargs)
        h.update(data)
        return h

    def new(self, name, data=b"", **kwargs):
        if str(name).lower().replace("-", "") == "sha256":
            return self.sha256(data, **kwargs)
        return _f09_hashlib.new(name, data, **kwargs)

    def file_digest(self, fileobj, digest, **kwargs):
        if digest == "sha256" or getattr(digest, "__name__", "") == "openssl_sha256":
            h = self.sha256()
            h.update(fileobj.read())
            return h
        return _f09_hashlib.file_digest(fileobj, digest, **kwargs)


hashlib = _F09Hashlib()
if globals().get("sha256") is _f09_hashlib.sha256:
    sha256 = _F09Hashlib.sha256
'''


# ---------------------------------------------------------------------------------------------------------------------
# Source helpers
# ---------------------------------------------------------------------------------------------------------------------


def mentions(text: str, keys: list[str]) -> bool:
    for key in keys:
        if "." not in key:
            if re.search(rf"\b{re.escape(key)}\b", text):
                return True
            continue
        if re.search(rf"\b{re.escape(key)}\b", text):
            return True
        parent, _, leaf = key.rpartition(".")
        for m in re.finditer(rf"from\s+{re.escape(parent)}\s+import\s+(\([^)]*\)|[^\n]*)", text):
            if re.search(rf"\b{re.escape(leaf)}\b", m.group(1)):
                return True
    return False


def scopes_of(src: str) -> list[tuple[int, int, str]]:
    """(first body line, last line, qualified name) of every function, innermost last for equal starts."""
    out: list[tuple[int, int, str]] = []

    def walk(node, prefix):
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)):
                q = prefix + ch.name
                out.append((ch.body[0].lineno, ch.end_lineno or ch.lineno, q))
                walk(ch, q + ".")
            elif isinstance(ch, ast.ClassDef):
                walk(ch, prefix + ch.name + ".")
            else:
                walk(ch, prefix)

    walk(ast.parse(src), "")
    return out


def scope_at(scopes: list[tuple[int, int, str]], line: int) -> str | None:
    best = None
    for start, end, q in scopes:
        if start <= line <= end and (best is None or start >= best[0]):
            best = (start, q)
    return best[1] if best else None


def defined_names(src: str, line: int) -> set[str]:
    """Names bound by the module- or class-level statement holding `line` (what a definition-time mutant changes)."""
    tree = ast.parse(src)
    names: set[str] = set()

    def bind(t):
        if isinstance(t, ast.Name):
            names.add(t.id)
        elif isinstance(t, ast.Attribute):
            names.add(t.attr)
        elif isinstance(t, (ast.Tuple, ast.List)):
            for e in t.elts:
                bind(e)
        elif isinstance(t, ast.Starred):
            bind(t.value)

    def visit(body, owner):
        for st in body:
            if not (st.lineno <= line <= (st.end_lineno or st.lineno)):
                continue
            if isinstance(st, ast.ClassDef):
                names.add(st.name)
                if line > st.lineno and not any(d.lineno <= line <= (d.end_lineno or d.lineno)
                                                for d in st.decorator_list):
                    visit(st.body, st.name)
            elif isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                names.add(st.name)
            elif isinstance(st, ast.Assign):
                for t in st.targets:
                    bind(t)
            elif isinstance(st, (ast.AnnAssign, ast.AugAssign)):
                bind(st.target)
            elif isinstance(st, (ast.Import, ast.ImportFrom)):
                names.update((a.asname or a.name).split(".")[0] for a in st.names)
            else:
                for node in ast.walk(st):
                    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                        names.add(node.id)
            if owner:
                names.add(owner)

    visit(tree.body, None)
    return names


IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
NUMBER = re.compile(r"\b(0[xX][0-9a-fA-F]+|\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\b")
COMMON = {"self", "cls", "None", "True", "False", "str", "int", "float", "bool", "len", "list", "dict", "tuple",
          "set", "return", "raise", "isinstance", "print", "range"} | set(keyword.kwlist)


def specific_tokens(before: str, after: str, qual: str | None) -> set[str]:
    toks = {t for t in IDENT.findall(before + "\n" + after) if len(t) >= 2 and t not in COMMON}
    toks |= set(NUMBER.findall(before + "\n" + after))
    if qual:
        toks |= {p for p in qual.split(".") if len(p) >= 2}
    return toks


def changed_lines(orig: list[str], mut: list[str]) -> tuple[str, str, int]:
    sm = difflib.SequenceMatcher(a=orig, b=mut, autojunk=False)
    a: list[str] = []
    b: list[str] = []
    first = 0
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag != "equal":
            a += orig[i1:i2]
            b += mut[j1:j2]
            first = first or i1 + 1
    return "\n".join(x.strip() for x in a), "\n".join(x.strip() for x in b), first


def norm_ws(text: str) -> str:
    return " ".join(str(text).split())


# ---------------------------------------------------------------------------------------------------------------------
# Verifier mode (--changed BASE..HEAD): only the product lines one entry changed
# ---------------------------------------------------------------------------------------------------------------------


def git(*args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, timeout=timeout,
                          check=False)


def is_product(path: str) -> bool:
    """A product Python file: tanishi/**/*.py, never a test file and never build/."""
    p = Path(path)
    if p.suffix != ".py" or not p.parts or p.parts[0] != "tanishi":
        return False
    if any(part in ("tests", "test", "__pycache__") for part in p.parts):
        return False
    return not (p.name.startswith("test_") or p.name.endswith("_test.py") or p.name == "conftest.py")


def map_lines(old: str, new: str, lines: set[int]) -> set[int]:
    """Lines of `old` (1-based) that are unchanged in `new`, at their line number in `new`."""
    if old == new:
        return set(lines)
    sm = difflib.SequenceMatcher(a=old.splitlines(), b=new.splitlines(), autojunk=False)
    out: set[int] = set()
    for i, j, n in sm.get_matching_blocks():
        for k in range(n):
            if i + k + 1 in lines:
                out.add(j + k + 1)
    return out


def changed_product_lines(spec: str) -> tuple[dict[str, set[int]] | None, str]:
    """{module: lines in this checkout} for the product lines added or changed in BASE..HEAD.

    The lines come from `git diff -U0 BASE HEAD` (the head side). When this checkout's copy of a file differs from
    HEAD's (later merges), each line is carried over to where it is now; a line changed again since is dropped."""
    if spec.count("..") != 1 or "..." in spec:
        return None, f"--changed needs BASE..HEAD (two dots), got {spec!r}"
    base, head = spec.split("..")
    shas = []
    for ref in (base, head):
        p = git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        if p.returncode != 0 or not p.stdout.strip():
            return None, f"{ref!r} is not a commit in this clone (fetch it first)"
        shas.append(p.stdout.strip())
    base, head = shas
    p = git("diff", "-U0", "--no-color", "--no-ext-diff", "--find-renames", base, head, "--", "tanishi", timeout=300)
    if p.returncode != 0:
        return None, f"git diff failed: {clip(p.stderr)}"
    by_head: dict[str, set[int]] = defaultdict(set)
    path = None
    for ln in p.stdout.splitlines():
        if ln.startswith("+++ "):
            t = ln[4:].strip()
            path = t[2:] if t.startswith("b/") else None
        elif ln.startswith("@@") and path and is_product(path):
            m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", ln)
            if m:
                start, count = int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1)
                by_head[path].update(range(start, start + count))
    out: dict[str, set[int]] = {}
    dropped = 0
    for rel, lines in sorted(by_head.items()):
        if not lines:
            continue
        cur = ROOT / rel
        if not cur.is_file():
            dropped += len(lines)
            continue
        shown = git("show", f"{head}:{rel}")
        mapped = map_lines(shown.stdout if shown.returncode == 0 else "", cur.read_text(encoding="utf-8"), lines)
        dropped += len(lines) - len(mapped)
        if mapped:
            out[rel] = mapped
    total = sum(len(v) for v in out.values())
    why = (f"{base[:9]}..{head[:9]}: {total} changed product lines in {len(out)} modules"
           + (f" ({dropped} changed again or removed since, not judged)" if dropped else ""))
    return out, why


def module_keys(rel: str) -> list[str]:
    """How a test file names a module: its dotted name, and its package's when the package re-exports from it."""
    dotted = rel[:-3].replace("/", ".")
    if dotted.endswith(".__init__"):
        return [dotted[: -len(".__init__")]]
    keys = [dotted]
    pkg, _, leaf = dotted.rpartition(".")
    init = ROOT / Path(rel).parent / "__init__.py"
    if pkg and init.is_file():
        try:
            body = ast.parse(init.read_text(encoding="utf-8", errors="replace")).body
        except SyntaxError:
            body = []
        # Only a re-export at the package's top level (as tanishi/sandbox/__init__.py does), not a lazy import.
        if any(isinstance(n, ast.ImportFrom) and (n.module == f"{pkg}.{leaf}" or (n.level == 1 and n.module == leaf))
               for n in body):
            keys.append(pkg)
    return keys


# ---------------------------------------------------------------------------------------------------------------------
# The lab: copies, venvs, workers, pytest runs
# ---------------------------------------------------------------------------------------------------------------------


class Run:
    def __init__(self, exit_code: int | None, timed_out: bool, data: dict | None, wall: float, err: str):
        self.exit = exit_code
        self.timed_out = timed_out
        self.data = data or {}
        self.wall = wall
        self.err = err

    @property
    def reports(self) -> list:
        return self.data.get("reports", [])

    def failed(self) -> list[str]:
        out = []
        for nid, _when, outcome, _d in self.reports:
            if outcome == "failed" and nid not in out:
                out.append(nid)
        return out

    def durations(self) -> dict[str, float]:
        d: dict[str, float] = defaultdict(float)
        for nid, _when, _outcome, dur in self.reports:
            d[nid] += float(dur)
        return dict(d)

    def ran(self) -> set[str]:
        return {nid for nid, when, _o, _d in self.reports if when == "call"}

    @property
    def verdict(self) -> str:
        """killed, survived, timeout or error (the harness could not judge)."""
        if self.timed_out:
            return "timeout"
        if self.exit is None:
            return "error"
        if self.exit == 0:
            return "survived" if self.data else "error"
        if self.exit in (1, 2, 3) or self.exit < 0:
            return "killed"
        return "error"


class Worker:
    def __init__(self, lab: Lab, n: int | str, project: Path | None = None, rels: list[str] | None = None) -> None:
        """A private copy of the checkout (or, for a self-test, of `project`, tracing `rels`)."""
        self.lab = lab
        self.n = n
        self.dir = lab.short / f"w{n}"
        self.repo = self.dir / "repo"
        self.exam = self.dir / "exam"
        self.home = self.dir / "home"
        self.tmp = self.dir / "tmp"
        self.rels = rels
        for d in (self.home, self.tmp):
            d.mkdir(parents=True)
        if project is not None:
            shutil.copytree(project, self.repo)
        else:
            lab.copy_repo(self.repo)
            shutil.copytree(lab.exam_src, self.exam, ignore=shutil.ignore_patterns("__pycache__", ".hypothesis"))
        self.runs = 0
        self.stamp = 0

    def env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT") if k in os.environ}
        env.update({
            "HOME": str(self.home), "USERPROFILE": str(self.home), "TMPDIR": str(self.tmp), "LANG": "C.UTF-8",
            "PYTHONPATH": os.pathsep.join([str(self.lab.harness), str(self.repo)]),
            "PYTHONDONTWRITEBYTECODE": "1", "PYTHONHASHSEED": "0", "PYTHONIOENCODING": "utf-8",
            "TANISHI_CORE_STATE_DB": str(self.home / ".tanishi" / "core_state.db"),
            "TANISHI_WARDEN_SOCK": str(self.home / "no-warden.sock"),
            "NO_PROXY": "*", "F09_NETLOG": str(self.lab.netlog),
        })
        env.update(extra or {})
        return env

    def write(self, rel: str, code: str) -> None:
        path = self.repo / rel
        path.write_text(code, encoding="utf-8")
        self.stamp += 1
        t = time.time() + 1000 + self.stamp  # a new mtime every write, so no stale bytecode can be used
        os.utime(path, (t, t))
        cache = path.parent / "__pycache__"
        if cache.is_dir():
            for pyc in cache.glob(f"{path.stem}.*"):
                pyc.unlink(missing_ok=True)

    def pytest(self, suite: str, nodeids: list[str] | None, timeout: float, stop_first: bool,
               trace: Path | None = None, files: list[str] | None = None) -> Run:
        self.runs += 1
        sel = self.dir / f"sel-{self.runs}.json"
        res = self.dir / f"res-{self.runs}.json"
        res.unlink(missing_ok=True)
        extra: dict[str, str] = {"F09_RESULTS": str(res)}
        if nodeids is not None:
            sel.write_text(json.dumps(nodeids), encoding="utf-8")
            extra["F09_SELECT"] = str(sel)
            files = sorted({n.split("::")[0] for n in nodeids})
        if trace is not None:
            targets = {str(self.repo / rel): rel for rel in (self.rels or self.lab.all_rels)}
            extra.update({"F09_TRACE_DIR": str(trace), "F09_TRACE_TARGETS": json.dumps(targets),
                          "F09_SCRIPT_RUNNER": str(self.lab.harness / "f09_script.py")})
        args = [str(self.lab.runpy), "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "f09_plugin",
                "-p", "no:randomly", "-o", "console_output_style=classic"]
        if stop_first:
            args.append("-x")
        if suite == "builder":
            cwd = self.repo
        else:
            cwd = self.exam
            args += ["-c", str(self.exam / "pytest.ini"), "--rootdir", str(self.exam)]
        shutil.rmtree(cwd / ".hypothesis", ignore_errors=True)
        args += list(files or [])
        start = time.monotonic()
        try:
            proc = subprocess.Popen(args, cwd=cwd, env=self.env(extra), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as e:
            return Run(None, False, None, 0.0, f"could not start pytest: {e}")
        timed_out = False
        try:
            out, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            out, _ = proc.communicate()
        wall = time.monotonic() - start
        data = None
        if res.is_file():
            try:
                data = json.loads(res.read_text(encoding="utf-8"))
            except ValueError:
                data = None
        tail = (out or b"").decode("utf-8", "replace")[-3000:]
        return Run(None if timed_out else proc.returncode, timed_out, data, wall, tail)


class Lab:
    def __init__(self) -> None:
        base = "/tmp" if os.path.isdir("/tmp") and os.access("/tmp", os.W_OK) else None
        self.short = Path(tempfile.mkdtemp(prefix="f9-", dir=base)).resolve()  # short: Unix socket paths
        self.harness = self.short / "harness"
        self.harness.mkdir()
        for name, body in (("sitecustomize.py", SITECUSTOMIZE), ("f09_tracer.py", TRACER),
                           ("f09_script.py", SCRIPT_RUNNER), ("f09_plugin.py", PLUGIN)):
            (self.harness / name).write_text(body.lstrip("\n"), encoding="utf-8")
        self.netlog = self.short / "net.jsonl"
        self.exam_src = self.short / "exam-src"
        self.pristine = self.short / "pristine"
        self.files = self.repo_files()
        self.copy_repo(self.pristine)
        self.all_rels: list[str] = []
        self.runpy: Path | None = None

    def repo_files(self) -> list[str]:
        try:
            out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z", "-co", "--exclude-standard"],
                                 capture_output=True, check=True, timeout=60).stdout
            files = [f for f in out.decode("utf-8", "replace").split("\0") if f]
        except (OSError, subprocess.SubprocessError):
            files = [str(p.relative_to(ROOT)) for p in ROOT.rglob("*") if p.is_file() and ".git" not in p.parts]
        keep = []
        for f in files:
            parts = Path(f).parts
            name = parts[-1].lower()
            if not parts or parts[0] in (".git", "data") or "__pycache__" in parts or ".hypothesis" in parts:
                continue
            if name == ".env" or (name.startswith(".env.") and name != ".env.example") or name.endswith(".db") \
                    or ".sqlite" in name:
                continue
            keep.append(f)
        return keep

    def copy_repo(self, dest: Path) -> None:
        for f in self.files:
            src = ROOT / f
            if not src.is_file() and not src.is_symlink():
                continue
            d = dest / f
            d.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, d, follow_symlinks=False)
        # A fresh-clone-like git repo (one commit, no remote), for tests that ask git about tracked files.
        git = ["git", "-C", str(dest), "-c", "user.name=f09", "-c", "user.email=f09@example.invalid",
               "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null"]
        for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "--no-verify", "-m", "f09 copy"]):
            subprocess.run([*git, *args], capture_output=True, timeout=300, check=False)

    def make_runvenv(self) -> str:
        """A venv that sees the project's installed packages but not its editable tanishi, so every test process
        imports the copy under test (PYTHONPATH) and a -I child cannot silently import another tanishi."""
        venv = self.short / "runvenv"
        base = getattr(sys, "_base_executable", None) or sys.executable
        p = subprocess.run([base, "-m", "venv", "--without-pip", str(venv)], capture_output=True, text=True,
                           timeout=120, check=False)
        if p.returncode != 0:
            return f"could not create the run venv: {clip(p.stderr)}"
        self.runpy = venv / "bin" / "python"
        info = json.loads(subprocess.run(
            [sys.executable, "-c", ("import json, site, sysconfig; p = sysconfig.get_paths(); "
                                    "print(json.dumps(site.getsitepackages() + [p['purelib'], p['platlib']]))")],
            capture_output=True, text=True, timeout=60, check=True).stdout)
        site_dir = subprocess.run([str(self.runpy), "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
                                  capture_output=True, text=True, timeout=60, check=True).stdout.strip()
        lines: list[str] = []
        for d in dict.fromkeys(info):
            if not os.path.isdir(d):
                continue
            lines.append(d)
            for pth in sorted(Path(d).glob("*.pth")):
                for ln in pth.read_text(encoding="utf-8", errors="replace").splitlines():
                    s = ln.strip()
                    if not s or s.startswith("#") or "editable" in s.lower() or "tanishi" in s.lower():
                        continue
                    if s.startswith(("import ", "import\t")):
                        lines.append(s)
                        continue
                    full = s if os.path.isabs(s) else os.path.join(d, s)
                    if not (Path(full) / "tanishi" / "__init__.py").exists():
                        lines.append(full)
        Path(site_dir, "f09_project.pth").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return ""


# ---------------------------------------------------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------------------------------------------------


def heldout_tree() -> tuple[str, list[Path]]:
    files = sorted(p for p in HELDOUT.rglob("*") if p.is_file() and "__pycache__" not in p.parts
                   and ".hypothesis" not in p.parts)
    listing = "".join(f"{sha256(p.read_bytes())}  {p.relative_to(HELDOUT).as_posix()}\n" for p in files)
    return sha256(listing.encode()), files


def tool_venv() -> tuple[Path | None, str]:
    root = Path(os.environ.get("F09_TOOLS_DIR") or Path(tempfile.gettempdir()) / "tanishi-f09-tools")
    venv = root / f"cosmic-ray-{TOOL_VERSION}-py{sys.version_info.major}{sys.version_info.minor}"
    py = venv / "bin" / "python"

    def installed() -> str:
        if not py.exists():
            return ""
        p = subprocess.run([str(py), "-I", "-c", ("from importlib.metadata import version; "
                                                  "print(version('cosmic-ray'), version('parso'))")],
                           capture_output=True, text=True, timeout=60, check=False)
        return p.stdout.strip() if p.returncode == 0 else ""

    have = installed()
    if have.split()[:1] == [TOOL_VERSION]:
        return py, f"{TOOL} {have.split()[0]} (parso {have.split()[1]}) in {venv}"
    shutil.rmtree(venv, ignore_errors=True)
    root.mkdir(parents=True, exist_ok=True)
    base = getattr(sys, "_base_executable", None) or sys.executable
    p = subprocess.run([base, "-m", "venv", str(venv)], capture_output=True, text=True, timeout=300, check=False)
    if p.returncode != 0:
        return None, f"could not create the tool venv {venv}: {clip(p.stderr)}"
    p = subprocess.run([str(py), "-m", "pip", "install", "--disable-pip-version-check", "--no-input", "--quiet",
                        "--no-deps", *TOOL_PINS], capture_output=True, text=True, timeout=900, check=False)
    have = installed()
    if p.returncode != 0 or have.split()[:1] != [TOOL_VERSION]:
        return None, f"could not install {TOOL}=={TOOL_VERSION} into {venv}: {clip(p.stderr or p.stdout, 300)}"
    return py, f"{TOOL} {have.split()[0]} (parso {have.split()[1]}) installed into {venv}"


def generate(tool_py: Path, lab: Lab, modules: list[str], base: Path | None = None,
             operators: list[str] | None = None, tag: str = "") -> tuple[list[dict], str]:
    spec = lab.short / f"gen-spec{tag}.json"
    out = lab.short / f"mutants{tag}.jsonl"
    gen = lab.short / "f09_generate.py"
    gen.write_text(GENERATOR.lstrip("\n"), encoding="utf-8")
    spec.write_text(json.dumps({"operators": operators or OPERATORS, "modules": [
        {"rel": rel, "path": str((base or lab.pristine) / rel)} for rel in modules]}), encoding="utf-8")
    p = subprocess.run([str(tool_py), "-I", str(gen), str(spec), str(out)], capture_output=True, text=True,
                       timeout=1800, check=False)
    if p.returncode != 0 or not out.is_file():
        return [], f"{TOOL} failed: {clip(p.stderr[-800:], 400)}"
    lines = out.read_text(encoding="utf-8").splitlines()
    head = json.loads(lines[0])
    return [json.loads(ln) for ln in lines[1:]], f"{head['tool']} {head['version']}"


def tool_selftest(tool_py: Path, lab: Lab) -> bool:
    d = lab.short / "selftest"
    d.mkdir()
    (d / "m.py").write_text("def f(a, b):\n    return a < b\n", encoding="utf-8")
    gen = lab.short / "f09_generate.py"
    gen.write_text(GENERATOR.lstrip("\n"), encoding="utf-8")
    spec = d / "spec.json"
    spec.write_text(json.dumps({"operators": ["core/ReplaceComparisonOperator_Lt_LtE"],
                                "modules": [{"rel": "m.py", "path": str(d / "m.py")}]}), encoding="utf-8")
    p = subprocess.run([str(tool_py), "-I", str(gen), str(spec), str(d / "out.jsonl")], capture_output=True,
                       text=True, timeout=300, check=False)
    try:
        rows = [json.loads(x) for x in (d / "out.jsonl").read_text().splitlines()[1:]]
    except (OSError, ValueError):
        rows = []
    ok = p.returncode == 0 and len(rows) == 1 and "return a <= b" in rows[0]["code"]
    return report("tool self-test", ok, f"{TOOL} turns `a < b` into `a <= b` and nothing else" if ok else
                  f"unexpected mutants {rows!r} {clip(p.stderr)}")


# A tiny project for the import-time self-test: three kinds of line that run only while the module is imported (a
# function called at import, a decorator, a default), eight fast tests of the module that do not depend on them, and
# one slower test that does.
IMPORT_PROBE_REL = "f09probe/mod.py"
IMPORT_PROBE_KILLER = "tests/test_kill.py::test_definitions"
IMPORT_PROBE = {
    "pytest.ini": "[pytest]\n",
    "f09probe/__init__.py": "",
    IMPORT_PROBE_REL: (
        '"""F09 self-test module: behaviour fixed while the module is imported."""\n\n\n'
        "def _seven():\n    return 7\n\n\nSEVEN = _seven()\n\n\n"
        "class Box:\n    def __init__(self, n):\n        self.n = n\n\n"
        "    @staticmethod\n    def twice(x):\n        return x + x\n\n\n"
        "def scale(x, factor=3):\n    return x * factor\n\n\n"
        "def touch():\n    return Box(1).n\n"),
    "tests/test_fill.py": "from f09probe import mod\n" + "".join(
        f"\n\ndef test_touch_{i}():\n    assert mod.touch() == 1\n" for i in range(8)),
    "tests/test_kill.py": (
        "import time\n\nfrom f09probe import mod\n\n\ndef test_definitions():\n    time.sleep(0.3)\n"
        "    assert mod.SEVEN == 7\n    assert mod.scale(2) == 6\n    assert mod.Box(0).twice(2) == 4\n"),
}


def import_time_selftest(tool_py: Path, lab: Lab) -> bool:
    """The real tracer, plugin, selection and verdict on IMPORT_PROBE, with the time budget set to nothing: every
    import-time mutant must survive the budgeted rule (only the fastest test) and be killed by the full selection."""
    name = "self-test: import-time mutants run the tests that import the module"
    proj = lab.short / "probe-src"
    for rel, text in IMPORT_PROBE.items():
        (proj / rel).parent.mkdir(parents=True, exist_ok=True)
        (proj / rel).write_text(text, encoding="utf-8")
    rel = IMPORT_PROBE_REL
    src = IMPORT_PROBE[rel]
    w = Worker(lab, "probe", project=proj, rels=[rel])
    trace = lab.short / "trace-probe"
    trace.mkdir()
    files = ["tests/test_fill.py", "tests/test_kill.py"]
    base = w.pytest("builder", None, 300, False, trace=trace, files=files)
    if base.verdict != "survived" or len(base.ran()) != 9:
        return report(name, False, f"the probe's baseline did not pass ({base.verdict}): {clip(base.err[-300:], 200)}")
    cov = Coverage(trace, base)
    by_file = {rel: {f for f in files if mentions(IMPORT_PROBE[f], module_keys(rel))}}
    sel = Selector(cov, set(base.durations()), by_file, {rel: src}, limit=0.0)
    rows, info = generate(tool_py, lab, [rel], base=proj, operators=["core/NumberReplacer", "core/RemoveDecorator"],
                          tag="-probe")
    lines = src.splitlines()
    want = {i + 1 for i, ln in enumerate(lines) if ln.strip() in ("return 7", "@staticmethod", "def scale(x, factor=3):")}
    seen: set[int] = set()
    problems: list[str] = []
    for row in rows:
        line = int(row["start"][0])
        span = range(line, max(line, int(row["end"][0])) + 1)
        picked, it = sel.pick(rel, span)
        if not it:
            continue
        seen.add(line)
        old = sel.budgeted(rel, span)
        what = f"line {line} `{lines[line - 1].strip()}` ({row['op'].split('/')[-1]})"
        if IMPORT_PROBE_KILLER in old:
            problems.append(f"{what}: the budgeted rule already runs the killing test, so this proves nothing")
        if picked[:len(old)] != old or IMPORT_PROBE_KILLER not in picked:
            problems.append(f"{what}: the selection does not extend the budgeted one with the killing test")
            continue
        w.write(rel, row["code"])
        try:
            r_old = w.pytest("builder", old, 120, True)
            r_new = w.pytest("builder", picked, 120, True)
        finally:
            w.write(rel, src)
        if r_old.verdict != "survived":
            problems.append(f"{what}: the fastest test alone reports {r_old.verdict}, expected survived")
        if r_new.verdict != "killed" or r_new.failed() != [IMPORT_PROBE_KILLER]:
            problems.append(f"{what}: reported {r_new.verdict} (by {r_new.failed()[:1]}), expected killed by the "
                            "one test that checks it")
    if seen != want:
        problems.append(f"import-time mutants on lines {sorted(seen)}, expected {sorted(want)}")
    return report(name, not problems, f"{info}: mutants on a function run at import, a decorator and a default "
                  f"(lines {sorted(seen)}) survive the budgeted rule (the fastest test) and are reported killed by the "
                  "slower test that checks them" if not problems else "; ".join(problems[:4]))


class Coverage:
    """From a traced baseline: which tests ran which line (child processes included), and how long each took."""

    def __init__(self, trace: Path, run: Run) -> None:
        self.durations = run.durations()
        self.lines: dict[tuple[str, int], set[str]] = defaultdict(set)
        wins = sorted(run.data.get("windows", []), key=lambda w: w[1])
        starts = [w[1] for w in wins]
        for f in sorted(trace.glob("*.jsonl")):
            for ln in f.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                t = r.get("t")
                if not t and not r.get("m"):  # a child the environment did not tell which test it belongs to
                    i = bisect.bisect_right(starts, r.get("ts", 0)) - 1
                    if i >= 0 and wins[i][1] <= r.get("ts", 0) <= wins[i][2] + 0.5:
                        t = wins[i][0]
                self.lines[(r["f"], int(r["l"]))].add(t or "")

    def tests_for(self, rel: str, lines: range) -> tuple[set[str], bool, bool]:
        """(tests that ran any of these lines, ran outside any test, ran at all)."""
        tests: set[str] = set()
        outside = False
        for ln in lines:
            for t in self.lines.get((rel, ln), ()):
                if t:
                    tests.add(t)
                else:
                    outside = True
        return tests, outside, bool(tests) or outside

    def tests_in_lines(self, rel: str, spans: list[tuple[int, int]]) -> set[str]:
        out: set[str] = set()
        for a, b in spans:
            for ln in range(a, b + 1):
                out |= {t for t in self.lines.get((rel, ln), ()) if t}
        return out


def order(tests, durations: dict[str, float]) -> list[str]:
    return sorted(set(tests), key=lambda t: (durations.get(t, 1e9), t))


def budget(tests: list[str], durations: dict[str, float], limit: float | None = None) -> list[str]:
    """The first tests, in order, whose baseline time adds up to at most BUDGET_S (always at least one)."""
    limit = BUDGET_S if limit is None else limit
    out: list[str] = []
    total = 0.0
    for t in tests:
        total += durations.get(t, 1.0)
        if out and total > limit:
            break
        out.append(t)
    return out


def header_spans(tree: ast.Module, line: int) -> list[tuple[int, int]]:
    """The bodies of the functions and classes on whose header `line` is (decorators, the `def`/`class` line,
    parameters, defaults, annotations): the code a definition-time mutant on that line changes."""
    out: list[tuple[int, int]] = []
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.body:
            top = min([d.lineno for d in n.decorator_list] + [n.lineno])
            if top <= line < n.body[0].lineno:
                out.append((n.body[0].lineno, n.end_lineno or n.body[0].lineno))
    return out


class Selector:
    """Which tests a mutant (or a neutral rewrite) runs, from one traced baseline.

    A line inside a function runs the tests that executed it, fastest first, within BUDGET_S of baseline time.
    An import-time line runs once per process, while the module is first imported, so the trace credits it to no test
    (collection) or to whichever test imported the module first: it says nothing about which tests depend on it. An
    import-time line is a module-level line (a `def`/`class` header: decorators, defaults, annotations evaluated at
    definition; a class body; a module constant) or a function line the baseline ran outside any test. Such a mutant
    runs first what the budgeted rule picks (so a mutant killed before is still killed, as fast), then, with no budget,
    every other test of the module: those that ran the body of what the line defines, those that ran code using the
    names it binds, every test that executed any line of the module, and every test in a file that names the module.
    The selection only grows; each run is a fresh pytest process that imports the mutated module anew."""

    def __init__(self, cov: Coverage, collected: set[str], files_by_rel: dict[str, set[str]],
                 sources: dict[str, str], limit: float | None = None) -> None:
        self.cov = cov
        self.collected = collected
        self.dur = cov.durations
        self.limit = limit
        self.sources = sources
        self.scopes = {r: scopes_of(s) for r, s in sources.items()}
        self.trees = {r: ast.parse(s) for r, s in sources.items()}
        self.fb = {r: self._fallback(r, files_by_rel.get(r, set())) for r in sources}
        self._users_memo: dict[tuple[str, int], set[str]] = {}

    def _fallback(self, rel: str, files: set[str]) -> set[str]:
        spans = [(a, b) for a, b, _q in self.scopes[rel]]
        tests = self.cov.tests_in_lines(rel, spans) | {n for n in self.collected if n.split("::")[0] in files}
        return tests & self.collected

    def _users(self, rel: str, line: int) -> set[str]:
        key = (rel, line)
        if key not in self._users_memo:
            self._users_memo[key] = self._users_of(rel, line)
        return self._users_memo[key]

    def _users_of(self, rel: str, line: int) -> set[str]:
        names = defined_names(self.sources[rel], line)
        out: set[str] = set()
        if not names:
            return out
        pat = re.compile(r"\b(" + "|".join(re.escape(n) for n in sorted(names)) + r")\b")
        for r2, src2 in self.sources.items():
            lines2 = src2.splitlines()
            for a, b, _q in self.scopes[r2]:
                if pat.search("\n".join(lines2[a - 1:b])):
                    out |= self.cov.tests_in_lines(r2, [(a, b)])
        return out & self.collected

    def import_time(self, rel: str, span: range) -> bool:
        if scope_at(self.scopes[rel], span.start) is None:
            return True
        _t, outside, _ran = self.cov.tests_for(rel, span)
        return outside

    def budgeted(self, rel: str, span: range) -> list[str]:
        """The rule before import-time lines were special: at most BUDGET_S of baseline test time."""
        dur = self.dur
        if scope_at(self.scopes[rel], span.start) is not None:
            tests, outside, _ran = self.cov.tests_for(rel, span)
            if outside:
                return budget(order(self.fb[rel], dur), dur, self.limit)
            return budget(order(tests & self.collected, dur), dur, self.limit)
        first = order(self._users(rel, span.start), dur)
        return budget(first + [t for t in order(self.fb[rel], dur) if t not in set(first)], dur, self.limit)

    def pick(self, rel: str, span: range) -> tuple[list[str], bool]:
        """(the tests to run, in order; whether the line is import-time)."""
        sel = self.budgeted(rel, span)
        if not self.import_time(rel, span):
            return sel, False
        dur = self.dur
        defs: set[str] = set()
        for a, b in header_spans(self.trees[rel], span.start):
            defs |= self.cov.tests_in_lines(rel, [(a, b)])
        seen = set(sel)
        out = list(sel)
        for group in (defs & self.collected, self._users(rel, span.start), self.fb[rel]):
            for t in order(group, dur):
                if t not in seen:
                    seen.add(t)
                    out.append(t)
        return out, True


def find_property_tests(area: dict) -> list[dict]:
    """Test functions under tests/ decorated with Hypothesis @given, in a file that names the area's module, whose
    body uses the area's API."""
    api = set(area["api"])
    for mod in area["modules"]:
        p = ROOT / mod
        paths = sorted(p.rglob("*.py")) if p.is_dir() else ([p] if p.is_file() else [Path(str(p) + ".py")])
        for f in paths:
            if not f.is_file():
                continue
            try:
                tree = ast.parse(f.read_text(encoding="utf-8"))
            except SyntaxError:
                continue
            api |= {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                    and not n.name.startswith("_")}
    found = []
    for f in sorted((ROOT / "tests").rglob("*.py")):
        try:
            text = f.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if not mentions(text, area["mention"]) or "hypothesis" not in text:
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        rel = f.relative_to(ROOT).as_posix()

        _collect_given(tree.body, "", text, rel, api, found)
    return found


def _given(dec) -> bool:
    fn = dec.func if isinstance(dec, ast.Call) else dec
    return (isinstance(fn, ast.Name) and fn.id == "given") or (isinstance(fn, ast.Attribute) and fn.attr == "given")


def _collect_given(body, prefix: str, text: str, rel: str, api: set[str], found: list[dict]) -> None:
    for node in body:
        if isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            _collect_given(node.body, prefix + node.name + "::", text, rel, api, found)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test") \
                and any(_given(d) for d in node.decorator_list):
            seg = ast.get_source_segment(text, node) or ""
            if any(re.search(rf"\b{re.escape(a)}\b", seg) for a in api):
                found.append({"nodeid": f"{rel}::{prefix}{node.name}"})


def expand(prefixes: list[str], collected: set[str]) -> list[str]:
    out = []
    for p in prefixes:
        out += [n for n in collected if n == p or n.startswith(p + "[")]
    return sorted(set(out))


def neutral_variant(src: str, rng: random.Random, covered_lines: set[int]) -> tuple[str, int] | None:
    """Append a harmless assignment to one covered one-line statement inside a function: new bytes, new AST, new
    bytecode, the same behaviour."""
    tree = ast.parse(src)
    by_line: dict[int, int] = defaultdict(int)
    for node in ast.walk(tree):
        if isinstance(node, ast.stmt):
            by_line[node.lineno] += 1
    cands = []
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for st in fn.body:
            if isinstance(st, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Expr)) and st.lineno == st.end_lineno \
                    and by_line[st.lineno] == 1 and st.lineno in covered_lines \
                    and not (isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant)):
                cands.append(st)
    if not cands:
        return None
    st = rng.choice(sorted(cands, key=lambda s: s.lineno))
    idents = set(IDENT.findall(src))
    while True:
        name = "_" + "".join(rng.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(6))
        if name not in idents:
            break
    lines = src.splitlines(keepends=True)
    line = lines[st.lineno - 1]
    raw = line.encode("utf-8")
    cut = len(raw[: st.end_col_offset].decode("utf-8"))
    nl = "\n" if line.endswith("\n") else ""
    lines[st.lineno - 1] = line[:cut] + f"; {name} = {rng.randint(2, 999)}" + line[cut:].rstrip("\n") + nl
    out = "".join(lines)
    try:
        compile(out, "neutral", "exec")
    except SyntaxError:
        return None
    if ast.dump(ast.parse(out)) == ast.dump(tree):
        return None
    return out, st.lineno


def load_ledger() -> tuple[dict[str, dict] | None, str]:
    path = ROOT / LEDGER_REL
    if not path.is_file():
        return None, f"{LEDGER_REL} does not exist"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return None, f"{LEDGER_REL} is not JSON: {e}"
    if not isinstance(data, dict) or data.get("schema") != LEDGER_SCHEMA or not isinstance(data.get("entries"), list):
        return None, f'{LEDGER_REL} must be {{"schema": "{LEDGER_SCHEMA}", "entries": [...]}}'
    entries: dict[str, dict] = {}
    for i, e in enumerate(data["entries"]):
        if not isinstance(e, dict) or not all(isinstance(e.get(k), str) for k in
                                              ("id", "module", "function", "before", "after", "verdict", "reason")):
            return None, f"entry {i} lacks one of id, module, function, before, after, verdict, reason (all strings)"
        if e["id"] in entries:
            return None, f"entry id {e['id']} appears twice"
        entries[e["id"]] = e
    return entries, f"{len(entries)} entries"


def judge_entry(m: dict, e: dict, templates: dict[str, int]) -> str:
    """'' when the entry explains this survivor, else why not."""
    if norm_ws(e["module"]) != m["rel"] or norm_ws(e["function"]) != m["function"] \
            or norm_ws(e["before"]) != norm_ws(m["before"]) or norm_ws(e["after"]) != norm_ws(m["after"]):
        return "entry does not describe this mutant (module, function, before or after differ)"
    verdict, reason = e["verdict"].strip().lower(), e["reason"].strip()
    if verdict not in VERDICTS:
        return f"verdict {e['verdict']!r} is not one of {', '.join(VERDICTS)}"
    low = re.sub(r"[`'\"*_]", "", reason.lower()).strip()
    if len(reason) < 40 or len(reason.split()) < 7 or GENERIC.match(low) or PLACEHOLDER.search(reason):
        return "generic reason: say what this mutant changes and why no test can see it"
    toks = specific_tokens(m["before"], m["after"], m["qual"])
    if not any(re.search(rf"(?<![A-Za-z0-9_]){re.escape(t)}(?![A-Za-z0-9_])", reason, re.IGNORECASE) for t in toks):
        return "generic reason: it names nothing from the mutated code (a name, a value or the function)"
    if templates.get(e["id"], 0) > TEMPLATE_LIMIT:
        return (f"generic reason: the same text with only names swapped explains survivors on {templates[e['id']]} "
                "different lines")
    if m["in_function"]:
        if verdict in ("equivalent", "accepted") and not m["ran"]:
            return f"verdict {verdict} but no test runs this line: write a test, or explain why it cannot run here"
        if verdict in ("platform", "unreachable") and m["ran"]:
            return f"verdict {verdict} but this line does run in the tests on this machine"
    if verdict == "platform" and not any(w in reason.lower() for w in PLATFORM_WORDS):
        return "verdict platform but the reason names no platform"
    return ""


def template_counts(entries: dict[str, dict], mutants: dict[str, dict]) -> dict[str, int]:
    keys: dict[str, str] = {}
    for mid, e in entries.items():
        m = mutants.get(mid)
        text = e.get("reason", "").lower()
        if m:
            for t in sorted(specific_tokens(m["before"], m["after"], m["qual"]), key=len, reverse=True):
                text = re.sub(rf"(?<![a-z0-9_]){re.escape(t.lower())}(?![a-z0-9_])", "#", text)
        keys[mid] = re.sub(r"\d+", "#", " ".join(text.split()))
    places: dict[str, set] = defaultdict(set)  # one line may share one reason; many lines may not
    for mid, k in keys.items():
        m = mutants.get(mid)
        places[k].add((m["rel"], m["line"]) if m else mid)
    return {mid: len(places[k]) for mid, k in keys.items()}


# ---------------------------------------------------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------------------------------------------------


def parse_changed(argv: list[str]) -> tuple[str | None, str]:
    """The --changed BASE..HEAD range (or F09_CHANGED), '' error when none; anything else on the command line is an
    error."""
    spec = os.environ.get("F09_CHANGED", "").strip() or None
    args = list(argv)
    if args[:1] == ["--changed"] and len(args) == 2:
        spec = args[1].strip()
    elif len(args) == 1 and args[0].startswith("--changed="):
        spec = args[0].split("=", 1)[1].strip()
    elif args:
        return None, "usage: f09.py [--changed BASE..HEAD]  (or F09_CHANGED=BASE..HEAD)"
    return spec, ""


def main() -> int:
    spec, err = parse_changed(sys.argv[1:])
    if err:
        print(err, file=sys.stderr)
        return 2
    if os.environ.get("F09_ONLY", "").strip() and spec:
        print("F09_ONLY and --changed cannot be combined", file=sys.stderr)
        return 2
    if spec:
        print(f"F09 verifier mode, --changed {spec}: mutation testing of the product lines this range changed, with "
              "the repo's and the examiner's tests (rule 3 for one entry; never a pass of F09 itself)", flush=True)
    else:
        print("F09 Proof the tests are strong: mutation testing with the repo's and the examiner's tests "
              "(slow: up to about 60 minutes)", flush=True)
    for d in [ROOT, *ROOT.parents]:
        if (d / ".env").exists():
            report("setup", False, f"a .env exists at {d}; run this check on a fresh clone")
            return finish(spec)
    missing = [m for m in ("pytest", "hypothesis") if subprocess.run(
        [sys.executable, "-c", f"import {m}"], capture_output=True, check=False).returncode != 0]
    try:
        commit = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True,
                                timeout=30, check=False).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        commit = "?"
    if not report("setup", not missing, f"python {sys.version.split()[0]} at {sys.executable}; commit {commit[:12]}"
                  if not missing else f"{sys.executable} lacks {missing}"):
        return finish(spec)
    only = [s.strip() for s in os.environ.get("F09_ONLY", "").split(",") if s.strip()]

    # ---- held-out examiner tests ---------------------------------------------------------------------------------
    if not HELDOUT.is_dir():
        report("heldout-pinned", False, f"held-out folder {HELDOUT} is missing")
        return finish(spec)
    tree, hfiles = heldout_tree()
    try:
        recorded = json.loads((ROOT / "build/HELDOUT_COMMITMENTS.json").read_text())["commitments"]["F09"]["tree_sha256"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        recorded = f"missing ({e!r})"
    if not report("heldout-pinned", tree == HELDOUT_TREE_SHA256 == recorded,
                  f"{len(hfiles)} files, tree sha256 {tree[:12]} matches the commitment" if tree == HELDOUT_TREE_SHA256
                  == recorded else f"tree {tree[:12]}, check {HELDOUT_TREE_SHA256[:12]}, commitment {str(recorded)[:12]}"):
        return finish(spec)

    # ---- modules under test --------------------------------------------------------------------------------------
    modules: list[str] = []
    owner: dict[str, dict] = {}
    changed: dict[str, set[int]] | None = None
    receipt_mods: list[str] = []
    if spec:
        changed, why = changed_product_lines(spec)
        if not report("changed: product lines in the range", bool(changed), why):
            if changed is not None:
                detail("no tanishi/**/*.py line (tests and build/ excluded) is added or changed in this range: there "
                       "is no product code for rule 3 to judge; check the range (BASE..HEAD of the entry's merge)")
            return finish(spec)
        by_rel = {}
        for t in TARGETS:
            p = ROOT / t["rel"]
            for f in (sorted(p.glob("*.py")) if t["rel"].endswith("/") else [p]):
                by_rel[f.relative_to(ROOT).as_posix()] = t
        for rel in sorted(changed):
            try:
                ast.parse((ROOT / rel).read_text(encoding="utf-8"))
            except (SyntaxError, UnicodeDecodeError, ValueError) as e:
                report(f"changed: {rel}", False, f"does not parse: {clip(e)}")
                continue
            t = by_rel.get(rel)
            # An F09 module keeps the full run's test-naming keys (the same tests judge it in both modes); the
            # registry is judged on every changed line here, not only its Warden gate.
            keys = sorted(t["mention"] if t else module_keys(rel))
            owner[rel] = {"rel": rel, "group": t["group"] if t else "changed", "mention": keys}
            modules.append(rel)
            detail(f"{rel}: {len(changed[rel])} changed lines; its tests are those that name {', '.join(keys)}")
    else:
        for t in TARGETS:
            p = ROOT / t["rel"]
            rels = [f.relative_to(ROOT).as_posix() for f in sorted(p.glob("*.py"))] if t["rel"].endswith("/") else (
                [t["rel"]] if p.is_file() else [])
            if not rels:
                report(f"target {t['rel']}", False, t.get("missing", "missing"))
                continue
            for r in rels:
                owner[r] = t
            modules += rels
        if only:
            modules = [m for m in modules if any(o in m for o in only)]
        receipt_mods = [f.relative_to(ROOT).as_posix() for f in sorted((ROOT / "tanishi/publisher").rglob("*.py"))] \
            if (ROOT / "tanishi/publisher").is_dir() else (["tanishi/publisher.py"] if (ROOT / "tanishi/publisher.py")
                                                           .is_file() else [])
    if not modules:
        return finish(spec)

    tool_py, tool_info = tool_venv()
    if not report("tool", tool_py is not None, tool_info):
        return finish(spec)
    lab = Lab()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))  # so the temp copies are removed when stopped
    try:
        return run_all(lab, tool_py, modules, owner, receipt_mods, only, commit, changed, spec)
    finally:
        shutil.rmtree(lab.short, ignore_errors=True)


def run_all(lab: Lab, tool_py: Path, modules: list[str], owner: dict, receipt_mods: list[str], only: list[str],
            commit: str, changed: dict[str, set[int]] | None = None, spec: str | None = None) -> int:
    if not tool_selftest(tool_py, lab):
        return finish(spec)
    shutil.copytree(HELDOUT, lab.exam_src, ignore=shutil.ignore_patterns("__pycache__", ".hypothesis"))
    err = lab.make_runvenv()
    if not report("harness: run venv", not err, err or f"tests run with {lab.runpy}, project packages visible, "
                  "editable tanishi hidden"):
        return finish(spec)
    lab.all_rels = sorted(set(modules) | set(receipt_mods))
    workers_n = int(os.environ.get("F09_WORKERS") or min(6, max(2, (os.cpu_count() or 4) // 2)))
    workers = [Worker(lab, i) for i in range(workers_n)]
    w0 = workers[0]

    probe = subprocess.run([str(lab.runpy), "-c", "import tanishi, pytest, hypothesis; print(tanishi.__file__)"],
                           cwd=w0.tmp, env=w0.env(), capture_output=True, text=True, timeout=120, check=False)
    iso = subprocess.run([str(lab.runpy), "-I", "-c", "import tanishi; print(tanishi.__file__)"],
                         cwd=w0.tmp, env=w0.env(), capture_output=True, text=True, timeout=120, check=False)
    imported = probe.stdout.strip()
    ok = probe.returncode == 0 and Path(imported).resolve().is_relative_to(w0.repo) and (
        iso.returncode != 0 or Path(iso.stdout.strip()).resolve().is_relative_to(w0.repo))
    if not report("harness: tests import the copy under test", ok,
                  f"tanishi from {imported}; an isolated child cannot import another copy" if ok else
                  f"tanishi from {imported or clip(probe.stderr)}; isolated child: {iso.stdout.strip() or 'none'}"):
        return finish(spec)
    if not import_time_selftest(tool_py, lab):
        return finish(spec)

    # ---- the repo's tests for the modules under test ------------------------------------------------------------
    keys_by_rel = {r: owner[r]["mention"] for r in modules}
    all_keys = sorted({k for r in modules for k in owner[r]["mention"]}
                      | (set() if changed else set(RECEIPT_MENTION) | {k for a in AREAS for k in a["mention"]}))
    cand_files: list[str] = []
    files_by_rel: dict[str, set[str]] = defaultdict(set)
    for f in sorted((ROOT / "tests").rglob("*.py")):
        if not (f.name.startswith("test_") or f.name.endswith("_test.py")):
            continue
        try:
            text = f.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        rel = f.relative_to(ROOT).as_posix()
        if mentions(text, all_keys):
            cand_files.append(rel)
        for r in modules:
            if mentions(text, keys_by_rel[r]):
                files_by_rel[r].add(rel)
    exam_files_by_rel: dict[str, set[str]] = defaultdict(set)
    exam_files = []
    for f in sorted(lab.exam_src.glob("test_*.py")):
        text = f.read_text(encoding="utf-8")
        exam_files.append(f.name)
        for r in modules:
            if mentions(text, keys_by_rel[r]):
                exam_files_by_rel[r].add(f.name)

    # ---- traced baselines ---------------------------------------------------------------------------------------
    btrace = lab.short / "trace-builder"
    etrace = lab.short / "trace-exam"
    btrace.mkdir()
    etrace.mkdir()
    if not cand_files:  # never run pytest without files: it would collect the whole suite
        base_b = Run(0, False, {"exit": 0, "reports": [], "windows": []}, 0.0, "")
        report("baseline: the repo's tests are green", True,
               "no test file under tests/ names a module under test: every mutant survives with no test run")
        failed = []
    else:
        base_b = w0.pytest("builder", None, 3600, False, trace=btrace, files=cand_files)
        failed = base_b.failed()
    excluded_b: set[str] = set()
    if not cand_files:
        pass
    elif failed:
        retry = w0.pytest("builder", failed, 900, False)
        excluded_b = set(failed)
        still = retry.failed() if retry.data else failed
        flaky = sorted(set(failed) - set(still))
        report("baseline: the repo's tests are green", not still,
               f"{len(still)} fail on the unmutated code: {', '.join(still[:5])}" if still else
               f"{len(flaky)} flaky test(s) excluded from mutant runs: {', '.join(flaky[:5])}")
    else:
        ok = base_b.verdict == "survived" and bool(base_b.ran())
        report("baseline: the repo's tests are green", ok,
               f"{len(base_b.ran())} tests in {len(cand_files)} files pass unmutated ({base_b.wall:.0f}s, traced)"
               if ok else f"baseline did not run cleanly (exit {base_b.exit}): {clip(base_b.err[-600:], 300)}")
        if not ok:
            return finish(spec)
    base_e = w0.pytest("exam", None, 1800, False, trace=etrace, files=exam_files)
    excluded_e = set(base_e.failed())
    if not base_b.data or not base_e.data:
        report("baseline: the examiner's tests are green", False,
               f"the held-out run did not finish (exit {base_e.exit}): {clip(base_e.err[-300:], 200)}")
        return finish(spec)
    cov_b = Coverage(btrace, base_b)
    cov_e = Coverage(etrace, base_e)
    ok = not excluded_e and base_e.verdict == "survived" and bool(base_e.ran())
    if changed is not None and excluded_e and base_e.ran():
        # Verifier mode judges one entry's lines: a held-out test that fails on code the entry did not change is
        # another entry's business (the full run reports it). One that runs a changed line still fails here.
        on_range = sorted({t for rel, lines in changed.items() for ln in lines
                           for t in cov_e.lines.get((rel, ln), ()) if t in excluded_e})
        ok = not on_range
        report("baseline: the examiner's tests are green", ok,
               f"{len(base_e.ran()) - len(excluded_e)} held-out tests pass unmutated; {len(excluded_e)} fail on "
               "code this range did not change (left out; the full run reports them)" if ok else
               f"{len(on_range)} held-out test(s) that run a changed line fail on the unmutated code")
    else:
        report("baseline: the examiner's tests are green", ok,
               f"{len(base_e.ran())} held-out tests pass unmutated ({base_e.wall:.0f}s, traced)" if ok else
               f"{len(excluded_e)} held-out test(s) fail on the unmutated code (left out below); "
               f"exit {base_e.exit} {clip(base_e.err[-300:], 200) if not excluded_e else ''}")
    collected_b = {n for n in base_b.durations()} - excluded_b
    collected_e = {n for n in base_e.durations()} - excluded_e
    overhead = max(5.0, min(60.0, base_b.wall - sum(base_b.durations().values())))

    # ---- property tests ----------------------------------------------------------------------------------------
    jobs: list[dict] = []
    area_props: dict[str, list[str]] = {}
    for area in ([] if changed is not None else AREAS):  # verifier mode: the F09 areas are F09's, not the entry's
        if area["name"] == "receipt hashing" and not receipt_mods:
            report(f"property tests: {area['name']}", False, "no receipt-hashing code yet (tanishi/publisher, F06): "
                   "F09 needs its property tests")
            continue
        found = find_property_tests(area)
        ids = [n for n in expand([f["nodeid"] for f in found], collected_b)]
        area_props[area["name"]] = ids
        report(f"property tests: {area['name']}", bool(ids),
               f"{len(found)} Hypothesis test(s) use the area's code and pass unmutated" if ids else
               "no Hypothesis @given test under tests/ that names the module and uses its code (and passes)")

    # ---- mutants ------------------------------------------------------------------------------------------------
    raw, gen_info = generate(tool_py, lab, modules)
    pristine_src = {r: (lab.pristine / r).read_text(encoding="utf-8") for r in modules}
    scopes = {r: scopes_of(s) for r, s in pristine_src.items()}
    mutants: dict[str, dict] = {}
    all_ids: set[str] = set()  # every mutant of these modules, also those outside the range (verifier mode)
    seen_code: set[str] = set()
    invalid = 0
    dup: dict[str, int] = defaultdict(int)
    for row in raw:
        rel = row["rel"]
        src = pristine_src[rel]
        code = row["code"]
        h = sha256((rel + "\0" + code).encode())
        if h in seen_code:
            continue
        seen_code.add(h)
        try:
            compile(code, rel, "exec")
        except (SyntaxError, ValueError):
            invalid += 1
            continue
        before, after, _first = changed_lines(src.splitlines(), code.splitlines())
        line = int(row["start"][0])
        last = max(line, int(row["end"][0]))
        qual = scope_at(scopes[rel], line)
        if changed is None and owner[rel].get("scope") == "gate" and not (
                qual in ("ToolRegistry.execute", "ToolRegistry._refuse") or (qual and "guard" in qual.lower())
                or (qual is None and "GUARD" in before)):
            continue
        key = "\0".join([rel, qual or "<module>", row["op"], before, after])
        dup[key] += 1
        mid = sha256(f"{key}\0{dup[key]}".encode())[:12]
        all_ids.add(mid)
        if changed is not None and not changed[rel] & set(range(line, last + 1)):
            continue  # verifier mode: a line this range did not change
        mutants[mid] = {"id": mid, "rel": rel, "qual": qual, "function": qual or "<module>", "op": row["op"],
                        "line": line, "span": range(line, last + 1), "before": before, "after": after, "code": code,
                        "in_function": qual is not None, "kind": "mutant"}
    per_mod = defaultdict(int)
    for m in mutants.values():
        per_mod[m["rel"]] += 1
    if changed is not None:
        report("mutants", True, f"{len(mutants)} mutants on the changed lines (of {len(all_ids)} in these "
               f"{len(modules)} modules) from {gen_info} ({invalid} that do not compile dropped); operators: "
               f"{len(OPERATORS)}" + ("" if mutants else "; no operator applies to the changed lines"))
    else:
        report("mutants", bool(mutants), f"{len(mutants)} mutants from {gen_info} over {len(modules)} modules "
               f"({invalid} that do not compile dropped); operators: {len(OPERATORS)}")

    sel_b = Selector(cov_b, collected_b, files_by_rel, pristine_src)
    sel_e = Selector(cov_e, collected_e, exam_files_by_rel, pristine_src)
    fb_b = sel_b.fb
    import_time_n = [0, 0, 0]  # import-time mutants, tests they run beyond the budget (repo, held-out)
    for m in mutants.values():
        _t, _o, ran_b = cov_b.tests_for(m["rel"], m["span"])
        _t, _o, ran_e = cov_e.tests_for(m["rel"], m["span"])
        m["ran"] = ran_b or ran_e
        m["sel_b"], m["import_time"] = sel_b.pick(m["rel"], m["span"])
        m["sel_e"], _it = sel_e.pick(m["rel"], m["span"])
        if m["import_time"]:
            import_time_n[0] += 1
            import_time_n[1] += len(m["sel_b"]) - len(sel_b.budgeted(m["rel"], m["span"]))
            import_time_n[2] += len(m["sel_e"]) - len(sel_e.budgeted(m["rel"], m["span"]))
        jobs.append(m)
    if import_time_n[0]:
        detail(f"{import_time_n[0]} mutants are on import-time lines (module level, or run only while importing): "
               f"each runs every test of its module, not only {BUDGET_S:.0f} s of them ({import_time_n[1]} repo and "
               f"{import_time_n[2]} held-out test runs added in all, only reached by a mutant the first tests miss)")

    # ---- controls ------------------------------------------------------------------------------------------------
    rng = random.Random(int(sha256(commit.encode())[:8], 16))
    for rel in modules:
        covered = {ln for (r, ln), ts in cov_b.lines.items() if r == rel and any(ts)}
        if changed is not None:  # verifier mode: one rewrite per module, on a changed line when one is covered
            covered = (covered & changed[rel]) or covered
        for k in range(1 if changed is not None else 2):
            nv = neutral_variant(pristine_src[rel], rng, covered)
            if nv is None:
                continue
            code, ln = nv
            covered.discard(ln)  # the next rewrite of this module goes on another line
            sel, _it = sel_b.pick(rel, range(ln, ln + 1))  # the same rule as a mutant on that line
            esel, _it = sel_e.pick(rel, range(ln, ln + 1))
            jobs.append({"id": f"neutral-{len(jobs)}", "kind": "neutral", "rel": rel, "line": ln, "code": code,
                         "sel_b": sel, "sel_e": esel})
    canaries: list[dict] = []
    for name, (rel, text) in ({} if changed is not None else CANARY_APPEND).items():
        if rel in pristine_src:
            canaries.append({"name": name, "files": {rel: pristine_src[rel].rstrip("\n") + "\n" + text}})
        elif (lab.pristine / rel).is_file() and not only:
            canaries.append({"name": name, "files": {rel: (lab.pristine / rel).read_text().rstrip("\n") + "\n" + text}})
    for name, (rel, pats) in ({} if changed is not None else CANARY_PATCH).items():
        if rel not in pristine_src:
            continue
        src = pristine_src[rel]
        new = src
        for pat, rep in pats:
            new = re.sub(pat, rep, src, count=1)
            if new != src:
                break
        if new == src:
            report(f"control canary {name}", False, f"could not be placed: {rel} no longer has the code it patches")
            continue
        canaries.append({"name": name, "files": {rel: new}})
    if receipt_mods:
        files = {}
        for rel in receipt_mods:
            src = (lab.pristine / rel).read_text(encoding="utf-8")
            if "hashlib" in src:
                files[rel] = src.rstrip("\n") + "\n" + RECEIPT_CANARY
        if files:
            canaries.append({"name": "receipt-hash-changed", "files": files})
        else:
            report("control canary receipt-hash-changed", False, "no receipt-hashing module uses hashlib")
    for c in canaries:
        rels = list(c["files"])
        sel: set[str] = set()
        for rel in rels:
            if rel in fb_b:
                sel |= fb_b[rel]
            else:
                sel |= {n for n in collected_b if mentions_file(n, RECEIPT_MENTION)}
        c_area = [a["name"] for a in AREAS if c["name"] in a["canaries"]]
        if not c_area or c_area[0] != "receipt hashing":
            jobs.append({"id": f"canary-{c['name']}", "kind": "canary", "name": c["name"], "files": c["files"],
                         "sel_b": budget(order(sel, cov_b.durations), cov_b.durations), "sel_e": []})
        for a in c_area:
            props = area_props.get(a, [])
            if props:
                jobs.append({"id": f"prop-{c['name']}", "kind": "prop", "name": c["name"], "area": a,
                             "files": c["files"], "sel_b": budget(order(props, cov_b.durations), cov_b.durations),
                             "sel_e": []})
            elif a in area_props:
                report(f"property tests catch {c['name']}", False, f"no property tests for {a} to run")

    # ---- run everything ---------------------------------------------------------------------------------------
    rng.shuffle(jobs)
    deadline = START + 60 * float(os.environ.get("F09_DEADLINE_MIN") or 55)
    free: queue.Queue = queue.Queue()
    for w in workers:
        free.put(w)
    durb, dure = cov_b.durations, cov_e.durations
    lock = threading.Lock()
    done = [0]
    t0 = time.monotonic()

    def timeout_for(sel: list[str], dur: dict[str, float]) -> float:
        return 30 + overhead + 4 * sum(dur.get(t, 1.0) for t in sel)

    def run_job(job: dict) -> None:
        if time.monotonic() > deadline:
            job["b"] = "not-run"
            return
        w = free.get()
        try:
            files = job.get("files") or {job["rel"]: job["code"]}
            originals = {rel: (lab.pristine / rel).read_text(encoding="utf-8") for rel in files}
            for rel, code in files.items():
                w.write(rel, code)
            try:
                if job["sel_b"]:
                    r = w.pytest("builder", job["sel_b"], timeout_for(job["sel_b"], durb), True)
                    job["b"] = r.verdict
                    job["b_wall"] = round(r.wall, 1)
                    job["b_by"] = (r.failed() or [""])[0]
                    job["b_err"] = r.err[-400:] if r.verdict == "error" else ""
                else:
                    job["b"] = "survived"
                    job["b_by"] = ""
                if job["b"] == "survived" and job.get("sel_e"):
                    r = w.pytest("exam", job["sel_e"], timeout_for(job["sel_e"], dure), True)
                    job["e"] = r.verdict
                    if r.verdict in ("killed", "timeout"):  # a kill by the examiner's tests must happen twice
                        again = w.pytest("exam", job["sel_e"], timeout_for(job["sel_e"], dure), True)
                        if again.verdict not in ("killed", "timeout"):
                            job["e"] = "survived"
                elif job["b"] == "survived":
                    job["e"] = "survived"
            finally:
                for rel, code in originals.items():
                    w.write(rel, code)
        finally:
            free.put(w)
            with lock:
                done[0] += 1
                if done[0] % 50 == 0:
                    print(f"    ... {done[0]}/{len(jobs)} runs done ({time.monotonic() - t0:.0f}s)", flush=True)

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(workers)) as pool:
        list(pool.map(run_job, jobs))

    # ---- controls: verdicts ------------------------------------------------------------------------------------
    for job in jobs:
        if job["kind"] == "neutral":
            ok = job.get("b") == "survived" and job.get("e") in ("survived", None)
            why = ("not run before the deadline" if job.get("b") == "not-run" else
                   "the repo's tests fail on a rewrite that changes no behaviour (they check the text, not what the "
                   f"code does): {job.get('b_by') or job.get('b')}" if job.get("b") != "survived" else
                   "the examiner's tests fail on it (harness fault)" if job.get("e") not in ("survived", None) else
                   "all tests that run the line still pass")
            report(f"control neutral rewrite {job['rel']}:{job['line']}", ok, why)
    for job in jobs:
        if job["kind"] == "canary":
            ok = job.get("b") in ("killed", "timeout")
            report(f"control canary {job['name']}", ok, f"the repo's tests catch it ({job.get('b_by') or job['b']})"
                   if ok else f"the repo's tests do not catch this bug ({job.get('b')})")
    for job in jobs:
        if job["kind"] == "prop":
            ok = job.get("b") in ("killed", "timeout")
            report(f"property tests catch {job['name']}", ok, f"the {job['area']} property tests alone catch it"
                   if ok else f"the {job['area']} property tests alone do not catch this bug ({job.get('b')})")

    # ---- mutants: verdicts ------------------------------------------------------------------------------------
    entries, ledger_why = load_ledger()
    survivors = {mid: m for mid, m in mutants.items() if m.get("b") == "survived" and m.get("e") == "survived"}
    if changed is not None and entries is None and not survivors and not (ROOT / LEDGER_REL).exists():
        report("ledger", True, f"{LEDGER_REL} does not exist, and no mutant on the changed lines survives")
    else:
        report("ledger", entries is not None, f"{LEDGER_REL}: {ledger_why}")
    entries = entries or {}
    templates = template_counts({k: v for k, v in entries.items() if k in survivors}, survivors)
    not_run = [m for m in mutants.values() if m.get("b") in (None, "not-run")]
    full_report = []
    for rel in modules:
        ms = [m for m in mutants.values() if m["rel"] == rel]
        killed = [m for m in ms if m.get("b") in ("killed", "timeout")]
        timeouts = [m for m in ms if m.get("b") == "timeout"]
        errors = [m for m in ms if m.get("b") == "error" or m.get("e") == "error"]
        exam_kills = [m for m in ms if m.get("b") == "survived" and m.get("e") in ("killed", "timeout")]
        bad: list[tuple[dict, str]] = []
        explained = 0
        for m in ms:
            if m["id"] not in survivors:
                continue
            e = entries.get(m["id"])
            why = "no ledger entry" if e is None else judge_entry(m, e, templates)
            if why:
                bad.append((m, why))
            else:
                explained += 1
        for m in ms:
            m["status"] = ("killed" if m in killed else "examiner-kills" if m in exam_kills else "error"
                           if m in errors else "survived" if m["id"] in survivors else m.get("b") or "not-run")
        ok = not bad and not exam_kills and not errors and not any(m in not_run for m in ms)
        report(f"mutation {rel}", ok,
               f"{len(ms)} mutants: {len(killed)} killed ({len(timeouts)} by timeout), {explained} survivors "
               f"explained in the ledger" + ("" if ok else
                                             f"; {len(bad)} survivors unexplained or badly explained, "
                                             f"{len(exam_kills)} survive the repo's tests but the examiner's "
                                             f"tests kill them, {len(errors)} could not be judged, "
                                             f"{sum(m in not_run for m in ms)} not run"))
        for m in timeouts[:10]:
            detail(f"timeout {m['id']} {rel}:{m['line']} {m['function']}: `{clip(m['before'], 60)}` -> "
                   f"`{clip(m['after'], 60)}` (counted as killed)")
        shown = 0
        for m in exam_kills:
            if shown < 40:
                detail(f"examiner kills {m['id']} {rel}:{m['line']} {m['function']} {m['op'].split('/')[-1]}: "
                       f"`{clip(m['before'], 70)}` -> `{clip(m['after'], 70)}`")
            shown += 1
        for m, why in bad:
            if shown < 40:
                detail(f"{m['id']} {rel}:{m['line']} {m['function']} {m['op'].split('/')[-1]}: "
                       f"`{clip(m['before'], 70)}` -> `{clip(m['after'], 70)}` [{why}]")
            shown += 1
        for m in errors[:5]:
            detail(f"could not judge {m['id']} {rel}:{m['line']}: {clip(m.get('b_err', ''), 200)}")
        if shown > 40:
            detail(f"... and {shown - 40} more in the report file")
        for m in ms:
            problems = {x["id"]: w for x, w in bad}
            row = {k: m.get(k) for k in ("id", "rel", "function", "line", "op", "before", "after", "status",
                                         "b_wall", "import_time")} | {"tests_run": len(m["sel_b"])}
            full_report.append(row | {"ran_in_tests": m["ran"], "ledger_problem": problems.get(m["id"], "")})
    stale = []
    gone = []
    for mid, e in entries.items():
        if only and not any(o in e.get("module", "") for o in only):
            continue
        if changed is not None and mid not in mutants:  # verifier mode: only entries on the range's lines count
            if e.get("module") in changed and mid not in all_ids:
                gone.append(mid)
            continue
        if mid not in mutants:
            stale.append((mid, "no such mutant now"))
        elif mid not in survivors and mutants[mid].get("b") not in (None, "not-run"):
            stale.append((mid, f"it no longer survives ({mutants[mid].get('status')})"))
    report("ledger: no stale entries", not stale, "every entry is a current survivor" if not stale else
           f"{len(stale)} entries explain mutants that do not survive or do not exist; remove them")
    for mid, why in stale[:20]:
        detail(f"{mid}: {why}")
    if gone:
        detail(f"note: {len(gone)} entries for these modules name no current mutant ({', '.join(gone[:8])}); the "
               "full F09 run fails on them, this range is not judged by them")
    report("complete within the deadline", not not_run and not any(j.get("b") == "not-run" for j in jobs),
           f"{len(jobs)} runs (mutants and controls) on {len(workers)} workers in {time.monotonic() - t0:.0f}s"
           if not not_run else f"{len(not_run)} mutants did not run before the deadline")
    net = []
    if lab.netlog.is_file():
        net = [ln for ln in lab.netlog.read_text().splitlines() if ln.strip()]
    report("hermetic: no attempt to reach an outside host", not net, "none" if not net else
           f"{len(net)} refused attempt(s): {clip(net[0])}")
    if changed is None:
        report("scope: every module, no limit", not only, "all modules under test were mutated" if not only else
               f"F09_ONLY={','.join(only)} limits the run to {len(modules)} module(s): a development run, not a pass")
    out = Path(os.environ.get("F09_REPORT") or Path(tempfile.gettempdir()) / "tanishi-f09-report.json")
    try:
        out.write_text(json.dumps({"commit": commit, "tool": gen_info, "changed": spec,
                                   "changed_lines": {r: sorted(v) for r, v in (changed or {}).items()},
                                   "mutants": full_report}, indent=1), encoding="utf-8")
        print(f"    report with every mutant: {out}", flush=True)
    except OSError:
        pass
    return finish(spec)


def mentions_file(nodeid: str, keys: list[str]) -> bool:
    try:
        return mentions((ROOT / nodeid.split("::")[0]).read_text(encoding="utf-8"), keys)
    except (OSError, UnicodeDecodeError):
        return False


def finish(spec: str | None = None) -> int:
    failed = [n for n, ok, _ in RESULTS if not ok]
    if spec:
        verdict = "PASS" if RESULTS and not failed else "FAIL"
        print(f"F09 --changed {spec}: rule 3 {verdict}, {len(RESULTS) - len(failed)} passed, {len(failed)} failed "
              f"({time.monotonic() - START:.0f}s). This judges only that range's changed code; it is never a pass "
              "of the F09 entry, which needs the full run (no --changed, no F09_CHANGED).", flush=True)
    else:
        print(f"F09: {len(RESULTS) - len(failed)} passed, {len(failed)} failed "
              f"({time.monotonic() - START:.0f}s)", flush=True)
    return 1 if failed or not RESULTS else 0


if __name__ == "__main__":
    sys.exit(main())
