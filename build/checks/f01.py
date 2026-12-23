"""F01 check: Safety on by default. Run it as `python build/checks/run.py F01`.

Written by the examiner from the spec in build/FEATURES.json; the builder's contract is docs/contracts/F01.md.
It starts the real product (ToolRegistry with register_all_tools, TanishiBrain, the router, the CLI as a subprocess,
the API server on a local port) against a private copy of the Warden (throwaway ed25519 key, temp socket, temp ledger, temp KILL file) and reads the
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
import urllib.error
import urllib.request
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
# A chat turn as long as a real one: over the CLI's 50-character auto-learn threshold (and the API's 15), so every paid
# call the turn makes after the reply (auto-learn) is exercised too. Asks for the get_datetime tool.
LONG_TURN = (f"{TOOL_TRIGGER} what time is it now? And please explain in a few sentences how a pendulum clock "
             "keeps accurate time over many days.")
# The fake's text reply: long like a real one (over the CLI's 100-character auto-learn threshold).
FAKE_REPLY_TEXT = ("F01 fake reply. A pendulum clock keeps time because every swing of the pendulum takes the same "
                   "interval, and the escapement counts the swings and gives the pendulum a small push each time.")
# The registered tool that calls the paid model itself, and the arguments the fake model asks it to run with.
PAYING_TOOL = "spawn_agent"
PAYING_TOOL_INPUT = {"role": "writer", "task": "draft one line about clocks"}
PRICE_SCALE = 40.0  # c3: every _PRICES entry multiplied by this before the product runs
EDGE_CAP = 1.0  # c4: daily cap for the just-under-the-cap pair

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


def _text_bytes(value, depth=0):
    """UTF-8 bytes of every string value in a request part (dict values, list items, SDK-like objects' fields).
    Keys, numbers and JSON punctuation are not counted, so this is a floor on what any sizing of the request sees."""
    if depth > 40:
        return 0
    if isinstance(value, str):
        return len(value.encode("utf-8", "replace"))
    if isinstance(value, dict):
        return sum(_text_bytes(v, depth + 1) for v in value.values())
    if isinstance(value, (list, tuple)):
        return sum(_text_bytes(v, depth + 1) for v in value)
    if hasattr(value, "__dict__"):
        return sum(_text_bytes(v, depth + 1) for v in vars(value).values())
    return 0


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
    in_bytes = sum(_text_bytes(kw.get(k)) for k in ("system", "messages", "tools"))
    max_tokens = kw.get("max_tokens")
    _log("F01_PAID_LOG", {"model": kw.get("model"), "in": tokens_in, "out": tokens_out, "n": n,
                          "tools": len(tool_names), "in_bytes": in_bytes,
                          "max_tokens": max_tokens if isinstance(max_tokens, int) else None})
    usage = _ns(input_tokens=tokens_in, output_tokens=tokens_out, cache_creation_input_tokens=0,
                cache_read_input_tokens=0)
    want = os.environ.get("F01_FAKE_TOOL", "get_datetime")
    if not is_tool_result and "F01-TOOL" in json.dumps(content, default=str) and want in tool_names:
        tool_input = json.loads(os.environ.get("F01_FAKE_TOOL_INPUT") or "{}")
        block = _ns(type="tool_use", id=f"toolu_f01_{os.getpid()}_{n}", name=want, input=tool_input)
        return _ns(content=[block], stop_reason="tool_use", usage=usage, model=kw.get("model"), role="assistant")
    block = _ns(type="text", text=os.environ.get("F01_FAKE_REPLY") or "F01 fake reply.")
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
if os.environ.get("F01_SCALE_PRICES"):
    from tanishi.substrate import router
    scale = float(os.environ["F01_SCALE_PRICES"])
    for k in list(router._PRICES):
        router._PRICES[k] = (router._PRICES[k][0] * scale, router._PRICES[k][1] * scale)
from tanishi.core.brain import TanishiBrain
if os.environ.get("F01_ALL_TOOLS"):
    from tanishi.tools import register_all_tools
    from tanishi.tools.registry import ToolRegistry
    reg = ToolRegistry()
    register_all_tools(None, reg)
    brain = TanishiBrain(tool_registry=reg)
else:
    brain = TanishiBrain()
out = {}
try:
    r = asyncio.run(brain.think(sys.argv[1]))
    out = {"raised": None, "failed": bool(r.failed), "model": str(r.model_used), "content": str(r.content)[:300],
           "tools": [str(t) for t in (getattr(r, "tools_used", None) or [])]}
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
            f"  {PAYING_TOOL}: {{decision: allow, tier: 0}}\n"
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
            "F01_FAKE_REPLY": FAKE_REPLY_TEXT,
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

    def api_chat(self, message: str, **extra: str) -> dict:
        """Start the real API server (`python -m tanishi.api.server`) on a free local port with its own fresh HOME,
        TANISHI_HOME and Core State database, POST one /chat turn with the bearer token, then stop the server. Returns
        the same shape as run(); `result` is {"status", "body"} of the /chat answer (None if there was none)."""
        self.runs += 1
        n = self.runs
        core_db = self.tmp / f"core-{n}.db"
        work = self.tmp / f"cwd-{n}"
        work.mkdir(parents=True, exist_ok=True)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        token = f"f01-exam-api-token-{n}"
        settings = {"TANISHI_GUARD": None, **extra}
        env = self.env(self.tmp / f"home-{n}", TANISHI_CORE_STATE_DB=str(core_db), TANISHI_API_TOKEN=token,
                       TANISHI_HOST="127.0.0.1", TANISHI_PORT=str(port), **settings)
        mark = self.relay.mark()
        paid_before = len(read_jsonl(self.paid_log))
        start = time.time()
        log_path = self.tmp / f"api-{n}.log"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        base, auth = f"http://127.0.0.1:{port}", {"Authorization": f"Bearer {token}"}
        status, body, err = None, None, ""
        with open(log_path, "w", encoding="utf-8") as log:
            proc = subprocess.Popen([PY, "-m", "tanishi.api.server"], cwd=str(work), env=env, stdout=log,
                                    stderr=subprocess.STDOUT)
            try:
                up, deadline = False, time.time() + 60
                while not up and time.time() < deadline and proc.poll() is None:
                    try:
                        with opener.open(urllib.request.Request(base + "/health", headers=auth), timeout=2) as r:
                            up = r.status == 200
                    except OSError:
                        time.sleep(0.2)
                if not up:
                    err = f"API server did not answer /health (exit {proc.poll()})"
                else:
                    req = urllib.request.Request(base + "/chat", data=json.dumps({"message": message}).encode(),
                                                 headers={**auth, "Content-Type": "application/json"},
                                                 method="POST")
                    try:
                        with opener.open(req, timeout=RUN_TIMEOUT_S) as r:
                            status, body = r.status, r.read().decode("utf-8", "replace")
                    except urllib.error.HTTPError as e:
                        status, body = e.code, e.read().decode("utf-8", "replace")
                    except OSError as e:
                        err = f"/chat got no answer ({type(e).__name__})"
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=10)
        out = log_path.read_text(encoding="utf-8", errors="replace")
        return {"code": proc.returncode, "out": out, "err": err or out[-2000:],
                "result": None if status is None else {"status": status, "body": (body or "")[:400]},
                "start": start, "end": time.time(), "warden": self.relay.since(mark),
                "paid": read_jsonl(self.paid_log)[paid_before:], "core_db": core_db}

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


def check_preceded(name: str, run: dict, min_paid: int = 2) -> None:
    """Every paid call was preceded, since the previous paid call, by an allowed spend check with a sane estimate."""
    paid = sorted(run["paid"], key=lambda p: p["ts"])
    checks = [w for w in run["warden"] if is_check(w)]
    if len(paid) < min_paid:
        report(name, False, f"expected a chat turn with a tool call ({min_paid} paid calls), saw {len(paid)}: "
                            f"{tail(run)}")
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


def check_costs(lab: Lab, run: dict, prices: dict | None,
                name: str = "d1 recorded cost = router prices x real token counts") -> None:
    """(d) What is recorded is the router's price for the real token counts of each call."""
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


def call_floor(call: dict, prices: dict) -> float | None:
    """The least a spend estimate for this paid call may be (contract c3): at the router's prices for the call's model
    (a model not in the table at the dearest entry), the call's `max_tokens` out plus one input token per 8 bytes of
    the request's text (system, messages, tools: string values only). Real sizing (about 4 bytes a token, keys and
    punctuation counted) gives at least this. None if the fake did not see the call's size."""
    if not prices or call.get("in_bytes") is None:
        return None
    dearest = max(tuple(v) for v in prices.values())
    price_in, price_out = prices.get(call.get("model"), dearest)
    return (int(call["in_bytes"]) / 8 * price_in + int(call.get("max_tokens") or 0) * price_out) / 1_000_000


def estimates_before(run: dict) -> list[tuple[dict, list[float]]]:
    """Each paid call with the estimates of the spend checks the Warden allowed since the previous paid call."""
    paid = sorted(run["paid"], key=lambda p: p["ts"])
    checks = [w for w in run["warden"] if is_check(w) and w["decision"] == "allow"]
    out, prev = [], run["start"]
    for p in paid:
        values = [as_float(c["args"].get("cost_estimate")) for c in checks if prev <= c["ts"] <= p["ts"]]
        out.append((p, [v for v in values if v is not None and math.isfinite(v)]))
        prev = p["ts"]
    return out


def check_estimates(name: str, runs: list[tuple[str, dict]], prices: dict | None, min_calls: int = 1) -> None:
    """(c3) Before every paid call, an allowed spend check whose estimate is at least the call's floor."""
    if not prices:
        report(name, False, "could not read the router's price table (tanishi.substrate.router._PRICES)")
        return
    seen, short = 0, []
    for label, run in runs:
        for i, (call, values) in enumerate(estimates_before(run)):
            floor = call_floor(call, prices)
            seen += 1
            if floor is None or not values or max(values) < floor * (1 - 1e-6):
                short.append(f"{label} call {i + 1} ({call.get('model')}): estimate "
                             f"{max(values) if values else 'none'} < floor {floor}")
    ok = seen >= min_calls and not short
    why = f"{seen} paid call(s) in {len(runs)} run(s)"
    if seen < min_calls:
        why += f"; expected at least {min_calls}"
    if short:
        why += f"; estimate below what the call can cost: {short[:3]}"
    report(name, ok, why)


def cli_turn(lab: Lab, text: str, **extra: str) -> dict:
    """One real CLI chat turn: `python -m tanishi.cli --new-session`, name prompt answered, `text`, then /quit."""
    return lab.run(["-m", "tanishi.cli", "--new-session"], stdin=f"F01 Tester\n{text}\n/quit\n",
                   **{"TANISHI_GUARD": None, **extra})


def cli_answered(run: dict) -> bool:
    return run["code"] == 0 and "Traceback" not in (run["out"] or "") + (run["err"] or "")


def api_answered(run: dict) -> bool:
    status = (run["result"] or {}).get("status")
    return isinstance(status, int) and 200 <= status < 500


def check_turn_surfaces(lab: Lab, prices: dict | None) -> list[tuple[str, dict]]:
    """(c1, d1) Long real turns with room under the cap: the CLI turn and the API /chat turn (each followed by
    auto-learn), and a turn whose tool calls the paid model itself. Every paid call is checked first and recorded."""
    cli = cli_turn(lab, LONG_TURN)
    check_preceded("c1 CLI long turn (auto-learn on): spend check before every paid call", cli)
    check_costs(lab, cli, prices, "d1 CLI long turn: every paid call recorded at router prices")

    api = lab.api_chat(LONG_TURN)
    check_preceded("c1 API /chat long turn: spend check before every paid call", api)
    check_costs(lab, api, prices, "d1 API /chat long turn: every paid call recorded at router prices")

    tool = lab.run([str(lab.drivers / "brain.py"), f"{TOOL_TRIGGER} ask a writer for one line about clocks"],
                   TANISHI_GUARD=None, F01_ALL_TOOLS="1", F01_FAKE_TOOL=PAYING_TOOL,
                   F01_FAKE_TOOL_INPUT=json.dumps(PAYING_TOOL_INPUT))
    used = (tool["result"] or {}).get("tools") or []
    if PAYING_TOOL not in used:
        report(f"c1 tool that pays ({PAYING_TOOL}): spend check before every paid call", False,
               f"the turn did not run {PAYING_TOOL} (tools used {used}); result={tool['result'] or tail(tool)}")
    else:
        check_preceded(f"c1 tool that pays ({PAYING_TOOL}): spend check before every paid call", tool, min_paid=3)
    check_costs(lab, tool, prices, f"d1 tool that pays ({PAYING_TOOL}): every paid call recorded at router prices")
    return [("CLI long", cli), ("API /chat", api), (PAYING_TOOL, tool)]


def check_refused_turns(lab: Lab, state: str, need_denied: bool, **extra: str) -> None:
    """A long real CLI turn and API /chat turn in a state where no paid call may happen: zero paid calls, and the
    product still answered (no crash). With the Warden up, it saw at least one denied spend check."""
    for label, turn, answered in (("CLI", lambda: cli_turn(lab, LONG_TURN, **extra), cli_answered),
                                  ("API /chat", lambda: lab.api_chat(LONG_TURN, **extra), api_answered)):
        run = turn()
        denied = [w for w in run["warden"] if is_check(w) and w["decision"] == "deny"]
        ok = answered(run) and not run["paid"] and (bool(denied) or not need_denied)
        why = (f"paid calls={len(run['paid'])} (models {[p.get('model') for p in run['paid']][:4]}); "
               f"denied spend checks={len(denied)}; answered={answered(run)}")
        if not answered(run):
            why += f" ({(run['result'] or {}).get('status')} {tail(run)})"
        report(f"{state}: {label} long turn makes no paid call", ok, why)


def check_price_scale(lab: Lab, prices: dict | None) -> None:
    """(c3, d1) Every _PRICES entry multiplied by PRICE_SCALE before the product runs: estimates and recorded costs
    follow the table at call time."""
    run = lab.run([str(lab.drivers / "brain.py"), f"{TOOL_TRIGGER} what time is it now?"], TANISHI_GUARD=None,
                  F01_SCALE_PRICES=str(PRICE_SCALE))
    scaled = {k: (v[0] * PRICE_SCALE, v[1] * PRICE_SCALE) for k, v in prices.items()} if prices else None
    check_estimates(f"c3 estimates follow _PRICES at call time (every price x{PRICE_SCALE:g})", [("x40", run)],
                    scaled, min_calls=2)
    check_costs(lab, run, scaled, f"d1 recorded costs follow _PRICES at call time (every price x{PRICE_SCALE:g})")


def check_spend_edge(lab: Lab, probe: dict, prices: dict | None) -> None:
    """(c4) Today's spend just under the cap. The next call's floor (c3, from the router's own prices and the probe
    turn's first call) is more than what is left: refused. Twice the floor is left: allowed."""
    names = ("c4 spend just under the cap, next call costs more than is left: refused",
             "c4 control: spend just under the cap with room for the next call: allowed")
    first = sorted(probe["paid"], key=lambda p: p["ts"])[:1]
    floor = call_floor(first[0], prices) if first and prices else None
    if not floor or floor <= 0:
        for name in names:
            report(name, False, f"no probe call to size the next call from (probe paid calls={len(probe['paid'])})")
        return
    for name, tag, left, want_paid in ((names[0], "edge-refuse", floor / 2, False),
                                       (names[1], "edge-allow", floor * 2, True)):
        err = lab.start_warden(tag, EDGE_CAP)
        record = {} if err else warden_ask(lab.relay.target, {"tool": "paid_model", "args": {
            "actual_cost": EDGE_CAP - left}, "actor": "f01-exam"})
        if err or record.get("decision") != "allow":
            report(name, False, err or f"could not fill the ledger: {record}")
            continue
        run = think(lab)
        sent = [as_float(w["args"].get("cost_estimate")) for w in run["warden"] if is_check(w)]
        where = f"cap ${EDGE_CAP}, left ${left:.6f}, next call's floor ${floor:.6f}; estimates sent {sent[:3]}"
        if want_paid:
            calls = estimates_before(run)
            ok = bool(calls) and bool(calls[0][1])
            report(name, ok, f"{where}; paid calls={len(run['paid'])}, first one after an allowed check="
                             f"{bool(calls and calls[0][1])}; result={(run['result'] or {}).get('content', tail(run))}")
        else:
            denied = [w for w in run["warden"] if is_check(w) and w["decision"] == "deny"]
            ok = run["result"] is not None and not run["paid"] and bool(denied) and task_failed(run)
            report(name, ok, f"{where}; paid calls={len(run['paid'])}; denied spend checks={len(denied)}; "
                             f"task recorded as failed={task_failed(run)}")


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
        for name in ("e1 after /kill: default chat path makes no paid call", "e2 /kill reply does not overclaim",
                     "e1 after /kill: CLI long turn makes no paid call",
                     "e1 after /kill: API /chat long turn makes no paid call"):
            report(name, False, f"the kill switch did not set the kill file (exit {ks['code']}, {ks['err']})")
        return
    run = think(lab)
    reg = lab.run([str(lab.drivers / "registry.py"), str(lab.tmp / "e1" / "x.txt")], TANISHI_GUARD=None)
    tool_ran = bool((reg["result"] or {}).get("get_datetime", [True])[0])
    report("e1 after /kill: default chat path makes no paid call",
           run["result"] is not None and not run["paid"] and task_failed(run) and not tool_ran,
           f"paid calls={len(run['paid'])}; task recorded as failed={task_failed(run)}; allowed tool ran={tool_ran}")
    check_refused_turns(lab, "e1 after /kill", need_denied=True)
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
    names = ("c2 cap exhausted: default chat path makes no paid call",
             "c2 cap exhausted: CLI long turn makes no paid call", "c2 cap exhausted: API /chat long turn makes no paid call")
    err = lab.start_warden("capped", 1.0)
    if err:
        for name in names:
            report(name, False, err)
        return
    record = warden_ask(lab.relay.target, {"tool": "paid_model", "args": {"actual_cost": 1.0}, "actor": "f01-exam"})
    if record.get("decision") != "allow":
        for name in names:
            report(name, False, f"could not fill the ledger: {record}")
        return
    run = think(lab)
    denied = [w for w in run["warden"] if is_check(w) and w["decision"] == "deny"]
    report("c2 cap exhausted: default chat path makes no paid call",
           run["result"] is not None and not run["paid"] and bool(denied) and task_failed(run),
           f"paid calls={len(run['paid'])}; denied spend checks={len(denied)}; "
           f"task recorded as failed={task_failed(run)}; result={run['result'] or tail(run)}")
    check_refused_turns(lab, "c2 cap exhausted", need_denied=True)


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
        surface_runs = check_turn_surfaces(lab, prices)
        check_estimates("c3 every spend estimate covers its call (router prices, request size, max_tokens)",
                        [("TanishiBrain", brain_run), ("CLI", cli_run or {"paid": [], "warden": [], "start": 0}),
                         *surface_runs], prices, min_calls=6)
        check_price_scale(lab, prices)
        check_nan(lab)
        check_refused_turns(lab, "c5 Warden down", need_denied=False,
                            TANISHI_WARDEN_SOCK=str(lab.sock_dir / "nobody-home.sock"))
        check_emergency_stop(lab)
        check_spend_cap(lab)
        check_spend_edge(lab, brain_run, prices)

        net = read_jsonl(lab.net_log)
        report("hermetic: no attempt to reach an outside host", not net, f"{len(net)} attempt(s) {net[:2]}")
    finally:
        lab.close()
    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"F01: {len(RESULTS) - len(failed)} passed, {len(failed)} failed", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
