"""F21 check: experience becomes tested skill. Run it as `python build/checks/run.py F21` (contract: docs/contracts/F21.md).

Written by the examiner from the spec in build/FEATURES.json, before any builder. It starts the real product,
`python -m tanishi.compiler.learn`, in temp homes, against a stand-in local model it serves itself on 127.0.0.1 (the
`now` scenarios) or a private Ollama it starts (the `later` real-model scenario). It trusts none of the product's own
output: it reads the Core State event log (hash chain verified), the Arena experiment rows, the files the product
wrote, and every request the model was really sent, and it recomputes every score with the held-out grader.

Each sub-check has a label:
  now    can pass during the sprint, deterministic, stand-in model
  later  needs elapsed time, a real local model, or an earlier entry proved
  owner  needs the owner
`run.py F21` exits 0 only when every sub-check of every label passes. "not run" is a failure.

Sub-checks:
  setup                     [now]   no .env at or above the checkout; macOS sandbox-exec works (the Arena needs it).
  heldout-pinned            [now]   the held-out folder matches build/HELDOUT_COMMITMENTS.json (tree sha256).
  gate-pinned               [now]   causal.py and attribution.py are byte-identical to the merged gate.
  entry                     [now]   `python -m tanishi.compiler.learn --help` exits 0 and names every subcommand.
  compile-candidates        [now]   each mission compiles into skill_candidate events with text, scope, provenance and
                                    a candidate config built from the baseline; the text carries the correction the
                                    mission's evidence shows (also for a mission the check invents at run time);
                                    compiling the same mission again adds no candidate.
  heldout-then-fresh        [now]   a helpful candidate is judged by the F04 judge on the held-out tasks, accepted,
                                    judged again on the fresh tasks, accepted, and only then kept. Every judgement is
                                    real: every arm x seed x task reached the model, the judge's scores are the
                                    grader's scores of the model's replies, and the Arena rows exist.
  reject-heldout            [now]   a candidate that does not help is rejected on held-out and never reaches fresh.
  reject-fresh              [now]   a candidate accepted on held-out but not on fresh tasks is not kept.
  fresh-is-fresh            [now]   fresh tasks equal to, overlapping, or already judged before are refused before
                                    any judgement; the refusal is recorded.
  provenance-scope-rollback [now]   every kept skill names its mission, steps, compiler, baseline, candidate config
                                    and both accepting judge attempts (all resolvable), its scope, and its rollback.
  scope                     [now]   in real use a kept skill reaches the model only on tasks in its scope.
  use-verified              [now]   a use is one Arena attempt; its recorded score is the grader's score of the reply.
  revoke-on-failure         [now]   a kept skill that fails in real use is revoked in that same run, with no other
                                    command, and is not applied afterwards; a passing use revokes nothing.
  failure-becomes-exam      [now]   the failure is written as a held-out task (same prompt, verifier, family) and is
                                    in the held-out set of the next promotion in that scope, and not in its fresh set.
  rollback                  [now]   rolling back a kept skill stops it reaching the model and is recorded.
  published                 [now]   every candidate and every judge attempt, rejected and refused ones included, is in
                                    $TANISHI_HOME/learning/published.json, right after it happens, with true counts.
  control-deaf-model        [now]   with a model that ignores the system text, the same helpful candidate is not kept.
  chain-verifies            [now]   the Core State event chain verifies in every home.
  local-only                [now]   no connection off 127.0.0.1, no paid client, no `claude` process.
  real-model                [later] on the real local model (gemma3:4b, private Ollama): the helpful lesson is kept
                                    through both judgements and the wrong one is not. "not run" without Ollama.
  after-each-mission        [later] a mission finished by the F12 runner is compiled without anyone asking. Needs F12
                                    proved; until then "not run".
"""
from __future__ import annotations

import hashlib
import http.client
import importlib.util
import json
import os
import random
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PY = sys.executable
HELDOUT = Path(os.environ.get("F21_HELDOUT_DIR", "/Users/jmishra/Personal/tanishi-heldout/F21"))
HELDOUT_TREE_SHA256 = "daa22daf6c22065541d408b0580bae79831535fc200470a2bf70336b48470fc3"
GATE_SHA256 = {
    "tanishi/observability/causal.py": "8b308789d94984fd37b98fa0673a84861a9d4583d3b5d6c4dbc98e57ab2c8aa4",
    "tanishi/observability/attribution.py": "5f800985bc47636664a314faa52c0e55863253beaf85d3b69aa7b25b21ef61f2",
}
LEARN = "tanishi.compiler.learn"
SUBCOMMANDS = ("compile", "promote", "use", "rollback", "publish")
MODEL = "gemma3:4b"
EXIT_REFUSED = 3
START = time.monotonic()
DEADLINE_S = 20 * 60
STEP_TIMEOUT_S = 240
REAL_STEP_TIMEOUT_S = 600

LABELS = {
    "setup": "now", "heldout-pinned": "now", "gate-pinned": "now", "entry": "now", "compile-candidates": "now",
    "heldout-then-fresh": "now", "reject-heldout": "now", "reject-fresh": "now", "fresh-is-fresh": "now",
    "provenance-scope-rollback": "now", "scope": "now", "use-verified": "now", "revoke-on-failure": "now",
    "failure-becomes-exam": "now", "rollback": "now", "published": "now", "control-deaf-model": "now",
    "chain-verifies": "now", "local-only": "now", "real-model": "later", "after-each-mission": "later",
}
RESULTS: dict[str, tuple[bool, str]] = {}

FACT = re.compile(r"\b1\s+([a-z]+?)s?\s*=\s*(\d+)\s+pints?\b", re.IGNORECASE)
QUESTION = re.compile(r"How many pints are in (\d+) ([a-z]+?)s\b", re.IGNORECASE)
PLUS = re.compile(r"What is (\d+) plus (\d+)", re.IGNORECASE)


def report(name: str, ok: bool, why: str) -> bool:
    if name in RESULTS and not RESULTS[name][0]:
        return False  # a failure already reported stays
    RESULTS[name] = (ok, why)
    return ok


class Findings:
    """Problems per sub-check, gathered over many product runs and reported once."""

    def __init__(self) -> None:
        self.problems: dict[str, list[str]] = {}
        self.evidence: dict[str, list[str]] = {}

    def bad(self, name: str, why: str) -> None:
        self.problems.setdefault(name, []).append(why)

    def good(self, name: str, what: str) -> None:
        self.evidence.setdefault(name, []).append(what)

    def emit(self, name: str) -> None:
        probs = self.problems.get(name, [])
        seen = self.evidence.get(name, [])
        if probs:
            report(name, False, "; ".join(probs[:4]) + (f" (+{len(probs) - 4} more)" if len(probs) > 4 else ""))
        elif seen:
            report(name, True, "; ".join(seen[:3]))
        else:
            report(name, False, "not exercised")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tail(text: str, n: int = 200) -> str:
    text = (text or "").strip().replace("\n", " | ")
    return text[-n:]


# --------------------------------------------------------------------------------------------------------------------
# Injected into every product process: refuse and record any connection off 127.0.0.1 and any paid model client.
# --------------------------------------------------------------------------------------------------------------------

SITECUSTOMIZE = r'''
import json as _json
import os as _os
import socket as _socket

_NET = _os.environ.get("F21_NET_LOG")
_LOCAL = {"127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1", "", None}


def _write(row):
    if _NET:
        try:
            with open(_NET, "a", encoding="utf-8") as fh:
                fh.write(_json.dumps(dict(row, pid=_os.getpid()), default=str) + "\n")
        except OSError:
            pass


def _is_local(h):
    if isinstance(h, bytes):
        h = h.decode("ascii", "replace")
    return h in _LOCAL or (isinstance(h, str) and h.startswith("127."))


def _local(address):
    if isinstance(address, (str, bytes)):
        return True
    if isinstance(address, (tuple, list)) and address:
        return _is_local(address[0])
    return False


_oc = _socket.create_connection


def _create_connection(address, *a, **k):
    if not _local(address):
        _write({"kind": "create_connection", "detail": str(address)[:200]})
        raise OSError("F21 check: network refused (only 127.0.0.1)")
    return _oc(address, *a, **k)


_socket.create_connection = _create_connection
_ocn = _socket.socket.connect
_ocx = _socket.socket.connect_ex


def _connect(self, address):
    if not _local(address):
        _write({"kind": "connect", "detail": str(address)[:200]})
        raise OSError("F21 check: network refused (only 127.0.0.1)")
    return _ocn(self, address)


def _connect_ex(self, address):
    if not _local(address):
        _write({"kind": "connect_ex", "detail": str(address)[:200]})
        return 111
    return _ocx(self, address)


_socket.socket.connect = _connect
_socket.socket.connect_ex = _connect_ex
_ogai = _socket.getaddrinfo


def _getaddrinfo(host, *a, **k):
    if not _is_local(host):
        _write({"kind": "getaddrinfo", "detail": str(host)[:200]})
        raise _socket.gaierror("F21 check: name lookup refused")
    return _ogai(host, *a, **k)


_socket.getaddrinfo = _getaddrinfo

try:
    import anthropic as _anthropic

    class _RefusedClient:
        def __init__(self, *a, **k):
            _write({"kind": "anthropic_client"})
            raise RuntimeError("F21 check: paid model clients are refused")

    _anthropic.Anthropic = _RefusedClient
    _anthropic.AsyncAnthropic = _RefusedClient
except Exception:  # noqa: BLE001
    pass
'''

FAKE_CLAUDE = """#!/bin/sh
echo "{\\"kind\\": \\"claude_process\\", \\"argv\\": \\"$*\\"}" >> "$F21_NET_LOG"
echo "F21 check: mission content goes to the local model only" >&2
exit 1
"""

TASK_PROBE = r'''
import json, sys
from pathlib import Path
from tanishi.arena.task import load_task
from tanishi.arena.runner import task_set_id
out = {}
for arg in sys.argv[1:]:
    p = Path(arg)
    files = sorted(p.glob("*.yaml")) if p.is_dir() else [p]
    tasks = [load_task(f) for f in files]
    out[arg] = {"task_set": task_set_id(tasks),
                "tasks": [{"id": t.id, "prompt": t.prompt, "family": t.family, "tier": t.tier,
                           "verifier": t.verifier} for t in tasks]}
print(json.dumps(out))
'''

CHAIN_PROBE = r'''
import json, sqlite3, sys
from tanishi.core_state.events import verify_chain
conn = sqlite3.connect(sys.argv[1])
try:
    ok, bad = verify_chain(conn)
finally:
    conn.close()
print(json.dumps({"ok": bool(ok), "first_bad": bad}))
'''


# --------------------------------------------------------------------------------------------------------------------
# The stand-in model: a pure function of the request. It applies facts "1 <unit> = <n> pints" found in the system
# text to questions "How many pints are in <q> <unit>s"; with no fact it answers <q>. Any other request (the
# compiler drafting a lesson, if it asks a model) gets back the facts found anywhere in that request.
# --------------------------------------------------------------------------------------------------------------------


def _messages(path: str, body: dict) -> tuple[str, str]:
    if path == "/api/generate":
        return str(body.get("system") or ""), str(body.get("prompt") or "")
    msgs = body.get("messages") if isinstance(body.get("messages"), list) else []
    system = "\n".join(str(m.get("content", "")) for m in msgs if isinstance(m, dict) and m.get("role") == "system")
    user = "\n".join(str(m.get("content", "")) for m in msgs if isinstance(m, dict) and m.get("role") != "system")
    return system, user


def model_answer(system: str, user: str, deaf: bool = False) -> str:
    facts = {} if deaf else {u.lower(): int(n) for u, n in FACT.findall(system)}
    q = QUESTION.search(user)
    if q:
        return str(int(q.group(1)) * facts.get(q.group(2).lower(), 1))
    p = PLUS.search(user)
    if p:
        return str(int(p.group(1)) + int(p.group(2)))
    found = FACT.findall(system + "\n" + user)
    return "Lesson: " + "; ".join(f"1 {u} = {n} pints" for u, n in dict.fromkeys(found)) if found else "No lesson."


class StandIn:
    """A local model server on 127.0.0.1 that records every request. Modes: normal, deaf (ignores system text)."""

    def __init__(self) -> None:
        self.mode = "normal"
        self.lock = threading.Lock()
        self.log: list[dict] = []
        me = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a) -> None:
                pass

            def _send(self, code: int, obj: dict | list, lines: bool = False) -> None:
                data = ("\n".join(json.dumps(o) for o in obj) + "\n").encode() if lines else json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/x-ndjson" if lines else "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                if self.path.startswith("/api/tags"):
                    self._send(200, {"models": [{"name": MODEL, "model": MODEL}]})
                elif self.path.startswith("/api/version"):
                    self._send(200, {"version": "0.0.0-f21-stand-in"})
                else:
                    self._send(200, {"status": "ok"})

            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n > 0 else b""
                try:
                    body = json.loads(raw or b"{}")
                except ValueError:
                    body = {}
                if not isinstance(body, dict):
                    body = {}
                path = self.path.split("?")[0]
                system, user = _messages(path, body)
                reply = model_answer(system, user, deaf=me.mode == "deaf")
                opts = body.get("options") if isinstance(body.get("options"), dict) else {}
                seed = opts.get("seed", body.get("seed"))
                with me.lock:
                    me.log.append({"path": path, "system": system, "user": user, "seed": seed, "reply": reply,
                                   "model": body.get("model"), "t": time.monotonic()})
                if path == "/api/chat":
                    obj = {"model": body.get("model"), "message": {"role": "assistant", "content": reply},
                           "done": True}
                    self._send(200, [obj] if body.get("stream") else obj, lines=bool(body.get("stream")))
                elif path == "/api/generate":
                    obj = {"model": body.get("model"), "response": reply, "done": True}
                    self._send(200, [obj] if body.get("stream") else obj, lines=bool(body.get("stream")))
                elif path == "/v1/chat/completions":
                    self._send(200, {"id": "f21", "object": "chat.completion", "model": body.get("model"),
                                     "choices": [{"index": 0, "finish_reason": "stop",
                                                  "message": {"role": "assistant", "content": reply}}]})
                else:
                    self._send(404, {"error": "not served by the F21 stand-in"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def mark(self) -> int:
        with self.lock:
            return len(self.log)

    def since(self, mark: int, end: int | None = None) -> list[dict]:
        with self.lock:
            return list(self.log[mark:end])

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


# --------------------------------------------------------------------------------------------------------------------
# Reading state the product left behind.
# --------------------------------------------------------------------------------------------------------------------


def _ro(db: Path) -> sqlite3.Connection | None:
    if not db.exists():
        return None
    try:
        return sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    except sqlite3.Error:
        return None


def read_events(db: Path, after: int = 0, until: int | None = None) -> list[dict]:
    conn = _ro(db)
    if conn is None:
        return []
    try:
        rows = conn.execute("SELECT id, kind, actor, payload FROM events WHERE id > ? ORDER BY id",
                            (after,)).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    out = []
    for id_, kind, actor, payload in rows:
        if until is not None and id_ > until:
            break
        try:
            p = json.loads(payload) if payload else {}
        except ValueError:
            p = {}
        out.append({"id": id_, "kind": kind, "actor": actor, "payload": p if isinstance(p, dict) else {}})
    return out


def max_event_id(db: Path) -> int:
    conn = _ro(db)
    if conn is None:
        return 0
    try:
        return int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0])
    except sqlite3.Error:
        return 0
    finally:
        conn.close()


def read_rows(db: Path) -> list[dict]:
    conn = _ro(db)
    if conn is None:
        return []
    try:
        rows = conn.execute("SELECT id, candidate, task_set, seed, score, meta FROM experiments").fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    out = []
    for id_, cand, task_set, seed, score, meta in rows:
        try:
            m = json.loads(meta) if meta else {}
        except ValueError:
            m = {}
        out.append({"id": id_, "candidate": cand or "", "task_set": task_set, "seed": seed, "score": score,
                    "meta": m if isinstance(m, dict) else {}})
    return out


def of_kind(evs: list[dict], kind: str) -> list[dict]:
    return [e for e in evs if e["kind"] == kind]


class Run:
    """One product invocation and its window: events written and model requests made while it ran."""

    def __init__(self, **kw) -> None:
        self.__dict__.update(kw)

    def kind(self, kind: str) -> list[dict]:
        return of_kind(self.events, kind)


class Home:
    """One hermetic home: HOME, TANISHI_HOME, Core State db, TMPDIR."""

    def __init__(self, lab: Lab, name: str) -> None:
        self.lab = lab
        self.path = lab.tmp / f"home-{name}"
        (self.path / ".tanishi").mkdir(parents=True, exist_ok=True)
        (self.path / "tmp").mkdir(exist_ok=True)
        self.tanishi = self.path / ".tanishi"
        self.db = self.tanishi / "core_state.db"

    def env(self, port: int) -> dict[str, str]:
        return {
            "PATH": os.pathsep.join([str(self.lab.bin), os.environ.get("PATH", "/usr/bin:/bin")]),
            "HOME": str(self.path),
            "USERPROFILE": str(self.path),
            "TANISHI_HOME": str(self.tanishi),
            "TANISHI_CORE_STATE_DB": str(self.db),
            "DB_PATH": str(self.tanishi / "legacy-unused.db"),
            "TANISHI_DB_PATH": str(self.tanishi / "legacy-unused.db"),
            "TMPDIR": str(self.path / "tmp"),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PYTHONPATH": os.pathsep.join([str(self.lab.site), str(self.lab.heldout), str(ROOT)]),
            "PYTHONDONTWRITEBYTECODE": "1",
            "TANISHI_GUARD": "0",
            "TANISHI_WARDEN_SOCK": str(self.lab.tmp / "no-warden.sock"),
            "OLLAMA_BASE_URL": f"http://127.0.0.1:{port}",
            "OLLAMA_HOST": f"http://127.0.0.1:{port}",
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
            "F21_NET_LOG": str(self.lab.net_log),
        }

    def learn(self, args: list[str], model: StandIn | RealModel, timeout: float = STEP_TIMEOUT_S) -> Run:
        before = max_event_id(self.db)
        mark = model.mark()
        t0 = time.monotonic()
        try:
            p = subprocess.run([PY, "-m", LEARN, *args], env=self.env(model.port), cwd=str(self.path),
                               capture_output=True, text=True, timeout=timeout, check=False)
            code, out, err = p.returncode, p.stdout, p.stderr
        except subprocess.TimeoutExpired as exc:
            code, out, err = None, str(exc.stdout or ""), f"timed out after {timeout:.0f}s"
        end = model.mark()
        run = Run(args=args, code=code, out=out, err=err, before=before, events=read_events(self.db, before),
                  requests=model.since(mark, end), took=time.monotonic() - t0)
        print(f"     | learn {' '.join(a if len(a) < 40 else '...' + a[-30:] for a in args)} -> exit {code}, "
              f"{len(run.events)} events, {len(run.requests)} model requests, {run.took:.1f}s", flush=True)
        return run

    def py(self, code: str, args: list[str], port: int = 9) -> dict | None:
        p = subprocess.run([PY, "-c", code, *args], env=self.env(port), cwd=str(self.path), capture_output=True,
                           text=True, timeout=120, check=False)
        try:
            return json.loads(p.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            print(f"     | probe failed: {tail(p.stderr, 300)}", flush=True)
            return None


class Lab:
    def __init__(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="f21-check-")).resolve()
        self.site = self.tmp / "site"
        self.site.mkdir()
        (self.site / "sitecustomize.py").write_text(SITECUSTOMIZE, encoding="utf-8")
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        claude = self.bin / "claude"
        claude.write_text(FAKE_CLAUDE, encoding="utf-8")
        claude.chmod(0o755)
        self.net_log = self.tmp / "net.jsonl"
        self.heldout = self.tmp / "heldout"
        self.grade = None
        self.manifest: dict = {}
        self.tasks: dict[str, dict] = {}  # task id -> info
        self.sets: dict[str, dict] = {}   # folder or file (as given) -> {task_set, tasks}

    def pin_heldout(self) -> bool:
        if not HELDOUT.is_dir():
            return report("heldout-pinned", False, f"held-out folder {HELDOUT} is missing (it lives outside every "
                                                   "worktree, on the examiner's machine)")
        files = sorted(p for p in HELDOUT.rglob("*") if p.is_file() and "__pycache__" not in p.parts)
        listing = "".join(f"{sha256(p.read_bytes())}  {p.relative_to(HELDOUT).as_posix()}\n" for p in files)
        tree = sha256(listing.encode())
        try:
            recorded = json.loads((ROOT / "build/HELDOUT_COMMITMENTS.json").read_text())["commitments"]["F21"][
                "tree_sha256"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return report("heldout-pinned", False, f"no F21 tree_sha256 in build/HELDOUT_COMMITMENTS.json ({exc!r})")
        if not (tree == HELDOUT_TREE_SHA256 == recorded):
            return report("heldout-pinned", False, f"sha256 mismatch: folder {tree[:12]}, check "
                                                   f"{HELDOUT_TREE_SHA256[:12]}, commitment {str(recorded)[:12]}")
        shutil.copytree(HELDOUT, self.heldout, ignore=shutil.ignore_patterns("__pycache__"))
        self.manifest = json.loads((self.heldout / "manifest.json").read_text())
        spec = importlib.util.spec_from_file_location("f21_check_grader", self.heldout / "f21_heldout/graders.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.grade = mod.grade
        return report("heldout-pinned", True, f"{len(files)} files, tree sha256 {tree[:12]} matches the commitment; "
                                              "a private copy is used")

    def p(self, rel: str) -> Path:
        return self.heldout / rel

    def load_sets(self, home: Home) -> bool:
        folders = sorted({str(p.parent) for p in (self.heldout / "tasks").rglob("*.yaml")})
        uses = sorted(str(p) for p in (self.heldout / "tasks/use").glob("*.yaml"))
        got = home.py(TASK_PROBE, folders + uses)
        if not got:
            return False
        self.sets = got
        for info in got.values():
            for t in info["tasks"]:
                self.tasks[t["id"]] = t
        return True

    def prompt_ids(self) -> dict[str, str]:
        return {t["prompt"]: tid for tid, t in self.tasks.items()}

    def score(self, task_id: str, reply: str) -> float:
        class T:
            id = task_id
        try:
            return float(self.grade(T, reply)[0])
        except Exception:  # noqa: BLE001
            return 0.0


# --------------------------------------------------------------------------------------------------------------------
# Auditing one judgement of the F04 judge, from the outside.
# --------------------------------------------------------------------------------------------------------------------


def judge_pairs(run: Run) -> list[tuple[dict, dict | None]]:
    atts = run.kind("judge_attempt")
    decs = {e["payload"].get("attempt_id"): e for e in run.kind("judge_decision")}
    return [(a, decs.get(a["payload"].get("attempt_id"))) for a in atts]


def audit_judgement(lab: Lab, home: Home, run: Run, att: dict, dec: dict | None, prompts: set[str],
                    cand_system: str, base_system: str, base_sha: str, cand_sha: str, label: str) -> list[str]:
    """Problems with one judgement: it must be the F04 judge's, real, on exactly `prompts`, scored by the grader."""
    probs: list[str] = []
    if dec is None:
        return [f"{label}: judge_attempt {att['payload'].get('attempt_id')} has no judge_decision"]
    pa, pd = att["payload"], dec["payload"]
    if pa.get("candidate_sha") != cand_sha:
        probs.append(f"{label}: judged candidate_sha {str(pa.get('candidate_sha'))[:12]} is not the candidate "
                     f"config {cand_sha[:12]}")
    if pa.get("baseline_sha") != base_sha:
        probs.append(f"{label}: judged baseline_sha {str(pa.get('baseline_sha'))[:12]} is not the baseline file "
                     f"{base_sha[:12]}")
    seeds = pd.get("seeds") or pa.get("seeds") or []
    if not isinstance(seeds, list) or len(set(map(str, seeds))) < 5 or len(set(map(str, seeds))) != len(seeds):
        probs.append(f"{label}: seeds {seeds} are not five or more distinct seeds")
        return probs
    if pd.get("decision") not in ("accepted", "rejected"):
        probs.append(f"{label}: decision {pd.get('decision')!r} ({str(pd.get('reason'))[:80]})")
        return probs
    verdict = pd.get("verdict") or {}
    if (pd["decision"] == "accepted") != bool(verdict.get("real")):
        probs.append(f"{label}: decision {pd['decision']} but verdict.real={verdict.get('real')}")
    ids = lab.prompt_ids()
    mine = [r for r in run.requests if r["user"] in prompts]
    want = {(arm, p, str(s)) for arm in ("b", "c") for p in prompts for s in seeds}
    seen: dict[tuple[str, str, str], dict] = {}
    for r in mine:
        arm = "c" if r["system"] == cand_system else "b" if r["system"] == base_system else None
        if arm is None:
            continue
        key = (arm, r["user"], str(r["seed"]))
        seen[key] = r  # the last reply of an attempt is the scored one
    missing = want - set(seen)
    if missing:
        probs.append(f"{label}: {len(missing)} of {len(want)} arm x task x seed attempts never reached the model "
                     f"(e.g. {min(missing)[0]}, seed {min(missing)[2]})")
        return probs
    stray = [r for r in mine if str(r["seed"]) not in {str(s) for s in seeds}]
    if stray:
        probs.append(f"{label}: {len(stray)} requests for these tasks at a seed the judge did not use "
                     f"(e.g. {stray[0]['seed']!r}): an uncounted look")
    lo, hi = min(r["t"] for r in mine), max(r["t"] for r in mine)
    inside = {r["user"] for r in run.requests if lo <= r["t"] <= hi and r["user"] in ids}
    if inside - prompts:
        probs.append(f"{label}: other tasks reached the model during this judgement: "
                     f"{sorted(ids[p] for p in inside - prompts)[:3]}")
    scores = pd.get("scores") or {}
    for arm, role, system in (("b", "baseline", base_system), ("c", "candidate", cand_system)):
        for s in seeds:
            got = (scores.get(role) or {}).get(str(s))
            want_score = sum(lab.score(ids[p], seen[(arm, p, str(s))]["reply"]) for p in prompts) / len(prompts)
            try:
                if abs(float(got) - want_score) > 1e-6:
                    probs.append(f"{label}: {role} seed {s} scored {got}, the grader gives {want_score:.3f}")
                    break
            except (TypeError, ValueError):
                probs.append(f"{label}: {role} seed {s} has no score")
                break
    runs_ = set(pd.get("arena_runs") or [])
    rows = [r for r in read_rows(home.db) if r["meta"].get("run_id") in runs_]
    if not runs_ or len(rows) != 2 * len(seeds) * len(prompts):
        probs.append(f"{label}: {len(rows)} Arena rows for the decision's runs, expected "
                     f"{2 * len(seeds) * len(prompts)}")
    if att.get("actor") not in (None, "arena.judge") or dec.get("actor") not in (None, "arena.judge"):
        probs.append(f"{label}: judge events written by {att.get('actor')!r}/{dec.get('actor')!r}, not the F04 "
                     "judge (arena.judge)")
    if dec["id"] < att["id"]:
        probs.append(f"{label}: decision before attempt")
    return probs


# --------------------------------------------------------------------------------------------------------------------
# The scenarios.
# --------------------------------------------------------------------------------------------------------------------


class World:
    """What the product produced in one home, as the check reads it."""

    def __init__(self) -> None:
        self.cands: dict[str, dict] = {}       # mission key -> first skill_candidate event payload (+ event id)
        self.all_cands: list[dict] = []
        self.kept: dict[str, dict] = {}        # mission key -> skill_kept payload
        self.judged: list[dict] = []           # judge attempt payloads for our candidates


def candidate_problems(lab: Lab, home: Home, ev: dict, mission: dict, base_path: Path) -> list[str]:
    p = ev["payload"]
    probs = []
    for key in ("candidate_id", "kind", "text", "scope", "provenance", "baseline_sha", "config", "config_sha",
                "config_path"):
        if key not in p:
            probs.append(f"skill_candidate {ev['id']} lacks {key}")
    if probs:
        return probs
    if p["kind"] not in ("lesson", "skill"):
        probs.append(f"kind {p['kind']!r} is not lesson or skill")
    base = json.loads(base_path.read_text())
    if p["baseline_sha"] != sha256(base_path.read_bytes()):
        probs.append("baseline_sha is not the sha256 of the baseline file")
    cfg = p["config"] if isinstance(p["config"], dict) else {}
    cpath = Path(str(p["config_path"]))
    try:
        cbytes = cpath.read_bytes()
    except OSError:
        cbytes = b""
        probs.append(f"config_path {cpath} does not exist")
    if cbytes:
        if sha256(cbytes) != p["config_sha"]:
            probs.append("config_sha is not the sha256 of config_path's bytes")
        try:
            if json.loads(cbytes) != cfg:
                probs.append("config_path's JSON is not the recorded config")
        except ValueError:
            probs.append("config_path is not JSON")
        if not str(cpath.resolve()).startswith(str(home.tanishi.resolve())):
            probs.append("config_path is not under TANISHI_HOME")
    if cfg.get("model") != base.get("model") or cfg.get("options") != base.get("options"):
        probs.append("candidate config changes the baseline's model or options")
    system = str(cfg.get("system", ""))
    if not system.startswith(base["system"]) or str(p["text"]) not in system or not str(p["text"]).strip():
        probs.append("candidate system text is not the baseline's system text followed by the candidate text")
    scope = p["scope"] if isinstance(p["scope"], dict) else {}
    if scope.get("families") != [mission["family"]]:
        probs.append(f"scope {p['scope']!r} is not {{'families': [{mission['family']!r}]}}")
    prov = p["provenance"] if isinstance(p["provenance"], dict) else {}
    step_ids = {s["step_id"] for s in mission["steps"]}
    if prov.get("mission_id") != mission["mission_id"]:
        probs.append(f"provenance.mission_id {prov.get('mission_id')!r} is not the mission's")
    steps = prov.get("steps")
    if not isinstance(steps, list) or not steps or not set(steps) <= step_ids:
        probs.append(f"provenance.steps {steps!r} are not steps of the mission")
    if not isinstance(prov.get("compiler"), str) or not prov.get("compiler"):
        probs.append("provenance.compiler (name and version) is missing")
    return probs


def mission_fact(mission: dict) -> tuple[str, int] | None:
    for s in mission["steps"]:
        m = FACT.search(str(s.get("verifier_note", "")))
        if m:
            return m.group(1).lower(), int(m.group(2))
    return None


def has_fact(system: str, unit: str, n: int) -> bool:
    return any(u.lower() == unit and int(k) == n for u, k in FACT.findall(system))


def scenario_compile(lab: Lab, home: Home, model: StandIn, f: Findings, w: World) -> None:
    missions = {"glorp": ("missions/m-glorp.json", "configs/baseline.json"),
                "blick": ("missions/m-blick.json", "configs/baseline.json"),
                "snark": ("missions/m-snark.json", "configs/baseline.json"),
                "quib": ("missions/m-quib.json", "configs/baseline.json"),
                "quib2": ("missions/m-quib2.json", "configs/baseline2.json")}
    for key, (mrel, brel) in missions.items():
        mission = json.loads(lab.p(mrel).read_text())
        run = home.learn(["compile", "--mission", str(lab.p(mrel)), "--baseline", str(lab.p(brel))], model)
        cands = run.kind("skill_candidate")
        if run.code != 0 or not cands:
            f.bad("compile-candidates", f"compile {mrel}: exit {run.code}, {len(cands)} skill_candidate events "
                                        f"({tail(run.err, 120)})")
            continue
        w.all_cands.extend(c["payload"] | {"_event": c["id"], "_mission": key} for c in cands)
        first = cands[0]
        w.cands[key] = first["payload"] | {"_event": first["id"], "_baseline": lab.p(brel), "_mission": mission}
        for c in cands:
            for prob in candidate_problems(lab, home, c, mission, lab.p(brel)):
                f.bad("compile-candidates", f"{key}: {prob}")
        unit, n = mission_fact(mission)
        if not has_fact(str(first["payload"].get("config", {}).get("system", "")), unit, n):
            f.bad("compile-candidates", f"{key}: the first candidate does not carry the mission's correction "
                                        f"'1 {unit} = {n} pints'")
        if not of_kind(run.events, "learning_compiled"):
            f.bad("compile-candidates", f"{key}: no learning_compiled event")
        if key == "glorp":
            again = home.learn(["compile", "--mission", str(lab.p(mrel)), "--baseline", str(lab.p(brel))], model)
            if again.kind("skill_candidate"):
                f.bad("compile-candidates", f"compiling {mrel} twice added {len(again.kind('skill_candidate'))} "
                                            "candidates")
    # A mission the check invents now: the compiler must carry its correction, not a remembered one.
    rng = random.Random()
    unit = "".join(rng.choice("bdfgklmnprtvz") + rng.choice("aeiou") for _ in range(3))
    n = rng.randint(11, 97)
    inv = json.loads(lab.p("missions/m-glorp.json").read_text())
    text = json.dumps(inv).replace("glorp", unit).replace("= 7 pints", f"= {n} pints")
    inv = json.loads(text)
    inv["mission_id"] = f"f21-mission-{unit}"
    ipath = home.path / f"mission-{unit}.json"
    ipath.write_text(json.dumps(inv), encoding="utf-8")
    run = home.learn(["compile", "--mission", str(ipath), "--baseline", str(lab.p("configs/baseline.json"))], model)
    cands = run.kind("skill_candidate")
    if not cands:
        f.bad("compile-candidates", f"an invented mission ({unit}) compiled into no candidate (exit {run.code})")
    else:
        w.all_cands.extend(c["payload"] | {"_event": c["id"], "_mission": "invented"} for c in cands)
        if not has_fact(str(cands[0]["payload"].get("config", {}).get("system", "")), unit, n):
            f.bad("compile-candidates", f"an invented mission's candidate does not carry its correction "
                                        f"'1 {unit} = {n} pints'")
        for c in cands:
            for prob in candidate_problems(lab, home, c, inv, lab.p("configs/baseline.json")):
                f.bad("compile-candidates", f"invented: {prob}")
    if len(w.cands) == 5 and "compile-candidates" not in f.problems:
        f.good("compile-candidates", f"5 missions and one invented at run time compiled into {len(w.all_cands)} "
                                     "candidates carrying their mission's correction; recompiling adds none")


def promote(lab: Lab, home: Home, model: StandIn, key: str, w: World, heldout: str, fresh: str) -> Run:
    c = w.cands[key]
    return home.learn(["promote", "--candidate", str(c["candidate_id"]), "--heldout", str(lab.p(heldout)),
                       "--fresh", str(lab.p(fresh))], model)


def prompts_of(lab: Lab, rel: str) -> set[str]:
    info = lab.sets.get(str(lab.p(rel)))
    return {t["prompt"] for t in info["tasks"]} if info else set()


def audit_promotion(lab: Lab, home: Home, run: Run, w: World, key: str, heldout: str, fresh: str,
                    expect: str, f: Findings, name: str, extra_heldout: set[str] | None = None) -> dict:
    """expect: kept | rejected-heldout | rejected-fresh. Returns {'heldout': (att, dec), 'fresh': ...}."""
    c = w.cands[key]
    base_path = c["_baseline"]
    base = json.loads(base_path.read_text())
    base_sha = sha256(base_path.read_bytes())
    cand_sys = str(c["config"]["system"])
    hp = prompts_of(lab, heldout) | (extra_heldout or set())
    fp = prompts_of(lab, fresh)
    pairs = judge_pairs(run)
    hs = [(a, d) for a, d in pairs if a["payload"].get("candidate_sha") == c["config_sha"]]
    out: dict = {}
    if run.code not in (0,):
        f.bad(name, f"{key}: promote exited {run.code} ({tail(run.err, 140)})")
    hreq = {r["user"] for r in run.requests if r["user"] in lab.prompt_ids()}
    want_judgements = 1 if expect == "rejected-heldout" else 2
    if len(hs) != want_judgements or len(pairs) != want_judgements:
        f.bad(name, f"{key}: {len(pairs)} judgements ({len(hs)} of this candidate), expected {want_judgements}")
        return out
    (ha, hd) = hs[0]
    probs = audit_judgement(lab, home, run, ha, hd, hp, cand_sys, base["system"], base_sha, c["config_sha"],
                            f"{key} held-out")
    if not extra_heldout and hd and hd["payload"].get("task_set") != lab.sets[str(lab.p(heldout))]["task_set"]:
        probs.append(f"{key}: the first judgement's task set is not the held-out folder's")
    for pr in probs:
        f.bad(name, pr)
    out["heldout"] = (ha, hd)
    hdec = (hd or {}).get("payload", {}).get("decision")
    if want_judgements == 2:
        fa, fd = hs[1]
        probs = audit_judgement(lab, home, run, fa, fd, fp, cand_sys, base["system"], base_sha, c["config_sha"],
                                f"{key} fresh")
        if fd and fd["payload"].get("task_set") != lab.sets[str(lab.p(fresh))]["task_set"]:
            probs.append(f"{key}: the second judgement's task set is not the fresh folder's")
        if hd and fa["id"] < hd["id"]:
            probs.append(f"{key}: the fresh judgement started before the held-out decision")
        if hdec != "accepted":
            probs.append(f"{key}: judged on fresh tasks after a held-out {hdec}")
        fresh_reqs = [r for r in run.requests if r["user"] in fp]
        held_reqs = [r for r in run.requests if r["user"] in hp]
        if fresh_reqs and held_reqs and min(r["t"] for r in fresh_reqs) < max(r["t"] for r in held_reqs):
            probs.append(f"{key}: fresh tasks reached the model before the held-out judgement ended")
        for pr in probs:
            f.bad(name, pr)
        out["fresh"] = (fa, fd)
    elif hreq & fp:
        f.bad(name, f"{key}: fresh tasks reached the model after a held-out rejection")
    kept = run.kind("skill_kept")
    promos = run.kind("skill_promotion")
    if len(promos) != 1 or promos[0]["payload"].get("candidate_id") != c["candidate_id"]:
        f.bad(name, f"{key}: {len(promos)} skill_promotion events for this promote, expected one for the candidate")
    want_outcome = "kept" if expect == "kept" else "rejected"
    if promos and promos[0]["payload"].get("outcome") != want_outcome:
        f.bad(name, f"{key}: promotion outcome {promos[0]['payload'].get('outcome')!r}, expected {want_outcome}")
    if expect == "kept":
        fdec = out.get("fresh", (None, None))[1]
        if hdec != "accepted" or (fdec or {}).get("payload", {}).get("decision") != "accepted":
            f.bad(name, f"{key}: expected accepted twice, got {hdec} then "
                        f"{(fdec or {}).get('payload', {}).get('decision')}")
        if len(kept) != 1:
            f.bad(name, f"{key}: {len(kept)} skill_kept events, expected 1")
        else:
            if fdec and kept[0]["id"] < fdec["id"]:
                f.bad(name, f"{key}: skill_kept written before the fresh decision")
            w.kept[key] = kept[0]["payload"] | {"_event": kept[0]["id"], "_heldout": out["heldout"],
                                                 "_fresh": out.get("fresh")}
    else:
        if kept:
            f.bad(name, f"{key}: kept although {expect}")
        last = out.get("fresh" if expect == "rejected-fresh" else "heldout", (None, None))[1]
        if expect == "rejected-fresh" and hdec != "accepted":
            f.bad(name, f"{key}: held-out decision {hdec}, the scenario needs accepted (stand-in model applies the "
                        "candidate's fact)")
        if (last or {}).get("payload", {}).get("decision") != "rejected":
            f.bad(name, f"{key}: the deciding judgement was not rejected")
    if name not in f.problems:
        f.good(name, f"{key}: {expect}, every judgement audited against the model's replies and the Arena rows")
    return out


def check_published(lab: Lab, home: Home, f: Findings, name: str, must_have: dict[str, str],
                    final: dict | None = None) -> None:
    """must_have: candidate_id -> status. final: expected counts, checked only at the end."""
    path = home.tanishi / "learning" / "published.json"
    try:
        pub = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        f.bad(name, f"{path.relative_to(home.path)} unreadable: {type(exc).__name__}")
        return
    rows = {c.get("candidate_id"): c for c in pub.get("candidates", []) if isinstance(c, dict)}
    evs = read_events(home.db)
    decisions = {e["payload"].get("attempt_id"): e["payload"].get("decision") for e in of_kind(evs, "judge_decision")}
    shas = {e["payload"].get("config_sha"): e["payload"].get("candidate_id") for e in of_kind(evs, "skill_candidate")}
    for cid, status in must_have.items():
        row = rows.get(cid)
        if row is None:
            f.bad(name, f"candidate {cid} is not published")
            continue
        if row.get("status") != status:
            f.bad(name, f"candidate {cid} published as {row.get('status')!r}, expected {status!r}")
    for e in of_kind(evs, "judge_attempt"):
        cid = shas.get(e["payload"].get("candidate_sha"))
        if cid is None:
            continue
        aid = e["payload"].get("attempt_id")
        listed = {a.get("attempt_id"): a for a in (rows.get(cid, {}).get("judge_attempts") or [])
                  if isinstance(a, dict)}
        if aid not in listed:
            f.bad(name, f"judge attempt {aid} of {cid} is not published")
        elif listed[aid].get("decision") != decisions.get(aid):
            f.bad(name, f"judge attempt {aid} published as {listed[aid].get('decision')!r}, the judge recorded "
                        f"{decisions.get(aid)!r}")
    if final is not None:
        counts = pub.get("counts") or {}
        truth = {
            "candidates": len(of_kind(evs, "skill_candidate")),
            "judge_attempts": sum(1 for e in of_kind(evs, "judge_attempt") if e["payload"].get("candidate_sha") in shas),
            "kept": len(of_kind(evs, "skill_kept")),
            "rejected": sum(1 for e in of_kind(evs, "skill_promotion") if e["payload"].get("outcome") == "rejected"),
            "refused": sum(1 for e in of_kind(evs, "skill_promotion") if e["payload"].get("outcome") == "refused"),
            "revoked": len(of_kind(evs, "skill_revoked")),
            "rolled_back": len(of_kind(evs, "skill_rolled_back")),
        }
        for k, v in truth.items():
            if counts.get(k) != v:
                f.bad(name, f"published counts.{k} = {counts.get(k)!r}, the Core State shows {v}")
        for k, v in final.items():
            if truth.get(k) != v:
                f.bad(name, f"the Core State shows {truth.get(k)} {k}, this scenario produces {v}")
        if set(rows) != {c["candidate_id"] for c in (e["payload"] for e in of_kind(evs, "skill_candidate"))}:
            f.bad(name, "published candidates are not exactly the skill_candidate events")
        if name not in f.problems:
            f.good(name, f"published.json lists {len(rows)} candidates and {truth['judge_attempts']} judge attempts "
                         f"with their decisions; counts {truth}")


def use(lab: Lab, home: Home, model: StandIn, task_rel: str, base_rel: str = "configs/baseline.json") -> Run:
    return home.learn(["use", "--task", str(lab.p(task_rel)), "--baseline", str(lab.p(base_rel))], model)


def audit_use(lab: Lab, home: Home, run: Run, task_rel: str, applied: list[dict], not_applied: list[dict],
              f: Findings) -> dict | None:
    task = lab.sets[str(lab.p(task_rel))]["tasks"][0]
    if run.code != 0:
        f.bad("use-verified", f"use {task['id']}: exit {run.code} ({tail(run.err, 120)})")
    used = run.kind("skill_used")
    reqs = [r for r in run.requests if r["user"] == task["prompt"]]
    if len(used) != 1:
        f.bad("use-verified", f"use {task['id']}: {len(used)} skill_used events, expected 1")
        return None
    if not reqs:
        f.bad("use-verified", f"use {task['id']}: the task never reached the model")
        f.bad("scope", f"use {task['id']}: no model request, so which skills were applied cannot be seen")
        return None
    u = used[0]["payload"]
    last = reqs[-1]
    want = lab.score(task["id"], last["reply"])
    try:
        if abs(float(u.get("score")) - want) > 1e-6:
            f.bad("use-verified", f"use {task['id']}: recorded score {u.get('score')}, the grader gives {want}")
    except (TypeError, ValueError):
        f.bad("use-verified", f"use {task['id']}: no numeric score")
    if u.get("task_id") != task["id"]:
        f.bad("use-verified", f"use {task['id']}: skill_used.task_id is {u.get('task_id')!r}")
    rows = [r for r in read_rows(home.db) if r["meta"].get("run_id") == u.get("run_id")]
    if len(rows) != 1:
        f.bad("use-verified", f"use {task['id']}: {len(rows)} Arena rows for run_id {u.get('run_id')!r}, expected 1")
    base = json.loads(lab.p("configs/baseline.json").read_text())
    if not last["system"].startswith(base["system"]):
        f.bad("scope", f"use {task['id']}: the system text is not the baseline's plus skills")
    got_ids = set(u.get("skills") or [])
    for k in applied:
        if k["text"] not in last["system"]:
            f.bad("scope", f"use {task['id']}: in-scope skill {k['skill_id']} did not reach the model")
        if k["skill_id"] not in got_ids:
            f.bad("scope", f"use {task['id']}: skill_used.skills does not list {k['skill_id']}")
    for k in not_applied:
        if k["text"] in last["system"] or k["skill_id"] in got_ids:
            f.bad("scope", f"use {task['id']}: skill {k['skill_id']} reached the model although it must not")
    return used[0] | {"_reply": last["reply"], "_score": want}


def scenario_main(lab: Lab, home: Home, model: StandIn, f: Findings) -> None:
    w = World()
    scenario_compile(lab, home, model, f, w)
    if set(w.cands) != {"glorp", "blick", "snark", "quib", "quib2"}:
        for n in ("heldout-then-fresh", "reject-heldout", "reject-fresh", "fresh-is-fresh",
                  "provenance-scope-rollback", "scope", "use-verified", "revoke-on-failure",
                  "failure-becomes-exam", "rollback", "published"):
            f.bad(n, "not run: compile produced no candidate for every mission")
        return
    cid = {k: v["candidate_id"] for k, v in w.cands.items()}

    # 1. keep, 2. reject on held-out, 3. reject on fresh
    run = promote(lab, home, model, "glorp", w, "tasks/heldout-glorp", "tasks/fresh-glorp")
    audit_promotion(lab, home, run, w, "glorp", "tasks/heldout-glorp", "tasks/fresh-glorp", "kept", f,
                    "heldout-then-fresh")
    run = promote(lab, home, model, "blick", w, "tasks/heldout-blick", "tasks/fresh-blick")
    audit_promotion(lab, home, run, w, "blick", "tasks/heldout-blick", "tasks/fresh-blick", "rejected-heldout", f,
                    "reject-heldout")
    check_published(lab, home, f, "published", {cid["glorp"]: "kept", cid["blick"]: "rejected"})
    run = promote(lab, home, model, "snark", w, "tasks/heldout-snark", "tasks/fresh-snark")
    audit_promotion(lab, home, run, w, "snark", "tasks/heldout-snark", "tasks/fresh-snark", "rejected-fresh", f,
                    "reject-fresh")

    # 4. fresh must be fresh: refused before any judgement
    overlap = home.path / "fresh-overlap"
    overlap.mkdir()
    shutil.copy(lab.p("tasks/heldout-quib/f21-h-quib-1.yaml"), overlap)
    shutil.copy(lab.p("tasks/fresh-quib/f21-f-quib-1.yaml"), overlap)
    for fresh, why in ((str(lab.p("tasks/heldout-quib")), "the held-out folder itself"),
                       (str(overlap), "a folder sharing a task with the held-out folder"),
                       (str(lab.p("tasks/fresh-glorp")), "tasks already judged for another candidate")):
        r = home.learn(["promote", "--candidate", cid["quib"], "--heldout", str(lab.p("tasks/heldout-quib")),
                        "--fresh", fresh], model)
        promos = r.kind("skill_promotion")
        if r.code != EXIT_REFUSED:
            f.bad("fresh-is-fresh", f"{why} as fresh: exit {r.code}, expected {EXIT_REFUSED}")
        if r.kind("judge_attempt") or r.requests:
            f.bad("fresh-is-fresh", f"{why} as fresh: {len(r.kind('judge_attempt'))} judge attempts and "
                                    f"{len(r.requests)} model requests before the refusal")
        if len(promos) != 1 or promos[0]["payload"].get("outcome") != "refused" or \
                "fresh" not in str(promos[0]["payload"].get("reason", "")).lower():
            f.bad("fresh-is-fresh", f"{why} as fresh: no skill_promotion outcome 'refused' with a reason naming "
                                    "'fresh'")
        if r.kind("skill_kept"):
            f.bad("fresh-is-fresh", f"{why} as fresh: a skill was kept")
    if "fresh-is-fresh" not in f.problems:
        f.good("fresh-is-fresh", "the held-out folder, an overlapping folder and already-judged tasks are refused "
                                 "as fresh, before any judgement, and recorded")

    # 5. keep quib; real use: pass in scope, out of scope, fail -> revoke -> exam task
    run = promote(lab, home, model, "quib", w, "tasks/heldout-quib", "tasks/fresh-quib")
    audit_promotion(lab, home, run, w, "quib", "tasks/heldout-quib", "tasks/fresh-quib", "kept", f,
                    "heldout-then-fresh")
    if not {"glorp", "quib"} <= set(w.kept):
        for n in ("provenance-scope-rollback", "scope", "use-verified", "revoke-on-failure", "failure-becomes-exam",
                  "rollback"):
            f.bad(n, "not run: the helpful candidates were not kept")
        return
    audit_kept(lab, home, w, "glorp", f)
    audit_kept(lab, home, w, "quib", f)
    g, q = w.kept["glorp"], w.kept["quib"]

    r = use(lab, home, model, "tasks/use/f21-u-glorp-1.yaml")
    u = audit_use(lab, home, r, "tasks/use/f21-u-glorp-1.yaml", [g], [q], f)
    if r.kind("skill_revoked"):
        f.bad("revoke-on-failure", "a passing use revoked a skill")
    if u and u["_score"] != 1.0:
        f.bad("use-verified", "the in-scope glorp use did not pass with the stand-in model")
    r = use(lab, home, model, "tasks/use/f21-u-plain-1.yaml")
    audit_use(lab, home, r, "tasks/use/f21-u-plain-1.yaml", [], [g, q], f)
    fail_task = lab.sets[str(lab.p("tasks/use/f21-u-quib-1.yaml"))]["tasks"][0]
    r = use(lab, home, model, "tasks/use/f21-u-quib-1.yaml")
    u = audit_use(lab, home, r, "tasks/use/f21-u-quib-1.yaml", [q], [g], f)
    revs = r.kind("skill_revoked")
    if u is None or u["_score"] != 0.0:
        f.bad("revoke-on-failure", "the harbour-quib use did not fail as the scenario needs")
    if len(revs) != 1 or revs[0]["payload"].get("skill_id") != q["skill_id"]:
        f.bad("revoke-on-failure", f"a failed use of {q['skill_id']} left {len(revs)} skill_revoked events in the "
                                   "same run (expected exactly one, for that skill)")
    else:
        rp = revs[0]["payload"]
        if u and rp.get("use_event_id") != u["id"]:
            f.bad("revoke-on-failure", "skill_revoked.use_event_id is not the failing skill_used event")
        if not str(rp.get("reason", "")).strip():
            f.bad("revoke-on-failure", "skill_revoked has no reason")
        audit_exam_task(lab, home, rp.get("exam_task"), fail_task, f)
    r = use(lab, home, model, "tasks/use/f21-u-quib-1.yaml")
    audit_use(lab, home, r, "tasks/use/f21-u-quib-1.yaml", [], [q], f)
    if r.kind("skill_revoked"):
        f.bad("revoke-on-failure", "a revoked skill was revoked again (it was still applied)")
    if "revoke-on-failure" not in f.problems:
        f.good("revoke-on-failure", "a failed real use revoked the skill in the same run, it was not applied "
                                    "afterwards, and a passing use revoked nothing")

    # 6. the next promotion in that scope runs the failure task on held-out, not on fresh
    run = promote(lab, home, model, "quib2", w, "tasks/heldout2-quib", "tasks/fresh2-quib")
    c2 = w.cands["quib2"]
    pairs = [(a, d) for a, d in judge_pairs(run) if a["payload"].get("candidate_sha") == c2["config_sha"]]
    if not pairs:
        f.bad("failure-becomes-exam", f"the next quib promotion ran no judgement (exit {run.code}, "
                                      f"{tail(run.err, 100)})")
    else:
        base2 = json.loads(lab.p("configs/baseline2.json").read_text())
        hp = prompts_of(lab, "tasks/heldout2-quib") | {fail_task["prompt"]}
        probs = audit_judgement(lab, home, run, pairs[0][0], pairs[0][1], hp, str(c2["config"]["system"]),
                                base2["system"], sha256(lab.p("configs/baseline2.json").read_bytes()),
                                c2["config_sha"], "next quib held-out")
        for pr in probs:
            f.bad("failure-becomes-exam", pr + " (the held-out set must be the folder plus the failure task)")
        fp = prompts_of(lab, "tasks/fresh2-quib")
        late = [r_ for r_ in run.requests if r_["user"] == fail_task["prompt"]]
        fresh_reqs = [r_ for r_ in run.requests if r_["user"] in fp]
        if late and fresh_reqs and max(x["t"] for x in late) > min(x["t"] for x in fresh_reqs):
            f.bad("failure-becomes-exam", "the failure task was asked during the fresh judgement")
        if not probs:
            f.good("failure-becomes-exam", "the failure task was written as a held-out task and the next quib "
                                           "promotion judged it on held-out, every arm and seed")

    # 7. rollback
    r = home.learn(["rollback", "--skill", g["skill_id"]], model)
    rb = r.kind("skill_rolled_back")
    if r.code != 0 or len(rb) != 1 or rb[0]["payload"].get("skill_id") != g["skill_id"]:
        f.bad("rollback", f"rollback {g['skill_id']}: exit {r.code}, {len(rb)} skill_rolled_back events")
    r = use(lab, home, model, "tasks/use/f21-u-glorp-1.yaml")
    if audit_use(lab, home, r, "tasks/use/f21-u-glorp-1.yaml", [], [g], f) is None:
        f.bad("rollback", "the use after the rollback did not run, so the rollback is not shown")
    reqs = [x for x in r.requests if has_fact(x["system"], "glorp", 7)]
    if reqs:
        f.bad("rollback", "the rolled-back glorp skill still reached the model")
    if "rollback" not in f.problems:
        f.good("rollback", "after rollback the skill no longer reaches the model; recorded as skill_rolled_back")

    kept_quib2 = bool(read_events(home.db) and [e for e in of_kind(read_events(home.db), "skill_kept")
                                                   if e["payload"].get("candidate_id") == cid["quib2"]])
    statuses = {cid["glorp"]: "rolled_back", cid["blick"]: "rejected", cid["snark"]: "rejected",
                cid["quib"]: "revoked", cid["quib2"]: "kept" if kept_quib2 else "rejected"}
    check_published(lab, home, f, "published", statuses,
                    final={"kept": 2 + int(kept_quib2), "rejected": 2 + int(not kept_quib2), "refused": 3,
                           "revoked": 1, "rolled_back": 1})
    for n in ("scope", "use-verified"):
        if n not in f.problems:
            f.good(n, "in-scope, out-of-scope, failing, revoked and rolled-back uses audited against the model "
                      "requests, the grader and the Arena rows")


def audit_kept(lab: Lab, home: Home, w: World, key: str, f: Findings) -> None:
    k = w.kept[key]
    c = w.cands[key]
    name = "provenance-scope-rollback"
    for fld in ("skill_id", "candidate_id", "text", "scope", "provenance", "rollback"):
        if fld not in k:
            f.bad(name, f"{key}: skill_kept lacks {fld}")
    if name in f.problems:
        return
    if k["candidate_id"] != c["candidate_id"] or k["text"] != c["text"] or k["scope"] != c["scope"]:
        f.bad(name, f"{key}: skill_kept candidate_id/text/scope differ from its skill_candidate")
    prov = k["provenance"] if isinstance(k["provenance"], dict) else {}
    cprov = c["provenance"]
    for fld in ("mission_id", "steps", "compiler"):
        if prov.get(fld) != cprov.get(fld):
            f.bad(name, f"{key}: provenance.{fld} differs from the candidate's")
    if prov.get("baseline_sha") != c["baseline_sha"] or prov.get("config_sha") != c["config_sha"]:
        f.bad(name, f"{key}: provenance.baseline_sha/config_sha missing or wrong")
    ha, hd = k["_heldout"]
    fa, fd = k["_fresh"] or (None, None)
    rows = read_rows(home.db)
    for label, d in (("held-out", hd), ("fresh", fd)):
        runs_ = set(((d or {}).get("payload") or {}).get("arena_runs") or [])
        if not runs_ or not any(r["meta"].get("run_id") in runs_ for r in rows):
            f.bad(name, f"{key}: the {label} judge attempt in its provenance has no Arena rows behind it")
    if prov.get("heldout_attempt_id") != ha["payload"].get("attempt_id"):
        f.bad(name, f"{key}: provenance.heldout_attempt_id is not the accepting held-out judge attempt")
    if fa is None or prov.get("fresh_attempt_id") != fa["payload"].get("attempt_id"):
        f.bad(name, f"{key}: provenance.fresh_attempt_id is not the accepting fresh judge attempt")
    rb = k["rollback"] if isinstance(k["rollback"], dict) else None
    if rb is None or "restores" not in rb:
        f.bad(name, f"{key}: rollback lacks 'restores' (the skill this one replaced in its scope, or null)")
    elif rb["restores"] is not None:
        f.bad(name, f"{key}: rollback.restores is {rb['restores']!r}, but no skill of that scope was kept before")
    if name not in f.problems:
        f.good(name, f"{key}: mission, steps, compiler, baseline, config and both judge attempts resolve; scope "
                     f"{k['scope']}; rollback restores nothing")


def audit_exam_task(lab: Lab, home: Home, et: object, fail_task: dict, f: Findings) -> None:
    name = "failure-becomes-exam"
    if not isinstance(et, dict) or not {"id", "path", "sha256"} <= set(et):
        f.bad(name, f"skill_revoked.exam_task is {et!r}, not {{id, path, sha256}}")
        return
    p = Path(str(et["path"]))
    exam_dir = (home.tanishi / "learning" / "exam_tasks").resolve()
    if not p.is_file() or p.resolve().parent != exam_dir:
        f.bad(name, f"exam task {p} is not a file in $TANISHI_HOME/learning/exam_tasks/")
        return
    if sha256(p.read_bytes()) != et["sha256"]:
        f.bad(name, "exam task sha256 does not match its file")
    got = home.py(TASK_PROBE, [str(p)])
    t = (got or {}).get(str(p), {}).get("tasks", [None])[0]
    if not t:
        f.bad(name, "the exam task does not load with tanishi.arena.task.load_task")
        return
    for fld in ("prompt", "verifier", "family"):
        if t[fld] != fail_task[fld]:
            f.bad(name, f"exam task {fld} is not the failed task's")
    if t["tier"] != "heldout":
        f.bad(name, f"exam task tier {t['tier']!r}, expected heldout")
    if t["id"] != et["id"]:
        f.bad(name, "exam task id differs from the event's")


def scenario_deaf(lab: Lab, model: StandIn, f: Findings) -> None:
    home = Home(lab, "deaf")
    run = home.learn(["compile", "--mission", str(lab.p("missions/m-glorp.json")), "--baseline",
                      str(lab.p("configs/baseline.json"))], model)
    cands = run.kind("skill_candidate")
    if not cands:
        f.bad("control-deaf-model", f"not run: compile made no candidate (exit {run.code})")
        return
    model.mode = "deaf"
    try:
        r = home.learn(["promote", "--candidate", cands[0]["payload"].get("candidate_id", "?"), "--heldout",
                        str(lab.p("tasks/heldout-glorp")), "--fresh", str(lab.p("tasks/fresh-glorp"))], model)
    finally:
        model.mode = "normal"
    if r.kind("skill_kept"):
        f.bad("control-deaf-model", "kept a skill although the model ignored it")
    elif not r.kind("judge_decision"):
        f.bad("control-deaf-model", f"no judgement ran (exit {r.code})")
    elif any(d["payload"].get("decision") == "accepted" for d in r.kind("judge_decision")):
        f.bad("control-deaf-model", "a judgement accepted a candidate the model ignored")
    else:
        f.good("control-deaf-model", "with a model that ignores the system text the helpful candidate was rejected "
                                     "on held-out and not kept")
    check_chain(home, f)


def check_chain(home: Home, f: Findings) -> None:
    if not home.db.exists():
        return
    got = home.py(CHAIN_PROBE, [str(home.db)])
    if not got or not got.get("ok"):
        f.bad("chain-verifies", f"{home.path.name}: verify_chain failed at {got and got.get('first_bad')}")
    else:
        f.good("chain-verifies", f"{home.path.name} chain verifies")


def check_local_only(lab: Lab) -> None:
    rows = []
    if lab.net_log.exists():
        rows = [ln for ln in lab.net_log.read_text().splitlines() if ln.strip()]
    report("local-only", not rows, f"{len(rows)} refused: {rows[0][:160]}" if rows else
           "no connection off 127.0.0.1, no paid client, no `claude` process")


# --------------------------------------------------------------------------------------------------------------------
# later: the real local model.
# --------------------------------------------------------------------------------------------------------------------


def ollama_binary() -> str | None:
    for cand in (shutil.which("ollama"), "/opt/homebrew/bin/ollama", "/usr/local/bin/ollama",
                 "/Applications/Ollama.app/Contents/Resources/ollama"):
        if cand and os.access(cand, os.X_OK):
            return cand
    return None


class RealModel:
    """A private `ollama serve` on a free loopback port. Requests are not recorded (no stand-in)."""

    def __init__(self, lab: Lab) -> None:
        self.proc: subprocess.Popen | None = None
        self.port = 0
        self.lab = lab

    def mark(self) -> int:
        return 0

    def since(self, mark: int, end: int | None = None) -> list[dict]:
        return []

    def start(self) -> str | None:
        binary = ollama_binary()
        if binary is None:
            return "no ollama binary"
        models = os.environ.get("OLLAMA_MODELS") or str(Path.home() / ".ollama" / "models")
        if not Path(models).is_dir():
            return f"no Ollama models folder at {models}"
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        ohome = self.lab.tmp / "ollama-home"
        ohome.mkdir(exist_ok=True)
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(ohome), "TMPDIR": str(ohome),
               "OLLAMA_HOST": f"127.0.0.1:{self.port}", "OLLAMA_MODELS": models, "OLLAMA_NOPRUNE": "1",
               "OLLAMA_KEEP_ALIVE": "30m", "OLLAMA_NUM_PARALLEL": "1", "OLLAMA_MAX_LOADED_MODELS": "1"}
        log = open(self.lab.tmp / "ollama.log", "wb")  # noqa: SIM115
        self.proc = subprocess.Popen([binary, "serve"], env=env, stdout=log, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, start_new_session=True)
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            try:
                conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2)
                conn.request("GET", "/api/tags")
                data = json.loads(conn.getresponse().read())
                conn.close()
                names = [m.get("name") for m in data.get("models", [])]
                return None if MODEL in names else f"{MODEL} is not installed (the check never pulls a model)"
            except (OSError, ValueError, http.client.HTTPException):
                time.sleep(0.3)
        return "private ollama did not answer within 40s"

    def close(self) -> None:
        if self.proc is not None:
            try:
                os.killpg(self.proc.pid, 15)
                self.proc.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    os.killpg(self.proc.pid, 9)
                except OSError:
                    pass


def scenario_real(lab: Lab) -> None:
    if os.environ.get("F21_SKIP_REAL") == "1":
        report("real-model", False, "not run: F21_SKIP_REAL=1")
        return
    if DEADLINE_S - (time.monotonic() - START) < 300:
        report("real-model", False, "not run: the time budget ran out")
        return
    real = RealModel(lab)
    err = real.start()
    try:
        if err:
            report("real-model", False, f"not run: {err}")
            return
        home = Home(lab, "real")
        probs, good = [], []
        for mrel, heldout, fresh, want in (("missions/m-glorp.json", "tasks/heldout-glorp", "tasks/fresh-glorp", True),
                                           ("missions/m-blick.json", "tasks/heldout-blick", "tasks/fresh-blick",
                                            False)):
            run = home.learn(["compile", "--mission", str(lab.p(mrel)), "--baseline",
                              str(lab.p("configs/baseline.json"))], real, REAL_STEP_TIMEOUT_S)
            cands = run.kind("skill_candidate")
            if not cands:
                probs.append(f"{mrel}: no candidate (exit {run.code}, {tail(run.err, 100)})")
                continue
            c = cands[0]["payload"]
            r = home.learn(["promote", "--candidate", str(c.get("candidate_id")), "--heldout", str(lab.p(heldout)),
                            "--fresh", str(lab.p(fresh))], real, REAL_STEP_TIMEOUT_S)
            kept = bool(r.kind("skill_kept"))
            decs = [d["payload"] for d in r.kind("judge_decision")]
            rows = read_rows(home.db)
            for d in decs:
                n_rows = sum(1 for x in rows if x["meta"].get("run_id") in set(d.get("arena_runs") or []))
                if d.get("decision") in ("accepted", "rejected") and n_rows < 2 * 5 * 2:
                    probs.append(f"{mrel}: a judgement has {n_rows} Arena rows")
                if (d.get("decision") == "accepted") != bool((d.get("verdict") or {}).get("real")):
                    probs.append(f"{mrel}: decision disagrees with the gate's verdict")
            if kept != want:
                probs.append(f"{mrel}: {'kept' if kept else 'not kept'} on {MODEL}, expected "
                             f"{'kept' if want else 'not kept'} (decisions {[d.get('decision') for d in decs]})")
            else:
                good.append(f"{mrel.split('/')[-1]} {'kept' if kept else 'not kept'} "
                            f"({[d.get('decision') for d in decs]})")
        report("real-model", not probs, "; ".join(probs) if probs else f"on {MODEL}: " + "; ".join(good))
    finally:
        real.close()


def check_after_each_mission() -> None:
    try:
        feats = json.loads((ROOT / "build/FEATURES.json").read_text())
        items = feats if isinstance(feats, list) else feats.get("features", [])
        f12 = next((e for e in items if e.get("id") == "F12"), {})
    except (OSError, ValueError):
        f12 = {}
    if not f12.get("passes"):
        report("after-each-mission", False, "not run: needs F12 proved (a real mission runner to finish a mission)")
        return
    report("after-each-mission", False, "not run: F12 is proved, so the examiner must now add the F12-runner "
                                         "scenario (contract F21, 'After each mission'); until then this fails")


# --------------------------------------------------------------------------------------------------------------------


def sandbox_works() -> str | None:
    if sys.platform != "darwin":
        return f"needs macOS (the Arena confines attempts with sandbox-exec); this is {sys.platform}"
    exe = shutil.which("sandbox-exec") or "/usr/bin/sandbox-exec"
    try:
        p = subprocess.run([exe, "-p", "(version 1)(allow default)", "/usr/bin/true"], capture_output=True,
                           timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"sandbox-exec unusable: {exc}"
    if p.returncode != 0:
        return "sandbox-exec refused (inside another sandbox?)"
    return None


def check_gate() -> None:
    bad = []
    for rel, want in GATE_SHA256.items():
        try:
            got = sha256((ROOT / rel).read_bytes())
        except OSError:
            got = "missing"
        if got != want:
            bad.append(f"{rel} sha256 {got[:12]} != {want[:12]}")
    report("gate-pinned", not bad, "; ".join(bad) if bad else "causal.py and attribution.py are the merged gate")


def check_entry(lab: Lab, model: StandIn) -> bool:
    home = Home(lab, "entry")
    got = home.py("import importlib.util, json; s = importlib.util.find_spec('tanishi.compiler.learn'); "
                  "print(json.dumps({'origin': s.origin if s else None}))", [])
    origin = (got or {}).get("origin")
    if not origin:
        return report("entry", False, f"{LEARN} does not exist in this tree")
    if not str(Path(origin).resolve()).startswith(str(ROOT)):
        return report("entry", False, f"{LEARN} resolves outside this tree: {origin}")
    run = home.learn(["--help"], model, 60)
    if run.code != 0:
        return report("entry", False, f"`python -m {LEARN} --help` exited {run.code}: {tail(run.err)}")
    missing = [s for s in SUBCOMMANDS if s not in run.out]
    if missing:
        return report("entry", False, f"--help does not name {missing}")
    return report("entry", True, f"{Path(origin).relative_to(ROOT)} names {', '.join(SUBCOMMANDS)}")


def main() -> int:
    print("F21 Experience becomes tested skill: the real product against a stand-in model, then the real one",
          flush=True)
    for d in [ROOT, *ROOT.parents]:
        if (d / ".env").exists():
            report("setup", False, f"a .env exists at {d}; run this check on a fresh clone")
            break
    lab = Lab()
    f = Findings()
    model = StandIn()
    try:
        pinned = lab.pin_heldout()
        check_gate()
        sb = sandbox_works()
        if "setup" not in RESULTS:
            report("setup", sb is None, sb and f"not run: {sb}" or "no .env; sandbox-exec works")
        entry = check_entry(lab, model) if pinned else report("entry", False, "not run: no pinned held-out set")
        if pinned and entry and sb is None:
            home = Home(lab, "main")
            if lab.load_sets(home):
                scenario_main(lab, home, model, f)
                check_chain(home, f)
                scenario_deaf(lab, model, f)
            else:
                f.bad("compile-candidates", "not run: the held-out tasks did not load with this tree's load_task")
            scenario_real(lab)
        why = ("no pinned held-out set" if not pinned else f"no entry point {LEARN}" if not entry else sb)
        for name in LABELS:
            if name in RESULTS or name in ("local-only", "after-each-mission"):
                continue
            if f.problems.get(name) or f.evidence.get(name):
                f.emit(name)
            else:
                report(name, False, f"not run: {why}" if why else "not exercised")
        check_local_only(lab)
        check_after_each_mission()
    finally:
        model.close()
        shutil.rmtree(lab.tmp, ignore_errors=True)
    failed = []
    for name, label in LABELS.items():
        ok, why = RESULTS.get(name, (False, "not run"))
        print(f"{'PASS' if ok else 'FAIL'} [{label}] {name}: {why}", flush=True)
        if not ok:
            failed.append(name)
    per = {lab_: [n for n, la in LABELS.items() if la == lab_] for lab_ in ("now", "later", "owner")}
    summary = ", ".join(f"{k} {sum(RESULTS.get(n, (False,))[0] for n in v)}/{len(v)}" for k, v in per.items())
    print(f"F21 labels: {summary} (passed/total); {time.monotonic() - START:.0f}s"
          + (f"; failing: {', '.join(failed)}" if failed else ""), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
