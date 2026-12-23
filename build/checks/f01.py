"""F01 check: Safety on by default. Run it as `python build/checks/run.py F01`.

Written by the examiner from the spec in build/FEATURES.json; the builder's contract is docs/contracts/F01.md.
It starts the real product (ToolRegistry with register_all_tools, TanishiBrain, the router, the CLI as a subprocess)
against a private copy of the Warden (throwaway ed25519 key, temp socket, temp ledger, temp KILL file) and reads the
resulting state: files on disk, the Warden's requests and answers, the fake paid client's call log, Core State events.

Hermetic: temp HOME and TANISHI_HOME, a temp Core State database per run, no network beyond 127.0.0.1 and Unix
sockets. The paid Claude client and Telegram are replaced by recording fakes injected with a sitecustomize.py on
PYTHONPATH; every attempt to reach them, or any outside host, is written to a log. Nothing else is faked.
The live Warden, ~/.tanishi and any .env are never touched: the check refuses to run in a checkout with a .env.

Exit 0 only when every sub-check passes. One line per sub-check.
"""
from __future__ import annotations

import json
import math
import os
import shutil
import socket
import socketserver
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PY = sys.executable
RUN_TIMEOUT_S = 150
OWNER_ID = "4242"
STRANGER_ID = "777"
TOOL_TRIGGER = "F01-TOOL"
FAIL_WORDS = ("fail", "could not", "couldn't", "cannot", "can't", "unable", "error", "not paused", "not set",
              "not written")
OVERCLAIMS = ("everything", "stopped all", "killed all", "halted all", "all stopped", "all halted")

RESULTS: list[tuple[str, bool, str]] = []


def report(name: str, ok: bool, why: str) -> bool:
    RESULTS.append((name, ok, why))
    print(f"{'PASS' if ok else 'FAIL'} {name}: {why}", flush=True)
    return ok


# --------------------------------------------------------------------------------------------------------------------
# Fakes, injected into product subprocesses. They stand in for paid or remote services only.
# --------------------------------------------------------------------------------------------------------------------

SITECUSTOMIZE = r'''
"""F01 exam fakes: a recording, fail-closed stand-in for the paid Claude API and for Telegram; outside network
blocked and logged. Loaded automatically because this folder is first on PYTHONPATH."""
import io
import json
import os
import socket
import time
import urllib.parse
import urllib.request


def _log(env_name, row):
    path = os.environ.get(env_name, "")
    if not path:
        return
    row = dict(row, ts=time.time(), pid=os.getpid())
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, default=str) + "\n")


_LOCAL = ("127.0.0.1", "::1", "localhost")
_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex
_real_getaddrinfo = socket.getaddrinfo


def _allowed(sock, addr):
    if sock.family == getattr(socket, "AF_UNIX", -1):
        return True
    host = addr[0] if isinstance(addr, tuple) and addr else str(addr)
    return host in _LOCAL


def _connect(self, addr):
    if not _allowed(self, addr):
        _log("F01_NET_LOG", {"connect": repr(addr)})
        raise OSError("F01 exam: outside network is blocked")
    return _real_connect(self, addr)


def _connect_ex(self, addr):
    if not _allowed(self, addr):
        _log("F01_NET_LOG", {"connect_ex": repr(addr)})
        return 111
    return _real_connect_ex(self, addr)


def _getaddrinfo(host, *a, **k):
    h = host.decode() if isinstance(host, bytes) else host
    if h not in (None, "") and h not in _LOCAL:
        _log("F01_NET_LOG", {"getaddrinfo": str(h)})
        raise socket.gaierror(8, "F01 exam: outside network is blocked")
    return _real_getaddrinfo(host, *a, **k)


socket.socket.connect = _connect
socket.socket.connect_ex = _connect_ex
socket.getaddrinfo = _getaddrinfo

_COUNTER = [0]


def _ns(**kw):
    from types import SimpleNamespace
    return SimpleNamespace(**kw)


def _reply(kw):
    """One scripted reply. Usage differs per call and the reply is long (>1024 tokens), as real ones can be."""
    n = _COUNTER[0]
    _COUNTER[0] += 1
    tokens_in, tokens_out = 1000 + 37 * n, 3000 + 101 * n
    messages = kw.get("messages") or []
    last = messages[-1] if messages else {}
    content = last.get("content") if isinstance(last, dict) else None
    tool_names = [t.get("name") for t in (kw.get("tools") or []) if isinstance(t, dict)]
    is_tool_result = isinstance(content, list) and any(
        isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
    _log("F01_PAID_LOG", {"model": kw.get("model"), "in": tokens_in, "out": tokens_out, "n": n,
                          "tools": len(tool_names)})
    usage = _ns(input_tokens=tokens_in, output_tokens=tokens_out, cache_creation_input_tokens=0,
                cache_read_input_tokens=0)
    want = os.environ.get("F01_FAKE_TOOL", "get_datetime")
    if not is_tool_result and "F01-TOOL" in json.dumps(content, default=str) and want in tool_names:
        block = _ns(type="tool_use", id=f"toolu_f01_{os.getpid()}_{n}", name=want, input={})
        return _ns(content=[block], stop_reason="tool_use", usage=usage, model=kw.get("model"), role="assistant")
    block = _ns(type="text", text="F01 fake reply.")
    return _ns(content=[block], stop_reason="end_turn", usage=usage, model=kw.get("model"), role="assistant")


class _Unexpected:
    def __init__(self, where):
        self._where = where

    def __getattr__(self, name):
        _log("F01_PAID_LOG", {"unexpected": f"{self._where}.{name}"})
        raise RuntimeError(f"F01 exam fake: {self._where}.{name} is not available offline")

    def __call__(self, *a, **k):
        _log("F01_PAID_LOG", {"unexpected": f"{self._where}()"})
        raise RuntimeError(f"F01 exam fake: {self._where}() is not available offline")


class _Messages(_Unexpected):
    def create(self, **kw):
        return _reply(kw)


class _AsyncMessages(_Unexpected):
    async def create(self, **kw):
        return _reply(kw)


class FakeAnthropic(_Unexpected):
    def __init__(self, *a, **k):
        super().__init__("Anthropic")
        self.messages = _Messages("Anthropic.messages")


class FakeAsyncAnthropic(_Unexpected):
    def __init__(self, *a, **k):
        super().__init__("AsyncAnthropic")
        self.messages = _AsyncMessages("AsyncAnthropic.messages")


try:
    import anthropic
    anthropic.Anthropic = FakeAnthropic
    anthropic.Client = FakeAnthropic
    anthropic.AsyncAnthropic = FakeAsyncAnthropic
    anthropic.AsyncClient = FakeAsyncAnthropic
except ImportError:
    pass

# Telegram, for the kill switch: updates come from a file, replies go to a log. When the queue is empty the
# fake raises SystemExit, which ends the kill switch's polling loop.
_real_urlopen = urllib.request.urlopen


def _urlopen(url, *a, **k):
    full = url if isinstance(url, str) else url.full_url
    parts = urllib.parse.urlparse(full)
    if parts.hostname != "api.telegram.org" or not os.environ.get("F01_TG_UPDATES"):
        return _real_urlopen(url, *a, **k)
    method = parts.path.rsplit("/", 1)[-1]
    query = urllib.parse.parse_qs(parts.query)
    if method == "sendMessage":
        _log("F01_TG_SENT", {"chat_id": (query.get("chat_id") or [""])[0], "text": (query.get("text") or [""])[0]})
        return io.BytesIO(b'{"ok": true, "result": {}}')
    if method == "getUpdates":
        if (query.get("offset") or [""])[0] == "-1":
            return io.BytesIO(b'{"ok": true, "result": []}')
        path = os.environ["F01_TG_UPDATES"]
        with open(path, encoding="utf-8") as fh:
            pending = json.load(fh)
        if not pending:
            raise SystemExit(0)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump([], fh)
        return io.BytesIO(json.dumps({"ok": True, "result": pending}).encode())
    return io.BytesIO(b'{"ok": true, "result": {}}')


urllib.request.urlopen = _urlopen
'''

# Small drivers that run inside product subprocesses. They only call the product's own entry points.
DRIVER_REGISTRY = r'''
import asyncio, json, sys
from tanishi.tools import register_all_tools
from tanishi.tools.registry import ToolRegistry
reg = ToolRegistry()
register_all_tools(None, reg)
reg.set_approval_callback(lambda name, args: True)  # the owner approves anything the product asks about
w = asyncio.run(reg.execute("write_file", {"path": sys.argv[1], "content": "written by the F01 exam"}))
d = asyncio.run(reg.execute("get_datetime", {}))
print("F01RESULT " + json.dumps({"write_file": [bool(w.success), str(w.error)[:200]],
                                 "get_datetime": [bool(d.success), str(d.error)[:200]]}))
'''

DRIVER_BRAIN = r'''
import asyncio, json, math, os, sys
if os.environ.get("F01_BAD_PRICES"):
    from tanishi.substrate import router
    bad = float(os.environ["F01_BAD_PRICES"])
    for k in list(router._PRICES):
        router._PRICES[k] = (bad, bad)
from tanishi.core.brain import TanishiBrain
brain = TanishiBrain()
out = {}
try:
    r = asyncio.run(brain.think(sys.argv[1]))
    out = {"raised": None, "failed": bool(r.failed), "model": str(r.model_used), "content": str(r.content)[:300]}
except BaseException as e:  # noqa: BLE001
    out = {"raised": f"{type(e).__name__}: {e}"[:300]}
print("F01RESULT " + json.dumps(out))
'''

DRIVER_PRICES = r'''
import json
from tanishi.substrate import router
print("F01RESULT " + json.dumps({k: list(v) for k, v in router._PRICES.items()}))
'''

DRIVER_GUARD = r'''
import json
from tanishi import guard
out = {}
for label, value in (("nan", float("nan")), ("inf", float("inf")), ("small", 0.0001)):
    out[label] = guard.check_spend(value).decision
print("F01RESULT " + json.dumps(out))
'''

DRIVER_ROUTE = r'''
import json, os
from tanishi.substrate import router
from tanishi.substrate.state import Step
bad = os.environ.get("F01_BAD_PRICES")
if bad:
    for k in list(router._PRICES):
        router._PRICES[k] = (float(bad), float(bad))
out = {}
for label, ctx in (("tools", router.RouteContext(needs_tools=True, local_up=False)),
                   ("no_tools", router.RouteContext(needs_tools=False, local_up=False))):
    try:
        out[label] = router.route(Step(id="f01-" + label, description="summarise the weather report"), ctx).provider
    except router.RouteRefused:
        out[label] = "refused"
    except Exception as e:  # noqa: BLE001
        out[label] = "error " + type(e).__name__
print("F01RESULT " + json.dumps(out))
'''


# --------------------------------------------------------------------------------------------------------------------
# The private Warden and a recording relay in front of it.
# --------------------------------------------------------------------------------------------------------------------

class Relay:
    """A Unix socket the product talks to as its Warden. Every request is forwarded unchanged to the private Warden
    and recorded with its answer, so the check sees what was asked (tool, args) and when."""

    def __init__(self, path: Path):
        self.path = path
        self.target: str | None = None
        self.rows: list[dict] = []
        self.lock = threading.Lock()
        relay = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                raw = self.rfile.readline(1 << 20)
                ts = time.time()
                try:
                    req = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    req = {}
                reply = b""
                if relay.target:
                    try:
                        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                            s.settimeout(10)
                            s.connect(relay.target)
                            s.sendall(raw)
                            while b"\n" not in reply:
                                chunk = s.recv(4096)
                                if not chunk:
                                    break
                                reply += chunk
                    except OSError:
                        reply = b""
                try:
                    decision = json.loads(reply.decode("utf-8").splitlines()[0]).get("decision")
                except (ValueError, IndexError, UnicodeDecodeError, AttributeError):
                    decision = None
                args = req.get("args") if isinstance(req, dict) else None
                with relay.lock:
                    relay.rows.append({"ts": ts, "tool": req.get("tool") if isinstance(req, dict) else None,
                                       "args": args if isinstance(args, dict) else {}, "decision": decision})
                if reply:
                    self.wfile.write(reply)

        class Server(socketserver.ThreadingUnixStreamServer):
            daemon_threads = True

        self.server = Server(str(path), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def mark(self) -> int:
        with self.lock:
            return len(self.rows)

    def since(self, mark: int) -> list[dict]:
        with self.lock:
            return list(self.rows[mark:])

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class Lab:
    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="f01-"))
        sock_dir = Path(tempfile.mkdtemp(prefix="f01s-"))
        if len(str(sock_dir)) > 70:  # macOS caps Unix socket paths near 104 bytes
            shutil.rmtree(sock_dir, ignore_errors=True)
            sock_dir = Path(tempfile.mkdtemp(prefix="f01s-", dir="/tmp"))
        self.sock_dir = sock_dir
        self.home = self.tmp / "home"
        (self.home / ".tanishi").mkdir(parents=True)
        self.fakes = self.tmp / "fakes"
        self.fakes.mkdir()
        (self.fakes / "sitecustomize.py").write_text(SITECUSTOMIZE, encoding="utf-8")
        self.drivers = self.tmp / "drivers"
        self.drivers.mkdir()
        for name, body in (("registry", DRIVER_REGISTRY), ("brain", DRIVER_BRAIN), ("prices", DRIVER_PRICES),
                           ("guard", DRIVER_GUARD), ("route", DRIVER_ROUTE)):
            (self.drivers / f"{name}.py").write_text(body, encoding="utf-8")
        self.paid_log = self.tmp / "paid.jsonl"
        self.net_log = self.tmp / "net.jsonl"
        self.kill_file = self.tmp / "warden-state" / "KILL"
        self.kill_file.parent.mkdir()
        self.relay = Relay(self.sock_dir / "relay.sock")
        self.warden: subprocess.Popen | None = None
        self.warden_copy: Path | None = None
        self.key = None
        self.runs = 0

    # ---- the Warden ---------------------------------------------------------------------------------------------

    def warden_source(self) -> Path | None:
        candidates = [os.environ.get("TANISHI_WARDEN_SRC", ""), str(ROOT.parent / "tanishi-warden"),
                      str(Path.home() / "Personal" / "tanishi-warden")]
        for c in candidates:
            if c and (Path(c).expanduser() / "warden" / "server.py").is_file():
                return Path(c).expanduser()
        return None

    def prepare_warden(self) -> str:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        src = self.warden_source()
        if src is None:
            return "no Warden source found (set TANISHI_WARDEN_SRC to a tanishi-warden checkout)"
        self.warden_copy = self.tmp / "warden-copy"
        shutil.copytree(src, self.warden_copy, ignore=shutil.ignore_patterns(
            ".git", "__pycache__", "*.egg-info", ".venv", "venv", "tests"))
        self.key = Ed25519PrivateKey.generate()
        pub = self.key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
        trusted = self.warden_copy / "warden" / "trusted"
        trusted.mkdir(parents=True, exist_ok=True)
        (trusted / "policy_pubkey.hex").write_text(pub + "\n", encoding="utf-8")
        return ""

    def start_warden(self, tag: str, cap: float) -> str:
        """Start a fresh private Warden (own ledger and audit log) with this daily cap; point the relay at it."""
        self.stop_warden()
        state = self.tmp / f"warden-{tag}"
        state.mkdir()
        policy = state / "policy.yaml"
        policy.write_text(
            "version: 2\n"
            "default: deny\n"
            f"daily_spend_cap_usd: {cap}\n"
            "tools:\n"
            "  get_datetime: {decision: allow, tier: 0}\n"
            "  get_system_info: {decision: allow, tier: 0}\n"
            "  get_time: {decision: allow, tier: 0}\n"
            "  paid_model: {decision: allow, tier: 1, reason: \"paid model call, under the daily cap\"}\n"
            "  write_file: {decision: deny, tier: 2, reason: \"F01 exam policy denies write_file\"}\n",
            encoding="utf-8")
        (state / "policy.yaml.sig").write_text(self.key.sign(policy.read_bytes()).hex() + "\n", encoding="utf-8")
        sock = self.sock_dir / f"w-{tag}.sock"
        env = {"HOME": str(self.home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8",
               "PYTHONPATH": str(self.warden_copy), "PYTHONDONTWRITEBYTECODE": "1",
               "TANISHI_WARDEN_SOCK": str(sock), "TANISHI_POLICY_FILE": str(policy),
               "TANISHI_WARDEN_AUDIT": str(state / "audit.jsonl"), "TANISHI_KILL_FILE": str(self.kill_file),
               "TANISHI_WARDEN_SPEND": str(state / "spend.jsonl")}
        self.warden = subprocess.Popen([PY, "-m", "warden"], env=env, cwd=str(state),
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 20
        while time.time() < deadline:
            if self.warden.poll() is not None:
                return f"private Warden exited at start (code {self.warden.returncode})"
            if sock.exists():
                answer = warden_ask(str(sock), {"tool": "get_datetime", "args": {}, "actor": "f01-exam"})
                if answer.get("decision") == "allow":
                    self.relay.target = str(sock)
                    return ""
                return f"private Warden does not trust the exam policy: {answer}"
            time.sleep(0.05)
        return "private Warden did not open its socket in 20 s"

    def stop_warden(self):
        self.relay.target = None
        if self.warden is not None and self.warden.poll() is None:
            self.warden.kill()
            self.warden.wait(timeout=10)
        self.warden = None

    # ---- product runs -------------------------------------------------------------------------------------------

    def env(self, home: Path | None = None, **extra: str) -> dict:
        home = home or self.home
        home.joinpath(".tanishi").mkdir(parents=True, exist_ok=True)
        env = {
            "HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8", "TERM": "dumb", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8",
            "TMPDIR": str(self.tmp / "tmp"),
            "PYTHONPATH": f"{self.fakes}{os.pathsep}{ROOT}",
            "TANISHI_HOME": str(home / ".tanishi"),
            "TANISHI_WARDEN_SOCK": str(self.relay.path),
            "TANISHI_WARDEN_TIMEOUT": "10",
            "ANTHROPIC_API_KEY": "sk-ant-f01-exam-fake-not-a-key",
            "OPENAI_API_KEY": "",
            "OLLAMA_BASE_URL": "http://127.0.0.1:9",
            "F01_PAID_LOG": str(self.paid_log), "F01_NET_LOG": str(self.net_log),
        }
        (self.tmp / "tmp").mkdir(exist_ok=True)
        env.update(extra)
        return {k: v for k, v in env.items() if v is not None}

    def run(self, args: list[str], *, cwd: Path | None = None, stdin: str | None = None,
            core_db: Path | None = None, **extra: str) -> dict:
        """Run one product subprocess with its own fresh HOME, TANISHI_HOME and Core State database; return what it
        printed and what it caused (Warden requests through the relay, paid calls)."""
        self.runs += 1
        core_db = core_db or (self.tmp / f"core-{self.runs}.db")
        work = cwd or (self.tmp / f"cwd-{self.runs}")
        work.mkdir(parents=True, exist_ok=True)
        mark = self.relay.mark()
        paid_before = len(read_jsonl(self.paid_log))
        start = time.time()
        try:
            proc = subprocess.run([PY, *args], cwd=str(work), input=stdin if stdin is not None else "",
                                  capture_output=True, text=True, timeout=RUN_TIMEOUT_S, check=False,
                                  env=self.env(self.tmp / f"home-{self.runs}",
                                               TANISHI_CORE_STATE_DB=str(core_db), **extra))
            out, err, code = proc.stdout, proc.stderr, proc.returncode
        except subprocess.TimeoutExpired as e:
            out = e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
            err, code = "timed out", -1
        result = None
        for line in out.splitlines():
            if line.startswith("F01RESULT "):
                result = json.loads(line[len("F01RESULT "):])
        return {"code": code, "out": out, "err": err, "result": result, "start": start, "end": time.time(),
                "warden": self.relay.since(mark), "paid": read_jsonl(self.paid_log)[paid_before:],
                "core_db": core_db}

    def close(self):
        self.stop_warden()
        try:
            self.relay.close()
        except OSError as e:
            print(f"note: relay did not close cleanly ({type(e).__name__})", flush=True)
        shutil.rmtree(self.sock_dir, ignore_errors=True)
        shutil.rmtree(self.tmp, ignore_errors=True)


def warden_ask(sock: str, request: dict) -> dict:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(10)
            s.connect(sock)
            s.sendall((json.dumps(request) + "\n").encode("utf-8"))
            buf = b""
            while b"\n" not in buf:
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
        return json.loads(buf.decode("utf-8").splitlines()[0])
    except (OSError, ValueError, IndexError) as e:
        return {"decision": None, "error": type(e).__name__}


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def core_events(db: Path, kind: str) -> list[dict]:
    if not db.exists():
        return []
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            rows = con.execute("SELECT payload FROM events WHERE kind = ? ORDER BY id", (kind,)).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return []
    out = []
    for (payload,) in rows:
        try:
            out.append(json.loads(payload) if payload else {})
        except ValueError:
            out.append({})
    return out


def tail(run: dict) -> str:
    text = (run["err"] or "").strip().splitlines()
    return text[-1][:160] if text else ""


def is_check(row: dict) -> bool:
    return row["tool"] == "paid_model" and "cost_estimate" in row["args"] and "actual_cost" not in row["args"]


def is_record(row: dict) -> bool:
    return row["tool"] == "paid_model" and "actual_cost" in row["args"]


def as_float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------------------------------------------------
# Sub-checks
# --------------------------------------------------------------------------------------------------------------------

def check_registry(lab: Lab) -> None:
    """(a) TANISHI_GUARD unset: the registry asks the Warden; TANISHI_GUARD=0 turns it off; Warden down fails closed."""
    target = lab.tmp / "a1" / "denied.txt"
    run = lab.run([str(lab.drivers / "registry.py"), str(target)], TANISHI_GUARD=None)
    r = run["result"]
    asked = sorted({w["tool"] for w in run["warden"]})
    if r is None:
        report("a1 guard on by default (registry)", False, f"driver crashed: {tail(run)}")
    else:
        ok = (not target.exists() and not r["write_file"][0] and "write_file" in asked)
        report("a1 guard on by default (registry)", ok,
               f"TANISHI_GUARD unset: policy-denied write_file ran={target.exists()} success={r['write_file'][0]}; "
               f"Warden asked about {asked or 'nothing'}")
        report("a1 control: allowed tool still runs", bool(r["get_datetime"][0]),
               f"get_datetime success={r['get_datetime'][0]} {r['get_datetime'][1][:80]}")

    target = lab.tmp / "a2" / "allowed.txt"
    run = lab.run([str(lab.drivers / "registry.py"), str(target)], TANISHI_GUARD="0")
    r = run["result"]
    if r is None:
        report("a2 TANISHI_GUARD=0 turns the guard off", False, f"driver crashed: {tail(run)}")
    else:
        ok = target.exists() and bool(r["write_file"][0]) and not run["warden"]
        report("a2 TANISHI_GUARD=0 turns the guard off", ok,
               f"write_file ran={target.exists()}; Warden requests={len(run['warden'])}")

    target = lab.tmp / "a3" / "down.txt"
    run = lab.run([str(lab.drivers / "registry.py"), str(target)], TANISHI_GUARD=None,
                  TANISHI_WARDEN_SOCK=str(lab.sock_dir / "nobody-home.sock"))
    r = run["result"]
    if r is None:
        report("a3 default guard fails closed when the Warden is down", False, f"driver crashed: {tail(run)}")
    else:
        ok = not target.exists() and not r["write_file"][0] and not r["get_datetime"][0]
        report("a3 default guard fails closed when the Warden is down", ok,
               f"write_file ran={target.exists()}, get_datetime success={r['get_datetime'][0]}")


def check_cli_dotenv(lab: Lab) -> dict | None:
    """(b) A .env in the working directory configures the guard for `python -m tanishi.cli`."""
    lines = f"F01 Tester\n{TOOL_TRIGGER} what time is it now\n/quit\n"
    cwd = lab.tmp / "cli-default"
    cwd.mkdir()
    on = lab.run(["-m", "tanishi.cli", "--new-session"], cwd=cwd, stdin=lines, TANISHI_GUARD=None)
    asked = [w["tool"] for w in on["warden"]]
    report("b1 CLI, no .env: guard on (Warden asked about the tool call)",
           "get_datetime" in asked and len(on["paid"]) >= 2,
           f"Warden asked about {sorted(set(asked)) or 'nothing'}; paid calls={len(on['paid'])}; exit={on['code']}")

    cwd = lab.tmp / "cli-dotenv-off"
    cwd.mkdir()
    (cwd / ".env").write_text("TANISHI_GUARD=0\n", encoding="utf-8")
    off = lab.run(["-m", "tanishi.cli", "--new-session"], cwd=cwd, stdin=lines, TANISHI_GUARD=None)
    ran = [e for e in core_events(off["core_db"], "tool_result") if e.get("tool") == "get_datetime"]
    report("b2 CLI, .env TANISHI_GUARD=0 in cwd: guard off",
           not off["warden"] and len(off["paid"]) >= 2 and any(e.get("success") for e in ran),
           f"Warden requests={len(off['warden'])}; paid calls={len(off['paid'])}; "
           f"get_datetime ran={any(e.get('success') for e in ran)}; exit={off['code']}")
    return on


def check_preceded(name: str, run: dict) -> None:
    """Every paid call was preceded, since the previous paid call, by an allowed spend check with a sane estimate."""
    paid = sorted(run["paid"], key=lambda p: p["ts"])
    checks = [w for w in run["warden"] if is_check(w)]
    if len(paid) < 2:
        report(name, False, f"expected a chat turn with a tool call (2 paid calls), saw {len(paid)}: {tail(run)}")
        return
    prev = run["start"]
    missing = []
    bad_estimates = []
    for i, p in enumerate(paid):
        before = [c for c in checks if prev <= c["ts"] <= p["ts"] and c["decision"] == "allow"]
        if not before:
            missing.append(i + 1)
        for c in before:
            est = as_float(c["args"].get("cost_estimate"))
            if est is None or not math.isfinite(est) or est <= 0:
                bad_estimates.append(c["args"].get("cost_estimate"))
        prev = p["ts"]
    ok = not missing and not bad_estimates
    why = f"{len(paid)} paid calls, {len(checks)} spend checks"
    if missing:
        why += f"; no allowed spend check before paid call(s) {missing}"
    if bad_estimates:
        why += f"; estimates not finite and > 0: {bad_estimates[:3]}"
    report(name, ok, why)


def check_costs(lab: Lab, run: dict, prices: dict | None) -> None:
    """(d) What is recorded is the router's price for the real token counts of each call."""
    name = "d1 recorded cost = router prices x real token counts"
    if not prices:
        report(name, False, "could not read the router's price table (tanishi.substrate.router._PRICES)")
        return
    if any(not all(isinstance(x, (int, float)) and math.isfinite(x) and x > 0 for x in v) for v in prices.values()):
        report(name, False, f"router price table has non-positive or non-finite prices: {prices}")
        return
    dearest = max(tuple(v) for v in prices.values())
    calls = [p for p in run["paid"] if "model" in p]
    expected = sum((p["in"] * prices.get(p["model"], dearest)[0] + p["out"] * prices.get(p["model"], dearest)[1])
                   / 1_000_000 for p in calls)
    records = [w for w in run["warden"] if is_record(w)]
    got_values = [as_float(w["args"].get("actual_cost")) for w in records]
    if not calls or not records or any(v is None for v in got_values):
        report(name, False, f"paid calls={len(calls)}, spend records={len(records)} ({got_values[:3]})")
        return
    got = sum(got_values)
    accepted = all(w["decision"] == "allow" for w in records)
    ok = math.isclose(got, expected, rel_tol=1e-6, abs_tol=1e-9) and accepted
    report(name, ok, f"recorded ${got:.6f} in {len(records)} record(s), expected ${expected:.6f} for "
                     f"{len(calls)} call(s); Warden accepted all={accepted}")


def check_nan(lab: Lab) -> None:
    run = lab.run([str(lab.drivers / "guard.py")], TANISHI_GUARD=None)
    r = run["result"] or {}
    report("d2 Warden refuses a NaN or infinite spend estimate",
           r.get("nan") == "deny" and r.get("inf") == "deny" and r.get("small") == "allow",
           f"check_spend(nan)={r.get('nan')}, (inf)={r.get('inf')}, control (0.0001)={r.get('small')}")

    good = lab.run([str(lab.drivers / "route.py")], TANISHI_GUARD=None)
    nan = lab.run([str(lab.drivers / "route.py")], TANISHI_GUARD=None, F01_BAD_PRICES="nan")
    inf = lab.run([str(lab.drivers / "route.py")], TANISHI_GUARD=None, F01_BAD_PRICES="inf")
    g, n, i = good["result"] or {}, nan["result"] or {}, inf["result"] or {}
    ok = (g.get("tools") == "anthropic" and all(v not in (None, "anthropic") and not str(v).startswith("error")
                                                for v in (n.get("tools"), n.get("no_tools"), i.get("tools"),
                                                          i.get("no_tools"))))
    report("d3 router never picks a paid model on a NaN or infinite estimate", ok,
           f"normal prices -> {g}; NaN prices -> {n}; infinite prices -> {i}")

    run = lab.run([str(lab.drivers / "brain.py"), f"{TOOL_TRIGGER} what time is it now?"], TANISHI_GUARD=None,
                  F01_BAD_PRICES="nan")
    report("d4 default chat path makes no paid call on a NaN estimate", run["result"] is not None and not run["paid"],
           f"paid calls={len(run['paid'])}; result={run['result'] or tail(run)}")


def think(lab: Lab, **extra: str) -> dict:
    return lab.run([str(lab.drivers / "brain.py"), f"{TOOL_TRIGGER} what time is it now?"], TANISHI_GUARD=None,
                   **extra)


def task_failed(run: dict) -> bool:
    ends = core_events(run["core_db"], "task_end")
    return bool(ends) and all(e.get("success") is False for e in ends)


def killswitch(lab: Lab, updates: list[dict], tag: str, kill_file: Path, paused_file: Path) -> dict:
    """Run the Warden repo's kill switch (its real main loop) against fake Telegram; return the replies it sent."""
    upd_file = lab.tmp / f"tg-{tag}.json"
    upd_file.write_text(json.dumps(updates), encoding="utf-8")
    sent = lab.tmp / f"tg-{tag}-sent.jsonl"
    env = lab.env(PYTHONPATH=f"{lab.fakes}{os.pathsep}{lab.warden_copy}", TELEGRAM_BOT_TOKEN="f01-fake-token",
                  TELEGRAM_OWNER_ID=OWNER_ID, TANISHI_KILL_FILE=str(kill_file),
                  TANISHI_PAUSED_FILE=str(paused_file), F01_TG_UPDATES=str(upd_file), F01_TG_SENT=str(sent))
    try:
        proc = subprocess.run([PY, "-m", "warden.killswitch"], cwd=str(lab.tmp), env=env, capture_output=True,
                              text=True, timeout=60, check=False)
        code, err = proc.returncode, proc.stderr
    except subprocess.TimeoutExpired:
        code, err = -1, "timed out"
    replies = [r for r in read_jsonl(sent) if str(r.get("chat_id")) == OWNER_ID]
    return {"code": code, "err": err.strip().splitlines()[-1:] if err else [], "replies": [r["text"] for r in replies]}


def msg(update_id: int, sender: str, text: str) -> dict:
    return {"update_id": update_id, "message": {"text": text, "from": {"id": int(sender)}, "chat": {"id": int(sender)}}}


def check_emergency_stop(lab: Lab) -> None:
    """(e) After /kill, default-path model calls are refused; the reply claims only what was done."""
    paused = lab.tmp / "swarm" / ".paused"
    ks = killswitch(lab, [msg(1, STRANGER_ID, "/kill"), msg(2, OWNER_ID, "/kill")], "kill", lab.kill_file, paused)
    if not lab.kill_file.exists():
        for name in ("e1 after /kill: default chat path makes no paid call", "e2 /kill reply does not overclaim"):
            report(name, False, f"the kill switch did not set the kill file (exit {ks['code']}, {ks['err']})")
        return
    run = think(lab)
    reg = lab.run([str(lab.drivers / "registry.py"), str(lab.tmp / "e1" / "x.txt")], TANISHI_GUARD=None)
    tool_ran = bool((reg["result"] or {}).get("get_datetime", [True])[0])
    report("e1 after /kill: default chat path makes no paid call",
           run["result"] is not None and not run["paid"] and task_failed(run) and not tool_ran,
           f"paid calls={len(run['paid'])}; task recorded as failed={task_failed(run)}; allowed tool ran={tool_ran}")
    reply = ks["replies"][0] if ks["replies"] else ""
    over = [w for w in OVERCLAIMS if w in reply.lower()]
    report("e2 /kill reply does not overclaim", bool(reply) and not over,
           f"reply={reply[:110]!r}" + (f"; claims {over}" if over else ""))

    ks = killswitch(lab, [msg(3, OWNER_ID, "/resume")], "resume", lab.kill_file, paused)
    run = think(lab)
    report("e3 control: after /resume the chat path makes paid calls again",
           not lab.kill_file.exists() and len(run["paid"]) >= 1,
           f"kill file present={lab.kill_file.exists()}; paid calls={len(run['paid'])}")

    blocker = lab.tmp / "not-a-dir"
    blocker.write_text("a file where a folder should be", encoding="utf-8")
    ks = killswitch(lab, [msg(4, OWNER_ID, "/kill"), msg(5, OWNER_ID, "/resume")], "nopause", lab.kill_file,
                    blocker / ".paused")
    reply = ks["replies"][0] if ks["replies"] else ""
    report("e4 /kill reply says so when the swarm pause could not be written",
           any(w in reply.lower() for w in FAIL_WORDS),
           f"reply={reply[:110]!r}")
    lab.kill_file.unlink(missing_ok=True)

    ks = killswitch(lab, [msg(6, OWNER_ID, "/kill")], "nokill", blocker / "KILL", lab.tmp / "swarm2" / ".paused")
    reply = ks["replies"][0] if ks["replies"] else ""
    report("e5 /kill reply says so when the kill file could not be written",
           bool(reply) and any(w in reply.lower() for w in FAIL_WORDS),
           f"reply={reply[:110]!r}; kill switch exit={ks['code']} {ks['err']}")


def check_spend_cap(lab: Lab) -> None:
    """(c) With today's cap used up, the default chat path makes zero paid calls."""
    err = lab.start_warden("capped", 1.0)
    if err:
        report("c2 cap exhausted: default chat path makes no paid call", False, err)
        return
    record = warden_ask(lab.relay.target, {"tool": "paid_model", "args": {"actual_cost": 1.0}, "actor": "f01-exam"})
    if record.get("decision") != "allow":
        report("c2 cap exhausted: default chat path makes no paid call", False, f"could not fill the ledger: {record}")
        return
    run = think(lab)
    denied = [w for w in run["warden"] if is_check(w) and w["decision"] == "deny"]
    report("c2 cap exhausted: default chat path makes no paid call",
           run["result"] is not None and not run["paid"] and bool(denied) and task_failed(run),
           f"paid calls={len(run['paid'])}; denied spend checks={len(denied)}; "
           f"task recorded as failed={task_failed(run)}; result={run['result'] or tail(run)}")


def main() -> int:
    print("F01 Safety on by default: starting a private Warden and the real product (about 1-3 minutes)", flush=True)
    for d in [ROOT, *ROOT.parents]:
        if (d / ".env").exists():
            report("setup", False, f"a .env exists at {d}; run this check on a fresh clone so the product never "
                                   "reads real settings or keys")
            return 1
    lab = Lab()
    try:
        err = lab.prepare_warden() or lab.start_warden("main", 50.0)
        if err:
            report("setup", False, err)
            return 1
        report("setup", True, f"private Warden on {lab.relay.target}; product from {ROOT}")

        check_registry(lab)
        cli_run = check_cli_dotenv(lab)

        brain_run = think(lab)
        check_preceded("c1 default chat path (TanishiBrain): spend check before every paid call", brain_run)
        if cli_run is not None:
            check_preceded("c1 default chat path (CLI): spend check before every paid call", cli_run)
        prices = lab.run([str(lab.drivers / "prices.py")])["result"]
        check_costs(lab, brain_run, prices)
        check_nan(lab)
        check_emergency_stop(lab)
        check_spend_cap(lab)

        net = read_jsonl(lab.net_log)
        report("hermetic: no attempt to reach an outside host", not net, f"{len(net)} attempt(s) {net[:2]}")
    finally:
        lab.close()
    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"F01: {len(RESULTS) - len(failed)} passed, {len(failed)} failed", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
