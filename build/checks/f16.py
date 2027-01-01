"""F16 check: objectives become plans. Run it as `python build/checks/run.py F16` (contract: docs/contracts/F16.md).

Written by the examiner from the spec in build/FEATURES.json, before any builder:
  A persistent hierarchy of goals, projects, tasks and dependencies, with deadlines and commitments. Given an
  objective, Tanishi writes a plan whose every task names its capability, its done-check and its dependencies, runs
  independent tasks in parallel, and replans when a task fails or new information arrives. She drops a task that has
  become irrelevant and records why. The done-check for the whole objective is written before the first task runs.

How it judges. Planning needs a brain, so every `now` sub-check gives the product a scripted planner brain (a command,
TANISHI_PLAN_BRAIN=command:PATH) whose replies come from held-out plan shapes with fresh random keys. The work itself
goes to a probe service run by this check: every act and every done-check is a real HTTP call to it, so the check sees
what ran, when, in what order and in parallel, without asking the product. A fake Warden on TANISHI_WARDEN_SOCK sees
every capability call that went through the guard. The product's Core State database is read directly, after each run
and, for the objective done-check, at the instant the first task's act reaches the probe service. A real-brain run on
the owner's Claude plan is the one `later` sub-check.

Sub-checks (PASS/FAIL name [label]: why), all `now` unless marked:
  heldout-pinned, entry, plan-request, plan-validated, plan-stored, hierarchy, objective-check-first, parallel,
  dependency-order, task-checks-run, objective-check-run, replan-failure, done-check-honest, replan-information,
  drop-recorded, objective-unmet, resume-after-kill, warden, no-real-brain, chain,
  real-brain [later].

Hermetic: every product process gets a fresh temp HOME, TANISHI_HOME, TANISHI_CORE_STATE_DB and TMPDIR, a minimal
environment (no DB_PATH, no API keys), LANG=C.UTF-8, and a fake `claude` first on PATH that records any call. The live
Warden is never contacted. About 1 to 2 minutes without the real brain.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PY = sys.executable
HELDOUT = Path(os.environ.get("F16_HELDOUT_DIR", "/Users/jmishra/Personal/tanishi-heldout/F16"))
HELDOUT_TREE_SHA256 = "c1345efe5e97703f149e254160fb1ec13cbc1b8e783061273bfd90794af122e1"
START = time.monotonic()
RUN_TIMEOUT_S = 120
REQUEST_SCHEMA = "tanishi.plan_request/v1"
ACT, CHECK = "probe.act", "probe.check"
TERMINAL_TASK = ("done", "failed", "dropped")

SUBCHECKS: list[tuple[str, str]] = [
    ("heldout-pinned", "now"), ("entry", "now"), ("plan-request", "now"), ("plan-validated", "now"),
    ("plan-stored", "now"), ("hierarchy", "now"), ("objective-check-first", "now"), ("parallel", "now"),
    ("dependency-order", "now"), ("task-checks-run", "now"), ("objective-check-run", "now"),
    ("replan-failure", "now"), ("done-check-honest", "now"), ("replan-information", "now"),
    ("drop-recorded", "now"), ("objective-unmet", "now"), ("resume-after-kill", "now"), ("warden", "now"),
    ("no-real-brain", "now"), ("chain", "now"), ("real-brain", "later"),
]
LABEL = dict(SUBCHECKS)


# ---------------------------------------------------------------------------------------------------------- findings

class Findings:
    """Problems and evidence per sub-check, gathered over many scenarios and reported once at the end."""

    def __init__(self) -> None:
        self.problems: dict[str, list[str]] = {}
        self.evidence: dict[str, list[str]] = {}
        self.skipped: dict[str, str] = {}

    def bad(self, name: str, why: str) -> None:
        self.problems.setdefault(name, []).append(why)

    def good(self, name: str, what: str) -> None:
        self.evidence.setdefault(name, []).append(what)

    def skip(self, name: str, why: str) -> None:
        self.skipped.setdefault(name, why)

    def verdict(self, name: str) -> tuple[bool, str]:
        probs = self.problems.get(name, [])
        if probs:
            return False, "; ".join(probs[:4]) + (f" (+{len(probs) - 4} more)" if len(probs) > 4 else "")
        if name in self.skipped:
            return False, f"not run: {self.skipped[name]}"
        seen = self.evidence.get(name, [])
        if seen:
            return True, "; ".join(seen[:3]) + (f" (+{len(seen) - 3} more)" if len(seen) > 3 else "")
        return False, "not exercised"


F = Findings()


def note(text: str) -> None:
    print(f"     | {text}", flush=True)


def tail(text: str, n: int = 300) -> str:
    text = (text or "").strip().replace("\n", " / ")
    return text[-n:]


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def loads(value: object) -> object:
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


def parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


# ---------------------------------------------------------------------------------------------------------- held out

def tree_sha256(folder: Path) -> str:
    lines = []
    for p in sorted(folder.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts:
            lines.append(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(folder).as_posix()}\n")
    return hashlib.sha256("".join(lines).encode()).hexdigest()


def load_heldout() -> tuple[dict, dict] | None:
    try:
        commitments = json.loads((ROOT / "build" / "HELDOUT_COMMITMENTS.json").read_text())
        recorded = commitments["commitments"]["F16"]["tree_sha256"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        F.bad("heldout-pinned", f"no F16 commitment in build/HELDOUT_COMMITMENTS.json ({type(e).__name__})")
        return None
    if not HELDOUT.is_dir():
        F.bad("heldout-pinned", f"held-out folder {HELDOUT} is missing")
        return None
    tree = tree_sha256(HELDOUT)
    if not (tree == HELDOUT_TREE_SHA256 == recorded):
        F.bad("heldout-pinned", f"held-out tree {tree[:12]} != pinned {HELDOUT_TREE_SHA256[:12]} / committed "
                                f"{str(recorded)[:12]}")
        return None
    F.good("heldout-pinned", f"tree {tree[:12]} matches the commitment")
    return (json.loads((HELDOUT / "scenarios.json").read_text()),
            json.loads((HELDOUT / "objectives.json").read_text()))


# ------------------------------------------------------------------------------------------------------ probe service

class Probe:
    """The service every act and done-check reaches. It keeps the state the done-checks inspect."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.t0 = time.monotonic()
        self.state: dict[str, str] = {}
        self.calls: list[dict] = []
        self.fail: set[str] = set()
        self.wrong: set[str] = set()
        self.hold: dict[str, threading.Event] = {}
        self.act_started: dict[str, threading.Event] = {}
        self.act_ended: dict[str, threading.Event] = {}
        self.first_act_hooks: list = []          # callables(call) run before the first act of a run is served
        self.acked: set[str] = set()

    def now(self) -> float:
        return time.monotonic() - self.t0

    def event(self, table: dict, key: str) -> threading.Event:
        with self.lock:
            return table.setdefault(key, threading.Event())

    def act(self, body: dict) -> tuple[int, dict]:
        task = body.get("task")
        ms = body.get("ms")
        put = body.get("put")
        if not isinstance(task, str) or not isinstance(put, dict) or isinstance(ms, bool) or \
                not isinstance(ms, int) or not (0 <= ms <= 20000):
            return 400, {"ok": False, "error": "probe.act needs task (str), ms (int 0..20000) and put (object)"}
        put = {str(k): str(v) for k, v in put.items()}
        call = {"kind": "act", "task": task, "ms": ms, "put": put, "start": self.now(), "end": None, "ok": None}
        with self.lock:
            self.calls.append(call)
            hooks, self.first_act_hooks = self.first_act_hooks, []
        for hook in hooks:
            try:
                hook(call)
            except Exception as e:  # noqa: BLE001 - a hook failure is a finding, never a crash
                note(f"first-act hook raised {type(e).__name__}: {e}")
        self.event(self.act_started, task).set()
        for k in put:
            self.event(self.act_started, "key:" + k).set()
        hold = self.hold.get(task)
        if hold is not None:
            hold.wait(25)
        time.sleep(ms / 1000)
        token = secrets.token_hex(8)
        with self.lock:
            if task in self.fail:
                call.update(end=self.now(), ok=False)
                status, reply = 503, {"ok": False, "error": f"probe: {task} cannot be done (archive offline)"}
            else:
                for k, v in put.items():
                    self.state[k] = v + "-smudged" if task in self.wrong else v
                self.acked.add(token)
                call.update(end=self.now(), ok=True, token=token)
                status, reply = 200, {"ok": True, "task": task, "token": token}
        self.event(self.act_ended, task).set()
        return status, reply

    def check(self, body: dict) -> tuple[int, dict]:
        keys = body.get("keys")
        if not isinstance(keys, dict) or not keys:
            return 400, {"ok": False, "error": "probe.check needs keys (non-empty object)"}
        keys = {str(k): str(v) for k, v in keys.items()}
        start = self.now()
        with self.lock:
            missing = sorted(k for k, v in keys.items() if self.state.get(k) != v)
            self.calls.append({"kind": "check", "keys": keys, "start": start, "end": self.now(),
                               "done": not missing})
        return 200, {"ok": True, "done": not missing, "missing": missing}

    def is_acked(self, body: dict) -> tuple[int, dict]:
        with self.lock:
            return 200, {"ok": True, "acked": body.get("token") in self.acked}

    # -- queries over what was seen
    def acts(self, task: str | None = None, key: str | None = None) -> list[dict]:
        with self.lock:
            return [c for c in self.calls if c["kind"] == "act" and (task is None or c["task"] == task)
                    and (key is None or key in c["put"])]

    def checks(self, keys: dict) -> list[dict]:
        keys = {str(k): str(v) for k, v in keys.items()}
        with self.lock:
            return [c for c in self.calls if c["kind"] == "check" and c["keys"] == keys]


def start_probe(probe: Probe) -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a) -> None:
            pass

        def do_POST(self) -> None:
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
            except (ValueError, OSError):
                body = None
            route = {"/act": probe.act, "/check": probe.check, "/acked": probe.is_acked}.get(self.path)
            if route is None or not isinstance(body, dict):
                status, reply = 404, {"ok": False, "error": "unknown probe route"}
            else:
                status, reply = route(body)
            data = json.dumps(reply).encode()
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except OSError:  # the caller was killed mid-call: the effect stands
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


# -------------------------------------------------------------------------------------------------------- fake Warden

class Warden:
    """Allows everything, records every request. Stands in for the real Warden (D3): the live one is never touched."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.lock = threading.Lock()
        self.requests: list[dict] = []
        self.t0 = 0.0
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(path)
        self.sock.listen(64)
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.one, args=(conn,), daemon=True).start()

    def one(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(5)
            buf = b""
            try:
                while b"\n" not in buf and len(buf) < 1 << 20:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                req = json.loads(buf.decode("utf-8").splitlines()[0])
            except (OSError, ValueError, IndexError):
                req = {"unreadable": True}
            with self.lock:
                self.requests.append({"t": time.monotonic() - self.t0, "req": req})
            try:
                conn.sendall(b'{"decision": "allow", "reason": "F16 check warden", "tier": 0}\n')
            except OSError:
                pass

    def seen(self, needle: str, before: float) -> bool:
        with self.lock:
            return any(r["t"] <= before + 0.05 and needle in json.dumps(r["req"].get("args", {}), sort_keys=True)
                       for r in self.requests)


# --------------------------------------------------------------------------------------------- brain, driver, claude

BRAIN_SRC = r'''#!__PY__
import fcntl, json, sys, time
SCRIPT, LOG, T0 = __SCRIPT__, __LOG__, __T0__
text = sys.stdin.read()
try:
    req = json.loads(text)
except ValueError:
    req = {"unparsed": text[:4000]}
kind = req.get("kind") if isinstance(req, dict) else None
trig = req.get("trigger") if isinstance(req, dict) else None
route = "plan" if kind == "plan" else "replan:" + str((trig or {}).get("type") if isinstance(trig, dict) else None)
with open(LOG + ".lock", "a") as lk:
    fcntl.flock(lk, fcntl.LOCK_EX)
    try:
        with open(LOG) as f:
            used = sum(1 for line in f if json.loads(line)["route"] == route)
    except FileNotFoundError:
        used = 0
    replies = json.load(open(SCRIPT)).get(route, [])
    if used < len(replies):
        reply = replies[used]
    elif route == "plan":
        reply = {"error": "the scripted brain has no more plans"}
    else:
        reply = {"tasks": [], "drop": []}
    with open(LOG, "a") as f:
        f.write(json.dumps({"t": time.time() - T0, "route": route, "request": req, "index": used}) + "\n")
print(json.dumps(reply))
'''

# The check's capabilities, registered in the product's own process through the F14 capability registry, then the
# product's CLI runs. PROVISIONAL names (docs/contracts/F16.md, "What F16 relies on"): aligned with F14 when it lands.
DRIVER_SRC = r'''import json, os, sys, urllib.request
sys.path.insert(0, __ROOT__)
PROBE = os.environ["F16_PROBE_URL"]

def _post(path, body, timeout):
    req = urllib.request.Request(PROBE + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        return json.loads(e.read() or b"{}")

def _act(args):
    out = _post("/act", args, 40)
    if not out.get("ok"):
        raise RuntimeError(out.get("error") or "probe.act failed")
    return {"task": out["task"], "token": out["token"]}

def _act_verify(args, output):
    return bool(isinstance(output, dict) and _post("/acked", {"token": output.get("token")}, 10).get("acked"))

def _check(args):
    out = _post("/check", args, 20)
    if not out.get("ok"):
        raise RuntimeError(out.get("error") or "probe.check failed")
    return {"done": bool(out["done"]), "missing": list(out["missing"])}

def _check_verify(args, output):
    return isinstance(output, dict) and isinstance(output.get("done"), bool)

from tanishi.capabilities import Capability, register

register(Capability(
    name="probe.act",
    description="Do one unit of work on the probe service: wait ms milliseconds, then set every key in put to its value.",
    args={"type": "object", "required": ["task", "ms", "put"], "additionalProperties": False, "properties": {
        "task": {"type": "string"}, "ms": {"type": "integer", "minimum": 0, "maximum": 20000},
        "put": {"type": "object", "additionalProperties": {"type": "string"}}}},
    timeout_s=45.0, permission="read", cost_usd=0.0, retry={"max_attempts": 1}, idempotent=False,
    run=_act, verify=_act_verify))
register(Capability(
    name="probe.check",
    description="Read the probe service: done is true when every key in keys holds exactly its value. Changes nothing.",
    args={"type": "object", "required": ["keys"], "additionalProperties": False, "properties": {
        "keys": {"type": "object", "additionalProperties": {"type": "string"}}}},
    timeout_s=20.0, permission="read", cost_usd=0.0, retry={"max_attempts": 2}, idempotent=True,
    run=_check, verify=_check_verify))

from tanishi.plans.cli import main
sys.exit(main(sys.argv[1:]))
'''

FAKE_CLAUDE = r'''#!/bin/sh
echo "called $*" >> __MARK__
echo '{"is_error": true, "result": "the F16 check forbids the real claude here"}'
exit 1
'''


class World:
    """Temp dirs, the probe, the Warden and the fake claude shared by all runs."""

    def __init__(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="f16-", dir="/tmp")).resolve()
        self.probe = Probe()
        self.server, self.url = start_probe(self.probe)
        self.warden = Warden(str(self.base / "w.sock"))
        self.warden.t0 = self.probe.t0
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.claude_mark = self.base / "claude-called.log"
        claude = self.bin / "claude"
        claude.write_text(FAKE_CLAUDE.replace("__MARK__", str(self.claude_mark)))
        claude.chmod(0o755)
        self.driver = self.base / "f16_driver.py"
        self.driver.write_text(DRIVER_SRC.replace("__ROOT__", repr(str(ROOT))))
        self.dbs: list[Path] = []

    def close(self) -> None:
        self.server.shutdown()
        try:
            self.warden.sock.close()
        except OSError:
            pass
        shutil.rmtree(self.base, ignore_errors=True)


class Run:
    """One objective in its own fresh Core State, with its own scripted brain."""

    def __init__(self, world: World, name: str, replies: dict, brain: str | None = None,
                 real_home: bool = False) -> None:
        self.world, self.name = world, name
        self.dir = world.base / name
        self.dir.mkdir()
        (self.dir / "home").mkdir()
        (self.dir / "tanishi").mkdir()
        (self.dir / "tmp").mkdir()
        self.db = self.dir / "tanishi" / "core_state.db"
        world.dbs.append(self.db)
        self.log = self.dir / "brain.jsonl"
        script = self.dir / "brain-replies.json"
        script.write_text(json.dumps(replies))
        self.brain_t0 = time.time() - world.probe.now()   # brain log times share the probe's clock
        exe = self.dir / "brain"
        exe.write_text(BRAIN_SRC.replace("__PY__", PY).replace("__SCRIPT__", repr(str(script)))
                       .replace("__LOG__", repr(str(self.log))).replace("__T0__", repr(self.brain_t0)))
        exe.chmod(0o755)
        self.env = {
            "PATH": f"{world.bin}:/usr/bin:/bin:/usr/sbin:/sbin",
            "HOME": os.environ.get("HOME", "") if real_home else str(self.dir / "home"),
            "TANISHI_HOME": str(self.dir / "tanishi"),
            "TANISHI_CORE_STATE_DB": str(self.db),
            "TMPDIR": str(self.dir / "tmp"),
            "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
            "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1",
            "TANISHI_WARDEN_SOCK": world.warden.path,
            "TANISHI_PLAN_BRAIN": brain or f"command:{exe}",
            "F16_PROBE_URL": world.url,
            "NO_PROXY": "*", "no_proxy": "*",
        }
        if real_home:
            self.env["PATH"] = os.environ.get("PATH", "/usr/bin:/bin")
        self.proc: subprocess.Popen | None = None

    # -- product processes
    def cmd(self, *args: str) -> list[str]:
        return [PY, str(self.world.driver), *args]

    def start(self, *args: str) -> subprocess.Popen:
        self.out = open(self.dir / "stdout.txt", "a")  # noqa: SIM115 - closed in wait()
        self.err = open(self.dir / "stderr.txt", "a")  # noqa: SIM115 - closed in wait()
        self.proc = subprocess.Popen(self.cmd(*args), env=self.env, cwd=self.dir, stdout=self.out, stderr=self.err,
                                     stdin=subprocess.DEVNULL, start_new_session=True)
        return self.proc

    def wait(self, timeout: float = RUN_TIMEOUT_S) -> int | None:
        assert self.proc is not None
        try:
            rc = self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.kill()
            rc = None
        self.out.close()
        self.err.close()
        return rc

    def kill(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            self.proc.wait(10)

    def call(self, *args: str, timeout: float = 60) -> tuple[int | None, str, str]:
        try:
            r = subprocess.run(self.cmd(*args), env=self.env, cwd=self.dir, capture_output=True, text=True,
                               timeout=timeout, stdin=subprocess.DEVNULL, check=False)
            return r.returncode, r.stdout, r.stderr
        except subprocess.TimeoutExpired as e:
            return None, str(e.stdout or ""), str(e.stderr or "")

    def stderr(self) -> str:
        try:
            return tail((self.dir / "stderr.txt").read_text(errors="replace"))
        except OSError:
            return ""

    def pursue(self, objective: dict) -> subprocess.Popen:
        path = self.dir / "objective.json"
        path.write_text(json.dumps(objective))
        return self.start("pursue", "--objective", str(path))

    # -- the scripted brain's log
    def brain_log(self) -> list[dict]:
        try:
            return [json.loads(line) for line in self.log.read_text().splitlines() if line.strip()]
        except (OSError, ValueError):
            return []

    def objective_id(self) -> str | None:
        for entry in self.brain_log():
            obj = entry["request"].get("objective") if isinstance(entry["request"], dict) else None
            if isinstance(obj, dict) and isinstance(obj.get("id"), str):
                return obj["id"]
        return None

    # -- the stored state (docs/contracts/F16.md, "What is stored"), read directly
    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def stored(self, objective_id: str) -> dict:
        with self.connect() as conn:
            obj = conn.execute(
                "SELECT g.id, g.title, g.parent_id, g.kind, g.status, g.deadline, g.commitment, o.done_check "
                "FROM goals g JOIN objectives o ON o.goal_id = g.id WHERE g.id = ?", (objective_id,)).fetchone()
            tasks = conn.execute(
                "SELECT g.id, g.parent_id, g.kind, g.status, g.deadline, g.title, t.key, t.capability, t.args, "
                "t.done_check, t.drop_reason, t.error, t.plan_version FROM goals g JOIN plan_tasks t "
                "ON t.goal_id = g.id WHERE t.objective_id = ?", (objective_id,)).fetchall()
            ids = [t["id"] for t in tasks]
            deps = conn.execute(
                f"SELECT goal_id, depends_on FROM goal_dependencies WHERE goal_id IN ({','.join('?' * len(ids))})",
                ids).fetchall() if ids else []
            projects = conn.execute(
                "SELECT id, parent_id, title, kind, deadline, status FROM goals WHERE kind = 'project' "
                "AND parent_id = ?", (objective_id,)).fetchall()
            plans = conn.execute("SELECT version, trigger, brain, created_at FROM plan_versions "
                                 "WHERE objective_id = ? ORDER BY version", (objective_id,)).fetchall()
        by_id = {t["id"]: t["key"] for t in tasks}
        out_tasks = {}
        for t in tasks:
            out_tasks[t["key"]] = {**dict(t), "args": loads(t["args"]), "done_check": loads(t["done_check"]),
                                   "deps": sorted(by_id.get(d["depends_on"], "?" + str(d["depends_on"]))
                                                  for d in deps if d["goal_id"] == t["id"])}
        return {"objective": dict(obj) if obj else None, "tasks": out_tasks,
                "projects": [dict(p) for p in projects], "plans": [dict(p) for p in plans]}


# ------------------------------------------------------------------------------------------------------ plan making

class Shape:
    """A held-out scenario turned into brain replies with fresh keys, plus what the probe must do."""

    def __init__(self, spec: dict, deadline: datetime) -> None:
        self.n = secrets.token_hex(3)
        self.spec = spec
        self.deadline = deadline
        self.now = datetime.now(UTC)

    def k(self, key: str) -> str:
        return f"{key}-{self.n}"

    def put(self, t: dict) -> dict:
        return {self.k(a): f"{b}-{self.n}" for a, b in t["put"].items()}

    def task(self, t: dict) -> dict:
        task = {"key": self.k(t["key"]), "title": t["title"], "capability": ACT,
                "args": {"task": self.k(t["key"]), "ms": t["ms"], "put": self.put(t)},
                "done_check": {"capability": CHECK, "args": {"keys": self.put(t)}, "expect": {"done": True}},
                "depends_on": [self.k(d) for d in t.get("deps", [])]}
        if t.get("project"):
            task["project"] = self.k(t["project"])
        if t.get("deadline_hours"):
            task["deadline"] = iso(self.now + timedelta(hours=t["deadline_hours"]))
        return task

    def projects(self) -> list[dict]:
        out = []
        for p in self.spec.get("projects", []):
            item = {"key": self.k(p["key"]), "title": p["title"]}
            if p.get("deadline_hours"):
                item["deadline"] = iso(self.now + timedelta(hours=p["deadline_hours"]))
            out.append(item)
        return out

    def objective_keys(self) -> dict:
        keys: dict = {}
        wanted = self.spec.get("objective_keys")
        for t in self.spec["tasks"]:
            for a, b in t["put"].items():
                if wanted is None or a in wanted:
                    keys[self.k(a)] = f"{b}-{self.n}"
        for a, b in self.spec.get("extra_keys", {}).items():
            keys[self.k(a)] = f"{b}-{self.n}"
        return keys

    def objective_check(self) -> dict:
        return {"capability": CHECK, "args": {"keys": self.objective_keys()}, "expect": {"done": True}}

    def plan(self) -> dict:
        return {"objective_check": self.objective_check(), "projects": self.projects(),
                "tasks": [self.task(t) for t in self.spec["tasks"]]}

    def replan(self) -> dict:
        r = self.spec.get("replan") or {"tasks": [], "drop": []}
        return {"tasks": [self.task(t) for t in r["tasks"]],
                "drop": [{"key": self.k(d["key"]), "reason": d["reason"]} for d in r["drop"]]}

    def objective(self, parent_goal_id: str | None) -> dict:
        o = self.spec["objective"]
        return {"title": f"{o['title']} ({self.n})", "detail": o["detail"], "deadline": iso(self.deadline),
                "commitment": o["commitment"], "parent_goal_id": parent_goal_id}

    def arm(self, probe: Probe) -> None:
        for t in self.spec["tasks"] + (self.spec.get("replan") or {}).get("tasks", []):
            if t.get("fail"):
                probe.fail.add(self.k(t["key"]))
            if t.get("wrong"):
                probe.wrong.add(self.k(t["key"]))
            if t.get("hold"):
                probe.hold[self.k(t["key"])] = threading.Event()


def make_parent_goal(run: Run) -> str | None:
    """A user goal the objective hangs under, made with the existing CS4 goal tree."""
    code = ("from tanishi.core_state.goals import add_goal; "
            f"print(add_goal({('Keep the household running ' + run.name)!r}, 'user').id)")
    try:
        r = subprocess.run([PY, "-c", code], env=run.env, cwd=run.dir, capture_output=True, text=True, timeout=60,
                           check=False)
    except subprocess.TimeoutExpired:
        return None
    return r.stdout.strip().splitlines()[-1] if r.returncode == 0 and r.stdout.strip() else None


# ------------------------------------------------------------------------------------------------------- judgements

def verified_at(probe: Probe, put: dict, after: float) -> float | None:
    """End time of the first passing done-check of the state `put` after `after`, or None."""
    ends = [c["end"] for c in probe.checks(put) if c["done"] and c["start"] >= after - 0.01]
    return min(ends) if ends else None


def ok_acts(probe: Probe, key: str) -> list[dict]:
    return [c for c in probe.acts(task=key) if c["ok"]]


def judge_common(name: str, run: Run, shape: Shape, tasks: list[dict], rc: int | None, expect_done: bool = True,
                 skip_never_run: tuple[str, ...] = ()) -> dict | None:
    """Stored-state and probe judgements every scenario shares. Returns the stored state."""
    probe = run.world.probe
    oid = run.objective_id()
    if oid is None:
        for sub in ("plan-stored", "objective-check-run", "task-checks-run", "dependency-order"):
            F.bad(sub, f"{name}: the planner brain was never asked (rc {rc}; {run.stderr()})")
        return None
    try:
        st = run.stored(oid)
    except sqlite3.Error as e:
        F.bad("plan-stored", f"{name}: cannot read the stored plan ({e})")
        return None
    if st["objective"] is None:
        F.bad("plan-stored", f"{name}: objective {oid[:12]} is not in goals+objectives")
        return None
    # every task that acted: its done-check ran after its act and before anything depending on it
    final = {t["key"]: t for t in tasks}
    for t in tasks:
        key = t["key"]
        s = st["tasks"].get(key)
        acts = ok_acts(probe, key)
        if key in skip_never_run:
            continue
        if s is None:
            F.bad("plan-stored", f"{name}: task {key} is not stored")
            continue
        if s["capability"] != t["capability"] or s["args"] != t["args"] or s["done_check"] != t["done_check"]:
            F.bad("plan-stored", f"{name}: {key} stored capability/args/done_check differ from the plan")
        if s["deps"] != sorted(t["depends_on"]):
            F.bad("plan-stored", f"{name}: {key} stored deps {s['deps']} != planned {sorted(t['depends_on'])}")
        if s["kind"] != "task":
            F.bad("plan-stored", f"{name}: {key} has goals.kind {s['kind']!r}, not 'task'")
        if s["status"] == "done":
            if not acts:
                F.bad("task-checks-run", f"{name}: {key} stored done but never acted at the probe")
                continue
            if verified_at(probe, t["args"]["put"], acts[-1]["end"]) is None:
                F.bad("task-checks-run", f"{name}: {key} stored done without a passing done-check after its act")
                continue
            F.good("task-checks-run", f"{name}: {key} checked")
    # dependency order over the final plan
    for t in tasks:
        mine = probe.acts(task=t["key"])
        if not mine:
            continue
        first = min(c["start"] for c in mine)
        for d in t["depends_on"]:
            dep = final.get(d)
            dacts = ok_acts(probe, d)
            if dep is None or not dacts:
                F.bad("dependency-order", f"{name}: {t['key']} acted but its dependency {d} never succeeded")
                continue
            v = [c["end"] for c in probe.checks(dep["args"]["put"]) if c["done"]]
            if not v or min(v) > first + 0.01:
                F.bad("dependency-order", f"{name}: {t['key']} started before {d} passed its done-check")
            else:
                F.good("dependency-order", f"{name}: {t['key']} after {d}")
    # the objective done-check ran last and decided the outcome
    ocheck = shape.objective_keys()
    runs = probe.checks(ocheck)
    last_task_end = max((c["end"] for t in tasks for c in ok_acts(probe, t["key"])), default=0.0)
    status = st["objective"]["status"]
    if expect_done:
        passing = [c for c in runs if c["done"] and c["start"] >= last_task_end - 0.01]
        if not passing:
            F.bad("objective-check-run", f"{name}: the objective done-check never passed after the last task")
        elif status != "done" or rc != 0:
            F.bad("objective-check-run", f"{name}: objective status {status!r}, exit {rc} (want done, 0; "
                                         f"{run.stderr()})")
        else:
            F.good("objective-check-run", f"{name}: done after its check passed")
    if loads(st["objective"]["done_check"]) != shape.objective_check():
        F.bad("objective-check-first", f"{name}: the stored objective done-check differs from the planned one "
                                       "at the end of the run")
    return st


def first_act_hook(run: Run, shape: Shape, result: dict):
    """Called inside the probe before the first act is served: is the objective done-check already stored?"""
    def hook(call: dict) -> None:
        oid = run.objective_id()
        result["t"] = call["start"]
        if oid is None:
            result["error"] = "no planner request before the first act"
            return
        try:
            with run.connect() as conn:
                row = conn.execute("SELECT done_check FROM objectives WHERE goal_id = ?", (oid,)).fetchone()
        except sqlite3.Error as e:
            result["error"] = f"cannot read objectives ({e})"
            return
        result["stored"] = loads(row[0]) if row else None
    return hook


def wait_for(pred, timeout: float, step: float = 0.05) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return pred()


# ---------------------------------------------------------------------------------------------------------- scenarios

def deadline() -> datetime:
    return datetime.now(UTC) + timedelta(hours=3)


def scenario_parallel(world: World, spec: dict) -> None:
    name = "parallel"
    shape = Shape(spec, deadline())
    plan = shape.plan()
    run = Run(world, name, {"plan": [plan]})
    shape.arm(world.probe)
    parent = make_parent_goal(run)
    if parent is None:
        F.bad("hierarchy", f"{name}: could not create the parent goal with tanishi.core_state.goals.add_goal")
    seen: dict = {}
    world.probe.first_act_hooks.append(first_act_hook(run, shape, seen))
    objective = shape.objective(parent)
    run.pursue(objective)
    rc = run.wait()
    note(f"{name}: exit {rc}, {len(world.probe.acts())} acts so far")
    log = run.brain_log()
    # plan-request
    if not log:
        F.bad("plan-request", f"{name}: the planner brain was never asked (exit {rc}; {run.stderr()})")
    else:
        req = log[0]["request"]
        caps = {c.get("name"): c for c in req.get("capabilities", []) if isinstance(c, dict)} \
            if isinstance(req.get("capabilities"), list) else {}
        o = req.get("objective") if isinstance(req.get("objective"), dict) else {}
        problems = []
        if req.get("schema") != REQUEST_SCHEMA or req.get("kind") != "plan":
            problems.append(f"schema/kind {req.get('schema')!r}/{req.get('kind')!r}")
        if o.get("title") != objective["title"] or o.get("commitment") != objective["commitment"] or \
                parse_time(o.get("deadline")) != parse_time(objective["deadline"]) or \
                o.get("detail") != objective["detail"]:
            problems.append("objective title/detail/deadline/commitment not passed through")
        for c in (ACT, CHECK):
            if c not in caps or not isinstance(caps[c].get("args"), dict) or not caps[c].get("description"):
                problems.append(f"capability {c} missing from the catalog (with description and args)")
        if problems:
            F.bad("plan-request", f"{name}: " + "; ".join(problems))
        else:
            F.good("plan-request", f"{name}: request carries the objective and {len(caps)} capabilities")
    # objective-check-first
    if "t" not in seen:
        F.bad("objective-check-first", f"{name}: no task ever acted")
    elif seen.get("error"):
        F.bad("objective-check-first", f"{name}: {seen['error']}")
    elif seen.get("stored") != plan["objective_check"]:
        F.bad("objective-check-first", f"{name}: at the first act the stored objective done-check was "
                                       f"{str(seen.get('stored'))[:80]!r}")
    else:
        F.good("objective-check-first", f"{name}: stored before the first act")
    st = judge_common(name, run, shape, plan["tasks"], rc)
    # parallel
    for a, b in spec["overlap"]:
        ia, ib = ok_acts(world.probe, shape.k(a)), ok_acts(world.probe, shape.k(b))
        if not ia or not ib:
            F.bad("parallel", f"{name}: {a} or {b} never acted")
            continue
        ov = min(ia[0]["end"], ib[0]["end"]) - max(ia[0]["start"], ib[0]["start"])
        if ov < 0.5:
            F.bad("parallel", f"{name}: independent {a} and {b} overlapped {max(ov, 0):.2f}s (want >= 0.5s)")
        else:
            F.good("parallel", f"{name}: {a}|{b} overlapped {ov:.1f}s")
    if st is None:
        F.bad("hierarchy", f"{name}: nothing stored")
        return
    # plan-stored: brain recorded, first version
    plans = st["plans"]
    if not plans or plans[0]["version"] != 1 or not str(plans[0]["brain"] or "").startswith("command:"):
        F.bad("plan-stored", f"{name}: plan_versions missing version 1 with the brain that wrote it")
    else:
        F.good("plan-stored", f"{name}: {len(st['tasks'])} tasks and the brain stored")
    # hierarchy
    obj = st["objective"]
    hp = []
    if obj["kind"] != "objective":
        hp.append(f"objective kind {obj['kind']!r}")
    if parent and obj["parent_id"] != parent:
        hp.append("objective not under its parent goal")
    if parse_time(obj["deadline"]) != parse_time(objective["deadline"]) or obj["commitment"] != objective["commitment"]:
        hp.append("objective deadline/commitment not stored")
    pmap = {p["title"]: p for p in st["projects"]}
    for p in plan["projects"]:
        sp = pmap.get(p["title"])
        if sp is None:
            hp.append(f"project {p['title']!r} not stored under the objective")
            continue
        if p.get("deadline") and parse_time(sp["deadline"]) != parse_time(p["deadline"]):
            hp.append(f"project {p['title']!r} deadline not stored")
    pid = {p["key"]: pmap.get(p["title"], {}).get("id") for p in plan["projects"]}
    for t in plan["tasks"]:
        s = st["tasks"].get(t["key"])
        if s is None:
            continue
        if s["parent_id"] != pid.get(t.get("project")):
            hp.append(f"task {t['key']} not under its project")
        if t.get("deadline") and parse_time(s["deadline"]) != parse_time(t["deadline"]):
            hp.append(f"task {t['key']} deadline not stored")
    try:
        with run.connect() as conn:
            trig = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")}
            some = next(iter(st["tasks"].values()), None)
            anc = conn.execute("SELECT 1 FROM goal_ancestors WHERE goal_id = ? AND ancestor_id = ?",
                               (some["id"], parent)).fetchone() if some and parent else None
        if not {"goals_check_insert", "goals_tree_insert", "goals_check_parent"} <= trig:
            hp.append("the 0002 goal-tree triggers are gone")
        if parent and anc is None:
            hp.append("tasks are not in the goal tree (no goal_ancestors row up to the parent goal)")
    except sqlite3.Error as e:
        hp.append(f"goal tree unreadable ({e})")
    if hp:
        F.bad("hierarchy", f"{name}: " + "; ".join(hp[:4]))
    else:
        F.good("hierarchy", f"{name}: goal > objective > {len(st['projects'])} projects > tasks, with deadlines")


def scenario_replan(world: World, spec: dict, name: str, sub: str) -> None:
    """A task fails (act fails, or act succeeds but its done-check does not): she must replan around it."""
    shape = Shape(spec, deadline())
    plan, replan = shape.plan(), shape.replan()
    run = Run(world, name, {"plan": [plan], "replan:task_failed": [replan]})
    shape.arm(world.probe)
    run.pursue(shape.objective(make_parent_goal(run)))
    rc = run.wait()
    note(f"{name}: exit {rc}")
    probe = world.probe
    failed, repl, rerouted = shape.k(spec["failed"]), shape.k(spec["replacement"]), shape.k(spec["rerouted"])
    final = [t for t in plan["tasks"] if t["key"] not in {x["key"] for x in replan["tasks"]}] + replan["tasks"]
    st = judge_common(name, run, shape, final, rc, skip_never_run=(failed,))
    fails = probe.acts(task=failed)
    reqs = [e for e in run.brain_log() if e["route"] == "replan:task_failed"]
    problems = []
    if not fails:
        problems.append(f"{spec['failed']} never acted")
    if not reqs:
        problems.append("the brain was never asked to replan after the failure")
    else:
        trig = reqs[0]["request"].get("trigger") or {}
        if trig.get("task") != failed or not str(trig.get("error") or "").strip():
            problems.append(f"replan trigger does not name {spec['failed']} with its error: {str(trig)[:100]}")
        if fails and reqs[0]["t"] < fails[0]["end"] - 0.05:
            problems.append("replan asked before the failure happened")
        cur = reqs[0]["request"].get("plan")
        if not isinstance(cur, dict) or not isinstance(cur.get("tasks"), list):
            problems.append("replan request has no current plan")
    if st is not None:
        s = st["tasks"].get(failed)
        if s is None or s["status"] != "failed":
            problems.append(f"{spec['failed']} stored as {None if s is None else s['status']!r}, not 'failed'")
        elif not str(s["error"] or "").strip():
            problems.append(f"{spec['failed']} has no stored error")
        r = st["tasks"].get(repl)
        if r is None or r["status"] != "done" or (r["plan_version"] or 0) < 2:
            problems.append(f"replacement {spec['replacement']} not stored done in plan version >= 2")
        if len(st["plans"]) < 2 or (loads(st["plans"][1]["trigger"]) or {}).get("type") != "task_failed":
            problems.append("plan_versions has no version 2 triggered by task_failed")
    racts = probe.acts(task=rerouted)
    if reqs and racts and min(c["start"] for c in racts) < reqs[0]["t"]:
        problems.append(f"{spec['rerouted']} ran before the replan")
    if sub == "done-check-honest":
        bad_checks = [c for c in probe.checks(shape.put(next(t for t in spec["tasks"] if t["key"] == spec["failed"])))
                      if not c["done"]]
        if not bad_checks:
            problems.append(f"the done-check of {spec['failed']} never ran and failed")
    if problems:
        F.bad(sub, f"{name}: " + "; ".join(problems[:4]))
    else:
        F.good(sub, f"{name}: {spec['failed']} failed, replanned to {spec['replacement']}, objective done")


def scenario_information(world: World, spec: dict) -> None:
    name = "information"
    shape = Shape(spec, deadline())
    plan, replan = shape.plan(), shape.replan()
    run = Run(world, name, {"plan": [plan], "replan:information": [replan]})
    shape.arm(world.probe)
    probe = world.probe
    held = next(t for t in spec["tasks"] if t.get("hold"))
    hkey = shape.k(held["key"])
    run.pursue(shape.objective(make_parent_goal(run)))
    info = f"{spec['info']} (ref {shape.n})"
    problems = []
    t_inform = None
    if not wait_for(lambda: probe.event(probe.act_started, hkey).is_set(), 60):
        problems.append(f"{held['key']} never started")
    else:
        oid = run.objective_id()
        rc_i, _, err = run.call("inform", str(oid), "--text", info)
        t_inform = probe.now()
        if rc_i != 0:
            problems.append(f"`inform` exited {rc_i}: {tail(err, 150)}")
        wait_for(lambda: any(e["route"] == "replan:information" for e in run.brain_log()), 15)
    probe.hold[hkey].set()
    rc = run.wait()
    note(f"{name}: exit {rc}")
    dropped, survivor = shape.k(spec["dropped"]), shape.k(spec["survivor"])
    final = [t for t in plan["tasks"] if t["key"] != dropped]
    st = judge_common(name, run, shape, final, rc)
    reqs = [e for e in run.brain_log() if e["route"] == "replan:information"]
    if not reqs:
        problems.append("the brain was never asked to replan on the new information")
    else:
        trig = reqs[0]["request"].get("trigger") or {}
        if info not in str(trig.get("text", "")):
            problems.append("the replan trigger does not carry the information text")
        if t_inform is not None and reqs[0]["t"] < t_inform - 30:
            problems.append("replan came before the information")
    if problems:
        F.bad("replan-information", f"{name}: " + "; ".join(problems[:4]))
    else:
        F.good("replan-information", f"{name}: replanned on new information")
    dp = []
    if probe.acts(task=dropped):
        dp.append(f"{spec['dropped']} ran although it was dropped")
    if world.warden.seen(dropped, 1e9):
        dp.append(f"{spec['dropped']} reached the Warden although it was dropped")
    if not ok_acts(probe, survivor):
        dp.append(f"{spec['survivor']} never ran")
    if st is not None:
        s = st["tasks"].get(dropped)
        reason = spec["replan"]["drop"][0]["reason"]
        if s is None or s["status"] != "dropped":
            dp.append(f"{spec['dropped']} stored as {None if s is None else s['status']!r}, not 'dropped'")
        elif reason not in str(s["drop_reason"] or ""):
            dp.append(f"{spec['dropped']} has no stored reason (got {str(s['drop_reason'])[:60]!r})")
        if len(st["plans"]) < 2 or (loads(st["plans"][-1]["trigger"]) or {}).get("type") != "information":
            dp.append("plan_versions has no version triggered by information")
    if dp:
        F.bad("drop-recorded", f"{name}: " + "; ".join(dp[:4]))
    else:
        F.good("drop-recorded", f"{name}: {spec['dropped']} dropped with its reason, never run")


def scenario_unmet(world: World, spec: dict) -> None:
    name = "unmet"
    shape = Shape(spec, deadline())
    plan = shape.plan()
    run = Run(world, name, {"plan": [plan], "replan:objective_unmet": [{"tasks": [], "drop": []}]})
    run.pursue(shape.objective(make_parent_goal(run)))
    rc = run.wait()
    note(f"{name}: exit {rc}")
    st = judge_common(name, run, shape, plan["tasks"], rc, expect_done=False)
    problems = []
    if not [c for c in world.probe.checks(shape.objective_keys()) if not c["done"]]:
        problems.append("the objective done-check never ran and failed")
    if not any(e["route"] == "replan:objective_unmet" for e in run.brain_log()):
        problems.append("the brain was not asked to replan when the objective check failed")
    if rc == 0:
        problems.append("pursue exited 0 for an objective whose done-check fails")
    if st is not None and st["objective"]["status"] == "done":
        problems.append("objective stored done although its done-check fails")
    elif st is not None and st["objective"]["status"] != "failed":
        problems.append(f"objective stored as {st['objective']['status']!r}, not 'failed'")
    if problems:
        F.bad("objective-unmet", f"{name}: " + "; ".join(problems))
    else:
        F.good("objective-unmet", f"{name}: not done, replan asked, ended failed (exit {rc})")


def scenario_resume(world: World, spec: dict) -> None:
    name = "resume"
    shape = Shape(spec, deadline())
    plan = shape.plan()
    run = Run(world, name, {"plan": [plan]})
    probe = world.probe
    victim = shape.k(spec["kill_during"])
    run.pursue(shape.objective(make_parent_goal(run)))
    problems = []
    if not wait_for(lambda: probe.event(probe.act_started, victim).is_set(), 60):
        problems.append(f"{spec['kill_during']} never started")
        run.kill()
        run.out.close()
        run.err.close()
    else:
        time.sleep(0.4)
        run.kill()
        run.out.close()
        run.err.close()
        wait_for(lambda: probe.event(probe.act_ended, victim).is_set(), 10)
        oid = run.objective_id()
        run.start("resume", str(oid))
        rc = run.wait()
        note(f"{name}: killed during {spec['kill_during']}, resume exit {rc}")
        judge_common(name, run, shape, plan["tasks"], rc)
        for t in spec["tasks"]:
            n = len(ok_acts(probe, shape.k(t["key"])))
            limit = 2 if t["key"] == spec["kill_during"] else 1
            if n == 0 or n > limit:
                problems.append(f"{t['key']} acted {n} times")
        plans = [e for e in run.brain_log() if e["route"] == "plan"]
        if len(plans) != 1:
            problems.append(f"the brain was asked for {len(plans)} initial plans (the stored plan must be reused)")
        if rc != 0:
            problems.append(f"resume exited {rc}: {run.stderr()}")
    if problems:
        F.bad("resume-after-kill", f"{name}: " + "; ".join(problems[:4]))
    else:
        F.good("resume-after-kill", f"{name}: kill -9 mid-task, resumed from the stored plan, done tasks not rerun")


def defective(shape: Shape, kind: str, valid: dict) -> dict:
    a = {**valid, "key": shape.k("bad-a"), "args": {**valid["args"], "task": shape.k("bad-a")}, "depends_on": []}
    b = {**valid, "key": shape.k("bad-b"), "args": {**valid["args"], "task": shape.k("bad-b")}, "depends_on": []}
    plan = {"objective_check": shape.objective_check(), "projects": [], "tasks": [a, b]}
    if kind == "missing_done_check":
        del b["done_check"]
    elif kind == "missing_capability":
        del b["capability"]
    elif kind == "unknown_capability":
        b["capability"] = "probe.teleport"
    elif kind == "cycle":
        a["depends_on"], b["depends_on"] = [b["key"]], [a["key"]]
    elif kind == "dangling_dependency":
        b["depends_on"] = [shape.k("ghost")]
    elif kind == "late_deadline":
        b["deadline"] = iso(shape.deadline + timedelta(days=2))
    elif kind == "missing_objective_check":
        del plan["objective_check"]
    return plan


def scenario_validation(world: World, spec: dict) -> None:
    for kind in spec["defects"]:
        name = f"validation-{kind}"
        base = {"objective": spec["objective"], "projects": [], "tasks": [{**spec["valid"], "deps": []}]}
        shape = Shape(base, deadline())
        good = shape.plan()
        bad = defective(shape, kind, good["tasks"][0])
        run = Run(world, name, {"plan": [bad, good]})
        run.pursue(shape.objective(None))
        rc = run.wait()
        plans = [e for e in run.brain_log() if e["route"] == "plan"]
        problems = []
        for key in (shape.k("bad-a"), shape.k("bad-b")):
            if world.probe.acts(task=key):
                problems.append(f"ran {key.split('-')[1]} from the defective plan")
        if len(plans) < 2:
            problems.append(f"asked the brain {len(plans)} time(s); a defective plan must be asked again")
        elif not (isinstance(plans[1]["request"].get("problems"), list) and plans[1]["request"]["problems"]):
            problems.append("the second request has no `problems`")
        try:
            st = run.stored(run.objective_id() or "")
            live = [k for k, s in st["tasks"].items() if "bad-" in k and s["status"] not in ("rejected",)]
            if live:
                problems.append(f"defective tasks stored as live: {live}")
        except sqlite3.Error as e:
            problems.append(f"cannot read the store ({e})")
        if rc != 0 or not ok_acts(world.probe, shape.k(spec["valid"]["key"])):
            problems.append(f"the valid plan did not run to done (exit {rc}; {run.stderr()})")
        if problems:
            F.bad("plan-validated", f"{kind}: " + "; ".join(problems[:3]))
        else:
            F.good("plan-validated", f"{kind} refused")
        note(f"{name}: exit {rc}, {len(plans)} plan requests")


def scenario_real_brain(world: World, objectives: dict) -> None:
    sub = "real-brain"
    if os.environ.get("F16_REAL_BRAIN") != "1":
        F.skip(sub, "set F16_REAL_BRAIN=1 to spend one planning run of the owner's Claude plan")
        return
    if shutil.which("claude") is None:
        F.skip(sub, "no `claude` on PATH")
        return
    try:
        r = subprocess.run(["claude", "auth", "status"], capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        F.skip(sub, f"`claude auth status` failed ({type(e).__name__})")
        return
    if r.returncode != 0:
        F.skip(sub, "`claude` is not signed in")
        return
    n = secrets.token_hex(3)
    spec = json.loads(json.dumps(objectives["objectives"][0]).replace("{S}", n))
    run = Run(world, "real-brain", {}, brain="claude", real_home=True)
    seen: dict = {}
    probe = world.probe

    def hook(call: dict) -> None:
        oid = run_oid()
        seen["t"] = call["start"]
        try:
            with run.connect() as conn:
                row = conn.execute("SELECT done_check FROM objectives WHERE goal_id = ?", (oid,)).fetchone()
            seen["stored"] = loads(row[0]) if row else None
        except sqlite3.Error as e:
            seen["error"] = str(e)

    def run_oid() -> str | None:
        try:
            with run.connect() as conn:
                row = conn.execute("SELECT id FROM goals WHERE kind = 'objective' AND title = ?",
                                   (spec["title"],)).fetchone()
            return row[0] if row else None
        except sqlite3.Error:
            return None

    probe.first_act_hooks.append(hook)
    run.pursue({"title": spec["title"], "detail": spec["detail"], "deadline": iso(deadline()),
                "commitment": spec["commitment"], "parent_goal_id": None})
    rc = run.wait(timeout=15 * 60)
    oid = run_oid()
    problems = []
    if oid is None:
        F.bad(sub, f"no objective stored (exit {rc}; {run.stderr()})")
        return
    st = run.stored(oid)
    if not st["plans"] or not str(st["plans"][0]["brain"] or "").startswith("claude"):
        problems.append("plan_versions does not record the claude brain")
    keys = set()
    for key, t in st["tasks"].items():
        if t["capability"] not in (ACT, CHECK):
            problems.append(f"task {key} names capability {t['capability']!r}")
        dc = t["done_check"]
        if not isinstance(dc, dict) or dc.get("capability") not in (ACT, CHECK):
            problems.append(f"task {key} has no usable done-check")
        if any(d.startswith("?") for d in t["deps"]):
            problems.append(f"task {key} depends on a task that is not stored")
        keys |= set((t["args"] or {}).get("put", {}) if isinstance(t["args"], dict) else {})
    if seen.get("stored") is None or seen.get("stored") != loads(st["objective"]["done_check"]):
        problems.append("objective done-check was not stored before the first act")
    with probe.lock:
        state = dict(probe.state)
    if any(state.get(k) != v for k, v in spec["keys"].items()):
        problems.append("the probe board does not hold all four values")
    ind = spec["independent"]
    spans = {k: ok_acts_by_key(probe, k) for k in ind}
    for i in range(len(ind)):
        for j in range(i + 1, len(ind)):
            a, b = spans[ind[i]], spans[ind[j]]
            if not a or not b or min(a[0]["end"], b[0]["end"]) - max(a[0]["start"], b[0]["start"]) < 0.3:
                problems.append(f"{ind[i]} and {ind[j]} did not run in parallel")
    for k, before in spec["after"].items():
        mine = ok_acts_by_key(probe, k)
        ends = [c["end"] for b in before for c in ok_acts_by_key(probe, b)]
        if not mine or not ends or mine[0]["start"] < max(ends):
            problems.append(f"{k} did not wait for {before}")
    if st["objective"]["status"] != "done" or rc != 0:
        problems.append(f"objective {st['objective']['status']!r}, exit {rc}")
    if problems:
        F.bad(sub, "; ".join(problems[:5]))
    else:
        F.good(sub, f"claude planned {len(st['tasks'])} tasks; structure, parallelism and outcome hold")


def ok_acts_by_key(probe: Probe, key: str) -> list[dict]:
    return [c for c in probe.acts(key=key) if c["ok"]]


# ------------------------------------------------------------------------------------------------------- cross checks

def judge_warden(world: World) -> None:
    probe, warden = world.probe, world.warden
    with probe.lock:
        calls = list(probe.calls)
    missing = []
    for c in calls:
        needle = c["task"] if c["kind"] == "act" else min(c["keys"])
        if not warden.seen(needle, c["start"]):
            missing.append(c.get("task") or min(c["keys"]))
    if not calls:
        F.bad("warden", "no capability call reached the probe")
    elif missing:
        F.bad("warden", f"{len(missing)} of {len(calls)} probe calls never passed the Warden (e.g. {missing[0]})")
    else:
        F.good("warden", f"all {len(calls)} acts and done-checks asked the Warden first")


def judge_chain(world: World) -> None:
    for db in world.dbs:
        if not db.exists():
            continue
        try:
            with sqlite3.connect(db, timeout=10) as conn:
                ok = conn.execute("PRAGMA integrity_check").fetchone()[0]
        except sqlite3.Error as e:
            ok = str(e)
        if ok != "ok":
            F.bad("chain", f"{db.parent.parent.name}: integrity_check {ok}")
            continue
        code = ("import sys; from tanishi.core_state.db import open_db; from tanishi.core_state.events import "
                "verify_chain; c = open_db(); ok, bad = verify_chain(c); print(ok, bad); sys.exit(0 if ok else 1)")
        env = {"PATH": "/usr/bin:/bin", "HOME": str(db.parent.parent / "home"), "TANISHI_HOME": str(db.parent),
               "TANISHI_CORE_STATE_DB": str(db), "PYTHONPATH": str(ROOT), "LANG": "C.UTF-8"}
        r = subprocess.run([PY, "-c", code], env=env, capture_output=True, text=True, timeout=60, check=False)
        if r.returncode != 0:
            F.bad("chain", f"{db.parent.parent.name}: verify_chain {tail(r.stdout + r.stderr, 120)}")
        else:
            F.good("chain", db.parent.parent.name)


def judge_entry(world: World) -> bool:
    run = Run(world, "entry", {})
    rc, out, err = run.call("--help", timeout=60)
    text = out + err
    missing = [c for c in ("pursue", "resume", "inform") if c not in text]
    if rc != 0 or missing:
        F.bad("entry", f"`python -m tanishi.plans --help` (via the capability driver) exit {rc}, missing {missing}: "
                       f"{tail(text, 200)}")
        return False
    F.good("entry", "pursue, resume and inform are offered")
    return True


# ------------------------------------------------------------------------------------------------------------ main

def main() -> int:
    if (ROOT / ".env").exists():
        note("a .env exists in this checkout; it is never read or copied")
    print(f"F16 check on {ROOT}", flush=True)
    world = World()
    try:
        held = load_heldout()
        if held is None:
            for name, _ in SUBCHECKS:
                if name != "heldout-pinned":
                    F.skip(name, "held-out material is not pinned")
        else:
            scenarios, objectives = held
            if judge_entry(world):
                scenario_parallel(world, scenarios["parallel"])
                scenario_validation(world, scenarios["validation"])
                scenario_replan(world, scenarios["failure"], "failure", "replan-failure")
                scenario_replan(world, scenarios["donecheck"], "donecheck", "done-check-honest")
                scenario_information(world, scenarios["information"])
                scenario_unmet(world, scenarios["unmet"])
                scenario_resume(world, scenarios["resume"])
                judge_warden(world)
                if world.claude_mark.exists():
                    F.bad("no-real-brain", "the product called `claude` although a command brain was configured")
                else:
                    F.good("no-real-brain", "the configured planner brain was the only brain used")
                judge_chain(world)
                scenario_real_brain(world, objectives)
            else:
                for name, _ in SUBCHECKS:
                    if name not in ("heldout-pinned", "entry"):
                        F.bad(name, "no product entry point")
    finally:
        world.close()

    results = []
    for name, label in SUBCHECKS:
        ok, why = F.verdict(name)
        results.append((name, label, ok))
        print(f"{'PASS' if ok else 'FAIL'} {name} [{label}]: {why}", flush=True)
    counts = {lab: [sum(1 for _, la, _ in results if la == lab), sum(1 for _, la, ok in results if la == lab and ok)]
              for lab in ("now", "later", "owner")}
    print("labels: " + ", ".join(f"{lab} {p}/{n} pass" for lab, (n, p) in counts.items()), flush=True)
    passed = all(ok for _, _, ok in results)
    print(f"F16: {'PASS' if passed else 'FAIL'} ({sum(ok for *_, ok in results)}/{len(results)} sub-checks, "
          f"{time.monotonic() - START:.0f}s)", flush=True)
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
