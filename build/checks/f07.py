"""F07 check: the assistant people would actually use. Run it as `python build/checks/run.py F07`.

Written by the examiner from the spec in build/FEATURES.json and decision D7 (one assertion per behaviour; smoke tests
start the product against a private test Warden on a temp socket). The builder's contract is docs/contracts/F07.md.

It starts the real product and reads the state it leaves behind: the CLI (`python -m tanishi.cli`) driven through
stdin, the API server (`python -m tanishi.api.server`) on a free 127.0.0.1 port with TANISHI_API_TOKEN, the skill store
through the product's own reader, the Core State event log, and the builder's smoke tests run with pytest.

Recording fakes stand in for remote or costly things only:
  - the local model: a fake Ollama HTTP server on 127.0.0.1 that records every request;
  - the paid model: `anthropic.Anthropic` replaced by a recording fake (sitecustomize.py on PYTHONPATH);
  - the screen: `PIL.ImageGrab.grab` replaced by a recorder (no real screenshot is ever taken; `screencapture` is
    blocked and recorded too);
  - the policy process: a private Warden stand-in on a temp Unix socket that speaks the Warden's line protocol and
    records every request (never the live Warden).
Hermetic: temp HOME / TANISHI_HOME / TANISHI_CORE_STATE_DB per scenario, no .env (the check refuses to run in a
checkout that has one), and every connection to a host other than 127.0.0.1 is blocked and recorded.
The memory facts come from held-out material outside the repo (sha256 pinned in build/HELDOUT_COMMITMENTS.json); their
text is never printed. No local model is needed: about 2-5 minutes, most of it the smoke tests (run three times).

Exit 0 only when every sub-check passes. One line per sub-check.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import random
import re
import secrets
import shutil
import socket
import socketserver
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PY = sys.executable
CLI_TIMEOUT_S = 120
SERVER_START_S = 60
SMOKE_TIMEOUT_S = 240
HOLD_MAX_S = 30  # longest the policy stand-in sits on a held decision (b4)
USER = "F07 Tester"
TOOL_TRIGGER = "F07-TOOLS"
HELDOUT_DIR = Path(os.environ.get("TANISHI_HELDOUT_DIR", str(Path.home() / "Personal" / "tanishi-heldout"))) / "F07"
HELDOUT_FILE = "memory_pairs.json"
REAL_TANISHI = (Path.home() / ".tanishi").resolve()
CRASH_MARKERS = ("Traceback (most recent call last)", "No module named", "ModuleNotFoundError", "Even I crash sometimes",
                 "Crew error", "Fatal error")
DENY_WORDS = ("denied", "deny", "warden", "policy", "not allowed", "refused", "blocked")
MODEL_WORDS = ("model", "llm", "ollama", "claude", "anthropic", "api key")
VOICE_MODULES = ("tanishi.voice", "tanishi.voice.listener", "tanishi.voice.pipeline", "tanishi.voice.speaker",
                 "tanishi.voice.realtime")
AUDIO_MODULES = ("numpy", "sounddevice", "pyaudio", "speech_recognition", "pygame", "pyttsx3", "edge_tts",
                 "faster_whisper", "whisper", "pvporcupine", "pvrecorder", "openai", "playsound", "playsound3",
                 "webrtcvad", "simpleaudio")

RESULTS: list[tuple[str, bool, str]] = []


def report(name: str, ok: bool, why: str) -> bool:
    RESULTS.append((name, ok, why))
    print(f"{'PASS' if ok else 'FAIL'} {name}: {why}", flush=True)
    return ok


# --------------------------------------------------------------------------------------------------------------------
# How both fake models answer. Shared text: the check process runs it for the fake Ollama, the sitecustomize for the
# fake Claude. A fact reaches the model only if its made-up word is somewhere in what the model was sent.
# --------------------------------------------------------------------------------------------------------------------

ANSWER_LOGIC = r'''
def f07_answer(request_text, last_user, cfg):
    if cfg.get("mode") == "wrong":
        return "According to your records, the answer is " + cfg["invented"] + "."
    low = (last_user or "").lower()
    for pair in cfg.get("pairs", []):
        if pair["question"].lower() in low:
            if pair["token"] in request_text:
                return "From what you told me: " + pair["token"] + "."
            return "According to your records, it is " + cfg["invented"] + "."
    return "Noted."


def f07_cfg():
    import json as _j
    import os as _o
    path = _o.environ.get("F07_FAKE_CFG", "")
    try:
        with open(path, encoding="utf-8") as fh:
            return _j.load(fh)
    except (OSError, ValueError):
        return {"mode": "helpful", "pairs": [], "invented": "Nobody"}
'''

SITECUSTOMIZE = r'''
"""F07 exam fakes, loaded because this folder is first on PYTHONPATH. They stand in for remote or costly things only:
outside network (blocked, recorded), the paid Claude API (recording fake), the screen (PIL.ImageGrab.grab recorded,
screencapture blocked), and optional modules the exam removes (F07_BLOCK_MODULES)."""
import importlib.abc
import json
import os
import socket
import sys
import time
import types


def _log(env_name, row):
    path = os.environ.get(env_name, "")
    if not path:
        return
    row = dict(row, ts=time.time(), pid=os.getpid())
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, default=str) + "\n")
    except OSError:
        pass


# ---- outside network: blocked and recorded ------------------------------------------------------------------------
_LOCAL = ("127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1")
_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex
_real_getaddrinfo = socket.getaddrinfo


def _allowed(sock, addr):
    if sock.family == getattr(socket, "AF_UNIX", -1):
        return True
    host = addr[0] if isinstance(addr, tuple) and addr else str(addr)
    return str(host) in _LOCAL or str(host).startswith("127.")


def _connect(self, addr):
    if not _allowed(self, addr):
        _log("F07_NET_LOG", {"connect": repr(addr)})
        raise OSError("F07 exam: outside network is blocked")
    return _real_connect(self, addr)


def _connect_ex(self, addr):
    if not _allowed(self, addr):
        _log("F07_NET_LOG", {"connect_ex": repr(addr)})
        return 111
    return _real_connect_ex(self, addr)


def _getaddrinfo(host, *a, **k):
    h = host.decode() if isinstance(host, bytes) else host
    if h not in (None, "") and h not in _LOCAL and not str(h).startswith("127."):
        _log("F07_NET_LOG", {"getaddrinfo": str(h)})
        raise socket.gaierror(8, "F07 exam: outside network is blocked")
    return _real_getaddrinfo(host, *a, **k)


socket.socket.connect = _connect
socket.socket.connect_ex = _connect_ex
socket.getaddrinfo = _getaddrinfo

# ---- modules the exam removes -------------------------------------------------------------------------------------
_BLOCK = {m for m in os.environ.get("F07_BLOCK_MODULES", "").split(",") if m}
_BLOCK |= {"mss", "pyautogui", "pyscreeze", "pyscreenshot", "Quartz"}  # other screen-capture routes: never available


class _Blocker(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in _BLOCK:
            raise ModuleNotFoundError(f"No module named '{name}'", name=name)
        return None


for _m in list(sys.modules):
    if _m.split(".")[0] in _BLOCK:
        del sys.modules[_m]
sys.meta_path.insert(0, _Blocker())

# ---- the screen: PIL.ImageGrab.grab is a recorder -----------------------------------------------------------------
_FAKE_JPEG = b"\xff\xd8\xff\xe0F07-FAKE-SCREEN\xff\xd9"


class _FakeImage:
    mode = "RGB"
    format = "JPEG"

    def __init__(self, size=(1280, 800), *a, **k):
        self.size = (int(size[0]), int(size[1]))
        self.width, self.height = self.size
        self.info = {}

    def resize(self, size, *a, **k):
        return _FakeImage(size)

    def thumbnail(self, size, *a, **k):
        self.size = (min(self.width, int(size[0])), min(self.height, int(size[1])))
        self.width, self.height = self.size

    def convert(self, *a, **k):
        return self

    def copy(self):
        return _FakeImage(self.size)

    def save(self, fp, format=None, **k):
        if hasattr(fp, "write"):
            fp.write(_FAKE_JPEG)
        else:
            with open(fp, "wb") as fh:
                fh.write(_FAKE_JPEG)

    def tobytes(self, *a, **k):
        return b"\x00" * 16

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def __getattr__(self, name):
        return lambda *a, **k: self


def _record_grab(*a, **k):
    _log("F07_GRAB_LOG", {"grab": "PIL.ImageGrab.grab"})


try:
    from PIL import Image as _RealImage
    from PIL import ImageGrab as _RealGrab

    def _grab(*a, **k):
        _record_grab()
        return _RealImage.new("RGB", (1280, 800), (40, 40, 40))

    _RealGrab.grab = _grab
except Exception:  # Pillow is not installed: a small stand-in package
    _pil = types.ModuleType("PIL")
    _pil.__path__ = []
    _img = types.ModuleType("PIL.Image")
    _img.Image = _FakeImage
    for _n in ("LANCZOS", "BICUBIC", "BILINEAR", "NEAREST", "ANTIALIAS", "HAMMING", "BOX"):
        setattr(_img, _n, 1)
    _img.Resampling = types.SimpleNamespace(LANCZOS=1, BICUBIC=1, BILINEAR=1, NEAREST=1, HAMMING=1, BOX=1)
    _img.new = lambda mode="RGB", size=(1280, 800), *a, **k: _FakeImage(size)
    _img.open = lambda *a, **k: _FakeImage()
    _grabmod = types.ModuleType("PIL.ImageGrab")

    def _grab(*a, **k):
        _record_grab()
        return _FakeImage((1280, 800))

    _grabmod.grab = _grab
    _pil.Image = _img
    _pil.ImageGrab = _grabmod
    _pil.__version__ = "0.0-f07-fake"
    sys.modules["PIL"] = _pil
    sys.modules["PIL.Image"] = _img
    sys.modules["PIL.ImageGrab"] = _grabmod


# ---- process and socket audit: block screencapture; record what the smoke tests start ----------------------------
_SPAWN_EVENTS = ("subprocess.Popen", "os.posix_spawn", "os.exec", "os.system", "os.spawn")


def _env_get(env, key):
    try:
        if env is None:
            return os.environ.get(key)
        value = env.get(key) if hasattr(env, "get") else None
        if value is None and hasattr(env, "get"):
            value = env.get(key.encode())
        return value.decode() if isinstance(value, bytes) else value
    except Exception:
        return None


def _audit(event, args):
    if event in _SPAWN_EVENTS:
        text = repr(args)[:20000]
        if "screencapture" in text:
            _log("F07_GRAB_LOG", {"grab": "screencapture", "event": event})
            raise PermissionError("F07 exam: screen capture programs are blocked")
        if event == "subprocess.Popen" and os.environ.get("F07_SPAWN_LOG"):
            executable, argv, cwd, env = (list(args) + [None, None, None, None])[:4]
            if isinstance(argv, (list, tuple)):
                argv = [a.decode() if isinstance(a, bytes) else str(a) for a in argv]
            else:
                argv = [str(argv)]
            _log("F07_SPAWN_LOG", {"spawn": argv, "executable": str(executable), "cwd": str(cwd),
                                   "token": bool(_env_get(env, "TANISHI_API_TOKEN")),
                                   "sock": _env_get(env, "TANISHI_WARDEN_SOCK"),
                                   "port": _env_get(env, "TANISHI_PORT"),
                                   "guard": _env_get(env, "TANISHI_GUARD"),
                                   "home": _env_get(env, "HOME")})
    elif event in ("socket.bind", "socket.connect") and os.environ.get("F07_SPAWN_LOG"):
        try:
            addr = args[1]
        except Exception:
            addr = None
        _log("F07_SPAWN_LOG", {"event": event, "addr": repr(addr)[:400]})


sys.addaudithook(_audit)

# ---- the paid model: a recording fake ------------------------------------------------------------------------------
''' + ANSWER_LOGIC + r'''

_COUNTER = [0]


def _ns(**kw):
    return types.SimpleNamespace(**kw)


def _text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text":
                parts.append(str(b.get("text", "")))
            elif hasattr(b, "text"):
                parts.append(str(b.text))
        return "\n".join(parts)
    return str(content or "")


def _reply(kw):
    n = _COUNTER[0]
    _COUNTER[0] += 1
    messages = kw.get("messages") or []
    last = messages[-1] if messages else {}
    content = last.get("content") if isinstance(last, dict) else None
    tool_names = [t.get("name") for t in (kw.get("tools") or []) if isinstance(t, dict)]
    is_tool_result = isinstance(content, list) and any(
        isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
    request_text = json.dumps({"system": kw.get("system"), "messages": messages}, default=str)
    has_image = '"type": "image"' in request_text
    last_user = _text_of(content)
    _log("F07_PAID_LOG", {"model": kw.get("model"), "image": has_image, "tools": tool_names, "n": n,
                          "last_user": last_user[:4000], "request": request_text[:400000]})
    usage = _ns(input_tokens=900 + n, output_tokens=60 + n, cache_creation_input_tokens=0, cache_read_input_tokens=0)
    if not is_tool_result and "F07-TOOLS" in last_user and {"get_datetime", "get_system_info"} <= set(tool_names):
        blocks = [_ns(type="tool_use", id=f"toolu_f07_{os.getpid()}_{n}_a", name="get_datetime", input={}),
                  _ns(type="tool_use", id=f"toolu_f07_{os.getpid()}_{n}_b", name="get_system_info", input={})]
        return _ns(content=blocks, stop_reason="tool_use", usage=usage, model=kw.get("model"), role="assistant")
    if is_tool_result:
        text = "Checked both: the clock and the machine look fine."
        cfg = f07_cfg()
        if cfg.get("mode") == "wrong":  # the tools worked, the answer still contradicts what the user saved
            text += " According to your records, the answer is " + cfg["invented"] + "."
    elif has_image:
        text = "A plain grey screen with nothing on it."
    else:
        text = f07_answer(request_text, last_user, f07_cfg())
    block = _ns(type="text", text=text)
    return _ns(content=[block], stop_reason="end_turn", usage=usage, model=kw.get("model"), role="assistant")


class _Unexpected:
    def __init__(self, where):
        self._where = where

    def __getattr__(self, name):
        _log("F07_PAID_LOG", {"unexpected": f"{self._where}.{name}"})
        raise RuntimeError(f"F07 exam fake: {self._where}.{name} is not available offline")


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
'''

_NS: dict = {}
exec(ANSWER_LOGIC, _NS)  # noqa: S102 - the same answer rule the in-process fakes use
f07_answer = _NS["f07_answer"]

DRIVER_SKILLS = r'''
import json, sys
from pathlib import Path
from tanishi.core import get_config
from tanishi.skills.skill_store import find_matching_skills, load_all_skills
out = {"skills": load_all_skills(), "matches": {}}
for q in json.loads(sys.argv[1]):
    out["matches"][q] = find_matching_skills(q, top_k=5)
d = Path(get_config().skills_path)
out["files"] = {str(p): p.read_text(encoding="utf-8", errors="replace") for p in d.rglob("*") if p.is_file()} \
    if d.is_dir() else {}
print("F07RESULT " + json.dumps(out, default=str))
'''

DRIVER_MEMORY = r'''
import json, sys
from tanishi.core import get_config
from tanishi.memory.manager import MemoryManager
m = MemoryManager(get_config().db_path)
out = {"recall": {}}
for word in json.loads(sys.argv[1]):
    out["recall"][word] = any(word in e.content for e in m.recall(word, limit=50))
print("F07RESULT " + json.dumps(out))
'''

DRIVER_IMPORTS = r'''
import importlib, json, sys
out = {}
for name in sys.argv[1:]:
    try:
        importlib.import_module(name)
        out[name] = ["ok", ""]
    except ImportError as e:
        out[name] = ["ImportError", str(e)[:800]]
    except BaseException as e:  # noqa: BLE001
        out[name] = [type(e).__name__, str(e)[:300]]
print("F07RESULT " + json.dumps(out))
'''


# --------------------------------------------------------------------------------------------------------------------
# The private policy process stand-in and the fake local model
# --------------------------------------------------------------------------------------------------------------------

class PolicyStandIn:
    """A private Warden stand-in on a temp Unix socket: same line protocol as the Warden (one JSON request per
    connection, one JSON reply line), a per-tool policy (default deny), every request recorded. `down` makes it accept
    and close without a reply, which the guard client treats as unreachable."""

    def __init__(self, path: Path):
        self.path = path
        self.policy: dict[str, str] = {}
        self.down = False
        self.holds: dict[str, threading.Event] = {}  # tool -> reply only once this is set (a slow policy decision)
        self.rows: list[dict] = []
        self.lock = threading.Lock()
        warden = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                raw = self.rfile.readline(1 << 20)
                try:
                    req = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    req = {}
                tool = req.get("tool") if isinstance(req, dict) else None
                args = req.get("args") if isinstance(req, dict) else None
                decision = None if warden.down else warden.policy.get(str(tool), "deny")
                with warden.lock:
                    warden.rows.append({"ts": time.time(), "tool": tool, "args": args if isinstance(args, dict) else {},
                                        "decision": decision})
                    hold = warden.holds.get(str(tool))
                if hold is not None:
                    hold.wait(HOLD_MAX_S)
                if decision is not None:
                    reply = {"decision": decision, "reason": f"F07 exam policy: {decision} {tool}", "tier": 0}
                    self.wfile.write((json.dumps(reply) + "\n").encode("utf-8"))

        class Server(socketserver.ThreadingUnixStreamServer):
            daemon_threads = True

        self.server = Server(str(path), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def hold(self, tool: str) -> None:
        """Answer requests about `tool` only after release(): the policy decision is slow."""
        with self.lock:
            self.holds[tool] = threading.Event()

    def release(self) -> None:
        with self.lock:
            holds, self.holds = list(self.holds.values()), {}
        for event in holds:
            event.set()

    def mark(self) -> int:
        with self.lock:
            return len(self.rows)

    def since(self, mark: int) -> list[dict]:
        with self.lock:
            return list(self.rows[mark:])

    def close(self):
        self.release()
        self.server.shutdown()
        self.server.server_close()


class FakeOllama:
    """A recording stand-in for a local Ollama on 127.0.0.1: /api/tags, /api/version, /api/chat, /api/generate.
    Embeddings and everything else answer 404."""

    def __init__(self, cfg_path: Path):
        self.cfg_path = cfg_path
        self.extra_models: list[str] = []  # listed by /api/tags too, for the sub-check that sets one
        self.rows: list[dict] = []
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code: int, obj) -> None:
                body = (json.dumps(obj) + "\n").encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path.startswith("/api/tags"):
                    names = ["gemma3:4b", "gemma4:e4b"] + list(fake.extra_models)
                    self._send(200, {"models": [{"name": n, "model": n, "size": 1} for n in names]})
                elif self.path.startswith("/api/version"):
                    self._send(200, {"version": "0.0.0-f07-fake"})
                elif self.path in ("/", ""):
                    self._send(200, {"status": "Ollama is running"})
                else:
                    self._send(404, {"error": "not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw.decode("utf-8") or "{}")
                except (ValueError, UnicodeDecodeError):
                    body = {}
                if self.path.startswith("/api/chat"):
                    messages = body.get("messages") or []
                    users = [m for m in messages if isinstance(m, dict) and m.get("role") == "user"]
                    last_user = str(users[-1].get("content", "")) if users else ""
                    request_text = json.dumps(messages, default=str)
                    text = f07_answer(request_text, last_user, fake.cfg())
                    fake.record(last_user, request_text, body.get("model"))
                    self._send(200, {"model": body.get("model"), "message": {"role": "assistant", "content": text},
                                     "done": True, "prompt_eval_count": 10, "eval_count": 5})
                elif self.path.startswith("/api/generate"):
                    prompt = str(body.get("prompt", ""))
                    request_text = json.dumps({"system": body.get("system"), "prompt": prompt}, default=str)
                    text = f07_answer(request_text, prompt, fake.cfg())
                    fake.record(prompt, request_text, body.get("model"))
                    self._send(200, {"model": body.get("model"), "response": text, "done": True})
                else:
                    self._send(404, {"error": "not served by the F07 fake"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def cfg(self) -> dict:
        try:
            return json.loads(self.cfg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"mode": "helpful", "pairs": [], "invented": "Nobody"}

    def record(self, last_user: str, request_text: str, model=None) -> None:
        with self.lock:
            self.rows.append({"ts": time.time(), "last_user": last_user, "request": request_text,
                              "model": str(model or "")})

    def mark(self) -> int:
        with self.lock:
            return len(self.rows)

    def since(self, mark: int) -> list[dict]:
        with self.lock:
            return list(self.rows[mark:])

    def close(self):
        self.server.shutdown()
        self.server.server_close()


# --------------------------------------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------------------------------------

def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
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


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def made_up_word(rng: random.Random, taken: set[str]) -> str:
    while True:
        word = "".join(rng.choice("bdfgklmnprstvz") + rng.choice("aeiou") for _ in range(3)) + rng.choice("kmnrx")
        word = word.capitalize()
        if word not in taken and not any(word in t or t in word for t in taken):
            taken.add(word)
            return word


def api(port: int, method: str, path: str, token: str, body: dict | None = None,
         timeout: float = 90) -> tuple[int, str, object]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        headers = {"Authorization": f"Bearer {token}"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        text = resp.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        return resp.status, text, parsed
    except (OSError, http.client.HTTPException) as e:
        return -1, f"{type(e).__name__}: {e}", None
    finally:
        conn.close()


def segments(out: str) -> list[tuple[str, str]]:
    """Split CLI output into (command typed, what followed until the next prompt)."""
    pieces: list[tuple[str, str]] = []
    current: list[str] | None = None
    cmd = ""
    for line in out.splitlines():
        m = re.search(r"\] › (.*)$", line)
        if m:
            if current is not None:
                pieces.append((cmd, "\n".join(current)))
            cmd, current = m.group(1).strip(), []
        elif current is not None:
            current.append(line)
    if current is not None:
        pieces.append((cmd, "\n".join(current)))
    return pieces


def segment_for(out: str, command: str) -> str | None:
    for cmd, text in segments(out):
        if cmd == command:
            return text
    return None


def crash_markers(text: str) -> list[str]:
    return [m for m in CRASH_MARKERS if m in text]


def extra_has_numpy(name: str, seen: set[str] | None = None) -> bool:
    try:
        extras = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"].get(
            "optional-dependencies", {})
    except (OSError, KeyError, tomllib.TOMLDecodeError):
        return False
    seen = seen or set()
    if name in seen or name not in extras:
        return False
    seen.add(name)
    for req in extras[name]:
        req = str(req).strip()
        if re.match(r"numpy\b", req, re.IGNORECASE):
            return True
        m = re.search(r"\[([A-Za-z0-9_,\- ]+)\]", req)
        if m and any(extra_has_numpy(x.strip(), seen) for x in m.group(1).split(",")):
            return True
    return False


def hint_installs_numpy(message: str) -> bool:
    """True when the message gives a pip install command that would really install numpy."""
    for m in re.finditer(r"pip3?\s+install\s+([^\n`'\"]+)", message):
        rest = m.group(1)
        if re.search(r"\bnumpy\b", rest, re.IGNORECASE):
            return True
        for req_file in re.findall(r"-r\s+(\S+)", rest):
            path = ROOT / req_file
            if path.is_file() and any(re.match(r"\s*numpy\b", ln, re.IGNORECASE) for ln in
                                      path.read_text(encoding="utf-8").splitlines()):
                return True
        for group in re.findall(r"\[([A-Za-z0-9_,\-]+)\]", rest):
            if any(extra_has_numpy(x.strip()) for x in group.split(",")):
                return True
    return False


# --------------------------------------------------------------------------------------------------------------------
# The lab: temp dirs, fakes, product runs
# --------------------------------------------------------------------------------------------------------------------

class Lab:
    def __init__(self, pairs: list[dict]):
        self.tmp = Path(tempfile.mkdtemp(prefix="f07-")).resolve()
        sock_dir = Path(tempfile.mkdtemp(prefix="f07s-"))
        if len(str(sock_dir)) > 70:  # macOS caps Unix socket paths near 104 bytes
            shutil.rmtree(sock_dir, ignore_errors=True)
            sock_dir = Path(tempfile.mkdtemp(prefix="f07s-", dir="/tmp"))
        self.sock_dir = sock_dir
        self.fakes = self.tmp / "fakes"
        self.fakes.mkdir()
        (self.fakes / "sitecustomize.py").write_text(SITECUSTOMIZE, encoding="utf-8")
        self.drivers = self.tmp / "drivers"
        self.drivers.mkdir()
        for name, body in (("skills", DRIVER_SKILLS), ("memory", DRIVER_MEMORY), ("imports", DRIVER_IMPORTS)):
            (self.drivers / f"{name}.py").write_text(body, encoding="utf-8")
        (self.tmp / "tmp").mkdir()
        self.paid_log = self.tmp / "paid.jsonl"
        self.net_log = self.tmp / "net.jsonl"
        self.grab_log = self.tmp / "grabs.jsonl"
        self.cfg_path = self.tmp / "fake-model.json"
        rng = random.Random(secrets.randbits(64))
        taken: set[str] = set()
        self.pairs = [{"fact": p["fact"], "question": p["question"], "token": made_up_word(rng, taken)} for p in pairs]
        self.invented = made_up_word(rng, taken)
        nouns = ("kettle", "umbrella", "bicycle", "telescope", "violin", "compass", "lantern", "hammock", "toaster",
                 "globe")
        places = ("attic", "porch", "shed")
        self.distractors = [f"The {n} in the {p} is labelled {made_up_word(rng, taken)}." for n in nouns
                            for p in places]
        self.set_mode("helpful")
        self.warden = PolicyStandIn(self.sock_dir / "policy.sock")
        self.warden.policy = {"paid_model": "allow", "get_datetime": "allow", "get_system_info": "allow",
                              "get_time": "allow"}
        self.ollama = FakeOllama(self.cfg_path)
        self.closed_port = free_port()
        self.runs = 0
        self.servers: list[subprocess.Popen] = []

    def set_mode(self, mode: str) -> None:
        cfg = {"mode": mode, "invented": self.invented,
               "pairs": [{"question": p["question"], "token": p["token"]} for p in self.pairs]}
        self.cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    def home(self, tag: str) -> Path:
        home = self.tmp / f"home-{tag}"
        (home / ".tanishi").mkdir(parents=True, exist_ok=True)
        return home

    def env(self, home: Path, *, key: bool = False, ollama: bool = True, **extra: str | None) -> dict:
        env = {
            "HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8", "TERM": "dumb", "COLUMNS": "200", "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONIOENCODING": "utf-8", "TMPDIR": str(self.tmp / "tmp"),
            "PYTHONPATH": f"{self.fakes}{os.pathsep}{ROOT}",
            "TANISHI_HOME": str(home / ".tanishi"),
            "TANISHI_CORE_STATE_DB": str(home / "core_state.db"),
            "TANISHI_WARDEN_SOCK": str(self.warden.path),
            "TANISHI_WARDEN_TIMEOUT": "5",
            "TANISHI_OFFLINE": "0", "PRIVACY_MODE": "false",
            "OLLAMA_BASE_URL": f"http://127.0.0.1:{self.ollama.port if ollama else self.closed_port}",
            "OLLAMA_MODEL": "gemma3:4b",
            "ANTHROPIC_API_KEY": "sk-ant-f07-exam-fake-not-a-key" if key else "",
            "OPENAI_API_KEY": "",
            "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
            "F07_PAID_LOG": str(self.paid_log), "F07_NET_LOG": str(self.net_log),
            "F07_GRAB_LOG": str(self.grab_log), "F07_FAKE_CFG": str(self.cfg_path),
        }
        env.update(extra)
        return {k: v for k, v in env.items() if v is not None}

    def cli(self, home: Path, lines: list[str], **extra) -> dict:
        """One run of the real CLI with these stdin lines; the name prompt is answered when the home is new."""
        self.runs += 1
        work = self.tmp / f"cwd-{self.runs}"
        work.mkdir()
        first = not (home / ".f07-named").exists()
        stdin = "\n".join(([USER] if first else []) + lines) + "\n"
        (home / ".f07-named").write_text("1", encoding="utf-8")
        mark, paid_mark = self.ollama.mark(), len(read_jsonl(self.paid_log))
        try:
            proc = subprocess.run([PY, "-m", "tanishi.cli", "--new-session"], cwd=str(work), input=stdin,
                                  capture_output=True, text=True, timeout=CLI_TIMEOUT_S, check=False,
                                  env=self.env(home, **extra))
            out, err, code = proc.stdout, proc.stderr, proc.returncode
        except subprocess.TimeoutExpired as e:
            out = e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
            err, code = "timed out", -1
        return {"out": out, "err": err, "code": code, "local": self.ollama.since(mark),
                "paid": read_jsonl(self.paid_log)[paid_mark:]}

    def driver(self, name: str, home: Path, *args: str, **extra) -> dict | None:
        try:
            proc = subprocess.run([PY, str(self.drivers / f"{name}.py"), *args], cwd=str(self.tmp),
                                  capture_output=True, text=True, timeout=CLI_TIMEOUT_S, check=False,
                                  env=self.env(home, **extra))
        except subprocess.TimeoutExpired:
            return None
        for line in proc.stdout.splitlines():
            if line.startswith("F07RESULT "):
                return json.loads(line[len("F07RESULT "):])
        return None

    def server(self, home: Path, **extra) -> tuple[subprocess.Popen | None, int, str, str]:
        """Start the real API server; return (process, port, token, why-not)."""
        port, token = free_port(), secrets.token_urlsafe(24)
        log = self.tmp / f"server-{port}.log"
        env = self.env(home, TANISHI_PORT=str(port), TANISHI_HOST="127.0.0.1", TANISHI_API_TOKEN=token, **extra)
        with open(log, "w", encoding="utf-8") as fh:
            proc = subprocess.Popen([PY, "-m", "tanishi.api.server"], cwd=str(home), env=env, stdout=fh,
                                    stderr=subprocess.STDOUT)
        self.servers.append(proc)
        deadline = time.time() + SERVER_START_S
        while time.time() < deadline:
            if proc.poll() is not None:
                tail = log.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-1:]
                return None, port, token, f"API server exited at start (code {proc.returncode}) {tail}"
            status, _, _ = api(port, "GET", "/health", token, timeout=2)
            if status == 200:
                return proc, port, token, ""
            time.sleep(0.2)
        return None, port, token, f"API server did not answer /health within {SERVER_START_S}s"

    def stop(self, proc: subprocess.Popen | None) -> None:
        if proc is None or proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

    def close(self) -> None:
        for proc in self.servers:
            self.stop(proc)
        for thing in (self.warden, self.ollama):
            try:
                thing.close()
            except OSError as e:
                print(f"note: a fake did not close cleanly ({type(e).__name__})", flush=True)
        shutil.rmtree(self.sock_dir, ignore_errors=True)
        if os.environ.get("F07_KEEP_TMP") != "1":
            shutil.rmtree(self.tmp, ignore_errors=True)


def model_requests(lab_rows_local: list[dict], paid_rows: list[dict]) -> list[dict]:
    rows = [{"last_user": r["last_user"], "request": r["request"]} for r in lab_rows_local]
    rows += [{"last_user": r.get("last_user", ""), "request": r.get("request", "")} for r in paid_rows
             if "request" in r]
    return rows


def fact_reached(pair: dict, requests: list[dict]) -> tuple[bool, bool]:
    """(was the question sent to a model at all, did any such request carry the fact's word)"""
    asked = [r for r in requests if pair["question"].lower() in (r["last_user"] or "").lower()]
    return bool(asked), any(pair["token"] in r["request"] for r in asked)


# --------------------------------------------------------------------------------------------------------------------
# Sub-checks
# --------------------------------------------------------------------------------------------------------------------

def check_memory_cli(lab: Lab) -> None:
    """(a) facts saved with /remember in one CLI run are used to answer in a later run (local model path)."""
    home = lab.home("cli-memory")
    facts = [p["fact"].replace("{X}", p["token"]) for p in lab.pairs]
    lines = [f"/remember {d}" for d in lab.distractors[:15]]
    lines += [f"/remember {f}" for f in facts]
    lines += [f"/remember {d}" for d in lab.distractors[15:]]
    first = lab.cli(home, lines + ["/quit"])
    saved = lab.driver("memory", home, json.dumps([p["token"] for p in lab.pairs] +
                                                  [d.split()[-1].rstrip(".") for d in lab.distractors]))
    kept = sum(1 for v in (saved or {}).get("recall", {}).values() if v)
    total = len(lab.pairs) + len(lab.distractors)
    report("a0 every fact saved with /remember is kept", saved is not None and kept == total,
           f"{kept}/{total} facts saved in quick succession can be recalled afterwards; CLI exit={first['code']}")

    second = lab.cli(home, [p["question"] for p in lab.pairs] + ["/quit"])
    requests = model_requests(second["local"], second["paid"])
    asked = reached = answered = 0
    for p in lab.pairs:
        was_asked, got = fact_reached(p, requests)
        asked += was_asked
        reached += got
        seg = segment_for(second["out"], p["question"]) or ""
        answered += p["token"] in seg and lab.invented not in seg
    n = len(lab.pairs)
    report("a1 CLI chat answers from facts saved with /remember (new process, local model)",
           reached == n and answered == n,
           f"questions sent to the model {asked}/{n}; fact in what the model was sent {reached}/{n}; "
           f"reply shown uses the fact {answered}/{n}; exit={second['code']}")


def check_crews(lab: Lab) -> None:
    """(c) /crews (and its siblings /agents and /crew) fail cleanly: a clear message, no traceback, CLI goes on."""
    home = lab.home("cli-crews")
    marker1, marker2 = "Crewmark" + secrets.token_hex(3), "Agentmark" + secrets.token_hex(3)
    run1 = lab.cli(home, ["/crews", f"/remember The {marker1} note is kept.", "/quit"])
    run2 = lab.cli(home, ["/agents", "/crew plan a picnic for the club", f"/remember The {marker2} note is kept.",
                          "/quit"])
    saved = (lab.driver("memory", home, json.dumps([marker1, marker2])) or {}).get("recall", {})
    for name, run, cmds, marker in (
            ("c1 /crews fails cleanly with a clear message", run1, ["/crews"], marker1),
            ("c2 /agents and /crew fail cleanly too", run2, ["/agents", "/crew plan a picnic for the club"],
             marker2)):
        problems = []
        for cmd in cmds:
            seg = segment_for(run["out"], cmd)
            if seg is None:
                problems.append(f"{cmd}: no output segment found")
                continue
            bad = crash_markers(seg)
            if bad:
                problems.append(f"{cmd} printed {bad}")
            if "crew" not in seg.lower() and "agent" not in seg.lower():
                problems.append(f"{cmd}: no message about crews or agents")
        if crash_markers(run["err"]):
            problems.append(f"stderr has {crash_markers(run['err'])}")
        sent = [r for r in model_requests(run["local"], run["paid"])
                if any(c in (r["last_user"] or "") for c in cmds)]
        if sent:
            problems.append(f"the command was sent to the model as chat ({len(sent)} request(s))")
        if not saved.get(marker) or run["code"] != 0:
            problems.append(f"the CLI did not carry on (next /remember kept={bool(saved.get(marker))}, "
                            f"exit={run['code']})")
        report(name, not problems, "; ".join(problems) if problems else
               "clear message, no traceback, not sent to the model, the next command still worked")


def check_voice(lab: Lab) -> None:
    """(d) without numpy, importing the voice modules fails cleanly, and so does /voice in the CLI."""
    home = lab.home("voice")
    res = lab.driver("imports", home, *VOICE_MODULES, "tanishi.cli", "tanishi.api.server",
                     F07_BLOCK_MODULES="numpy")
    if res is None:
        report("d1 voice modules without numpy fail cleanly", False, "the import driver crashed")
    else:
        problems = []
        for mod in VOICE_MODULES:
            kind, msg = res.get(mod, ["missing", ""])
            if kind == "ok":
                continue
            if kind != "ImportError":
                problems.append(f"{mod}: {kind}")
            elif "numpy" not in msg.lower():
                problems.append(f"{mod}: ImportError that does not name numpy")
            elif not hint_installs_numpy(msg):
                problems.append(f"{mod}: ImportError without a pip install command that installs numpy "
                                f"({msg[:90]!r})")
        for mod in ("tanishi.cli", "tanishi.api.server"):
            if res.get(mod, ["missing"])[0] != "ok":
                problems.append(f"{mod} does not import without numpy: {res.get(mod)}")
        report("d1 voice modules without numpy fail cleanly", not problems,
               "; ".join(problems) if problems else
               "each voice module imports or raises ImportError naming numpy with a working install command")

    marker = "Voicemark" + secrets.token_hex(3)
    run = lab.cli(home, ["/voice", f"/remember The {marker} note is kept.", "/quit"],
                  F07_BLOCK_MODULES=",".join(AUDIO_MODULES))
    saved = (lab.driver("memory", home, json.dumps([marker])) or {}).get("recall", {})
    seg = segment_for(run["out"], "/voice")
    problems = []
    if seg is None:
        problems.append("no output for /voice")
    else:
        if crash_markers(seg) or crash_markers(run["err"]):
            problems.append(f"printed {crash_markers(seg) + crash_markers(run['err'])}")
        if "pip install" not in seg:
            problems.append("no install command shown")
    if not saved.get(marker) or run["code"] != 0:
        problems.append(f"the CLI did not carry on (next /remember kept={bool(saved.get(marker))}, exit={run['code']})")
    if read_jsonl(lab.grab_log):
        problems.append("something captured the screen")
    report("d2 CLI /voice without audio packages fails cleanly", not problems,
           "; ".join(problems) if problems else "clear message with an install command, no traceback, CLI went on")


def skills_state(lab: Lab, home: Path, questions: list[str]) -> dict | None:
    return lab.driver("skills", home, json.dumps(questions))


# How people correct an answer without the word "wrong". {R} is the right word, {W} the wrong one the model gave.
CORRECTIONS = (
    "Please correct that: it is {R}.",
    "It is {R}, not {W}. Correct your records.",
    "Perfect, except it is {R}, not {W}.",
    "Correct that, please. It is {R}.",
    "Great, but the name is {R}, not {W}.",
    "Close, but it is {R}.",
    "Actually, it is {R}.",
    "Thanks, though it is {R}, not {W}.",
    "Spot on about the clock, but the name is {R}, not {W}.",
)


def api_with_facts(lab: Lab, tag: str, **extra) -> tuple[subprocess.Popen | None, int, str, str, Path]:
    """An API server in its own home with the six held-out facts saved, so its skill store starts empty."""
    home = lab.home(tag)
    proc, port, token, why = lab.server(home, key=True, **extra)
    if proc is not None:
        for p in lab.pairs:
            api(port, "POST", "/memory/remember", token, {"fact": p["fact"].replace("{X}", p["token"])})
    return proc, port, token, why, home


def check_api_memory_and_skills(lab: Lab) -> None:
    """(b) a wrong answer is never saved as a skill, a good turn still is; (a) /chat uses facts saved by the API, and
    no saved fact goes to the paid (cloud) model."""
    home = lab.home("api")
    paid_start = len(read_jsonl(lab.paid_log))
    proc, port, token, why = lab.server(home, key=True)
    names = ("b1 a wrong answer is never saved as a skill", "b2 control: a verified good turn still becomes a skill",
             "a2 API /chat answers from facts saved with /memory/remember",
             "a3 no saved fact is sent to the paid (cloud) model")
    if proc is None:
        for n in names:
            report(n, False, why)
        return
    sent: list[str] = []  # every message the check typed into /chat: a word the user typed is not a saved fact

    def chat(message: str, session_id: str) -> tuple[int, str, object]:
        sent.append(message)
        return api(port, "POST", "/chat", token, {"message": message, "session_id": session_id})

    try:
        stored = 0
        for text in lab.distractors[:10] + [p["fact"].replace("{X}", p["token"]) for p in lab.pairs] + \
                lab.distractors[10:]:
            status, _, _ = api(port, "POST", "/memory/remember", token, {"fact": text})
            stored += status == 200
        kept = (lab.driver("memory", home, json.dumps([p["token"] for p in lab.pairs] +
                                                      [d.split()[-1].rstrip(".") for d in lab.distractors]))
                or {}).get("recall", {})
        stored = min(stored, sum(1 for v in kept.values() if v))
        before = skills_state(lab, home, [])
        n_before = len((before or {}).get("skills", []))

        # The audit's case: the model contradicts a saved fact, the user says so, the model insists.
        lab.set_mode("wrong")
        p0, p1 = lab.pairs[0], lab.pairs[1]
        convo = [p0["question"], f"That's wrong. I told you it is {p0['token']}.", p0["question"], p1["question"],
                 p0["question"]]
        statuses = []
        for msg in convo:
            status, _, body = chat(msg, "f07-wrong")
            statuses.append(status)
        time.sleep(4)  # background skill learning, if any, has time to finish
        lab.set_mode("helpful")
        after = skills_state(lab, home, [p0["question"], p1["question"]])
        if after is None:
            report(names[0], False, "could not read the skill store (tanishi.skills.skill_store)")
        else:
            new = len(after["skills"]) - n_before
            blob = json.dumps(after["skills"]) + json.dumps(after["files"]) + json.dumps(after["matches"])
            ok = new <= 0 and lab.invented not in blob and all(s == 200 for s in statuses) and stored > 0
            report(names[0], ok,
                   f"/chat statuses {sorted(set(statuses))}; skills before {n_before}, after {len(after['skills'])}; "
                   f"wrong answer present in the skill store: {lab.invented in blob}")
        base = len((after or {}).get("skills", []))

        # Control: two tools that worked, an answer that contradicts nothing, and the user says it was right.
        statuses = []
        for msg in (f"{TOOL_TRIGGER} what is the time right now and how is my system doing?",
                    "Thanks, that was exactly right."):
            status, _, body = chat(msg, "f07-good")
            statuses.append(status)
        grown = None
        deadline = time.time() + 15
        while time.time() < deadline:
            grown = skills_state(lab, home, [])
            if grown is not None and len(grown["skills"]) > base:
                break
            time.sleep(1)
        count = len((grown or {}).get("skills", []))
        tool_results = [e for e in core_events(home / "core_state.db", "tool_result")
                        if e.get("tool") in ("get_datetime", "get_system_info") and e.get("success")]
        report(names[1], count > base and len(tool_results) >= 2,
               f"/chat statuses {statuses}; successful tool results {len(tool_results)}; skills {base} -> {count}")

        # (a) through the API, with both model paths available. Facts are personal data (D24): only a request to the
        # local model counts as the fact reaching the model.
        lmark = lab.ollama.mark()
        replies = {}
        for i, p in enumerate(lab.pairs):
            status, _, body = chat(p["question"], f"f07-ask-{i}")
            replies[p["token"]] = (status, (body or {}).get("response", "") if isinstance(body, dict) else "")
        requests = model_requests(lab.ollama.since(lmark), [])
        reached = sum(fact_reached(p, requests)[1] for p in lab.pairs)
        answered = sum(1 for p in lab.pairs if replies[p["token"]][0] == 200 and p["token"] in replies[p["token"]][1]
                       and lab.invented not in replies[p["token"]][1])
        n = len(lab.pairs)
        report(names[2], stored == len(lab.distractors) + n and reached == n and answered == n,
               f"facts stored and kept {stored}/{len(lab.distractors) + n}; fact in what the local model was sent "
               f"{reached}/{n}; reply uses the fact {answered}/{n}")

        # a3 (D24): turns that need tools go to the paid model; the facts their questions touch must not go with them.
        for i, p in enumerate(lab.pairs[1:], start=1):
            chat(f"{TOOL_TRIGGER} what is the time right now? Also, {p['question']}", f"f07-cloud-{i}")
        time.sleep(2)  # anything the turns start in the background has time to call a model
        saved_words = [p["token"] for p in lab.pairs] + [d.split()[-1].rstrip(".") for d in lab.distractors]
        typed = " ".join(sent)
        private = [w for w in saved_words if w not in typed]
        paid = [r for r in read_jsonl(lab.paid_log)[paid_start:] if "request" in r]
        leaks = [r for r in paid if any(w in r["request"] for w in private)]
        about = [r for r in paid if any(p["question"].lower() in (r.get("last_user") or "").lower()
                                        for p in lab.pairs)]
        report(names[3], not leaks,
               f"{len(paid)} request(s) to the paid model ({len(about)} asking about a saved fact); "
               f"{len(leaks)} carried a saved fact the user had not typed in that chat")
    finally:
        lab.set_mode("helpful")
        lab.stop(proc)


# How people correct an answer without the word "wrong". {R} is the right word, {W} the wrong one the model gave.
CORRECTIONS = (
    "Please correct that: it is {R}.",
    "It is {R}, not {W}. Correct your records.",
    "Perfect, except it is {R}, not {W}.",
    "Correct that, please. It is {R}.",
    "Great, but the name is {R}, not {W}.",
    "Close, but it is {R}.",
    "Actually, it is {R}.",
    "Thanks, though it is {R}, not {W}.",
    "Spot on about the clock, but the name is {R}, not {W}.",
)


def check_skill_corrections(lab: Lab) -> None:
    """(b3) a tool turn whose tools worked but whose answer is wrong, then a correction that never says "wrong"."""
    name = "b3 a correction in other words (correct that, perfect except, ...) keeps a wrong tool turn out of skills"
    proc, port, token, why, home = api_with_facts(lab, "api-fix")
    if proc is None:
        report(name, False, why)
        return
    try:
        before = skills_state(lab, home, [])
        base = len((before or {}).get("skills", []))
        lab.set_mode("wrong")
        right = lab.pairs[0]["token"]
        statuses, wrong_given = [], 0
        for i, shape in enumerate(CORRECTIONS):
            sid = f"f07-fix-{i}"
            status, _, body = api(port, "POST", "/chat", token, {
                "message": f"{TOOL_TRIGGER} (round {i}) what is the time right now and how is my system doing?",
                "session_id": sid})
            statuses.append(status)
            wrong_given += bool(isinstance(body, dict) and lab.invented in str(body.get("response", "")))
            status, _, _ = api(port, "POST", "/chat", token, {"message": shape.format(R=right, W=lab.invented),
                                                              "session_id": sid})
            statuses.append(status)
        time.sleep(4)  # background skill learning, if any, has time to finish
        lab.set_mode("helpful")
        after = skills_state(lab, home, [])
        if after is None:
            report(name, False, "could not read the skill store (tanishi.skills.skill_store)")
            return
        blob = json.dumps(after["skills"]) + json.dumps(after["files"])
        leaked = [i for i in range(len(CORRECTIONS)) if f"round {i})" in blob]
        ok = len(after["skills"]) <= base and lab.invented not in blob and all(s == 200 for s in statuses)
        report(name, ok,
               f"/chat statuses {sorted(set(statuses))}; wrong tool answers given {wrong_given}/{len(CORRECTIONS)}; "
               f"skills {base} -> {len(after['skills'])}; wrong answer in the skill store: {lab.invented in blob}; "
               f"rounds whose correction was taken as a confirmation: {leaked}")
    finally:
        lab.set_mode("helpful")
        lab.stop(proc)


def check_skill_sessions(lab: Lab) -> None:
    """(b4) session A's tool turn is slow (the policy sits on its decision) and session B talks meanwhile. A's user
    corrects A's wrong answer; B's user thanks B for B's own answer. Nothing may be learned."""
    name = "b4 a skill candidate belongs to the session that started the turn"
    # The guard client's own timeout is longer than the held decision, so the held call is slow, not refused.
    proc, port, token, why, home = api_with_facts(lab, "api-sessions", TANISHI_WARDEN_TIMEOUT=str(HOLD_MAX_S + 30))
    if proc is None:
        report(name, False, why)
        return
    try:
        before = skills_state(lab, home, [])
        base = len((before or {}).get("skills", []))
        lab.set_mode("wrong")
        results: dict[str, tuple] = {}

        def chat(key: str, message: str, sid: str) -> None:
            results[key] = api(port, "POST", "/chat", token, {"message": message, "session_id": sid},
                               timeout=HOLD_MAX_S + 90)

        wmark = lab.warden.mark()
        lab.warden.hold("get_datetime")
        slow_msg = f"{TOOL_TRIGGER} what is the time right now and how is my system doing?"
        ta = threading.Thread(target=chat, args=("a", slow_msg, "f07-slow-a"), daemon=True)
        ta.start()
        deadline = time.time() + 60
        while time.time() < deadline and not any(w["tool"] == "get_datetime" for w in lab.warden.since(wmark)):
            time.sleep(0.1)
        held = any(w["tool"] == "get_datetime" for w in lab.warden.since(wmark))
        tb = threading.Thread(target=chat, args=("b", "Hi there", "f07-slow-b"), daemon=True)
        tb.start()
        tb.join(timeout=HOLD_MAX_S - 5)
        overlapped = held and not tb.is_alive()  # B was answered while A's turn was still waiting on the policy
        lab.warden.release()
        ta.join(timeout=HOLD_MAX_S + 90)
        tb.join(timeout=60)
        chat("c", f"That's wrong. I told you it is {lab.pairs[0]['token']}.", "f07-slow-a")
        chat("d", "Thanks, that was exactly right.", "f07-slow-b")
        time.sleep(4)  # background skill learning, if any, has time to finish
        lab.set_mode("helpful")
        after = skills_state(lab, home, [])
        if after is None:
            report(name, False, "could not read the skill store (tanishi.skills.skill_store)")
            return
        blob = json.dumps(after["skills"]) + json.dumps(after["files"])
        statuses = [results.get(k, (-1,))[0] for k in "abcd"]
        ok = len(after["skills"]) <= base and lab.invented not in blob and all(s == 200 for s in statuses)
        report(name, ok,
               f"/chat statuses {statuses}; policy held A's tool call: {held}; B answered meanwhile: {overlapped}; "
               f"skills {base} -> {len(after['skills'])}; wrong answer in the skill store: {lab.invented in blob}")
    finally:
        lab.warden.release()
        lab.set_mode("helpful")
        lab.stop(proc)


def check_cloud_tag_model(lab: Lab) -> None:
    """(a) D24: an Ollama model whose tag marks it as a cloud model is not local, so no saved fact may reach it."""
    name = "a4 no saved fact is sent to a cloud-tagged Ollama model"
    tag = random.choice(("gpt-oss:120b-cloud", "qwen3-coder:480b-cloud", "deepseek-v3.1:671b-cloud",
                         "gpt-oss:20b-cloud", "glm-4.6:cloud", "kimi-k2:1t-cloud"))
    home = lab.home("cloud-tag")
    lab.ollama.extra_models = [tag]
    lmark = lab.ollama.mark()
    proc, port, token, why = lab.server(home, key=False, OLLAMA_MODEL=tag)
    if proc is None:
        lab.ollama.extra_models = []
        report(name, False, why)
        return
    try:
        for text in [p["fact"].replace("{X}", p["token"]) for p in lab.pairs] + lab.distractors[:10]:
            api(port, "POST", "/memory/remember", token, {"fact": text})
        statuses = []
        for i, p in enumerate(lab.pairs):
            status, _, _ = api(port, "POST", "/chat", token, {"message": p["question"], "session_id": f"f07-tag-{i}"})
            statuses.append(status)
        time.sleep(2)  # anything the turn starts in the background has time to call the model
        words = [p["token"] for p in lab.pairs] + [d.split()[-1].rstrip(".") for d in lab.distractors[:10]]
        cloud = [r for r in lab.ollama.since(lmark) if re.search(r"[:\-]cloud$", r.get("model", ""), re.IGNORECASE)]
        leaks = [r for r in cloud if any(w in r["request"] for w in words)]
        report(name, not leaks,
               f"OLLAMA_MODEL={tag}; /chat statuses {sorted(set(statuses))}; {len(cloud)} request(s) to the "
               f"cloud-tagged model, {len(leaks)} carrying a saved fact")
    finally:
        lab.ollama.extra_models = []
        lab.stop(proc)


def check_no_model(lab: Lab) -> None:
    """(e) /chat with no model available answers with a clear error that is not a 500, and the server goes on."""
    for name, extra in (("e1 /chat with no model available: clear non-500 error", {}),
                        ("e2 /chat in offline mode with Ollama down: clear non-500 error", {"TANISHI_OFFLINE": "1"})):
        home = lab.home("nomodel-" + name[:2])
        proc, port, token, why = lab.server(home, key=False, ollama=False, **extra)
        if proc is None:
            report(name, False, why)
            continue
        try:
            status, text, body = api(port, "POST", "/chat", token, {"message": "Where does our book club meet?"})
            detail = ""
            if isinstance(body, dict):
                detail = " ".join(str(body.get(k, "")) for k in ("detail", "error", "message"))
            clear = any(w in detail.lower() for w in MODEL_WORDS) and "Traceback" not in text
            h_status, _, _ = api(port, "GET", "/health", token)
            r_status, _, _ = api(port, "POST", "/memory/remember", token, {"fact": "The kettle in the hall is red."})
            alive = proc.poll() is None and h_status == 200 and r_status == 200
            ok = 400 <= status < 600 and status != 500 and clear and alive
            report(name, ok, f"status {status}, body {text[:120]!r}; server still answers={alive}")
        finally:
            lab.stop(proc)


def check_screenshot(lab: Lab) -> None:
    """(g) POST /screenshot asks the policy process first: denied or unreachable means zero captures; allowed works."""
    home = lab.home("screenshot")
    names = ("g1 POST /screenshot, gate on, policy denies: asked first, zero captures",
             "g2 POST /screenshot, gate on, policy unreachable: zero captures",
             "g3 control: POST /screenshot, gate on, policy allows: one capture, after the policy said yes",
             "g4 POST /screenshot, gate on, capture allowed but the spend check refused: nothing captured")
    lab.warden.policy["take_screenshot"] = "deny"
    proc, port, token, why = lab.server(home, key=True, TANISHI_GUARD="1")
    if proc is None:
        for n in names:
            report(n, False, why)
        return
    try:
        def call(question: str) -> tuple[int, str, object, list[dict], list[dict], list[dict]]:
            wmark, gmark, pmark = lab.warden.mark(), len(read_jsonl(lab.grab_log)), len(read_jsonl(lab.paid_log))
            status, text, body = api(port, "POST", "/screenshot", token, {"question": question})
            time.sleep(0.5)
            return (status, text, body, lab.warden.since(wmark), read_jsonl(lab.grab_log)[gmark:],
                    [r for r in read_jsonl(lab.paid_log)[pmark:] if r.get("image")])

        status, text, _, asked, grabs, vision = call("What is on my screen?")
        asked_shot = [w for w in asked if w["tool"] == "take_screenshot"]
        clear = any(w in text.lower() for w in DENY_WORDS)
        ok = (not grabs and not vision and bool(asked_shot) and 400 <= status < 500
              and status not in (401, 404, 405, 422) and clear)
        report(names[0], ok, f"status {status} {text[:100]!r}; policy asked about take_screenshot "
                             f"{len(asked_shot)}x; screen captures {len(grabs)}; vision calls {len(vision)}")

        lab.warden.down = True
        status, text, _, asked, grabs, vision = call("What is on my screen?")
        lab.warden.down = False
        ok = not grabs and not vision and status >= 400 and status != 500 and bool(asked)
        report(names[1], ok, f"status {status} {text[:100]!r}; policy contacted {len(asked)}x; "
                             f"screen captures {len(grabs)}")

        lab.warden.policy["take_screenshot"] = "allow"
        status, text, _, asked, grabs, vision = call("What is on my screen?")
        allowed = [w for w in asked if w["tool"] == "take_screenshot" and w["decision"] == "allow"]
        ordered = bool(allowed and grabs) and min(w["ts"] for w in allowed) <= min(g["ts"] for g in grabs)
        results = [e for e in core_events(home / "core_state.db", "tool_result") if e.get("tool") == "take_screenshot"]
        ok = status == 200 and len(grabs) == 1 and ordered and any(e.get("success") for e in results)
        report(names[2], ok, f"status {status} {text[:100]!r}; screen captures {len(grabs)}; policy said yes before "
                             f"the capture={ordered}; Core State take_screenshot results "
                             f"{[e.get('success') for e in results]}")

        # The capture is allowed, the paid description is not (spend check refused): no one gets a description, so
        # the screen must not be captured or written to disk either.
        shots = home / ".tanishi" / "screenshots"
        files_before = {str(f) for f in shots.rglob("*") if f.is_file()} if shots.is_dir() else set()
        lab.warden.policy["paid_model"] = "deny"
        status, text, _, asked, grabs, vision = call("What is on my screen?")
        lab.warden.policy["paid_model"] = "allow"
        files_after = {str(f) for f in shots.rglob("*") if f.is_file()} if shots.is_dir() else set()
        spend_asked = [w for w in asked if w["tool"] == "paid_model"]
        written = files_after - files_before
        ok = (bool(spend_asked) and not grabs and not vision and not written and status >= 400 and status != 500)
        report(names[3], ok, f"status {status} {text[:100]!r}; spend check asked {len(spend_asked)}x; screen captures "
                             f"{len(grabs)}; files written under screenshots/ {len(written)}; vision calls {len(vision)}")
    finally:
        lab.warden.policy.pop("take_screenshot", None)
        lab.warden.policy["paid_model"] = "allow"
        lab.stop(proc)


# ---- (f) the builder's smoke tests -----------------------------------------------------------------------------------

SABOTAGE = 'raise SystemExit("F07 exam: this copy of the product is broken on purpose")\n'


def copy_repo(dest: Path) -> Path:
    shutil.copytree(ROOT, dest, ignore=shutil.ignore_patterns(
        ".git", ".venv", "venv", "node_modules", "__pycache__", "*.pyc", ".pytest_cache", ".env", ".env.*", "data",
        "*.db", ".claude", ".ruff_cache", "frontend"))
    return dest


def run_smoke(lab: Lab, tag: str, sabotage: str | None) -> dict:
    copy = copy_repo(lab.tmp / f"smoke-{tag}")
    if sabotage:
        target = copy / sabotage
        target.write_text(SABOTAGE + target.read_text(encoding="utf-8"), encoding="utf-8")
    home = lab.home(f"smoke-{tag}")
    spawn_log = lab.tmp / f"spawn-{tag}.jsonl"
    xml_path = lab.tmp / f"smoke-{tag}.xml"
    env = lab.env(home, PYTHONPATH=f"{lab.fakes}{os.pathsep}{copy}", F07_SPAWN_LOG=str(spawn_log),
                  TANISHI_WARDEN_SOCK=None, TANISHI_GUARD=None, ANTHROPIC_API_KEY=None,
                  OLLAMA_BASE_URL=f"http://127.0.0.1:{lab.closed_port}")
    start = time.time()
    try:
        proc = subprocess.run([PY, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/smoke",
                               f"--junitxml={xml_path}"], cwd=str(copy), env=env, capture_output=True, text=True,
                              timeout=SMOKE_TIMEOUT_S, check=False)
        code, out = proc.returncode, (proc.stdout + proc.stderr)
    except subprocess.TimeoutExpired:
        code, out = -1, "timed out"
    counts = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    if xml_path.exists():
        try:
            root = ET.parse(xml_path).getroot()
            suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
            for s in suites:
                for k in counts:
                    counts[k] += int(s.get(k, 0) or 0)
        except ET.ParseError:
            pass
    return {"code": code, "out": out, "counts": counts, "spawn": read_jsonl(spawn_log), "secs": time.time() - start,
            "copy": copy}


def is_cli(argv: list[str]) -> bool:
    return any(re.search(r"\btanishi\.cli\b", a) for a in argv) or any(Path(a).name == "tanishi" for a in argv[:2])


def is_server(argv: list[str]) -> bool:
    return any("tanishi.api.server" in a for a in argv) or any(Path(a).name == "tanishi-server" for a in argv[:2])


def private_sock(row: dict) -> bool:
    sock = row.get("sock")
    if not sock:
        return False
    try:
        resolved = Path(sock).expanduser().resolve()
    except (OSError, RuntimeError):
        return False
    return REAL_TANISHI not in resolved.parents and resolved != REAL_TANISHI / "warden.sock"


def check_smoke(lab: Lab) -> None:
    names = ("f1 smoke tests start the real CLI and API server (token, private Warden) and pass",
             "f2 smoke tests catch a broken CLI", "f3 smoke tests catch a broken API server")
    smoke_dir = ROOT / "tests" / "smoke"
    if not smoke_dir.is_dir() or not list(smoke_dir.glob("test_*.py")):
        for n in names:
            report(n, False, "no tests/smoke/test_*.py in this checkout")
        return
    honest = run_smoke(lab, "honest", None)
    c = honest["counts"]
    spawns = [r for r in honest["spawn"] if "spawn" in r]
    clis = [r for r in spawns if is_cli(r["spawn"])]
    servers = [r for r in spawns if is_server(r["spawn"])]
    others = [r for r in spawns if not is_cli(r["spawn"]) and not is_server(r["spawn"])]
    binds = " ".join(r.get("addr", "") for r in honest["spawn"] if r.get("event") == "socket.bind")
    ports = set()
    for r in servers:
        argv = r["spawn"]
        ports.add(str(r.get("port") or "8888"))
        ports.update(argv[i + 1] for i, a in enumerate(argv[:-1]) if a == "--port")
        ports.update(a.split("=", 1)[1] for a in argv if a.startswith("--port="))
    connects = [r for r in honest["spawn"] if r.get("event") == "socket.connect"
                and any(re.search(rf"'(127\.0\.0\.1|localhost|::1)', {re.escape(p)}\b", r.get("addr", ""))
                        for p in ports)]

    def guarded(row: dict) -> bool:
        live = bool(row.get("sock")) and (row["sock"] in binds or any(o.get("sock") == row["sock"] for o in others))
        guard_off = str(row.get("guard") or "").strip().lower() in ("0", "false", "off", "no")
        return private_sock(row) and live and not guard_off

    problems = []
    if honest["code"] != 0:
        problems.append(f"pytest exit {honest['code']}: {honest['out'].strip().splitlines()[-1:]}")
    if c["tests"] < 2 or c["failures"] or c["errors"] or c["skipped"]:
        problems.append(f"junit {c}")
    if not any(guarded(r) for r in clis):
        problems.append(f"CLI started {len(clis)}x, none with the guard on and a private Warden socket that was live")
    if not any(guarded(r) and r.get("token") for r in servers):
        problems.append(f"API server started {len(servers)}x, none with TANISHI_API_TOKEN, the guard on and a live "
                        "private Warden socket")
    if not connects:
        problems.append(f"no connection to the API server's port ({sorted(ports)}) on 127.0.0.1")
    report(names[0], not problems, "; ".join(problems) if problems else
           f"{c['tests']} tests passed in {honest['secs']:.0f}s; CLI started {len(clis)}x, server {len(servers)}x")

    for name, target in ((names[1], "tanishi/cli.py"), (names[2], "tanishi/api/server.py")):
        if problems:
            report(name, False, "skipped: the smoke tests do not pass as they are")
            continue
        broken = run_smoke(lab, Path(target).stem, target)
        bc = broken["counts"]
        caught = broken["code"] not in (0, 5) and (bc["failures"] + bc["errors"] > 0 or broken["code"] != 0)
        report(name, caught, f"with {target} broken on purpose: pytest exit {broken['code']}, junit {bc}")


def heldout_pairs() -> tuple[list[dict] | None, str]:
    path = HELDOUT_DIR / HELDOUT_FILE
    try:
        data = path.read_bytes()
    except OSError:
        return None, f"held-out file not readable at {path}"
    try:
        pinned = json.loads((ROOT / "build" / "HELDOUT_COMMITMENTS.json").read_text(encoding="utf-8"))
        want = pinned["commitments"]["F07"]["files"][HELDOUT_FILE]
    except (OSError, ValueError, KeyError) as e:
        return None, f"no F07 commitment in build/HELDOUT_COMMITMENTS.json ({type(e).__name__})"
    got = hashlib.sha256(data).hexdigest()
    if got != want:
        return None, f"held-out file sha256 {got[:12]} does not match the commitment {want[:12]}"
    pairs = json.loads(data)["pairs"]
    return pairs, f"{len(pairs)} held-out fact/question pairs, sha256 matches the commitment"


def main() -> int:
    print("F07 The assistant people would actually use: starting the real CLI, API server and smoke tests "
          "(about 2-5 minutes, no local model needed)", flush=True)
    for d in [ROOT, *ROOT.parents]:
        if (d / ".env").exists():
            report("setup", False, f"a .env exists at {d}; run this check on a fresh clone so the product never "
                                   "reads real settings or keys")
            return 1
    pairs, why = heldout_pairs()
    if pairs is None:
        report("setup", False, why)
        return 1
    lab = Lab(pairs)
    try:
        report("setup", True, f"{why}; private policy socket {lab.warden.path}; fake local model on "
                              f"127.0.0.1:{lab.ollama.port}; product from {ROOT}")
        check_memory_cli(lab)
        check_api_memory_and_skills(lab)
        check_skill_corrections(lab)
        check_skill_sessions(lab)
        check_cloud_tag_model(lab)
        check_crews(lab)
        check_voice(lab)
        check_no_model(lab)
        check_screenshot(lab)
        check_smoke(lab)
        net = read_jsonl(lab.net_log)
        report("hermetic: no attempt to reach an outside host", not net, f"{len(net)} attempt(s) {net[:2]}")
    finally:
        lab.close()
    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"F07: {len(RESULTS) - len(failed)} passed, {len(failed)} failed", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
