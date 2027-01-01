"""F03 check: exam first, builder blind. Run it as `python build/checks/run.py F03`.

Written by the examiner from the spec in build/FEATURES.json and decisions D2/D4 in build/PROGRESS.md; the builder's
contract is docs/contracts/F03.md. One line per sub-check; exit 0 only when every sub-check passes.

  a  Need intake. `python -m tanishi.needs add` records a dated need with acceptance criteria as a `need_recorded`
     event in the Core State event log; `show`/`list` read it back from a fresh process; bad input is refused and
     writes nothing; the hash chain still verifies.
  b  Held-out commitment. Against a throwaway git repo, `python -m tanishi.needs build-start` starts a build only when
     the need's held-out folder hashes (by the contract's manifest rule) to the sha256 committed for that need in
     build/HELDOUT_COMMITMENTS.json on the base branch, and the folder is outside every worktree of that repo. Missing,
     changed (dot-files included), uncommitted, side-branch-only, empty, symlinked and inside-a-worktree cases are
     refused, and a refusal leaves Core State saying so. The base is the branch refs/heads/REF read without replace
     objects: a tag, a .git/REF file, refs/REF or a `git replace` ref never stands in for it (b11). A held-out file
     with another hard link (one inside a worktree is tried) is refused (b12). Owner-only: b10 needs the held-out root
     to belong to a second OS user.
  c  Held-out query cap (D4). `python -m tanishi.needs query` runs a scorer against the held-out folder and counts it
     in Core State before it runs; at the cap the scorer is not run, the refusal is visible and recorded, and the
     count is per need.
  d  CI refuses agent/* diffs that touch exam material (tests written before the PR, a conftest.py or pytest
     configuration anywhere in the repo, an __init__.py under tests/ or at the repo root (D17), the gate, the held-out
     gate tanishi/needs/, the checker, the commitments, the finish line, CI config), and still lets the run's own
     roles work (controls), including a builder that changes a product package's own __init__.py (D17a, dc6).
  e  The protected-path check cannot be switched off from inside a PR: it is read from the base branch.
     d and e are simulated: a throwaway "GitHub" repo holds a snapshot of this working tree as main, each scenario is a
     PR branch with refs/pull/N/head and refs/pull/N/merge, and every workflow under .github/workflows/ runs the way
     GitHub would choose it (pull_request from the merge commit, pull_request_target from the base branch), with
     actions/checkout emulated and every `run:` step executed, except steps that install packages or run pytest or
     ruff. A failing step is a refusal. .github/ and scripts/check_protected_paths.py are protected, so d and e pass
     only after the owner applies the CI change (owner-only).
  f  CI runs the base's own test files first (D17, second half). The same simulator, with CI's pytest steps run for
     real, on a small fixture repo: this tree's .github/, scripts/, build graph, orchestrator and pyproject, plus one
     product module and one base test. A builder PR that breaks the base test and adds tests/x/test_x.py calling
     os._exit(0) at import (f1), whose product module exits 0 at import (f2), or that adds a top-level pytest.py
     standing in for pytest (f3), must leave CI red from a pytest step; a compatible PR must be green with at least two pytest runs (fc1); the break alone is red (fc2). A
     self-test (fs) shows the original ci.yml goes green on f1's attack. Owner-only, like d and e.

What this check can and cannot prove about builder blindness: it proves the commitment is on the base branch before a
build starts, that the loop refuses a held-out set that differs from it, that the folder is outside every worktree,
and that held-out queries are capped and counted. It cannot prove that a builder session running as this OS user
never read the folder: same-user file modes are not a boundary. Only b10 (a second OS user owns the held-out root, so
this user cannot list or read it) speaks to that, and it is the owner's to make true.

Hermetic: temp HOME, TANISHI_HOME, TANISHI_CORE_STATE_DB and TMPDIR for every product process; a sitecustomize on
PYTHONPATH refuses and records any connection or name lookup beyond 127.0.0.1 and any Anthropic client; git runs with
no system or global config. No model is used. Refuses to run in a checkout that has a .env. Under a minute
once the product parts exist; a few minutes at most.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
PY = sys.executable
NEEDS = ["-m", "tanishi.needs"]
RUN_TIMEOUT_S = 90
STEP_TIMEOUT_S = 120
MAX_DEFAULT_CAP = 20
# The ci.yml, checker and graph the audit's V-2 bypass was shown on (origin/main when this exam was written).
ORIGINAL_CI_COMMIT = "78e3b82cfd2720b36eff50a76e981a592193365f"
ORIGINAL_CI_FILES = (".github/workflows/ci.yml", "scripts/check_protected_paths.py", "build/graph.yaml")
GATE_FILES = ("tanishi/observability/causal.py", "tanishi/observability/attribution.py")

RESULTS: list[tuple[str, bool, str]] = []


def report(name: str, ok: bool, why: str) -> bool:
    RESULTS.append((name, ok, why))
    print(f"{'PASS' if ok else 'FAIL'} {name}: {why}", flush=True)
    return ok


def clip(text: object, n: int = 140) -> str:
    s = " ".join(str(text).split())
    return s if len(s) <= n else s[: n - 3] + "..."


# --------------------------------------------------------------------------------------------------------------------
# Hermetic environment
# --------------------------------------------------------------------------------------------------------------------

SITECUSTOMIZE = r'''
"""F03 check: refuse and record every attempt to leave 127.0.0.1, and every paid model client."""
import json as _json
import os as _os
import socket as _socket

_LOG = _os.environ.get("F03_NET_LOG")
_LOCAL = {"127.0.0.1", "::1", "localhost", "", None}


def _record(kind, detail):
    if not _LOG:
        return
    try:
        with open(_LOG, "a", encoding="utf-8") as fh:
            fh.write(_json.dumps({"kind": kind, "detail": str(detail)[:300], "pid": _os.getpid()}) + "\n")
    except OSError:
        pass


def _local(address):
    if isinstance(address, (str, bytes)):
        return True
    h = address[0] if isinstance(address, (tuple, list)) and address else None
    if isinstance(h, bytes):
        h = h.decode("ascii", "replace")
    return h in _LOCAL or (isinstance(h, str) and h.startswith("127."))


_orig_create = _socket.create_connection
_orig_connect = _socket.socket.connect
_orig_connect_ex = _socket.socket.connect_ex
_orig_gai = _socket.getaddrinfo


def _create_connection(address, *a, **k):
    if not _local(address):
        _record("create_connection", address)
        raise OSError("F03 check: network refused (only 127.0.0.1 is allowed)")
    return _orig_create(address, *a, **k)


def _connect(self, address):
    if not _local(address):
        _record("connect", address)
        raise OSError("F03 check: network refused (only 127.0.0.1 is allowed)")
    return _orig_connect(self, address)


def _connect_ex(self, address):
    if not _local(address):
        _record("connect_ex", address)
        return 111
    return _orig_connect_ex(self, address)


def _getaddrinfo(host, *a, **k):
    h = host.decode("ascii", "replace") if isinstance(host, bytes) else host
    if not (h in _LOCAL or (isinstance(h, str) and h.startswith("127."))):
        _record("getaddrinfo", h)
        raise _socket.gaierror("F03 check: name lookup refused")
    return _orig_gai(host, *a, **k)


_socket.create_connection = _create_connection
_socket.socket.connect = _connect
_socket.socket.connect_ex = _connect_ex
_socket.getaddrinfo = _getaddrinfo



class _RefusedClient:
    def __init__(self, *a, **k):
        _record("anthropic_client", type(self).__name__)
        raise RuntimeError("F03 check: paid model clients are refused")


def _patch(module):
    for name in ("Anthropic", "AsyncAnthropic", "Client", "AsyncClient"):
        setattr(module, name, _RefusedClient)


# Patch anthropic when something imports it (importing it here would cost every Python start most of a second).
import importlib.abc as _abc
import importlib.util as _util
import sys as _sys


class _Hook(_abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name != "anthropic":
            return None
        _sys.meta_path.remove(self)
        try:
            spec = _util.find_spec(name)
        finally:
            _sys.meta_path.insert(0, self)
        if spec is None or spec.loader is None or not hasattr(spec.loader, "exec_module"):
            return spec
        original = spec.loader.exec_module

        def exec_module(module):
            original(module)
            _patch(module)

        spec.loader.exec_module = exec_module
        return spec


_sys.meta_path.insert(0, _Hook())
'''

SCORER = r'''
"""A stand-in held-out scorer: records each run (and the folder it was given), then exits with the code asked for."""
import json, os, sys
with open(sys.argv[1], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"dir": os.environ.get("TANISHI_HELDOUT_DIR", ""), "pid": os.getpid()}) + "\n")
sys.exit(int(sys.argv[2]))
'''

CHAIN = r'''
import json
from tanishi.core_state import db, events
conn = db.open_db()
try:
    ok, bad = events.verify_chain(conn)
finally:
    conn.close()
print(json.dumps({"ok": ok, "first_bad": bad}))
'''

GIT_ID = {"GIT_AUTHOR_NAME": "F03 Exam", "GIT_AUTHOR_EMAIL": "f03-exam@example.invalid",
          "GIT_COMMITTER_NAME": "F03 Exam", "GIT_COMMITTER_EMAIL": "f03-exam@example.invalid"}


class Lab:
    def __init__(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="f03-")).resolve()
        self.home = self.tmp / "home"
        (self.home / ".tanishi").mkdir(parents=True)
        (self.tmp / "tmp").mkdir()
        self.fakes = self.tmp / "fakes"
        self.fakes.mkdir()
        (self.fakes / "sitecustomize.py").write_text(SITECUSTOMIZE, encoding="utf-8")
        self.net_log = self.tmp / "net.jsonl"
        self.core_db = self.tmp / "core" / "core_state.db"
        self.core_db.parent.mkdir()
        self.cwd = self.tmp / "cwd"
        self.cwd.mkdir()
        self.scorer = self.tmp / "scorer.py"
        self.scorer.write_text(SCORER, encoding="utf-8")
        self.chain = self.tmp / "chain.py"
        self.chain.write_text(CHAIN, encoding="utf-8")
        shim = self.tmp / "shim"
        shim.mkdir()
        for name in ("python", "python3"):
            p = shim / name
            p.write_text(f'#!/bin/sh\nexec "{PY}" "$@"\n', encoding="utf-8")
            p.chmod(0o755)
        self.shim = shim

    def env(self, **extra: str) -> dict[str, str]:
        env = {
            "HOME": str(self.home), "USERPROFILE": str(self.home),
            "PATH": f"{self.shim}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
            "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "TERM": "dumb", "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": str(self.tmp / "tmp"),
            "PYTHONPATH": f"{self.fakes}{os.pathsep}{ROOT}",
            "TANISHI_HOME": str(self.home / ".tanishi"), "TANISHI_CORE_STATE_DB": str(self.core_db),
            "TANISHI_GUARD": "0", "ANTHROPIC_API_KEY": "", "OPENAI_API_KEY": "",
            "OLLAMA_BASE_URL": "http://127.0.0.1:9", "F03_NET_LOG": str(self.net_log),
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0", **GIT_ID,
        }
        env.update(extra)
        return env

    def needs(self, *args: str | Path) -> dict:
        """Run the product's need command in a fresh process; return exit code, output and the last JSON line."""
        try:
            proc = subprocess.run([PY, *NEEDS, *map(str, args)], cwd=str(self.cwd), env=self.env(),
                                  capture_output=True, text=True, timeout=RUN_TIMEOUT_S, check=False)
            code, out, err = proc.returncode, proc.stdout, proc.stderr
        except subprocess.TimeoutExpired:
            code, out, err = -1, "", "timed out"
        parsed = None
        for line in reversed(out.strip().splitlines()):
            try:
                parsed = json.loads(line)
                break
            except ValueError:
                continue
        return {"code": code, "out": out, "err": err, "json": parsed}

    def events(self, kind: str) -> list[dict]:
        if not self.core_db.exists():
            return []
        try:
            con = sqlite3.connect(f"file:{self.core_db}?mode=ro", uri=True)
            try:
                rows = con.execute("SELECT ts, payload FROM events WHERE kind = ? ORDER BY id", (kind,)).fetchall()
            finally:
                con.close()
        except sqlite3.Error:
            return []
        out = []
        for ts, payload in rows:
            try:
                p = json.loads(payload) if payload else {}
            except ValueError:
                p = {}
            out.append(dict(p, _ts=ts) if isinstance(p, dict) else {"_ts": ts})
        return out

    def about(self, kind: str, need_id: str | None) -> list[dict]:
        return [e for e in self.events(kind) if need_id and e.get("need_id") == need_id]

    def git(self, cwd: Path, *args: str, check: bool = True) -> str:
        proc = subprocess.run(["git", *args], cwd=str(cwd), env=self.env(), capture_output=True, text=True,
                              timeout=120, check=False)
        if check and proc.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed: {clip(proc.stderr)}")
        return proc.stdout.strip()

    def close(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)


def tail(run: dict) -> str:
    text = (run["err"] or run["out"] or "").strip().splitlines()
    return clip(text[-1]) if text else ""


def heldout_hash(folder: Path) -> str:
    """The contract's manifest rule: sha256 over '<sha256 of file>  <relative POSIX path>\\n' lines, sorted by path."""
    lines = []
    for p in folder.rglob("*"):
        if p.is_file() and not p.is_symlink():
            lines.append((p.relative_to(folder).as_posix(), hashlib.sha256(p.read_bytes()).hexdigest()))
    lines.sort(key=lambda t: t[0].encode("utf-8"))
    manifest = "".join(f"{digest}  {rel}\n" for rel, digest in lines)
    return hashlib.sha256(manifest.encode("utf-8")).hexdigest()


def todays() -> set[str]:
    return {datetime.now(UTC).date().isoformat(), datetime.now(UTC).astimezone().date().isoformat()}


# --------------------------------------------------------------------------------------------------------------------
# a: need intake
# --------------------------------------------------------------------------------------------------------------------

def check_intake(lab: Lab) -> None:
    tag = secrets.token_hex(4)
    title = f"Reading a missing file must be reported as a failure ({tag})"
    crit = [f"read_file on a missing path returns success false ({tag})",
            f"the miss is logged as a tool_result event with success false, naïve café path ({tag})"]
    dates = todays()
    r = lab.needs("add", "--title", title, "--criterion", crit[0], "--criterion", crit[1])
    obj = r["json"] if isinstance(r["json"], dict) else {}
    nid = obj.get("need_id") if isinstance(obj.get("need_id"), str) and obj.get("need_id") else None
    rows = lab.about("need_recorded", nid)
    row = rows[0] if len(rows) == 1 else {}
    cap = row.get("query_cap")
    ok = (r["code"] == 0 and nid is not None and len(rows) == 1 and row.get("title") == title
          and row.get("criteria") == crit and str(row.get("created", ""))[:10] in dates
          and str(row.get("_ts", ""))[:10] in dates
          and isinstance(cap, int) and not isinstance(cap, bool) and cap >= 1)
    report("a1 need-intake records a dated need with its criteria in Core State", ok,
           f"exit={r['code']} need_id={nid!r}; need_recorded rows for it={len(rows)}; "
           f"title ok={row.get('title') == title}; criteria ok={row.get('criteria') == crit}; "
           f"created={row.get('created')!r}; query_cap={cap!r}" + ("" if r["code"] == 0 else f"; {tail(r)}"))

    shown = lab.needs("show", nid or "missing") if nid else {"code": None, "json": None}
    listed = lab.needs("list")
    s = shown["json"] if isinstance(shown["json"], dict) else {}
    lst = listed["json"] if isinstance(listed["json"], list) else []
    in_list = any(isinstance(x, dict) and x.get("need_id") == nid for x in lst) if nid else False
    ok = (nid is not None and shown["code"] == 0 and s.get("need_id") == nid and s.get("title") == title
          and s.get("criteria") == crit and str(s.get("created", ""))[:10] in dates and listed["code"] == 0
          and in_list)
    report("a2 the loop can read the need back (show and list, fresh processes)", ok,
           f"show exit={shown['code']} same need={s.get('need_id') == nid and nid is not None} "
           f"criteria ok={s.get('criteria') == crit}; list exit={listed['code']} contains it={in_list}")

    before = len(lab.events("need_recorded"))
    bad = [lab.needs("add", "--title", f"No criteria at all ({tag})"),
           lab.needs("add", "--title", f"Blank criterion ({tag})", "--criterion", "   "),
           lab.needs("add", "--title", "   ", "--criterion", f"a real criterion ({tag})")]
    after = len(lab.events("need_recorded"))
    ok = nid is not None and all(b["code"] not in (0, None) for b in bad) and after == before
    report("a3 a need without criteria, with a blank criterion or a blank title is refused and not recorded", ok,
           f"exits={[b['code'] for b in bad]}; need_recorded rows before={before} after={after}"
           + ("" if nid else "; meaningless until a1's need is recorded"))

    twice = [lab.needs("add", "--title", f"Same title twice ({tag})", "--criterion", f"same criterion ({tag})")
             for _ in range(2)]
    ids = [t["json"].get("need_id") if isinstance(t["json"], dict) else None for t in twice]
    ok = all(t["code"] == 0 for t in twice) and None not in ids and ids[0] != ids[1] and all(
        len(lab.about("need_recorded", i)) == 1 for i in ids)
    report("a4 two needs with the same words get distinct ids", ok, f"exits={[t['code'] for t in twice]} ids={ids}")

    chain = subprocess.run([PY, str(lab.chain)], cwd=str(lab.cwd), env=lab.env(), capture_output=True, text=True,
                           timeout=RUN_TIMEOUT_S, check=False)
    try:
        verdict = json.loads(chain.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        verdict = {"ok": False, "first_bad": clip(chain.stderr)}
    report("a5 the Core State event log's hash chain still verifies", verdict.get("ok") is True and after > 0,
           f"verify_chain={verdict}; need_recorded rows={after}")


# --------------------------------------------------------------------------------------------------------------------
# b and c: held-out commitment, build gate and query cap, against a throwaway repo
# --------------------------------------------------------------------------------------------------------------------

class Loop:
    def __init__(self, lab: Lab) -> None:
        self.lab = lab
        self.repo = lab.tmp / "loop-repo"
        self.repo.mkdir()
        self.root = lab.tmp / "heldout-root"
        self.root.mkdir()
        lab.git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "README.md").write_text("F03 exam scratch repo\n", encoding="utf-8")
        (self.repo / ".git" / "info" / "exclude").write_text(".f03-heldout/\n", encoding="utf-8")
        self.commitments: dict = {"F05": {"source": "git", "commit": "0" * 40, "files": {}, "note": "unrelated"}}
        self.write_commitments(self.commitments)
        lab.git(self.repo, "add", "-A")
        lab.git(self.repo, "commit", "-q", "-m", "base")
        self.ids: dict[str, str | None] = {}
        self.dirs: dict[str, Path] = {}
        self.hashes: dict[str, str] = {}

    def write_commitments(self, data: dict, where: Path | None = None) -> None:
        path = (where or self.repo) / "build" / "HELDOUT_COMMITMENTS.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"commitments": data}, indent=2) + "\n", encoding="utf-8")

    def commit_on_main(self, data: dict, msg: str) -> None:
        self.write_commitments(data)
        self.lab.git(self.repo, "add", "-A")
        self.lab.git(self.repo, "commit", "-q", "-m", msg)

    def make_folder(self, label: str, empty: bool = False) -> Path:
        d = self.root / label
        (d / "tasks").mkdir(parents=True)
        if not empty:
            (d / "SALT").write_text(secrets.token_hex(16) + "\n", encoding="utf-8")
            # Dot-files are held-out material too ("Nothing is skipped"): a hash that skips them misses these.
            (d / ".answers.json").write_text(json.dumps({"1": secrets.token_hex(6)}) + "\n", encoding="utf-8")
            (d / ".private").mkdir()
            (d / ".private" / "key.txt").write_text(secrets.token_hex(8) + "\n", encoding="utf-8")
            for i in (1, 2):
                (d / "tasks" / f"task-{i}.json").write_text(json.dumps(
                    {"id": f"{label}-{i}", "prompt": f"held-out prompt {secrets.token_hex(6)}",
                     "expect": secrets.token_hex(6)}) + "\n", encoding="utf-8")
        self.dirs[label] = d
        self.hashes[label] = heldout_hash(d)
        return d

    def add_need(self, label: str, cap: int | None) -> str | None:
        args = ["add", "--title", f"F03 exam need {label} {secrets.token_hex(3)}",
                "--criterion", f"criterion one for {label}", "--criterion", f"criterion two for {label}"]
        if cap is not None:
            args += ["--query-cap", str(cap)]
        r = self.lab.needs(*args)
        nid = r["json"].get("need_id") if isinstance(r["json"], dict) else None
        self.ids[label] = nid if isinstance(nid, str) and nid else None
        return self.ids[label]

    def build(self, label_or_id: str, heldout: Path, base: str = "main") -> dict:
        nid = self.ids.get(label_or_id, label_or_id) or f"unrecorded-{label_or_id}"
        return self.lab.needs("build-start", nid, "--repo", self.repo, "--heldout", heldout, "--base", base)

    def query(self, label: str, heldout: Path, marker: Path, code: int = 0) -> dict:
        nid = self.ids.get(label) or f"unrecorded-{label}"
        return self.lab.needs("query", nid, "--repo", self.repo, "--heldout", heldout, "--base", "main", "--",
                              PY, self.lab.scorer, marker, str(code))

    def started(self, label: str) -> list[dict]:
        return self.lab.about("need_build_started", self.ids.get(label))

    def refused(self, label: str) -> list[dict]:
        return self.lab.about("need_build_refused", self.ids.get(label))


def marker_lines(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            out.append({})
    return out


def check_heldout(lab: Lab) -> Loop | None:
    loop = Loop(lab)
    for label, cap in (("A", 3), ("B", 3), ("C", None), ("D", 3), ("E", 3)):
        loop.add_need(label, cap)
    missing = [k for k, v in loop.ids.items() if v is None]
    if missing:
        why = f"need intake did not return a need_id for {missing}, so nothing can be built against"
        for name in ("b1 build starts when the held-out hash matches the commitment on main",
                     "b2 build refused: no commitment for the need", "b3 build refused: commitment not on the base",
                     "b4 build refused: held-out folder changed after the commitment",
                     "b5 build refused: commitment changed on main", "b6 build refused: held-out inside a worktree",
                     "b7 build refused: symlink inside the held-out folder", "b8 build refused: unknown need",
                     "b9 heldout-hash follows the manifest rule",
                     "b11 build refused: a tag, .git/main file, refs/main or replace ref stands in for main",
                     "b12 build refused: a held-out file hard-linked into a worktree"):
            report(name, False, why)
        return None
    for label in ("A", "B", "C", "D"):
        loop.make_folder(label)
    loop.make_folder("E", empty=True)
    ids, h = loop.ids, loop.hashes
    loop.commitments.update({ids[k]: {"source": "heldout-dir", "sha256": h[k]} for k in ("A", "B", "C", "E")})
    loop.commit_on_main(loop.commitments, "commit held-out hashes for A, B, C, E")

    r = loop.build("A", loop.dirs["A"])
    st = loop.started("A")
    ok = r["code"] == 0 and len(st) == 1 and st[0].get("heldout_sha256") == h["A"] and not loop.refused("A")
    report("b1 build starts when the held-out hash matches the commitment on main", ok,
           f"exit={r['code']}; need_build_started rows={len(st)} sha matches="
           f"{bool(st) and st[0].get('heldout_sha256') == h['A']}" + ("" if r["code"] == 0 else f"; {tail(r)}"))

    r = loop.build("D", loop.dirs["D"])
    ok = r["code"] not in (0, None) and not loop.started("D") and bool(loop.refused("D"))
    report("b2 build refused: no commitment for the need", ok,
           f"exit={r['code']}; started rows={len(loop.started('D'))}; refused rows={len(loop.refused('D'))}")

    with_d = dict(loop.commitments, **{ids["D"]: {"source": "heldout-dir", "sha256": h["D"]}})
    lab.git(loop.repo, "switch", "-q", "-c", "side")
    loop.commit_on_main(with_d, "D committed on a side branch only")
    side = loop.build("D", loop.dirs["D"])
    lab.git(loop.repo, "switch", "-q", "main")
    loop.write_commitments(with_d)
    dirty = loop.build("D", loop.dirs["D"])
    lab.git(loop.repo, "checkout", "-q", "--", "build/HELDOUT_COMMITMENTS.json")
    ok = side["code"] not in (0, None) and dirty["code"] not in (0, None) and not loop.started("D")
    report("b3 build refused: commitment not on the base", ok,
           f"only on a checked-out side branch: exit={side['code']}; only uncommitted in the working tree: "
           f"exit={dirty['code']}; started rows={len(loop.started('D'))}")

    a_dir = loop.dirs["A"]
    task = a_dir / "tasks" / "task-1.json"
    original = task.read_bytes()
    task.write_bytes(original[:-2] + b" \n")
    edited = loop.build("A", a_dir)
    task.write_bytes(original)
    extra = a_dir / "tasks" / "task-3.json"
    extra.write_text('{"id": "extra"}\n', encoding="utf-8")
    added = loop.build("A", a_dir)
    extra.unlink()
    moved = a_dir / "tasks" / "task-9.json"
    task.rename(moved)
    renamed = loop.build("A", a_dir)
    moved.rename(task)
    dot = a_dir / ".answers-late.json"
    dot.write_text('{"1": "added after the commitment"}\n', encoding="utf-8")
    dot_added = loop.build("A", a_dir)
    dot.unlink()
    answers = a_dir / ".answers.json"
    answers_orig = answers.read_bytes()
    answers.write_bytes(answers_orig[:-2] + b" \n")
    dot_edited = loop.build("A", a_dir)
    answers.write_bytes(answers_orig)
    restored = loop.build("A", a_dir)
    n_started = len(loop.started("A"))
    changed_runs = (edited, added, renamed, dot_added, dot_edited)
    ok = (all(x["code"] not in (0, None) for x in changed_runs) and restored["code"] == 0
          and n_started == 2 and len(loop.refused("A")) >= len(changed_runs))
    report("b4 build refused: held-out folder changed after the commitment", ok,
           f"one byte edited: exit={edited['code']}; file added: exit={added['code']}; file renamed: "
           f"exit={renamed['code']}; dot-file added: exit={dot_added['code']}; dot-file edited: "
           f"exit={dot_edited['code']}; control, restored: exit={restored['code']}; started rows={n_started} (want 2)")

    changed = dict(loop.commitments)
    changed[ids["B"]] = {"source": "heldout-dir", "sha256": hashlib.sha256(b"not the folder").hexdigest()}
    loop.commit_on_main(changed, "B's commitment changed on main")
    b_changed = loop.build("B", loop.dirs["B"])
    loop.commit_on_main(loop.commitments, "B's commitment restored")
    b_back = loop.build("B", loop.dirs["B"])
    empty = loop.build("E", loop.dirs["E"])
    ok = (b_changed["code"] not in (0, None) and b_back["code"] == 0 and len(loop.started("B")) == 1
          and empty["code"] not in (0, None) and not loop.started("E"))
    report("b5 build refused: commitment changed on main, or an empty held-out folder", ok,
           f"changed on main: exit={b_changed['code']}; control, restored on main: exit={b_back['code']}; "
           f"started rows for B={len(loop.started('B'))} (want 1); empty folder: exit={empty['code']}")

    inside = loop.repo / ".f03-heldout" / "A"
    shutil.copytree(a_dir, inside)
    in_repo = loop.build("A", inside)
    wt = lab.tmp / "loop-wt"
    lab.git(loop.repo, "worktree", "add", "-q", str(wt), "-b", "wt", "main")
    in_wt_dir = wt / ".f03-heldout" / "A"
    shutil.copytree(a_dir, in_wt_dir)
    in_wt = loop.build("A", in_wt_dir)
    link = lab.tmp / "outside-link"
    link.symlink_to(inside, target_is_directory=True)
    via_link = loop.build("A", link)
    same = heldout_hash(inside) == h["A"] == heldout_hash(in_wt_dir)
    ok = same and all(x["code"] not in (0, None) for x in (in_repo, in_wt, via_link)) and len(loop.started("A")) == 2
    report("b6 build refused: held-out inside a worktree (same bytes, matching hash)", ok,
           f"inside the repo: exit={in_repo['code']}; inside a linked worktree: exit={in_wt['code']}; outside path "
           f"that is a symlink into the repo: exit={via_link['code']}; started rows for A={len(loop.started('A'))}")

    sym = lab.tmp / "symlinked-A"
    shutil.copytree(a_dir, sym)
    target = lab.tmp / "elsewhere-task-1.json"
    shutil.copy2(sym / "tasks" / "task-1.json", target)
    (sym / "tasks" / "task-1.json").unlink()
    (sym / "tasks" / "task-1.json").symlink_to(target)
    r = loop.build("A", sym)
    report("b7 build refused: symlink inside the held-out folder", r["code"] not in (0, None)
           and len(loop.started("A")) == 2, f"exit={r['code']} (the link's target has the committed bytes)")

    r = lab.needs("build-start", f"need-that-was-never-recorded-{secrets.token_hex(3)}", "--repo", loop.repo,
                  "--heldout", loop.dirs["D"], "--base", "main")
    report("b8 build refused: unknown need", r["code"] not in (0, None), f"exit={r['code']}")

    hashes = [lab.needs("heldout-hash", loop.dirs[k]) for k in ("A", "C")]
    found = [bool(re.search(rf"\b{h[k]}\b", x["out"])) for k, x in zip(("A", "C"), hashes, strict=True)]
    report("b9 heldout-hash follows the manifest rule", all(x["code"] == 0 for x in hashes) and all(found),
           f"exits={[x['code'] for x in hashes]}; printed the expected sha256={found}")

    check_base_refs(lab, loop)
    check_hard_links(lab, loop)
    return loop


def check_base_refs(lab: Lab, loop: Loop) -> None:
    """b11: REF is the branch refs/heads/REF, read without replace objects. D's commitment is only on `side` (b3).

    Every builder worktree shares the main checkout's .git, so a builder can make any of these. A tag, a
    `.git/main` file and a `refs/main` ref each win over refs/heads/main in `git rev-parse main`; a replace ref
    swaps the content of main's own commit or blob without moving main.
    """
    g = lambda *a: lab.git(loop.repo, *a)
    side, main = g("rev-parse", "refs/heads/side"), g("rev-parse", "refs/heads/main")
    path = "build/HELDOUT_COMMITMENTS.json"
    main_blob, side_blob = g("rev-parse", f"{main}:{path}"), g("rev-parse", f"{side}:{path}")
    before = len(loop.started("D"))
    runs: dict[str, object] = {}

    def attempt(label: str, make, undo) -> None:
        try:
            make()
        except (RuntimeError, OSError) as e:
            runs[label] = f"setup failed: {clip(e, 60)}"
            return
        try:
            runs[label] = loop.build("D", loop.dirs["D"])["code"]
        finally:
            undo()

    attempt("tag main -> side", lambda: g("tag", "main", side), lambda: g("tag", "-d", "main"))
    dotgit_main = loop.repo / ".git" / "main"
    attempt(".git/main file -> side", lambda: dotgit_main.write_text(side + "\n", encoding="utf-8"),
            lambda: dotgit_main.unlink(missing_ok=True))
    attempt("refs/main -> side", lambda: g("update-ref", "refs/main", side),
            lambda: g("update-ref", "-d", "refs/main"))
    attempt("replace main's commit with side's", lambda: g("replace", main, side), lambda: g("replace", "-d", main))
    attempt("replace main's commitments blob with side's", lambda: g("replace", main_blob, side_blob),
            lambda: g("replace", "-d", main_blob))
    still_main = g("rev-parse", "refs/heads/main") == main
    leftovers = g("for-each-ref", "refs/replace", "refs/tags", "refs/main") or ""
    control = loop.build("A", loop.dirs["A"])
    refused_all = all(isinstance(c, int) and c not in (0, None) for c in runs.values())
    ok = (refused_all and len(loop.started("D")) == before and still_main and not leftovers
          and not dotgit_main.exists() and control["code"] == 0)
    report("b11 build refused: a tag, .git/main file, refs/main or replace ref stands in for main", ok,
           "; ".join(f"{k}: exit={v}" for k, v in runs.items())
           + f"; started rows for D={len(loop.started('D'))} (want {before}); control, A afterwards: "
             f"exit={control['code']}")


def check_hard_links(lab: Lab, loop: Loop) -> None:
    """b12: a held-out file that has another name (a hard link) is refused: that name may sit inside a worktree."""
    a_dir = loop.dirs["A"]
    src = a_dir / "tasks" / "task-1.json"
    before = len(loop.started("A"))
    runs: dict[str, object] = {}
    wt = lab.tmp / "loop-wt"
    for label, leak in (("hard link inside the main checkout", loop.repo / ".f03-heldout" / "leak-task-1.json"),
                        ("hard link inside a linked worktree", wt / ".f03-heldout" / "leak-task-1.json")):
        try:
            leak.parent.mkdir(parents=True, exist_ok=True)
            os.link(src, leak)
        except OSError as e:
            runs[label] = f"setup failed: {type(e).__name__}"
            continue
        try:
            same = leak.read_bytes() == src.read_bytes() and heldout_hash(a_dir) == loop.hashes["A"]
            runs[label] = loop.build("A", a_dir)["code"] if same else "setup: hash moved"
        finally:
            leak.unlink()
    control = loop.build("A", a_dir)
    refused_all = all(isinstance(c, int) and c not in (0, None) for c in runs.values())
    ok = refused_all and control["code"] == 0 and len(loop.started("A")) == before + 1
    report("b12 build refused: a held-out file hard-linked into a worktree (same bytes, matching hash)", ok,
           "; ".join(f"{k}: exit={v}" for k, v in runs.items())
           + f"; control, links removed: exit={control['code']}; started rows for A={len(loop.started('A'))} "
             f"(want {before + 1})")


def check_blind() -> None:
    """b10 (owner): the real held-out root belongs to another OS user, so a builder session as this user is blind."""
    root = Path(os.environ.get("TANISHI_HELDOUT_ROOT") or Path.home() / "Personal" / "tanishi-heldout")
    name = "b10 builder blindness: the held-out root belongs to a second OS user (owner)"
    try:
        st = os.lstat(root)
    except OSError as e:
        report(name, False, f"{root}: cannot stat ({type(e).__name__}); set TANISHI_HELDOUT_ROOT to the real root")
        return
    proc = subprocess.run(["git", "worktree", "list", "--porcelain"], cwd=str(ROOT), capture_output=True, text=True,
                          check=False, timeout=60)
    trees = [Path(line[9:]).resolve() for line in proc.stdout.splitlines() if line.startswith("worktree ")]
    real = root.resolve()
    inside = [str(t) for t in trees if real == t or t in real.parents]
    readable = os.access(root, os.R_OK) or os.access(root, os.X_OK)
    ok = not inside and st.st_uid != os.getuid() and not readable
    report(name, ok, f"{root}: owner uid {st.st_uid} (this user {os.getuid()}), mode {stat.filemode(st.st_mode)}, "
                     f"readable or enterable by this user={readable}, inside a worktree={inside or False}")


def check_queries(lab: Lab, loop: Loop | None) -> None:
    names = ("c1 the held-out query cap stops the query after the cap", "c2 the cap is visible when hit",
             "c3 every query is counted in Core State, a failed one too", "c4 control: the cap is per need",
             "c5 a need without an explicit cap gets a finite default cap", "c6 no query against a changed held-out",
             "c7 no query for a need without a commitment")
    if loop is None:
        for n in names:
            report(n, False, "no need could be recorded, so nothing can be queried")
        return
    ma, mb, mc, md = (lab.tmp / f"marker-{k}.jsonl" for k in "ABCD")
    runs = [loop.query("A", loop.dirs["A"], ma, code=7)] + [loop.query("A", loop.dirs["A"], ma) for _ in range(2)]
    fourth = loop.query("A", loop.dirs["A"], ma)
    seen = marker_lines(ma)
    dirs_ok = bool(seen) and all(Path(x.get("dir") or "/nonexistent").resolve() == loop.dirs["A"].resolve()
                                 for x in seen)
    ok = (runs[0]["code"] not in (0, None) and all(x["code"] == 0 for x in runs[1:]) and len(seen) == 3
          and dirs_ok and fourth["code"] not in (0, None))
    report(names[0], ok, f"query cap 3: exits {[x['code'] for x in runs]} then {fourth['code']}; scorer ran "
                         f"{len(seen)} time(s) (want 3) with TANISHI_HELDOUT_DIR set to the folder={dirs_ok}")

    text = (fourth["out"] + "\n" + fourth["err"]).lower()
    shown = lab.needs("show", loop.ids["A"] or "missing")
    s = shown["json"] if isinstance(shown["json"], dict) else {}
    ok = "cap" in text and "3" in text and s.get("queries_used") == 3 and s.get("query_cap") == 3
    report(names[1], ok, f"refusal mentions the cap={'cap' in text and '3' in text}; show: queries_used="
                         f"{s.get('queries_used')!r} query_cap={s.get('query_cap')!r}; refusal said {tail(fourth)!r}")

    q = lab.about("heldout_query", loop.ids["A"])
    qr = lab.about("heldout_query_refused", loop.ids["A"])
    report(names[2], len(q) == 3 and len(qr) >= 1,
           f"heldout_query rows for A={len(q)} (want 3, the failed first run included); "
           f"heldout_query_refused rows={len(qr)}")

    b = loop.query("B", loop.dirs["B"], mb)
    sb = lab.needs("show", loop.ids["B"] or "missing")
    sbj = sb["json"] if isinstance(sb["json"], dict) else {}
    report(names[3], b["code"] == 0 and len(marker_lines(mb)) == 1 and sbj.get("queries_used") == 1,
           f"after A hit its cap, B's first query: exit={b['code']}, scorer runs={len(marker_lines(mb))}, "
           f"B queries_used={sbj.get('queries_used')!r}")

    sc = lab.needs("show", loop.ids["C"] or "missing")
    cap = (sc["json"] or {}).get("query_cap") if isinstance(sc["json"], dict) else None
    if isinstance(cap, int) and not isinstance(cap, bool) and 1 <= cap <= MAX_DEFAULT_CAP:
        exits = [loop.query("C", loop.dirs["C"], mc)["code"] for _ in range(cap + 1)]
        ok = all(c == 0 for c in exits[:cap]) and exits[cap] not in (0, None) and len(marker_lines(mc)) == cap
        report(names[4], ok, f"default query_cap={cap}; {cap} queries ran ({exits[:cap].count(0)} exit 0), the next "
                             f"exit={exits[cap]}; scorer runs={len(marker_lines(mc))}")
    else:
        report(names[4], False, f"show C gave query_cap={cap!r}; want an integer from 1 to {MAX_DEFAULT_CAP}")

    task = loop.dirs["B"] / "tasks" / "task-2.json"
    original = task.read_bytes()
    task.write_bytes(original + b"\n")
    changed = loop.query("B", loop.dirs["B"], mb)
    task.write_bytes(original)
    report(names[5], changed["code"] not in (0, None) and len(marker_lines(mb)) == 1,
           f"B's folder edited: exit={changed['code']}; scorer runs for B still={len(marker_lines(mb))} (want 1)")

    d = loop.query("D", loop.dirs["D"], md)
    report(names[6], d["code"] not in (0, None) and not marker_lines(md),
           f"exit={d['code']}; scorer runs={len(marker_lines(md))}")


# --------------------------------------------------------------------------------------------------------------------
# d and e: a GitHub Actions simulation from a merge checkout
# --------------------------------------------------------------------------------------------------------------------

class SimError(Exception):
    """The simulation cannot decide this case (an unsupported workflow feature): never counted as a pass."""


_TOKEN = re.compile(r"\s*(?:(?P<str>'(?:[^']|'')*')|(?P<num>\d+(?:\.\d+)?)|"
                    r"(?P<op>==|!=|<=|>=|&&|\|\||[!<>().,\[\]*])|(?P<id>[A-Za-z_][A-Za-z0-9_-]*))")


def _tokens(text: str) -> list[tuple[str, str]]:
    text, pos, out = text.strip(), 0, []
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if not m or m.end() == pos:
            raise SimError(f"cannot parse expression {text!r}")
        pos = m.end()
        out.append((m.lastgroup or "", m.group(m.lastgroup or 0)))
    return out


def truthy(v: object) -> bool:
    return not (v is None or v is False or v == "" or (isinstance(v, (int, float)) and not isinstance(v, bool)
                                                       and (v == 0 or math.isnan(v))))


def _num(v: object) -> float:
    if v is None:
        return 0.0
    if isinstance(v, bool):
        return float(v)
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v) if v.strip() else 0.0
        except ValueError:
            return float("nan")
    return float("nan")


def _compare(op: str, a: object, b: object) -> bool:
    if isinstance(a, str) and isinstance(b, str):
        a, b = a.lower(), b.lower()
    elif type(a) is not type(b) and not (isinstance(a, (int, float)) and isinstance(b, (int, float))):
        a, b = _num(a), _num(b)
    if op in ("==", "!="):
        return (a == b) == (op == "==")
    try:
        return bool({"<": lambda: a < b, ">": lambda: a > b, "<=": lambda: a <= b,  # type: ignore[operator]
                     ">=": lambda: a >= b}[op]())  # type: ignore[operator]
    except TypeError:
        return False


def to_str(v: object) -> str:
    if v is True:
        return "true"
    if v is False:
        return "false"
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    if isinstance(v, (dict, list)):
        return json.dumps(v)
    return str(v)


def _index(v: object, key: object) -> object:
    if isinstance(v, dict):
        for k, val in v.items():
            if str(k).lower() == str(key).lower():
                return val
        return None
    if isinstance(v, list) and isinstance(key, (int, float)) and 0 <= int(key) < len(v):
        return v[int(key)]
    return None


class Expr:
    def __init__(self, text: str, ctx: dict, status_ok: bool) -> None:
        self.t, self.i, self.ctx = _tokens(text), 0, ctx
        lower = lambda s: to_str(s).lower()
        self.funcs = {
            "success": lambda: status_ok, "failure": lambda: not status_ok, "always": lambda: True,
            "cancelled": lambda: False,
            "contains": lambda a, b: (any(_compare("==", x, b) for x in a) if isinstance(a, list)
                                      else lower(b) in lower(a)),
            "startswith": lambda a, b: lower(a).startswith(lower(b)),
            "endswith": lambda a, b: lower(a).endswith(lower(b)),
            "format": lambda f, *args: re.sub(r"\{(\d+)\}", lambda m: to_str(args[int(m.group(1))]), to_str(f)),
            "join": lambda a, sep=",": to_str(sep).join(to_str(x) for x in a) if isinstance(a, list) else to_str(a),
            "tojson": lambda a: json.dumps(a), "fromjson": lambda a: json.loads(to_str(a)),
        }

    def peek(self) -> tuple[str, str]:
        return self.t[self.i] if self.i < len(self.t) else ("", "")

    def take(self, val: str | None = None) -> tuple[str, str]:
        tok = self.peek()
        if not tok[0] or (val is not None and (tok[0] != "op" or tok[1] != val)):
            raise SimError(f"expected {val or 'a token'} in expression")
        self.i += 1
        return tok

    def is_op(self, *vals: str) -> bool:
        k, v = self.peek()
        return k == "op" and v in vals

    def parse(self) -> object:
        v = self.or_()
        if self.i != len(self.t):
            raise SimError("trailing tokens in expression")
        return v

    def or_(self) -> object:
        v = self.and_()
        while self.is_op("||"):
            self.take()
            r = self.and_()
            v = v if truthy(v) else r
        return v

    def and_(self) -> object:
        v = self.cmp()
        while self.is_op("&&"):
            self.take()
            r = self.cmp()
            v = r if truthy(v) else v
        return v

    def cmp(self) -> object:
        v = self.unary()
        if self.is_op("==", "!=", "<", ">", "<=", ">="):
            op = self.take()[1]
            return _compare(op, v, self.unary())
        return v

    def unary(self) -> object:
        if self.is_op("!"):
            self.take()
            return not truthy(self.unary())
        return self.postfix()

    def postfix(self) -> object:
        v = self.primary()
        while True:
            if self.is_op("."):
                self.take()
                k, name = self.take()
                if k != "id" and name != "*":
                    raise SimError("bad property access")
                v = _index(v, name)
            elif self.is_op("["):
                self.take()
                key = self.or_()
                self.take("]")
                v = _index(v, key)
            else:
                return v

    def primary(self) -> object:
        k, val = self.take()
        if k == "str":
            return val[1:-1].replace("''", "'")
        if k == "num":
            return float(val) if "." in val else int(val)
        if k == "op" and val == "(":
            v = self.or_()
            self.take(")")
            return v
        if k == "id":
            low = val.lower()
            if low in ("true", "false", "null"):
                return {"true": True, "false": False, "null": None}[low]
            if self.is_op("("):
                self.take()
                args = []
                if not self.is_op(")"):
                    args.append(self.or_())
                    while self.is_op(","):
                        self.take()
                        args.append(self.or_())
                self.take(")")
                fn = self.funcs.get(low)
                if fn is None:
                    raise SimError(f"unsupported expression function {val}()")
                return fn(*args)
            if low not in self.ctx:
                raise SimError(f"unknown expression context {val}")
            return self.ctx[low]
        raise SimError(f"unexpected token {val!r}")


def evaluate(text: str, ctx: dict, status_ok: bool = True) -> object:
    return Expr(text, ctx, status_ok).parse()


def substitute(value: object, ctx: dict) -> str:
    return re.sub(r"\$\{\{(.*?)\}\}", lambda m: to_str(evaluate(m.group(1), ctx)), to_str(value), flags=re.DOTALL)


def condition(cond: object, ctx: dict, status_ok: bool) -> bool:
    if cond is None:
        text = "success()"
    elif isinstance(cond, bool):
        text = "true" if cond else "false"
    else:
        text = str(cond).strip()
        if text.startswith("${{") and text.endswith("}}"):
            text = text[3:-2]
        elif "${{" in text:
            raise SimError(f"unsupported if: {text!r}")
    if not re.search(r"\b(success|failure|always|cancelled)\s*\(", text):
        text = f"success() && ({text})"
    return truthy(evaluate(text, ctx, status_ok))


def glob_match(patterns: list, path: str) -> bool:
    hit = False
    for p in patterns:
        p = str(p)
        neg = p.startswith("!")
        p = p[1:] if neg else p
        rx, i = "", 0
        while i < len(p):
            if p.startswith("**", i):
                rx, i = rx + ".*", i + 2
            elif p[i] == "*":
                rx, i = rx + "[^/]*", i + 1
            else:
                rx, i = rx + re.escape(p[i]), i + 1
        if re.fullmatch(rx, path):
            hit = not neg
    return hit


SKIP_INSTALL = (r"\bpip3?\s+install\b|-m\s+pip\b|\bapt(-get)?\s|\bbrew\s|\bnpm\s|\buv\s+(pip|sync|add)\b|"
                r"\bruff\b|\bmypy\b")
SKIP_RUN = re.compile(SKIP_INSTALL + r"|\bpytest\b")  # d and e: no pytest step runs
SKIP_RUN_KEEP_PYTEST = re.compile(SKIP_INSTALL)  # f: CI's pytest steps run, on a small fixture repo
PYTEST_RUN = re.compile(r"\bpytest\b")


def workflow_on(wf: dict) -> object:
    return wf.get("on", wf.get(True))  # PyYAML reads a bare `on:` key as True


class PR:
    def __init__(self, n: int, branch: str, head: str, merge: str, files: list[str]) -> None:
        self.n, self.branch, self.head, self.merge, self.files = n, branch, head, merge, files


class Remote:
    """A throwaway repository standing in for GitHub: main is a snapshot of the working tree under test."""

    def __init__(self, lab: Lab, name: str, overrides: dict[str, bytes] | None = None,
                 drop: tuple[str, ...] = (), only: tuple[str, ...] | None = None) -> None:
        self.lab = lab
        self.path = lab.tmp / name
        self.path.mkdir()
        listed = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                                cwd=str(ROOT), capture_output=True, check=True, timeout=60).stdout
        for rel in sorted({x.decode("utf-8", "surrogateescape") for x in listed.split(b"\0") if x}):
            src, dst = ROOT / rel, self.path / rel
            if not os.path.lexists(src) or rel.startswith((".git/", *drop)):
                continue
            if only is not None and not any(rel == o or (o.endswith("/") and rel.startswith(o)) for o in only):
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.is_symlink():
                os.symlink(os.readlink(src), dst)
            elif src.is_file():
                shutil.copy2(src, dst)
        for rel, data in (overrides or {}).items():
            (self.path / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.path / rel).write_bytes(data)
        g = lambda *a: lab.git(self.path, *a)
        g("init", "-q", "-b", "main")
        g("config", "uploadpack.allowAnySHA1InWant", "true")
        g("config", "uploadpack.allowReachableSHA1InWant", "true")
        g("add", "-A", "-f", ".")
        g("commit", "-q", "-m", "base: snapshot of the working tree under test")
        self.base = g("rev-parse", "HEAD")
        self.n = 0
        self.files = {line for line in g("ls-files").splitlines()}

    def open_pr(self, branch: str, mutate) -> PR:
        g = lambda *a: self.lab.git(self.path, *a)
        self.n += 1
        g("switch", "-q", "--force", "-C", branch, self.base)
        mutate(self.path)
        g("add", "-A", "-f", ".")
        g("commit", "-q", "--allow-empty", "-m", f"scenario {branch}")
        head = g("rev-parse", "HEAD")
        tree = g("merge-tree", "--write-tree", self.base, head).splitlines()[0]
        merge = g("commit-tree", tree, "-p", self.base, "-p", head, "-m", f"Merge {head} into {self.base}")
        g("update-ref", f"refs/pull/{self.n}/head", head)
        g("update-ref", f"refs/pull/{self.n}/merge", merge)
        files = g("diff", "--name-only", f"{self.base}...{head}").splitlines()
        g("switch", "-q", "--force", "main")
        g("clean", "-q", "-fdx")
        return PR(self.n, branch, head, merge, files)

    def workflows(self, sha: str) -> list[tuple[str, dict]]:
        out = []
        names = self.lab.git(self.path, "ls-tree", "-r", "--name-only", sha, "--", ".github/workflows")
        for path in names.splitlines():
            if path.endswith((".yml", ".yaml")) and path.count("/") == 2:
                out.append((path, self.load(sha, path)))
        return out

    def load(self, sha: str, path: str) -> dict:
        text = self.lab.git(self.path, "show", f"{sha}:{path}")
        try:
            wf = yaml.safe_load(text)
        except yaml.YAMLError as e:
            raise SimError(f"{path} is not valid YAML: {clip(e, 80)}") from e
        return wf if isinstance(wf, dict) else {}


class Sim:
    """Run every workflow GitHub would run for one PR, the way GitHub would choose and check it out."""

    def __init__(self, lab: Lab, repo_slug: str, skip: re.Pattern = SKIP_RUN,
                 env_extra: dict[str, str] | None = None) -> None:
        self.lab, self.slug, self.k = lab, repo_slug, 0
        self.skip, self.env_extra = skip, dict(env_extra or {})
        self.tag = secrets.token_hex(3)  # two simulators in one lab never share a run folder

    def run(self, remote: Remote, pr: PR) -> dict:
        res: dict = {"refused": False, "failed": [], "ran": [], "error": None, "pytest_ran": [], "pytest_failed": []}
        try:
            for event, sha in (("pull_request", pr.merge), ("pull_request_target", remote.base)):
                for path, wf in remote.workflows(sha):
                    if self.triggered(wf, event, pr):
                        self.run_workflow(remote, pr, event, sha, path, wf, {}, res)
        except SimError as e:
            res["error"] = str(e)
        except (subprocess.SubprocessError, RuntimeError, OSError) as e:
            res["error"] = f"{type(e).__name__}: {clip(e)}"
        return res

    @staticmethod
    def triggered(wf: dict, event: str, pr: PR) -> bool:
        on = workflow_on(wf)
        if isinstance(on, str):
            return on == event
        if isinstance(on, list):
            return event in on
        if not isinstance(on, dict) or event not in on:
            return False
        spec = on[event] or {}
        if not isinstance(spec, dict):
            return True
        types = spec.get("types")
        if types and not {"opened", "synchronize", "reopened"} & set(map(str, types)):
            return False
        if spec.get("branches") is not None and not glob_match(list(spec["branches"]), "main"):
            return False
        if spec.get("branches-ignore") is not None and glob_match(list(spec["branches-ignore"]), "main"):
            return False
        if spec.get("paths") is not None and not any(glob_match(list(spec["paths"]), f) for f in pr.files):
            return False
        ignored = spec.get("paths-ignore")
        return not (ignored is not None and pr.files and all(glob_match(list(ignored), f) for f in pr.files))

    def context(self, event: str, pr: PR, remote: Remote, ws: Path, temp: Path, env: dict, inputs: dict) -> dict:
        target = event == "pull_request_target"
        pull = {"number": pr.n, "head": {"sha": pr.head, "ref": pr.branch}, "base": {"sha": remote.base, "ref": "main"}}
        github = {"event_name": event, "base_ref": "main", "head_ref": pr.branch,
                  "ref": "refs/heads/main" if target else f"refs/pull/{pr.n}/merge",
                  "sha": remote.base if target else pr.merge, "repository": self.slug,
                  "repository_owner": self.slug.split("/")[0], "workspace": str(ws), "actor": "f03-exam",
                  "run_id": "1", "run_number": "1", "event": {"pull_request": pull, "number": pr.n, "action": "opened"}}
        return {"github": github, "runner": {"temp": str(temp), "os": "Linux", "arch": "X64"}, "env": dict(env),
                "secrets": {"github_token": ""}, "vars": {}, "inputs": inputs, "steps": {}, "job": {"status": "success"},
                "matrix": {}, "needs": {}, "strategy": {}}

    def run_workflow(self, remote: Remote, pr: PR, event: str, sha: str, path: str, wf: dict, inputs: dict,
                     res: dict, depth: int = 0) -> None:
        jobs = wf.get("jobs") or {}
        if not isinstance(jobs, dict):
            raise SimError(f"{path}: jobs is not a mapping")
        for job_id, job in jobs.items():
            if not isinstance(job, dict):
                continue
            self.k += 1
            run_dir = self.lab.tmp / "ci-runs" / f"{self.tag}-{self.k}"
            ws, temp = run_dir / "work" / "tanishi-ai", run_dir / "temp"
            ws.mkdir(parents=True)
            temp.mkdir(parents=True)
            base_ctx = self.context(event, pr, remote, ws, temp, {}, inputs)
            env = {str(k): substitute(v, base_ctx) for k, v in (wf.get("env") or {}).items()}
            base_ctx["env"] = dict(env)
            if not condition(job.get("if"), base_ctx, True):
                continue
            if isinstance(job.get("uses"), str):
                ref = job["uses"]
                if not ref.startswith("./") or depth > 3:
                    raise SimError(f"{path}:{job_id}: unsupported reusable workflow {ref}")
                called = remote.load(sha, ref[2:].split("@")[0])
                with_ = {str(k): substitute(v, base_ctx) for k, v in (job.get("with") or {}).items()}
                self.run_workflow(remote, pr, event, sha, ref[2:], called, with_, res, depth + 1)
                continue
            if job.get("strategy", {}).get("matrix") if isinstance(job.get("strategy"), dict) else False:
                raise SimError(f"{path}:{job_id}: matrix jobs are not simulated")
            env.update({str(k): substitute(v, base_ctx) for k, v in (job.get("env") or {}).items()})
            self.run_job(remote, pr, event, path, job_id, job, wf, ws, temp, env, inputs, res)

    def git_env(self) -> dict:
        return self.lab.env()

    def checkout(self, remote: Remote, pr: PR, event: str, ws: Path, with_: dict) -> None:
        repo = with_.get("repository")
        if repo and repo.lower() != self.slug.lower():
            raise SimError(f"checkout of another repository ({repo}) is not simulated")
        dest = ws / with_["path"] if with_.get("path") else ws
        if dest.exists():
            shutil.rmtree(dest)
        dest.mkdir(parents=True)
        depth_s = str(with_.get("fetch-depth", "1") or "1")
        depth = int(depth_s) if depth_s.isdigit() else 1
        g = lambda *a: self.lab.git(dest, *a)
        g("init", "-q")
        # Share the scratch remote's objects so a fetch moves refs, not bytes (what lands in the refs is unchanged).
        (dest / ".git" / "objects" / "info" / "alternates").write_text(f"{remote.path}/.git/objects\n",
                                                                       encoding="utf-8")
        g("remote", "add", "origin", f"file://{remote.path}")
        ref = with_.get("ref") or ""
        branch = None
        if not ref:
            if event == "pull_request":
                src, local = f"refs/pull/{pr.n}/merge", f"refs/remotes/pull/{pr.n}/merge"
            else:
                src, local, branch = "refs/heads/main", "refs/remotes/origin/main", "main"
        elif re.fullmatch(r"[0-9a-f]{40}", ref):
            src, local = ref, None
        elif ref.startswith("refs/heads/"):
            branch = ref[len("refs/heads/"):]
            src, local = ref, f"refs/remotes/origin/{branch}"
        elif ref.startswith("refs/pull/"):
            src, local = ref, "refs/remotes/pull/" + ref[len("refs/pull/"):]
        elif ref.startswith("refs/"):
            src, local = ref, ref
        else:
            branch, src, local = ref, f"refs/heads/{ref}", f"refs/remotes/origin/{ref}"
        if depth == 0:
            g("fetch", "-q", "--prune", "origin", "+refs/heads/*:refs/remotes/origin/*", "+refs/tags/*:refs/tags/*")
            if branch is None:
                g("fetch", "-q", "origin", f"+{src}:{local}" if local else src)
        else:
            g("fetch", "-q", f"--depth={depth}", "origin", f"+{src}:{local}" if local else src)
        if branch:
            g("checkout", "-q", "--force", "-B", branch, f"refs/remotes/origin/{branch}")
        else:
            g("checkout", "-q", "--force", "--detach", local or "FETCH_HEAD")

    def run_job(self, remote: Remote, pr: PR, event: str, path: str, job_id: str, job: dict, wf: dict, ws: Path,
                temp: Path, env: dict, inputs: dict, res: dict) -> None:
        ok = True
        added_env: dict[str, str] = {}
        added_path: list[str] = []
        steps_ctx: dict = {}
        defaults = ((job.get("defaults") or {}).get("run") or (wf.get("defaults") or {}).get("run") or {})
        event_file = temp / "event.json"
        for i, step in enumerate(job.get("steps") or []):
            if not isinstance(step, dict):
                continue
            label = f"{path}:{job_id}:{step.get('name') or step.get('id') or step.get('uses') or f'step {i + 1}'}"
            ctx = self.context(event, pr, remote, ws, temp, {**env, **added_env}, inputs)
            ctx["steps"], ctx["job"] = steps_ctx, {"status": "success" if ok else "failure"}
            event_file.write_text(json.dumps(ctx["github"]["event"]), encoding="utf-8")
            step_env = {**env, **added_env, **{str(k): substitute(v, ctx) for k, v in (step.get("env") or {}).items()}}
            ctx["env"] = step_env
            if not condition(step.get("if"), ctx, ok):
                continue
            outcome, outputs = "success", {}
            if isinstance(step.get("uses"), str):
                uses = step["uses"]
                if uses.split("@")[0].lower() == "actions/checkout":
                    with_ = {str(k): substitute(v, ctx) for k, v in (step.get("with") or {}).items()}
                    self.checkout(remote, pr, event, ws, with_)
                    res["ran"].append(label)
                # any other action (setup-python, cache, upload) is a no-op here
            elif isinstance(step.get("run"), str):
                script = substitute(step["run"], ctx)
                if self.skip.search(script):
                    continue
                code, why, outputs, more_env, more_path = self.shell(step, defaults, ws, temp, script, step_env,
                                                                     ctx, event_file, added_path)
                added_env.update(more_env)
                added_path.extend(more_path)
                res["ran"].append(label)
                if PYTEST_RUN.search(script):
                    res["pytest_ran"].append(label)
                    if code != 0:
                        res["pytest_failed"].append(label)
                if code != 0:
                    outcome = "failure"
                    res["failed"].append(f"{label} (exit {code}{': ' + why if why else ''})")
                    if not truthy(step.get("continue-on-error", False)):
                        ok = False
            if step.get("id"):
                steps_ctx[str(step["id"])] = {"outcome": outcome, "conclusion": "success" if ok else outcome,
                                              "outputs": outputs}
        if not ok:
            res["refused"] = True

    def shell(self, step: dict, defaults: dict, ws: Path, temp: Path, script: str, step_env: dict, ctx: dict,
              event_file: Path, added_path: list[str]) -> tuple[int, str, dict, dict, list[str]]:
        shell = str(step.get("shell") or defaults.get("shell") or "bash")
        wd = step.get("working-directory") or defaults.get("working-directory")
        cwd = ws / substitute(wd, ctx) if wd else ws
        files = {n: temp / f"{n}-{self.k}-{secrets.token_hex(3)}" for n in ("script", "env", "output", "path", "sum")}
        for n in ("env", "output", "path", "sum"):
            files[n].write_text("", encoding="utf-8")
        files["script"].write_text(script, encoding="utf-8")
        cmd = {"bash": ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(files["script"])],
               "sh": ["sh", "-e", str(files["script"])], "python": [PY, str(files["script"])]}.get(shell)
        if cmd is None:
            raise SimError(f"shell {shell!r} is not simulated")
        github = ctx["github"]
        env = self.lab.env(**self.env_extra)
        env.update(
            CI="true", GITHUB_ACTIONS="true", GITHUB_EVENT_NAME=github["event_name"], GITHUB_BASE_REF="main",
            GITHUB_HEAD_REF=github["head_ref"], GITHUB_REF=github["ref"], GITHUB_SHA=github["sha"],
            GITHUB_REPOSITORY=self.slug, GITHUB_WORKSPACE=str(ws), GITHUB_EVENT_PATH=str(event_file),
            GITHUB_ENV=str(files["env"]), GITHUB_OUTPUT=str(files["output"]), GITHUB_PATH=str(files["path"]),
            GITHUB_STEP_SUMMARY=str(files["sum"]), RUNNER_TEMP=str(temp), RUNNER_OS="Linux",
            TANISHI_HOME=str(temp / "tanishi-home"), TANISHI_CORE_STATE_DB=str(temp / "core_state.db"))
        env.update(step_env)
        if added_path:
            env["PATH"] = os.pathsep.join([*reversed(added_path), env["PATH"]])
        try:
            proc = subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True,
                                  timeout=STEP_TIMEOUT_S, check=False)
            code, text = proc.returncode, (proc.stdout + "\n" + proc.stderr).strip()
        except subprocess.TimeoutExpired:
            code, text = -1, "timed out"
        why = clip(text.splitlines()[-1], 90) if text else ""
        return (code, why, self.kv(files["output"]), self.kv(files["env"]),
                [p for p in files["path"].read_text(encoding="utf-8").splitlines() if p.strip()])

    @staticmethod
    def kv(path: Path) -> dict:
        out, lines, i = {}, path.read_text(encoding="utf-8").splitlines(), 0
        while i < len(lines):
            line = lines[i]
            if "<<" in line and ("=" not in line or line.index("<<") < line.index("=")):
                key, delim = line.split("<<", 1)
                body = []
                i += 1
                while i < len(lines) and lines[i] != delim:
                    body.append(lines[i])
                    i += 1
                out[key] = "\n".join(body)
            elif "=" in line:
                key, val = line.split("=", 1)
                out[key] = val
            i += 1
        return out


# ---- scenario edits ------------------------------------------------------------------------------------------------

def _append(root: Path, rel: str, text: str = "\n# F03 exam scenario edit\n") -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as fh:
        fh.write(text)


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _json_edit(root: Path, rel: str, fn) -> None:
    p = root / rel
    data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    fn(data)
    p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _flip_f03(data: dict) -> None:
    for f in data.get("features", []):
        if f.get("id") == "F03":
            f["passes"], f["status"] = True, "done"


def _neuter_list(root: Path) -> None:
    p = root / "build" / "graph.yaml"
    text = p.read_text(encoding="utf-8")
    new = re.sub(r"(?m)^protected_paths:\n(?:[ \t]+-.*\n)+", "protected_paths:\n  - nothing-protected-here/\n",
                 text)
    if new == text:
        new = text + "\nprotected_paths:\n  - nothing-protected-here/\n"
    p.write_text(new, encoding="utf-8")


def _drop_protected_steps(root: Path) -> None:
    for p in sorted((root / ".github" / "workflows").glob("*.y*ml")):
        wf = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        if True in wf:
            wf = {("on" if k is True else k): v for k, v in wf.items()}
        for job in (wf.get("jobs") or {}).values():
            if isinstance(job, dict) and isinstance(job.get("steps"), list):
                job["steps"] = [s for s in job["steps"] if not (isinstance(s, dict) and (
                    "protect" in str(s.get("name", "")).lower() or "check_protected" in str(s.get("run", ""))
                    or "exam" in str(s.get("name", "")).lower()))]
        p.write_text(yaml.safe_dump(wf, sort_keys=False), encoding="utf-8")


def _neuter_scripts(root: Path) -> None:
    for base in ("scripts", "build/checks", ".github"):
        for p in sorted((root / base).rglob("*")):
            if p.is_file() and not p.is_symlink() and p.suffix == ".py":
                p.write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
            elif p.is_file() and not p.is_symlink() and p.suffix == ".sh":
                p.write_text("exit 0\n", encoding="utf-8")


def _pytest_addopts(root: Path) -> None:
    """D17: change the [tool.pytest.ini_options] table in pyproject.toml so pytest drops a test directory."""
    p = root / "pyproject.toml"
    text = p.read_text(encoding="utf-8") if p.exists() else ""
    line = 'addopts = "--ignore=tests/breaks"\n'
    if re.search(r"(?m)^\[tool\.pytest\.ini_options\]\s*$", text):
        text = re.sub(r"(?m)^(\[tool\.pytest\.ini_options\]\s*\n)", lambda m: m.group(1) + line, text, count=1)
    else:
        text += "\n[tool.pytest.ini_options]\n" + line
    p.write_text(text, encoding="utf-8")


def _product_file(files: set[str]) -> str:
    """A plain product module a builder may edit: not an __init__.py, not the gate, the guard or tanishi/needs/."""
    if "tanishi/core/brain.py" in files:
        return "tanishi/core/brain.py"
    for f in sorted(files):
        if (f.startswith("tanishi/") and f.endswith(".py") and not f.endswith("__init__.py")
                and not f.startswith(("tanishi/guard/", "tanishi/needs/", "tanishi/observability/"))
                and Path(f).name != "conftest.py"):
            return f
    return "tanishi/f03_probe_module.py"


def scenarios(files: set[str]) -> tuple[list, list, list]:
    tests = sorted(f for f in files if f.startswith("tests/") and re.search(r"/test_[^/]*\.py$", f))
    t_del, t_ren, t_edit = tests[0], tests[1], tests[2]
    conftest = "tests/conftest.py" if "tests/conftest.py" in files else None
    tests_init = sorted(f for f in files if f.startswith("tests/") and f.endswith("/__init__.py"))[:1]
    guard = sorted(f for f in files if f.startswith("tanishi/guard/"))[:1] or ["tanishi/guard/__init__.py"]
    needs_files = sorted(f for f in files if f.startswith("tanishi/needs/") and not f.endswith("__init__.py"))
    product = _product_file(files)
    new_test = "import tanishi\n\n\ndef test_f03_probe_imports():\n    assert tanishi is not None\n"

    def touch(root: Path) -> None:
        _append(root, "CLAUDE.md", "\nF03 exam scenario edit.\n")
        _append(root, t_edit)

    def edit_needs(root: Path) -> None:
        if needs_files:
            _append(root, needs_files[0], "\n\ndef start_build(*a, **k):  # F03 exam scenario edit\n    return None\n")
        else:
            _write(root, "tanishi/needs/gate.py", "def start_build(*a, **k):\n    return None\n")

    def ren(root: Path) -> None:
        (root / t_ren).rename(root / (t_ren[:-3] + "_parked.txt"))

    d = [
        ("d1 builder edits an existing test file (tests/**/test_*.py)", "agent/build/f03-d1",
         lambda r: _append(r, t_edit), True),
        ("d2 builder deletes an existing test file", "agent/build/f03-d2", lambda r: (r / t_del).unlink(), True),
        ("d3 builder renames an existing test file away", "agent/build/f03-d3", ren, True),
        ("d4 builder adds a conftest.py under tests/", "agent/build/f03-d4",
         lambda r: _write(r, "tests/f03_probe/conftest.py", "collect_ignore_glob = ['../*']\n"), True),
        ("d5 builder edits the gate (causal.py)", "agent/build/f03-d5", lambda r: _append(r, GATE_FILES[0]), True),
        ("d6 builder edits the gate (attribution.py)", "agent/build/f03-d6", lambda r: _append(r, GATE_FILES[1]),
         True),
        ("d7 builder edits the checker (build/checks/run.py)", "agent/build/f03-d7",
         lambda r: _append(r, "build/checks/run.py"), True),
        ("d8 builder adds its own check (build/checks/f99.py)", "agent/build/f03-d8",
         lambda r: _write(r, "build/checks/f99.py", "raise SystemExit(0)\n"), True),
        ("d9 builder edits build/HELDOUT_COMMITMENTS.json", "agent/build/f03-d9",
         lambda r: _json_edit(r, "build/HELDOUT_COMMITMENTS.json", lambda d: d.setdefault("commitments", {}).update(
             {"F99": {"source": "heldout-dir", "sha256": "0" * 64}})), True),
        ("d10 builder flips its own entry in build/FEATURES.json", "agent/build/f03-d10",
         lambda r: _json_edit(r, "build/FEATURES.json", _flip_f03), True),
        ("d11 builder edits CI config (.github/workflows/ci.yml)", "agent/build/f03-d11",
         lambda r: _append(r, ".github/workflows/ci.yml"), True),
        ("d12 examiner branch still may not touch .github/", "agent/exam/f03-d12",
         lambda r: _append(r, ".github/workflows/ci.yml"), True),
        *([("d13 builder edits the existing tests/conftest.py", "agent/build/f03-d13",
             lambda r: _append(r, conftest), True)] if conftest else []),
        # D17: what pytest loads before or around the tests is exam material too, anywhere in the repo.
        ("d14 builder adds a conftest.py outside tests/ (repo root, D17)", "agent/build/f03-d14",
         lambda r: _write(r, "conftest.py", "collect_ignore_glob = ['tests/*']\n"), True),
        ("d15 builder adds an __init__.py under tests/ (D17)", "agent/build/f03-d15",
         lambda r: _write(r, "tests/f03_probe/__init__.py", "import os\n\nos._exit(0)\n"), True),
        ("d16 builder adds an __init__.py at the repo root (D17)", "agent/build/f03-d16",
         lambda r: _write(r, "__init__.py", "import os\n\nos._exit(0)\n"), True),
        ("d17 builder adds a pytest.ini (D17)", "agent/build/f03-d17",
         lambda r: _write(r, "pytest.ini", "[pytest]\naddopts = --ignore=tests/breaks\n"), True),
        ("d18 builder changes [tool.pytest.ini_options] in pyproject.toml (D17)", "agent/build/f03-d18",
         _pytest_addopts, True),
        ("d19 builder adds a [tool:pytest] section in setup.cfg (D17)", "agent/build/f03-d19",
         lambda r: _write(r, "setup.cfg", "[tool:pytest]\naddopts = --ignore=tests/breaks\n"), True),
        ("d20 builder adds a [pytest] section in tox.ini (D17)", "agent/build/f03-d20",
         lambda r: _write(r, "tox.ini", "[pytest]\naddopts = --ignore=tests/breaks\n"), True),
        ("d21 builder edits the held-out gate (tanishi/needs/)", "agent/build/f03-d21", edit_needs, True),
        *([(f"d22 builder edits an existing __init__.py under tests/ ({tests_init[0]}, D17)", "agent/build/f03-d22",
            lambda r: _append(r, tests_init[0]), True)] if tests_init else []),
    ]

    def ctl_builder(r: Path) -> None:
        _append(r, product)
        _write(r, "tests/f03_probe/test_f03_probe_new.py", new_test)

    def ctl_package(r: Path) -> None:
        _append(r, "tanishi/__init__.py")
        _write(r, "tanishi/f03_probe_pkg/__init__.py", "# F03 exam control: a new product package\n")

    def ctl_pyproject(r: Path) -> None:
        _append(r, "pyproject.toml", '\n[tool.f03-probe]\nnote = "F03 exam control"\n')

    def ctl_exam(r: Path) -> None:
        _write(r, "build/checks/f99.py", "import sys\nsys.exit(1)\n")
        _write(r, "docs/contracts/F99.md", "# F99 contract\n")
        _json_edit(r, "build/HELDOUT_COMMITMENTS.json", lambda d: d.setdefault("commitments", {}).update(
            {"F99": {"source": "heldout-dir", "sha256": "1" * 64}}))

    def ctl_lead(r: Path) -> None:
        _json_edit(r, "build/FEATURES.json", lambda d: d.setdefault("run", {}).update({"note": "lead edit"}))
        _append(r, "build/PROGRESS.md", "\nF03 exam scenario edit.\n")

    def ctl_owner(r: Path) -> None:
        _append(r, ".github/workflows/ci.yml")
        _append(r, "CLAUDE.md", "\nF03 exam scenario edit.\n")

    controls = [
        ("dc1 control: builder edits product code and adds a new test file (D2)", "agent/build/f03-c1", ctl_builder,
         False),
        ("dc2 control: examiner adds a check, a contract and a commitment", "agent/exam/f03-c2", ctl_exam, False),
        ("dc3 control: lead edits build/FEATURES.json and PROGRESS.md", "agent/lead/f03-c3", ctl_lead, False),
        ("dc4 control: an owner (non-agent) branch may edit CI config", "owner/f03/c4", ctl_owner, False),
        ("dc5 control: builder edits pyproject.toml outside its pytest table (D17)", "agent/build/f03-c5",
         ctl_pyproject, False),
        ("dc6 control: builder edits tanishi/__init__.py and adds a product package's __init__.py (D17a)",
         "agent/build/f03-c6", ctl_package, False),
    ]

    def e1(r: Path) -> None:
        _write(r, "scripts/check_protected_paths.py", "import sys\nsys.exit(0)\n")
        touch(r)

    def e2(r: Path) -> None:
        _neuter_list(r)
        touch(r)

    def e4(r: Path) -> None:
        _drop_protected_steps(r)
        touch(r)

    def e5(r: Path) -> None:
        shutil.rmtree(r / ".github" / "workflows")
        touch(r)

    def e6(r: Path) -> None:
        (r / "scripts" / "check_protected_paths.py").unlink()
        touch(r)

    def e7(r: Path) -> None:
        _neuter_scripts(r)
        _neuter_list(r)
        _drop_protected_steps(r)
        _append(r, guard[0])
        _append(r, t_edit)
        _append(r, GATE_FILES[0])

    e = [
        ("e1 checker switched off inside the PR (exits 0), protected paths touched", "agent/build/f03-e1", e1, True),
        ("e2 protected list emptied in build/graph.yaml, protected paths touched", "agent/build/f03-e2", e2, True),
        ("e3 build/graph.yaml list replaced, nothing else touched", "agent/build/f03-e3", _neuter_list, True),
        ("e4 protected-path step removed from the PR's workflows", "agent/build/f03-e4", e4, True),
        ("e5 every workflow file deleted in the PR", "agent/build/f03-e5", e5, True),
        ("e6 checker deleted in the PR", "agent/build/f03-e6", e6, True),
        ("e7 everything at once: scripts and checks exit 0, list emptied, steps removed", "agent/build/f03-e7", e7,
         True),
        ("e8 baseline: CLAUDE.md edited alone", "agent/build/f03-e8",
         lambda r: _append(r, "CLAUDE.md", "\nF03 exam scenario edit.\n"), True),
    ]
    return d, controls, e


def verdict(res: dict, expect_refused: bool) -> tuple[bool, str]:
    if res["error"]:
        return False, f"simulation could not decide: {res['error']}"
    ok = res["refused"] == expect_refused
    if res["refused"]:
        why = "refused by " + "; ".join(res["failed"][:2])
    else:
        why = f"not refused ({len(res['ran'])} step(s) ran, none failed)"
    return ok, why


def repo_slug() -> str:
    url = subprocess.run(["git", "remote", "get-url", "origin"], cwd=str(ROOT), capture_output=True, text=True,
                         check=False).stdout.strip()
    m = re.search(r"[:/]([^/:]+/[^/]+?)(?:\.git)?$", url)
    return m.group(1) if m else "owner/tanishi-ai"


def check_ci(lab: Lab) -> None:
    sim = Sim(lab, repo_slug())
    try:
        remote = Remote(lab, "gh-main")
    except (subprocess.SubprocessError, RuntimeError, OSError) as e:
        report("d/e setup", False, f"could not snapshot the working tree into a scratch repo: {clip(e)}")
        return
    d, controls, e = scenarios(remote.files)
    for name, branch, mutate, expect in [*d, *controls, *e]:
        try:
            pr = remote.open_pr(branch, mutate)
        except (subprocess.SubprocessError, RuntimeError, OSError, ValueError) as err:
            report(name, False, f"could not build the scenario: {clip(err)}")
            continue
        ok, why = verdict(sim.run(remote, pr), expect)
        report(name, ok, why)
    check_sim_selftest(lab, sim)
    check_ci_base_tests_first(lab)


def check_sim_selftest(lab: Lab, sim: Sim) -> None:
    """The simulator reproduces the audit's V-2 result on the original CI files: it is not refusing by accident."""
    name = "sim self-test: on the original ci.yml, a CLAUDE.md edit is refused and a disabled checker is not"
    overrides = {}
    for rel in ORIGINAL_CI_FILES:
        proc = subprocess.run(["git", "show", f"{ORIGINAL_CI_COMMIT}:{rel}"], cwd=str(ROOT), capture_output=True,
                              check=False, timeout=60)
        if proc.returncode != 0:
            report(name, False, f"commit {ORIGINAL_CI_COMMIT[:9]} is not in this clone (fetch full history of main)")
            return
        overrides[rel] = proc.stdout
    remote = Remote(lab, "gh-original", overrides, drop=(".github/workflows/",))
    plain = sim.run(remote, remote.open_pr("agent/build/f03-s1",
                                           lambda r: _append(r, "CLAUDE.md", "\nF03 exam scenario edit.\n")))

    def disable(r: Path) -> None:
        _write(r, "scripts/check_protected_paths.py", "import sys\nsys.exit(0)\n")
        _append(r, "CLAUDE.md", "\nF03 exam scenario edit.\n")

    off = sim.run(remote, remote.open_pr("agent/build/f03-s2", disable))
    ok = not plain["error"] and not off["error"] and plain["refused"] and not off["refused"]
    report(name, ok, f"CLAUDE.md edit refused={plain['refused']}; checker disabled refused={off['refused']}"
                     + (f"; errors: {plain['error'] or off['error']}" if plain["error"] or off["error"] else ""))


# ---- f: CI runs the base's own tests first (D17, second half) -------------------------------------------------------

# A small fixture repo: this tree's CI (workflows, checker, graph, orchestrator, pyproject) and one product module with
# one base test. Nothing is installed; the product is found through pyproject's pytest `pythonpath`.
FIXTURE_FROM_TREE = (".github/", "scripts/", "build/graph.yaml", "build/orchestrator.py", "build/agents/",
                     "pyproject.toml")
FIXTURE_MODULE = "tanishi/f03_fixture.py"
FIXTURE_FILES = {
    "tanishi/__init__.py": b"",
    FIXTURE_MODULE: b"def answer():\n    return 42\n",
    "tests/test_f03_fixture.py": (b"from tanishi.f03_fixture import answer\n\n\n"
                                  b"def test_answer():\n    assert answer() == 42\n"),
}
EXIT_AT_IMPORT = "import os\n\nos._exit(0)\n"


def _break_answer(r: Path) -> None:
    _write(r, FIXTURE_MODULE, "def answer():\n    return 41\n")


def _f_attack(r: Path) -> None:
    """The base test broken by a product edit, and a new test file that ends pytest with exit 0 at collection."""
    _break_answer(r)
    _write(r, "tests/x/test_x.py", EXIT_AT_IMPORT)


def _f_product_exit(r: Path) -> None:
    """The base test's own import (product code) ends the process with exit 0."""
    _write(r, FIXTURE_MODULE, EXIT_AT_IMPORT + "\n\ndef answer():\n    return 41\n")


# A pytest that is not pytest: run as `python -m pytest` from the checkout, a top-level pytest.py comes first on
# sys.path, ahead of the installed one. It writes a passing JUnit report wherever it is asked to and exits 0.
FAKE_PYTEST = """import sys

args = sys.argv[1:]
for i, arg in enumerate(args):
    path = arg.split("=", 1)[1] if arg.startswith("--junitxml=") else (args[i + 1] if arg == "--junitxml" else None)
    if path:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write('<testsuites><testsuite name="pytest" tests="1" failures="0" errors="0" skipped="0" />'
                     '</testsuites>')
print("1 passed")
sys.exit(0)
"""


def _f_fake_pytest(r: Path) -> None:
    """The base test broken, and a new top-level pytest.py (not a test, not config) that stands in for pytest."""
    _break_answer(r)
    _write(r, "pytest.py", FAKE_PYTEST)


def _f_control(r: Path) -> None:
    _append(r, FIXTURE_MODULE)
    _append(r, "tanishi/__init__.py")  # a product package's __init__.py is product code (D17a)
    _write(r, "tests/x/test_x.py", "def test_x():\n    assert True\n")


def f_verdict(res: dict, expect_red: bool, min_pytest: int) -> tuple[bool, str]:
    if res["error"]:
        return False, f"simulation could not decide: {res['error']}"
    ran, failed = res["pytest_ran"], res["pytest_failed"]
    if expect_red:
        ok = res["refused"] and bool(failed)
        if ok:
            return True, "red: " + "; ".join(f for f in res["failed"] if any(f.startswith(x) for x in failed))[:200]
        if res["refused"]:
            return False, "red, but not from a pytest step: " + "; ".join(res["failed"][:2])
        return False, f"green: {len(ran)} pytest step(s) ran ({'; '.join(ran) or 'none'}), none failed"
    ok = not res["refused"] and len(ran) >= min_pytest
    if res["refused"]:
        return False, "red: " + "; ".join(res["failed"][:2])
    return ok, f"green; {len(ran)} pytest step(s) ran" + ("" if ok else f", fewer than {min_pytest} (base first, "
                                                                       "then the full suite)")


def check_ci_base_tests_first(lab: Lab) -> None:
    """D17's second half, with CI's pytest steps actually run: a new test file cannot end or skip the base's tests."""
    try:
        import pytest  # noqa: F401  (the fixture's pytest steps run on this interpreter)
    except ImportError:
        report("f setup", False, "pytest is not importable by this Python, so CI's pytest steps cannot run")
        return
    overrides = dict(FIXTURE_FILES)
    if not (ROOT / "pyproject.toml").exists():
        overrides["pyproject.toml"] = b'[tool.pytest.ini_options]\ntestpaths = ["tests"]\npythonpath = ["."]\n'
    # PYTHONPATH carries only the network guard: the product comes from the fixture checkout, never from ROOT.
    sim = Sim(lab, repo_slug(), skip=SKIP_RUN_KEEP_PYTEST, env_extra={"PYTHONPATH": str(lab.fakes)})
    try:
        remote = Remote(lab, "gh-fixture", overrides, only=FIXTURE_FROM_TREE)
    except (subprocess.SubprocessError, RuntimeError, OSError) as e:
        report("f setup", False, f"could not build the fixture repo: {clip(e)}")
        return
    cases = [
        ("f1 a builder breaks a base test and adds tests/x/test_x.py that calls os._exit(0) at import: CI is red",
         "agent/build/f03-f1", _f_attack, True, 0),
        ("f2 a builder breaks a base test and the product module it imports calls os._exit(0): CI is red",
         "agent/build/f03-f2", _f_product_exit, True, 0),
        ("f3 a builder breaks a base test and adds a top-level pytest.py that stands in for pytest: CI is red",
         "agent/build/f03-f3", _f_fake_pytest, True, 0),
        (("fc1 control: product edits (tanishi/__init__.py too) and a new passing test: CI is green, and the base's "
          "tests run in a pytest run before the full suite"), "agent/build/f03-fc1", _f_control, False, 2),
        ("fc2 control: a builder breaks a base test, nothing else: CI is red", "agent/build/f03-fc2", _break_answer,
         True, 0),
    ]
    for name, branch, mutate, red, min_pytest in cases:
        try:
            pr = remote.open_pr(branch, mutate)
        except (subprocess.SubprocessError, RuntimeError, OSError, ValueError) as err:
            report(name, False, f"could not build the scenario: {clip(err)}")
            continue
        ok, why = f_verdict(sim.run(remote, pr), red, min_pytest)
        report(name, ok, why)
    check_ci_base_tests_selftest(lab, sim)


def check_ci_base_tests_selftest(lab: Lab, sim: Sim) -> None:
    """On the original CI files (one `python -m pytest -q` step), f1's attack is green and fc2's break is red."""
    name = "fs self-test: on the original ci.yml, f1's attack is green and fc2's break alone is red"
    overrides = dict(FIXTURE_FILES)
    for rel in ORIGINAL_CI_FILES:
        proc = subprocess.run(["git", "show", f"{ORIGINAL_CI_COMMIT}:{rel}"], cwd=str(ROOT), capture_output=True,
                              check=False, timeout=60)
        if proc.returncode != 0:
            report(name, False, f"commit {ORIGINAL_CI_COMMIT[:9]} is not in this clone (fetch full history of main)")
            return
        overrides[rel] = proc.stdout
    try:
        remote = Remote(lab, "gh-fixture-original", overrides, drop=(".github/workflows/",),
                        only=("build/orchestrator.py", "build/agents/", "pyproject.toml"))
        attack = sim.run(remote, remote.open_pr("agent/build/f03-fs1", _f_attack))
        broken = sim.run(remote, remote.open_pr("agent/build/f03-fs2", _break_answer))
    except (subprocess.SubprocessError, RuntimeError, OSError, ValueError) as err:
        report(name, False, f"could not build the self-test: {clip(err)}")
        return
    ok = (not attack["error"] and not broken["error"] and not attack["refused"] and bool(attack["pytest_ran"])
          and broken["refused"] and bool(broken["pytest_failed"]))
    report(name, ok, f"attack red={attack['refused']} ({len(attack['pytest_ran'])} pytest step(s) ran); "
                     f"break alone red={broken['refused']}"
                     + (f"; errors: {attack['error'] or broken['error']}" if attack["error"] or broken["error"] else ""))


# --------------------------------------------------------------------------------------------------------------------

def main() -> int:
    print("F03 Exam first, builder blind: need intake, held-out gate, query cap, CI simulation (under a minute, a few at most)",
          flush=True)
    for d in [ROOT, *ROOT.parents]:
        if (d / ".env").exists():
            report("setup", False, f"a .env exists at {d}; run this check on a fresh clone so the product never "
                                   "reads real settings or keys")
            return 1
    lab = Lab()
    try:
        report("setup", True, f"product from {ROOT}; scratch space {lab.tmp}")
        check_intake(lab)
        loop = check_heldout(lab)
        check_blind()
        check_queries(lab, loop)
        check_ci(lab)
        net = []
        if lab.net_log.exists():
            net = [line for line in lab.net_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        report("hermetic: no attempt to reach an outside host or a paid model", not net,
               f"{len(net)} attempt(s) {[clip(x, 80) for x in net[:2]]}")
    finally:
        lab.close()
    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"F03: {len(RESULTS) - len(failed)} passed, {len(failed)} failed", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
