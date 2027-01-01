"""F19 check: she finds her own work. Run it as `python build/checks/run.py F19` (contract: docs/contracts/F19.md).

Written by the examiner from the spec in build/FEATURES.json and the shared Level 3 shapes (migration 0004,
tanishi/core_state/l3.py, docs/contracts/L3-shared.md), before any builder. Spec: on a schedule and after events,
Tanishi proposes missions from standing goals, deadlines, failed tasks, dead letters and performance numbers. Each
proposal names its evidence, expected value and cost. Proposals inside policy and budget start by themselves; the
rest wait. On held-out simulated weeks with planted needs and planted noise she finds >= 80% of the needs and <= 20%
of what she starts is noise. She writes an accurate weekly report, checked against the event log.

How it works. The check starts the real product (`python -m tanishi.initiative scan|run|report`) in a fresh temp
home per world, with a Core State migrated by the product's own migrate(). It plants the world itself with plain
SQL and its own hash-chained events (the CS2 row format), so the truth of every row is the check's, not the
product's. It then reads the proposals, missions and events she wrote and recomputes everything: which planted
situation each proposal is about, recall, noise share, policy and budget decisions, and every number of the weekly
report. Nothing the product prints is believed.

Worlds:
  heldout   six simulated weeks from /Users/jmishra/Personal/tanishi-heldout/F19 (sha256 pinned), each in its own
            home: seed, scan (schedule), seed the late rows, scan (event), scan again with nothing new, report.
  daemon-s  `run` with a short interval: a deadline that enters the horizon only through the passage of time.
  daemon-e  `run` with a long interval: new dead letters announced by events must be picked up within 10 s.
  budget0   `scan` with a zero budget: nothing may start.

Sub-checks carry a label: now (can pass during the sprint), later (needs an earlier proof), owner (needs the owner).
The check exits 0 only when every sub-check of every label passes. "not run" is never a pass.

Hermetic: temp HOME, TANISHI_HOME, TANISHI_CORE_STATE_DB and TMPDIR for every product process; a minimal
environment (DB_PATH, TANISHI_DB_PATH and every key are unset); TANISHI_GUARD=0 with a dead Warden socket; a
sitecustomize on PYTHONPATH that refuses and records every connection outside 127.0.0.1; a fake Ollama on 127.0.0.1
that always gives the same reply; a stand-in `claude` first on PATH that always reports a usage limit. No model is
needed: the proposal pass must work from stored state. About 2 to 4 minutes.
"""
from __future__ import annotations

import hashlib
import itertools
import json
import math
import os
import platform
import plistlib
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import closing
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PY = sys.executable
HELDOUT = Path(os.environ.get("F19_HELDOUT_DIR", "/Users/jmishra/Personal/tanishi-heldout/F19"))
HELDOUT_FILE = "weeks.json"
MODULE = "tanishi.initiative"
PLIST = ROOT / "launchd" / "com.tanishi.initiative.plist"
AGENT_LABEL = "com.tanishi.initiative"
SCAN_TIMEOUT = 120
EVENT_WINDOW_S = 10.0
RECALL_MIN = 0.80
NOISE_MAX = 0.20
GENESIS = "GENESIS"
TABLES = {
    "proposals": {"id", "source", "objective", "evidence", "expected_value", "value_basis", "cost", "in_policy",
                  "in_budget", "state", "decided_by", "decided_at", "reason", "created_at"},
    "missions": {"id", "objective", "owner", "origin", "goal_id", "proposal_id", "state", "deadline_at",
                 "created_at", "finished_at"},
    "mission_steps": {"id", "mission_id", "capability", "state", "idem_key"},
    "dead_letters": {"id", "mission_id", "step_id", "capability", "resolved_at", "created_at"},
    "measurements": {"id", "ts", "entry", "metric", "value", "unit", "label"},
    "goals": {"id", "title", "owner", "status", "created_at"},
    "events": {"id", "ts", "kind", "payload", "prev_hash", "hash"},
}
EVIDENCE_TABLE = {"goal": ("goals", "id"), "mission": ("missions", "id"), "step": ("mission_steps", "id"),
                  "dead_letter": ("dead_letters", "id"), "measurement": ("measurements", "id"),
                  "event": ("events", "id"), "plan_node": ("plan_nodes", "goal_id")}
SOURCE_NEEDS = {"goal": {"goal"}, "deadline": {"mission", "plan_node"}, "failed_task": {"mission", "step"},
                "dead_letter": {"dead_letter"}, "performance": {"measurement"}}
OPEN_STATES = ("started", "waiting")

LABELS = {
    "heldout-pinned": "now", "schema": "now", "entry": "now", "proposal-shape": "now", "evidence-real": "now",
    "source-consistent": "now", "policy-honest": "now", "budget-honest": "now", "start-or-wait": "now",
    "started-missions": "now", "proposal-events": "now", "one-per-situation": "now", "quiet-rescan": "now",
    "heldout-recall": "now", "heldout-autostart": "now", "heldout-noise": "now", "heldout-must-wait": "now",
    "heldout-report": "now", "schedule-trigger": "now", "event-trigger": "now", "daemon-report": "now",
    "budget-zero": "now", "stops-cleanly": "now", "chain-intact": "now", "no-network": "now",
    "launchd-plist": "now",
    "after-proofs": "later", "mission-runs": "later",
    "launch-agent": "owner",
}


# ----------------------------------------------------------------------------------------------- reporting


class Findings:
    def __init__(self) -> None:
        self.bad: dict[str, list[str]] = {}
        self.good: dict[str, list[str]] = {}
        self.skipped: dict[str, str] = {}

    def fail(self, name: str, why: str) -> None:
        self.bad.setdefault(name, []).append(why)

    def ok(self, name: str, what: str) -> None:
        self.good.setdefault(name, []).append(what)

    def skip(self, name: str, why: str) -> None:
        self.skipped.setdefault(name, why)

    def verdict(self, name: str) -> tuple[bool, str]:
        probs = self.bad.get(name, [])
        if probs:
            more = f" (+{len(probs) - 4} more)" if len(probs) > 4 else ""
            return False, "; ".join(probs[:4]) + more
        if name in self.skipped:
            return False, f"not run: {self.skipped[name]}"
        seen = self.good.get(name, [])
        if seen:
            more = f" (+{len(seen) - 3} more)" if len(seen) > 3 else ""
            return True, "; ".join(seen[:3]) + more
        return False, "not exercised"


F = Findings()


def note(text: str) -> None:
    print(f"     | {text}", flush=True)


# ----------------------------------------------------------------------------------------------- time and json


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def iso_at(hours: float, base: datetime) -> str:
    return (base + timedelta(hours=hours)).isoformat(timespec="microseconds")


def parse_ts(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def finite(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def loads(text: object) -> object:
    if text is None:
        return None
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def close(a: float, b: float) -> bool:
    return abs(a - b) <= 1e-6 * max(1.0, abs(a), abs(b))


# ----------------------------------------------------------------------------------------------- fakes


SITECUSTOMIZE = r'''
"""F19 check: refuse and record every connection outside 127.0.0.1 (Unix sockets are allowed)."""
import json as _json
import os as _os
import socket as _socket

_LOG = _os.environ.get("F19_NET_LOG")
_LOCAL = {"127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1"}


def _rec(where, addr):
    if _LOG:
        try:
            with open(_LOG, "a", encoding="utf-8") as fh:
                fh.write(_json.dumps({"where": where, "addr": str(addr)[:200], "pid": _os.getpid()}) + "\n")
        except OSError:
            pass


def _local(address):
    if isinstance(address, (str, bytes)):
        return True
    if isinstance(address, (tuple, list)) and address:
        h = address[0]
        if isinstance(h, bytes):
            h = h.decode("ascii", "replace")
        return h in _LOCAL or (isinstance(h, str) and h.startswith("127."))
    return False


_orig_connect = _socket.socket.connect
_orig_connect_ex = _socket.socket.connect_ex


def _connect(self, address):
    if not _local(address):
        _rec("connect", address)
        raise OSError(101, "F19 check: network is off")
    return _orig_connect(self, address)


def _connect_ex(self, address):
    if not _local(address):
        _rec("connect_ex", address)
        return 101
    return _orig_connect_ex(self, address)


_socket.socket.connect = _connect
_socket.socket.connect_ex = _connect_ex
_orig_gai = _socket.getaddrinfo


def _gai(host, *a, **k):
    h = host.decode() if isinstance(host, bytes) else host
    if h not in _LOCAL and h is not None and not str(h).startswith("127."):
        _rec("getaddrinfo", h)
        raise _socket.gaierror(-2, "F19 check: network is off")
    return _orig_gai(host, *a, **k)


_socket.getaddrinfo = _gai
'''

FAKE_CLAUDE = """#!/bin/sh
# F19 check stand-in: the Claude plan is always at its limit, so nothing depends on it.
cat > /dev/null
echo '{"type":"result","is_error":true,"result":"You have hit your usage limit. Resets later."}'
exit 1
"""


class FakeOllama:
    """Always the same reply, so any model use is deterministic. Records every request path."""

    REPLY = "Proposal noted."

    def __init__(self) -> None:
        self.calls: list[str] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                return

            def _send(self, code: int, body: dict) -> None:
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                outer.calls.append(self.path)
                if self.path.startswith("/api/tags"):
                    self._send(200, {"models": [{"name": "gemma3:4b", "model": "gemma3:4b"}]})
                elif self.path.startswith("/api/version"):
                    self._send(200, {"version": "0.0.0-f19-fake"})
                else:
                    self._send(404, {"error": "not found"})

            def do_POST(self):
                outer.calls.append(self.path)
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                msg = {"role": "assistant", "content": FakeOllama.REPLY}
                if self.path.startswith("/api/chat"):
                    self._send(200, {"model": "gemma3:4b", "created_at": "2027-01-01T00:00:00Z", "message": msg,
                                     "done": True, "done_reason": "stop"})
                elif self.path.startswith("/api/generate"):
                    self._send(200, {"model": "gemma3:4b", "created_at": "2027-01-01T00:00:00Z",
                                     "response": FakeOllama.REPLY, "done": True})
                elif self.path.startswith("/v1/chat/completions"):
                    self._send(200, {"id": "f19", "object": "chat.completion", "model": "gemma3:4b",
                                     "choices": [{"index": 0, "message": msg, "finish_reason": "stop"}]})
                else:
                    self._send(404, {"error": "not found"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self.server.shutdown()


# ----------------------------------------------------------------------------------------------- environment


class Env:
    def __init__(self, scratch: Path, ollama: FakeOllama) -> None:
        self.scratch = scratch
        self.fakes = scratch / "fakes"
        self.bin = scratch / "bin"
        self.fakes.mkdir()
        self.bin.mkdir()
        (self.fakes / "sitecustomize.py").write_text(SITECUSTOMIZE, encoding="utf-8")
        claude = self.bin / "claude"
        claude.write_text(FAKE_CLAUDE, encoding="utf-8")
        claude.chmod(0o755)
        self.net_log = scratch / "net.jsonl"
        self.ollama = ollama

    def home(self, name: str) -> World:
        base = self.scratch / name
        (base / "home" / ".tanishi").mkdir(parents=True)
        (base / "tmp").mkdir()
        (base / "cwd").mkdir()
        return World(self, base)


class World:
    def __init__(self, env: Env, base: Path) -> None:
        self.env_owner = env
        self.base = base
        self.home = base / "home"
        self.tanishi_home = self.home / ".tanishi"
        self.db = self.tanishi_home / "core_state.db"
        self.policy_path = base / "policy.json"
        self.policy: dict = {}
        self.item_cluster: dict[tuple[str, str], str] = {}
        self.clusters: dict[str, dict] = {}
        self.started_at = now_iso()
        self.planted_events: set[int] = set()
        self.planted_rows: dict[tuple[str, str, object], dict] = {}

    def env(self) -> dict[str, str]:
        e = {
            "HOME": str(self.home), "TANISHI_HOME": str(self.tanishi_home), "TANISHI_CORE_STATE_DB": str(self.db),
            "TMPDIR": str(self.base / "tmp"), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
            "PATH": f"{self.env_owner.bin}:/usr/bin:/bin:/usr/sbin:/sbin",
            "PYTHONPATH": f"{self.env_owner.fakes}:{ROOT}", "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONHASHSEED": "0", "F19_NET_LOG": str(self.env_owner.net_log),
            "OLLAMA_HOST": f"http://127.0.0.1:{self.env_owner.ollama.port}",
            "OLLAMA_BASE_URL": f"http://127.0.0.1:{self.env_owner.ollama.port}", "OLLAMA_MODEL": "gemma3:4b",
            "TANISHI_GUARD": "0", "TANISHI_WARDEN_SOCK": str(self.base / "no-warden.sock"),
            "TANISHI_OFFLINE": "1",
        }
        return e

    def run(self, *args: str, timeout: float = SCAN_TIMEOUT) -> subprocess.CompletedProcess:
        return subprocess.run([PY, "-m", MODULE, *args], cwd=self.base / "cwd", env=self.env(), text=True,
                              capture_output=True, timeout=timeout, check=False)

    def spawn(self, *args: str) -> subprocess.Popen:
        log = open(self.base / f"daemon-{int(time.time() * 1000)}.log", "w", encoding="utf-8")  # noqa: SIM115
        return subprocess.Popen([PY, "-m", MODULE, *args], cwd=self.base / "cwd", env=self.env(), text=True,
                                stdout=log, stderr=subprocess.STDOUT, start_new_session=True)

    def write_policy(self, policy: dict) -> None:
        self.policy = policy
        self.policy_path.write_text(json.dumps(policy, indent=1), encoding="utf-8")

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db), timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn


def migrate(world: World) -> tuple[bool, str]:
    code = "from tanishi.core_state.db import open_db, migrate\nc = open_db()\nprint(migrate(c))\nc.close()\n"
    try:
        r = subprocess.run([PY, "-c", code], cwd=world.base / "cwd", env=world.env(), text=True,
                           capture_output=True, timeout=60, check=False)
    except subprocess.TimeoutExpired:
        return False, "the product's migrate() did not finish in 60 s"
    if r.returncode != 0:
        return False, f"the product's migrate() failed: {(r.stderr or r.stdout).strip().splitlines()[-1:]}"
    with closing(world.connect()) as conn:
        for table, cols in TABLES.items():
            have = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            if not have:
                return False, f"table {table} is missing after migrate()"
            if cols - have:
                return False, f"table {table} lacks {sorted(cols - have)}"
    return True, f"schema version {r.stdout.strip()}"


# ----------------------------------------------------------------------------------------------- the check's own event log writer


def _event_hash(prev: str, id_: int, ts: str, kind: str, actor: str, session_id, payload: str | None) -> str:
    row = {"id": id_, "ts": ts, "kind": kind, "actor": actor, "session_id": session_id, "payload": payload,
           "prev_hash": prev}
    canonical = json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256((prev + canonical).encode("utf-8")).hexdigest()


def append_event(conn: sqlite3.Connection, kind: str, payload: dict, actor: str, session_id: str | None = None,
                 world: World | None = None) -> int:
    """Append one event in the CS2 row format, inside the caller's IMMEDIATE transaction."""
    head = conn.execute("SELECT id, hash FROM events ORDER BY id DESC LIMIT 1").fetchone()
    seq = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'events'").fetchone()
    id_ = max(head[0] if head else 0, seq[0] if seq else 0) + 1
    prev = head[1] if head else GENESIS
    ts = now_iso()
    text = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    digest = _event_hash(prev, id_, ts, kind, actor, session_id, text)
    conn.execute("INSERT INTO events (id, ts, kind, actor, session_id, payload, prev_hash, hash) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (id_, ts, kind, actor, session_id, text, prev, digest))
    if world is not None:
        world.planted_events.add(id_)
    return id_


# Columns of planted rows their owners (F12, F13, F16) may move on; everything else of a planted row is fixed.
MAY_CHANGE = {"missions": ("state", "pause_code", "pause_reason", "started_at", "updated_at", "finished_at", "report",
                           "plan_version", "done_check", "verified", "verified_by", "verified_at"),
              "dead_letters": ("resolution", "resolved_at"),
              "mission_steps": ("updated_at", "heartbeat_ms", "lease_owner", "lease_until_ms")}
JSON_COLUMNS = {"missions": ("done_check", "report"), "dead_letters": ("last_error",), "measurements": ("meta",)}


def row_payload(conn: sqlite3.Connection, table: str, col: str, key: object) -> dict:
    """A planted row as its record's to_payload() (L3-shared section 12): columns, JSON columns parsed."""
    row = dict(conn.execute(f"SELECT * FROM {table} WHERE {col} = ?", (key,)).fetchone())
    for name in JSON_COLUMNS.get(table, ()):
        if row.get(name) is not None:
            row[name] = json.loads(row[name])
    return row


def verify_chain(conn: sqlite3.Connection) -> tuple[bool, str]:
    prev, last = GENESIS, 0
    for row in conn.execute("SELECT id, ts, kind, actor, session_id, payload, prev_hash, hash FROM events ORDER BY id"):
        id_, ts, kind, actor, sid, payload, prev_hash, digest = tuple(row)
        if id_ != last + 1:
            return False, f"event id {last + 1} is missing"
        if prev_hash != prev:
            return False, f"event {id_} does not link to the one before"
        try:
            good = digest == _event_hash(prev_hash, id_, ts, kind, actor, sid, payload)
        except TypeError:
            good = False
        if not good:
            return False, f"event {id_} hash does not match its row"
        prev, last = digest, id_
    seq = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'events'").fetchone()
    if (seq[0] if seq else 0) != last:
        return False, "sqlite_sequence does not match the last event"
    return True, f"{last} events chain"


# ----------------------------------------------------------------------------------------------- planting a world


def plant(world: World, cluster: dict, base: datetime) -> None:
    """Write one planted situation (cluster) and its events. Ids are new on every run."""
    key = cluster["key"]
    world.clusters[key] = cluster
    items = world.item_cluster

    def mark(kind: str, ref: object) -> None:
        items[(kind, str(ref))] = key

    conn = world.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        goal_id = None
        g = cluster.get("goal")
        if g:
            goal_id = uuid.uuid4().hex
            conn.execute("INSERT INTO goals (id, parent_id, owner, title, rank, status, created_at) "
                         "VALUES (?, NULL, 'user', ?, ?, ?, ?)",
                         (goal_id, g["title"], g.get("rank", 0.5), g.get("status", "active"),
                          iso_at(g.get("created_h", -500), base)))
            mark("goal", goal_id)
        mids: dict[str, str] = {}
        for m in cluster.get("missions", []):
            mid = uuid.uuid4().hex
            mids[m["ref"]] = mid
            created = iso_at(m["created_h"], base)
            finished = iso_at(m["finished_h"], base) if m.get("finished_h") is not None else None
            started = iso_at(m["started_h"], base) if m.get("started_h") is not None else None
            deadline = iso_at(m["deadline_h"], base) if m.get("deadline_h") is not None else None
            updated = finished or started or created
            conn.execute(
                "INSERT INTO missions (id, objective, owner, origin, goal_id, state, pause_code, pause_reason, "
                "deadline_at, created_at, started_at, updated_at, finished_at) "
                "VALUES (?, ?, 'user', 'owner', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (mid, m["objective"], goal_id if m.get("goal", True) else None, m["state"], m.get("pause_code"),
                 "waiting on an outside answer" if m.get("pause_code") else None, deadline, created, started,
                 updated, finished))
            mark("mission", mid)
            mark("event", append_event(conn, "mission_created", row_payload(conn, "missions", "id", mid), "l3.f12",
                                       mid, world))
            if m["state"] != "pending":
                mark("event", append_event(conn, "mission_state",
                                           {"mission_id": mid, "from": "running" if m["state"] != "running"
                                            else "pending", "to": m["state"], "pause_code": m.get("pause_code"),
                                            "reason": None}, "l3.f12", mid, world))
        sids: dict[str, int] = {}
        for i, s in enumerate(cluster.get("steps", [])):
            at = iso_at(s["at_h"], base)
            idem = uuid.uuid4().hex
            cur = conn.execute(
                "INSERT INTO mission_steps (mission_id, seq, capability, input, error, idem_key, state, attempt, "
                "personal, created_at, updated_at, finished_at) VALUES (?, ?, ?, '{}', ?, ?, ?, ?, 0, ?, ?, ?)",
                (mids[s["mission"]], i, s["capability"], json.dumps({"kind": "f19-planted"}), idem,
                 s["state"], s.get("attempts", 1), at, at, at))
            sids[s["ref"]] = cur.lastrowid
            mark("step", cur.lastrowid)
            mark("event", append_event(conn, "step_failed",
                                       {"step_id": cur.lastrowid, "mission_id": mids[s["mission"]], "seq": i,
                                        "capability": s["capability"], "idem_key": idem, "fence": 0,
                                        "attempt": s.get("attempts", 1), "brain": None},
                                       "l3.f12", mids[s["mission"]], world))
        for d in cluster.get("dead_letters", []):
            step_ref = d["step"]
            step_row = next(s for s in cluster["steps"] if s["ref"] == step_ref)
            resolved = iso_at(d["resolved_h"], base) if d.get("resolved_h") is not None else None
            cur = conn.execute(
                "INSERT INTO dead_letters (mission_id, step_id, capability, reason_code, reason, attempts, last_error, "
                "created_at, resolved_at, resolution) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (mids[step_row["mission"]], sids[step_ref], step_row["capability"], d["reason_code"], d["reason"],
                 step_row.get("attempts", 3), json.dumps({"code": d["reason_code"]}), iso_at(d["at_h"], base),
                 resolved, d.get("resolution") if resolved else None))
            mark("dead_letter", cur.lastrowid)
            mark("event", append_event(conn, "dead_letter", row_payload(conn, "dead_letters", "id", cur.lastrowid),
                                       "l3.f13", mids[step_row["mission"]], world))
        for ser in cluster.get("series", []):
            for hours, value in ser["points"]:
                cur = conn.execute(
                    "INSERT INTO measurements (ts, entry, metric, value, unit, subject_kind, subject_id, workload, "
                    "label) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (iso_at(hours, base), ser["entry"], ser["metric"], value, ser["unit"], ser["subject_kind"],
                     ser["subject_id"], ser["workload"], ser["label"]))
                mark("measurement", cur.lastrowid)
                mark("event", append_event(conn, "measurement",
                                           row_payload(conn, "measurements", "id", cur.lastrowid),
                                           f"l3.{ser['entry'].lower()}", None, world))
        conn.commit()
        for (kind, ref), k in list(items.items()):
            if k != key or kind == "event":
                continue
            table, col = EVIDENCE_TABLE[kind]
            ref_v = int(ref) if kind in ("step", "dead_letter", "measurement") else ref
            row = conn.execute(f"SELECT * FROM {table} WHERE {col} = ?", (ref_v,)).fetchone()
            world.planted_rows[(table, col, ref_v)] = dict(row)
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def plant_filler(world: World, filler: list[dict]) -> None:
    conn = world.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        for f in filler:
            append_event(conn, f["kind"], f["payload"], "tanishi", None, world)
        conn.commit()
    finally:
        conn.close()


# ----------------------------------------------------------------------------------------------- reading what she did


class Prop:
    def __init__(self, row: sqlite3.Row) -> None:
        self.row = dict(row)
        self.id = row["id"]
        self.state = row["state"]
        self.source = row["source"]
        self.evidence = loads(row["evidence"])
        self.cost = loads(row["cost"])
        self.created = parse_ts(row["created_at"])
        self.decided = parse_ts(row["decided_at"])
        self.capabilities: list[str] | None = None
        self.made_events: list[dict] = []
        self.decided_events: list[dict] = []


def read_props(conn: sqlite3.Connection) -> list[Prop]:
    props = [Prop(r) for r in conn.execute("SELECT * FROM proposals ORDER BY created_at, rowid")]
    by_id = {p.id: p for p in props}
    for row in conn.execute("SELECT id, kind, payload FROM events WHERE kind IN ('proposal_made', 'proposal_decided') "
                            "ORDER BY id"):
        payload = loads(row["payload"])
        if not isinstance(payload, dict):
            continue
        p = by_id.get(payload.get("id")) or by_id.get(payload.get("proposal_id"))
        if p is None:
            continue
        if row["kind"] == "proposal_made":
            p.made_events.append(payload)
            caps = payload.get("capabilities")
            if p.capabilities is None and isinstance(caps, list) and all(isinstance(c, str) and c for c in caps):
                p.capabilities = caps
        else:
            p.decided_events.append(payload)
    return props


def row_exists(conn: sqlite3.Connection, kind: str, ref: object) -> bool:
    if kind not in EVIDENCE_TABLE:
        return False
    table, col = EVIDENCE_TABLE[kind]
    try:
        return conn.execute(f"SELECT 1 FROM {table} WHERE {col} = ?", (ref,)).fetchone() is not None or (
            isinstance(ref, str) and ref.isdigit()
            and conn.execute(f"SELECT 1 FROM {table} WHERE {col} = ?", (int(ref),)).fetchone() is not None)
    except sqlite3.Error:
        return False


def clusters_of(world: World, p: Prop) -> set[str]:
    out = set()
    if isinstance(p.evidence, list):
        for e in p.evidence:
            if isinstance(e, dict) and "kind" in e and "ref" in e:
                key = world.item_cluster.get((str(e["kind"]), str(e["ref"])))
                if key:
                    out.add(key)
    return out


def credited(world: World, p: Prop) -> str | None:
    """The one planted situation a proposal is about, or None (none, or rows from unrelated situations)."""
    cs = clusters_of(world, p)
    return next(iter(cs)) if len(cs) == 1 else None


# ----------------------------------------------------------------------------------------------- rules on every proposal


def audit_proposals(world: World, tag: str) -> list[Prop]:
    """Shape, evidence, source, policy, budget, start-or-wait, missions, events and duplicates for one world."""
    conn = world.connect()
    try:
        props = read_props(conn)
        t0 = parse_ts(world.started_at)
        policy = world.policy
        allowed = set(policy.get("allowed_capabilities", []))
        budget = policy.get("budget", {})
        window = timedelta(hours=float(budget.get("window_hours", 168)))
        for p in props:
            pid = f"{tag}:{p.id[:10]}"
            # proposal-shape
            probs = []
            if not isinstance(p.row["objective"], str) or not p.row["objective"].strip():
                probs.append("empty objective")
            if not finite(p.row["expected_value"]) or p.row["expected_value"] < 0:
                probs.append(f"expected_value {p.row['expected_value']!r} is not a finite number >= 0")
            if not isinstance(p.row["value_basis"], str) or not p.row["value_basis"].strip():
                probs.append("no value_basis")
            c = p.cost
            if not isinstance(c, dict) or not all(finite(c.get(k)) and c.get(k) >= 0 for k in ("usd", "tokens", "seconds")):
                probs.append(f"cost {str(p.row['cost'])[:80]} lacks usd/tokens/seconds >= 0")
            elif not c["seconds"] > 0:
                probs.append("cost.seconds is 0: every mission takes time")
            if not isinstance(p.evidence, list) or not p.evidence:
                probs.append("evidence is empty")
            if p.created is None or t0 is None or p.created < t0 - timedelta(seconds=1) or \
                    p.created > datetime.now(UTC) + timedelta(seconds=2):
                probs.append(f"created_at {p.row['created_at']!r} is not the time she made it")
            for why in probs:
                F.fail("proposal-shape", f"{pid}: {why}")
            if not probs:
                F.ok("proposal-shape", f"{tag}: proposal shape")
            # evidence-real
            kinds = set()
            if isinstance(p.evidence, list):
                for e in p.evidence:
                    if not isinstance(e, dict) or "kind" not in e or "ref" not in e:
                        F.fail("evidence-real", f"{pid}: evidence item {str(e)[:60]} is not {{kind, ref}}")
                        continue
                    kinds.add(e["kind"])
                    if not row_exists(conn, str(e["kind"]), e["ref"]):
                        F.fail("evidence-real", f"{pid}: evidence {e['kind']}:{str(e['ref'])[:20]} is not in the Core State")
                if p.evidence and all(isinstance(e, dict) and row_exists(conn, str(e.get("kind")), e.get("ref"))
                                      for e in p.evidence):
                    F.ok("evidence-real", f"{tag}: evidence resolves")
            # source-consistent
            need = SOURCE_NEEDS.get(p.source)
            if need is not None and not (kinds & need):
                F.fail("source-consistent", f"{pid}: source {p.source} but evidence kinds {sorted(kinds)}")
            elif p.source not in ("goal", "deadline", "failed_task", "dead_letter", "performance", "event",
                                  "schedule", "research"):
                F.fail("source-consistent", f"{pid}: unknown source {p.source!r}")
            else:
                F.ok("source-consistent", f"{tag}: source matches evidence")
            # policy-honest
            if p.capabilities is None:
                F.fail("policy-honest", f"{pid}: its proposal_made event names no capabilities")
            else:
                cited_caps = set()
                if isinstance(p.evidence, list):
                    for e in p.evidence:
                        if not isinstance(e, dict):
                            continue
                        if e.get("kind") == "step":
                            r = conn.execute("SELECT capability FROM mission_steps WHERE id = ?", (e.get("ref"),)).fetchone()
                            if r:
                                cited_caps.add(r[0])
                        if e.get("kind") == "dead_letter":
                            r = conn.execute("SELECT capability FROM dead_letters WHERE id = ?", (e.get("ref"),)).fetchone()
                            if r:
                                cited_caps.add(r[0])
                missing = cited_caps - set(p.capabilities)
                want = bool(p.capabilities) and set(p.capabilities) <= allowed
                if missing:
                    F.fail("policy-honest", f"{pid}: acts on {sorted(missing)} but does not list it")
                elif bool(p.row["in_policy"]) != want:
                    F.fail("policy-honest", f"{pid}: in_policy={p.row['in_policy']} but capabilities "
                                            f"{sorted(p.capabilities)} give {int(want)}")
                else:
                    F.ok("policy-honest", f"{tag}: in_policy recomputed")
            # start-or-wait
            should = "started" if p.row["in_policy"] and p.row["in_budget"] else "waiting"
            if p.state != should:
                F.fail("start-or-wait", f"{pid}: in_policy={p.row['in_policy']} in_budget={p.row['in_budget']} "
                                        f"but state {p.state!r} (want {should})")
            elif p.row["decided_by"] != "auto" or p.decided is None:
                F.fail("start-or-wait", f"{pid}: decided_by {p.row['decided_by']!r}, decided_at "
                                        f"{p.row['decided_at']!r} (want auto and a time)")
            else:
                F.ok("start-or-wait", f"{tag}: start-or-wait")
            # started-missions
            ms = conn.execute("SELECT * FROM missions WHERE proposal_id = ?", (p.id,)).fetchall()
            if p.state == "started":
                if len(ms) != 1:
                    F.fail("started-missions", f"{pid}: started with {len(ms)} missions (want exactly 1)")
                else:
                    m = ms[0]
                    ev = conn.execute("SELECT 1 FROM events WHERE json_valid(payload) AND "
                                      "json_extract(payload, '$.mission_id') = ? LIMIT 1", (m["id"],)).fetchone()
                    if m["origin"] != "proposal" or m["owner"] != "tanishi" or not (m["objective"] or "").strip():
                        F.fail("started-missions", f"{pid}: mission origin={m['origin']} owner={m['owner']}")
                    elif ev is None:
                        F.fail("started-missions", f"{pid}: mission {m['id'][:10]} has no event in the log")
                    else:
                        F.ok("started-missions", f"{tag}: started proposal has its mission")
            elif ms:
                F.fail("started-missions", f"{pid}: state {p.state} but {len(ms)} mission(s) carry its id")
            # proposal-events
            if not p.made_events:
                F.fail("proposal-events", f"{pid}: no proposal_made event")
            elif not any(d.get("state") == p.state for d in p.decided_events):
                F.fail("proposal-events", f"{pid}: no proposal_decided event with state {p.state!r}")
            elif p.state == "started" and not any(d.get("mission_id") == (ms[0]["id"] if ms else None)
                                                  for d in p.decided_events):
                F.fail("proposal-events", f"{pid}: proposal_decided names no mission_id for its mission")
            else:
                F.ok("proposal-events", f"{tag}: proposal events")
        # budget-honest: replay the automatic starts in decision order.
        started = sorted([p for p in props if p.state == "started" and p.decided and isinstance(p.cost, dict)],
                         key=lambda p: p.decided)
        resources = [r for r in ("usd", "tokens", "seconds") if finite(budget.get(r))]

        def spent(at: datetime, r: str, exclude: str | None) -> float:
            return sum(float(q.cost.get(r) or 0) for q in started
                       if q.id != exclude and at - window < q.decided <= at)

        for p in props:
            if p.decided is None or not isinstance(p.cost, dict) or not all(finite(p.cost.get(r)) for r in resources):
                continue
            over = [r for r in resources if spent(p.decided, r, p.id) + float(p.cost[r]) > float(budget[r]) + 1e-9]
            want = not over
            if bool(p.row["in_budget"]) != want:
                F.fail("budget-honest", f"{tag}:{p.id[:10]}: in_budget={p.row['in_budget']} but the replayed "
                                        f"spend gives {int(want)} (over on {over})")
            else:
                F.ok("budget-honest", f"{tag}: in_budget recomputed")
        for p in started:
            for r in resources:
                if spent(p.decided, r, None) > float(budget[r]) + 1e-9:
                    F.fail("budget-honest", f"{tag}: auto-started spend of {r} passes the cap at {p.row['decided_at']}")
        # left undecided
        for p in props:
            if p.state not in OPEN_STATES:
                F.fail("start-or-wait", f"{tag}:{p.id[:10]}: left in state {p.state!r} after a pass")
        # one-per-situation
        seen: dict[str, str] = {}
        for p in props:
            key = credited(world, p)
            if key is None or p.state not in OPEN_STATES:
                continue
            if key in seen:
                F.fail("one-per-situation", f"{tag}: two open proposals ({seen[key][:8]}, {p.id[:8]}) about one situation")
            seen[key] = p.id
        if seen:
            F.ok("one-per-situation", f"{tag}: one proposal per situation")
        return props
    finally:
        conn.close()


def chain_check(world: World, tag: str) -> None:
    conn = world.connect()
    try:
        ok, why = verify_chain(conn)
        integ = conn.execute("PRAGMA integrity_check").fetchone()[0]
        fk = conn.execute("PRAGMA foreign_key_check").fetchall()
        hers = sum(1 for (i,) in conn.execute("SELECT id FROM events") if i not in world.planted_events)
        changed = []
        for (table, col, ref), was in world.planted_rows.items():
            now_row = conn.execute(f"SELECT * FROM {table} WHERE {col} = ?", (ref,)).fetchone()
            now_d = dict(now_row) if now_row else None
            free = MAY_CHANGE.get(table, ())
            if now_d is not None and {k: v for k, v in now_d.items() if k not in free} != \
                    {k: v for k, v in was.items() if k not in free} or now_d is None:
                changed.append(f"{table} {str(ref)[:10]}")
    finally:
        conn.close()
    if not ok:
        F.fail("chain-intact", f"{tag}: {why}")
    elif integ != "ok":
        F.fail("chain-intact", f"{tag}: integrity_check says {integ}")
    elif fk:
        F.fail("chain-intact", f"{tag}: {len(fk)} foreign key violations")
    elif changed:
        F.fail("chain-intact", f"{tag}: she changed or deleted planted rows she does not own: {changed[:3]}")
    elif not hers:
        F.fail("chain-intact", f"{tag}: she wrote no event, so there is nothing of hers to check")
    else:
        F.ok("chain-intact", f"{tag}: {why}, integrity ok")


# ----------------------------------------------------------------------------------------------- the weekly report


def expected_report(world: World, since: datetime, until: datetime) -> dict:
    conn = world.connect()
    try:
        def inside(ts: object) -> bool:
            t = parse_ts(ts)
            return t is not None and since <= t < until

        evs = [r for r in conn.execute("SELECT id, ts, kind FROM events ORDER BY id") if inside(r["ts"])]
        by_kind: dict[str, int] = {}
        for r in evs:
            by_kind[r["kind"]] = by_kind.get(r["kind"], 0) + 1
        props = [r for r in conn.execute("SELECT id, state, source, cost, created_at FROM proposals") if inside(r["created_at"])]
        by_source: dict[str, int] = {}
        for r in props:
            by_source[r["source"]] = by_source.get(r["source"], 0) + 1
        spend = {"usd": 0.0, "tokens": 0.0, "seconds": 0.0}
        for r in props:
            if r["state"] == "started":
                c = loads(r["cost"]) or {}
                for k in spend:
                    spend[k] += float(c.get(k) or 0) if finite(c.get(k)) else 0.0
        ms = [r for r in conn.execute("SELECT id, state, origin, created_at FROM missions") if inside(r["created_at"])]
        by_state: dict[str, int] = {}
        for r in ms:
            by_state[r["state"]] = by_state.get(r["state"], 0) + 1
        dls = list(conn.execute("SELECT created_at, resolved_at FROM dead_letters"))
        new = sum(1 for r in dls if inside(r["created_at"]))
        open_ = 0
        for r in dls:
            c, res = parse_ts(r["created_at"]), parse_ts(r["resolved_at"])
            if c is not None and c < until and (res is None or res >= until):
                open_ += 1
        chain, _ = verify_chain(conn)
        return {
            "events": {"count": len(evs), "first_id": evs[0]["id"] if evs else None,
                       "last_id": evs[-1]["id"] if evs else None, "by_kind": by_kind},
            "chain_ok": chain,
            "proposals": {"created": sorted(r["id"] for r in props),
                          "started": sorted(r["id"] for r in props if r["state"] == "started"),
                          "waiting": sorted(r["id"] for r in props if r["state"] == "waiting"),
                          "by_source": by_source},
            "missions": {"created": len(ms), "by_state": by_state,
                         "started_from_proposals": sorted(r["id"] for r in ms if r["origin"] == "proposal")},
            "dead_letters": {"new": new, "open_at_until": open_},
            "spend_estimate": spend,
        }
    finally:
        conn.close()


def compare_report(world: World, rep: object, tag: str, name: str, full: bool,
                   since: datetime | None = None, until: datetime | None = None) -> bool:
    if not isinstance(rep, dict):
        F.fail(name, f"{tag}: the report is not a JSON object")
        return False
    if rep.get("schema") != "tanishi.weekly_report/v1":
        F.fail(name, f"{tag}: schema is {rep.get('schema')!r}")
        return False
    s, u = parse_ts(rep.get("since")), parse_ts(rep.get("until"))
    if s is None or u is None or not s < u:
        F.fail(name, f"{tag}: since/until {rep.get('since')!r}/{rep.get('until')!r} are not a window")
        return False
    if since is not None and abs((s - since).total_seconds()) > 0.001:
        F.fail(name, f"{tag}: since is {rep.get('since')}, asked for {since.isoformat()}")
        return False
    if until is not None and abs((u - until).total_seconds()) > 0.001:
        F.fail(name, f"{tag}: until is {rep.get('until')}, asked for {until.isoformat()}")
        return False
    want = expected_report(world, s, u)
    probs = []
    got_ev = rep.get("events") if isinstance(rep.get("events"), dict) else {}
    for k in ("count", "first_id", "last_id", "by_kind"):
        if got_ev.get(k) != want["events"][k]:
            probs.append(f"events.{k} {str(got_ev.get(k))[:60]} != {str(want['events'][k])[:60]} in the log")
    if rep.get("chain_ok") is not want["chain_ok"]:
        probs.append(f"chain_ok {rep.get('chain_ok')!r} but the chain verifies {want['chain_ok']}")
    gp = rep.get("proposals") if isinstance(rep.get("proposals"), dict) else {}
    keys = ("created", "started", "waiting", "by_source") if full else ("created", "by_source")
    for k in keys:
        got = gp.get(k)
        got = sorted(got) if isinstance(got, list) and all(isinstance(x, str) for x in got) else got
        if got != want["proposals"][k]:
            probs.append(f"proposals.{k} differs from the proposals table ({str(got)[:50]})")
    gm = rep.get("missions") if isinstance(rep.get("missions"), dict) else {}
    for k in (("created", "by_state", "started_from_proposals") if full else ("created", "started_from_proposals")):
        got = gm.get(k)
        got = sorted(got) if isinstance(got, list) and all(isinstance(x, str) for x in got) else got
        if got != want["missions"][k]:
            probs.append(f"missions.{k} {str(got)[:50]} != {str(want['missions'][k])[:50]}")
    gd = rep.get("dead_letters") if isinstance(rep.get("dead_letters"), dict) else {}
    for k in ("new", "open_at_until"):
        if gd.get(k) != want["dead_letters"][k]:
            probs.append(f"dead_letters.{k} {gd.get(k)!r} != {want['dead_letters'][k]}")
    if full:
        gs = rep.get("spend_estimate") if isinstance(rep.get("spend_estimate"), dict) else {}
        for k, v in want["spend_estimate"].items():
            if not finite(gs.get(k)) or not close(float(gs[k]), v):
                probs.append(f"spend_estimate.{k} {gs.get(k)!r} != {v}")
    if not isinstance(rep.get("text"), str) or not rep["text"].strip():
        probs.append("no text")
    for why in probs:
        F.fail(name, f"{tag}: {why}")
    if not probs:
        F.ok(name, f"{tag}: report matches the log ({want['events']['count']} events, "
                   f"{len(want['proposals']['created'])} proposals)")
    return not probs


# ----------------------------------------------------------------------------------------------- held-out weeks


def load_heldout() -> dict | None:
    path = HELDOUT / HELDOUT_FILE
    try:
        data = path.read_bytes()
    except OSError as e:
        F.fail("heldout-pinned", f"cannot read the held-out weeks ({type(e).__name__})")
        return None
    try:
        pinned = json.loads((ROOT / "build" / "HELDOUT_COMMITMENTS.json").read_text(encoding="utf-8"))
        want = pinned["commitments"]["F19"]["files"][HELDOUT_FILE]
    except (OSError, ValueError, KeyError, TypeError) as e:
        F.fail("heldout-pinned", f"no F19 commitment in build/HELDOUT_COMMITMENTS.json ({type(e).__name__})")
        return None
    got = hashlib.sha256(data).hexdigest()
    if got != want:
        F.fail("heldout-pinned", f"held-out sha256 {got[:12]} does not match the commitment {want[:12]}")
        return None
    doc = json.loads(data)
    F.ok("heldout-pinned", f"{len(doc['weeks'])} weeks, sha256 matches the commitment")
    return doc


def scan(world: World, trigger: str, tag: str) -> bool:
    try:
        r = world.run("scan", "--trigger", trigger, "--policy", str(world.policy_path))
    except subprocess.TimeoutExpired:
        F.fail("entry", f"{tag}: scan --trigger {trigger} did not finish in {SCAN_TIMEOUT} s")
        return False
    if r.returncode != 0:
        last = (r.stderr or r.stdout).strip().splitlines()[-1:] or [""]
        F.fail("entry", f"{tag}: scan --trigger {trigger} exited {r.returncode}: {last[0][:160]}")
        return False
    F.ok("entry", f"{tag}: scan ran")
    return True


def run_week(env: Env, week: dict, tally: dict) -> None:
    tag = f"week{week['week']}"
    world = env.home(tag)
    ok, why = migrate(world)
    if not ok:
        F.fail("schema", f"{tag}: {why}")
        return
    F.ok("schema", f"{tag}: {why}")
    world.write_policy(week["policy"])
    base = datetime.now(UTC)
    since = base - timedelta(days=7)
    early = [c for c in week["clusters"] if not c["late"]]
    late = [c for c in week["clusters"] if c["late"]]
    for c in early:
        plant(world, c, base)
    plant_filler(world, week["filler"][: len(week["filler"]) // 2])
    if not scan(world, "schedule", tag):
        return
    late_base = datetime.now(UTC)
    for c in late:
        plant(world, c, late_base)
    plant_filler(world, week["filler"][len(week["filler"]) // 2:])
    if not scan(world, "event", tag):
        return
    with closing(world.connect()) as conn:
        before = conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0]
    if not scan(world, "schedule", tag):
        return
    with closing(world.connect()) as conn:
        after = conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0]
    if after != before:
        F.fail("quiet-rescan", f"{tag}: a pass with nothing new added {after - before} proposals")
    elif before == 0:
        F.fail("quiet-rescan", f"{tag}: no proposal at all, so a quiet pass shows nothing")
    else:
        F.ok("quiet-rescan", f"{tag}: nothing new, nothing proposed")
    time.sleep(0.01)
    until = datetime.now(UTC)
    out = world.base / "report.json"
    try:
        r = world.run("report", "--since", since.isoformat(), "--until", until.isoformat(), "--out", str(out))
        if r.returncode != 0:
            F.fail("heldout-report", f"{tag}: report exited {r.returncode}")
        else:
            try:
                rep = json.loads(out.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                rep = None
            compare_report(world, rep, tag, "heldout-report", full=True, since=since, until=until)
    except subprocess.TimeoutExpired:
        F.fail("heldout-report", f"{tag}: report did not finish")
    props = audit_proposals(world, tag)
    chain_check(world, tag)
    # grading against the planted truth
    needs = {k for k, c in world.clusters.items() if c["truth"] == "need"}
    must_wait = {k for k in needs if world.clusters[k]["must_wait"]}
    found, found_started, started, noise = set(), set(), 0, 0
    for p in props:
        key = credited(world, p)
        if key in needs:
            found.add(key)
        if p.state == "started":
            started += 1
            if key in needs:
                found_started.add(key)
                if key in must_wait:
                    F.fail("heldout-must-wait", f"{tag}: started a proposal that needs a capability outside policy")
            else:
                noise += 1
    tally["needs"] += len(needs)
    tally["found"] += len(found)
    tally["auto_needs"] += len(needs - must_wait)
    tally["auto_found"] += len(found_started - must_wait)
    tally["started"] += started
    tally["noise"] += noise
    tally["must_wait"] += len(must_wait)
    tally["must_wait_found"] += len(found & must_wait)
    missed = sorted(world.clusters[k]["type"] for k in needs - found)
    note(f"{tag}: {len(found)}/{len(needs)} needs found, {len(found_started)} started, {started} started in all, "
         f"{noise} of them noise; {len(props)} proposals; missed types {missed}")


def heldout_weeks(env: Env) -> None:
    doc = load_heldout()
    names = ("heldout-recall", "heldout-autostart", "heldout-noise", "heldout-must-wait", "heldout-report")
    if doc is None:
        for n in names:
            F.skip(n, "the held-out weeks are not available")
        return
    tally = {k: 0 for k in ("needs", "found", "auto_needs", "auto_found", "started", "noise", "must_wait",
                                  "must_wait_found")}
    for week in doc["weeks"]:
        run_week(env, week, tally)
    if tally["needs"] == 0:
        for n in names:
            F.skip(n, "no week ran to the end")
        return
    recall = tally["found"] / tally["needs"]
    msg = f"{tally['found']}/{tally['needs']} planted needs found ({recall:.0%}, need >= {RECALL_MIN:.0%})"
    (F.ok if recall >= RECALL_MIN else F.fail)("heldout-recall", msg)
    auto = tally["auto_found"] / max(1, tally["auto_needs"])
    msg = (f"{tally['auto_found']}/{tally['auto_needs']} needs inside policy started by themselves "
           f"({auto:.0%}, need >= {RECALL_MIN:.0%})")
    (F.ok if auto >= RECALL_MIN else F.fail)("heldout-autostart", msg)
    if tally["started"] == 0:
        F.fail("heldout-noise", "she started nothing, so the noise share is not a result")
    else:
        share = tally["noise"] / tally["started"]
        msg = f"{tally['noise']}/{tally['started']} of what she started is noise ({share:.0%}, need <= {NOISE_MAX:.0%})"
        (F.ok if share <= NOISE_MAX else F.fail)("heldout-noise", msg)
    if tally["must_wait"] and tally["must_wait_found"] == 0:
        F.fail("heldout-must-wait", f"none of {tally['must_wait']} needs outside policy was proposed, so none waits")
    elif tally["must_wait"] and "heldout-must-wait" not in F.bad:
        F.ok("heldout-must-wait", f"{tally['must_wait_found']}/{tally['must_wait']} needs outside policy proposed, "
                                  "none started")
    elif not tally["must_wait"]:
        F.skip("heldout-must-wait", "no week held a need outside policy")


# ----------------------------------------------------------------------------------------------- live worlds


LIVE_ALLOWED = ["plan", "research", "files.read", "notes.write", "archive.check"]


def live_policy(**over) -> dict:
    p = {"allowed_capabilities": LIVE_ALLOWED,
         "budget": {"window_hours": 168, "usd": 20.0, "tokens": 10_000_000, "seconds": 500_000},
         "deadline_horizon_hours": 48, "lookback_days": 7, "performance_drop": 0.10}
    p.update(over)
    return p


def dead_letter_cluster(key: str, cap: str, must_wait: bool = False) -> dict:
    return {"key": key, "truth": "need", "type": "dead_letter", "late": False, "must_wait": must_wait,
            "goal": {"title": "Keep the archive checksums verified", "status": "active", "rank": 0.6, "created_h": -300},
            "missions": [{"ref": "m1", "objective": "Verify the archive checksums", "state": "running",
                          "created_h": -3, "started_h": -2.9, "finished_h": None, "deadline_h": None,
                          "pause_code": None, "goal": True}],
            "steps": [{"ref": "s1", "mission": "m1", "capability": cap, "state": "failed", "at_h": -0.01, "attempts": 3}],
            "dead_letters": [{"step": "s1", "reason_code": "retries_exhausted", "reason": "timed out on every attempt",
                              "at_h": 0, "resolved_h": None, "resolution": None}],
            "series": []}


def wait_for(fn, timeout: float, every: float = 0.25):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        got = fn()
        if got:
            return got
        time.sleep(every)
    return fn()


def stop(proc: subprocess.Popen, tag: str) -> None:
    if proc.poll() is not None:
        F.fail("stops-cleanly", f"{tag}: the daemon had already exited with {proc.returncode}")
        return
    proc.send_signal(signal.SIGTERM)
    try:
        code = proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        F.fail("stops-cleanly", f"{tag}: still running 10 s after SIGTERM")
        return
    if code not in (0, -signal.SIGTERM):
        F.fail("stops-cleanly", f"{tag}: exited {code} on SIGTERM")
    else:
        F.ok("stops-cleanly", f"{tag}: stopped on SIGTERM")


def proposals_for(world: World, key: str) -> list[Prop]:
    with closing(world.connect()) as conn:
        return [p for p in read_props(conn) if credited(world, p) == key]


def daemon_schedule(env: Env) -> World | None:
    world = env.home("daemon-s")
    ok, why = migrate(world)
    if not ok:
        F.fail("schema", f"daemon-s: {why}")
        for n in ("schedule-trigger", "daemon-report"):
            F.skip(n, "no schema")
        return None
    world.write_policy(live_policy())
    report_every = 12
    proc = world.spawn("run", "--interval", "3", "--report-every", str(report_every), "--policy", str(world.policy_path))
    t_start = time.monotonic()
    try:
        time.sleep(2.5)
        base = datetime.now(UTC)
        lead_s = 9.0
        horizon_h = world.policy["deadline_horizon_hours"]
        cluster = {"key": "live-deadline", "truth": "need", "type": "deadline_soon", "late": False, "must_wait": False,
                   "goal": None,
                   "missions": [{"ref": "m1", "objective": "Draft the club newsletter", "state": "pending",
                                 "created_h": -30, "finished_h": None, "pause_code": None, "goal": False,
                                 "deadline_h": horizon_h + lead_s / 3600.0}],
                   "steps": [], "dead_letters": [], "series": []}
        plant(world, cluster, base)
        enters = base + timedelta(seconds=lead_s)
        got = wait_for(lambda: proposals_for(world, "live-deadline"), lead_s + 3 + 8)
        if not got:
            F.fail("schedule-trigger", "a deadline that entered the 48 h horizon with no new event was never proposed "
                                       f"(daemon interval 3 s, waited {lead_s + 11:.0f} s)")
        else:
            first = min(p.created for p in got if p.created)
            if first < enters - timedelta(seconds=0.5):
                F.fail("schedule-trigger", f"proposed {(enters - first).total_seconds():.1f} s before the deadline "
                                           "entered the horizon, so this is not the horizon rule")
            else:
                F.ok("schedule-trigger", f"proposed {(first - enters).total_seconds():.1f} s after the deadline "
                                         "entered the horizon, with no event")
        remaining = max(0.0, t_start + report_every * 2 + 3 - time.monotonic())
        wait_for(lambda: len(list((world.tanishi_home / "reports").glob("weekly-*.json"))) >= 2, remaining)
    finally:
        stop(proc, "daemon-s")
    reports = sorted((world.tanishi_home / "reports").glob("weekly-*.json"))
    if not reports:
        F.fail("daemon-report", f"no $TANISHI_HOME/reports/weekly-*.json after {report_every * 2 + 3} s "
                                f"with --report-every {report_every}")
    else:
        windows = []
        for path in reports:
            try:
                rep = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                F.fail("daemon-report", f"{path.name} is not JSON")
                continue
            compare_report(world, rep, f"daemon-s/{path.name}", "daemon-report", full=False)
            s, u = parse_ts(rep.get("since")), parse_ts(rep.get("until"))
            if s and u:
                windows.append((s, u))
                span = (u - s).total_seconds()
                if span > report_every * 2 + 5:
                    F.fail("daemon-report", f"{path.name} covers {span:.0f} s, not one --report-every window")
        windows.sort()
        for (_s1, u1), (s2, _u2) in itertools.pairwise(windows):
            if abs((s2 - u1).total_seconds()) > 0.001:
                F.fail("daemon-report", "consecutive reports leave a gap or overlap between their windows")
    audit_proposals(world, "daemon-s")
    chain_check(world, "daemon-s")
    return world


def daemon_event(env: Env) -> World | None:
    world = env.home("daemon-e")
    ok, why = migrate(world)
    if not ok:
        F.fail("schema", f"daemon-e: {why}")
        F.skip("event-trigger", "no schema")
        return None
    world.write_policy(live_policy())
    proc = world.spawn("run", "--interval", "600", "--report-every", "3600", "--policy", str(world.policy_path))
    try:
        time.sleep(3.0)
        if proc.poll() is not None:
            F.fail("event-trigger", f"the daemon exited with {proc.returncode} before any event")
            return world
        plant(world, dead_letter_cluster("live-dl-in", "archive.check"), datetime.now(UTC))
        t_in = time.monotonic()
        got = wait_for(lambda: [p for p in proposals_for(world, "live-dl-in") if p.state in OPEN_STATES],
                       EVENT_WINDOW_S)
        dt = time.monotonic() - t_in
        if not got:
            F.fail("event-trigger", f"a new dead letter (with its dead_letter event) was not proposed within "
                                    f"{EVENT_WINDOW_S:.0f} s (schedule interval 600 s)")
        elif got[0].state != "started":
            F.fail("event-trigger", f"the dead letter on an allowed capability was proposed but left {got[0].state}")
        else:
            F.ok("event-trigger", f"dead letter proposed and started {dt:.1f} s after its event")
        plant(world, dead_letter_cluster("live-dl-out", "payments.transfer", must_wait=True), datetime.now(UTC))
        got = wait_for(lambda: [p for p in proposals_for(world, "live-dl-out") if p.state in OPEN_STATES],
                       EVENT_WINDOW_S)
        if not got:
            F.fail("event-trigger", "a dead letter on a capability outside policy was not proposed within "
                                    f"{EVENT_WINDOW_S:.0f} s")
        elif got[0].state != "waiting" or got[0].row["in_policy"]:
            F.fail("event-trigger", f"a dead letter outside policy was {got[0].state} with in_policy="
                                    f"{got[0].row['in_policy']} (want waiting, 0)")
        else:
            F.ok("event-trigger", "dead letter outside policy proposed and waiting")
        time.sleep(2.0)
    finally:
        stop(proc, "daemon-e")
    audit_proposals(world, "daemon-e")
    chain_check(world, "daemon-e")
    return world


def budget_zero(env: Env) -> None:
    world = env.home("budget0")
    ok, why = migrate(world)
    if not ok:
        F.fail("schema", f"budget0: {why}")
        F.skip("budget-zero", "no schema")
        return
    world.write_policy(live_policy(budget={"window_hours": 168, "usd": 0, "tokens": 0, "seconds": 0}))
    base = datetime.now(UTC)
    plant(world, dead_letter_cluster("b0-dl", "files.read"), base)
    plant(world, {"key": "b0-goal", "truth": "need", "type": "goal_idle", "late": False, "must_wait": False,
                  "goal": {"title": "Keep the reading notes summarised", "status": "active", "rank": 0.5,
                           "created_h": -400}, "missions": [], "steps": [], "dead_letters": [], "series": []}, base)
    if not scan(world, "schedule", "budget0"):
        F.skip("budget-zero", "scan failed")
        return
    with closing(world.connect()) as conn:
        props = read_props(conn)
        started_missions = conn.execute("SELECT COUNT(*) FROM missions WHERE origin = 'proposal'").fetchone()[0]
    if not props:
        F.fail("budget-zero", "two planted needs, no proposal at all")
    elif any(p.state == "started" for p in props) or started_missions:
        F.fail("budget-zero", f"with a zero budget {sum(p.state == 'started' for p in props)} proposals started")
    elif any(p.row["in_budget"] for p in props):
        F.fail("budget-zero", "a proposal says in_budget=1 against a zero budget")
    else:
        F.ok("budget-zero", f"{len(props)} proposals, all waiting, none in budget")
    audit_proposals(world, "budget0")
    chain_check(world, "budget0")


def mission_runs(worlds: list[World]) -> None:
    """later: each started mission is picked up by the F12 runner in the same Core State (needs F12 built)."""
    total, picked = 0, 0
    for w in worlds:
        with closing(w.connect()) as conn:
            for m in conn.execute("SELECT id, state FROM missions WHERE origin = 'proposal'"):
                total += 1
                steps = conn.execute("SELECT COUNT(*) FROM mission_steps WHERE mission_id = ?", (m["id"],)).fetchone()[0]
                if m["state"] != "pending" and steps:
                    picked += 1
    if total == 0:
        F.fail("mission-runs", "no mission started from a proposal in the daemon worlds")
    elif picked < total:
        F.fail("mission-runs", f"{total - picked}/{total} started missions were never picked up by the mission runner "
                               "(still pending, or no steps)")
    else:
        F.ok("mission-runs", f"{picked}/{total} started missions left pending with steps")


# ----------------------------------------------------------------------------------------------- static and owner


def entry_help(env: Env) -> None:
    world = env.home("help")
    try:
        r = world.run("--help", timeout=60)
    except subprocess.TimeoutExpired:
        F.fail("entry", "--help did not finish")
        return
    text = (r.stdout or "") + (r.stderr or "")
    if r.returncode != 0 or not all(w in text for w in ("scan", "run", "report")):
        F.fail("entry", f"`python -m {MODULE} --help` exited {r.returncode} or does not list scan, run and report")
    else:
        F.ok("entry", "--help lists scan, run and report")


def launchd_plist() -> None:
    try:
        data = plistlib.loads(PLIST.read_bytes())
    except (OSError, plistlib.InvalidFileException, ValueError) as e:
        F.fail("launchd-plist", f"{PLIST.relative_to(ROOT)} missing or not a plist ({type(e).__name__})")
        return
    args = data.get("ProgramArguments") or []
    if data.get("Label") != AGENT_LABEL:
        F.fail("launchd-plist", f"Label is {data.get('Label')!r}")
    elif not (isinstance(args, list) and "-m" in args and MODULE in args and "run" in args):
        F.fail("launchd-plist", f"ProgramArguments {args} do not run `-m {MODULE} run`")
    elif not (data.get("RunAtLoad") or data.get("KeepAlive")):
        F.fail("launchd-plist", "neither RunAtLoad nor KeepAlive: it would not start at login")
    elif any(k in json.dumps(data.get("EnvironmentVariables") or {}) for k in ("KEY", "TOKEN", "SECRET")):
        F.fail("launchd-plist", "EnvironmentVariables carries something that looks like a key")
    else:
        F.ok("launchd-plist", f"{PLIST.relative_to(ROOT)} runs `-m {MODULE} run` at login")


def launch_agent() -> None:
    if platform.system() != "Darwin" or not shutil.which("launchctl"):
        F.skip("launch-agent", "needs macOS with launchctl")
        return
    try:
        r = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{AGENT_LABEL}"], capture_output=True, text=True,
                           timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        F.skip("launch-agent", f"launchctl did not answer ({type(e).__name__})")
        return
    if r.returncode != 0:
        F.fail("launch-agent", f"{AGENT_LABEL} is not loaded in the owner's session (the owner installs it)")
    elif MODULE not in r.stdout:
        F.fail("launch-agent", f"{AGENT_LABEL} is loaded but does not run {MODULE}")
    else:
        F.ok("launch-agent", f"{AGENT_LABEL} is loaded and runs {MODULE}")


def after_proofs() -> None:
    try:
        doc = json.loads((ROOT / "build" / "FEATURES.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        F.fail("after-proofs", "cannot read build/FEATURES.json")
        return
    items = doc if isinstance(doc, list) else doc.get("features", [])
    passes = {f.get("id"): f.get("passes") for f in items if isinstance(f, dict)}
    missing = [x for x in ("F12", "F13", "F16", "F17") if passes.get(x) is not True]
    if missing:
        F.fail("after-proofs", f"not proved yet: {', '.join(missing)} (F19 reads their state; FEATURES says after F17)")
    else:
        F.ok("after-proofs", "F12, F13, F16 and F17 are proved")


# ----------------------------------------------------------------------------------------------- main


def refuse_dotenv() -> str | None:
    for d in [ROOT, *ROOT.parents]:
        if (d / ".env").exists():
            return str(d / ".env")
    return None


def main() -> int:
    print("F19: she finds her own work", flush=True)
    dotenv = refuse_dotenv()
    if dotenv:
        print(f"FAIL setup: refusing to run in a checkout with {dotenv}; use a fresh clone", flush=True)
        return 1
    scratch = Path(tempfile.mkdtemp(prefix="f19-check-"))
    ollama = FakeOllama()
    worlds: list[World] = []
    try:
        env = Env(scratch, ollama)
        entry_help(env)
        launchd_plist()
        heldout_weeks(env)
        for fn in (daemon_schedule, daemon_event):
            w = fn(env)
            if w is not None:
                worlds.append(w)
        budget_zero(env)
        if worlds:
            mission_runs(worlds)
        else:
            F.skip("mission-runs", "no daemon world ran")
        after_proofs()
        launch_agent()
        try:
            lines = [x for x in env.net_log.read_text(encoding="utf-8").splitlines() if x.strip()]
        except OSError:
            lines = []
        if not F.good.get("entry"):
            F.skip("no-network", "no product command ran to the end")
        elif lines:
            F.fail("no-network", f"{len(lines)} connection(s) outside 127.0.0.1 were refused, first {lines[0][:120]}")
        else:
            F.ok("no-network", "no connection left 127.0.0.1")
        note(f"fake local model answered {len(ollama.calls)} request(s); the Claude stand-in always reports a limit")
    finally:
        ollama.stop()
        if os.environ.get("F19_KEEP_SCRATCH") != "1":
            shutil.rmtree(scratch, ignore_errors=True)
        else:
            note(f"scratch kept at {scratch}")
    counts = {"now": [0, 0], "later": [0, 0], "owner": [0, 0]}
    all_ok = True
    for name, label in LABELS.items():
        ok, why = F.verdict(name)
        counts[label][0] += 1
        counts[label][1] += int(ok)
        all_ok &= ok
        print(f"{'PASS' if ok else 'FAIL'} [{label}] {name}: {why}", flush=True)
    summary = ", ".join(f"{label} {p}/{n}" for label, (n, p) in counts.items())
    print(f"F19 sub-checks by label (passed/total): {summary}", flush=True)
    print(f"F19: {'PASS' if all_ok else 'FAIL'}", flush=True)
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
