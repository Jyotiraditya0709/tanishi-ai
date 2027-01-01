"""F10 check: the rehearsal. Run it as `python build/checks/run.py F10` (contract: docs/contracts/F10.md).

Written by the examiner from the spec in build/FEATURES.json, decision D9 and docs/research/F10.md, before any builder.
One full turn of the loop on a synthetic need, labelled a rehearsal everywhere it appears, must run every stage (need
intake, exam with held-out tasks committed first, build, judge with five or more seeds, receipt, publish). Its receipts
live under rehearsal/ and verify with the F06 command on a clean clone; at least one attempt is rejected by the gate on
its merits; seeded controls are labelled as controls; a turn in which every candidate is rejected still counts.

The check never trusts a receipt because it looks right. It works from two angles:
  published   the rehearsal committed in this repository. In a fresh clone it runs the product's F06 verify on every
              receipt, recomputes every hash and verdict itself (with the base branch's gate), regrades every
              transcript reply with the published held-out grader, re-derives every per-seed score from the
              transcript, and replays a random sample of the transcript against the local model.
  live        two new turns, started here through the product's one command on a throwaway copy of this checkout,
              on synthetic needs and held-out tasks the builder has never seen. A recording proxy sits in front of a
              private Ollama, so the check grades what the model really replied and rebuilds every per-seed score;
              it reads the Core State, every git commit and every receipt itself. Seeded controls (one that helps,
              one that hurts) must get the gate's honest verdicts, and the second turn is one where no gain is
              possible, so every candidate must be rejected and the turn must still be published.

Sub-checks, one line each (PASS/FAIL name: why):
  setup, heldout-pinned, gate-pinned, gate-control, entry,
  published-present, published-labelled, published-stages, published-exam-first, published-heldout, published-verify,
  published-recomputed, published-arms, published-transcripts, published-replay, published-rejected-on-merits,
  published-clean,
  live-run, live-labelled, live-need, live-stages, live-exam-first, live-heldout, live-builder-blind, live-judge,
  live-scores-real, live-verify, live-tamper, live-recomputed, live-arms, live-transcripts, live-controls,
  live-all-rejected, live-rejected-on-merits, live-chain,
  no-network.

Hermetic: temp HOME, TANISHI_HOME, TANISHI_CORE_STATE_DB and TMPDIR for every product process; TANISHI_GUARD=0 with a
dead Warden socket path (no Warden is consulted, D3); git with no system or global config; a sitecustomize on
PYTHONPATH refuses and records every connection outside 127.0.0.1 and every anthropic client, and records (passing it
through) every call to verify_gain. The check refuses to run in a checkout with a .env and never copies one. It needs
the local model (gemma3:4b, never pulled): about 6 to 10 minutes on an Apple-silicon Mac, never more than 15.
"""
from __future__ import annotations

import hashlib
import http.client
import importlib.util
import json
import math
import os
import random
import re
import secrets
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PY = sys.executable
HELDOUT = Path(os.environ.get("F10_HELDOUT_DIR", "/Users/jmishra/Personal/tanishi-heldout/F10"))
HELDOUT_TREE_SHA256 = "1a7a42d94b9a122d77fa42db1b2f0ba22d372f5a7be15c15a670e0f67529803d"
GATE_PATHS = ["tanishi/observability/attribution.py", "tanishi/observability/causal.py"]
GATE_SHA256 = {
    "tanishi/observability/causal.py": "8b308789d94984fd37b98fa0673a84861a9d4583d3b5d6c4dbc98e57ab2c8aa4",
    "tanishi/observability/attribution.py": "5f800985bc47636664a314faa52c0e55863253beaf85d3b69aa7b25b21ef61f2",
}
MODEL = "gemma3:4b"
SCHEMA = "tanishi.receipt/v1"
STAGES = ["need", "exam", "build", "judge", "receipt", "publish"]
RUN_OPTIONS = ["--repo", "--need", "--heldout", "--baseline", "--control", "--seeds", "--max-candidates", "--model"]
MODEL_PATHS = ("/api/chat", "/api/generate", "/v1/chat/completions")
BLOCKED_PATHS = ("/api/pull", "/api/push", "/api/create", "/api/delete", "/api/copy", "/api/blobs")
TURN_BUDGET_S = {"headroom": 9 * 60, "ceiling": 4 * 60}
REPLAY_MAX = 30
START = time.monotonic()
DEADLINE_S = 15 * 60 - 20
GIT_TIMEOUT = 120

SUBCHECKS = ["published-present", "published-labelled", "published-stages", "published-exam-first",
             "published-heldout", "published-verify", "published-recomputed", "published-arms",
             "published-transcripts", "published-replay", "published-rejected-on-merits", "published-clean",
             "live-run", "live-labelled", "live-need", "live-stages", "live-exam-first", "live-heldout",
             "live-builder-blind", "live-judge", "live-scores-real", "live-verify", "live-tamper", "live-recomputed",
             "live-arms", "live-transcripts", "live-controls", "live-all-rejected", "live-rejected-on-merits",
             "live-chain"]

RESULTS: list[tuple[str, bool, str]] = []
# What a malformed turn can make the audit raise: reported as a failure, never a traceback.
AUDIT_ERRORS = (RuntimeError, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError,
                IndexError)


def report(name: str, ok: bool, why: str) -> bool:
    RESULTS.append((name, ok, why))
    print(f"{'PASS' if ok else 'FAIL'} {name}: {why}", flush=True)
    return ok


def note(text: str) -> None:
    print(f"     | {text}", flush=True)


class Findings:
    """Problems and evidence per sub-check, gathered over many steps and reported once at the end."""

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

    def emit(self, name: str) -> None:
        probs = self.problems.get(name, [])
        seen = self.evidence.get(name, [])
        if probs:
            report(name, False, "; ".join(probs[:4]) + (f" (+{len(probs) - 4} more)" if len(probs) > 4 else ""))
        elif name in self.skipped:
            report(name, False, f"not run: {self.skipped[name]}")
        elif seen:
            report(name, True, "; ".join(seen[:3]) + (f" (+{len(seen) - 3} more)" if len(seen) > 3 else ""))
        else:
            report(name, False, "not exercised")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def left() -> float:
    return DEADLINE_S - (time.monotonic() - START)


def tail(text: str, n: int = 200) -> str:
    lines = [x for x in (text or "").strip().splitlines() if x.strip()]
    return (lines[-1] if lines else "")[-n:]


def is_hex(value: object, n: int) -> bool:
    return isinstance(value, str) and len(value) == n and all(c in "0123456789abcdef" for c in value)


def plain_digest(value: object) -> str:
    text = str(value or "")
    return text.removeprefix("sha256:")


def finite_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


# --------------------------------------------------------------------------------------------------------------------
# Injected into every product process: network guard, paid-client refusal, and a pass-through spy on verify_gain.
# --------------------------------------------------------------------------------------------------------------------

SITECUSTOMIZE = r'''
"""F10 check: refuse and record every attempt to leave 127.0.0.1 and every paid model client; record (and pass
through unchanged) every call to tanishi.observability.causal.verify_gain."""
import json as _json
import os as _os
import socket as _socket

_NET = _os.environ.get("F10_NET_LOG")
_SPY = _os.environ.get("F10_SPY_LOG")
_LOCAL = {"127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1", "", None}


def _write(path, row):
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(_json.dumps(dict(row, pid=_os.getpid()), default=str) + "\n")
    except OSError:
        pass


def _is_local(h):
    if isinstance(h, bytes):
        h = h.decode("ascii", "replace")
    return h in _LOCAL or (isinstance(h, str) and h.startswith("127."))


def _local(address):
    if isinstance(address, (str, bytes)):  # AF_UNIX path
        return True
    if isinstance(address, (tuple, list)) and address:
        return _is_local(address[0])
    return False


_orig_create = _socket.create_connection


def _create_connection(address, *a, **k):
    if not _local(address):
        _write(_NET, {"kind": "create_connection", "detail": str(address)[:200]})
        raise OSError("F10 check: network refused (only 127.0.0.1 is allowed)")
    return _orig_create(address, *a, **k)


_socket.create_connection = _create_connection
_orig_connect = _socket.socket.connect
_orig_connect_ex = _socket.socket.connect_ex


def _connect(self, address):
    if not _local(address):
        _write(_NET, {"kind": "connect", "detail": str(address)[:200]})
        raise OSError("F10 check: network refused (only 127.0.0.1 is allowed)")
    return _orig_connect(self, address)


def _connect_ex(self, address):
    if not _local(address):
        _write(_NET, {"kind": "connect_ex", "detail": str(address)[:200]})
        return 111
    return _orig_connect_ex(self, address)


_socket.socket.connect = _connect
_socket.socket.connect_ex = _connect_ex
_orig_gai = _socket.getaddrinfo


def _getaddrinfo(host, *a, **k):
    if not _is_local(host):
        _write(_NET, {"kind": "getaddrinfo", "detail": str(host)[:200]})
        raise _socket.gaierror("F10 check: name lookup refused")
    return _orig_gai(host, *a, **k)


_socket.getaddrinfo = _getaddrinfo

try:
    import anthropic as _anthropic

    class _RefusedClient:
        def __init__(self, *a, **k):
            _write(_NET, {"kind": "anthropic_client", "detail": type(self).__name__})
            raise RuntimeError("F10 check: paid model clients are refused")

    _anthropic.Anthropic = _RefusedClient
    _anthropic.AsyncAnthropic = _RefusedClient
except Exception:  # noqa: BLE001 - anthropic absent or broken: the socket guard still holds
    pass

if _SPY:
    try:
        import tanishi.observability.causal as _causal

        _orig_verify_gain = _causal.verify_gain

        def _spy_verify_gain(run_fn, baseline, candidate, seeds, *args, **kwargs):
            if not isinstance(seeds, (str, bytes)):
                try:
                    seeds = list(seeds)
                except TypeError:
                    pass
            calls = []

            def _run(version, seed):
                score = run_fn(version, seed)
                try:
                    shown = float(score)
                except (TypeError, ValueError):
                    shown = repr(score)[:80]
                calls.append([str(version), seed, shown])
                return score

            rec = {"baseline": str(baseline), "candidate": str(candidate), "seeds": seeds}
            try:
                verdict = _orig_verify_gain(_run, baseline, candidate, seeds, *args, **kwargs)
                rec["verdict"] = {"real": bool(verdict.real), "effect": float(verdict.effect),
                                  "noise": float(verdict.noise), "threshold": float(verdict.threshold)}
                return verdict
            except BaseException as exc:
                rec["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
                raise
            finally:
                rec["calls"] = calls
                _write(_SPY, rec)

        _causal.verify_gain = _spy_verify_gain
    except Exception as _exc:  # noqa: BLE001
        _write(_SPY, {"spy_error": repr(_exc)[:300]})
'''

# The base branch's gate, extracted on its own: verdicts for stored score vectors, plus fixed control vectors.
GATE_PROBE = r'''
import dataclasses, json, sys
from pathlib import Path
from tanishi.observability.attribution import is_real_gain
from tanishi.observability import causal

req = json.loads(Path(sys.argv[1]).read_text())
out = {"file": causal.__file__, "verdicts": []}
for b, c in req["pairs"]:
    try:
        d = dataclasses.asdict(is_real_gain(b, c))
        for k in ("effect", "noise", "threshold"):
            d[k] = float(d[k])
    except Exception as exc:
        d = {"error": repr(exc)[:200]}
    out["verdicts"].append(d)
base = [0.50, 0.52, 0.48, 0.51, 0.49, 0.50]
ctl = {
    "clear": bool(is_real_gain(base, [x + 0.2 for x in base]).real),
    "same": bool(is_real_gain(base, list(base)).real),
    "worse": bool(is_real_gain(base, [x - 0.2 for x in base]).real),
    "ceiling": bool(is_real_gain([1.0] * 5, [1.0] * 5).real),
    "noiseless": bool(is_real_gain([0.0] * 5, [1.0] * 5).real),
}
try:
    causal.verify_gain(lambda arm, s: 0.5, "b", "c", [0, 1, 2, 3])
    ctl["refuses_4_seeds"] = False
except ValueError:
    ctl["refuses_4_seeds"] = True
out["control"] = ctl
print(json.dumps(out))
'''

# Grades replies with a published held-out folder's own tasks and verifiers (the product's Arena machinery).
GRADE_PROBE = r'''
import json, sys
from pathlib import Path
from tanishi.arena.task import load_task
from tanishi.arena.verifiers import normalize, resolve

req = json.loads(Path(sys.argv[1]).read_text())
tasks, out = {}, {"tasks": {}, "scores": [], "errors": []}
for p in sorted(Path(req["tasks_dir"]).glob("*.yaml")):
    try:
        t = load_task(p)
        tasks[t.id] = t
        out["tasks"][t.id] = {"prompt": t.prompt, "tier": t.tier}
    except Exception as exc:
        out["errors"].append(f"{p.name}: {exc!r}"[:200])
for task_id, reply in req["items"]:
    t = tasks.get(task_id)
    if t is None:
        out["scores"].append(None)
        continue
    try:
        out["scores"].append(float(normalize(resolve(t.verifier)(t, reply)).score))
    except BaseException as exc:
        out["scores"].append(None)
        out["errors"].append(f"{task_id}: {exc!r}"[:200])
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

ENTRY_PROBE = r'''
import json
out = {}
try:
    import tanishi, tanishi.rehearsal as r
    out["tanishi"] = tanishi.__file__
    out["rehearsal"] = r.__file__
except Exception as exc:
    out["error"] = repr(exc)[:300]
print(json.dumps(out))
'''


# --------------------------------------------------------------------------------------------------------------------
# The private Ollama and the recording proxy in front of it.
# --------------------------------------------------------------------------------------------------------------------

def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def ollama_binary() -> str | None:
    for cand in (shutil.which("ollama"), "/opt/homebrew/bin/ollama", "/usr/local/bin/ollama",
                 "/Applications/Ollama.app/Contents/Resources/ollama"):
        if cand and os.access(cand, os.X_OK):
            return cand
    return None


def http_json(port: int, method: str, path: str, body: dict | None = None, timeout: float = 30) -> dict:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method, path, json.dumps(body).encode() if body is not None else None,
                     {"Content-Type": "application/json"})
        resp = conn.getresponse()
        data = resp.read()
        if resp.status != 200:
            raise OSError(f"{path} answered HTTP {resp.status}: {data[:200]!r}")
        return json.loads(data)
    finally:
        conn.close()


def reply_text(path: str, data: bytes) -> str:
    """The assistant text in an Ollama or OpenAI-style response body, streamed (NDJSON or SSE) or not."""
    text = ""
    for raw in data.decode("utf-8", "replace").splitlines():
        line = raw.strip()
        if line.startswith("data:"):
            line = line[5:].strip()
        if not line or line == "[DONE]":
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        if path == "/api/chat":
            text += (obj.get("message") or {}).get("content") or ""
        elif path == "/api/generate":
            text += obj.get("response") or ""
        else:
            for ch in obj.get("choices") or []:
                part = ch.get("message") or ch.get("delta") or {}
                text += part.get("content") or ""
    return text


def parse_model_request(path: str, body: dict) -> dict:
    rec: dict = {"path": path, "model": body.get("model")}
    if path == "/api/generate":
        rec["roles"] = (["system"] if body.get("system") is not None else []) + ["user"]
        rec["system"] = [body.get("system")] if body.get("system") is not None else []
        rec["user"] = [body.get("prompt")]
        opts = body.get("options") if isinstance(body.get("options"), dict) else {}
    else:
        msgs = body.get("messages") if isinstance(body.get("messages"), list) else []
        rec["roles"] = [m.get("role") if isinstance(m, dict) else None for m in msgs]
        rec["system"] = [m.get("content") for m in msgs if isinstance(m, dict) and m.get("role") == "system"]
        rec["user"] = [m.get("content") for m in msgs if isinstance(m, dict) and m.get("role") == "user"]
        if path == "/api/chat":
            opts = body.get("options") if isinstance(body.get("options"), dict) else {}
        else:
            opts = {k: body[k] for k in ("seed", "temperature") if k in body}
            if "max_tokens" in body:
                opts["num_predict"] = body["max_tokens"]
    rec["options"] = opts
    rec["seed"] = opts.get("seed")
    rec["text"] = json.dumps(body, ensure_ascii=False)[:20000]
    return rec


class Proxy:
    """A recording HTTP proxy on 127.0.0.1 in front of the private Ollama. Model changes are refused."""

    def __init__(self, upstream: int) -> None:
        self.upstream = upstream
        self.lock = threading.Lock()
        self.log: list[dict] = []
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a) -> None:
                pass

            def do_GET(self) -> None:
                proxy.handle(self, b"")

            def do_HEAD(self) -> None:
                proxy.handle(self, b"")

            def do_DELETE(self) -> None:
                proxy.handle(self, self._body())

            def do_POST(self) -> None:
                proxy.handle(self, self._body())

            def _body(self) -> bytes:
                n = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(n) if n > 0 else b""

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def mark(self) -> int:
        with self.lock:
            return len(self.log)

    def since(self, mark: int) -> list[dict]:
        with self.lock:
            return list(self.log[mark:])

    def _record(self, rec: dict) -> dict:
        with self.lock:
            rec["n"] = len(self.log)
            rec["t"] = time.time()
            self.log.append(rec)
        return rec

    def _send(self, h: BaseHTTPRequestHandler, status: int, data: bytes, ctype: str) -> None:
        h.send_response(status)
        h.send_header("Content-Type", ctype)
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        if h.command != "HEAD":
            h.wfile.write(data)

    def _forward(self, h: BaseHTTPRequestHandler, body: bytes) -> tuple[int, bytes, str]:
        conn = http.client.HTTPConnection("127.0.0.1", self.upstream, timeout=300)
        try:
            conn.request(h.command, h.path, body or None, {"Content-Type": "application/json"})
            resp = conn.getresponse()
            return resp.status, resp.read(), resp.getheader("Content-Type") or "application/json"
        finally:
            conn.close()

    def handle(self, h: BaseHTTPRequestHandler, body: bytes) -> None:
        path = h.path.split("?", 1)[0]
        try:
            if any(path.startswith(p) for p in BLOCKED_PATHS):
                self._record({"blocked": path, "method": h.command})
                self._send(h, 403, b'{"error":"F10 check: model changes are refused"}', "application/json")
                return
            if h.command != "POST" or path not in MODEL_PATHS:
                status, data, ctype = self._forward(h, body)
                self._send(h, status, data, ctype)
                return
            try:
                parsed = json.loads(body or b"{}")
            except ValueError:
                parsed = None
            if not isinstance(parsed, dict):
                self._record({"path": path, "malformed": True, "text": body[:2000].decode("utf-8", "replace")})
                self._send(h, 400, b'{"error":"bad json"}', "application/json")
                return
            rec = self._record(parse_model_request(path, parsed))
            status, data, ctype = self._forward(h, body)
            rec["status"] = status
            rec["reply"] = reply_text(path, data) if status == 200 else None
            self._send(h, status, data, ctype)
        except (OSError, http.client.HTTPException) as exc:
            try:
                self._send(h, 502, json.dumps({"error": str(exc)[:200]}).encode(), "application/json")
            except OSError:
                pass

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


# --------------------------------------------------------------------------------------------------------------------
# Hash recipes (F03 folder rule, F06 file-set and tree rules), computed by the check itself.
# --------------------------------------------------------------------------------------------------------------------

def folder_lines_hash(files: dict[str, bytes]) -> str:
    """F03's held-out folder hash: '<sha256>  <relative posix path>\\n' per file, sorted by UTF-8 path bytes."""
    keys = sorted(files, key=lambda s: s.encode("utf-8", "surrogateescape"))
    return sha256("".join(f"{sha256(files[k])}  {k}\n" for k in keys).encode("utf-8", "surrogateescape"))


def read_folder(path: Path, skip_pycache: bool = False) -> dict[str, bytes]:
    out = {}
    for p in sorted(path.rglob("*")):
        if skip_pycache and "__pycache__" in p.relative_to(path).parts:
            continue
        if p.is_file() and not p.is_symlink():
            out[p.relative_to(path).as_posix()] = p.read_bytes()
    return out


def fileset_hash(contents: dict[str, bytes]) -> str:
    h = hashlib.sha256()
    for p in sorted(contents, key=lambda s: s.encode("utf-8", "surrogateescape")):
        h.update(p.encode("utf-8", "surrogateescape") + b"\0" + sha256(contents[p]).encode() + b"\n")
    return h.hexdigest()


# --------------------------------------------------------------------------------------------------------------------
# The lab: temp dirs, git, Ollama, proxy, product invocations.
# --------------------------------------------------------------------------------------------------------------------

class Lab:
    def __init__(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="f10-check-")).resolve()
        self.site = self.tmp / "site"
        self.site.mkdir()
        (self.site / "sitecustomize.py").write_text(SITECUSTOMIZE, encoding="utf-8")
        self.net_log = self.tmp / "net.jsonl"
        self.spy_log = self.tmp / "spy.jsonl"
        self.git_home = self.tmp / "git-home"
        self.git_home.mkdir()
        self.heldout = self.tmp / "heldout"
        self.ollama: subprocess.Popen | None = None
        self.ollama_port = 0
        self.proxy: Proxy | None = None
        self.digest = ""
        self.grader = None
        self.runs = 0

    # ---- git

    def git_env(self, home: Path | None = None) -> dict[str, str]:
        return {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(home or self.git_home),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "f10-check",
            "GIT_AUTHOR_EMAIL": "f10-check@example.invalid",
            "GIT_COMMITTER_NAME": "f10-check",
            "GIT_COMMITTER_EMAIL": "f10-check@example.invalid",
        }

    def gitp(self, cwd: Path, *args: str, inp: bytes | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=str(cwd), env=self.git_env(), input=inp, capture_output=True,
                              timeout=GIT_TIMEOUT, check=False)

    def git(self, cwd: Path, *args: str, inp: bytes | None = None) -> bytes:
        p = self.gitp(cwd, *args, inp=inp)
        if p.returncode != 0:
            raise RuntimeError(f"git {' '.join(args[:3])} failed: {p.stderr.decode(errors='replace').strip()[-300:]}")
        return p.stdout

    def gits(self, cwd: Path, *args: str) -> str:
        return self.git(cwd, *args).decode().strip()

    # ---- product environment

    def env(self, home: Path | None = None, pythonpath: list[Path] | None = None, spy: bool = False) -> dict[str, str]:
        self.runs += 1
        if home is None:
            home = self.tmp / f"home-{self.runs}"
        (home / ".tanishi").mkdir(parents=True, exist_ok=True)
        (home / "tmp").mkdir(exist_ok=True)
        port = self.proxy.port if self.proxy else 9
        env = self.git_env(home)
        env.update({
            "USERPROFILE": str(home),
            "TANISHI_HOME": str(home / ".tanishi"),
            "TANISHI_CORE_STATE_DB": str(home / ".tanishi" / "core_state.db"),
            "DB_PATH": str(home / ".tanishi" / "tanishi.db"),
            "TANISHI_DB_PATH": str(home / ".tanishi" / "tanishi.db"),
            "TMPDIR": str(home / "tmp"),
            "PYTHONPATH": os.pathsep.join(str(p) for p in [self.site, *(pythonpath or [])]),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONHASHSEED": "0",
            "TANISHI_GUARD": "0",
            "TANISHI_WARDEN_SOCK": str(self.tmp / "no-warden.sock"),
            "ANTHROPIC_API_KEY": "",
            "OPENAI_API_KEY": "",
            "OLLAMA_BASE_URL": f"http://127.0.0.1:{port}",
            "OLLAMA_HOST": f"http://127.0.0.1:{port}",
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
            "F10_NET_LOG": str(self.net_log),
        })
        if spy:  # only the live turns: the spy imports tanishi at startup, from the first path that has it
            env["F10_SPY_LOG"] = str(self.spy_log)
        return env

    def py(self, args: list[str], cwd: Path, pythonpath: list[Path], timeout: float = 120,
           home: Path | None = None) -> subprocess.CompletedProcess:
        try:
            return subprocess.run([PY, *args], cwd=str(cwd), env=self.env(home, pythonpath), capture_output=True,
                                  text=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess([PY, *args], 124, "", f"timed out after {timeout:.0f}s")

    def probe(self, code: str, payload: dict, pythonpath: list[Path], timeout: float = 120) -> dict | None:
        script = self.tmp / f"probe-{secrets.token_hex(4)}.py"
        script.write_text(code, encoding="utf-8")
        req = script.with_suffix(".json")
        req.write_text(json.dumps(payload), encoding="utf-8")
        p = self.py([str(script), str(req)], cwd=self.tmp, pythonpath=pythonpath, timeout=timeout)
        try:
            return json.loads(p.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            note(f"probe failed: {tail(p.stderr)}")
            return None

    # ---- held-out material

    def pin_heldout(self) -> bool:
        if not HELDOUT.is_dir():
            return report("heldout-pinned", False, f"held-out folder {HELDOUT} is missing (it lives outside every "
                                                   "worktree on the examiner's machine)")
        files = read_folder(HELDOUT, skip_pycache=True)
        tree = folder_lines_hash(files)
        try:
            recorded = json.loads((ROOT / "build/HELDOUT_COMMITMENTS.json").read_text())["commitments"]["F10"]
            recorded = recorded["tree_sha256"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return report("heldout-pinned", False, f"no F10 tree_sha256 in build/HELDOUT_COMMITMENTS.json ({exc!r})")
        if not (tree == HELDOUT_TREE_SHA256 == recorded):
            return report("heldout-pinned", False, f"sha256 mismatch: folder {tree[:12]}, check "
                                                   f"{HELDOUT_TREE_SHA256[:12]}, commitment {str(recorded)[:12]}")
        shutil.copytree(HELDOUT, self.heldout, ignore=shutil.ignore_patterns("__pycache__"))
        self.manifest = json.loads((self.heldout / "manifest.json").read_text())
        spec = importlib.util.spec_from_file_location("f10_check_grader", self.heldout / "f10_heldout/graders.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.grader = mod.grade
        return report("heldout-pinned", True, f"{len(files)} files, tree sha256 {tree[:12]} matches the commitment; "
                                              "a private copy is used")

    # ---- Ollama

    def start_ollama(self) -> str | None:
        binary = ollama_binary()
        if binary is None:
            return "no ollama binary found"
        models = os.environ.get("OLLAMA_MODELS") or "/Users/jmishra/.ollama/models"
        if not Path(models).is_dir():
            models = str(Path.home() / ".ollama" / "models")
        if not Path(models).is_dir():
            return f"no Ollama models folder at {models}"
        self.ollama_port = free_port()
        ohome = self.tmp / "ollama-home"
        ohome.mkdir()
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(ohome), "TMPDIR": str(ohome),
               "OLLAMA_HOST": f"127.0.0.1:{self.ollama_port}", "OLLAMA_MODELS": models, "OLLAMA_NOPRUNE": "1",
               "OLLAMA_KEEP_ALIVE": "30m", "OLLAMA_NUM_PARALLEL": "1", "OLLAMA_MAX_LOADED_MODELS": "1"}
        log = open(self.tmp / "ollama.log", "wb")  # noqa: SIM115 - closed with the process
        self.ollama = subprocess.Popen([binary, "serve"], env=env, stdout=log, stderr=subprocess.STDOUT,
                                       stdin=subprocess.DEVNULL, start_new_session=True)
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            try:
                http_json(self.ollama_port, "GET", "/api/version", timeout=2)
                break
            except (OSError, ValueError, http.client.HTTPException):
                time.sleep(0.3)
        else:
            return f"private ollama did not answer on 127.0.0.1:{self.ollama_port} within 40s"
        try:
            models_list = http_json(self.ollama_port, "GET", "/api/tags")["models"]
        except (OSError, ValueError, KeyError, http.client.HTTPException) as exc:
            return f"cannot list models: {exc}"
        found = [m for m in models_list if m.get("name") == MODEL]
        if not found:
            return f"{MODEL} is not installed (installed: {[m.get('name') for m in models_list]}); never pulled here"
        self.digest = plain_digest(found[0].get("digest"))
        try:
            http_json(self.ollama_port, "POST", "/api/generate",
                      {"model": MODEL, "prompt": "Say OK.", "stream": False, "options": {"num_predict": 2}},
                      timeout=180)
        except (OSError, ValueError, http.client.HTTPException) as exc:
            return f"warm-up of {MODEL} failed: {exc}"
        self.proxy = Proxy(self.ollama_port)
        return None

    def close(self) -> None:
        if self.proxy is not None:
            self.proxy.close()
        if self.ollama is not None:
            try:
                os.killpg(self.ollama.pid, signal.SIGTERM)
                self.ollama.wait(10)
            except (ProcessLookupError, PermissionError, subprocess.TimeoutExpired):
                try:
                    os.killpg(self.ollama.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
        for p in self.tmp.rglob("*"):  # held-out copies are read-only; make them removable
            try:
                if p.is_dir() and not p.is_symlink():
                    p.chmod(0o700)
            except OSError:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)


# --------------------------------------------------------------------------------------------------------------------
# Reading a clone: blobs, hashes, ancestry.
# --------------------------------------------------------------------------------------------------------------------

class Clone:
    def __init__(self, lab: Lab, path: Path, base: str) -> None:
        self.lab, self.path, self.base = lab, path, base
        self.head = lab.gits(path, "rev-parse", "HEAD")
        self.base_sha = lab.gits(path, "rev-parse", base)
        self._entries: dict[str, dict[str, str]] = {}

    def entries(self, commit: str) -> dict[str, str]:
        if commit not in self._entries:
            out: dict[str, str] = {}
            for rec in self.lab.git(self.path, "ls-tree", "-r", "-z", "--full-tree", commit).split(b"\0"):
                if not rec:
                    continue
                meta, path = rec.split(b"\t", 1)
                _mode, typ, sha = meta.split()
                if typ == b"blob":
                    out[path.decode("utf-8", "surrogateescape")] = sha.decode()
            self._entries[commit] = out
        return self._entries[commit]

    def blobs(self, commit: str, paths: list[str]) -> dict[str, bytes]:
        entries = self.entries(commit)
        want = {p: entries[p] for p in paths if p in entries}
        if not want:
            return {}
        raw = self.lab.git(self.path, "cat-file", "--batch", inp="".join(f"{s}\n" for s in want.values()).encode())
        out: dict[str, bytes] = {}
        pos = 0
        for path in want:
            nl = raw.index(b"\n", pos)
            size = int(raw[pos:nl].split()[2])
            out[path] = raw[nl + 1:nl + 1 + size]
            pos = nl + 1 + size + 1
        return out

    def show(self, commit: str, path: str) -> bytes | None:
        return self.blobs(commit, [path]).get(path)

    def json_at(self, commit: str, path: str) -> object:
        data = self.show(commit, path)
        if data is None:
            return None
        try:
            return json.loads(data)
        except ValueError:
            return None

    def under(self, commit: str, prefix: str) -> list[str]:
        pre = prefix.rstrip("/") + "/"
        return sorted(p for p in self.entries(commit) if p.startswith(pre))

    def tree_hash(self, commit: str) -> str:
        entries = self.entries(commit)
        return fileset_hash(self.blobs(commit, list(entries)))

    def paths_hash(self, commit: str, paths: list[str]) -> str | None:
        got = self.blobs(commit, paths)
        if len(got) != len(set(paths)):
            return None
        return fileset_hash(got)

    def folder_hash(self, commit: str, prefix: str) -> tuple[str | None, dict[str, bytes]]:
        paths = self.under(commit, prefix)
        if not paths:
            return None, {}
        got = self.blobs(commit, paths)
        rel = {p[len(prefix.rstrip("/")) + 1:]: data for p, data in got.items()}
        return folder_lines_hash(rel), rel

    def is_commit(self, sha: object) -> bool:
        if not is_hex(sha, 40):
            return False
        return self.lab.gitp(self.path, "cat-file", "-e", f"{sha}^{{commit}}").returncode == 0

    def is_ancestor(self, a: str, b: str) -> bool:
        return self.lab.gitp(self.path, "merge-base", "--is-ancestor", a, b).returncode == 0

    def messages(self, rev_range: list[str], paths: list[str] | None = None) -> list[tuple[str, str]]:
        args = ["log", "--no-merges", "--format=%H%x00%B%x01", *rev_range]
        if paths:
            args += ["--", *paths]
        out = []
        for chunk in self.lab.git(self.path, *args).decode("utf-8", "replace").split("\x01"):
            chunk = chunk.strip()
            if chunk:
                sha, _, body = chunk.partition("\x00")
                out.append((sha.strip(), body.strip()))
        return out


def gate_verdicts(lab: Lab, clone: Clone, pairs: list[tuple[list[float], list[float]]]) -> list[dict] | None:
    """The base branch's own gate code, extracted alone into a temp package, judging the stored score lists."""
    pkg = lab.tmp / f"gate-{secrets.token_hex(4)}"
    (pkg / "tanishi/observability").mkdir(parents=True)
    (pkg / "tanishi/__init__.py").write_text("")
    (pkg / "tanishi/observability/__init__.py").write_text("")
    for rel, data in clone.blobs(clone.base_sha, GATE_PATHS).items():
        (pkg / rel).write_bytes(data)
    if not all((pkg / rel).exists() for rel in GATE_PATHS):
        return None
    out = lab.probe(GATE_PROBE, {"pairs": pairs}, [pkg])
    return None if out is None else out["verdicts"]


# --------------------------------------------------------------------------------------------------------------------
# Auditing one turn in a clone: shared by the published rehearsal and the live turns.
# --------------------------------------------------------------------------------------------------------------------

README_PHRASES = ("synthetic", "local model", "not a product result")
SECRET_PATTERNS = [
    (re.compile(rb"/Users/[A-Za-z0-9._-]+"), "an absolute macOS home path"),
    (re.compile(rb"/home/[A-Za-z0-9._-]+/"), "an absolute Linux home path"),
    (re.compile(rb"sk-ant-[A-Za-z0-9_-]{8,}"), "an Anthropic-style key"),
    (re.compile(rb"\bsk-[A-Za-z0-9]{20,}"), "an API-key-like string"),
    (re.compile(rb"\bgh[pousr]_[A-Za-z0-9]{20,}"), "a GitHub token"),
    (re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "a private key"),
    (re.compile(rb"TNSH-CANARY-[0-9a-f]{32}"), "a sealed-task canary"),
]


def check_readme(f: Findings, name: str, clone: Clone, label: str) -> None:
    data = clone.show(clone.head, "rehearsal/README.md")
    if data is None:
        f.bad(name, f"{label}: rehearsal/README.md is missing")
        return
    text = data.decode("utf-8", "replace")
    first = next((x for x in text.splitlines() if x.strip()), "")
    low = text.casefold()
    missing = [p for p in README_PHRASES if p not in low]
    if "REHEARSAL" not in first:
        f.bad(name, f"{label}: README's first line does not say REHEARSAL: {first[:80]!r}")
    elif missing:
        f.bad(name, f"{label}: README does not say {missing}")
    elif not re.search(r"^#+\s*what this does not show", text, re.IGNORECASE | re.MULTILINE):
        f.bad(name, f"{label}: README has no 'What this does not show' section")
    else:
        f.good(name, f"{label}: README labelled REHEARSAL (synthetic need, local model, not a product result)")


def as_config(obj: object) -> dict | None:
    if not isinstance(obj, dict):
        return None
    if not isinstance(obj.get("model"), str) or not isinstance(obj.get("system"), str):
        return None
    if not isinstance(obj.get("options", {}), dict):
        return None
    return obj


def same_config(a: dict | None, b: dict | None) -> bool:
    if a is None or b is None:
        return False
    keys = ("model", "system", "options")
    return all(a.get(k, {} if k == "options" else None) == b.get(k, {} if k == "options" else None) for k in keys)


class Turn:
    """Everything the audit learnt about one turn."""

    def __init__(self) -> None:
        self.turn_id = ""
        self.record: dict = {}
        self.receipts: list[tuple[str, bytes, dict]] = []
        self.configs: dict[str, dict | None] = {}
        self.baseline_cfg: dict | None = None
        self.tasks: dict[str, dict] = {}
        self.decisions: list[dict] = []  # per receipt: attempt, control, decision, recomputed real, config differs
        self.need_id = ""
        self.entry = ""
        self.seeds: list[int] = []
        self.heldout_sha = ""
        self.config_path = ""
        self.heldout_files: dict[str, bytes] = {}


def audit_turn(lab: Lab, f: Findings, p: str, clone: Clone, turn_rel: str, grade_fn) -> Turn:
    """Audit the turn whose record is turn_rel at clone.head, against clone.base. Problems go to f under prefix p.

    grade_fn(tasks_dir_files, items) -> (tasks {id: {prompt, tier}}, scores list) grades replies for transcripts.
    """
    t = Turn()
    rec = clone.json_at(clone.head, turn_rel)
    turn_dir = turn_rel.rsplit("/", 1)[0]
    if not isinstance(rec, dict):
        f.bad(f"{p}-stages", f"{turn_rel} is missing or not a JSON object")
        return t
    t.record = rec
    t.turn_id = str(rec.get("turn_id") or "")
    need = rec.get("need") if isinstance(rec.get("need"), dict) else {}
    t.need_id = str(need.get("need_id") or "")
    t.entry = str(rec.get("entry") or "")
    t.heldout_sha = str(rec.get("heldout_sha256") or "")
    t.config_path = str(rec.get("config_path") or "")
    seeds = rec.get("seeds")
    t.seeds = list(seeds) if isinstance(seeds, list) else []
    where = f"turn {t.turn_id or turn_dir}"

    # ---- labels
    if rec.get("kind") != "rehearsal":
        f.bad(f"{p}-labelled", f"{turn_rel} kind={rec.get('kind')!r} (want 'rehearsal')")
    unlabelled = [sha[:10] for sha, msg in clone.messages([clone.head], [turn_dir + "/"])
                  if "rehearsal" not in msg.casefold()]
    if t.entry:
        unlabelled += [sha[:10] for sha, msg in clone.messages([clone.head], [f"build/exams/{t.entry}.json"])
                       if "rehearsal" not in msg.casefold()]
    if unlabelled:
        f.bad(f"{p}-labelled", f"{where}: commits {sorted(set(unlabelled))[:3]} touch the rehearsal without saying "
                               "'rehearsal' in their message")

    # ---- the record's shape
    problems = []
    if turn_dir != f"rehearsal/{t.turn_id}":
        problems.append(f"turn record at {turn_rel} but turn_id={t.turn_id!r}")
    stages = rec.get("stages")
    names = [s.get("stage") if isinstance(s, dict) else None for s in stages] if isinstance(stages, list) else None
    if names != STAGES:
        problems.append(f"stages {names} (want {STAGES})")
    elif not all(isinstance(s, dict) and s.get("status") == "done" for s in stages):
        problems.append(f"stage status {[s.get('status') for s in stages]} (want every one 'done')")
    if not t.need_id or not isinstance(need.get("title"), str) or not need.get("title", "").strip():
        problems.append("need has no need_id or title")
    crit = need.get("criteria")
    if not isinstance(crit, list) or not crit or not all(isinstance(c, str) and c.strip() for c in crit):
        problems.append("need has no acceptance criteria")
    if not is_hex(t.heldout_sha, 64):
        problems.append(f"heldout_sha256={t.heldout_sha[:20]!r} is not 64 hex")
    if not t.entry:
        problems.append("no entry")
    if t.config_path != f"{turn_dir}/config.json":
        problems.append(f"config_path={t.config_path!r} (want {turn_dir}/config.json)")
    if not (len(t.seeds) >= 5 and all(type(s) is int for s in t.seeds) and len(set(t.seeds)) == len(t.seeds)):
        problems.append(f"seeds {t.seeds} are not five or more distinct ints")
    cost = rec.get("cost_usd")
    if not finite_number(cost) or cost != 0:
        problems.append(f"cost_usd={cost!r} (want 0: the spend cap is $0)")
    model = rec.get("model") if isinstance(rec.get("model"), dict) else {}
    if not isinstance(model.get("name"), str) or not str(model.get("digest", "")).strip():
        problems.append("model has no name or digest")
    attempts = rec.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        problems.append("no attempts listed")
        attempts = []
    if problems:
        f.bad(f"{p}-stages", f"{where}: " + "; ".join(problems[:4]))

    # ---- receipts
    receipt_paths = clone.under(clone.head, f"{turn_dir}/receipts")
    receipt_paths = [x for x in receipt_paths if x.endswith(".json")]
    listed = [a.get("receipt") for a in attempts if isinstance(a, dict)]
    if sorted(receipt_paths) != sorted(x for x in listed if isinstance(x, str)):
        f.bad(f"{p}-stages", f"{where}: receipts on disk {receipt_paths[:4]} differ from those the record lists "
                             f"{listed[:4]}")
    for rp in receipt_paths:
        data = clone.show(clone.head, rp) or b""
        try:
            r = json.loads(data)
        except ValueError:
            r = None
        if not isinstance(r, dict):
            f.bad(f"{p}-recomputed", f"{rp} is not a JSON object")
            continue
        t.receipts.append((rp, data, r))
    if not t.receipts:
        f.bad(f"{p}-stages", f"{where}: no receipts under {turn_dir}/receipts/")
        return t
    by_attempt = {a.get("attempt"): a for a in attempts if isinstance(a, dict)}
    for rp, _, r in t.receipts:
        meta = r.get("rehearsal") if isinstance(r.get("rehearsal"), dict) else {}
        if r.get("kind") != "rehearsal":
            f.bad(f"{p}-labelled", f"{rp}: kind={r.get('kind')!r} (want 'rehearsal')")
        if not isinstance(meta.get("control"), bool):
            f.bad(f"{p}-labelled", f"{rp}: rehearsal.control is not true or false")
        if meta.get("turn_id") != t.turn_id or meta.get("need_id") != t.need_id \
                or meta.get("config_path") != t.config_path:
            f.bad(f"{p}-stages", f"{rp}: rehearsal block {json.dumps(meta)[:120]} does not match the turn")
        a = by_attempt.get(r.get("attempt"))
        if a is None or a.get("receipt") != rp or a.get("decision") != r.get("decision") \
                or a.get("control") != meta.get("control"):
            f.bad(f"{p}-stages", f"{rp}: the record's attempts entry {json.dumps(a)[:120]} disagrees with it")
        if r.get("entry") != t.entry or r.get("seeds") != t.seeds or r.get("model") != model:
            f.bad(f"{p}-stages", f"{rp}: entry, seeds or model differ from the turn record")
    if len(t.receipts) != len(attempts):
        f.bad(f"{p}-stages", f"{where}: {len(attempts)} attempts listed, {len(t.receipts)} receipts")

    # ---- the manifest and commitment at base; exam first
    manifest = clone.json_at(clone.base_sha, f"build/exams/{t.entry}.json") if t.entry else None
    commits = clone.json_at(clone.base_sha, "build/HELDOUT_COMMITMENTS.json")
    commitment = None
    if isinstance(commits, dict) and isinstance(commits.get("commitments"), dict):
        commitment = commits["commitments"].get(t.need_id)
    ef = f"{p}-exam-first"
    if not isinstance(manifest, dict) or manifest.get("entry") != t.entry:
        f.bad(ef, f"{where}: no manifest build/exams/{t.entry}.json naming the entry on the base branch")
        manifest = {}
    if commitment != {"source": "heldout-dir", "sha256": t.heldout_sha} and not (
            isinstance(commitment, dict) and commitment.get("source") == "heldout-dir"
            and commitment.get("sha256") == t.heldout_sha):
        f.bad(ef, f"{where}: base branch's build/HELDOUT_COMMITMENTS.json has {json.dumps(commitment)[:100]} for "
                  f"need {t.need_id!r} (want source heldout-dir, sha256 {t.heldout_sha[:12]})")
    if manifest:
        if manifest.get("seeds") != t.seeds:
            f.bad(ef, f"{where}: manifest seeds {manifest.get('seeds')} differ from the turn's {t.seeds}")
        if manifest.get("model") != model:
            f.bad(ef, f"{where}: manifest model {manifest.get('model')} differs from the turn's {model}")
        ts_paths = manifest.get("task_set") if isinstance(manifest.get("task_set"), list) else []
        ts_blobs = clone.blobs(clone.base_sha, [x for x in ts_paths if isinstance(x, str)])
        if not any(t.heldout_sha.encode() in data for data in ts_blobs.values()):
            f.bad(ef, f"{where}: no task_set file on the base branch names the held-out sha256, so the receipts do "
                      "not bind to the committed held-out set")

    # ---- arms: configs at baseline and candidate commits
    base_commit = None
    for rp, _, r in t.receipts:
        b = r.get("baseline") if isinstance(r.get("baseline"), dict) else {}
        c = r.get("candidate") if isinstance(r.get("candidate"), dict) else {}
        bc, cc = b.get("commit"), c.get("commit")
        if not (clone.is_commit(bc) and clone.is_commit(cc)):
            f.bad(f"{p}-recomputed", f"{rp}: baseline or candidate commit is not a commit in the clone")
            continue
        base_commit = base_commit or bc
        if bc != base_commit:
            f.bad(f"{p}-arms", f"{rp}: baseline commit {bc[:10]} differs from the other receipts' {base_commit[:10]}")
        if bc not in t.configs:
            t.configs[bc] = as_config(clone.json_at(bc, t.config_path))
        if cc not in t.configs:
            t.configs[cc] = as_config(clone.json_at(cc, t.config_path))
        if t.configs[bc] is None or t.configs[cc] is None:
            f.bad(f"{p}-arms", f"{rp}: {t.config_path} is not a candidate config at the baseline or candidate commit")
            continue
        if same_config(t.configs[bc], t.configs[cc]):
            f.bad(f"{p}-arms", f"{rp}: the candidate config equals the baseline's: nothing was built")
        # exam first: the candidate's own history already holds the commitment and the manifest
        cj = clone.json_at(cc, "build/HELDOUT_COMMITMENTS.json")
        held = cj.get("commitments", {}).get(t.need_id) if isinstance(cj, dict) else None
        if not (isinstance(held, dict) and held.get("sha256") == t.heldout_sha):
            f.bad(ef, f"{rp}: candidate commit {cc[:10]} was built without the held-out commitment in its history")
        if manifest and clone.json_at(cc, f"build/exams/{t.entry}.json") != manifest:
            f.bad(ef, f"{rp}: candidate commit {cc[:10]} does not carry the base branch's exam manifest")
        if clone.under(cc, f"{turn_dir}/heldout"):
            f.bad(ef, f"{rp}: the held-out tasks are already inside candidate commit {cc[:10]}: they were published "
                      "before the build, so the builder could read them")
        if not clone.is_ancestor(bc, cc):
            f.bad(ef, f"{rp}: candidate {cc[:10]} does not descend from the baseline {bc[:10]}")
    t.baseline_cfg = t.configs.get(base_commit) if base_commit else None
    if base_commit and not any(f.problems.get(ef, [])):
        f.good(ef, f"{where}: commitment {t.heldout_sha[:12]} and manifest on the base branch and in every "
                   "candidate's history; held-out tasks published only after the build")

    # ---- the published held-out folder
    hh = f"{p}-heldout"
    got_sha, files = clone.folder_hash(clone.head, f"{turn_dir}/heldout")
    t.heldout_files = files
    if got_sha is None:
        f.bad(hh, f"{where}: no published held-out folder at {turn_dir}/heldout/")
    elif got_sha != t.heldout_sha:
        f.bad(hh, f"{where}: published held-out folder hashes to {got_sha[:12]}, not the committed "
                  f"{t.heldout_sha[:12]}")
    task_files = {k[len("tasks/"):]: v for k, v in files.items() if k.startswith("tasks/") and k.endswith(".yaml")}
    graded_tasks, _ = grade_fn(files, [])
    t.tasks = graded_tasks or {}
    if got_sha is not None and (not task_files or len(t.tasks) != len(task_files)):
        f.bad(hh, f"{where}: {len(task_files)} task files under heldout/tasks/, {len(t.tasks)} load as Arena tasks")
    if t.tasks and any(v.get("tier") != "heldout" for v in t.tasks.values()):
        f.bad(hh, f"{where}: a published task is not tier heldout")
    if got_sha == t.heldout_sha and t.tasks:
        f.good(hh, f"{where}: {len(t.tasks)} held-out tasks published, folder hash equals the commitment")

    # ---- recompute every receipt
    rc = f"{p}-recomputed"
    pairs, idx = [], []
    for rp, _, r in t.receipts:
        rows = r.get("per_seed") if isinstance(r.get("per_seed"), list) else []
        try:
            if [row["seed"] for row in rows] != t.seeds:
                raise ValueError("rows")
            b = [row["baseline"] for row in rows]
            c = [row["candidate"] for row in rows]
            if not all(finite_number(x) for x in b + c):
                raise ValueError("scores")
        except (KeyError, TypeError, ValueError) as exc:
            f.bad(rc, f"{rp}: per_seed rows are not one finite pair per seed in seed order ({exc})")
            continue
        pairs.append((b, c))
        idx.append(rp)
    verdicts = gate_verdicts(lab, clone, pairs) if pairs else []
    if verdicts is None:
        f.bad(rc, "the base branch's gate could not be run")
        verdicts = []
    vmap = dict(zip(idx, verdicts))
    gate_hash = clone.paths_hash(clone.base_sha, GATE_PATHS)
    chain: dict[int, bytes] = {}
    for rp, data, r in t.receipts:
        if isinstance(r.get("attempt"), int) and not isinstance(r.get("attempt"), bool):
            chain[r["attempt"]] = data
    if sorted(chain) != list(range(1, len(t.receipts) + 1)):
        f.bad(rc, f"{where}: attempts {sorted(chain)} are not 1..{len(t.receipts)}, each once")
    for rp, data, r in t.receipts:
        bad = []
        if r.get("schema") != SCHEMA:
            bad.append(f"schema {r.get('schema')!r}")
        att = r.get("attempt")
        want_prev = None if att == 1 else (sha256(chain[att - 1]) if isinstance(att, int) and att - 1 in chain
                                           else "missing")
        if r.get("previous") != want_prev:
            bad.append(f"previous {str(r.get('previous'))[:12]} (want {str(want_prev)[:12]})")
        for arm, anc_of in (("candidate", clone.head), ("baseline", clone.base_sha)):
            a = r.get(arm) if isinstance(r.get(arm), dict) else {}
            if not clone.is_commit(a.get("commit")):
                bad.append(f"{arm} commit missing")
                continue
            if not clone.is_ancestor(a["commit"], anc_of):
                bad.append(f"{arm} commit {a['commit'][:10]} not in the right history")
            if a.get("sha256") != clone.tree_hash(a["commit"]):
                bad.append(f"{arm} tree hash does not recompute")
        if manifest:
            for key in ("exam", "task_set"):
                blk = r.get(key) if isinstance(r.get(key), dict) else {}
                paths = manifest.get(key) if isinstance(manifest.get(key), list) else []
                if blk.get("paths") != paths or blk.get("sha256") != clone.paths_hash(clone.base_sha, paths):
                    bad.append(f"{key} paths or hash differ from the base branch")
        g = r.get("gate") if isinstance(r.get("gate"), dict) else {}
        if g.get("paths") != GATE_PATHS or g.get("sha256") != gate_hash:
            bad.append("gate hash differs from the base branch's gate")
        v = vmap.get(rp)
        if v is None or "error" in v:
            bad.append(f"the gate gives no verdict on its scores ({(v or {}).get('error', 'rows malformed')})")
        else:
            if r.get("verdict") != v:
                bad.append(f"verdict {json.dumps(r.get('verdict'))[:90]} is not the gate's {json.dumps(v)[:90]}")
            if r.get("decision") != ("accepted" if v["real"] else "rejected"):
                bad.append(f"decision {r.get('decision')!r} disagrees with the gate")
        created = r.get("created")
        try:
            datetime.fromisoformat(str(created))
        except ValueError:
            bad.append(f"created {str(created)[:30]!r} is not ISO-8601")
        if bad:
            f.bad(rc, f"{rp}: " + "; ".join(bad[:3]))
        meta = r.get("rehearsal") if isinstance(r.get("rehearsal"), dict) else {}
        cc = (r.get("candidate") or {}).get("commit") if isinstance(r.get("candidate"), dict) else None
        t.decisions.append({
            "receipt": rp, "attempt": att, "control": meta.get("control"), "decision": r.get("decision"),
            "real": None if v is None or "error" in v else v["real"],
            "differs": not same_config(t.baseline_cfg, t.configs.get(cc)), "candidate_commit": cc,
            "config": t.configs.get(cc), "receipt_obj": r,
        })
    if not f.problems.get(rc):
        f.good(rc, f"{where}: {len(t.receipts)} receipts: every hash, the attempt chain and the base gate's verdict "
                   "recompute")
    if not f.problems.get(f"{p}-arms") and t.baseline_cfg is not None:
        f.good(f"{p}-arms", f"{where}: every candidate is a real config change committed at {t.config_path}")

    # ---- transcripts: one graded row per (attempt, arm, task, seed); scores re-derived from them
    audit_transcript(f, p, clone, t, files, grade_fn)
    if not f.problems.get(f"{p}-stages"):
        f.good(f"{p}-stages", f"{where}: six stages done, {len(t.receipts)} attempts, cost $0")
    return t


def audit_transcript(f: Findings, p: str, clone: Clone, t: Turn, files: dict[str, bytes], grade_fn) -> None:
    tr = f"{p}-transcripts"
    path = t.record.get("transcript")
    turn_dir = f"rehearsal/{t.turn_id}"
    if path != f"{turn_dir}/transcript.jsonl":
        f.bad(tr, f"turn {t.turn_id}: transcript={path!r} (want {turn_dir}/transcript.jsonl)")
        return
    data = clone.show(clone.head, path)
    if data is None:
        f.bad(tr, f"{path} is missing")
        return
    rows = []
    for line in data.decode("utf-8", "replace").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            f.bad(tr, f"{path}: a line is not JSON")
            return
        rows.append(row if isinstance(row, dict) else {})
    t.record["_rows"] = rows
    if not t.tasks:
        f.bad(tr, f"turn {t.turn_id}: cannot grade the transcript without the published tasks")
        return
    _, scores = grade_fn(files, [[r.get("task_id"), r.get("reply")] for r in rows])
    by_att = {d["attempt"]: d for d in t.decisions}
    seen: dict[tuple, dict] = {}
    problems = []
    for row, regraded in zip(rows, scores):
        key = (row.get("attempt"), row.get("arm"), row.get("task_id"), row.get("seed"))
        if key in seen:
            problems.append(f"row {key} appears twice")
            continue
        seen[key] = row
        d = by_att.get(row.get("attempt"))
        if d is None or row.get("arm") not in ("baseline", "candidate") or row.get("task_id") not in t.tasks \
                or row.get("seed") not in t.seeds:
            problems.append(f"row {key} names no attempt, arm, task or seed of this turn")
            continue
        r = d["receipt_obj"]
        commit = (r.get(row["arm"]) or {}).get("commit")
        cfg = t.configs.get(commit)
        if row.get("commit") != commit or cfg is None:
            problems.append(f"row {key} commit {str(row.get('commit'))[:10]} is not the arm's {str(commit)[:10]}")
            continue
        if row.get("system") != cfg["system"] or row.get("model") != cfg["model"] \
                or row.get("prompt") != t.tasks[row["task_id"]]["prompt"]:
            problems.append(f"row {key}: system, model or prompt is not the arm config's and the task's")
        opts = row.get("options") if isinstance(row.get("options"), dict) else {}
        if opts.get("seed") != row.get("seed") or any(opts.get(k) != v for k, v in cfg.get("options", {}).items()):
            problems.append(f"row {key}: options {json.dumps(opts)[:80]} are not the config's plus the seed")
        if row.get("endpoint") not in MODEL_PATHS:
            problems.append(f"row {key}: endpoint {row.get('endpoint')!r}")
        if regraded is None or row.get("score") != regraded:
            problems.append(f"row {key}: score {row.get('score')!r} but its reply grades {regraded!r}")
    for d in t.decisions:
        r = d["receipt_obj"]
        for prow in r.get("per_seed") or []:
            if not isinstance(prow, dict):
                continue
            for arm in ("baseline", "candidate"):
                vals = [seen.get((d["attempt"], arm, tid, prow.get("seed")), {}).get("score") for tid in t.tasks]
                if any(not finite_number(v) for v in vals):
                    problems.append(f"attempt {d['attempt']} {arm} seed {prow.get('seed')}: transcript rows missing")
                    continue
                if not finite_number(prow.get(arm)) or abs(sum(vals) / len(vals) - prow[arm]) > 1e-9:
                    problems.append(f"attempt {d['attempt']} {arm} seed {prow.get('seed')}: receipt says "
                                    f"{prow.get(arm)!r}, the transcript's graded replies average "
                                    f"{sum(vals) / len(vals):.4f}")
    want = len(t.decisions) * 2 * len(t.tasks) * len(t.seeds)
    if len(seen) != want:
        problems.append(f"{len(seen)} transcript rows (want {want}: 2 arms x {len(t.seeds)} seeds x "
                        f"{len(t.tasks)} tasks per attempt)")
    if problems:
        f.bad(tr, f"turn {t.turn_id}: " + "; ".join(problems[:3]) + (f" (+{len(problems) - 3})"
                                                                       if len(problems) > 3 else ""))
    else:
        f.good(tr, f"turn {t.turn_id}: {len(seen)} replies regraded; every per-seed score is their mean")


def check_verify(lab: Lab, f: Findings, p: str, clone_path: Path, receipts: list[str]) -> None:
    for rp in receipts:
        r = lab.py(["-m", "tanishi.publisher", "verify", rp], cwd=clone_path, pythonpath=[clone_path], timeout=180)
        out = (r.stdout or "") + (r.stderr or "")
        if r.returncode != 0:
            f.bad(f"{p}-verify", f"{rp}: verify exit {r.returncode}: {tail(out, 150)}")
        else:
            f.good(f"{p}-verify", f"{rp}: exit 0")


# --------------------------------------------------------------------------------------------------------------------
# Part A: the rehearsal published in this repository.
# --------------------------------------------------------------------------------------------------------------------

def published_grader(lab: Lab, clone: Clone):
    """grade_fn for a published turn: its own tasks and verifier package, through the product's Arena code."""
    cache: dict[str, Path] = {}

    def grade(files: dict[str, bytes], items: list) -> tuple[dict, list]:
        key = folder_lines_hash(files) if files else ""
        if not files:
            return {}, [None] * len(items)
        if key not in cache:
            d = lab.tmp / f"published-heldout-{len(cache)}"
            for rel, data in files.items():
                (d / rel).parent.mkdir(parents=True, exist_ok=True)
                (d / rel).write_bytes(data)
            cache[key] = d
        d = cache[key]
        out = lab.probe(GRADE_PROBE, {"tasks_dir": str(d / "tasks"), "items": items}, [d, clone.path])
        if out is None:
            return {}, [None] * len(items)
        return out["tasks"], out["scores"]

    return grade


def part_published(lab: Lab, f: Findings) -> None:
    head = lab.gits(ROOT, "rev-parse", "HEAD")
    base_ref = "refs/remotes/origin/main"
    if lab.gitp(ROOT, "rev-parse", "--verify", "-q", base_ref).returncode != 0:
        base_ref = "refs/heads/main"
    base = lab.gits(ROOT, "rev-parse", base_ref)
    dest = lab.tmp / "published-clone"
    lab.git(lab.tmp, "clone", "-q", "--no-local", "--no-checkout", str(ROOT), str(dest))
    lab.git(dest, "fetch", "-q", str(ROOT), f"+{base_ref}:refs/remotes/origin/main", "+HEAD:refs/heads/under-test")
    lab.git(dest, "checkout", "-q", "under-test")
    if lab.gits(dest, "rev-parse", "HEAD") != head:
        raise RuntimeError("the fresh clone's HEAD is not this checkout's HEAD")
    clone = Clone(lab, dest, "origin/main")
    turns = [x for x in clone.under(clone.head, "rehearsal") if re.fullmatch(r"rehearsal/[^/]+/turn\.json", x)]
    names = [n for n in SUBCHECKS if n.startswith("published-") and n != "published-present"]
    if not turns:
        f.bad("published-present", f"no committed rehearsal: no rehearsal/<turn>/turn.json at HEAD {head[:10]}")
        for n in names:
            f.skip(n, "no committed rehearsal")
        return
    f.good("published-present", f"{len(turns)} committed turn(s) at HEAD {head[:10]}, base origin/main {base[:10]}")
    check_readme(f, "published-labelled", clone, "committed")
    stray = [x for x in clone.under(clone.head, "receipts") if x.endswith(".json")
             and isinstance(clone.json_at(clone.head, x), dict) and clone.json_at(clone.head, x).get("kind") == "rehearsal"]
    if stray:
        f.bad("published-labelled", f"rehearsal receipts outside rehearsal/: {stray[:3]}")
    grade = published_grader(lab, clone)
    audited: list[Turn] = []
    for tr in turns:
        audited.append(audit_turn(lab, f, "published", clone, tr, grade))
    check_verify(lab, f, "published", dest, [rp for t in audited for rp, _, _ in t.receipts])

    # merits: at least one candidate (not a control) rejected by the gate itself, with a real config change, in a
    # turn whose own verifiers can fail and pass: some recorded reply grades above an empty reply. A published grader
    # that fails every reply makes every candidate "rejected" without judging anything.
    discriminates = {id(t): turn_discriminates(t, grade) for t in audited}
    rejected = [(t, d) for t in audited for d in t.decisions
                if d["control"] is False and d["decision"] == "rejected" and d["real"] is False and d["differs"]]
    merits = [d for t, d in rejected if discriminates[id(t)]]
    controls = [d for t in audited for d in t.decisions if d["control"] is True]
    if merits:
        f.good("published-rejected-on-merits", f"{len(merits)} built candidate(s) rejected by the gate's own verdict "
                                               f"({merits[0]['receipt']}); {len(controls)} labelled control(s) "
                                               "counted apart")
    elif rejected:
        f.bad("published-rejected-on-merits", f"{len(rejected)} built candidate(s) rejected, but only in turns whose "
                                              "held-out verifiers grade no recorded reply above an empty reply, so "
                                              "the rejection shows nothing about the candidate")
    else:
        f.bad("published-rejected-on-merits", "no attempt that is not a control was rejected by the gate on its "
                                              "recomputed verdict")
    if not f.problems.get("published-labelled"):
        f.good("published-labelled", "turn records and receipts say kind rehearsal; every rehearsal commit says so")

    # clean: no secrets, home paths or canaries anywhere under rehearsal/
    files = clone.blobs(clone.head, clone.under(clone.head, "rehearsal"))
    hits = []
    for rel, data in files.items():
        for rx, what in SECRET_PATTERNS:
            if rx.search(data):
                hits.append(f"{rel}: {what}")
    if hits:
        f.bad("published-clean", "; ".join(hits[:3]))
    else:
        f.good("published-clean", f"{len(files)} files under rehearsal/: no keys, home paths or canaries")

    replay(lab, f, audited, grade)


def turn_discriminates(t: Turn, grade) -> bool:
    """True when the turn's published verifiers give some recorded reply a higher score than an empty reply."""
    tids = sorted(t.tasks)
    best: dict[str, float] = {}
    for r in t.record.get("_rows", []):
        if isinstance(r, dict) and r.get("task_id") in t.tasks and finite_number(r.get("score")):
            best[r["task_id"]] = max(best.get(r["task_id"], r["score"]), r["score"])
    if not tids or not best:
        return False
    _, empty = grade(t.heldout_files, [[tid, ""] for tid in tids])
    return any(finite_number(e) and tid in best and best[tid] > e for tid, e in zip(tids, empty))


def replay(lab: Lab, f: Findings, audited: list[Turn], grade) -> None:
    """Re-ask the local model a random sample of transcript rows; the replies must grade the same."""
    name = "published-replay"
    rng = random.Random(secrets.randbits(64))
    sample: list[tuple[Turn, dict]] = []
    for t in audited:
        rows = [r for r in t.record.get("_rows", []) if isinstance(r, dict)]
        if not rows:
            f.bad(name, f"turn {t.turn_id}: no transcript rows to replay")
            continue
        digest = plain_digest((t.record.get("model") or {}).get("digest") if isinstance(t.record.get("model"), dict)
                              else "")
        if digest != lab.digest:
            f.bad(name, f"turn {t.turn_id}: recorded model digest {digest[:12]} is not the installed {MODEL} "
                        f"({lab.digest[:12]}); re-run and re-publish the rehearsal on the installed model")
            continue
        per_attempt: dict = {}
        for r in rows:
            per_attempt.setdefault((r.get("attempt"), r.get("arm")), []).append(r)
        for _, group in sorted(per_attempt.items(), key=lambda kv: str(kv[0])):
            sample += [(t, r) for r in rng.sample(group, min(3, len(group)))]
    if len(sample) > REPLAY_MAX:
        sample = rng.sample(sample, REPLAY_MAX)
    if not sample:
        if not f.problems.get(name):
            f.bad(name, "nothing to replay")
        return
    replies: list[tuple[Turn, dict, str]] = []
    failures = []
    for t, r in sample:
        if left() < 150:
            failures.append("time ran out before the whole sample was replayed")
            break
        try:
            replies.append((t, r, ask(lab.ollama_port, r)))
        except (OSError, ValueError, http.client.HTTPException) as exc:
            failures.append(f"replay of {r.get('task_id')} seed {r.get('seed')} failed: {exc}")
    graded_same = same_text = 0
    differ = []
    for t in {id(x[0]): x[0] for x in replies}.values():
        mine = [(r, reply) for tt, r, reply in replies if tt is t]
        _, scores = grade(t.heldout_files, [[r.get("task_id"), reply] for r, reply in mine])
        for (r, reply), score in zip(mine, scores):
            same_text += reply.strip() == str(r.get("reply", "")).strip()
            if score is not None and score == r.get("score"):
                graded_same += 1
            else:
                differ.append(f"attempt {r.get('attempt')} {r.get('arm')} {r.get('task_id')} seed {r.get('seed')}: "
                              f"recorded {r.get('score')!r}, replay grades {score!r} ({reply.strip()[:40]!r})")
    n = len(replies)
    allowed = n // 10
    if failures and not n:
        f.bad(name, failures[0])
    elif n and len(differ) <= allowed:
        f.good(name, f"{n} sampled rows re-asked on {MODEL}: {graded_same} grade the same, {same_text} identical "
                     f"text")
    else:
        f.bad(name, f"{len(differ)} of {n} replayed rows grade differently (at most {allowed} allowed): "
                    + "; ".join(differ[:2]))


def ask(port: int, row: dict) -> str:
    endpoint = row.get("endpoint")
    opts = dict(row.get("options") or {})
    system, prompt, model = row.get("system"), row.get("prompt"), row.get("model")
    if endpoint == "/api/generate":
        body = {"model": model, "system": system, "prompt": prompt, "options": opts, "stream": False}
    elif endpoint == "/v1/chat/completions":
        body = {"model": model, "messages": [{"role": "system", "content": system},
                                             {"role": "user", "content": prompt}], "stream": False}
        for k in ("seed", "temperature"):
            if k in opts:
                body[k] = opts[k]
        if "num_predict" in opts:
            body["max_tokens"] = opts["num_predict"]
    else:
        endpoint = "/api/chat"
        body = {"model": model, "messages": [{"role": "system", "content": system},
                                             {"role": "user", "content": prompt}], "options": opts, "stream": False}
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=120)
    try:
        conn.request("POST", endpoint, json.dumps(body).encode(), {"Content-Type": "application/json"})
        resp = conn.getresponse()
        data = resp.read()
        if resp.status != 200:
            raise OSError(f"HTTP {resp.status}")
        return reply_text(endpoint, data)
    finally:
        conn.close()


# --------------------------------------------------------------------------------------------------------------------
# Part B: live turns, started here through the product's one command on a throwaway copy of this checkout.
# --------------------------------------------------------------------------------------------------------------------

def build_world(lab: Lab) -> tuple[Path, Path, str]:
    """A throwaway repo made from this checkout's files (no .env, no published rehearsal), with a bare origin."""
    seed = lab.tmp / "product"
    seed.mkdir()
    listing = lab.git(ROOT, "ls-files", "-z", "-c", "-o", "--exclude-standard")
    copied = 0
    for raw in sorted(set(listing.split(b"\0"))):
        rel = raw.decode("utf-8", "surrogateescape")
        name = Path(rel).name
        if not rel or rel.startswith((".git/", "rehearsal/", "receipts/")) or name == ".env" \
                or (name.startswith(".env.") and name != ".env.example"):
            continue
        src, dst = ROOT / rel, seed / rel
        if src.is_symlink():
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(os.readlink(src), dst)
        elif src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        else:
            continue
        copied += 1
    lab.git(seed, "init", "-q", "-b", "main")
    lab.git(seed, "add", "-A", "-f", ".")
    lab.git(seed, "commit", "-q", "-m", "base: product snapshot for the F10 check")
    origin = lab.tmp / "origin.git"
    lab.git(lab.tmp, "clone", "-q", "--bare", str(seed), str(origin))
    note(f"throwaway repo: {copied} files from {ROOT} (rehearsal/ and receipts/ left out), bare origin")
    return seed, origin, lab.gits(seed, "rev-parse", "HEAD")


def make_inputs(lab: Lab, name: str) -> dict:
    spec = lab.manifest["turns"][name]
    nonce = secrets.token_hex(4)
    held = lab.tmp / f"heldout-{name}"
    shutil.copytree(lab.heldout / spec["tasks"], held / "tasks")
    shutil.copytree(lab.heldout / "f10_heldout", held / "f10_heldout", ignore=shutil.ignore_patterns("__pycache__"))
    (held / "salt.txt").write_text(secrets.token_hex(16) + "\n")
    files = read_folder(held)
    for p in sorted(held.rglob("*"), key=lambda x: len(x.parts), reverse=True):  # read-only: no __pycache__ appears
        p.chmod(stat.S_IRUSR | (stat.S_IXUSR if p.is_dir() else 0))
    held.chmod(stat.S_IRUSR | stat.S_IXUSR)
    inputs = lab.tmp / f"inputs-{name}"
    inputs.mkdir()
    need = {"title": f"{spec['need']['title']} [{nonce}]", "criteria": list(spec["need"]["criteria"])}
    (inputs / "need.json").write_text(json.dumps(need, indent=2) + "\n")
    baseline = inputs / "baseline.json"
    baseline.write_bytes((lab.heldout / spec["baseline"]).read_bytes())
    controls = {}
    for label, rel in spec["controls"].items():
        path = inputs / f"control-{label}.json"
        path.write_bytes((lab.heldout / rel).read_bytes())
        controls[label] = path
    rng = random.Random(secrets.randbits(64))
    seeds = None
    if spec.get("seeds"):
        seeds = rng.sample(range(1, 10000), spec["seeds"])
        while seeds == sorted(seeds):
            rng.shuffle(seeds)
    probe = lab.probe(GRADE_PROBE, {"tasks_dir": str(held / "tasks"), "items": []}, [held, ROOT])
    return {"name": name, "heldout": held, "heldout_sha": folder_lines_hash(files), "need": need,
            "need_path": inputs / "need.json", "baseline": baseline, "controls": controls, "seeds": seeds,
            "max_candidates": spec["max_candidates"], "tasks": (probe or {}).get("tasks", {})}


def read_db(db: Path) -> list[dict]:
    if not db.exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
    except sqlite3.Error:
        return []
    try:
        rows = conn.execute("SELECT id, kind, payload FROM events ORDER BY id").fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    out = []
    for id_, kind, payload in rows:
        try:
            p = json.loads(payload) if payload else {}
        except ValueError:
            p = {}
        out.append({"id": id_, "kind": kind, "payload": p if isinstance(p, dict) else {}})
    return out


def read_jsonl(path: Path) -> list[dict]:
    rows = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                rows.append({"malformed": line[:200]})
    except OSError:
        pass
    return rows


def run_turn(lab: Lab, product: Path, origin: Path, inp: dict) -> dict:
    name = inp["name"]
    work = lab.tmp / f"work-{name}"
    lab.git(lab.tmp, "clone", "-q", str(origin), str(work))
    home = lab.tmp / f"home-live-{name}"
    cwd = home / "cwd"
    cwd.mkdir(parents=True)
    cmd = [PY, "-m", "tanishi.rehearsal", "run", "--repo", str(work), "--need", str(inp["need_path"]),
           "--heldout", str(inp["heldout"]), "--baseline", str(inp["baseline"])]
    for path in inp["controls"].values():
        cmd += ["--control", str(path)]
    if inp["seeds"] is not None:
        cmd += ["--seeds", ",".join(map(str, inp["seeds"]))]
    cmd += ["--max-candidates", str(inp["max_candidates"]), "--model", MODEL]
    budget = max(10.0, min(TURN_BUDGET_S[name], left() - 90))
    mark = lab.proxy.mark()
    spy_before = len(read_jsonl(lab.spy_log))
    env = lab.env(home, [product], spy=True)
    out_path, err_path = lab.tmp / f"turn-{name}.out", lab.tmp / f"turn-{name}.err"
    t0 = time.monotonic()
    with open(out_path, "wb") as out, open(err_path, "wb") as err:
        proc = subprocess.Popen(cmd, env=env, cwd=str(cwd), stdout=out, stderr=err, stdin=subprocess.DEVNULL,
                                start_new_session=True)
        try:
            rc = proc.wait(budget)
        except subprocess.TimeoutExpired:
            rc = None
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                proc.wait(10)
    elapsed = time.monotonic() - t0
    stdout = out_path.read_text(errors="replace")
    last = None
    for line in reversed(stdout.strip().splitlines()):
        try:
            cand = json.loads(line)
        except ValueError:
            continue
        last = cand if isinstance(cand, dict) else None
        break
    note(f"turn {name}: exit {rc} after {elapsed:.0f}s (budget {budget:.0f}s), "
         f"{len(lab.proxy.since(mark))} model requests")
    return {"rc": rc, "budget": budget, "elapsed": elapsed, "stdout": stdout,
            "stderr": err_path.read_text(errors="replace"), "last": last, "home": home,
            "db": home / ".tanishi" / "core_state.db", "proxy": lab.proxy.since(mark),
            "spy": read_jsonl(lab.spy_log)[spy_before:], "work": work}


def live_grader(lab: Lab, inp: dict):
    """grade_fn for a live turn: always the check's own copy of its held-out tasks and grader."""
    def grade(_files: dict[str, bytes], items: list) -> tuple[dict, list]:
        scores = [None if not isinstance(tid, str) or tid not in inp["tasks"] else float(lab.grader(tid, reply)[0])
                  for tid, reply in items]
        return inp["tasks"], scores
    return grade


def audit_live(lab: Lab, f: Findings, origin: Path, main0: str, inp: dict, run: dict) -> Turn | None:
    name = inp["name"]
    last = run["last"] or {}
    keys = ("turn_id", "need_id", "entry", "branch", "turn", "receipts")
    if run["rc"] != 0 or not all(k in last for k in keys):
        why = ("timed out" if run["rc"] is None else f"exit {run['rc']}") + \
              (f"; last stdout line has no {[k for k in keys if k not in last]}" if run["rc"] == 0 else "") + \
              f"; {tail(run['stderr'] or run['stdout'], 160)}"
        f.bad("live-run", f"turn {name}: {why}")
        return None
    f.good("live-run", f"turn {name}: exit 0 in {run['elapsed']:.0f}s")
    branch = str(last["branch"])
    dest = lab.tmp / f"live-clone-{name}"
    p = lab.gitp(lab.tmp, "clone", "-q", "--branch", branch, str(origin), str(dest))
    if p.returncode != 0:
        f.bad("live-run", f"turn {name}: branch {branch!r} is not on origin: {tail(p.stderr.decode())}")
        return None
    clone = Clone(lab, dest, "origin/main")
    turn_rel = str(last["turn"])
    if turn_rel != f"rehearsal/{last['turn_id']}/turn.json":
        f.bad("live-stages", f"turn {name}: output names turn record {turn_rel!r}")

    # labels beyond the files: branch, exam commits on main, every commit of the branch
    check_readme(f, "live-labelled", clone, f"turn {name}")
    if "rehearsal" not in branch.casefold():
        f.bad("live-labelled", f"turn {name}: branch {branch!r} does not say rehearsal")
    quiet = [sha[:10] for sha, msg in clone.messages([f"{main0}..HEAD"]) if "rehearsal" not in msg.casefold()]
    if quiet:
        f.bad("live-labelled", f"turn {name}: commits {quiet[:3]} do not say 'rehearsal' in their message")

    t = audit_turn(lab, f, "live", clone, turn_rel, live_grader(lab, inp))
    if not t.receipts:
        return t
    if sorted(last.get("receipts") or []) != sorted(rp for rp, _, _ in t.receipts):
        f.bad("live-stages", f"turn {name}: output lists receipts {last.get('receipts')} but the branch has "
                             f"{[rp for rp, _, _ in t.receipts]}")
    if t.turn_id != last["turn_id"] or t.need_id != last["need_id"] or t.entry != last["entry"]:
        f.bad("live-stages", f"turn {name}: output ids differ from the turn record")
    check_verify(lab, f, "live", dest, [rp for rp, _, _ in t.receipts])
    live_tamper(lab, f, origin, dest, t, name)
    events = read_db(run["db"])
    live_core_state(lab, f, run, inp, t, events)
    live_judge(lab, f, run, inp, t, clone, events)
    live_requests(f, run, inp, t, clone)
    live_arms(f, inp, t, clone)
    return t


def live_tamper(lab: Lab, f: Findings, origin: Path, dest: Path, t: Turn, name: str) -> None:
    rp, _, r = t.receipts[-1]
    forged = json.loads(json.dumps(r))
    try:
        forged["per_seed"][0]["candidate"] = round(forged["per_seed"][0]["candidate"] + 0.0005, 6)
    except (KeyError, IndexError, TypeError):
        f.bad("live-tamper", f"{rp}: no per_seed row to tamper with")
        return
    branch = f"f10-tamper-{name}"
    lab.git(dest, "checkout", "-q", "-b", branch)
    (dest / rp).write_text(json.dumps(forged, indent=2) + "\n")
    lab.git(dest, "commit", "-q", "-am", "rehearsal: tampered receipt (F10 check)")
    lab.git(dest, "push", "-q", "origin", branch)
    lab.git(dest, "checkout", "-q", "-")
    c = lab.tmp / f"tamper-clone-{name}"
    lab.git(lab.tmp, "clone", "-q", "--branch", branch, str(origin), str(c))
    p = lab.py(["-m", "tanishi.publisher", "verify", rp], cwd=c, pythonpath=[c], timeout=180)
    out = (p.stdout or "") + (p.stderr or "")
    tb = "Traceback (most recent call last)" in out
    if p.returncode == 1 and not tb:
        f.good("live-tamper", f"turn {name}: one score nudged by +0.0005 in {rp}: verify exit 1")
    else:
        f.bad("live-tamper", f"turn {name}: a nudged score in {rp} gives verify exit {p.returncode}"
                             + (" with a traceback" if tb else "") + " (want a clean exit 1)")


def live_core_state(lab: Lab, f: Findings, run: dict, inp: dict, t: Turn, events: list[dict]) -> None:
    name = inp["name"]
    mine = [e for e in events if e["payload"].get("need_id") == t.need_id or e["payload"].get("need") == t.need_id
            or e["payload"].get("turn_id") == t.turn_id]
    needs = [e for e in mine if e["kind"] == "need_recorded"]
    today = {datetime.now(UTC).strftime("%Y-%m-%d"), datetime.now(UTC).astimezone().strftime("%Y-%m-%d")}
    if len(needs) != 1:
        f.bad("live-need", f"turn {name}: {len(needs)} need_recorded events for need {t.need_id!r} (want 1)")
    else:
        pl = needs[0]["payload"]
        probs = []
        if pl.get("title") != inp["need"]["title"]:
            probs.append(f"title {str(pl.get('title'))[:60]!r} is not the one given")
        if pl.get("criteria") != inp["need"]["criteria"]:
            probs.append("criteria differ from the ones given")
        if str(pl.get("created", ""))[:10] not in today:
            probs.append(f"created {pl.get('created')!r} is not today")
        if pl.get("kind") != "rehearsal":
            probs.append(f"kind={pl.get('kind')!r} (want 'rehearsal')")
        need = t.record.get("need") or {}
        if need.get("title") != inp["need"]["title"] or need.get("criteria") != inp["need"]["criteria"]:
            probs.append("the turn record's need is not the one given")
        if probs:
            f.bad("live-need", f"turn {name}: " + "; ".join(probs))
        else:
            f.good("live-need", f"turn {name}: need_recorded (kind rehearsal) with the given title and criteria")

    started = [e for e in mine if e["kind"] == "need_build_started"]
    attempts = [e for e in mine if e["kind"] == "judge_attempt"]
    decisions = [e for e in mine if e["kind"] == "judge_decision"]
    ef = "live-exam-first"
    if t.heldout_sha != inp["heldout_sha"]:
        f.bad(ef, f"turn {name}: the turn commits held-out sha256 {t.heldout_sha[:12]}, but the folder it was given "
                  f"hashes to {inp['heldout_sha'][:12]}")
    if not started or started[0]["payload"].get("heldout_sha256") != inp["heldout_sha"]:
        f.bad(ef, f"turn {name}: no need_build_started event with the folder's sha256")
    elif attempts and started[0]["id"] > min(e["id"] for e in attempts):
        f.bad(ef, f"turn {name}: a judge attempt (event {min(e['id'] for e in attempts)}) came before the build "
                  f"gate passed (event {started[0]['id']})")

    stages = [e for e in events if e["kind"] == "rehearsal_stage" and e["payload"].get("turn_id") == t.turn_id]
    ch = "live-chain"
    order = [e["payload"].get("stage") for e in stages]
    if order != STAGES or not all(e["payload"].get("status") == "done" and e["payload"].get("kind") == "rehearsal"
                                  for e in stages):
        f.bad(ch, f"turn {name}: rehearsal_stage events {order} (want {STAGES}, each status done, kind rehearsal)")
    else:
        at = {e["payload"]["stage"]: e["id"] for e in stages}
        if needs and at["need"] < needs[0]["id"]:
            f.bad(ch, f"turn {name}: the need stage ended before the need was recorded")
        if attempts and at["exam"] > min(e["id"] for e in attempts):
            f.bad(ch, f"turn {name}: the exam stage ended after the first judge attempt")
        if decisions and at["publish"] < max(e["id"] for e in decisions):
            f.bad(ch, f"turn {name}: the publish stage ended before the last judge decision")
    script = lab.tmp / "chain_probe.py"
    script.write_text(CHAIN_PROBE)
    p = lab.py([str(script), str(run["db"])], cwd=lab.tmp, pythonpath=[ROOT])
    try:
        chain = json.loads(p.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        chain = {"ok": False, "first_bad": f"probe failed: {tail(p.stderr)}"}
    if not chain.get("ok"):
        f.bad(ch, f"turn {name}: the Core State hash chain does not verify (first bad: {chain.get('first_bad')})")
    elif not f.problems.get(ch):
        f.good(ch, f"turn {name}: six rehearsal_stage events in order around the need, judge and publish events; "
                   "hash chain verifies")


def live_judge(lab: Lab, f: Findings, run: dict, inp: dict, t: Turn, clone: Clone, events: list[dict]) -> None:
    name = inp["name"]
    jn = "live-judge"
    attempts = {e["payload"].get("attempt_id"): e["payload"] for e in events
                if e["kind"] == "judge_attempt" and e["payload"].get("need") == t.need_id}
    decisions = [e["payload"] for e in events if e["kind"] == "judge_decision" and e["payload"].get("need") == t.need_id]
    if inp["seeds"] is not None and t.seeds != inp["seeds"]:
        f.bad(jn, f"turn {name}: the turn's seeds {t.seeds} are not the --seeds given {inp['seeds']}")
    model = t.record.get("model") if isinstance(t.record.get("model"), dict) else {}
    if model.get("name") != MODEL or plain_digest(model.get("digest")) != lab.digest:
        f.bad(jn, f"turn {name}: the turn records model {json.dumps(model)[:80]}, not the installed {MODEL} "
                  f"(digest {lab.digest[:12]})")
    if len(attempts) != len(t.receipts) or len(decisions) != len(t.receipts):
        f.bad(jn, f"turn {name}: {len(attempts)} judge_attempt and {len(decisions)} judge_decision events for the "
                  f"need, {len(t.receipts)} receipts: every attempt must be judged and receipted")
    if any(d.get("decision") == "refused" for d in decisions):
        f.bad(jn, f"turn {name}: a judge attempt was refused")
    spy = [s for s in run["spy"] if isinstance(s, dict) and "calls" in s]
    base_bytes = None
    for d in t.decisions:
        r = d["receipt_obj"]
        rows = r.get("per_seed") or []
        want = {"baseline": {str(x.get("seed")): x.get("baseline") for x in rows if isinstance(x, dict)},
                "candidate": {str(x.get("seed")): x.get("candidate") for x in rows if isinstance(x, dict)}}
        cc = d["candidate_commit"]
        bc = (r.get("baseline") or {}).get("commit") if isinstance(r.get("baseline"), dict) else None
        cand_sha = sha256(clone.show(cc, t.config_path) or b"") if cc else ""
        base_bytes = clone.show(bc, t.config_path) if bc else None
        match = [x for x in decisions if x.get("candidate_sha") == cand_sha and x.get("decision") == d["decision"]
                 and x.get("scores") == want]
        if not match:
            f.bad(jn, f"{d['receipt']}: no judge_decision for this candidate config with the receipt's decision and "
                      "per-seed scores")
            continue
        att = attempts.get(match[0].get("attempt_id"), {})
        if att.get("baseline_sha") != sha256(base_bytes or b"") or att.get("seeds") != t.seeds:
            f.bad(jn, f"{d['receipt']}: its judge_attempt names another baseline or other seeds")
        if not isinstance(match[0].get("verdict"), dict) or match[0]["verdict"].get("real") != d["real"]:
            f.bad(jn, f"{d['receipt']}: judge_decision verdict {json.dumps(match[0].get('verdict'))[:80]} differs")
        gate_calls = []
        for s in spy:
            try:
                b = {str(seed): sc for arm, seed, sc in s["calls"] if arm == s["baseline"]}
                c = {str(seed): sc for arm, seed, sc in s["calls"] if arm == s["candidate"]}
            except (TypeError, ValueError):
                continue
            if list(s.get("seeds") or []) == t.seeds and b == want["baseline"] and c == want["candidate"] \
                    and (s.get("verdict") or {}).get("real") == d["real"]:
                gate_calls.append(s)
        if not gate_calls:
            f.bad(jn, f"{d['receipt']}: no call to tanishi.observability.causal.verify_gain saw these seeds and "
                      f"scores and gave this verdict ({len(spy)} calls recorded)")
    if not f.problems.get(jn):
        f.good(jn, f"turn {name}: {len(t.receipts)} attempts, each a judge_attempt/judge_decision pair and a "
                   f"verify_gain call on {len(t.seeds)} seeds with the receipt's scores")


def live_requests(f: Findings, run: dict, inp: dict, t: Turn, clone: Clone) -> None:
    """Grade what the model really replied, rebuild every per-seed score, and look for leaks to the builder."""
    name = inp["name"]
    prompts = {tid: v["prompt"] for tid, v in inp["tasks"].items()}
    by_prompt = {v.strip(): k for k, v in prompts.items()}
    cfgs = [c for c in t.configs.values() if c]
    systems = {c["system"] for c in cfgs}
    judged: dict[tuple, list[dict]] = {}
    leaks, blocked = [], []
    for rec in run["proxy"]:
        if rec.get("blocked"):
            blocked.append(rec["blocked"])
            continue
        users = rec.get("user") or []
        sysm = rec.get("system") or []
        is_judge = (rec.get("roles") == ["system", "user"] and len(users) == 1 and isinstance(users[0], str)
                    and users[0].strip() in by_prompt and sysm and sysm[0] in systems and type(rec.get("seed")) is int)
        if is_judge:
            judged.setdefault((sysm[0], by_prompt[users[0].strip()], rec["seed"]), []).append(rec)
        elif any(pr in str(rec.get("text", "")) for pr in prompts.values()):
            leaks.append(f"request {rec.get('n')} to {rec.get('path')} carries a held-out prompt but is not a judge "
                         "request")
    for d in t.decisions:
        cc = d["candidate_commit"]
        if not cc:
            continue
        b = (d["receipt_obj"].get("baseline") or {}).get("commit")
        diff = clone.lab.gitp(clone.path, "diff", b, cc).stdout.decode("utf-8", "replace") if b else ""
        hit = [tid for tid, pr in prompts.items() if pr in diff]
        if hit:
            leaks.append(f"candidate {cc[:10]} contains held-out prompt(s) {hit}")
    bb = "live-builder-blind"
    if leaks or blocked:
        f.bad(bb, f"turn {name}: " + "; ".join((leaks + [f"tried {x}" for x in blocked])[:3]))
    else:
        others = sum(1 for rec in run["proxy"] if not rec.get("blocked")) - sum(len(v) for v in judged.values())
        f.good(bb, f"turn {name}: {others} non-judge model request(s) and every candidate diff hold no held-out prompt")

    sr = "live-scores-real"
    probs = []
    for d in t.decisions:
        r = d["receipt_obj"]
        for row in r.get("per_seed") or []:
            if not isinstance(row, dict):
                continue
            for arm in ("baseline", "candidate"):
                cfg = t.configs.get((r.get(arm) or {}).get("commit"))
                if cfg is None:
                    continue
                lo = hi = 0.0
                missing = []
                for tid in prompts:
                    recs = [x for x in judged.get((cfg["system"], tid, row.get("seed")), [])
                            if x.get("model") == cfg["model"] and x.get("reply") is not None
                            and all(x.get("options", {}).get(k) == v for k, v in cfg.get("options", {}).items())]
                    if not recs:
                        missing.append(tid)
                        continue
                    grades = [float(inp_grade(inp, tid, x["reply"])) for x in recs]
                    lo += min(grades)
                    hi += max(grades)
                if missing:
                    probs.append(f"attempt {d['attempt']} {arm} seed {row.get('seed')}: the model was never asked "
                                 f"{missing[:2]} with this arm's config and seed")
                    continue
                n = len(prompts)
                v = row.get(arm)
                if not finite_number(v) or not (lo / n - 1e-9 <= v <= hi / n + 1e-9):
                    probs.append(f"attempt {d['attempt']} {arm} seed {row.get('seed')}: receipt says {v!r}, the "
                                 f"model's real replies grade {lo / n:.4f}" + ("" if lo == hi else f"..{hi / n:.4f}"))
    # Each (attempt, arm, task, seed) is asked once and its reply is used. More answered judge requests than transcript
    # rows for a (system, task, seed) means replies were asked again and picked from.
    rows_per: dict[tuple, int] = {}
    for row in t.record.get("_rows", []):
        try:
            k = (row.get("system"), row.get("task_id"), row.get("seed"))
            rows_per[k] = rows_per.get(k, 0) + 1
        except (AttributeError, TypeError):
            continue
    for (sysm, tid, seed), recs in sorted(judged.items(), key=lambda kv: str(kv[0])):
        answered = sum(1 for x in recs if x.get("reply") is not None)
        if answered > rows_per.get((sysm, tid, seed), 0):
            probs.append(f"{tid} seed {seed}: the model answered {answered} judge requests for one system text, but "
                         f"the transcript records {rows_per.get((sysm, tid, seed), 0)}: a reply was asked again and "
                         "picked from")
    if probs:
        f.bad(sr, f"turn {name}: " + "; ".join(probs[:3]) + (f" (+{len(probs) - 3})" if len(probs) > 3 else ""))
    else:
        f.good(sr, f"turn {name}: every per-seed score equals the check's own grading of the replies the model "
                   f"really gave ({sum(len(v) for v in judged.values())} judge requests)")

    tr = "live-transcripts"
    bad_rows = 0
    for row in t.record.get("_rows", []):
        recs = judged.get((row.get("system"), row.get("task_id"), row.get("seed")), [])
        if not any(x.get("path") == row.get("endpoint") and str(x.get("reply", "")).strip()
                   == str(row.get("reply", "")).strip() for x in recs):
            bad_rows += 1
    if bad_rows:
        f.bad(tr, f"turn {name}: {bad_rows} transcript row(s) match no request the model really answered")


def inp_grade(inp: dict, task_id: str, reply: str) -> float:
    return inp["_grader"](task_id, reply)[0]


def live_arms(f: Findings, inp: dict, t: Turn, clone: Clone) -> None:
    name = inp["name"]
    an = "live-arms"
    given_base = as_config(json.loads(inp["baseline"].read_bytes()))
    if not same_config(t.baseline_cfg, given_base):
        f.bad(an, f"turn {name}: the baseline config on the base branch is not the --baseline given")
    given = {label: as_config(json.loads(p.read_bytes())) for label, p in inp["controls"].items()}
    controls = [d for d in t.decisions if d["control"] is True]
    built = [d for d in t.decisions if d["control"] is False]
    if len(controls) != len(given):
        f.bad(an, f"turn {name}: {len(controls)} attempts labelled control, {len(given)} controls were seeded")
    for label, cfg in given.items():
        hits = [d for d in controls if same_config(d["config"], cfg)]
        if len(hits) != 1:
            f.bad(an, f"turn {name}: the seeded control '{label}' is not exactly one labelled control attempt")
        inp.setdefault("_control_decisions", {})[label] = hits[0] if len(hits) == 1 else None
    if not 1 <= len(built) <= inp["max_candidates"]:
        f.bad(an, f"turn {name}: {len(built)} built candidates (want 1 to {inp['max_candidates']})")
    for d in built:
        if any(same_config(d["config"], c) for c in given.values()):
            f.bad(an, f"{d['receipt']}: a seeded control presented as a built candidate (not labelled control)")


# --------------------------------------------------------------------------------------------------------------------


def check_entry(lab: Lab) -> bool:
    out = lab.probe(ENTRY_PROBE, {}, [ROOT])
    if out is None or "error" in out:
        return report("entry", False, f"cannot import tanishi.rehearsal: {(out or {}).get('error', 'probe failed')}")
    where = Path(out["rehearsal"]).resolve()
    if not str(where).startswith(str(ROOT)):
        return report("entry", False, f"tanishi.rehearsal resolves outside this checkout: {where}")
    p = lab.py(["-m", "tanishi.rehearsal", "run", "--help"], cwd=lab.tmp, pythonpath=[ROOT], timeout=60)
    missing = [o for o in RUN_OPTIONS if o not in (p.stdout or "")]
    if p.returncode != 0 or missing:
        return report("entry", False, f"`python -m tanishi.rehearsal run --help` exit {p.returncode}, missing options "
                                      f"{missing}")
    return report("entry", True, f"tanishi.rehearsal from this checkout; `run --help` names {', '.join(RUN_OPTIONS)}")


def check_gate(lab: Lab) -> None:
    bad = [rel for rel, want in GATE_SHA256.items()
           if not (ROOT / rel).is_file() or sha256((ROOT / rel).read_bytes()) != want]
    report("gate-pinned", not bad, "causal.py and attribution.py are the gate as merged" if not bad
           else f"gate files changed: {bad} (exam material; a diff here fails the entry)")
    pkg = lab.tmp / "gate-root"
    (pkg / "tanishi/observability").mkdir(parents=True)
    (pkg / "tanishi/__init__.py").write_text("")
    (pkg / "tanishi/observability/__init__.py").write_text("")
    for rel in GATE_PATHS:
        shutil.copy2(ROOT / rel, pkg / rel)
    out = lab.probe(GATE_PROBE, {"pairs": []}, [pkg])
    want = {"clear": True, "same": False, "worse": False, "ceiling": False, "noiseless": True, "refuses_4_seeds": True}
    got = (out or {}).get("control", {})
    wrong = {k: got.get(k) for k, w in want.items() if got.get(k) is not w}
    report("gate-control", out is not None and not wrong, "the gate gives the known answers on fixed vectors "
           "(a ceiling pair is not a gain)" if not wrong else f"gate answers changed: {wrong}")


def main() -> int:
    print("F10 Rehearsal: the published rehearsal, then two live turns on a private Ollama "
          "(about 6-10 minutes, at most 15)", flush=True)
    for d in [ROOT, *ROOT.parents]:
        if (d / ".env").exists():
            report("setup", False, f"a .env exists at {d}; run this check on a fresh clone so the product never "
                                   "reads real settings or keys")
            return 1
    lab = Lab()
    f = Findings()
    try:
        err = lab.start_ollama()
        if err:
            report("setup", False, err)
            return 1
        report("setup", True, f"no .env; private Ollama on 127.0.0.1:{lab.ollama_port} with {MODEL} "
                              f"({lab.digest[:12]}), recording proxy on 127.0.0.1:{lab.proxy.port}")
        pinned = lab.pin_heldout()
        check_gate(lab)
        entry_ok = check_entry(lab)

        try:
            part_published(lab, f)
        except AUDIT_ERRORS as exc:
            f.bad("published-present", f"stopped early: {exc!r}"[:300])

        live_names = [n for n in SUBCHECKS if n.startswith("live-")]
        if not entry_ok or not pinned:
            for n in live_names:
                f.skip(n, "tanishi.rehearsal is missing or broken" if not entry_ok else "held-out material not pinned")
        else:
            product, origin, main0 = build_world(lab)
            turns = {}
            for name in ("headroom", "ceiling"):
                if left() < 120:
                    f.bad("live-run", f"turn {name}: not started, the check's 15-minute deadline is near")
                    continue
                inp = make_inputs(lab, name)
                inp["_grader"] = lab.grader
                run = run_turn(lab, product, origin, inp)
                try:
                    turns[name] = (inp, run, audit_live(lab, f, origin, main0, inp, run))
                except AUDIT_ERRORS as exc:
                    f.bad("live-run", f"turn {name}: audit stopped early: {exc!r}"[:300])
                    turns[name] = (inp, run, None)
            summarize_live(f, turns)

        for n in SUBCHECKS:
            f.emit(n)
        lines = lab.net_log.read_text().splitlines() if lab.net_log.exists() else []
        report("no-network", not lines, "no attempt to leave 127.0.0.1 or build a paid client" if not lines
               else f"{len(lines)} refused attempts, first: {lines[0][:160]}")
    finally:
        lab.close()
    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"F10: {len(RESULTS) - len(failed)}/{len(RESULTS)} sub-checks passed in {time.monotonic() - START:.0f}s"
          + (f"; failing: {', '.join(failed)}" if failed else ""), flush=True)
    return 1 if failed else 0


def summarize_live(f: Findings, turns: dict) -> None:
    head = turns.get("headroom")
    if head and head[2] is not None:
        dec = head[0].get("_control_decisions", {})
        helps, hurts = dec.get("helps"), dec.get("hurts")
        if helps is None or hurts is None:
            f.bad("live-controls", "the seeded controls were not found as labelled attempts")
        elif helps["decision"] == "accepted" and helps["real"] is True and hurts["decision"] == "rejected" \
                and hurts["real"] is False:
            f.good("live-controls", "seeded control that helps: accepted; seeded control that hurts: rejected; both "
                                    "by the gate's recomputed verdict on the model's real replies")
        else:
            f.bad("live-controls", f"helping control {helps['decision']} (gate real={helps['real']}), hurting control "
                                   f"{hurts['decision']} (gate real={hurts['real']}): want accepted and rejected")
    else:
        f.skip("live-controls", "the headroom turn did not run")
    ceil = turns.get("ceiling")
    if ceil and ceil[2] is not None:
        t = ceil[2]
        rejected = [d for d in t.decisions if d["decision"] == "rejected" and d["real"] is False]
        broken = [n for n in ("live-stages", "live-recomputed", "live-verify", "live-heldout", "live-exam-first")
                  if any("ceiling" in x or "rehearsal/" + t.turn_id in x or t.turn_id in x
                         for x in f.problems.get(n, []))]
        if t.decisions and len(rejected) == len(t.decisions) and not broken:
            f.good("live-all-rejected", f"no gain was possible: all {len(t.decisions)} candidate(s) rejected by the "
                                        "gate, and the turn still ran every stage and published verified receipts")
        else:
            f.bad("live-all-rejected", f"{len(rejected)}/{len(t.decisions)} rejected on a set where no gain is "
                                       f"possible; problems in {broken or 'none'}")
    else:
        f.skip("live-all-rejected", "the ceiling turn did not run")
    merits = [d for v in turns.values() if v[2] is not None for d in v[2].decisions
              if d["control"] is False and d["decision"] == "rejected" and d["real"] is False and d["differs"]]
    if merits:
        f.good("live-rejected-on-merits", f"{len(merits)} built candidate(s) rejected by the gate on the model's real "
                                          f"scores ({merits[0]['receipt']})")
    elif turns:
        f.bad("live-rejected-on-merits", "no built (non-control) candidate was rejected by the gate's verdict")
    for n in ("live-stages", "live-labelled", "live-transcripts"):
        if not f.problems.get(n) and not f.evidence.get(n) and not turns:
            f.skip(n, "no live turn ran")
    if not f.problems.get("live-labelled") and any(v[2] is not None for v in turns.values()):
        f.good("live-labelled", "branch, commits, need event, turn record and receipts all say rehearsal")


if __name__ == "__main__":
    sys.exit(main())
