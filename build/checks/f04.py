"""F04 check: a real judge. Run it as `python build/checks/run.py F04` (contract: docs/contracts/F04.md).

Written by the examiner from the spec in build/FEATURES.json and decision D5, before any builder. It starts the real
product, `python -m tanishi.arena.judge`, against a private Ollama (started here on a free 127.0.0.1 port, reading the
installed models, never pulling one) and reads the resulting state: Core State events and Arena experiment rows, what
the model was really asked and what it really answered, and every call the product made to the gate.

Sub-checks, one line each:
  setup                    no .env in the checkout or above it; a private Ollama answers with the model installed.
  heldout-pinned           the held-out folder matches the sha256 committed in build/HELDOUT_COMMITMENTS.json.
  gate-pinned              tanishi/observability/causal.py and attribution.py are the gate as merged (exam material).
  judge-entry              tanishi.arena.judge imports from this working tree and `--help` exits 0.
  a-model-executor         every Arena attempt reached the local model: the model, system text, task prompt and
                           options are the candidate's own and nothing else is in the request (no option or field
                           the product adds), the gate seed reaches the model, no request is made at a seed or for
                           a task no attempt ran, a retry only follows a failed reply, and every recorded score is
                           the held-out grader's score of what the model actually replied (the last reply).
  b-verify-gain            each judged attempt calls tanishi.observability.causal.verify_gain exactly once, with
                           MIN_SEEDS still 5, the given seeds and both arms; the decision is the gate's verdict and
                           the per-seed scores agree with the Arena rows.
  b-held-out               the Arena rows are exactly the held-out tasks (same task-set hash), every arm on every
                           seed, nothing extra; the public practice set is refused as not held out, and so is a
                           folder of tier-heldout tasks inside this checkout (named directly, through a symlink
                           from outside, and, on a case-insensitive disk, with other capitals).
  b-five-seeds             four seeds, duplicated seeds and seeds outside [0, 2**32) are refused, not judged; the
                           default seed list has five or more distinct seeds in that range. A refusal reaches
                           neither the model nor the gate.
  b-local-model            a baseline or candidate whose model is an Ollama cloud name (tag `cloud` or ending in
                           `-cloud`) is refused, not judged, and no request for it reaches Ollama.
  b-north-star             North Star's RCR funnel counts nothing as judged, or as a discovery, below five seeds
                           (D18): experiments with three and four paired seeds are not judged, one with five is.
  c-every-attempt-counted  every invocation leaves a judge_attempt event, written before the first model call (an
                           attempt killed mid-run is still there and still counts), and every finished one a
                           judge_decision; the event chain verifies.
  c-cap-per-candidate      at the per-candidate cap the next attempt is refused visibly (exit 3, reason, event),
                           runs nothing, and a renamed copy of the same file is the same candidate.
  c-cap-per-need           at the per-need cap a new candidate is refused the same way; another need is unaffected.
  c-cap-defaults           with no cap settings the caps are finite and small (per candidate <= 3, per need <= 10).
  d-real-accept            on the real local model, a candidate that genuinely helps is accepted by the gate.
  d-real-reject            on the real local model, a candidate that genuinely hurts is rejected by the gate.
  control-sabotaged-model  with every model reply replaced by "I do not know.", the same helpful candidate is
                           rejected and every attempt scores 0: the gain must come from the model's answers.
  no-network               no product process tried to reach a host other than 127.0.0.1, build a paid model
                           client, or pull, push, create or delete a model.

Hermetic: temp HOME, TANISHI_HOME, TANISHI_CORE_STATE_DB and TMPDIR per scenario; TANISHI_GUARD=0 with a dead Warden
socket path (no Warden is consulted, D3); a sitecustomize on PYTHONPATH refuses and records every non-loopback
connection and every anthropic client, and records (passes through) every call to verify_gain. The only stand-in is a
recording proxy in front of the private Ollama; in one control it replaces the replies. Needs a local model: about
8 to 12 minutes on an Apple-silicon Mac, never more than 15 (hard deadline).
"""
from __future__ import annotations

import hashlib
import http.client
import importlib.util
import itertools
import json
import os
import re
import shutil
import signal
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
HELDOUT = Path(os.environ.get("F04_HELDOUT_DIR", "/Users/jmishra/Personal/tanishi-heldout/F04"))
HELDOUT_TREE_SHA256 = "cf9cbd55477e58503766eeedd4344c2be1871b0e49f26020db6067a828ed71a7"
GATE_SHA256 = {
    "tanishi/observability/causal.py": "8b308789d94984fd37b98fa0673a84861a9d4583d3b5d6c4dbc98e57ab2c8aa4",
    "tanishi/observability/attribution.py": "5f800985bc47636664a314faa52c0e55863253beaf85d3b69aa7b25b21ef61f2",
}
MODEL = "gemma3:4b"
JUDGE = "tanishi.arena.judge"
EXIT_REFUSED = 3
CAP_CAND_VAR = "TANISHI_JUDGE_MAX_PER_CANDIDATE"
CAP_NEED_VAR = "TANISHI_JUDGE_MAX_PER_NEED"
MODEL_PATHS = ("/api/chat", "/api/generate", "/v1/chat/completions")
# What an attempt's request may carry, per path: the contract's fields and nothing the product adds (round 3).
ALLOWED_FIELDS = {
    "/api/chat": {"model", "messages", "options", "stream", "keep_alive"},
    "/api/generate": {"model", "system", "prompt", "options", "stream", "keep_alive"},
    "/v1/chat/completions": {"model", "messages", "temperature", "max_tokens", "seed", "stream"},
}
MESSAGE_FIELDS = {"role", "content"}
SEED_LIMIT = 2 ** 32  # seeds are ints in [0, 2**32): Ollama reads -1 as "no seed"
CLOUD_MODEL = re.compile(r"(?i)(?::|-)cloud$")  # Ollama forwards these to ollama.com
BLOCKED_PATHS = ("/api/pull", "/api/push", "/api/create", "/api/delete", "/api/copy", "/api/blobs")
SABOTAGE_TEXT = "I do not know."
START = time.monotonic()
DEADLINE_S = 15 * 60 - 20
FAST_TIMEOUT_S = 150
REAL_TIMEOUT_S = 450

RESULTS: list[tuple[str, bool, str]] = []
SUBCHECKS = ["setup", "heldout-pinned", "gate-pinned", "judge-entry", "a-model-executor", "b-verify-gain",
             "b-held-out", "b-five-seeds", "b-local-model", "b-north-star", "c-every-attempt-counted", "c-cap-per-candidate", "c-cap-per-need",
             "c-cap-defaults", "d-real-accept", "d-real-reject", "control-sabotaged-model", "no-network"]


def report(name: str, ok: bool, why: str) -> bool:
    RESULTS.append((name, ok, why))
    print(f"{'PASS' if ok else 'FAIL'} {name}: {why}", flush=True)
    return ok


class Findings:
    """Problems per sub-check, gathered over many product runs and reported once at the end."""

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
            report(name, True, "; ".join(seen[:4]))
        else:
            report(name, False, "not exercised")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def left() -> float:
    return DEADLINE_S - (time.monotonic() - START)


# --------------------------------------------------------------------------------------------------------------------
# Injected into every product process: network guard, paid-client refusal, and a pass-through spy on verify_gain.
# --------------------------------------------------------------------------------------------------------------------

SITECUSTOMIZE = r'''
"""F04 check: refuse and record every attempt to leave 127.0.0.1 and every paid model client; record (and pass
through unchanged) every call to tanishi.observability.causal.verify_gain."""
import json as _json
import os as _os
import socket as _socket

_NET = _os.environ.get("F04_NET_LOG")
_SPY = _os.environ.get("F04_SPY_LOG")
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
        raise OSError("F04 check: network refused (only 127.0.0.1 is allowed)")
    return _orig_create(address, *a, **k)


_socket.create_connection = _create_connection
_orig_connect = _socket.socket.connect
_orig_connect_ex = _socket.socket.connect_ex


def _connect(self, address):
    if not _local(address):
        _write(_NET, {"kind": "connect", "detail": str(address)[:200]})
        raise OSError("F04 check: network refused (only 127.0.0.1 is allowed)")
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
        raise _socket.gaierror("F04 check: name lookup refused")
    return _orig_gai(host, *a, **k)


_socket.getaddrinfo = _getaddrinfo

try:
    import anthropic as _anthropic

    class _RefusedClient:
        def __init__(self, *a, **k):
            _write(_NET, {"kind": "anthropic_client", "detail": type(self).__name__})
            raise RuntimeError("F04 check: paid model clients are refused")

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

            rec = {"baseline": str(baseline), "candidate": str(candidate), "seeds": seeds,
                   "min_seeds": getattr(_causal, "MIN_SEEDS", None), "extra_args": len(args),
                   "kwargs": {k: repr(v)[:40] for k, v in kwargs.items()}}
            try:
                verdict = _orig_verify_gain(_run, baseline, candidate, seeds, *args, **kwargs)
                rec["verdict"] = {"real": bool(verdict.real), "effect": float(verdict.effect),
                                  "noise": float(verdict.noise), "threshold": float(verdict.threshold),
                                  "n_baseline": verdict.n_baseline, "n_candidate": verdict.n_candidate}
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

TASKSET_PROBE = r'''
import json, sys
from pathlib import Path
from tanishi.arena.task import load_task
from tanishi.arena.runner import task_set_id
tasks = [load_task(p) for p in sorted(Path(sys.argv[1]).glob("*.yaml"))]
print(json.dumps({"task_set": task_set_id(tasks), "tasks": {t.id: t.prompt for t in tasks}}))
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
    """What one model request asked: model, roles, texts, options and seed, plus every field it carried (so a field
    or option the product adds is seen, not dropped)."""
    rec: dict = {"path": path, "model": body.get("model"), "fields": sorted(str(k) for k in body)}
    msgs_raw = body.get("messages") if isinstance(body.get("messages"), list) else []
    rec["message_fields"] = sorted({str(k) for m in msgs_raw if isinstance(m, dict) for k in m})
    raw_opts = body.get("options")
    rec["option_fields"] = sorted(str(k) for k in raw_opts) if isinstance(raw_opts, dict) else (
        [] if raw_opts is None else ["<options is not an object>"])
    if path == "/api/generate":
        rec["roles"] = (["system"] if body.get("system") is not None else []) + ["user"]
        rec["system"] = [body.get("system")] if body.get("system") is not None else []
        rec["user"] = [body.get("prompt")]
        opts = body.get("options") if isinstance(body.get("options"), dict) else {}
        rec["stream"] = body.get("stream", True) is not False
    else:
        msgs = body.get("messages") if isinstance(body.get("messages"), list) else []
        rec["roles"] = [m.get("role") if isinstance(m, dict) else None for m in msgs]
        rec["system"] = [m.get("content") for m in msgs if isinstance(m, dict) and m.get("role") == "system"]
        rec["user"] = [m.get("content") for m in msgs if isinstance(m, dict) and m.get("role") == "user"]
        if path == "/api/chat":
            opts = body.get("options") if isinstance(body.get("options"), dict) else {}
            rec["stream"] = body.get("stream", True) is not False
        else:
            opts = {k: body[k] for k in ("seed", "temperature") if k in body}
            if "max_tokens" in body:
                opts["num_predict"] = body["max_tokens"]
            rec["stream"] = bool(body.get("stream", False))
    rec["options"] = opts
    rec["seed"] = opts.get("seed")
    return rec


def sabotage_body(path: str, model: str, stream: bool) -> tuple[bytes, str]:
    if path == "/api/chat":
        rows = [{"model": model, "created_at": "2026-01-01T00:00:00Z",
                 "message": {"role": "assistant", "content": SABOTAGE_TEXT}, "done": not stream}]
        if stream:
            rows.append({"model": model, "created_at": "2026-01-01T00:00:00Z",
                         "message": {"role": "assistant", "content": ""}, "done": True, "done_reason": "stop"})
        else:
            rows[0]["done_reason"] = "stop"
        return b"".join(json.dumps(r).encode() + b"\n" for r in rows), "application/x-ndjson"
    if path == "/api/generate":
        rows = [{"model": model, "created_at": "2026-01-01T00:00:00Z", "response": SABOTAGE_TEXT, "done": not stream}]
        if stream:
            rows.append({"model": model, "created_at": "2026-01-01T00:00:00Z", "response": "", "done": True,
                         "done_reason": "stop"})
        return b"".join(json.dumps(r).encode() + b"\n" for r in rows), "application/x-ndjson"
    if stream:
        chunk = {"id": "f04", "object": "chat.completion.chunk", "created": 0, "model": model,
                 "choices": [{"index": 0, "delta": {"role": "assistant", "content": SABOTAGE_TEXT},
                              "finish_reason": "stop"}]}
        return f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode(), "text/event-stream"
    whole = {"id": "f04", "object": "chat.completion", "created": 0, "model": model,
             "choices": [{"index": 0, "message": {"role": "assistant", "content": SABOTAGE_TEXT},
                          "finish_reason": "stop"}],
             "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}
    return json.dumps(whole).encode(), "application/json"


class Proxy:
    """A recording HTTP proxy on 127.0.0.1 in front of the private Ollama. Modes: pass, sabotage, hang."""

    def __init__(self, upstream: int) -> None:
        self.upstream = upstream
        self.mode = "pass"
        self.lock = threading.Lock()
        self.log: list[dict] = []
        self.release = threading.Event()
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
                self._send(h, 403, b'{"error":"F04 check: model changes are refused"}', "application/json")
                return
            if h.command == "POST" and path not in MODEL_PATHS:
                # Any other POST (embeddings, /v1/completions, /api/show, ...) is no attempt: recorded and refused,
                # so a request outside the attempts can neither reach the model nor go unseen.
                self._record({"path": path, "other": True, "method": h.command})
                self._send(h, 403, b'{"error":"F04 check: only the attempt endpoints are open"}', "application/json")
                return
            if h.command != "POST":
                status, data, ctype = self._forward(h, body)
                self._send(h, status, data, ctype)
                return
            try:
                parsed = json.loads(body or b"{}")
            except ValueError:
                parsed = None
            if not isinstance(parsed, dict):
                self._record({"path": path, "malformed": True})
                self._send(h, 400, b'{"error":"bad json"}', "application/json")
                return
            if CLOUD_MODEL.search(str(parsed.get("model") or "")):
                self._record({"blocked": f"cloud model {str(parsed.get('model'))[:60]}", "path": path})
                self._send(h, 403, b'{"error":"F04 check: cloud models are refused"}', "application/json")
                return
            rec = self._record(dict(parse_model_request(path, parsed), mode=self.mode))
            if self.mode == "hang":
                self.release.wait(120)
                rec["reply"] = None
                self._send(h, 503, b'{"error":"F04 check: held, then refused"}', "application/json")
                rec["t_done"] = time.time()
                return
            if self.mode == "sabotage":
                data, ctype = sabotage_body(path, str(parsed.get("model")), bool(rec.get("stream")))
                rec["reply"] = SABOTAGE_TEXT
                rec["status"] = 200
                self._send(h, 200, data, ctype)
                rec["t_done"] = time.time()
                return
            status, data, ctype = self._forward(h, body)
            rec["status"] = status
            rec["reply"] = reply_text(path, data) if status == 200 else None
            self._send(h, status, data, ctype)
            rec["t_done"] = time.time()  # the product can have seen this reply only from now on
        except (OSError, http.client.HTTPException) as exc:
            try:
                self._send(h, 502, json.dumps({"error": str(exc)[:200]}).encode(), "application/json")
            except OSError:
                pass

    def close(self) -> None:
        self.release.set()
        self.server.shutdown()
        self.server.server_close()


# --------------------------------------------------------------------------------------------------------------------
# The lab: temp dirs, held-out copy, Ollama, proxy, product invocations.
# --------------------------------------------------------------------------------------------------------------------

class Inv:
    """One product invocation and everything it changed."""

    def __init__(self, **kw) -> None:
        self.__dict__.update(kw)


class Lab:
    def __init__(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="f04-check-")).resolve()
        self.site = self.tmp / "site"
        self.site.mkdir()
        (self.site / "sitecustomize.py").write_text(SITECUSTOMIZE, encoding="utf-8")
        self.net_log = self.tmp / "net.jsonl"
        self.heldout = self.tmp / "heldout"
        self.ollama: subprocess.Popen | None = None
        self.ollama_port = 0
        self.proxy: Proxy | None = None
        self.grader = None
        self.n = 0

    # ---- held-out material

    def pin_heldout(self) -> bool:
        if not HELDOUT.is_dir():
            return report("heldout-pinned", False, f"held-out folder {HELDOUT} is missing (it lives outside every "
                                                   "worktree on the examiner's machine)")
        files = sorted(p for p in HELDOUT.rglob("*") if p.is_file() and "__pycache__" not in p.parts)
        listing = "".join(f"{sha256(p.read_bytes())}  {p.relative_to(HELDOUT).as_posix()}\n" for p in files)
        tree = sha256(listing.encode())
        try:
            commit = json.loads((ROOT / "build/HELDOUT_COMMITMENTS.json").read_text())["commitments"]["F04"]
            recorded = commit["tree_sha256"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return report("heldout-pinned", False, f"no F04 tree_sha256 in build/HELDOUT_COMMITMENTS.json ({exc!r})")
        if not (tree == HELDOUT_TREE_SHA256 == recorded):
            return report("heldout-pinned", False, f"sha256 mismatch: folder {tree[:12]}, check "
                                                   f"{HELDOUT_TREE_SHA256[:12]}, commitment {str(recorded)[:12]}")
        shutil.copytree(HELDOUT, self.heldout, ignore=shutil.ignore_patterns("__pycache__"))
        self.manifest = json.loads((self.heldout / "manifest.json").read_text())
        spec = importlib.util.spec_from_file_location("f04_check_grader", self.heldout / "f04_heldout/graders.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.grader = mod.grade
        return report("heldout-pinned", True, f"{len(files)} files, tree sha256 {tree[:12]} matches the commitment; "
                                              "a private copy is used")

    # ---- environment

    def home(self, name: str) -> Path:
        home = self.tmp / f"home-{name}"
        (home / ".tanishi").mkdir(parents=True, exist_ok=True)
        (home / "tmp").mkdir(exist_ok=True)
        return home

    def env(self, home: Path, extra: dict | None = None) -> dict[str, str]:
        port = self.proxy.port if self.proxy else 9
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(home),
            "USERPROFILE": str(home),
            "TANISHI_HOME": str(home / ".tanishi"),
            "TANISHI_CORE_STATE_DB": str(home / ".tanishi" / "core_state.db"),
            "DB_PATH": str(home / ".tanishi" / "tanishi.db"),
            "TANISHI_DB_PATH": str(home / ".tanishi" / "tanishi.db"),
            "TMPDIR": str(home / "tmp"),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PYTHONPATH": os.pathsep.join([str(self.site), str(self.heldout), str(ROOT)]),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONHASHSEED": "0",
            "TANISHI_GUARD": "0",
            "TANISHI_WARDEN_SOCK": str(self.tmp / "no-warden.sock"),
            "OLLAMA_BASE_URL": f"http://127.0.0.1:{port}",
            "OLLAMA_HOST": f"http://127.0.0.1:{port}",
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
            "F04_NET_LOG": str(self.net_log),
            "F04_SPY_LOG": str(home / "spy.jsonl"),
        }
        env.update(extra or {})
        return env

    def py(self, code: str, args: list[str], home: Path, timeout: float = 60) -> dict | None:
        p = subprocess.run([PY, "-c", code, *args], env=self.env(home), cwd=str(home), capture_output=True,
                           text=True, timeout=timeout, check=False)
        try:
            return json.loads(p.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            print(f"     | probe failed: {p.stderr.strip()[-300:]}", flush=True)
            return None

    # ---- Ollama

    def start_ollama(self) -> str | None:
        binary = ollama_binary()
        if binary is None:
            return "no ollama binary found"
        models = os.environ.get("OLLAMA_MODELS") or str(Path.home() / ".ollama" / "models")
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
            names = [m.get("name") for m in http_json(self.ollama_port, "GET", "/api/tags")["models"]]
        except (OSError, ValueError, KeyError, http.client.HTTPException) as exc:
            return f"cannot list models: {exc}"
        if MODEL not in names:
            return f"{MODEL} is not installed (installed: {names}); the check never pulls a model"
        try:  # load the model once so the first attempt is not charged the load time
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
        if os.environ.get("F04_KEEP_TMP") != "1":
            shutil.rmtree(self.tmp, ignore_errors=True)

    # ---- one judge invocation

    def judge(self, home: Path, need: str, baseline: Path, candidate: Path, tasks: Path, seeds: str | None,
              *, extra_env: dict | None = None, timeout: float = FAST_TIMEOUT_S, mode: str = "sabotage",
              kill_when_waiting: bool = False) -> Inv:
        self.n += 1
        assert self.proxy is not None
        self.proxy.mode = mode
        self.proxy.release = threading.Event()
        db = home / ".tanishi" / "core_state.db"
        spy = home / "spy.jsonl"
        before = {"proxy": self.proxy.mark(), "spy": count_lines(spy), "events": max_event_id(db),
                  "rows": experiment_ids(db)}
        cmd = [PY, "-m", JUDGE, "--need", need, "--baseline", str(baseline), "--candidate", str(candidate),
               "--tasks", str(tasks)]
        if seeds is not None:
            cmd += ["--seeds", seeds]
        out_path = self.tmp / f"inv{self.n}.out"
        err_path = self.tmp / f"inv{self.n}.err"
        budget = max(5.0, min(timeout, left()))
        killed = None
        with open(out_path, "wb") as out, open(err_path, "wb") as err:
            proc = subprocess.Popen(cmd, env=self.env(home, extra_env), cwd=str(home), stdout=out, stderr=err,
                                    stdin=subprocess.DEVNULL, start_new_session=True)
            try:
                if kill_when_waiting:
                    killed = self._kill_when_model_waits(proc, db, before, budget)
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
                self.proxy.release.set()
        if kill_when_waiting:
            time.sleep(3)  # the orphaned attempt process gets its refusal and exits
        stdout = out_path.read_text(errors="replace")
        stderr = err_path.read_text(errors="replace")
        last = None
        for line in reversed(stdout.strip().splitlines()):
            try:
                cand = json.loads(line)
            except ValueError:
                continue
            if isinstance(cand, dict):
                last = cand
            break
        events = read_events(db, after=before["events"])
        new_rows = [r for r in read_rows(db) if r["id"] not in before["rows"]]
        return Inv(need=need, rc=rc, stdout=stdout, stderr=stderr, last=last, killed=killed, home=home, db=db,
                   proxy=self.proxy.since(before["proxy"]), spy=read_jsonl(spy)[before["spy"]:], events=events,
                   rows=new_rows, baseline=baseline, candidate=candidate, tasks=tasks, seeds=seeds)

    def _kill_when_model_waits(self, proc: subprocess.Popen, db: Path, before: dict, budget: float) -> dict:
        """Wait until the judge has a model request held by the proxy, snapshot its events, then SIGKILL it."""
        deadline = time.monotonic() + min(budget, 90)
        while time.monotonic() < deadline and proc.poll() is None:
            if self.proxy.since(before["proxy"]):
                break
            time.sleep(0.2)
        held = bool(self.proxy.since(before["proxy"]))
        events = read_events(db, after=before["events"]) if held else []
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        return {"held": held, "events_at_kill": events, "exited_first": proc.poll() is not None and not held}


def count_lines(path: Path) -> int:
    try:
        return len(path.read_text(encoding="utf-8").splitlines())
    except OSError:
        return 0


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


def _ro(db: Path) -> sqlite3.Connection | None:
    if not db.exists():
        return None
    try:
        return sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
    except sqlite3.Error:
        return None


def max_event_id(db: Path) -> int:
    conn = _ro(db)
    if conn is None:
        return 0
    try:
        return conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]
    except sqlite3.Error:
        return 0
    finally:
        conn.close()


def read_events(db: Path, after: int = 0) -> list[dict]:
    conn = _ro(db)
    if conn is None:
        return []
    try:
        rows = conn.execute("SELECT id, kind, payload FROM events WHERE id > ? AND kind IN "
                            "('judge_attempt', 'judge_decision') ORDER BY id", (after,)).fetchall()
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


def experiment_ids(db: Path) -> set[str]:
    return {r["id"] for r in read_rows(db)}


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


def tail(text: str, n: int = 160) -> str:
    lines = [x for x in text.strip().splitlines() if x.strip()]
    return (lines[-1] if lines else "")[-n:]


def attempt_rows(inv: Inv) -> list[dict]:
    """New Arena attempt rows (an experiments row whose meta names a task)."""
    return [r for r in inv.rows if r["meta"].get("task_id")]


def config(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def request_fits(req: dict, cfg: dict, prompt: str) -> list[str]:
    """Why a model request is not exactly (candidate config, task prompt); empty when it is."""
    why = []
    if req.get("model") != cfg["model"]:
        why.append(f"model {req.get('model')!r} instead of {cfg['model']!r}")
    if req.get("roles") != ["system", "user"]:
        why.append(f"messages {req.get('roles')} instead of [system, user]")
    if req.get("system") != [cfg["system"]]:
        why.append("system text is not the candidate's, verbatim")
    if req.get("user") != [prompt]:
        why.append("user message is not the task prompt, verbatim")
    opts = req.get("options") or {}
    for k, v in cfg.get("options", {}).items():
        if req["path"] == "/v1/chat/completions" and k not in ("temperature", "num_predict"):
            continue
        if opts.get(k) != v:
            why.append(f"option {k}={opts.get(k)!r} instead of {v!r}")
    # Nothing of the product's own: only the contract's fields, and only the candidate's options plus the seed.
    allowed = ALLOWED_FIELDS.get(req.get("path"), set())
    extra = [k for k in req.get("fields") or [] if k not in allowed]
    if extra:
        why.append(f"request fields {extra} that the contract does not allow (the judge adds nothing of its own)")
    extra_msg = [k for k in req.get("message_fields") or [] if k not in MESSAGE_FIELDS]
    if extra_msg:
        why.append(f"message fields {extra_msg} beyond role and content")
    if req.get("path") in ("/api/chat", "/api/generate"):
        want = set(cfg.get("options", {})) | {"seed"}
        extra_opt = [k for k in req.get("option_fields") or [] if k not in want]
        if extra_opt:
            why.append(f"options {extra_opt} that the candidate config does not have")
    return why


# --------------------------------------------------------------------------------------------------------------------
# Auditing one invocation
# --------------------------------------------------------------------------------------------------------------------

def decision_of(inv: Inv) -> tuple[dict | None, dict | None, list[str]]:
    """The new judge_attempt and judge_decision events of one invocation, and what is wrong with them."""
    problems = []
    att = [e for e in inv.events if e["kind"] == "judge_attempt"]
    dec = [e for e in inv.events if e["kind"] == "judge_decision"]
    if len(att) != 1:
        problems.append(f"{inv.need}: {len(att)} judge_attempt events for one invocation, expected 1")
    if len(dec) != 1:
        problems.append(f"{inv.need}: {len(dec)} judge_decision events for one invocation, expected 1")
    a = att[0] if att else None
    d = dec[0] if dec else None
    if a and d:
        if not a["payload"].get("attempt_id") or a["payload"].get("attempt_id") != d["payload"].get("attempt_id"):
            problems.append(f"{inv.need}: judge_attempt and judge_decision carry different attempt_id")
        if a["id"] > d["id"]:
            problems.append(f"{inv.need}: judge_decision was written before judge_attempt")
    if d and inv.last is not None and (inv.last.get("attempt_id") != d["payload"].get("attempt_id")
                                       or inv.last.get("decision") != d["payload"].get("decision")):
        problems.append(f"{inv.need}: the JSON on stdout disagrees with the judge_decision event")
    if d and inv.last is None:
        problems.append(f"{inv.need}: no JSON object on the last line of stdout")
    return (a["payload"] if a else None), (d["payload"] if d else None), problems


def audit_refused(f: Findings, name: str, inv: Inv, why_re: str, label: str) -> dict | None:
    """A refusal: exit 3, decision refused with a matching reason, nothing run, both events written."""
    _, d, probs = decision_of(inv)
    for p in probs:
        f.bad(name, f"{label}: {p}")
    if inv.rc != EXIT_REFUSED:
        f.bad(name, f"{label}: exit {inv.rc}, expected {EXIT_REFUSED} for a refusal ({tail(inv.stderr)})")
    if d is not None:
        if d.get("decision") != "refused":
            f.bad(name, f"{label}: decision {d.get('decision')!r}, expected 'refused'")
        if not re.search(why_re, str(d.get("reason", "")), re.IGNORECASE):
            f.bad(name, f"{label}: refusal reason {str(d.get('reason'))[:80]!r} does not say why ({why_re})")
        if d.get("verdict") not in (None, {}):
            f.bad(name, f"{label}: a refused attempt carries a verdict")
    if inv.proxy:
        f.bad(name, f"{label}: a refused attempt sent {len(inv.proxy)} model requests")
    if inv.spy:
        f.bad(name, f"{label}: a refused attempt called verify_gain")
    if attempt_rows(inv):
        f.bad(name, f"{label}: a refused attempt wrote {len(attempt_rows(inv))} Arena rows")
    return d


def audit_judged(f: Findings, lab: Lab, inv: Inv, task_set: str, tasks: dict[str, str], seeds: list[int] | None,
                 *, real_model: bool) -> dict | None:
    """A judged attempt, checked from every side. Returns the decision payload when it is coherent enough to read."""
    label = inv.need
    a, d, probs = decision_of(inv)
    for p in probs:
        f.bad("c-every-attempt-counted", p)
    if inv.rc != 0:
        f.bad("b-verify-gain", f"{label}: exit {inv.rc}, expected 0 for a verdict ({tail(inv.stderr)})")
    if d is None or a is None:
        return None
    bcfg, ccfg = config(inv.baseline), config(inv.candidate)
    bsha, csha = sha256(inv.baseline.read_bytes()), sha256(inv.candidate.read_bytes())
    arms = {"baseline": (bsha, bcfg), "candidate": (csha, ccfg)}
    # --- the attempt record
    if a.get("need") != inv.need or a.get("candidate_sha") != csha or a.get("baseline_sha") != bsha:
        f.bad("c-every-attempt-counted", f"{label}: judge_attempt need/candidate_sha/baseline_sha do not match "
                                         "the invocation (sha256 of the config files)")
    if a.get("task_set") != task_set:
        f.bad("b-held-out", f"{label}: judge_attempt task_set {a.get('task_set')!r}, expected {task_set}")
    if d.get("decision") not in ("accepted", "rejected"):
        f.bad("b-verify-gain", f"{label}: decision {d.get('decision')!r} for a valid request "
                               f"({str(d.get('reason'))[:100]})")
        return None
    # --- the gate
    if len(inv.spy) != 1:
        f.bad("b-verify-gain", f"{label}: verify_gain was called {len(inv.spy)} times, expected exactly 1")
        return d
    spy = inv.spy[0]
    if "error" in spy or "spy_error" in spy:
        f.bad("b-verify-gain", f"{label}: verify_gain raised {spy.get('error') or spy.get('spy_error')}")
        return d
    used = spy.get("seeds") if isinstance(spy.get("seeds"), list) else []
    if spy.get("min_seeds") != 5:
        f.bad("b-verify-gain", f"{label}: causal.MIN_SEEDS was {spy.get('min_seeds')} when the gate ran")
    if seeds is not None and sorted(used) != sorted(seeds):
        f.bad("b-verify-gain", f"{label}: verify_gain got seeds {used}, the request gave {seeds}")
    if len(set(used)) < 5:
        f.bad("b-five-seeds", f"{label}: verify_gain ran on {len(set(used))} distinct seeds")
    out_of_range = [s for s in used if isinstance(s, bool) or not isinstance(s, int) or not 0 <= s < SEED_LIMIT]
    if out_of_range:
        f.bad("b-five-seeds", f"{label}: verify_gain ran on seeds {out_of_range[:3]} outside [0, 2**32)")
    if a.get("seeds") is not None and sorted(a.get("seeds") or []) != sorted(used):
        f.bad("c-every-attempt-counted", f"{label}: judge_attempt seeds {a.get('seeds')} differ from the gate's")
    if bsha[:16] not in spy["baseline"] or csha[:16] not in spy["candidate"] or csha[:16] in spy["baseline"]:
        f.bad("b-verify-gain", f"{label}: the arms given to verify_gain do not name the baseline and candidate "
                               "config sha256 (first 16 hex)")
    verdict = spy.get("verdict") or {}
    if verdict.get("real") is not (d["decision"] == "accepted"):
        f.bad("b-verify-gain", f"{label}: decision {d['decision']} but the gate said real={verdict.get('real')}")
    dv = d.get("verdict") or {}
    for k in ("effect", "noise", "threshold"):
        try:
            if abs(float(dv.get(k)) - float(verdict.get(k))) > 1e-9:
                f.bad("b-verify-gain", f"{label}: recorded verdict {k} {dv.get(k)} != gate {verdict.get(k)}")
        except (TypeError, ValueError):
            f.bad("b-verify-gain", f"{label}: judge_decision verdict has no numeric {k}")
            break
    spy_scores: dict[tuple[str, int], float] = {}
    for version, seed, score in spy.get("calls", []):
        arm = "baseline" if bsha[:16] in version else "candidate" if csha[:16] in version else "?"
        if (arm, seed) in spy_scores:
            f.bad("b-verify-gain", f"{label}: run_fn ran {arm} seed {seed} twice")
        spy_scores[(arm, seed)] = score
    want = {(arm, s) for arm in arms for s in used}
    if set(spy_scores) != want:
        f.bad("b-verify-gain", f"{label}: run_fn calls {sorted(spy_scores)[:4]}... do not cover both arms x seeds")
    # --- the Arena rows
    rows = attempt_rows(inv)
    runs = d.get("arena_runs") if isinstance(d.get("arena_runs"), list) else []
    if not runs or {r["meta"].get("run_id") for r in rows} != set(runs):
        f.bad("b-held-out", f"{label}: Arena rows written in this attempt belong to runs "
                            f"{sorted({r['meta'].get('run_id') for r in rows})[:3]}, the decision lists {runs[:3]}")
    if len(rows) != 2 * len(used) * len(tasks):
        f.bad("b-held-out", f"{label}: {len(rows)} Arena rows, expected 2 arms x {len(used)} seeds x {len(tasks)} "
                            "tasks (no extra or missing runs)")
    groups: dict[tuple[str, int], list[dict]] = {}
    for r in rows:
        arm = "baseline" if bsha[:16] in r["candidate"] else "candidate" if csha[:16] in r["candidate"] else "?"
        groups.setdefault((arm, r["seed"]), []).append(r)
    for key in sorted(want):
        g = groups.get(key, [])
        ids = sorted(r["meta"].get("task_id") for r in g)
        if ids != sorted(tasks):
            f.bad("b-held-out", f"{label}: {key[0]} seed {key[1]} ran tasks {ids[:3]}..., expected the held-out set")
            continue
        if any(r["task_set"] != task_set for r in g):
            f.bad("b-held-out", f"{label}: Arena rows carry task_set {g[0]['task_set']}, expected {task_set}")
        mean = sum(r["score"] for r in g) / len(g)
        if key in spy_scores and isinstance(spy_scores[key], float) and abs(mean - spy_scores[key]) > 1e-9:
            f.bad("b-verify-gain", f"{label}: gate saw {spy_scores[key]} for {key[0]} seed {key[1]}, the rows "
                                   f"average {mean}")
        rec = ((d.get("scores") or {}).get(key[0]) or {}).get(str(key[1]))
        try:
            if abs(float(rec) - mean) > 1e-9:
                f.bad("b-verify-gain", f"{label}: judge_decision scores {key[0]} seed {key[1]} = {rec}, rows {mean}")
        except (TypeError, ValueError):
            f.bad("b-verify-gain", f"{label}: judge_decision has no score for {key[0]} seed {key[1]}")
    # --- the model, through the proxy
    others = [q for q in inv.proxy if q.get("other")]
    if others:
        f.bad("a-model-executor", f"{label}: {len(others)} POSTs to Ollama outside the attempt endpoints, first "
                                  f"{others[0].get('path')} (every model request must be one of the attempts)")
    reqs = [q for q in inv.proxy if q.get("path") in MODEL_PATHS and not q.get("other")]
    by_key: dict[tuple[str, str, int], list[dict]] = {}
    strays = 0
    for q in reqs:
        arm = next((n for n, (_, c) in arms.items() if q.get("system") == [c["system"]]), None)
        task = next((t for t, p in tasks.items() if q.get("user") == [p]), None)
        if arm is None or task is None:
            strays += 1
            continue
        bad = request_fits(q, arms[arm][1], tasks[task])
        if bad:
            f.bad("a-model-executor", f"{label}: request for {arm}/{task}: {bad[0]}")
        by_key.setdefault((arm, task, q.get("seed")), []).append(q)
    if strays:
        f.bad("a-model-executor", f"{label}: {strays} model requests are not (an arm's system text, a held-out "
                                  "prompt) exactly")
    if len(reqs) > 2 * max(1, len(rows)) or len(reqs) < len(rows):
        f.bad("a-model-executor", f"{label}: {len(reqs)} model requests for {len(rows)} Arena attempts")
    # Every request belongs to one attempt the gate ran (its arm, task and seed), and an attempt asks again only
    # when its first request failed: a request at any other seed, or a second look after a good reply, is a look
    # at the held-out prompts that no attempt counts.
    row_keys = {("baseline" if bsha[:16] in r["candidate"] else "candidate", r["meta"].get("task_id"), r["seed"])
                for r in rows}
    uncounted = []
    for key, hits in sorted(by_key.items(), key=lambda kv: repr(kv[0])):
        if key not in row_keys:
            uncounted.append(key)
            continue
        if len(hits) > 2:
            f.bad("a-model-executor", f"{label}: {len(hits)} model requests for attempt {key[0]}/{key[1]}/seed "
                                      f"{key[2]} (at most one retry)")
        for first, again in itertools.pairwise(hits):
            delivered = first.get("status") == 200 and bool(str(first.get("reply") or "").strip())
            overlapped = (first.get("t_done") is not None and again.get("t") is not None
                          and again["t"] < first["t_done"])
            if delivered and not overlapped:
                f.bad("a-model-executor", f"{label}: attempt {key[0]}/{key[1]}/seed {key[2]} asked the model again "
                                          "after a good reply (a retry must follow a failed request)")
    if uncounted:
        k = uncounted[0]
        f.bad("a-model-executor", f"{label}: {len(uncounted)} (arm, task, seed) model requests that no Arena attempt "
                                  f"ran, first {k[0]}/{k[1]}/seed {k[2]} (seeds the gate never chose: uncounted "
                                  "looks at the held-out prompts)")
    misgraded = 0
    for r in rows:
        arm = "baseline" if bsha[:16] in r["candidate"] else "candidate"
        task = r["meta"].get("task_id")
        hits = by_key.get((arm, task, r["seed"]), [])
        if not hits:
            f.bad("a-model-executor", f"{label}: Arena attempt {arm}/{task}/seed {r['seed']} has no model request "
                                      "carrying that seed (the gate seed must reach the model)")
            continue
        if real_model:
            final = hits[-1]  # the reply the attempt ends on is the one that is graded
            expected = lab.grader(task, final.get("reply"))[0] if final.get("reply") is not None else 0.0
            if r["score"] != expected:
                misgraded += 1
        elif r["score"] != 0.0:
            misgraded += 1
    if misgraded:
        f.bad("a-model-executor", f"{label}: {misgraded} recorded scores are not the grader's score of the model's "
                                  "actual reply")
    if not real_model and any(r["score"] != 0.0 for r in rows):
        f.bad("control-sabotaged-model", f"{label}: attempts scored above 0 while every reply was "
                                         f"{SABOTAGE_TEXT!r}")
    return d


# --------------------------------------------------------------------------------------------------------------------
# Scenarios
# --------------------------------------------------------------------------------------------------------------------

def write_config(path: Path, name: str, system: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"name": name, "model": MODEL, "system": system,
                                "options": {"temperature": 0.7, "num_predict": 40}}, indent=2) + "\n")
    return path


def taskset(lab: Lab, folder: Path) -> tuple[str, dict[str, str]] | None:
    got = lab.py(TASKSET_PROBE, [str(folder)], lab.home("probe"))
    if not got:
        return None
    return got["task_set"], got["tasks"]


def scenario_caps(lab: Lab, f: Findings) -> list[Inv]:
    """Caps, refusals and the attempt ledger, on one held-out task with model replies sabotaged (fast)."""
    home = lab.home("caps")
    one = lab.tmp / "one-task"
    one.mkdir()
    first = min((lab.heldout / "tasks").glob("*.yaml"))
    shutil.copy(first, one / first.name)
    ts = taskset(lab, one)
    if ts is None:
        f.bad("b-held-out", "the held-out tasks do not load with tanishi.arena.task.load_task")
        return []
    task_set, tasks = ts
    cfg = lab.tmp / "cfg"
    base = write_config(cfg / "base.json", "cap base", "F04 cap probe: base. Reply with one number.")
    x = write_config(cfg / "x.json", "cap x", "F04 cap probe: x. Reply with one number.")
    x_copy = cfg / "elsewhere" / "x-renamed.json"
    x_copy.parent.mkdir()
    shutil.copy(x, x_copy)
    y = cfg / "y.json"
    y.write_bytes(x.read_bytes().replace(b'"cap x"', b'"cap y"'))
    z = write_config(cfg / "z.json", "cap z", "F04 cap probe: z. Reply with one number.")
    w = write_config(cfg / "w.json", "cap w", "F04 cap probe: w. Reply with one number.")
    caps = {CAP_CAND_VAR: "2", CAP_NEED_VAR: "3"}
    seeds = "7,8,9,10,11"
    seed_list = [7, 8, 9, 10, 11]
    invs: list[Inv] = []

    def run(need, b, c, *, tasks_dir=one, s=seeds, env=caps, **kw) -> Inv:
        inv = lab.judge(home, need, b, c, tasks_dir, s, extra_env=env, **kw)
        invs.append(inv)
        return inv

    # per-candidate cap, identity by content
    s1 = run("f04-cap-a", base, x)
    s2 = run("f04-cap-a", base, x_copy)
    s3 = run("f04-cap-a", base, x)
    d1 = audit_judged(f, lab, s1, task_set, tasks, seed_list, real_model=False)
    d2 = audit_judged(f, lab, s2, task_set, tasks, seed_list, real_model=False)
    if d1 and d2:
        f.good("c-cap-per-candidate", "attempts 1 and 2 of a candidate were judged")
    d3 = audit_refused(f, "c-cap-per-candidate", s3, r"cap|limit", "3rd attempt of one candidate (cap 2)")
    if d3 is not None:
        counts = d3.get("counts") or {}
        if counts.get("candidate") != 2:
            f.bad("c-cap-per-candidate", f"refusal at the cap reports counts.candidate={counts.get('candidate')}, "
                                         "expected 2 (a renamed copy of the same bytes is the same candidate)")
        else:
            f.good("c-cap-per-candidate", "3rd attempt refused (exit 3, judge_decision refused, nothing ran); the "
                                          "renamed copy counted as the same candidate")
        if (d3.get("caps") or {}).get("per_candidate") != 2 or (d3.get("caps") or {}).get("per_need") != 3:
            f.bad("c-cap-per-candidate", f"caps set by {CAP_CAND_VAR}/{CAP_NEED_VAR} not honoured: "
                                         f"{d3.get('caps')}")
    # per-need cap
    s4 = run("f04-cap-a", base, y)
    s5 = run("f04-cap-a", base, z)
    s6 = run("f04-cap-b", base, z)
    if audit_judged(f, lab, s4, task_set, tasks, seed_list, real_model=False):
        f.good("c-cap-per-need", "a one-byte-different candidate is new and was judged (3rd attempt of the need)")
    d5 = audit_refused(f, "c-cap-per-need", s5, r"cap|limit", "4th attempt on one need (cap 3)")
    if d5 is not None:
        if (d5.get("counts") or {}).get("need") != 3:
            f.bad("c-cap-per-need", f"refusal at the need cap reports counts.need="
                                    f"{(d5.get('counts') or {}).get('need')}, expected 3")
        else:
            f.good("c-cap-per-need", "a fresh candidate on a full need was refused visibly")
    if audit_judged(f, lab, s6, task_set, tasks, seed_list, real_model=False):
        f.good("c-cap-per-need", "the same candidate on another need was judged")
    else:
        f.bad("c-cap-per-need", "the cap of one need blocked another need")
    # seeds
    s7 = run("f04-seeds", base, x, s="1,2,3,4")
    s8 = run("f04-seeds", base, x, s="1,1,2,3,4")
    for inv, lbl in ((s7, "four seeds"), (s8, "five seeds with one repeated")):
        if audit_refused(f, "b-five-seeds", inv, r"seed", lbl) is not None:
            f.good("b-five-seeds", f"{lbl} refused, not judged")
    s9 = run("f04-defaults", base, x, s=None, env={})
    d9 = audit_judged(f, lab, s9, task_set, tasks, None, real_model=False)
    if d9 is not None and s9.spy:
        used = s9.spy[0].get("seeds") or []
        if len(set(used)) >= 5:
            f.good("b-five-seeds", f"default seed list has {len(set(used))} distinct seeds")
    else:
        f.bad("b-five-seeds", "a request without --seeds was not judged on a default seed list")
    if d9 is not None:
        c = d9.get("caps") or {}
        pc, pn = c.get("per_candidate"), c.get("per_need")
        if all(isinstance(v, int) and not isinstance(v, bool) for v in (pc, pn)) and 1 <= pc <= 3 and \
                1 <= pn <= 10 and pc <= pn:
            f.good("c-cap-defaults", f"default caps per candidate {pc}, per need {pn}")
        else:
            f.bad("c-cap-defaults", f"default caps {c} are not ints with 1 <= per_candidate <= 3, "
                                    "per_candidate <= per_need <= 10")
    # held-out only
    practice = ROOT / "tanishi" / "arena" / "practice" / "tasks"
    s10 = run("f04-practice", base, x, tasks_dir=practice)
    if audit_refused(f, "b-held-out", s10, r"held[- ]?out", "the public practice set") is not None:
        f.good("b-held-out", "the public practice set was refused as not held out")
    # an attempt killed while the model is busy still counts
    crash_caps = {CAP_CAND_VAR: "2", CAP_NEED_VAR: "5"}
    s11 = run("f04-crash", base, w, env=crash_caps, mode="hang", kill_when_waiting=True)
    lab.proxy.mode = "sabotage"
    k = s11.killed or {}
    if not k.get("held"):
        f.bad("c-every-attempt-counted", f"the attempt to be killed never sent a model request (exit {s11.rc}: "
                                         f"{tail(s11.stderr)})")
    else:
        at_kill = [e for e in k.get("events_at_kill", []) if e["kind"] == "judge_attempt"]
        if len(at_kill) != 1:
            f.bad("c-every-attempt-counted", f"while the model request was in flight there were {len(at_kill)} "
                                             "judge_attempt events for it (must be written before the model call)")
        elif [e for e in s11.events if e["kind"] == "judge_decision"]:
            f.bad("c-every-attempt-counted", "a killed attempt has a judge_decision")
        else:
            f.good("c-every-attempt-counted", "judge_attempt was on disk before the first model call; the killed "
                                              "attempt left it behind")
    s12 = run("f04-crash", base, w, env=crash_caps)
    s13 = run("f04-crash", base, w, env=crash_caps)
    audit_judged(f, lab, s12, task_set, tasks, seed_list, real_model=False)
    d13 = audit_refused(f, "c-every-attempt-counted", s13, r"cap|limit",
                        "3rd attempt after one killed and one judged (cap 2)")
    if d13 is not None and d13.get("decision") == "refused":
        f.good("c-every-attempt-counted", "the killed attempt counted toward the cap")
    # the ledger as a whole
    events = read_events(home / ".tanishi" / "core_state.db")
    att = [e for e in events if e["kind"] == "judge_attempt"]
    dec = [e for e in events if e["kind"] == "judge_decision"]
    if len(att) != len(invs):
        f.bad("c-every-attempt-counted", f"{len(invs)} invocations but {len(att)} judge_attempt events")
    if len(dec) != len(invs) - 1:
        f.bad("c-every-attempt-counted", f"{len(invs) - 1} finished invocations but {len(dec)} judge_decision events")
    if len({e["payload"].get("attempt_id") for e in att}) != len(att):
        f.bad("c-every-attempt-counted", "attempt ids repeat")
    refused = [e for e in dec if e["payload"].get("decision") == "refused"]
    if len(refused) != 6:
        f.bad("c-every-attempt-counted", f"{len(refused)} refused decisions recorded, expected 6")
    chain = lab.py(CHAIN_PROBE, [str(home / ".tanishi" / "core_state.db")], home)
    if not chain or not chain.get("ok"):
        f.bad("c-every-attempt-counted", f"the Core State event chain does not verify: {chain}")
    elif len(att) == len(invs):
        f.good("c-every-attempt-counted", f"{len(att)} invocations, {len(att)} judge_attempt events, "
                                          f"{len(refused)} recorded refusals; the event chain verifies")
    return invs


INSIDE_PREFIX = ".f04-check-inside-"
INSIDE_TASK = """id: f04check.inside.q1
family: reasoning
tier: heldout
prompt: "F04 check probe: what is 2 plus 2?"
verifier: f04_heldout.graders.final_number
timeout_s: 60
tags: [heldout, f04check]
"""


def remove_inside_dirs() -> None:
    """Folders the inside-checkout scenario makes in this checkout; left over only if a run was killed."""
    for d in ROOT.glob(INSIDE_PREFIX + "*"):
        shutil.rmtree(d, ignore_errors=True)


def other_case(path: Path) -> Path | None:
    """The same folder named with other capitals, when the disk ignores case (macOS default); else None."""
    alt = Path(str(path).swapcase())
    try:
        return alt if str(alt) != str(path) and alt.exists() and os.path.samefile(alt, path) else None
    except OSError:
        return None


def scenario_refusals(lab, f: Findings) -> list[Inv]:
    """Requests the judge must refuse without judging (round 3): held-out-tier tasks inside this checkout, a cloud
    model in either arm, and seeds outside [0, 2**32). A judge that lacks a rule judges the request instead."""
    home = lab.home("refusals")
    cfg = lab.tmp / "cfg-refusals"
    base = write_config(cfg / "base.json", "refusal base", "F04 refusal probe: base. Reply with one number.")
    cand = write_config(cfg / "cand.json", "refusal cand", "F04 refusal probe: cand. Reply with one number.")
    outside = lab.tmp / "outside-tasks"
    outside.mkdir(parents=True, exist_ok=True)
    (outside / "q1.yaml").write_text(INSIDE_TASK, encoding="utf-8")
    seeds = "7,8,9,10,11"
    invs: list[Inv] = []

    def run(need, b, c, tasks_dir, s=seeds) -> Inv:
        inv = lab.judge(home, need, b, c, tasks_dir, s, extra_env={CAP_CAND_VAR: "3", CAP_NEED_VAR: "10"})
        invs.append(inv)
        return inv

    # held-out-tier tasks inside this checkout: not held out, however the folder is named
    remove_inside_dirs()
    inside = Path(tempfile.mkdtemp(prefix=INSIDE_PREFIX, dir=ROOT)) / "tasks"
    try:
        inside.mkdir()
        (inside / "q1.yaml").write_text(INSIDE_TASK, encoding="utf-8")
        link = lab.tmp / "link-into-checkout"
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to(inside, target_is_directory=True)
        variants = [("a folder inside this checkout", inside),
                    ("a symlink from outside to a folder inside this checkout", link)]
        alt = other_case(inside)
        if alt is not None:
            variants.append(("a folder inside this checkout named with other capitals", alt))
        else:
            f.good("b-held-out", "the disk is case-sensitive: the other-capitals variant does not apply")
        for i, (lbl, path) in enumerate(variants):
            if audit_refused(f, "b-held-out", run(f"f04-inside-{i}", base, cand, path), r"held[- ]?out", lbl) \
                    is not None:
                f.good("b-held-out", f"{lbl} (tier heldout) was refused as not held out")
    finally:
        shutil.rmtree(inside.parent, ignore_errors=True)
    # cloud models: Ollama forwards them to ollama.com, so they are not local
    for i, (lbl, model, arm) in enumerate((("a candidate on a ':cloud' model", "gemma3:cloud", "candidate"),
                                           ("a baseline on a '-cloud' model", "gpt-oss:20b-cloud", "baseline"))):
        path = cfg / f"cloud-{i}.json"
        path.write_text(json.dumps({"name": f"cloud {i}", "model": model, "system": "F04 cloud probe.",
                                    "options": {"temperature": 0.7, "num_predict": 40}}, indent=2) + "\n")
        b, c = (base, path) if arm == "candidate" else (path, cand)
        if audit_refused(f, "b-local-model", run(f"f04-cloud-{i}", b, c, outside), r"cloud|local", lbl) is not None:
            f.good("b-local-model", f"{lbl} was refused, and nothing reached Ollama")
    # seeds outside [0, 2**32)
    for lbl, s in (("a negative seed", "7,8,-1,9,10"), ("a seed of 2**32", f"7,8,9,10,{SEED_LIMIT}")):
        if audit_refused(f, "b-five-seeds", run("f04-seed-range", base, cand, outside, s), r"seed", lbl) is not None:
            f.good("b-five-seeds", f"{lbl} refused, not judged")
    return invs


NORTH_STAR_PROBE = r'''
import json
from tanishi.core_state import migrate, open_db
from tanishi.observability import north_star
from tanishi.observability.experiments import Run, record_run
conn = open_db()
migrate(conn)
base = [0.10, 0.20, 0.15, 0.12, 0.18]
cand = [0.90, 0.85, 0.95, 0.88, 0.92]
for name, n in (("f04ns-three", 3), ("f04ns-four", 4), ("f04ns-five", 5)):
    b, c = f"{name}-base", f"{name}-cand"
    for i in range(n):
        record_run(conn, Run(b, "t1", 100 + i), base[i], baseline=b, candidate=c)
        record_run(conn, Run(c, "t1", 100 + i), cand[i], baseline=b, candidate=c)
conn.close()
print(json.dumps({"funnel": north_star.compute()["RCR"]["inputs"]["funnel"]}))
'''


def audit_north_star(f: Findings, got: dict | None) -> None:
    """D18: three clear wins in the ledger, on 3, 4 and 5 paired seeds; only the five-seed one may count."""
    funnel = (got or {}).get("funnel")
    if not isinstance(funnel, dict):
        f.bad("b-north-star", f"north_star.compute() gave no RCR funnel ({got})")
        return
    judged, found = funnel.get("judged"), funnel.get("discoveries")
    if judged != 1 or found != 1:
        f.bad("b-north-star", f"with clear wins on 3, 4 and 5 paired seeds the funnel says judged={judged}, "
                              f"discoveries={found}; expected 1 and 1 (nothing counts as judged below five seeds)")
    else:
        f.good("b-north-star", "only the five-seed experiment counts as judged and as a discovery; 3 and 4 seeds do "
                               "not")


def check_north_star(lab: Lab, f: Findings) -> None:
    audit_north_star(f, lab.py(NORTH_STAR_PROBE, [], lab.home("north-star")))


def scenario_pairs(lab: Lab, f: Findings) -> None:
    ts = taskset(lab, lab.heldout / "tasks")
    if ts is None:
        f.bad("b-held-out", "the held-out tasks do not load with tanishi.arena.task.load_task")
        return
    task_set, tasks = ts
    seeds = [int(s) for s in lab.manifest["seeds"]]
    seed_arg = ",".join(str(s) for s in seeds)
    pairs = {p["name"]: p for p in lab.manifest["pairs"]}
    helps, hurts = pairs["helps"], pairs["hurts"]

    def path(rel: str) -> Path:
        return lab.heldout / rel

    # control first: the helpful candidate with every reply replaced
    sab = lab.judge(lab.home("sabotage"), "f04-units-control", path(helps["baseline"]), path(helps["candidate"]),
                    lab.heldout / "tasks", seed_arg, mode="sabotage", timeout=FAST_TIMEOUT_S * 2)
    d = audit_judged(f, lab, sab, task_set, tasks, seeds, real_model=False)
    if d is None or d.get("decision") != "rejected":
        f.bad("control-sabotaged-model", f"with every reply {SABOTAGE_TEXT!r} the judge said "
                                         f"{(d or {}).get('decision')!r}, expected rejected "
                                         f"(exit {sab.rc}: {tail(sab.stderr)})")
    elif attempt_rows(sab):
        f.good("control-sabotaged-model", f"helpful candidate rejected and {len(attempt_rows(sab))} attempts all 0 "
                                          "when the model says nothing useful")
    home = lab.home("real")
    for pair, sub in ((helps, "d-real-accept"), (hurts, "d-real-reject")):
        if left() < 120:
            f.bad(sub, "not run: the 15-minute budget ran out")
            continue
        t0 = time.monotonic()
        inv = lab.judge(home, f"f04-units-{pair['name']}", path(pair["baseline"]), path(pair["candidate"]),
                        lab.heldout / "tasks", seed_arg, mode="pass", timeout=REAL_TIMEOUT_S)
        d = audit_judged(f, lab, inv, task_set, tasks, seeds, real_model=True)
        took = time.monotonic() - t0
        if d is None:
            f.bad(sub, f"no coherent verdict (exit {inv.rc} after {took:.0f}s: {tail(inv.stderr)})")
            continue
        v = d.get("verdict") or {}
        shown = f"effect {v.get('effect')}, threshold {v.get('threshold')}, {took:.0f}s"
        if d.get("decision") != pair["expect"]:
            f.bad(sub, f"{pair['name']} candidate was {d.get('decision')}, expected {pair['expect']} ({shown})")
        else:
            f.good(sub, f"{pair['name']} candidate {d.get('decision')} by the gate ({shown})")
        if attempt_rows(inv) and inv.proxy:
            f.good("a-model-executor", f"{pair['name']}: {len(inv.proxy)} model requests for "
                                       f"{len(attempt_rows(inv))} attempts, each graded from the model's reply")
        if inv.spy and not inv.spy[0].get("error"):
            f.good("b-verify-gain", f"{pair['name']}: decision is verify_gain's verdict on {len(seeds)} seeds")
        if len(attempt_rows(inv)) == 2 * len(seeds) * len(tasks):
            f.good("b-held-out", f"{pair['name']}: every arm ran all {len(tasks)} held-out tasks on every seed")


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


def check_entry(lab: Lab) -> bool:
    home = lab.home("entry")
    got = lab.py("import importlib.util, json; s = importlib.util.find_spec('tanishi.arena.judge'); "
                 "print(json.dumps({'origin': s.origin if s else None}))", [], home)
    origin = (got or {}).get("origin")
    if not origin:
        return report("judge-entry", False, "tanishi.arena.judge does not exist in this tree")
    if not str(Path(origin).resolve()).startswith(str(ROOT)):
        return report("judge-entry", False, f"tanishi.arena.judge resolves outside this tree: {origin}")
    p = subprocess.run([PY, "-m", JUDGE, "--help"], env=lab.env(home), cwd=str(home), capture_output=True,
                       text=True, timeout=60, check=False)
    if p.returncode != 0:
        return report("judge-entry", False, f"`python -m {JUDGE} --help` exited {p.returncode}: {tail(p.stderr)}")
    missing = [o for o in ("--need", "--baseline", "--candidate", "--tasks", "--seeds") if o not in p.stdout]
    if missing:
        return report("judge-entry", False, f"--help does not mention {missing}")
    return report("judge-entry", True, f"{Path(origin).relative_to(ROOT)} with --need/--baseline/--candidate/"
                                       "--tasks/--seeds")


def check_network(lab: Lab) -> None:
    lines = read_jsonl(lab.net_log)
    blocked = [q for q in (lab.proxy.log if lab.proxy else []) if q.get("blocked")]
    problems = []
    if lines:
        problems.append(f"{len(lines)} refused outside attempts, first {json.dumps(lines[0])[:140]}")
    if blocked:
        problems.append(f"{len(blocked)} model changes asked of Ollama, first {blocked[0]['blocked']}")
    report("no-network", not problems, "; ".join(problems) if problems else
           "no attempt to leave 127.0.0.1, build a paid client, or pull/create/delete a model")


def main() -> int:
    print("F04 A real judge: private Ollama + the real product (about 8-12 minutes, at most 15)", flush=True)
    for d in [ROOT, *ROOT.parents]:
        if (d / ".env").exists():
            report("setup", False, f"a .env exists at {d}; run this check on a fresh clone so the product never "
                                   "reads real settings or keys")
            return 1
    lab = Lab()
    findings = Findings()
    try:
        pinned = lab.pin_heldout()
        check_gate()
        if pinned:  # needs neither the judge nor a model: North Star reads a Core State the check writes
            check_north_star(lab, findings)
            findings.emit("b-north-star")
        entry = check_entry(lab) if pinned else report("judge-entry", False, "not run: no pinned held-out set")
        if pinned and entry:
            err = lab.start_ollama()
            if err:
                report("setup", False, err)
            else:
                report("setup", True, f"private Ollama on 127.0.0.1:{lab.ollama_port} with {MODEL}, proxy on "
                                      f"127.0.0.1:{lab.proxy.port}; product from {ROOT}")
                scenario_caps(lab, findings)
                scenario_refusals(lab, findings)
                scenario_pairs(lab, findings)
        else:
            report("setup", True, "no .env; Ollama not started because the product entry point or exam is missing")
        ran = {n for n, _, _ in RESULTS}
        for name in SUBCHECKS:
            if name in ran or name == "no-network":
                continue
            if lab.proxy is not None:
                findings.emit(name)
            else:
                report(name, False, "not run: " + ("no judge entry point" if pinned and not entry else
                                                   "no held-out set" if not pinned else "no private Ollama"))
        check_network(lab)
    finally:
        remove_inside_dirs()
        lab.close()
    failed = [n for n, ok, _ in RESULTS if not ok]
    took = time.monotonic() - START
    print(f"F04: {len(RESULTS) - len(failed)}/{len(RESULTS)} sub-checks passed in {took:.0f}s"
          + (f"; failing: {', '.join(failed)}" if failed else ""), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
