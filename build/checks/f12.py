"""F12 check: missions survive anything. Run it as `python build/checks/run.py F12`.

Written by the examiner from the spec in build/FEATURES.json, build/l3/SPRINT.md (the SQLite trap) and the shared
tables in tanishi/core_state/migrations/0004_level3.sql. The builder's contract is docs/contracts/F12.md.

It starts the real runner (`<python> -m tanishi.runner ...`) as a separate process, stops it at named step boundaries
or at random moments, SIGKILLs it, and then reads what is left: the Core State file (with its own SQL, never through
the product), the hash-chained event log (re-verified here, and with the product's verify_chain), and a fake service
run by this check that counts every call. The fake capabilities, the plans and the seeds come from held-out material
(sha256 pinned in build/HELDOUT_COMMITMENTS.json). Tool calls go to a private Warden stand-in on a temp socket (never
the live Warden). Hermetic: temp HOME, TANISHI_HOME and TANISHI_CORE_STATE_DB per scenario.

The runner's Python is $TANISHI_RUNNER_PYTHON, else ProgramArguments[0] of the plist the product generates, else the
Python running this check. If that Python's SQLite is one that can corrupt a WAL database, the runner must refuse to
start, and every sub-check that needs a running runner reports "not run" (which is not a pass).

Labels: now (can pass during the sprint), later (needs elapsed time or an earlier proof), owner (needs the owner).
Exit 0 only when every sub-check of every label passes.

Owner helpers (not part of the normal run):
  python build/checks/f12.py --power-off-prepare DIR   start a long mission in DIR, then cut the power
  python build/checks/f12.py --power-off-verify DIR    after power-on: recover, check, write the owner record
"""
from __future__ import annotations

import hashlib
import json
import os
import plistlib
import random
import re
import select
import shutil
import signal
import socket
import socketserver
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HELDOUT_DIR = Path(os.environ.get("TANISHI_HELDOUT_DIR", str(Path.home() / "Personal" / "tanishi-heldout"))) / "F12"
HELDOUT_FILE = "scenarios.json"
OWNER_RECORDS = ROOT / "build" / "l3" / "owner-records"
LOGIN_RECORD = OWNER_RECORDS / "F12-login.json"
POWER_RECORD = OWNER_RECORDS / "F12-power-off.json"
LABEL = "com.tanishi.runner"
POINTS = ("after_claim", "after_intent", "after_recheck", "after_act", "in_result_tx", "after_result")
EXIT_UNSAFE_SQLITE = 3
EXIT_LOCKED = 4
EXIT_FENCED = 75
RUN_TIMEOUT_S = 90
STOP_TIMEOUT_S = 60
# Event kinds and payloads from docs/contracts/L3-shared.md, section 12 (tanishi/core_state/l3.py EventKind).
EV_INTENT, EV_DONE, EV_FENCED = "step_intent", "step_done", "lease_refused"
EV_STEP_PAUSED, EV_MISSION_STATE, EV_STARTED = "step_paused", "mission_state", "runner_started"

RESULTS: list[tuple[str, str, str, str]] = []  # (label, name, PASS|FAIL|NOT RUN, why)


def report(label: str, name: str, ok: bool | None, why: str) -> None:
    status = "NOT RUN" if ok is None else ("PASS" if ok else "FAIL")
    RESULTS.append((label, name, status, why))
    print(f"[{label}] {status} {name}: {why}", flush=True)


def sqlite_fixed(v: tuple[int, ...]) -> bool:
    v = tuple(v) + (0,) * (3 - len(v))
    return v >= (3, 51, 3) or v[2] >= {(3, 44): 6, (3, 50): 7}.get(v[:2], 10 ** 9)


def vtuple(text: str) -> tuple[int, ...]:
    return tuple(int(x) for x in text.strip().split("."))


# ---------------------------------------------------------------------------------------------------------------------
# Files the check puts on the product's PYTHONPATH: the fake capabilities and a sitecustomize that traces SQL and can
# pretend the SQLite library is another version (for the refusal test only).
# ---------------------------------------------------------------------------------------------------------------------

SITECUSTOMIZE = r'''
"""F12 exam harness, loaded because this folder is first on PYTHONPATH. It traces every SQL statement of every
sqlite3 connection (F12X_SQL_TRACE) and, for the refusal test only, reports a fake SQLite version."""
import itertools as _it
import json as _json
import os as _os

_trace = _os.environ.get("F12X_SQL_TRACE")
_fake = _os.environ.get("F12X_FAKE_SQLITE_VERSION")
if _trace or _fake:
    import sqlite3 as _s
    import sqlite3.dbapi2 as _d
    import _sqlite3 as _c

if _fake:
    _t = tuple(int(x) for x in _fake.split("."))
    for _m in (_s, _d, _c):
        try:
            _m.sqlite_version = _fake
            _m.sqlite_version_info = _t
        except Exception:
            pass

if _trace:
    _ids = _it.count(1)

    def _log(row):
        try:
            fd = _os.open(_trace, _os.O_WRONLY | _os.O_APPEND | _os.O_CREAT, 0o600)
            try:
                _os.write(fd, (_json.dumps(row) + "\n").encode("utf-8"))
            finally:
                _os.close(fd)
        except OSError:
            pass

    _classes = {}

    def _traced(base):
        if base in _classes:
            return _classes[base]

        class Traced(base):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                self._f12_id = "%d-%d" % (_os.getpid(), next(_ids))
                self._f12_user = None
                db = a[0] if a else k.get("database", "")
                try:
                    db = _os.fsdecode(db)
                except TypeError:
                    db = str(db)
                _log({"pid": _os.getpid(), "conn": self._f12_id, "open": db, "cwd": _os.getcwd()})
                base.set_trace_callback(self, self._f12_cb)

            def _f12_cb(self, sql):
                _log({"pid": _os.getpid(), "conn": self._f12_id, "sql": str(sql)[:400]})
                if self._f12_user is not None:
                    self._f12_user(sql)

            def set_trace_callback(self, fn):
                self._f12_user = fn

        _classes[base] = Traced
        return Traced

    _real_connect = _c.connect

    def connect(*a, factory=None, **k):
        return _real_connect(*a, factory=_traced(factory or _s.Connection), **k)

    _s.connect = connect
    _d.connect = connect
'''

CAPABILITIES = r'''
"""F12 exam fake capabilities. Each call goes to the check's counting service (F12X_SERVICE)."""
import json
import os
import urllib.request

_NAMES = json.loads(os.environ.get("F12X_NAMES", "{}"))


def _call(path, body, timeout=120):
    req = urllib.request.Request(os.environ["F12X_SERVICE"] + path, data=json.dumps(body).encode("utf-8"),
                                 method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


class _Base:
    def __init__(self, name):
        self.name = name

    def act(self, input, idem_key):
        return _call("/act", {"capability": self.name, "idem_key": idem_key, "input": input, "pid": os.getpid()})

    def verify(self, input, output):
        receipt = output.get("receipt") if isinstance(output, dict) else None
        return _call("/state", {"capability": self.name, "receipt": receipt, "pid": os.getpid()})


class Keyed(_Base):
    def lookup(self, idem_key):
        return _call("/lookup", {"capability": self.name, "idem_key": idem_key, "pid": os.getpid()})


class CannotTell(_Base):
    def lookup(self, idem_key):
        _call("/lookup", {"capability": self.name, "idem_key": idem_key, "pid": os.getpid(), "blind": True})
        return {"status": "cannot_tell"}


class NoLookup(_Base):
    pass


CAPABILITIES = {}
if _NAMES:
    CAPABILITIES = {_NAMES["keyed"]: Keyed(_NAMES["keyed"]),
                    _NAMES["cannot_tell"]: CannotTell(_NAMES["cannot_tell"]),
                    _NAMES["no_lookup"]: NoLookup(_NAMES["no_lookup"])}
    if _NAMES.get("hostile"):
        CAPABILITIES[_NAMES["hostile"]] = Keyed(_NAMES["hostile"])  # the service puts a bare NaN in its replies


# The tool's own arguments only: no idem_key. The service learns each step's key from the check, which reads it from
# mission_steps after submit and pairs it with the step's `ref`.
ARGS_SCHEMA = {"type": "object", "properties": {"ref": {"type": "string"}, "to": {"type": "string"},
                                                "amount": {"type": "integer"}},
               "required": ["ref", "to", "amount"], "additionalProperties": False}


def register(registry):
    """The contracted path (F14): one capability registered with tanishi.capabilities.register_capability()."""
    name = _NAMES.get("contracted")
    if not name:
        return
    from tanishi import capabilities
    from tanishi.core_state import l3

    def send(**args):
        try:
            return json.dumps(_call("/act", {"capability": name, "token": args.get("ref"), "input": args,
                                             "pid": os.getpid()}, timeout=30))
        except OSError as e:  # includes a dropped connection: the reply never arrived
            raise ConnectionResetError(str(e)) from e

    def verify(args, before, result):
        r = _call("/state", {"capability": name, "token": args.get("ref"), "pid": os.getpid()})
        return l3.Verification(ok=bool(r.get("ok")), checked=str(r.get("checked", "")),
                               evidence=dict(r.get("evidence") or {}), at=l3.now_iso())

    def lookup(idem_key):
        r = _call("/lookup", {"capability": name, "idem_key": idem_key, "pid": os.getpid()})
        return {"done": l3.LookupResult.DONE, "absent": l3.LookupResult.ABSENT}.get(
            r.get("status"), l3.LookupResult.CANNOT_TELL)

    contract = l3.CapabilityContract(
        name=name, version=1, tool_name=name, adapter="fake", description="append one entry to the F12 exam service",
        args_schema=ARGS_SCHEMA, timeout_s=30, permission=l3.Permission.ALONE, cost=l3.CostEstimate(),
        retry=l3.RetryPolicy(max_attempts=1), idempotency=l3.Idempotency.LOOKUP, has_lookup=True,
        verify="the fake service holds the entry", migrated=l3.MigrationStatus.CONTRACT, personal=False,
        updated_at=l3.now_iso())
    capabilities.register_capability(registry, contract, send, verify=verify, lookup=lookup)
'''


# ---------------------------------------------------------------------------------------------------------------------
# The counting fake service. It never deduplicates: every act that reaches it is one effect.
# ---------------------------------------------------------------------------------------------------------------------

def _fullsync(fd: int) -> None:
    os.fsync(fd)
    if hasattr(__import__("fcntl"), "F_FULLFSYNC"):
        import fcntl
        try:
            fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
        except OSError:
            pass


class Service:
    """Records every act request, every effect, every lookup and every state read. `hold(key, 'before'|'after')`
    parks the next act for that key: 'before' records nothing if the caller dies while parked, 'after' records the
    effect first and withholds the reply. A lookup waits while an act for its key is still in flight, so 'absent' is
    authoritative."""

    def __init__(self, log_path: Path, seed: int = 0, delay_ms: tuple[int, int] = (0, 0)):
        self.log_path = log_path
        self.lock = threading.Condition()
        self.rng = random.Random(seed)
        self.delay_ms = delay_ms
        self.effects: dict[str, list[dict]] = {}
        self.requests: list[dict] = []   # every /act received
        self.lookups: list[dict] = []
        self.states: list[dict] = []
        self.inflight: dict[str, int] = {}
        self.holds: dict[str, str] = {}
        self.token_key: dict[str, str] = {}   # contracted steps: input token -> the step's idem_key
        self.hostile: set[str] = set()        # capabilities whose replies carry a bare NaN
        self.held = threading.Event()
        self.release_ev = threading.Event()
        self._load()
        svc = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *a):
                pass

            def _send(self, obj, code=200):
                data = json.dumps(obj).encode("utf-8")
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass

            def do_POST(self):
                try:
                    body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                except ValueError:
                    return self._send({"error": "bad json"}, 400)
                route = {"/act": svc._act, "/lookup": svc._lookup, "/state": svc._state}.get(self.path)
                if route is None:
                    return self._send({"error": "no route"}, 404)
                out = route(body, self.connection)
                if out is not None:
                    self._send(out)

        class Server(ThreadingHTTPServer):
            daemon_threads = True

        self.server = Server(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def _load(self):
        if not self.log_path.exists():
            return
        for line in self.log_path.read_text(encoding="utf-8").splitlines():
            try:
                e = json.loads(line)
                self.effects.setdefault(e["idem_key"], []).append(e)
            except (ValueError, KeyError):
                continue

    def _persist(self, effect: dict) -> None:
        fd = os.open(self.log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (json.dumps(effect) + "\n").encode("utf-8"))
            _fullsync(fd)
        finally:
            os.close(fd)

    @staticmethod
    def _gone(conn: socket.socket) -> bool:
        try:
            r, _, _ = select.select([conn], [], [], 0)
            if not r:
                return False
            return conn.recv(1, socket.MSG_PEEK) == b""
        except OSError:
            return True

    def _park(self, conn) -> bool:
        """Wait until released or the caller is gone. True if the caller is gone."""
        self.held.set()
        while not self.release_ev.is_set():
            if self._gone(conn):
                return True
            time.sleep(0.01)
        return False

    def _key(self, body) -> str:
        if body.get("idem_key"):
            return str(body["idem_key"])
        token = str(body.get("token") or "")
        with self.lock:
            return self.token_key.get(token, "token:" + token)

    def _act(self, body, conn):
        key = self._key(body)
        now = time.time()
        with self.lock:
            self.requests.append({"ts": now, "idem_key": key, "capability": body.get("capability"),
                                  "pid": body.get("pid"), "input": body.get("input")})
            self.inflight[key] = self.inflight.get(key, 0) + 1
            mode = self.holds.pop(key, None)
            delay = self.rng.uniform(*self.delay_ms) / 1000.0 if self.delay_ms[1] else 0.0
        try:
            if mode == "before" and self._park(conn):
                return None  # the caller died before the service did anything: no effect
            if delay:
                time.sleep(delay)
            with self.lock:
                effect = {"ts": time.time(), "idem_key": key, "capability": body.get("capability"),
                          "pid": body.get("pid"), "receipt": "rcpt-" + os.urandom(8).hex(),
                          "proof": "proof-" + os.urandom(8).hex(), "lookup_proof": "lproof-" + os.urandom(8).hex(),
                          "input": body.get("input")}
                self.effects.setdefault(key, []).append(effect)
                self._persist(effect)
            if mode == "after" and self._park(conn):
                return None
            if mode == "drop":  # the service acted, then the connection drops before any reply
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                return None
            out = {"receipt": effect["receipt"], "accepted": True}
            if body.get("capability") in self.hostile:
                out["score"] = float("nan")  # serialised as a bare NaN: untrusted data
            return out
        finally:
            with self.lock:
                self.inflight[key] -= 1
                self.lock.notify_all()

    def _lookup(self, body, conn):
        key = str(body.get("idem_key") or "")
        with self.lock:
            self.lookups.append({"ts": time.time(), "idem_key": key, "pid": body.get("pid"),
                                 "blind": bool(body.get("blind"))})
            end = time.time() + 30
            while self.inflight.get(key, 0) > 0 and time.time() < end:
                self.lock.wait(0.2)
            if self.inflight.get(key, 0) > 0:
                return {"status": "cannot_tell"}
            effects = self.effects.get(key, [])
            if not effects:
                return {"status": "absent"}
            e = effects[0]
            out = {"receipt": e["receipt"], "accepted": True}
            if body.get("capability") in self.hostile:
                out["score"] = float("nan")
            return {"status": "done", "output": out,
                    "evidence": {"receipt": e["receipt"], "lookup_proof": e["lookup_proof"]}}

    def _state(self, body, conn):
        receipt = body.get("receipt")
        if body.get("token") is not None:
            effects = self.effects.get(self._key(body)) or [{}]
            receipt = effects[0].get("receipt")
        with self.lock:
            self.states.append({"ts": time.time(), "receipt": receipt, "pid": body.get("pid")})
            for effects in self.effects.values():
                for e in effects:
                    if e["receipt"] == receipt:
                        return {"ok": True, "checked": f"ledger entry {receipt} in the fake service",
                                "evidence": {"receipt": receipt, "proof": e["proof"]}}
        return {"ok": False, "checked": f"ledger entry {receipt} in the fake service", "evidence": {}}

    # ---- used by the check ----
    def hold(self, key: str, mode: str) -> None:
        with self.lock:
            self.held.clear()
            self.release_ev.clear()
            self.holds[key] = mode

    def release(self) -> None:
        self.release_ev.set()

    def n_effects(self, key: str) -> int:
        with self.lock:
            return len(self.effects.get(key, []))

    def n_requests(self, key: str, pid: int | None = None, since: float = 0.0) -> int:
        with self.lock:
            return sum(1 for r in self.requests if r["idem_key"] == key and r["ts"] >= since
                       and (pid is None or r["pid"] == pid))

    def n_lookups(self, key: str) -> int:
        with self.lock:
            return sum(1 for r in self.lookups if r["idem_key"] == key)

    def requests_by(self, pid: int, since: float = 0.0) -> int:
        with self.lock:
            return sum(1 for r in self.requests + self.lookups + self.states if r["pid"] == pid and r["ts"] >= since)

    def first_request_after(self, t: float) -> bool:
        with self.lock:
            return any(r["ts"] >= t for r in self.requests + self.lookups)

    def proof(self, key: str) -> tuple[str | None, str | None]:
        with self.lock:
            e = (self.effects.get(key) or [None])[0]
            return (e["receipt"], e["proof"]) if e else (None, None)

    def lookup_proof(self, key: str) -> str | None:
        with self.lock:
            e = (self.effects.get(key) or [None])[0]
            return e["lookup_proof"] if e else None

    def close(self):
        self.release()
        self.server.shutdown()
        self.server.server_close()


class Warden:
    """A private Warden stand-in on a temp Unix socket: the Warden's line protocol, a per-tool policy (default
    allow), every request recorded. Never the live Warden."""

    def __init__(self, path: Path):
        self.path = path
        self.deny: set[str] = set()
        self.rows: list[dict] = []
        self.lock = threading.Lock()
        w = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                try:
                    req = json.loads(self.rfile.readline(1 << 20).decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    req = {}
                tool = str(req.get("tool")) if isinstance(req, dict) else ""
                decision = "deny" if tool in w.deny else "allow"
                with w.lock:
                    w.rows.append({"ts": time.time(), "tool": tool, "decision": decision})
                reply = {"decision": decision, "reason": f"F12 exam policy: {decision}", "tier": 0}
                self.wfile.write((json.dumps(reply) + "\n").encode("utf-8"))

        class Server(socketserver.ThreadingUnixStreamServer):
            daemon_threads = True

        self.server = Server(str(path), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def times(self, tool: str) -> list[float]:
        with self.lock:
            return [r["ts"] for r in self.rows if r["tool"] == tool]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


# ---------------------------------------------------------------------------------------------------------------------
# Reading the Core State file directly
# ---------------------------------------------------------------------------------------------------------------------

GENESIS = "GENESIS"


def own_verify_chain(conn: sqlite3.Connection) -> tuple[bool, int | None]:
    """The event log's rule, re-implemented here: ids 1..N with no gap, each row hashed over the previous hash and its
    canonical JSON, the last id equal to sqlite_sequence."""
    expected, last = GENESIS, 0
    for id_, ts, kind, actor, sid, payload, prev, digest in conn.execute(
            "SELECT id, ts, kind, actor, session_id, payload, prev_hash, hash FROM events ORDER BY id"):
        if id_ != last + 1:
            return False, last + 1
        if prev != expected:
            return False, id_
        canon = json.dumps({"id": id_, "ts": ts, "kind": kind, "actor": actor, "session_id": sid, "payload": payload,
                            "prev_hash": prev}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        if digest != hashlib.sha256((prev + canon).encode("utf-8")).hexdigest():
            return False, id_
        expected, last = digest, id_
    row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'events'").fetchone()
    if (row[0] if row else 0) != last:
        return False, min(row[0] if row else 0, last) + 1
    return True, None


def product_verify_chain(db: Path) -> tuple[bool | None, str]:
    code = ("import sqlite3,sys,json\nfrom tanishi.core_state.events import verify_chain\n"
            "c=sqlite3.connect(sys.argv[1]);print(json.dumps(list(verify_chain(c))))")
    try:
        p = subprocess.run([sys.executable, "-c", code, str(db)], cwd=str(ROOT), capture_output=True, text=True,
                           timeout=60, env={**clean_env(), "PYTHONPATH": str(ROOT)}, check=False)
        ok, bad = json.loads(p.stdout.strip().splitlines()[-1])
        return bool(ok), f"product verify_chain -> {ok}, {bad}"
    except Exception as e:  # noqa: BLE001
        return None, f"product verify_chain did not run ({type(e).__name__})"


def open_ro(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db), timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def health(db: Path) -> tuple[bool, str]:
    """integrity_check, foreign_key_check and the event chain (ours and the product's)."""
    if not db.exists():
        return False, "no Core State file"
    try:
        conn = open_ro(db)
        try:
            integ = [tuple(r) for r in conn.execute("PRAGMA integrity_check")]
            fk = conn.execute("PRAGMA foreign_key_check").fetchall()
            chain = own_verify_chain(conn)
        finally:
            conn.close()
    except sqlite3.Error as e:
        return False, f"cannot read the Core State ({e})"
    prod, why = product_verify_chain(db)
    ok = integ == [("ok",)] and not fk and chain[0] and prod is True
    return ok, f"integrity={integ[:1]} fk={len(fk)} chain={chain} {why}"


def steps(db: Path, mission_id: str) -> list[dict]:
    conn = open_ro(db)
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM mission_steps WHERE mission_id = ? ORDER BY seq",
                                              (mission_id,))]
    finally:
        conn.close()


def mission(db: Path, mission_id: str) -> dict | None:
    conn = open_ro(db)
    try:
        r = conn.execute("SELECT * FROM missions WHERE id = ?", (mission_id,)).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()


def events(db: Path, kind: str) -> list[dict]:
    conn = open_ro(db)
    try:
        out = []
        for id_, payload in conn.execute("SELECT id, payload FROM events WHERE kind = ? ORDER BY id", (kind,)):
            try:
                p = json.loads(payload) if payload else {}
            except ValueError:
                p = {}
            out.append({"id": id_, **(p if isinstance(p, dict) else {})})
        return out
    finally:
        conn.close()


def step_events(db: Path, kind: str, step_id: int) -> list[dict]:
    return [e for e in events(db, kind) if e.get("step_id") == step_id]


def write_lock_held(db: Path) -> bool:
    conn = sqlite3.connect(str(db), timeout=0, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ROLLBACK")
        return False
    except sqlite3.OperationalError as e:
        return "locked" in str(e) or "busy" in str(e)
    finally:
        conn.close()


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def clean_env() -> dict:
    env = {k: v for k, v in os.environ.items() if k not in ("DB_PATH", "TANISHI_DB_PATH", "TANISHI_GUARD",
                                                              "TANISHI_HOME", "TANISHI_CORE_STATE_DB", "PYTHONPATH")}
    env["LANG"] = env["LC_ALL"] = "C.UTF-8"
    return env


# ---------------------------------------------------------------------------------------------------------------------
# The lab: one service, one Warden stand-in, a fresh home per scenario, the runner as a real child process.
# ---------------------------------------------------------------------------------------------------------------------

class Proc:
    def __init__(self, argv: list[str], env: dict, cwd: Path, log: Path, stdin: str | None = None):
        self.log = log
        self.out = open(log, "ab")  # noqa: SIM115 - closed when the child is reaped
        self.p = subprocess.Popen(argv, env=env, cwd=str(cwd), stdout=self.out, stderr=subprocess.STDOUT,
                                  stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                                  start_new_session=True)
        if stdin is not None:
            try:
                self.p.stdin.write(stdin.encode("utf-8"))
                self.p.stdin.close()
            except OSError:
                pass
        self.pid = self.p.pid
        self.rc: int | None = None
        self.started = time.time()

    def _poll(self, flags: int) -> tuple[str, int] | None:
        if self.rc is not None:
            return "exited", self.rc
        try:
            pid, status = os.waitpid(self.pid, flags)
        except ChildProcessError:
            self.rc = self.rc if self.rc is not None else -999
            return "exited", self.rc
        if pid == 0:
            return None
        if os.WIFSTOPPED(status):
            return "stopped", os.WSTOPSIG(status)
        self.rc = -os.WTERMSIG(status) if os.WIFSIGNALED(status) else os.WEXITSTATUS(status)
        self.p.returncode = self.rc
        self.out.close()
        return "exited", self.rc

    def wait_stopped(self, timeout: float) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            got = self._poll(os.WNOHANG | os.WUNTRACED)
            if got and got[0] == "stopped":
                return True
            if got and got[0] == "exited":
                return False
            time.sleep(0.005)
        return False

    def wait_exit(self, timeout: float) -> int | None:
        end = time.time() + timeout
        while time.time() < end:
            got = self._poll(os.WNOHANG)
            if got and got[0] == "exited":
                return self.rc
            time.sleep(0.01)
        self.kill()
        return None

    def running(self) -> bool:
        got = self._poll(os.WNOHANG)
        return not (got and got[0] == "exited")

    def cont(self):
        os.kill(self.pid, signal.SIGCONT)

    def kill(self) -> bool:
        """SIGKILL the runner's whole process group. True if it died of SIGKILL now."""
        if self.rc is not None:
            return False
        try:
            os.killpg(self.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):  # gone, or only a zombie left (macOS answers EPERM)
            pass
        end = time.time() + 20
        while time.time() < end:
            got = self._poll(os.WNOHANG)
            if got and got[0] == "exited":
                return self.rc == -signal.SIGKILL
            time.sleep(0.005)
        return False

    def text(self) -> str:
        try:
            return self.log.read_text(encoding="utf-8", errors="replace")[-2000:]
        except OSError:
            return ""


class Scenario:
    def __init__(self, lab: Lab, tag: str):
        self.lab, self.tag = lab, tag
        self.dir = lab.tmp / tag
        self.home = self.dir / "home"
        self.th = self.home / ".tanishi-test"
        self.db = self.dir / "core_state.db"
        self.trace = self.dir / "sql.jsonl"
        self.home.mkdir(parents=True)
        self.th.mkdir(mode=0o700)
        self.procs: list[Proc] = []
        self.crashes = 0
        self.mission_id: str | None = None
        lab.scenarios.append(self)

    def env(self, **extra: str | None) -> dict:
        env = clean_env()
        env.update({
            "HOME": str(self.home), "TANISHI_HOME": str(self.th), "TANISHI_CORE_STATE_DB": str(self.db),
            "PYTHONPATH": f"{self.lab.helpers}{os.pathsep}{ROOT}", "PYTHONDONTWRITEBYTECODE": "1",
            "TANISHI_MISSION_CAPABILITIES": self.lab.cfg["module"], "F12X_SERVICE": self.lab.service.url,
            "F12X_NAMES": json.dumps(self.lab.cfg["capabilities"]), "F12X_SQL_TRACE": str(self.trace),
            "TANISHI_WARDEN_SOCK": str(self.lab.warden.path), "TMPDIR": str(self.dir),
        })
        for k in ("TANISHI_RUNNER_PAUSE_AT", "TANISHI_RUNNER_LEASE_MS", "F12X_FAKE_SQLITE_VERSION"):
            env.pop(k, None)
        for k, v in extra.items():
            if v is not None:
                env[k] = v
        return env

    def runner(self, *args: str, py: str | None = None, **extra: str | None) -> Proc:
        argv = [py or self.lab.runner_py, "-m", "tanishi.runner", "run", *args]
        p = Proc(argv, self.env(**extra), self.dir, self.dir / f"runner-{len(self.procs)}.log")
        self.procs.append(p)
        return p

    def submit(self, plan: list[tuple[str, dict]]) -> str | None:
        body = {"objective": self.lab.cfg["objective"], "owner": "user", "origin": "test",
                "steps": [{"capability": cap, "input": inp} for cap, inp in plan]}
        p = Proc([self.lab.runner_py, "-m", "tanishi.runner", "submit"], self.env(), self.dir,
                 self.dir / "submit.log", stdin=json.dumps(body))
        rc = p.wait_exit(60)
        if rc != 0:
            self.lab.note(f"{self.tag}: submit exited {rc}: {p.text()[-300:]}")
            return None
        for line in reversed(p.text().splitlines()):
            try:
                mid = json.loads(line).get("mission_id")
                if mid:
                    self.mission_id = str(mid)
                    return self.mission_id
            except (ValueError, AttributeError):
                continue
        self.lab.note(f"{self.tag}: submit printed no mission_id")
        return None

    def steps(self) -> list[dict]:
        return steps(self.db, self.mission_id) if self.mission_id else []

    def crash(self, p: Proc) -> tuple[bool, str]:
        """SIGKILL, then integrity, foreign keys and both chain checks on what is left."""
        killed = p.kill()
        self.crashes += 1
        ok, why = health(self.db)
        self.lab.crash_health.append((self.tag, ok, why))
        return killed, why

    def run_idle(self, timeout: float = RUN_TIMEOUT_S, **extra) -> int | None:
        return self.runner("--until-idle", **extra).wait_exit(timeout)


class Lab:
    def __init__(self, cfg: dict, runner_py: str):
        self.cfg = cfg
        self.caps = cfg["capabilities"]
        self.runner_py = runner_py
        self.tmp = Path(tempfile.mkdtemp(prefix="f12x-", dir="/tmp" if Path("/tmp").is_dir() else None))
        self.helpers = self.tmp / "helpers"
        self.helpers.mkdir()
        (self.helpers / "sitecustomize.py").write_text(SITECUSTOMIZE, encoding="utf-8")
        (self.helpers / f"{cfg['module']}.py").write_text(CAPABILITIES, encoding="utf-8")
        self.service = Service(self.tmp / "effects.jsonl")
        if self.caps.get("hostile"):
            self.service.hostile.add(self.caps["hostile"])
        self.warden = Warden(self.tmp / "w.sock")
        self.scenarios: list[Scenario] = []
        self.crash_health: list[tuple[str, bool, str]] = []
        self.notes: list[str] = []

    def note(self, text: str) -> None:
        self.notes.append(text)
        print(f"    note: {text}", flush=True)

    def close(self):
        for sc in self.scenarios:
            for p in sc.procs:
                if p.rc is None:
                    p.kill()
        self.service.close()
        self.warden.close()
        if not os.environ.get("F12X_KEEP"):
            shutil.rmtree(self.tmp, ignore_errors=True)


# ---------------------------------------------------------------------------------------------------------------------
# Shared judgements
# ---------------------------------------------------------------------------------------------------------------------

def final_ok(lab: Lab, sc: Scenario, expect_lookup: set[str] = frozenset(), acts_max: dict | None = None,
             lookup_evidence: set[str] = frozenset()) -> tuple[bool, str]:
    """Everything the spec promises about a mission that has finished: every step done with its output and
    verification from the service, exactly one effect per key, one done event per step, the mission succeeded."""
    rows = sc.steps()
    m = mission(sc.db, sc.mission_id) if sc.mission_id else None
    if not rows or m is None:
        return False, "mission or steps missing"
    problems = []
    if m.get("state") != "succeeded":
        problems.append(f"mission state {m.get('state')!r}")
    for r in rows:
        key = r["idem_key"]
        n = lab.service.n_effects(key)
        receipt, proof = lab.service.proof(key)
        if r["state"] != "done":
            problems.append(f"step {r['seq']} is {r['state']!r}")
        if n != 1:
            problems.append(f"step {r['seq']} had {n} effects")
        if receipt and receipt not in str(r.get("output")):
            problems.append(f"step {r['seq']} output lacks the service receipt")
        lproof = lab.service.lookup_proof(key)
        ver = str(r.get("verification"))
        if key in lookup_evidence:
            if lproof and lproof not in ver:
                problems.append(f"step {r['seq']} was resolved by lookup but its verification lacks the lookup's "
                                "own evidence from the service")
        elif proof and proof not in ver and not (lproof and lproof in ver):
            problems.append(f"step {r['seq']} verification lacks the service's proof")
        nd = len(step_events(sc.db, EV_DONE, r["id"]))
        if nd != 1:
            problems.append(f"step {r['seq']} has {nd} {EV_DONE} events")
        if not step_events(sc.db, EV_INTENT, r["id"]):
            problems.append(f"step {r['seq']} has no {EV_INTENT} event")
        if key in expect_lookup and lab.service.n_lookups(key) < 1:
            problems.append(f"step {r['seq']}: outcome unknown after the crash but never looked up")
        if acts_max and key in acts_max and lab.service.n_requests(key) > acts_max[key]:
            problems.append(f"step {r['seq']}: {lab.service.n_requests(key)} act calls, expected at most "
                            f"{acts_max[key]}")
    ok, why = health(sc.db)
    if not ok:
        problems.append("health: " + why)
    return not problems, "; ".join(problems) or f"{len(rows)} steps done, one effect each, chain and integrity ok"


def boundary_state(lab: Lab, sc: Scenario, point: str, row: dict, fence0: int) -> list[str]:
    """What must be true, in committed state, while the runner is frozen at `point`."""
    key, sid = row["idem_key"], row["id"]
    n_eff, n_req = lab.service.n_effects(key), lab.service.n_requests(key)
    intents, dones = step_events(sc.db, EV_INTENT, sid), step_events(sc.db, EV_DONE, sid)
    p = []
    if point == "after_claim":
        if row["state"] != "claimed":
            p.append(f"state {row['state']!r}, expected 'claimed'")
        if not row.get("lease_owner") or int(row.get("lease_until_ms") or 0) <= now_ms() - 1_000:
            p.append("no live lease")
        if int(row["fence"]) <= fence0:
            p.append("fence did not go up on claim")
        if intents or n_req:
            p.append("intent or act before the intent was committed")
    elif point in ("after_intent", "after_recheck"):
        if row["state"] != "intent":
            p.append(f"state {row['state']!r}, expected 'intent'")
        if not intents:
            p.append(f"no committed {EV_INTENT} event (it must be in the intent's transaction)")
        if n_req:
            p.append("acted before the recheck")
    elif point in ("after_act", "in_result_tx"):
        if n_eff != 1:
            p.append(f"{n_eff} effects at the service, expected 1")
        if row["state"] == "done" or dones:
            p.append("result visible before its transaction committed")
        if point == "in_result_tx" and not write_lock_held(sc.db):
            p.append("no write transaction open at in_result_tx")
    elif point == "after_result":
        if row["state"] != "done" or len(dones) != 1:
            p.append(f"state {row['state']!r} with {len(dones)} done events")
        if n_eff != 1:
            p.append(f"{n_eff} effects")
    return p


# ---------------------------------------------------------------------------------------------------------------------
# Sub-checks
# ---------------------------------------------------------------------------------------------------------------------

def plan3(lab: Lab, cap: str | None = None) -> list[tuple[str, dict]]:
    return [(cap or lab.caps["keyed"], dict(x)) for x in lab.cfg["plan3"]]


def check_schema_and_clean(lab: Lab) -> None:
    sc = Scenario(lab, "clean")
    mid = sc.submit(plan3(lab))
    rows = sc.steps() if mid else []
    need = {"state", "output", "verification", "idem_key", "lease_owner", "lease_until_ms", "fence", "capability",
            "input", "seq", "mission_id"}
    ok = bool(rows) and len(rows) == 3 and need <= set(rows[0]) and all(r["state"] == "ready" for r in rows) \
        and len({r["idem_key"] for r in rows}) == 3 and all(r["idem_key"] for r in rows) \
        and [r["seq"] for r in rows] == sorted(r["seq"] for r in rows)
    m = mission(sc.db, mid) if mid else None
    ok = ok and m is not None and m.get("state") == "pending"
    report("now", "n01 tables", ok, f"mission {m and m.get('state')!r}, {len(rows)} steps in mission_steps, keys "
                                    f"written at submit" if ok else f"submit/tables wrong: {lab.notes[-1:] or rows[:1]}")
    if not ok:
        report("now", "n02 clean run", None, "no mission to run")
        return
    keys0 = {r["id"]: r["idem_key"] for r in rows}
    t0 = time.time()
    rc = sc.run_idle()
    good, why = final_ok(lab, sc)
    keys_same = {r["id"]: r["idem_key"] for r in sc.steps()} == keys0
    # every act was preceded by a guard request naming the capability
    acts = sorted(r["ts"] for r in lab.service.requests if r["ts"] >= t0 and r["idem_key"] in keys0.values())
    guards = sorted(t for t in lab.warden.times(lab.caps["keyed"]) if t >= t0)
    guarded = len(guards) >= len(acts) and all(g <= a for g, a in zip(guards, acts))
    order_ok = all(min(e["id"] for e in step_events(sc.db, EV_INTENT, r["id"])) <
                   min(e["id"] for e in step_events(sc.db, EV_DONE, r["id"]))
                   for r in sc.steps() if step_events(sc.db, EV_INTENT, r["id"]) and
                   step_events(sc.db, EV_DONE, r["id"]))
    seq_ok = [lab.service.proof(r["idem_key"])[0] for r in sc.steps()]
    real_v = sqlite_version_of(lab.runner_py)
    started = [e for e in events(sc.db, EV_STARTED) if str(e.get("sqlite_version")) == str(real_v)]
    ok2 = rc == 0 and good and keys_same and guarded and order_ok and all(seq_ok) and bool(started)
    report("now", "n02 clean run", ok2, f"exit {rc}; {why}; keys unchanged={keys_same}; every act after a Warden "
                                        f"check naming it={guarded} ({len(guards)} checks, {len(acts)} acts); "
                                        f"intent before done={order_ok}; {EV_STARTED} naming SQLite {real_v}="
                                        f"{bool(started)}")


def check_kill_matrix(lab: Lab) -> None:
    for point in POINTS:
        problems: list[str] = []
        for seq_index in range(3):
            sc = Scenario(lab, f"kill-{point}-{seq_index}")
            if not sc.submit(plan3(lab)):
                problems.append("submit failed")
                break
            rows0 = sc.steps()
            target = rows0[seq_index]
            p = sc.runner(TANISHI_RUNNER_PAUSE_AT=f"{point}:{target['seq']}")
            if not p.wait_stopped(STOP_TIMEOUT_S):
                problems.append(f"seq {target['seq']}: never stopped at {point} (exit {p.rc}) {p.text()[-200:]!r}")
                p.kill()
                continue
            row = next(r for r in sc.steps() if r["id"] == target["id"])
            bad = boundary_state(lab, sc, point, row, int(target["fence"]))
            done_before = {r["id"]: (r["output"], r["verification"], r["fence"]) for r in sc.steps()
                           if r["state"] == "done"}
            killed, _ = sc.crash(p)
            if not killed:
                bad.append("SIGKILL did not land")
            rc = sc.run_idle()
            unknown = {target["idem_key"]} if point in ("after_intent", "after_recheck", "after_act",
                                                          "in_result_tx") else set()
            resolved = {target["idem_key"]} if point in ("after_act", "in_result_tx") else set()
            good, fwhy = final_ok(lab, sc, expect_lookup=unknown, acts_max={target["idem_key"]: 1},
                                  lookup_evidence=resolved)
            after = {r["id"]: (r["output"], r["verification"], r["fence"]) for r in sc.steps()}
            if any(after.get(k) != v for k, v in done_before.items()):
                bad.append("a step that was done before the crash changed afterwards")
            if rc != 0 or not good:
                bad.append(f"after restart exit {rc}: {fwhy}")
            if bad:
                problems.append(f"seq {target['seq']}: " + "; ".join(bad))
        report("now", f"n03 kill -9 {point}", not problems,
               "; ".join(problems) if problems else f"3 steps x stop at {point}, SIGKILL, restart: one effect each, "
                                                    "boundary state right, done steps untouched")


def check_act_holds(lab: Lab) -> None:
    for mode, name in (("before", "n04 kill -9 while the call is in flight, before the service records it"),
                       ("after", "n05 kill -9 after the service recorded the call, before the reply")):
        sc = Scenario(lab, f"hold-{mode}")
        if not sc.submit(plan3(lab)):
            report("now", name, False, "submit failed")
            continue
        target = sc.steps()[1]
        key = target["idem_key"]
        lab.service.hold(key, mode)
        p = sc.runner()
        if not lab.service.held.wait(STOP_TIMEOUT_S):
            lab.service.release()
            p.kill()
            report("now", name, False, f"the runner never called the service for step 2 (exit {p.rc})")
            continue
        sent_key = [r for r in lab.service.requests if r["idem_key"] == key]
        killed, _ = sc.crash(p)
        time.sleep(0.2)
        lab.service.release()
        rc = sc.run_idle()
        good, why = final_ok(lab, sc, expect_lookup={key}, acts_max={key: 2 if mode == "before" else 1},
                             lookup_evidence={key} if mode == "after" else set())
        pids = {p.pid for p in sc.procs}
        same_key = bool(sent_key) and all(r["idem_key"] == key for r in lab.service.requests
                                          if r["pid"] in pids and r["input"] == target_input(target))
        ok = killed and rc == 0 and good and same_key
        report("now", name, ok, f"exit {rc}; {why}; retried with the stored key={same_key}")


def target_input(row: dict):
    try:
        return json.loads(row["input"])
    except (TypeError, ValueError):
        return None


def check_recovery_crash(lab: Lab) -> None:
    sc = Scenario(lab, "double")
    name = "n06 kill -9 again during recovery"
    if not sc.submit(plan3(lab)):
        report("now", name, False, "submit failed")
        return
    target = sc.steps()[1]
    p = sc.runner(TANISHI_RUNNER_PAUSE_AT=f"after_act:{target['seq']}")
    if not p.wait_stopped(STOP_TIMEOUT_S):
        p.kill()
        report("now", name, False, f"never stopped at after_act (exit {p.rc})")
        return
    sc.crash(p)
    p2 = sc.runner(TANISHI_RUNNER_PAUSE_AT=f"after_lookup:{target['seq']}")
    stopped = p2.wait_stopped(STOP_TIMEOUT_S)
    looked = lab.service.n_lookups(target["idem_key"])
    sc.crash(p2)
    rc = sc.run_idle()
    good, why = final_ok(lab, sc, expect_lookup={target["idem_key"]}, acts_max={target["idem_key"]: 1},
                         lookup_evidence={target["idem_key"]})
    ok = stopped and looked >= 1 and rc == 0 and good
    report("now", name, ok, f"stopped at after_lookup={stopped}, lookups before 2nd kill={looked}, exit {rc}; {why}")


def check_fuzz(lab: Lab) -> None:
    f = lab.cfg["fuzz"]
    rng = random.Random(f["seed"])
    lab.service.delay_ms = tuple(f["act_delay_ms"])
    lab.service.rng = random.Random(f["seed"] + 1)
    sc = Scenario(lab, "fuzz")
    name = "n07 kill -9 at random moments"
    caps = [lab.caps["keyed"]] * f["steps"]
    plan = [(c, {"account": f"F-{i:02d}", "amount": rng.randint(1, 999), "memo": "fuzz"}) for i, c in enumerate(caps)]
    try:
        if not sc.submit(plan):
            report("now", name, False, "submit failed")
            return
        kills, problems, finished, frozen = 0, [], False, {}
        for _ in range(f["max_rounds"]):
            t = time.time()
            p = sc.runner("--until-idle")
            while p.running() and not lab.service.first_request_after(t) and time.time() - t < 30:
                time.sleep(0.005)
            time.sleep(rng.uniform(*f["kill_after_first_call_ms"]) / 1000.0)
            if p.running():
                killed, why = sc.crash(p)
                kills += killed and not all(r["state"] == "done" for r in sc.steps())
            else:
                if p.rc == 0 and all(r["state"] == "done" for r in sc.steps()):
                    finished = True
                elif p.rc != 0:
                    problems.append(f"runner exited {p.rc}")
            rows = sc.steps()
            for r in rows:
                n = lab.service.n_effects(r["idem_key"])
                if n > 1:
                    problems.append(f"step {r['seq']} has {n} effects")
                if r["state"] == "done" and (n != 1 or len(step_events(sc.db, EV_DONE, r["id"])) != 1):
                    problems.append(f"step {r['seq']} done without exactly one effect and one done event")
                if r["state"] != "done" and step_events(sc.db, EV_DONE, r["id"]):
                    problems.append(f"step {r['seq']} has a done event but is {r['state']!r}")
                if r["state"] == "done":
                    snap = (r["output"], r["verification"])
                    if frozen.setdefault(r["id"], snap) != snap:
                        problems.append(f"step {r['seq']} changed after it was done")
            if finished or problems:
                break
        if not finished and not problems:
            rc = sc.run_idle()
            finished = rc == 0
        good, why = final_ok(lab, sc)
        ok = finished and good and not problems and kills >= f["min_kills"]
        report("now", name, ok, f"{kills} kills landed (need {f['min_kills']}); finished={finished}; "
                                f"{'; '.join(sorted(set(problems))[:4]) or why}")
    finally:
        lab.service.delay_ms = (0, 0)


def check_stale(lab: Lab) -> None:
    lease = int(lab.cfg["lease_ms_short"])
    for point, name in (("after_act", "n08 lease expired after the act: the result write is refused"),
                        ("after_intent", "n09 lease expired before the act: the recheck refuses, nothing is sent")):
        sc = Scenario(lab, f"stale-{point}")
        if not sc.submit(plan3(lab)):
            report("now", name, False, "submit failed")
            continue
        target = sc.steps()[1]
        key = target["idem_key"]
        p = sc.runner(TANISHI_RUNNER_PAUSE_AT=f"{point}:{target['seq']}", TANISHI_RUNNER_LEASE_MS=str(lease))
        if not p.wait_stopped(STOP_TIMEOUT_S):
            p.kill()
            report("now", name, False, f"never stopped at {point} (exit {p.rc}) {p.text()[-200:]!r}")
            continue
        time.sleep(lease / 1000.0 * 2 + 0.5)
        before = next(r for r in sc.steps() if r["id"] == target["id"])
        t = time.time()
        p.cont()
        rc = p.wait_exit(60)
        after = next(r for r in sc.steps() if r["id"] == target["id"])
        fenced = step_events(sc.db, EV_FENCED, target["id"])
        acted_late = lab.service.requests_by(p.pid, since=t)  # acts, verifies and lookups
        unchanged = all(before[c] == after[c] for c in ("state", "output", "verification", "fence", "lease_owner",
                                                          "lease_until_ms"))
        ok_a = rc == EXIT_FENCED and unchanged and bool(fenced) and not step_events(sc.db, EV_DONE, target["id"]) \
            and acted_late == 0
        rc2 = sc.run_idle()
        good, why = final_ok(lab, sc, expect_lookup={key}, acts_max={key: 1})
        report("now", name, ok_a and rc2 == 0 and good,
               f"stale runner exit {rc} (want {EXIT_FENCED}), row unchanged={unchanged}, {EV_FENCED} events="
               f"{len(fenced)}, calls of any kind (act, verify, lookup) after waking={acted_late}; next runner exit "
               f"{rc2}; {why}")


def find_lock(sc: Scenario) -> Path | None:
    """The single-runner lock: the file next to the Core State that a live runner holds with flock."""
    import fcntl
    skip = {sc.db.name, sc.db.name + "-wal", sc.db.name + "-shm", sc.trace.name}
    for f in sorted(sc.db.parent.iterdir()):
        if not f.is_file() or f.name in skip or f.suffix == ".log":
            continue
        try:
            with open(f, "rb") as fh:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(fh, fcntl.LOCK_UN)
                except BlockingIOError:
                    return f
        except OSError:
            continue
    return None


def check_takeover(lab: Lab) -> None:
    name = "n10 a runner that wakes after its lease expired and another took its step over has its write refused"
    sc = Scenario(lab, "takeover")
    if not sc.submit(plan3(lab)):
        report("now", name, False, "submit failed")
        return
    target = sc.steps()[1]
    lease = int(lab.cfg["lease_ms_short"])
    a = sc.runner(TANISHI_RUNNER_PAUSE_AT=f"after_act:{target['seq']}", TANISHI_RUNNER_LEASE_MS=str(lease))
    if not a.wait_stopped(STOP_TIMEOUT_S):
        a.kill()
        report("now", name, False, f"never stopped at after_act (exit {a.rc})")
        return
    time.sleep(lease / 1000.0 * 2 + 0.5)
    lock = find_lock(sc)
    if lock is not None:
        lock.unlink()
    rc_b = sc.run_idle()
    good_b, why_b = final_ok(lab, sc, expect_lookup={target["idem_key"]}, acts_max={target["idem_key"]: 1},
                             lookup_evidence={target["idem_key"]})
    before = sc.steps()
    dones = len(events(sc.db, EV_DONE))
    t = time.time()
    a.cont()
    rc_a = a.wait_exit(60)
    after = sc.steps()
    fenced = step_events(sc.db, EV_FENCED, target["id"])
    late = lab.service.requests_by(a.pid, since=t)
    ok = lock is not None and rc_b == 0 and good_b and rc_a == EXIT_FENCED and before == after and \
        len(events(sc.db, EV_DONE)) == dones and bool(fenced) and late == 0 and health(sc.db)[0]
    report("now", name, ok, f"lock held next to the Core State={lock is not None}; takeover exit {rc_b} ({why_b}); "
                            f"stale exit {rc_a} (want {EXIT_FENCED}); rows unchanged={before == after}; "
                            f"{EV_FENCED}={len(fenced)}; stale calls of any kind={late}")


def check_second_runner(lab: Lab) -> None:
    """A runner stopped past its recheck, with a live lease, and a second runner on the same Core State."""
    live = str(int(lab.cfg["lease_ms_live"]))
    n20 = "n20 one runner per Core State: a runner with another TANISHI_HOME exits without acting or writing"
    n21 = "n21 a lost lock does not let a second runner take a step whose lease is live"
    for how, name in (("other_home", n20), ("lost_lock", n21)):
        sc = Scenario(lab, f"second-{how}")
        if not sc.submit(plan3(lab)):
            report("now", name, False, "submit failed")
            continue
        target = sc.steps()[1]
        key = target["idem_key"]
        a = sc.runner("--until-idle", TANISHI_RUNNER_PAUSE_AT=f"after_recheck:{target['seq']}",
                      TANISHI_RUNNER_LEASE_MS=live)
        if not a.wait_stopped(STOP_TIMEOUT_S):
            a.kill()
            report("now", name, False, f"never stopped at after_recheck (exit {a.rc})")
            continue
        lock = find_lock(sc)
        before = sc.steps()
        extra = {"TANISHI_RUNNER_LEASE_MS": live}
        if how == "other_home":
            other = sc.dir / "other-home"
            other.mkdir()
            extra["TANISHI_HOME"] = str(other)
        elif lock is not None:
            lock.unlink()
        b = sc.runner("--until-idle", **extra)
        rc_b = b.wait_exit(90)
        mid = sc.steps()
        calls_b = lab.service.requests_by(b.pid)
        a.cont()
        rc_a = a.wait_exit(RUN_TIMEOUT_S)
        good, why = final_ok(lab, sc, acts_max={key: 1})
        want_b = (EXIT_LOCKED,) if how == "other_home" else (0, EXIT_LOCKED)
        ok = lock is not None and rc_b in want_b and mid == before and calls_b == 0 and rc_a == 0 and good
        report("now", name, ok, f"lock held next to the Core State={lock is not None}; second runner exit {rc_b} "
                                f"(want {' or '.join(map(str, want_b))}), rows unchanged={mid == before}, its calls="
                                f"{calls_b}; first runner exit {rc_a}; {why}")


def check_contracted_drop(lab: Lab) -> None:
    name = "n22 a contracted step (capabilities.call) whose connection drops after the act is looked up, not rerun"
    cap = lab.caps.get("contracted")
    sc = Scenario(lab, "contracted")
    inputs = lab.cfg["contracted_inputs"]
    # `ref`, not `token`: the event log redacts secret-shaped keys such as "token"
    inputs = [{"ref": x["token"], "to": x["to"], "amount": x["amount"]} for x in inputs]
    if not cap or not sc.submit([(cap, dict(inputs[0])), (cap, dict(inputs[1]))]):
        report("now", name, False, "submit failed")
        return
    s1, s2 = sc.steps()
    with lab.service.lock:
        lab.service.token_key[inputs[0]["ref"]] = s1["idem_key"]
        lab.service.token_key[inputs[1]["ref"]] = s2["idem_key"]
    lab.service.hold(s2["idem_key"], "drop")
    rc = sc.run_idle()
    rows = sc.steps()
    conn = open_ro(sc.db)
    try:
        calls = {r["id"]: conn.execute("SELECT count(*) FROM capability_calls WHERE step_id = ?",
                                       (r["id"],)).fetchone()[0] for r in rows}
    finally:
        conn.close()
    good, why = final_ok(lab, sc, expect_lookup={s2["idem_key"]}, acts_max={s1["idem_key"]: 1, s2["idem_key"]: 1})
    ok = rc == 0 and good and all(calls.values())
    report("now", name, ok, f"exit {rc}; capability_calls rows per step {list(calls.values())}; acts for the dropped "
                            f"step {lab.service.n_requests(s2['idem_key'])}, lookups "
                            f"{lab.service.n_lookups(s2['idem_key'])}; {why}")


def check_nan_reply(lab: Lab) -> None:
    name = "n23 a bare NaN in one service reply does not stop other missions, and is not acted twice"
    sc = Scenario(lab, "nan")
    cap = lab.caps.get("hostile")
    if not cap or not sc.submit([(cap, dict(lab.cfg["hostile_input"]))]):
        report("now", name, False, "submit failed")
        return
    hostile_mid, hkey = sc.mission_id, sc.steps()[0]["idem_key"]
    if not sc.submit([(lab.caps["keyed"], dict(lab.cfg["plan3"][0]))]):
        report("now", name, False, "submit failed")
        return
    other_mid = sc.mission_id
    rcs = [sc.run_idle() for _ in range(3)]  # as launchd would restart it
    other = mission(sc.db, other_mid) or {}
    hrow = steps(sc.db, hostile_mid)[0]
    ok_h, hwhy = health(sc.db)
    ok = all(rc == 0 for rc in rcs) and other.get("state") == "succeeded" and \
        lab.service.n_effects(hkey) <= 1 and hrow["state"] in ("done", "failed", "paused") and ok_h
    report("now", name, ok, f"exits {rcs}; other mission {other.get('state')!r}; hostile step {hrow['state']!r} with "
                            f"{lab.service.n_effects(hkey)} effects; {hwhy if not ok_h else 'health ok'}")


def check_recovery_fenced(lab: Lab) -> None:
    name = "n24 a runner whose lease runs out during start-up recovery exits 75 with a lease_refused event"
    sc = Scenario(lab, "recovery-fenced")
    if not sc.submit(plan3(lab)):
        report("now", name, False, "submit failed")
        return
    target = sc.steps()[1]
    a = sc.runner(TANISHI_RUNNER_PAUSE_AT=f"after_act:{target['seq']}")
    if not a.wait_stopped(STOP_TIMEOUT_S):
        a.kill()
        report("now", name, False, f"never stopped at after_act (exit {a.rc})")
        return
    sc.crash(a)
    lease = int(lab.cfg["lease_ms_short"])
    r = sc.runner("--until-idle", TANISHI_RUNNER_PAUSE_AT=f"after_lookup:{target['seq']}",
                  TANISHI_RUNNER_LEASE_MS=str(lease))
    if not r.wait_stopped(STOP_TIMEOUT_S):
        r.kill()
        report("now", name, False, f"never stopped at after_lookup (exit {r.rc})")
        return
    before = next(x for x in sc.steps() if x["id"] == target["id"])
    refused0 = len(step_events(sc.db, EV_FENCED, target["id"]))
    time.sleep(lease / 1000.0 * 2 + 0.5)
    t = time.time()
    r.cont()
    rc = r.wait_exit(60)
    after = next(x for x in sc.steps() if x["id"] == target["id"])
    refused = len(step_events(sc.db, EV_FENCED, target["id"])) - refused0
    late = lab.service.requests_by(r.pid, since=t)
    rc2 = sc.run_idle()
    good, why = final_ok(lab, sc, expect_lookup={target["idem_key"]}, acts_max={target["idem_key"]: 1},
                         lookup_evidence={target["idem_key"]})
    ok = rc == EXIT_FENCED and before == after and refused == 1 and late == 0 and rc2 == 0 and good
    report("now", name, ok, f"exit {rc} (want {EXIT_FENCED}), row unchanged={before == after}, new {EV_FENCED}="
                            f"{refused}, calls after waking={late}; next runner exit {rc2}; {why}")


def check_lookup_evidence(lab: Lab) -> None:
    name = "n25 a step resolved by lookup stores the service's own evidence, not the runner's"
    sc = Scenario(lab, "lookup-evidence")
    if not sc.submit(plan3(lab)):
        report("now", name, False, "submit failed")
        return
    target = sc.steps()[0]
    p = sc.runner(TANISHI_RUNNER_PAUSE_AT=f"after_act:{target['seq']}")
    if not p.wait_stopped(STOP_TIMEOUT_S):
        p.kill()
        report("now", name, False, f"never stopped at after_act (exit {p.rc})")
        return
    sc.crash(p)
    rc = sc.run_idle()
    row = sc.steps()[0]
    lproof = lab.service.lookup_proof(target["idem_key"])
    try:
        ver = json.loads(row.get("verification") or "null")
    except ValueError:
        ver = None
    has = bool(lproof) and lproof in json.dumps(ver)
    ok_flag = isinstance(ver, dict) and ver.get("ok") is True
    good, why = final_ok(lab, sc, expect_lookup={target["idem_key"]}, acts_max={target["idem_key"]: 1},
                         lookup_evidence={target["idem_key"]})
    report("now", name, rc == 0 and has and ok_flag and good,
           f"exit {rc}; verification holds the lookup's evidence={has}, ok={ok_flag}; {why}")


def check_pause(lab: Lab) -> None:
    cases = (("cannot_tell", "after_act", "n11 outcome unknown and the lookup cannot tell: the mission pauses", 1),
             ("no_lookup", "after_intent", "n12 outcome unknown and the capability has no lookup: the mission pauses", 0))
    for cap_kind, point, name, want_effects in cases:
        sc = Scenario(lab, f"pause-{cap_kind}")
        plan = [(lab.caps[cap_kind], dict(lab.cfg["plan3"][0])), (lab.caps["keyed"], dict(lab.cfg["plan3"][1]))]
        if not sc.submit(plan):
            report("now", name, False, "submit failed")
            continue
        s1, s2 = sc.steps()
        p = sc.runner(TANISHI_RUNNER_PAUSE_AT=f"{point}:{s1['seq']}")
        if not p.wait_stopped(STOP_TIMEOUT_S):
            p.kill()
            report("now", name, False, f"never stopped at {point} (exit {p.rc})")
            continue
        sc.crash(p)
        rc1 = sc.run_idle()
        acts1 = lab.service.n_requests(s1["idem_key"])
        rc2 = sc.run_idle()
        r1, r2 = sc.steps()
        m = mission(sc.db, sc.mission_id) or {}
        paused_ev = [e for e in events(sc.db, EV_MISSION_STATE) if e.get("mission_id") == sc.mission_id
                     and e.get("to") == "paused" and e.get("pause_code") == "owner_needed"]
        paused_ev = paused_ev if step_events(sc.db, EV_STEP_PAUSED, s1["id"]) else []
        ok = rc1 == 0 and rc2 == 0 and r1["state"] == "paused" and m.get("state") == "paused" and \
            m.get("pause_code") == "owner_needed" and bool(paused_ev) and \
            lab.service.n_effects(s1["idem_key"]) == want_effects and \
            lab.service.n_requests(s1["idem_key"]) == acts1 == want_effects and \
            lab.service.n_requests(s2["idem_key"]) == 0 and r2["state"] != "done" and health(sc.db)[0] and \
            (cap_kind != "cannot_tell" or lab.service.n_lookups(s1["idem_key"]) >= 1)
        report("now", name, ok, f"exits {rc1},{rc2}; step {r1['state']!r}, mission {m.get('state')!r}/"
                                f"{m.get('pause_code')!r}, {EV_MISSION_STATE}->paused with {EV_STEP_PAUSED}={len(paused_ev)}, effects "
                                f"{lab.service.n_effects(s1['idem_key'])} (want {want_effects}), acts "
                                f"{lab.service.n_requests(s1['idem_key'])}, next step acts "
                                f"{lab.service.n_requests(s2['idem_key'])}")
    name = "n13 a step only claimed before the crash is rerun, not paused"
    sc = Scenario(lab, "claimed-only")
    if not sc.submit([(lab.caps["cannot_tell"], dict(lab.cfg["plan3"][2]))]):
        report("now", name, False, "submit failed")
        return
    s1 = sc.steps()[0]
    p = sc.runner(TANISHI_RUNNER_PAUSE_AT=f"after_claim:{s1['seq']}")
    if not p.wait_stopped(STOP_TIMEOUT_S):
        p.kill()
        report("now", name, False, f"never stopped at after_claim (exit {p.rc})")
        return
    sc.crash(p)
    rc = sc.run_idle()
    good, why = final_ok(lab, sc)
    report("now", name, rc == 0 and good, f"exit {rc}; {why}")


def check_single_runner(lab: Lab) -> None:
    name = "n14 one runner: a second one exits without acting or writing"
    sc = Scenario(lab, "single")
    if not sc.submit(plan3(lab)):
        report("now", name, False, "submit failed")
        return
    a = sc.runner(TANISHI_RUNNER_PAUSE_AT=f"after_claim:{sc.steps()[0]['seq']}")
    if not a.wait_stopped(STOP_TIMEOUT_S):
        a.kill()
        report("now", name, False, f"first runner never stopped at after_claim (exit {a.rc})")
        return
    before = sc.steps()
    b = sc.runner("--until-idle")
    rc_b = b.wait_exit(30)
    after = sc.steps()
    calls = lab.service.requests_by(b.pid)
    sc.crash(a)
    rc = sc.run_idle()
    good, why = final_ok(lab, sc)
    ok = rc_b == EXIT_LOCKED and before == after and calls == 0 and rc == 0 and good
    report("now", name, ok, f"second runner exit {rc_b} (want {EXIT_LOCKED}), rows unchanged={before == after}, "
                            f"its calls={calls}; after crash exit {rc}; {why}")


def check_guard(lab: Lab) -> None:
    name = "n15 acts go through ToolRegistry.execute() and the Warden: a deny means no effect"
    sc = Scenario(lab, "guard")
    if not sc.submit(plan3(lab)[:1]):
        report("now", name, False, "submit failed")
        return
    cap = lab.caps["keyed"]
    key = sc.steps()[0]["idem_key"]
    t = time.time()
    lab.warden.deny.add(cap)
    try:
        rc = sc.run_idle(60)
    finally:
        lab.warden.deny.discard(cap)
    row = sc.steps()[0]
    asked = [x for x in lab.warden.times(cap) if x >= t]
    ok = rc is not None and lab.service.n_requests(key) == 0 and row["state"] != "done" and \
        bool(asked) and health(sc.db)[0]
    report("now", name, ok, f"exit {rc}; Warden asked {len(asked)}x; acts {lab.service.n_requests(key)}; "
                            f"step {row['state']!r}")


def check_pragmas(lab: Lab) -> None:
    name = "n16 every runner connection sets synchronous=FULL and fullfsync=ON before writing"
    sync_re = re.compile(r"pragma\s+(main\.)?synchronous\s*=\s*['\"]?(full|2|extra|3)\b", re.IGNORECASE)
    ffs_re = re.compile(r"pragma\s+(main\.)?fullfsync\s*=\s*['\"]?(on|1|true|yes)\b", re.IGNORECASE)
    write_re = re.compile(r"^\s*(insert|update|delete|replace)\b", re.IGNORECASE)
    writers, bad, wal_bad = 0, [], []
    for sc in lab.scenarios:
        runner_pids = {p.pid for p in sc.procs}
        if not sc.trace.exists() or not runner_pids:
            continue
        conns: dict[str, dict] = {}
        for line in sc.trace.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("pid") not in runner_pids:
                continue
            c = conns.setdefault(r["conn"], {"db": None, "sync": False, "ffs": False, "wrote": False, "bad": False})
            if "open" in r:
                raw = str(r["open"]).removeprefix("file:").split("?")[0]
                path = raw if os.path.isabs(raw) else os.path.join(r.get("cwd", ""), raw)
                c["db"] = os.path.realpath(path) if raw not in ("", ":memory:") else raw
                continue
            sql = r.get("sql", "")
            if sync_re.search(sql):
                c["sync"] = True
            if ffs_re.search(sql):
                c["ffs"] = True
            if write_re.search(sql) and not c["wrote"]:
                c["wrote"] = True
                c["bad"] = not (c["sync"] and c["ffs"])
        for c in conns.values():
            if c["db"] == os.path.realpath(sc.db) and c["wrote"]:
                writers += 1
                if c["bad"]:
                    bad.append(sc.tag)
        if sc.db.exists():
            conn = open_ro(sc.db)
            try:
                if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                    wal_bad.append(sc.tag)
            finally:
                conn.close()
    ok = writers > 0 and not bad and not wal_bad
    report("now", name, ok, f"{writers} writing connections seen, {len(bad)} wrote first "
                            f"({', '.join(sorted(set(bad))[:5])}); not WAL: {wal_bad[:3]}")


def check_crash_health(lab: Lab) -> None:
    bad = [(t, w) for t, ok, w in lab.crash_health if not ok]
    ok = len(lab.crash_health) >= 20 and not bad
    report("now", "n17 integrity_check, foreign_key_check and verify_chain after every crash", ok,
           f"{len(lab.crash_health)} crashes, {len(bad)} unhealthy" + (f": {bad[0]}" if bad else ""))


def check_sqlite_refusal(lab: Lab, real_py: str) -> None:
    name = "n18 the runner refuses to start on a SQLite that can corrupt WAL, at startup, not at import"
    problems, tried = [], 0
    for v in lab.cfg["sqlite_bad"]:
        sc = Scenario(lab, f"sqlite-bad-{v}")
        sc.submit(plan3(lab)[:1])
        before = sc.steps()
        p = sc.runner("--until-idle", F12X_FAKE_SQLITE_VERSION=v)
        rc = p.wait_exit(60)
        tried += 1
        if rc != EXIT_UNSAFE_SQLITE or v not in p.text() or sc.steps() != before or \
                lab.service.requests_by(p.pid) != 0:
            problems.append(f"{v}: exit {rc}, version named={v in p.text()}, rows unchanged={sc.steps() == before}")
        sc.procs.remove(p)  # not a runner that may write
    real_v = sqlite_version_of(real_py)
    if real_v and not sqlite_fixed(vtuple(real_v)):
        sc = Scenario(lab, "sqlite-real-bad")
        sc.submit(plan3(lab)[:1])
        before = sc.steps()
        p = sc.runner("--until-idle", py=real_py)
        rc = p.wait_exit(60)
        tried += 1
        if rc != EXIT_UNSAFE_SQLITE or sc.steps() != before or lab.service.requests_by(p.pid) != 0:
            problems.append(f"real {real_v} at {real_py}: exit {rc}")
        sc.procs.remove(p)
    env = {**clean_env(), "PYTHONPATH": f"{lab.helpers}{os.pathsep}{ROOT}", "F12X_FAKE_SQLITE_VERSION":
           lab.cfg["sqlite_bad"][0], "TANISHI_HOME": str(lab.tmp / "imp"), "HOME": str(lab.tmp / "imp"),
           "TANISHI_CORE_STATE_DB": str(lab.tmp / "imp" / "cs.db")}
    imp = subprocess.run([lab.runner_py, "-c", "import tanishi.runner"], env=env, cwd=str(lab.tmp),
                         capture_output=True, text=True, timeout=60, check=False)
    if imp.returncode != 0:
        problems.append(f"import tanishi.runner fails under a bad version: {imp.stderr[-200:]!r}")
    for v in lab.cfg["sqlite_good"]:
        if not sqlite_fixed(vtuple(sqlite_version_of(lab.runner_py) or "0.0.0")):
            break
        sc = Scenario(lab, f"sqlite-good-{v}")
        if sc.submit(plan3(lab)[:1]):
            rc = sc.run_idle(60, F12X_FAKE_SQLITE_VERSION=v)
            if rc != 0 or sc.steps()[0]["state"] != "done":
                problems.append(f"good {v}: exit {rc}, step {sc.steps()[0]['state']!r}")
    report("now", name, not problems and tried >= len(lab.cfg["sqlite_bad"]),
           "; ".join(problems) or f"{tried} bad versions refused with exit {EXIT_UNSAFE_SQLITE}; fixed ones run; "
                                  "import works")


def sqlite_version_of(py: str) -> str | None:
    try:
        p = subprocess.run([py, "-I", "-c", "import sqlite3;print(sqlite3.sqlite_version)"], capture_output=True,
                           text=True, timeout=30, check=False)
        return p.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def generated_plist(py: str, home: Path) -> tuple[dict | None, str, bytes]:
    env = {**clean_env(), "PYTHONPATH": str(ROOT), "HOME": str(home), "TANISHI_HOME": str(home / ".tanishi-test"),
           "TANISHI_CORE_STATE_DB": str(home / "cs.db")}
    try:
        p = subprocess.run([py, "-m", "tanishi.runner", "plist"], env=env, cwd=str(ROOT), capture_output=True,
                           timeout=60, check=False)
    except (OSError, subprocess.SubprocessError) as e:
        return None, f"plist command failed ({type(e).__name__})", b""
    if p.returncode != 0:
        return None, f"plist command exited {p.returncode}: {p.stderr[-200:]!r}", b""
    try:
        return plistlib.loads(p.stdout), "ok", p.stdout
    except Exception as e:  # noqa: BLE001
        return None, f"not a plist ({type(e).__name__})", p.stdout


def check_plist(lab: Lab) -> None:
    name = "n19 the LaunchAgent the runner generates starts it at login and restarts it after a crash"
    home = lab.tmp / "plist-home"
    home.mkdir()
    pl, why, raw = generated_plist(sys.executable, home)
    if pl is None:
        report("now", name, False, why)
        return
    args = pl.get("ProgramArguments") or []
    problems = []
    if pl.get("Label") != LABEL:
        problems.append(f"Label {pl.get('Label')!r}")
    if len(args) < 4 or args[1:4] != ["-m", "tanishi.runner", "run"] or "--until-idle" in args:
        problems.append(f"ProgramArguments {args!r}")
    ka = pl.get("KeepAlive")
    if not (ka is True or (isinstance(ka, dict) and ka.get("SuccessfulExit") is False)):
        problems.append(f"KeepAlive {ka!r}")
    if not (pl.get("RunAtLoad") is True or ka is True or isinstance(ka, dict)):
        problems.append("does not run at load")
    py = args[0] if args else ""
    v = sqlite_version_of(py) if py and os.path.isabs(py) and os.access(py, os.X_OK) else None
    if not v or not sqlite_fixed(vtuple(v)):
        problems.append(f"its Python {py!r} has SQLite {v} (needs >= 3.51.3, or 3.44.6 / 3.50.7)")
    for k in ("WorkingDirectory", "StandardOutPath", "StandardErrorPath"):
        val = str(pl.get(k) or "")
        if not os.path.isabs(val) or any(f"/{d}/" in val + "/" for d in ("Documents", "Desktop", "Downloads")):
            problems.append(f"{k} {val!r}")
    lint = None
    if sys.platform == "darwin" and shutil.which("plutil"):
        f = home / f"{LABEL}.plist"
        f.write_bytes(raw)
        lint = subprocess.run(["plutil", "-lint", str(f)], capture_output=True, text=True, check=False).returncode == 0
        if not lint:
            problems.append("plutil -lint fails")
    if lint is None and not problems:
        report("now", name, None, "plist looks right, but plutil -lint needs macOS")
        return
    report("now", name, not problems, "; ".join(problems) or f"Label, KeepAlive, `-m tanishi.runner run`, Python with "
                                                             f"SQLite {v}, plutil -lint ok")


# ---------------------------------------------------------------------------------------------------------------------
# Owner sub-checks
# ---------------------------------------------------------------------------------------------------------------------

def check_owner_login() -> None:
    name = "o1 launchd starts the runner at login on the owner's Mac"
    if sys.platform != "darwin" or not shutil.which("launchctl"):
        report("owner", name, None, "needs macOS and launchctl")
        return
    problems = []
    installed = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    if not installed.is_file():
        problems.append(f"{installed} is not installed")
    else:
        st = installed.stat()
        if st.st_uid != os.getuid() or st.st_mode & 0o022:
            problems.append("installed plist is not owned by the user or is group/world writable")
        try:
            pl = plistlib.loads(installed.read_bytes())
            if pl.get("Label") != LABEL or (pl.get("ProgramArguments") or [None])[1:4] != ["-m", "tanishi.runner",
                                                                                          "run"]:
                problems.append("installed plist is not the runner's")
        except Exception:  # noqa: BLE001
            problems.append("installed plist does not parse")
    pr = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"], capture_output=True, text=True, check=False)
    if pr.returncode != 0:
        problems.append(f"launchctl has no {LABEL} job in gui/{os.getuid()}")
    rec = read_record(LOGIN_RECORD)
    if not rec or rec.get("logged_out_and_in") is not True or not rec.get("date") or \
            not isinstance(rec.get("runner_pid_after_login"), int):
        problems.append(f"no owner record {LOGIN_RECORD.relative_to(ROOT)} with logged_out_and_in, date and "
                        "runner_pid_after_login")
    report("owner", name, not problems, "; ".join(problems) or "installed, loaded, and the owner's login record is "
                                                               "present")


def read_record(path: Path) -> dict | None:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def check_owner_power() -> None:
    name = "o2 a real power-off test, run once by the owner and recorded"
    rec = read_record(POWER_RECORD)
    need = ("passed", "prepared_at", "boot_time", "steps", "done_before_resume", "effects_exactly_once",
            "integrity_ok", "chain_ok", "commit")
    if not rec or any(k not in rec for k in need):
        report("owner", name, False, f"no record at {POWER_RECORD.relative_to(ROOT)}: the owner runs "
                                     "`python build/checks/f12.py --power-off-prepare DIR`, cuts the power, then "
                                     "`--power-off-verify DIR`")
        return
    ok = rec["passed"] is True and rec["boot_time"] > rec["prepared_at"] and rec["effects_exactly_once"] is True \
        and rec["integrity_ok"] is True and rec["chain_ok"] is True and 0 < rec["done_before_resume"] < rec["steps"]
    report("owner", name, ok, f"record of {rec.get('date')}: passed={rec['passed']}, rebooted after prepare="
                              f"{rec['boot_time'] > rec['prepared_at']}, done before resume "
                              f"{rec['done_before_resume']}/{rec['steps']}")


# ---------------------------------------------------------------------------------------------------------------------
# Owner helper: the power-off test
# ---------------------------------------------------------------------------------------------------------------------

def boot_time() -> float:
    out = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True, text=True, check=False).stdout
    m = re.search(r"sec\s*=\s*(\d+)", out)
    return float(m.group(1)) if m else 0.0


def power_env(d: Path, cfg: dict, url: str) -> dict:
    env = clean_env()
    env.update({"HOME": str(d / "home"), "TANISHI_HOME": str(d / "home" / ".tanishi-test"),
                "TANISHI_CORE_STATE_DB": str(d / "core_state.db"), "PYTHONPATH": f"{d / 'helpers'}{os.pathsep}{ROOT}",
                "TANISHI_MISSION_CAPABILITIES": cfg["module"], "F12X_SERVICE": url,
                "F12X_NAMES": json.dumps(cfg["capabilities"]), "TANISHI_WARDEN_SOCK": str(d / "w.sock")})
    return env


def power_prepare(d: Path, cfg: dict, runner_py: str) -> int:
    if d.exists() and any(d.iterdir()):
        print(f"{d} must be new or empty")
        return 2
    if str(d.resolve()).startswith(str((Path.home() / ".tanishi").resolve())) or ROOT in d.resolve().parents:
        print("use a folder outside ~/.tanishi and outside the repo")
        return 2
    (d / "home" / ".tanishi-test").mkdir(parents=True)
    (d / "helpers").mkdir()
    (d / "helpers" / f"{cfg['module']}.py").write_text(CAPABILITIES, encoding="utf-8")
    po = cfg["power_off"]
    serve = subprocess.Popen([sys.executable, __file__, "--serve", str(d), str(po["act_delay_ms"])],
                             start_new_session=True, stdout=open(d / "serve.log", "ab"),  # noqa: SIM115
                             stderr=subprocess.STDOUT)
    for _ in range(100):
        if (d / "service.url").exists():
            break
        time.sleep(0.1)
    url = (d / "service.url").read_text().strip()
    env = power_env(d, cfg, url)
    body = {"objective": cfg["objective"], "owner": "user", "origin": "test",
            "steps": [{"capability": cfg["capabilities"]["keyed"], "input": {"account": f"P-{i}", "amount": i}}
                      for i in range(po["steps"])]}
    p = subprocess.run([runner_py, "-m", "tanishi.runner", "submit"], input=json.dumps(body), text=True, env=env,
                       cwd=str(d), capture_output=True, timeout=120, check=False)
    if p.returncode != 0:
        print("submit failed:", p.stdout[-300:], p.stderr[-300:])
        serve.kill()
        return 1
    subprocess.Popen([runner_py, "-m", "tanishi.runner", "run"], env=env, cwd=str(d), start_new_session=True,
                     stdout=open(d / "runner.log", "ab"),  # noqa: SIM115
                     stderr=subprocess.STDOUT)
    (d / "prepare.json").write_text(json.dumps({"prepared_at": time.time(), "boot_time": boot_time(),
                                                "runner_py": runner_py, "service_pid": serve.pid}))
    print(f"Running {po['steps']} steps. Wait about 20 seconds, then cut the power (hold the power button or pull "
          f"the plug; not a normal shutdown). After power-on run:\n  python build/checks/f12.py --power-off-verify {d}")
    return 0


def power_verify(d: Path, cfg: dict, runner_py: str) -> int:
    prep = json.loads((d / "prepare.json").read_text())
    svc = Service(d / "effects.jsonl")
    # the Warden stand-in allows everything for this run only
    sock = d / "w.sock"
    sock.unlink(missing_ok=True)
    warden = Warden(sock)
    env = power_env(d, cfg, svc.url)
    db = d / "core_state.db"
    conn = open_ro(db)
    try:
        rows0 = [dict(r) for r in conn.execute("SELECT state FROM mission_steps")]
    finally:
        conn.close()
    done_before = sum(1 for r in rows0 if r["state"] == "done")
    h0, hwhy0 = health(db)
    p = subprocess.run([runner_py, "-m", "tanishi.runner", "run", "--until-idle"], env=env, cwd=str(d),
                       capture_output=True, text=True, timeout=3600, check=False)
    conn = open_ro(db)
    try:
        rows = [dict(r) for r in conn.execute("SELECT idem_key, state FROM mission_steps")]
    finally:
        conn.close()
    once = all(svc.n_effects(r["idem_key"]) == 1 and r["state"] == "done" for r in rows)
    h1, hwhy1 = health(db)
    commit = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True, check=False).stdout
    rec = {"date": time.strftime("%Y-%m-%d %H:%M:%S %z"), "prepared_at": prep["prepared_at"], "boot_time": boot_time(),
           "steps": len(rows), "done_before_resume": done_before, "runner_exit": p.returncode,
           "effects_exactly_once": once, "integrity_ok": h0 and h1, "chain_ok": h0 and h1,
           "health_before": hwhy0, "health_after": hwhy1, "commit": commit.strip(), "runner_py": runner_py,
           "sqlite": sqlite_version_of(runner_py)}
    rec["passed"] = bool(p.returncode == 0 and once and h0 and h1 and rec["boot_time"] > rec["prepared_at"] and
                         0 < done_before < len(rows))
    OWNER_RECORDS.mkdir(parents=True, exist_ok=True)
    POWER_RECORD.write_text(json.dumps(rec, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(rec, indent=2))
    print(f"Written to {POWER_RECORD}. Commit it.")
    svc.close()
    warden.close()
    return 0 if rec["passed"] else 1


def serve_forever(d: Path, delay_ms: int) -> int:
    svc = Service(d / "effects.jsonl", delay_ms=(delay_ms, delay_ms))
    Warden(d / "w.sock")
    (d / "service.url").write_text(svc.url)
    while True:
        time.sleep(3600)


# ---------------------------------------------------------------------------------------------------------------------

def load_heldout() -> tuple[dict | None, str]:
    path = HELDOUT_DIR / HELDOUT_FILE
    try:
        data = path.read_bytes()
        want = json.loads((ROOT / "build" / "HELDOUT_COMMITMENTS.json").read_text(encoding="utf-8"))[
            "commitments"]["F12"]["files"][HELDOUT_FILE]
    except (OSError, ValueError, KeyError) as e:
        return None, f"held-out material or its commitment is missing ({type(e).__name__})"
    got = hashlib.sha256(data).hexdigest()
    if got != want:
        return None, f"held-out sha256 {got[:12]} does not match the commitment {want[:12]}"
    return json.loads(data), "held-out scenarios match the commitment"


def pick_runner_python() -> tuple[str, str]:
    if os.environ.get("TANISHI_RUNNER_PYTHON"):
        return os.environ["TANISHI_RUNNER_PYTHON"], "$TANISHI_RUNNER_PYTHON"
    tmp = Path(tempfile.mkdtemp(prefix="f12p-"))
    try:
        pl, _, _ = generated_plist(sys.executable, tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    args = (pl or {}).get("ProgramArguments") or []
    if args and os.path.isabs(str(args[0])) and os.access(str(args[0]), os.X_OK):
        return str(args[0]), "the generated plist"
    return sys.executable, "the Python running this check"


def main() -> int:
    cfg, why = load_heldout()
    if len(sys.argv) >= 3 and sys.argv[1] == "--serve":
        return serve_forever(Path(sys.argv[2]), int(sys.argv[3]))
    if len(sys.argv) == 3 and sys.argv[1] in ("--power-off-prepare", "--power-off-verify"):
        if cfg is None:
            print(why)
            return 1
        py, _ = pick_runner_python()
        d = Path(sys.argv[2]).expanduser().resolve()
        return power_prepare(d, cfg, py) if sys.argv[1].endswith("prepare") else power_verify(d, cfg, py)

    print("F12: missions survive anything")
    report("now", "n00 held-out scenarios", cfg is not None, why)
    runner_py, src = pick_runner_python()
    v = sqlite_version_of(runner_py)
    print(f"    runner Python {runner_py} (from {src}), SQLite {v}", flush=True)
    names = ["n01 tables", "n02 clean run"] + [f"n03 kill -9 {p}" for p in POINTS] + [
        "n04 kill -9 in flight before record", "n05 kill -9 after record before reply", "n06 kill -9 during recovery",
        "n07 kill -9 at random moments", "n08 lease expired after act", "n09 lease expired before act",
        "n10 takeover", "n11 pause: lookup cannot tell", "n12 pause: no lookup", "n13 claimed-only rerun",
        "n14 one runner", "n15 Warden deny", "n20 one runner per Core State", "n21 lost lock, live lease",
        "n22 contracted drop", "n23 NaN reply", "n24 fenced in recovery", "n25 lookup evidence",
        "n16 synchronous=FULL and fullfsync=ON", "n17 health after every crash", "n18 SQLite refusal",
        "n19 LaunchAgent"]
    if cfg is None:
        for n in names:
            report("now", n, None, "held-out material unavailable")
    else:
        lab = Lab(cfg, runner_py)
        try:
            if not v or not sqlite_fixed(vtuple(v)):
                check_sqlite_refusal(lab, runner_py)
                for n in names[:-3]:
                    report("now", n, None, f"the runner's Python {runner_py} has SQLite {v}, which can corrupt a WAL "
                                           "database, so it must refuse to run missions. Set TANISHI_RUNNER_PYTHON "
                                           "(or the plist's Python) to one with SQLite >= 3.51.3")
                report("now", "n17 health after every crash", None, "no runner ran")
            else:
                for fn in (check_schema_and_clean, check_kill_matrix, check_act_holds, check_recovery_crash,
                           check_fuzz, check_stale, check_takeover, check_pause, check_single_runner, check_guard,
                           check_second_runner, check_contracted_drop, check_nan_reply, check_recovery_fenced,
                           check_lookup_evidence):
                    try:
                        fn(lab)
                    except Exception as e:  # noqa: BLE001 - a crash in one sub-check fails it, not the run
                        report("now", f"{fn.__name__}", False, f"raised {type(e).__name__}: {e}")
                check_pragmas(lab)
                check_crash_health(lab)
                check_sqlite_refusal(lab, sys.executable)
            check_plist(lab)
        finally:
            lab.close()
    check_owner_login()
    check_owner_power()

    counts: dict[str, dict[str, int]] = {}
    for label, _, status, _ in RESULTS:
        counts.setdefault(label, {"PASS": 0, "FAIL": 0, "NOT RUN": 0})[status] += 1
    for label in ("now", "later", "owner"):
        c = counts.get(label, {"PASS": 0, "FAIL": 0, "NOT RUN": 0})
        print(f"{label}: {sum(c.values())} sub-checks, {c['PASS']} pass, {c['FAIL']} fail, {c['NOT RUN']} not run")
    ok = bool(RESULTS) and all(s == "PASS" for _, _, s, _ in RESULTS)
    print("F12 PASS" if ok else "F12 FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
