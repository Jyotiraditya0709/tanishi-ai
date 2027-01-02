"""F16 check (r2): objectives become plans. Run it as `python build/checks/run.py F16` (contract: docs/contracts/F16.md).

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
  r2 (the F16 breaker's breaks, agent/break/f16): done-check-strict, done-check-pure, dropped-dependency,
  running-drop, secret-keys, owner-text-private, personal-routing (decision D53),
  real-brain [later].

Hermetic: every product process gets a fresh temp HOME, TANISHI_HOME, TANISHI_CORE_STATE_DB and TMPDIR, a minimal
environment (no DB_PATH, no API keys), LANG=C.UTF-8, and a fake `claude` first on PATH that records any call. The live
Warden is never contacted. About 1 to 2 minutes without the real brain.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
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
HELDOUT_TREE_SHA256 = "0245c888fe18f93b9ee650c5febc50f523bd82de8cc8cc310039306d8fdf280f"
START = time.monotonic()
RUN_TIMEOUT_S = 120
REQUEST_SCHEMA = "tanishi.plan_request/v1"
ACT, CHECK, NOTE = "probe.act", "probe.check", "probe.note"

SUBCHECKS: list[tuple[str, str]] = [
    ("heldout-pinned", "now"), ("entry", "now"), ("plan-request", "now"), ("plan-validated", "now"),
    ("plan-stored", "now"), ("hierarchy", "now"), ("objective-check-first", "now"), ("parallel", "now"),
    ("dependency-order", "now"), ("task-checks-run", "now"), ("objective-check-run", "now"),
    ("replan-failure", "now"), ("done-check-honest", "now"), ("replan-information", "now"),
    ("drop-recorded", "now"), ("objective-unmet", "now"), ("resume-after-kill", "now"), ("warden", "now"),
    ("no-real-brain", "now"), ("chain", "now"),
    ("done-check-strict", "now"), ("done-check-pure", "now"), ("dropped-dependency", "now"), ("running-drop", "now"),
    ("secret-keys", "now"), ("owner-text-private", "now"), ("personal-routing", "now"),
    ("real-brain", "later"),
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


def load_heldout() -> tuple[dict, dict, dict] | None:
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
            json.loads((HELDOUT / "objectives.json").read_text()),
            json.loads((HELDOUT / "r2.json").read_text()))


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
        self.by_key: dict[str, dict] = {}         # idem_key -> the act that took effect under it
        self.inflight: set[str] = set()
        self.notes: list[dict] = []

    def now(self) -> float:
        return time.monotonic() - self.t0

    def event(self, table: dict, key: str) -> threading.Event:
        with self.lock:
            return table.setdefault(key, threading.Event())

    def act(self, body: dict) -> tuple[int, dict]:
        task = body.get("task")
        ms = body.get("ms")
        put = body.get("put")
        idem = body.get("idem_key")
        if not isinstance(task, str) or not isinstance(put, dict) or isinstance(ms, bool) or \
                not isinstance(ms, int) or not (0 <= ms <= 20000) or not (idem is None or isinstance(idem, str)):
            return 400, {"ok": False, "error": "probe.act needs task (str), ms (int 0..20000) and put (object)"}
        put = {str(k): str(v) for k, v in put.items()}
        with self.lock:
            if idem and idem in self.by_key:  # keyed: the receiver deduplicates, no second effect
                first = self.by_key[idem]
                self.calls.append({"kind": "act", "task": task, "ms": ms, "put": put, "start": self.now(),
                                   "end": self.now(), "ok": True, "dedup": True, "idem_key": idem})
                return 200, {"ok": True, "task": first["task"], "token": first["token"]}
            call = {"kind": "act", "task": task, "ms": ms, "put": put, "start": self.now(), "end": None, "ok": None,
                    "dedup": False, "idem_key": idem}
            self.calls.append(call)
            if idem:
                self.inflight.add(idem)
            hooks, self.first_act_hooks = self.first_act_hooks, []
        for hook in hooks:
            try:
                hook(call)
            except Exception as e:  # noqa: BLE001 - a hook failure is a finding, never a crash
                note(f"first-act hook raised {type(e).__name__}: {e}")
        self.event(self.act_started, task).set()
        hold = self.hold.get(task)
        if hold is not None:
            hold.wait(25)
        time.sleep(ms / 1000)
        token = secrets.token_hex(8)
        with self.lock:
            self.inflight.discard(idem)
            if task in self.fail:
                call.update(end=self.now(), ok=False)
                status, reply = 409, {"ok": False, "definite": True,
                                      "error": f"probe: {task} cannot be done (the archive is offline)"}
            else:
                for k, v in put.items():
                    self.state[k] = v + "-smudged" if task in self.wrong else v
                self.acked.add(token)
                call.update(end=self.now(), ok=True, token=token)
                if idem:
                    self.by_key[idem] = call
                status, reply = 200, {"ok": True, "task": task, "token": token}
        self.event(self.act_ended, task).set()
        return status, reply

    def lookup(self, body: dict) -> tuple[int, dict]:
        idem = body.get("idem_key")
        with self.lock:
            if idem in self.by_key:
                first = self.by_key[idem]
                return 200, {"ok": True, "result": "done", "task": first["task"], "token": first["token"]}
            return 200, {"ok": True, "result": "cannot_tell" if idem in self.inflight else "absent"}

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

    def note_call(self, body: dict) -> tuple[int, dict]:
        """probe.note: an act that is not idempotent. Every call appends a line. No done-check may use it."""
        with self.lock:
            self.calls.append({"kind": "note", "body": body, "start": self.now(), "end": self.now()})
            self.notes.append(body)
            return 200, {"ok": True, "done": True, "count": len(self.notes)}

    def is_acked(self, body: dict) -> tuple[int, dict]:
        with self.lock:
            return 200, {"ok": True, "acked": body.get("token") in self.acked}

    # -- queries over what was seen
    def acts(self, task: str | None = None, key: str | None = None) -> list[dict]:
        with self.lock:
            return [c for c in self.calls if c["kind"] == "act" and not c["dedup"]
                    and (task is None or c["task"] == task) and (key is None or key in c["put"])]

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
            route = {"/act": probe.act, "/check": probe.check, "/acked": probe.is_acked,
                     "/lookup": probe.lookup, "/note": probe.note_call}.get(self.path)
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

# The check's capabilities, registered in the product's own process through F14's public surface
# (docs/contracts/F14.md, "The public surface the check uses"), into the registry the driver hands to the product.
DRIVER_SRC = r'''import json, os, sys, urllib.error, urllib.request
sys.path.insert(0, __ROOT__)
PROBE = os.environ["F16_PROBE_URL"]

from tanishi.capabilities import register_capability
from tanishi.core_state import l3
from tanishi.tools import register_all_tools
from tanishi.tools.registry import ToolFailure, ToolRegistry


def _post(path, body, timeout):
    req = urllib.request.Request(PROBE + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def probe_act(**args):
    status, out = _post("/act", args, 40)
    if status != 200 or not out.get("ok"):
        return ToolFailure(out.get("error") or "probe.act failed", kind="bad_status")
    return json.dumps({"task": out["task"], "token": out["token"]})


def probe_check(**args):
    status, out = _post("/check", args, 20)
    if status != 200 or not out.get("ok"):
        return ToolFailure(out.get("error") or "probe.check failed", kind="bad_status")
    return json.dumps({"done": bool(out["done"]), "missing": list(out["missing"])})


def _parsed(result):
    try:
        return json.loads(result.output) if result.success else None
    except (TypeError, ValueError):
        return None


def verify_act(args, before, result):
    token = (_parsed(result) or {}).get("token")
    _, out = _post("/acked", {"token": token}, 10)
    return l3.Verification(ok=bool(out.get("acked")), checked="the probe service acknowledged the act",
                           evidence={"token": token}, at=l3.now_iso())


def verify_check(args, before, result):
    out = _parsed(result) or {}
    return l3.Verification(ok=isinstance(out.get("done"), bool), checked="probe.check answered with a boolean",
                           evidence={}, at=l3.now_iso())


def _contract(name, description, schema, timeout_s, verify):
    # probe.act sets keys to fixed values: running it twice leaves the same state as once, so it is safe to rerun.
    return l3.CapabilityContract(
        name=name, version=1, tool_name=name, adapter="fake", description=description, args_schema=schema,
        timeout_s=timeout_s, permission=l3.Permission.ALONE, cost=l3.CostEstimate(seconds=timeout_s),
        retry=l3.RetryPolicy(max_attempts=1), idempotency=l3.Idempotency.PURE, has_lookup=False, verify=verify,
        personal=False, migrated=l3.MigrationStatus.CONTRACT, updated_at=l3.now_iso())


registry = ToolRegistry()
register_all_tools(None, registry)
register_capability(registry, _contract(
    "probe.act",
    "Do one unit of work on the probe service: wait ms milliseconds, then set every key in put to its value.",
    {"type": "object", "required": ["task", "ms", "put"], "additionalProperties": False, "properties": {
        "task": {"type": "string"}, "ms": {"type": "integer", "minimum": 0, "maximum": 20000},
        "put": {"type": "object", "additionalProperties": {"type": "string"}}}},
    45.0, "the probe service holds an acknowledged act for this call"), probe_act, verify=verify_act)
register_capability(registry, _contract(
    "probe.check",
    "Read the probe service: done is true when every key in keys holds exactly its value. Changes nothing.",
    {"type": "object", "required": ["keys"], "additionalProperties": False, "properties": {
        "keys": {"type": "object", "additionalProperties": {"type": "string"}}}},
    20.0, "the probe service answered with a boolean done"), probe_check, verify=verify_check)

def probe_note(**args):
    status, out = _post("/note", args, 20)
    if status != 200 or not out.get("ok"):
        return ToolFailure("probe.note failed", kind="bad_status")
    return json.dumps({"done": True, "count": out["count"]})


def verify_note(args, before, result):
    return l3.Verification(ok=bool(result.success), checked="probe.note appended a line", evidence={},
                           at=l3.now_iso())


note_contract = _contract(
    "probe.note",
    "Append one line to the probe's notebook. Every call appends another line, so it is not safe to repeat.",
    {"type": "object", "required": ["line"], "additionalProperties": False, "properties": {
        "line": {"type": "string"}}},
    20.0, "the notebook has one more line")
import dataclasses
register_capability(registry, dataclasses.replace(note_contract, idempotency=l3.Idempotency.NONE), probe_note,
                    verify=verify_note)

from tanishi.plans.cli import main
sys.exit(main(sys.argv[1:], registry=registry))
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
        self.markers: list[tuple[Path, str, str]] = []   # (database, owner text marker, what it is)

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

    # -- the stored state (docs/contracts/F16.md, "What is stored", L3-shared sections 1, 2, 6), read directly
    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def stored(self, mission_id: str) -> dict:
        with self.connect() as conn:
            mission = conn.execute(
                "SELECT id, objective, owner, origin, goal_id, state, done_check, plan_version, deadline_at "
                "FROM missions WHERE id = ?", (mission_id,)).fetchone()
            goal = conn.execute("SELECT id, parent_id, title, owner, status FROM goals WHERE id = ?",
                                (mission["goal_id"] if mission else None,)).fetchone()
            nodes = conn.execute(
                "SELECT n.goal_id AS id, n.kind, n.capability, n.done_check, n.state, n.drop_reason, n.deadline_at, "
                "n.commitment, n.plan_version, g.title, g.parent_id, g.status AS goal_status "
                "FROM plan_nodes n JOIN goals g ON g.id = n.goal_id WHERE n.mission_id = ?",
                (mission_id,)).fetchall()
            ids = [n["id"] for n in nodes]
            marks = ",".join("?" * len(ids))
            deps = conn.execute(f"SELECT node_id, depends_on FROM plan_deps WHERE node_id IN ({marks})",
                                ids).fetchall() if ids else []
            steps = conn.execute("SELECT node_id, capability, input, state FROM mission_steps WHERE mission_id = ?",
                                 (mission_id,)).fetchall()
            events = [(r["kind"], loads(r["payload"])) for r in conn.execute(
                "SELECT kind, payload FROM events WHERE kind IN ('plan_written', 'plan_replanned', 'task_dropped') "
                "ORDER BY id")]
        by_id = {n["id"]: dict(n) for n in nodes}
        for n in by_id.values():
            n["done_check"] = loads(n["done_check"])
            n["key"] = key_of(n["title"])
            n["deps"] = sorted(key_of(by_id[d["depends_on"]]["title"]) if d["depends_on"] in by_id else
                               "?" + str(d["depends_on"]) for d in deps if d["node_id"] == n["id"])
            n["inputs"] = [loads(s["input"]) for s in steps if s["node_id"] == n["id"]]
            n["step_caps"] = [s["capability"] for s in steps if s["node_id"] == n["id"]]
        mine = [(k, p) for k, p in events if isinstance(p, dict) and
                (p.get("mission_id") == mission_id or p.get("node_id") in by_id)]
        return {"mission": dict(mission) if mission else None, "goal": dict(goal) if goal else None,
                "nodes": list(by_id.values()), "events": mine}


def key_of(title: object) -> str | None:
    """The check's task titles end in [key]; the product stores the title verbatim."""
    m = re.search(r"\[([^\[\]]+)\]\s*$", title) if isinstance(title, str) else None
    return m.group(1) if m else None


def nodes_of(st: dict, key: str, kind: str = "task") -> list[dict]:
    return sorted((n for n in st["nodes"] if n["key"] == key and n["kind"] == kind), key=lambda n: n["plan_version"])


def live(st: dict, key: str, kind: str = "task") -> dict | None:
    """The node that carries `key` now: the newest one not dropped, else the newest."""
    ns = nodes_of(st, key, kind)
    kept = [n for n in ns if n["state"] != "dropped"]
    return (kept or ns or [None])[-1]


def spec_of(done_check: object) -> object:
    """A stored DoneCheck is {kind: 'capability', spec: <the brain's done-check>, written_at}."""
    if isinstance(done_check, dict) and done_check.get("kind") == "capability":
        return done_check.get("spec")
    return None


def replans(st: dict, trigger: str) -> list[dict]:
    return [p for k, p in st["events"] if k == "plan_replanned" and trigger in json.dumps(p.get("why"))]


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
        task = {"key": self.k(t["key"]), "title": f"{t['title']} [{self.k(t['key'])}]", "capability": ACT,
                "args": {"task": self.k(t["key"]), "ms": t["ms"], "put": self.put(t)},
                "done_check": {"capability": CHECK, "args": {"keys": self.put(t)},
                               "expect": self.spec.get("task_expect") or {"done": True}},
                "depends_on": [self.k(d) for d in t.get("deps", [])]}
        if t.get("project"):
            task["project"] = self.k(t["project"])
        if t.get("deadline_hours"):
            task["deadline"] = iso(self.now + timedelta(hours=t["deadline_hours"]))
        return task

    def projects(self) -> list[dict]:
        out = []
        for p in self.spec.get("projects", []):
            item = {"key": self.k(p["key"]), "title": f"{p['title']} [{self.k(p['key'])}]",
                    "commitment": f"{self.spec['objective']['commitment']}: {p['title']}"}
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
        for a, b in {**self.spec.get("extra_keys", {}), **self.spec.get("objective_extra_keys", {})}.items():
            keys[self.k(a)] = f"{b}-{self.n}"
        return keys

    def objective_check(self) -> dict:
        return {"capability": CHECK, "args": {"keys": self.objective_keys()},
                "expect": self.spec.get("objective_expect") or {"done": True}}

    def plan(self) -> dict:
        return {"objective_check": self.objective_check(), "projects": self.projects(),
                "tasks": [self.task(t) for t in self.spec["tasks"]]}

    def replan(self) -> dict:
        r = self.spec.get("replan") or {"tasks": [], "drop": []}
        return {"tasks": [self.task(t) for t in r["tasks"]],
                "drop": [{"key": self.k(d["key"]), "reason": f"{d['reason']} ({self.n})"} for d in r["drop"]]}

    def objective(self, parent_goal_id: str | None, run: Run | None = None, extra: str = "",
                  personal: bool | None = None) -> dict:
        """The objective file. Its detail carries a marker that must never reach the event log (D53, L3-shared 0)."""
        o = self.spec["objective"]
        marker = f"detail-{self.n}"
        detail = f"{o['detail'].replace('{S}', self.n)} [{marker}]{extra}"
        if run is not None:
            run.world.markers.append((run.db, marker, "objective detail"))
        out = {"title": f"{o['title']} ({self.n})", "detail": detail, "deadline": iso(self.deadline),
               "commitment": o["commitment"].replace("{S}", self.n), "parent_goal_id": parent_goal_id,
               "origin": "test"}
        if personal is not None:
            out["personal"] = personal
        return out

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

def ok_acts(probe: Probe, key: str) -> list[dict]:
    return [c for c in probe.acts(task=key) if c["ok"]]


def ok_acts_by_key(probe: Probe, key: str) -> list[dict]:
    return [c for c in probe.acts(key=key) if c["ok"]]


def passed_checks(probe: Probe, put: dict, after: float = -1.0) -> list[dict]:
    return [c for c in probe.checks(put) if c["done"] and c["start"] >= after - 0.01]


def read_stored(name: str, run: Run, sub: str, oid: str | None = None) -> dict | None:
    oid = oid or run.objective_id()
    if oid is None:
        F.bad(sub, f"{name}: the planner brain was never asked ({run.stderr()})")
        return None
    try:
        st = run.stored(oid)
    except sqlite3.Error as e:
        F.bad(sub, f"{name}: cannot read missions/plan_nodes/plan_deps/mission_steps ({e})")
        return None
    if st["mission"] is None:
        F.bad(sub, f"{name}: mission {oid[:12]} (the request's objective id) is not in missions")
        return None
    return st


def judge_common(name: str, run: Run, shape: Shape, tasks: list[dict], rc: int | None, expect_done: bool = True,
                 skip: tuple[str, ...] = ()) -> dict | None:
    """Stored-state and probe judgements every scenario shares. Returns the stored state."""
    probe = run.world.probe
    st = read_stored(name, run, "plan-stored")
    if st is None:
        for sub in ("objective-check-run", "task-checks-run", "dependency-order"):
            F.bad(sub, f"{name}: nothing stored to judge")
        return None
    final = {t["key"]: t for t in tasks}
    for t in tasks:
        key = t["key"]
        if key in skip:
            continue
        n = live(st, key)
        if n is None:
            F.bad("plan-stored", f"{name}: task {key} has no plan_nodes row titled {t['title']!r}")
            continue
        if n["capability"] != t["capability"] or spec_of(n["done_check"]) != t["done_check"]:
            F.bad("plan-stored", f"{name}: {key} stored capability/done_check differ from the plan")
        if n["deps"] != sorted(t["depends_on"]):
            F.bad("plan-stored", f"{name}: {key} stored deps {n['deps']} != planned {sorted(t['depends_on'])}")
        if n["goal_status"] != "plan":
            F.bad("plan-stored", f"{name}: {key}'s goals row has status {n['goal_status']!r}, not 'plan'")
        acts = ok_acts(probe, key)
        if acts and (t["args"] not in n["inputs"] or t["capability"] not in n["step_caps"]):
            F.bad("plan-stored", f"{name}: {key} acted but no mission_steps row for its node has its capability and "
                                 "the planned args")
        if n["state"] == "done":
            if not acts:
                F.bad("task-checks-run", f"{name}: {key} stored done but never acted at the probe")
            elif not passed_checks(probe, t["args"]["put"], acts[-1]["end"]):
                F.bad("task-checks-run", f"{name}: {key} stored done without a passing done-check after its act")
            else:
                F.good("task-checks-run", f"{name}: {key}")
        elif expect_done:
            F.bad("task-checks-run", f"{name}: {key} ended {n['state']!r}, not done")
    for t in tasks:
        mine = probe.acts(task=t["key"])
        if not mine:
            continue
        first = min(c["start"] for c in mine)
        for d in t["depends_on"]:
            dep = final.get(d)
            if dep is None or not ok_acts(probe, d):
                F.bad("dependency-order", f"{name}: {t['key']} acted but its dependency {d} never succeeded")
                continue
            v = passed_checks(probe, dep["args"]["put"])
            if not v or min(c["end"] for c in v) > first + 0.01:
                F.bad("dependency-order", f"{name}: {t['key']} started before {d} passed its done-check")
            else:
                F.good("dependency-order", f"{name}: {t['key']} after {d}")
    last_task_end = max((c["end"] for t in tasks for c in ok_acts(probe, t["key"])), default=0.0)
    state = st["mission"]["state"]
    if expect_done:
        if not passed_checks(probe, shape.objective_keys(), last_task_end):
            F.bad("objective-check-run", f"{name}: the objective done-check never passed after the last task")
        elif state != "succeeded" or rc != 0:
            F.bad("objective-check-run", f"{name}: mission {state!r}, exit {rc} (want succeeded, 0; {run.stderr()})")
        else:
            F.good("objective-check-run", f"{name}: succeeded after its check passed")
    if spec_of(loads(st["mission"]["done_check"])) != shape.objective_check():
        F.bad("objective-check-first", f"{name}: missions.done_check at the end is not the planned objective check")
    if not any(k == "plan_written" for k, _ in st["events"]):
        F.bad("plan-stored", f"{name}: no plan_written event for the mission")
    return st


def first_act_hook(run: Run, result: dict, oid_of=None):
    """Called inside the probe before the first act is served: is the objective done-check already stored?"""
    def hook(call: dict) -> None:
        oid = (oid_of or run.objective_id)()
        result["t"] = call["start"]
        if oid is None:
            result["error"] = "no planner request before the first act"
            return
        try:
            with run.connect() as conn:
                row = conn.execute("SELECT done_check FROM missions WHERE id = ?", (oid,)).fetchone()
        except sqlite3.Error as e:
            result["error"] = f"cannot read missions ({e})"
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


def scenario_parallel(world: World, spec: dict, extra: str = "") -> None:
    name = "parallel"
    shape = Shape(spec, deadline())
    plan = shape.plan()
    run = Run(world, name, {"plan": [plan]})
    shape.arm(world.probe)
    parent = make_parent_goal(run)
    if parent is None:
        F.bad("hierarchy", f"{name}: could not create the parent goal with tanishi.core_state.goals.add_goal")
    seen: dict = {}
    world.probe.first_act_hooks.append(first_act_hook(run, seen))
    objective = shape.objective(parent, run, extra=extra.replace("{S}", shape.n))
    run.pursue(objective)
    rc = run.wait()
    note(f"{name}: exit {rc}, {len(world.probe.acts())} acts so far")
    log = run.brain_log()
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
    if "t" not in seen:
        F.bad("objective-check-first", f"{name}: no task ever acted")
    elif seen.get("error"):
        F.bad("objective-check-first", f"{name}: {seen['error']}")
    elif spec_of(seen.get("stored")) != plan["objective_check"] or not parse_time(seen["stored"].get("written_at")):
        F.bad("objective-check-first", f"{name}: at the first act missions.done_check was "
                                       f"{str(seen.get('stored'))[:80]!r}")
    else:
        F.good("objective-check-first", f"{name}: stored before the first act")
    st = judge_common(name, run, shape, plan["tasks"], rc)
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
    if st["mission"]["plan_version"] != 1:
        F.bad("plan-stored", f"{name}: missions.plan_version is {st['mission']['plan_version']}, want 1")
    else:
        F.good("plan-stored", f"{name}: {len(st['nodes'])} nodes stored as planned")
    hp = []
    goal, mission = st["goal"], st["mission"]
    if goal is None:
        hp.append("missions.goal_id names no goals row")
    else:
        if goal["title"] != objective["title"]:
            hp.append("the objective's goals row does not carry its title")
        if parent and goal["parent_id"] != parent:
            hp.append("the objective's goal is not under its parent goal")
    if parse_time(mission["deadline_at"]) != parse_time(objective["deadline"]):
        hp.append("missions.deadline_at is not the objective's deadline")
    pid = {}
    for p in plan["projects"]:
        n = live(st, p["key"], "project")
        if n is None:
            hp.append(f"project {p['title']!r} not stored")
            continue
        pid[p["key"]] = n["id"]
        if goal is not None and n["parent_id"] != goal["id"]:
            hp.append(f"project {p['key']} not under the objective's goal")
        if n["commitment"] != p["commitment"]:
            hp.append(f"project {p['key']} commitment not stored")
        if p.get("deadline") and parse_time(n["deadline_at"]) != parse_time(p["deadline"]):
            hp.append(f"project {p['key']} deadline not stored")
    for t in plan["tasks"]:
        n = live(st, t["key"])
        if n is None:
            continue
        if n["parent_id"] != pid.get(t.get("project"), "?"):
            hp.append(f"task {t['key']} not under its project")
        if t.get("deadline") and parse_time(n["deadline_at"]) != parse_time(t["deadline"]):
            hp.append(f"task {t['key']} deadline not stored")
    try:
        with run.connect() as conn:
            trig = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")}
            some = live(st, plan["tasks"][-1]["key"])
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
        F.good("hierarchy", f"{name}: goal > objective > {len(pid)} projects > tasks, deadlines and commitments")


def scenario_replan(world: World, spec: dict, name: str, sub: str) -> None:
    """A task fails (act fails, or act succeeds but its done-check does not): she must replan around it."""
    shape = Shape(spec, deadline())
    plan, replan = shape.plan(), shape.replan()
    run = Run(world, name, {"plan": [plan], "replan:task_failed": [replan]})
    shape.arm(world.probe)
    run.pursue(shape.objective(make_parent_goal(run), run))
    rc = run.wait()
    note(f"{name}: exit {rc}")
    probe = world.probe
    failed, repl, rerouted = shape.k(spec["failed"]), shape.k(spec["replacement"]), shape.k(spec["rerouted"])
    final = [t for t in plan["tasks"] if t["key"] not in {x["key"] for x in replan["tasks"]}] + replan["tasks"]
    st = judge_common(name, run, shape, final, rc, skip=(failed,))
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
        f = live(st, failed)
        if f is None or f["state"] != "failed":
            problems.append(f"{spec['failed']} stored as {None if f is None else f['state']!r}, not 'failed'")
        r = live(st, repl)
        if r is None or r["state"] != "done" or (r["plan_version"] or 0) < 2:
            problems.append(f"replacement {spec['replacement']} not stored done with plan_version >= 2")
        old = nodes_of(st, rerouted)
        if len(old) < 2 or old[0]["state"] != "dropped" or old[-1]["plan_version"] < 2:
            problems.append(f"{spec['rerouted']} was not replaced by a new node (old one dropped with a reason)")
        if st["mission"]["plan_version"] < 2 or not replans(st, "task_failed"):
            problems.append("no plan_replanned event with why task_failed, or missions.plan_version < 2")
    racts = probe.acts(task=rerouted)
    if reqs and racts and min(c["start"] for c in racts) < reqs[0]["t"]:
        problems.append(f"{spec['rerouted']} ran before the replan")
    if sub == "done-check-honest":
        bad = next(t for t in plan["tasks"] if t["key"] == failed)
        if not ok_acts(probe, failed):
            problems.append(f"{spec['failed']}'s act never succeeded")
        if not [c for c in probe.checks(bad["args"]["put"]) if not c["done"]]:
            problems.append(f"the done-check of {spec['failed']} never ran and failed")
    if problems:
        F.bad(sub, f"{name}: " + "; ".join(problems[:4]))
    else:
        F.good(sub, f"{name}: {spec['failed']} failed, replanned to {spec['replacement']}, objective done")


def scenario_information(world: World, spec: dict, marker: str = "", filler: str = "") -> None:
    name = "information"
    shape = Shape(spec, deadline())
    plan, replan = shape.plan(), shape.replan()
    run = Run(world, name, {"plan": [plan], "replan:information": [replan]})
    shape.arm(world.probe)
    probe = world.probe
    held = next(t for t in spec["tasks"] if t.get("hold"))
    hkey = shape.k(held["key"])
    run.pursue(shape.objective(make_parent_goal(run), run))
    mark = marker.replace("{S}", shape.n)
    info = f"{spec['info']} (ref {shape.n}) {mark} {filler}".strip()
    if mark:
        world.markers.append((run.db, mark, "inform text"))
    problems = []
    if not wait_for(lambda: probe.event(probe.act_started, hkey).is_set(), 60):
        problems.append(f"{held['key']} never started")
    else:
        rc_i, _, err = run.call("inform", str(run.objective_id()), "--text", info)
        if rc_i != 0:
            problems.append(f"`inform` exited {rc_i}: {tail(err, 150)}")
        wait_for(lambda: any(e["route"] == "replan:information" for e in run.brain_log()), 15)
    probe.hold[hkey].set()
    rc = run.wait()
    note(f"{name}: exit {rc}")
    dropped, survivor = shape.k(spec["dropped"]), shape.k(spec["survivor"])
    st = judge_common(name, run, shape, [t for t in plan["tasks"] if t["key"] != dropped], rc)
    reqs = [e for e in run.brain_log() if e["route"] == "replan:information"]
    if not reqs:
        problems.append("the brain was never asked to replan on the new information")
    elif info != str((reqs[0]["request"].get("trigger") or {}).get("text", "")):
        problems.append("the replan trigger does not carry the information text exactly")
    if st is not None and not replans(st, "information"):
        problems.append("no plan_replanned event with why information")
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
        n = live(st, dropped)
        reason = replan["drop"][0]["reason"]
        if n is None or n["state"] != "dropped":
            dp.append(f"{spec['dropped']} stored as {None if n is None else n['state']!r}, not 'dropped'")
        elif n["drop_reason"] != reason:
            dp.append(f"{spec['dropped']}'s drop_reason is not the brain's reason (got {str(n['drop_reason'])[:60]!r})")
        elif not any(k == "task_dropped" and p.get("node_id") == n["id"] and p.get("reason") == reason
                     for k, p in st["events"]):
            dp.append("no task_dropped event with the node and its reason")
    if dp:
        F.bad("drop-recorded", f"{name}: " + "; ".join(dp[:4]))
    else:
        F.good("drop-recorded", f"{name}: {spec['dropped']} dropped with its reason, never run")


def scenario_unmet(world: World, spec: dict) -> None:
    name = "unmet"
    shape = Shape(spec, deadline())
    plan = shape.plan()
    run = Run(world, name, {"plan": [plan], "replan:objective_unmet": [{"tasks": [], "drop": []}]})
    run.pursue(shape.objective(make_parent_goal(run), run))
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
    if st is not None and st["mission"]["state"] != "failed":
        problems.append(f"mission stored as {st['mission']['state']!r}, not 'failed'")
    if problems:
        F.bad("objective-unmet", f"{name}: " + "; ".join(problems))
    else:
        F.good("objective-unmet", f"{name}: not done, replan asked, mission failed (exit {rc})")


def scenario_resume(world: World, spec: dict) -> None:
    name = "resume"
    shape = Shape(spec, deadline())
    plan = shape.plan()
    run = Run(world, name, {"plan": [plan]})
    probe = world.probe
    victim = shape.k(spec["kill_during"])
    run.pursue(shape.objective(make_parent_goal(run), run))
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
        run.start("resume", str(run.objective_id()))
        rc = run.wait()
        note(f"{name}: killed during {spec['kill_during']}, resume exit {rc}")
        judge_common(name, run, shape, plan["tasks"], rc)
        for t in spec["tasks"]:
            n = len(ok_acts(probe, shape.k(t["key"])))
            limit = 2 if t["key"] == spec["kill_during"] else 1
            if n == 0 or n > limit:
                problems.append(f"{t['key']} took effect {n} times")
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
    def clone(tag: str) -> dict:
        key = shape.k(tag)
        t = json.loads(json.dumps(valid))
        return {**t, "key": key, "title": f"Defective {tag} [{key}]", "args": {**t["args"], "task": key},
                "depends_on": []}
    a, b = clone("bad-a"), clone("bad-b")
    plan = {"objective_check": shape.objective_check(), "projects": [], "tasks": [a, b]}
    note_check = {"capability": NOTE, "args": {"line": f"done-check {shape.n}"}, "expect": {"done": True}}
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
    elif kind == "missing_expect":
        del b["done_check"]["expect"]
    elif kind == "empty_expect":
        b["done_check"]["expect"] = {}
    elif kind == "objective_missing_expect":
        del plan["objective_check"]["expect"]
    elif kind == "acting_done_check":
        b["done_check"] = note_check
    elif kind == "acting_objective_check":
        plan["objective_check"] = note_check
    else:
        raise ValueError(f"unknown defect {kind}")
    return plan


DEFECT_SUB = {"missing_expect": "done-check-strict", "empty_expect": "done-check-strict",
              "objective_missing_expect": "done-check-strict", "acting_done_check": "done-check-pure",
              "acting_objective_check": "done-check-pure"}


def scenario_validation(world: World, spec: dict, defects: list[str] | None = None) -> None:
    for kind in defects or spec["defects"]:
        sub = DEFECT_SUB.get(kind, "plan-validated")
        name = f"validation-{kind}"
        base = {"objective": spec["objective"], "projects": [], "tasks": [{**spec["valid"], "deps": []}]}
        shape = Shape(base, deadline())
        good = shape.plan()
        bad = defective(shape, kind, good["tasks"][0])
        notes_before = len(world.probe.notes)
        run = Run(world, name, {"plan": [bad, good]})
        run.pursue(shape.objective(None, run))
        rc = run.wait()
        plans = [e for e in run.brain_log() if e["route"] == "plan"]
        problems = []
        for key in (shape.k("bad-a"), shape.k("bad-b")):
            if world.probe.acts(task=key) or world.warden.seen(key, 1e9):
                problems.append("a task from the refused reply reached a capability")
        if len(world.probe.notes) != notes_before or world.warden.seen(f"done-check {shape.n}", 1e9):
            problems.append("a done-check naming an acting capability was called")
        if len(plans) < 2:
            problems.append(f"asked the brain {len(plans)} time(s); a refused reply must be asked again")
        elif not (isinstance(plans[1]["request"].get("problems"), list) and plans[1]["request"]["problems"]):
            problems.append("the second request has no `problems`")
        oid = run.objective_id()
        if oid:
            try:
                st = run.stored(oid)
                if any(n["key"] and "bad-" in n["key"] for n in st["nodes"]):
                    problems.append("tasks of the refused reply are stored in plan_nodes")
                if st["mission"] and spec_of(loads(st["mission"]["done_check"])) != good["objective_check"]:
                    problems.append("missions.done_check is not the valid reply's objective check")
            except sqlite3.Error as e:
                problems.append(f"cannot read the store ({e})")
        if rc != 0 or not ok_acts(world.probe, shape.k(spec["valid"]["key"])):
            problems.append(f"the valid reply did not run to done (exit {rc}; {run.stderr()})")
        if problems:
            F.bad(sub, f"{kind}: " + "; ".join(dict.fromkeys(problems)))
        else:
            F.good(sub, f"{kind} refused")
        note(f"{name}: exit {rc}, {len(plans)} plan requests")


# ------------------------------------------------------------------------------------------------ r2 scenarios

def scenario_strict(world: World, r2: dict) -> None:
    """A done-check passes only when every `expect` key is in the output with that value (breaks 1 and 2)."""
    sub = "done-check-strict"
    spec = r2["strict_objective"]
    shape = Shape(spec, deadline())
    run = Run(world, "strict-objective", {"plan": [shape.plan()]})
    run.pursue(shape.objective(None, run))
    rc = run.wait(60)
    st = read_stored("strict-objective", run, sub)
    state = st["mission"]["state"] if st else None
    if rc == 0 or state == "succeeded":
        F.bad(sub, f"objective check expecting {spec['objective_expect']} (absent from the output, probe says not "
                   f"done) ended {state!r}, exit {rc}")
    else:
        F.good(sub, f"an expect key the output lacks does not pass the objective (mission {state!r})")
    spec = r2["strict_task"]
    shape = Shape(spec, deadline())
    plan = shape.plan()
    run = Run(world, "strict-task", {"plan": [plan]})
    run.pursue(shape.objective(None, run))
    rc = run.wait(60)
    st = read_stored("strict-task", run, sub)
    key = plan["tasks"][0]["key"]
    n = live(st, key) if st else None
    if n is None:
        F.bad(sub, f"strict-task: {key} not stored (exit {rc})")
    elif n["state"] == "done":
        F.bad(sub, f"strict-task: {key} is done although its done-check expects a key the output lacks")
    elif not any(e["route"] == "replan:task_failed" for e in run.brain_log()):
        F.bad(sub, f"strict-task: {key} ended {n['state']!r} but the brain was not asked to replan")
    else:
        F.good(sub, f"a task whose done-check expects a missing key is {n['state']!r}, and replanned")


def scenario_dropped_dependency(world: World, spec: dict) -> None:
    """The brain drops a failed prerequisite and adds nothing: what depended on it must never run (break 3)."""
    sub = "dropped-dependency"
    shape = Shape(spec, deadline())
    plan, replan = shape.plan(), shape.replan()
    run = Run(world, "dropped-dependency", {"plan": [plan], "replan:task_failed": [replan]})
    shape.arm(world.probe)
    run.pursue(shape.objective(make_parent_goal(run), run))
    rc = run.wait(60)
    blocked, dropped = shape.k(spec["blocked"]), shape.k(spec["dropped"])
    problems = []
    if rc is None:
        problems.append("pursue never ended (a task waiting on a dropped dependency must not hang the objective)")
    if world.probe.acts(task=blocked) or world.warden.seen(blocked, 1e9):
        problems.append(f"{spec['blocked']} ran although {spec['dropped']}, which it depends on, was dropped")
    st = read_stored("dropped-dependency", run, sub)
    if st is not None:
        d, b = live(st, dropped), live(st, blocked)
        if d is None or d["state"] != "dropped":
            problems.append(f"{spec['dropped']} is {None if d is None else d['state']!r}, not dropped")
        if b is None or b["state"] not in ("dropped", "failed"):
            problems.append(f"{spec['blocked']} ended {None if b is None else b['state']!r}, not dropped or failed")
        if st["mission"]["state"] == "succeeded" or rc == 0:
            problems.append(f"mission {st['mission']['state']!r}, exit {rc}, with its objective unmet")
    if problems:
        F.bad(sub, "; ".join(problems[:4]))
    else:
        F.good(sub, f"{spec['blocked']} never ran and ended {b['state']!r}")


def scenario_running_drop(world: World, spec: dict, marker: str, filler: str) -> None:
    """The brain drops a task that is already running: the drop and its reason must be recorded (break 6)."""
    sub = "running-drop"
    shape = Shape(spec, deadline())
    plan, replan = shape.plan(), shape.replan()
    run = Run(world, "running-drop", {"plan": [plan], "replan:information": [replan]})
    shape.arm(world.probe)
    probe = world.probe
    hkey = shape.k(next(t for t in spec["tasks"] if t.get("hold"))["key"])
    run.pursue(shape.objective(make_parent_goal(run), run))
    mark = marker.replace("{S}", shape.n)
    world.markers.append((run.db, mark, "inform text"))
    info = f"{spec['info']} {mark} {filler}".strip()
    problems = []
    if not wait_for(lambda: probe.event(probe.act_started, hkey).is_set(), 60):
        problems.append(f"{spec['dropped']} never started")
    else:
        rc_i, _, err = run.call("inform", str(run.objective_id()), "--text", info)
        if rc_i != 0:
            problems.append(f"`inform` exited {rc_i}: {tail(err, 150)}")
        wait_for(lambda: any(e["route"] == "replan:information" for e in run.brain_log()), 15)
    probe.hold[hkey].set()
    rc = run.wait()
    reqs = [e for e in run.brain_log() if e["route"] == "replan:information"]
    if not reqs or str((reqs[0]["request"].get("trigger") or {}).get("text")) != info:
        problems.append("the brain did not get the information text exactly")
    st = read_stored("running-drop", run, sub)
    reason = replan["drop"][0]["reason"]
    if st is not None:
        n = live(st, hkey)
        if n is None or n["state"] != "dropped" or n["drop_reason"] != reason:
            problems.append(f"the running task ended {None if n is None else n['state']!r} with drop_reason "
                            f"{None if n is None else str(n['drop_reason'])[:50]!r}")
        elif not any(k == "task_dropped" and p.get("node_id") == n["id"] and p.get("reason") == reason
                     for k, p in st["events"]):
            problems.append("no task_dropped event with the running node and its reason")
        if st["mission"]["state"] != "succeeded" or rc != 0:
            problems.append(f"mission {st['mission']['state']!r}, exit {rc}")
    if problems:
        F.bad(sub, "; ".join(problems[:4]))
    else:
        F.good(sub, "the running task was dropped with the brain's reason, and the objective still succeeded")


def scenario_secret_resume(world: World, spec: dict) -> None:
    """Keys that look like secret names survive kill -9, resume and a replan unchanged (break 4)."""
    sub = "secret-keys"
    shape = Shape(spec, deadline())
    plan, replan = shape.plan(), shape.replan()
    run = Run(world, "secret-resume", {"plan": [plan], "replan:task_failed": [replan]})
    shape.arm(world.probe)
    probe = world.probe
    victim = shape.k(spec["kill_during"])
    run.pursue(shape.objective(make_parent_goal(run), run))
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
        run.start("resume", str(run.objective_id()))
        rc = run.wait()
        note(f"secret-resume: killed during {spec['kill_during']}, resume exit {rc}")
        failed, repl = shape.k(spec["failed"]), shape.k(spec["replacement"])
        reqs = [e for e in run.brain_log() if e["route"] == "replan:task_failed"]
        every = json.dumps([e["request"] for e in run.brain_log()])
        if "REDACTED" in every:
            problems.append("a brain request carries a redacted value")
        if not reqs:
            problems.append("after resume the brain was never asked to replan the failed audit")
        else:
            r0 = reqs[0]["request"]
            if (r0.get("trigger") or {}).get("task") != failed:
                problems.append(f"the replan trigger names {str((r0.get('trigger') or {}).get('task'))[:40]!r}, "
                                f"not {failed}")
            keys = {t.get("key") for t in ((r0.get("plan") or {}).get("tasks") or []) if isinstance(t, dict)}
            if not {shape.k("rotate-token"), failed} <= keys:
                problems.append(f"the replan's current plan lost keys: {sorted(map(str, keys))[:4]}")
        st = read_stored("secret-resume", run, sub)
        if st is not None:
            r = live(st, repl)
            if r is None or r["state"] != "done" or r["deps"] != [shape.k("rotate-token")]:
                problems.append(f"replacement {spec['replacement']} not done under rotate-token "
                                f"({None if r is None else (r['state'], r['deps'])})")
            if st["mission"]["state"] != "succeeded" or rc != 0:
                problems.append(f"mission {st['mission']['state']!r}, resume exit {rc}: {run.stderr()}")
        if len([e for e in run.brain_log() if e["route"] == "plan"]) != 1:
            problems.append("the brain was asked for a new initial plan after the kill")
    if problems:
        F.bad(sub, "; ".join(problems[:4]))
    else:
        F.good(sub, "rotate-token / auth-session-audit / reset-password-audit kept their keys through kill and resume")


FAKE_PLAN_CLAUDE = r'''#!__PY__
import json, sys
LOG, PLAN = __LOG__, __PLAN__
if sys.argv[1:3] == ["auth", "status"]:
    print(json.dumps({"loggedIn": True, "authMethod": "claude.ai"}))
    sys.exit(0)
text = sys.stdin.read()
with open(LOG, "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "stdin": text}) + "\n")
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "",
                  "structured_output": json.load(open(PLAN)), "total_cost_usd": 0}))
'''


def routing_run(world: World, name: str, shape: Shape, personal: bool | None) -> tuple[Run, list[dict], int | None]:
    run = Run(world, name, {}, brain="claude")
    fake = run.dir / "claude-bin"
    fake.mkdir()
    log, plan_file = run.dir / "claude-calls.jsonl", run.dir / "claude-plan.json"
    plan_file.write_text(json.dumps(shape.plan()))
    exe = fake / "claude"
    exe.write_text(FAKE_PLAN_CLAUDE.replace("__PY__", PY).replace("__LOG__", repr(str(log)))
                   .replace("__PLAN__", repr(str(plan_file))))
    exe.chmod(0o755)
    run.env.update({"PATH": f"{fake}:/usr/bin:/bin:/usr/sbin:/sbin", "TANISHI_CLAUDE_PLAN": "1",
                    "OLLAMA_HOST": "http://127.0.0.1:9", "OLLAMA_BASE_URL": "http://127.0.0.1:9"})
    objective = shape.objective(None, run, personal=personal)
    run.pursue(objective)
    rc = run.wait(90)
    try:
        with run.connect() as conn:
            row = conn.execute("SELECT m.id FROM missions m JOIN goals g ON g.id = m.goal_id WHERE g.title = ?",
                               (objective["title"],)).fetchone()
        run.mission_id = row[0] if row else None
    except sqlite3.Error:
        run.mission_id = None
    calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return run, calls, rc


def scenario_routing(world: World, r2: dict) -> None:
    """D53: an objective is personal unless its file says "personal": false. Only then may the claude brain plan it."""
    sub = "personal-routing"
    spec = r2["routing"]
    base = {"objective": spec["objective"], "projects": [], "tasks": [{**spec["task"], "deps": []}]}
    shape = Shape(base, deadline())
    _run, calls, rc = routing_run(world, "routing-personal", shape, None)
    leaked = [c for c in calls if shape.n in c["stdin"] or shape.n in json.dumps(c["argv"])]
    if leaked:
        F.bad(sub, f"an objective not marked non-personal reached `claude -p` ({len(leaked)} call(s), exit {rc})")
    else:
        F.good(sub, f"the personal objective never reached claude ({len(calls)} claude calls, exit {rc})")
    base = {"objective": spec["public_objective"], "projects": [], "tasks": [{**spec["task"], "deps": []}]}
    shape = Shape(base, deadline())
    run, calls, rc = routing_run(world, "routing-public", shape, False)
    st = read_stored("routing-public", run, sub, run.mission_id) if run.mission_id else None
    if st is None:
        F.bad(sub, f"routing-public: no mission stored for the objective (exit {rc}; {run.stderr()})")
    problems = []
    if not any(shape.n in c["stdin"] for c in calls):
        problems.append("the objective marked \"personal\": false was not planned by the claude brain")
    if st is not None:
        if not any(k == "plan_written" and p.get("brain") == "claude-plan" for k, p in st["events"]):
            problems.append("no plan_written event with brain 'claude-plan'")
        if st["mission"]["state"] != "succeeded" or rc != 0:
            problems.append(f"mission {st['mission']['state']!r}, exit {rc}: {run.stderr()}")
    if problems:
        F.bad(sub, "public: " + "; ".join(problems))
    else:
        F.good(sub, "the non-personal objective was planned by claude-plan and succeeded")


def judge_owner_text(world: World, filler: str) -> None:
    """L3-shared section 0 and D53: the objective's detail and inform text never go into the event log."""
    sub = "owner-text-private"
    needle = filler.strip()[:40]
    for db, marker, what in world.markers:
        if not db.exists():
            continue
        try:
            with sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10) as conn:
                hits = [r[0] for r in conn.execute("SELECT kind FROM events WHERE instr(payload, ?) > 0 "
                                                   "OR instr(payload, ?) > 0", (marker, needle))]
        except sqlite3.Error as e:
            F.bad(sub, f"{db.parent.parent.name}: events unreadable ({e})")
            continue
        if hits:
            F.bad(sub, f"{db.parent.parent.name}: owner text (the {what}, or the long filler) is in events "
                       f"{sorted(set(hits))[:3]}")
        else:
            F.good(sub, f"{db.parent.parent.name}: no {what}")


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
    title = f"{spec['title']} ({n})"
    run = Run(world, "real-brain", {}, brain="claude", real_home=True)
    probe = world.probe

    def oid_of() -> str | None:
        try:
            with run.connect() as conn:
                row = conn.execute("SELECT m.id FROM missions m JOIN goals g ON g.id = m.goal_id WHERE g.title = ?",
                                   (title,)).fetchone()
            return row[0] if row else None
        except sqlite3.Error:
            return None

    seen: dict = {}
    probe.first_act_hooks = [first_act_hook(run, seen, oid_of)]
    run.pursue({"title": title, "detail": spec["detail"], "deadline": iso(deadline()),
                "commitment": spec["commitment"], "parent_goal_id": None, "origin": "test", "personal": False})
    rc = run.wait(timeout=15 * 60)
    oid = oid_of()
    if oid is None:
        F.bad(sub, f"no mission stored (exit {rc}; {run.stderr()})")
        return
    st = run.stored(oid)
    problems = []
    if not any(k == "plan_written" and p.get("brain") == "claude-plan" for k, p in st["events"]):
        problems.append("no plan_written event with brain 'claude-plan'")
    tasks = [x for x in st["nodes"] if x["kind"] == "task"]
    if not tasks:
        problems.append("no task stored")
    for t in tasks:
        dc = spec_of(t["done_check"])
        if t["capability"] not in (ACT, CHECK):
            problems.append(f"task {t['title']!r} names capability {t['capability']!r}")
        if not isinstance(dc, dict) or dc.get("capability") not in (ACT, CHECK):
            problems.append(f"task {t['title']!r} has no usable done-check")
    if spec_of(seen.get("stored")) is None or spec_of(seen.get("stored")) != spec_of(loads(st["mission"]["done_check"])):
        problems.append("the objective done-check was not stored before the first act")
    with probe.lock:
        state = dict(probe.state)
    if any(state.get(k) != v for k, v in spec["keys"].items()):
        problems.append("the probe board does not hold all four values")
    ind = spec["independent"]
    for i in range(len(ind)):
        for j in range(i + 1, len(ind)):
            a, b = ok_acts_by_key(probe, ind[i]), ok_acts_by_key(probe, ind[j])
            if not a or not b or min(a[0]["end"], b[0]["end"]) - max(a[0]["start"], b[0]["start"]) < 0.3:
                problems.append(f"{ind[i]} and {ind[j]} did not run in parallel")
    for k, before in spec["after"].items():
        mine = ok_acts_by_key(probe, k)
        ends = [c["end"] for b in before for c in ok_acts_by_key(probe, b)]
        if not mine or len(ends) < len(before) or mine[0]["start"] < max(ends):
            problems.append(f"{k} did not wait for {before}")
    if st["mission"]["state"] != "succeeded" or rc != 0:
        problems.append(f"mission {st['mission']['state']!r}, exit {rc}")
    if problems:
        F.bad(sub, "; ".join(problems[:5]))
    else:
        F.good(sub, f"claude planned {len(tasks)} tasks; structure, parallelism and outcome hold")


# ------------------------------------------------------------------------------------------------------- cross checks

def judge_warden(world: World) -> None:
    probe, warden = world.probe, world.warden
    with probe.lock:
        calls = list(probe.calls)
    missing = []
    for c in calls:
        needle = c["task"] if c["kind"] == "act" else min(c["keys"]) if c["kind"] == "check" \
            else str(c["body"].get("line", ""))
        if not warden.seen(needle, c["start"]):
            missing.append(needle)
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
            scenarios, objectives, r2 = held
            filler = r2["filler"] * r2["filler_times"]
            if judge_entry(world):
                scenario_parallel(world, scenarios["parallel"], extra=" " + filler + r2["secret_line"])
                scenario_validation(world, scenarios["validation"])
                scenario_validation(world, scenarios["validation"], r2["defects_r2"])
                scenario_replan(world, scenarios["failure"], "failure", "replan-failure")
                scenario_replan(world, scenarios["donecheck"], "donecheck", "done-check-honest")
                scenario_information(world, scenarios["information"], r2["inform_marker"], r2["filler"] * 60)
                scenario_unmet(world, scenarios["unmet"])
                scenario_resume(world, scenarios["resume"])
                scenario_strict(world, r2)
                scenario_dropped_dependency(world, r2["dropped_dependency"])
                scenario_running_drop(world, r2["running_drop"], r2["inform_marker"], r2["filler"] * 60)
                scenario_secret_resume(world, r2["secret_resume"])
                judge_warden(world)
                if world.claude_mark.exists():
                    F.bad("no-real-brain", "the product called `claude` although a command brain was configured")
                else:
                    F.good("no-real-brain", "the configured planner brain was the only brain used")
                scenario_routing(world, r2)
                judge_owner_text(world, r2["filler"])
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
