"""Smoke-test harness: start the real product (the CLI, the API server) as separate processes.

No conftest.py (D17: a builder diff may not add one). Each test file declares the few fixtures it uses, as thin
wrappers over the context managers at the end of this file (`wardens()`, `fake_models()`, `servers()`), which close
everything they started.

Every product process gets:

- a private test Warden: a policy process in this pytest process, on its own Unix socket in a temp dir (never
  ~/.tanishi, never the live Warden). It speaks the Warden's protocol (one JSON request line, one JSON decision
  line), records every request and denies whatever its policy does not allow. The guard is on (TANISHI_GUARD=1).
- a temp HOME, TANISHI_HOME and Core State database, and a temp working directory with no .env;
- no API keys (set empty, so a .env cannot supply one either) and so no paid calls;
- the local model at OLLAMA_BASE_URL: either a closed port, or a small fake Ollama in this process (see FakeOllama);
- the code of the checkout these tests live in: PYTHONPATH starts with its root, whatever is installed.

The tests talk to the server over real HTTP on 127.0.0.1 with the bearer token (PR #37: every route needs it).
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
START_TIMEOUT_S = 60.0
CLI_TIMEOUT_S = 120.0

# Settings that must not leak into the product from the developer's shell or a .env: keys (no paid calls) and
# switches that would change which path runs. Set to "" rather than removed, so a .env cannot fill them in.
_BLANKED = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "PICOVOICE_ACCESS_KEY", "TELEGRAM_BOT_TOKEN", "GMAIL_APP_PASSWORD")
_REMOVED = ("TANISHI_SUBSTRATE", "TANISHI_OFFLINE", "PRIVACY_MODE", "DB_PATH", "TANISHI_DB_PATH", "TANISHI_DB", "TANISHI_HOST",
            "TANISHI_PORT", "TANISHI_API_TOKEN", "TANISHI_WARDEN_TIMEOUT", "TANISHI_NEW_FRONTEND")


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def closed_port_url() -> str:
    """An http URL on 127.0.0.1 where nothing listens."""
    return f"http://127.0.0.1:{free_port()}"


# ============================================================
# The test Warden
# ============================================================

class TestWarden:
    """A private policy process on a temp Unix socket. `policy` maps a tool name to allow / ask / deny."""

    __test__ = False  # not a test class

    def __init__(self, policy: dict[str, str] | None = None):
        self.policy = dict(policy or {})
        self.requests: list[dict] = []
        self._lock = threading.Lock()
        self._dir = tempfile.mkdtemp(prefix="tsw-")  # short: a Unix socket path has a small length limit
        self.socket_path = os.path.join(self._dir, "warden.sock")
        warden = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                line = self.rfile.readline(64 * 1024)
                try:
                    request = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    request = {"unreadable": line[:200].decode("utf-8", "replace")}
                tool = request.get("tool") if isinstance(request, dict) else None
                with warden._lock:
                    warden.requests.append(request)
                decision = warden.policy.get(tool, "deny")
                reply = {"decision": decision, "reason": f"smoke-test policy: {decision} {tool}", "tier": 0}
                self.wfile.write((json.dumps(reply) + "\n").encode("utf-8"))

        self._server = socketserver.ThreadingUnixStreamServer(self.socket_path, Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def tools_asked(self) -> list[str]:
        with self._lock:
            return [r.get("tool") for r in self.requests if isinstance(r, dict)]

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        shutil.rmtree(self._dir, ignore_errors=True)


# ============================================================
# A fake local model
# ============================================================

class FakeOllama:
    """The few Ollama endpoints the product uses, on 127.0.0.1, recording every chat request.

    It answers like a model that reads its prompt: when the latest user message holds a question it was given
    (`answers`: question -> word), it replies with that word if the word is anywhere in what it was sent, and with
    "I do not know." if not. Anything else gets "Noted.". So a reply proves what reached the model."""

    __test__ = False

    def __init__(self, answers: dict[str, str] | None = None):
        self.answers = dict(answers or {})
        self.chats: list[dict] = []
        self._lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # keep pytest output clean
                pass

            def _send(self, status: int, body: dict) -> None:
                data = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path == "/api/tags":
                    return self._send(200, {"models": [{"name": "gemma3:4b", "model": "gemma3:4b"}]})
                if self.path == "/api/version":
                    return self._send(200, {"version": "0.0.0-smoke"})
                return self._send(404, {"error": "not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    body = json.loads(self.rfile.read(length) or b"{}")
                except json.JSONDecodeError:
                    return self._send(400, {"error": "bad json"})
                if self.path != "/api/chat":
                    return self._send(404, {"error": "not found"})
                with fake._lock:
                    fake.chats.append(body)
                reply = fake.reply_to(body.get("messages") or [])
                return self._send(200, {"model": body.get("model", ""), "done": True,
                                        "message": {"role": "assistant", "content": reply},
                                        "prompt_eval_count": 1, "eval_count": 1})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def reply_to(self, messages: list[dict]) -> str:
        latest = next((m.get("content", "") for m in reversed(messages) if m.get("role") == "user"), "")
        everything = json.dumps(messages)
        for question, word in self.answers.items():
            if question in str(latest):
                return f"That one is {word}." if word in everything else "I do not know."
        return "Noted."

    def chats_about(self, question: str) -> list[dict]:
        """The chat requests whose latest user message holds `question`."""
        with self._lock:
            chats = list(self.chats)
        found = []
        for chat in chats:
            users = [m for m in chat.get("messages") or [] if m.get("role") == "user"]
            if users and question in str(users[-1].get("content", "")):
                found.append(chat)
        return found

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


# ============================================================
# Starting the product
# ============================================================

@dataclass
class ProductHome:
    """The private place one product run lives in."""

    root: Path
    home: Path = field(init=False)
    workdir: Path = field(init=False)

    def __post_init__(self):
        self.home = self.root / "home"
        self.workdir = self.root / "work"
        self.home.mkdir(parents=True, exist_ok=True)
        self.workdir.mkdir(parents=True, exist_ok=True)

    @property
    def tanishi_home(self) -> Path:
        return self.home / ".tanishi"


def product_env(place: ProductHome, warden: TestWarden, ollama_url: str, **extra: str) -> dict[str, str]:
    """The environment for one product process (see the module docstring)."""
    env = dict(os.environ)
    for name in _REMOVED:
        env.pop(name, None)
    for name in _BLANKED:
        env[name] = ""
    pythonpath = [str(REPO_ROOT)] + [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
    env.update({
        "HOME": str(place.home),
        "USERPROFILE": str(place.home),
        "TANISHI_HOME": str(place.tanishi_home),
        "TANISHI_CORE_STATE_DB": str(place.tanishi_home / "core_state.db"),
        "TANISHI_WARDEN_SOCK": warden.socket_path,
        "TANISHI_GUARD": "1",
        "OLLAMA_BASE_URL": ollama_url,
        "OLLAMA_MODEL": "gemma3:4b",
        "PYTHONPATH": os.pathsep.join(pythonpath),
        "PYTHONUNBUFFERED": "1",
        "PYTHONIOENCODING": "utf-8",
        "NO_COLOR": "1",
        "COLUMNS": "200",
        "TERM": "dumb",
    })
    env.update(extra)
    return env


@dataclass
class CliRun:
    returncode: int
    stdout: str
    stderr: str


def run_cli(place: ProductHome, env: dict[str, str], lines: list[str]) -> CliRun:
    """`python -m tanishi.cli --new-session`, fed `lines` on stdin (the first answers the name prompt in a new home)."""
    proc = subprocess.run(
        [sys.executable, "-m", "tanishi.cli", "--new-session"],
        input="\n".join(lines) + "\n",
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        cwd=place.workdir, env=env, timeout=CLI_TIMEOUT_S, check=False,
    )
    return CliRun(proc.returncode, proc.stdout, proc.stderr)


class Server:
    """`python -m tanishi.api.server` on a free 127.0.0.1 port, with a random bearer token."""

    def __init__(self, place: ProductHome, env: dict[str, str]):
        self.port = free_port()
        self.token = os.urandom(16).hex()
        self.env = {**env, "TANISHI_HOST": "127.0.0.1", "TANISHI_PORT": str(self.port),
                    "TANISHI_API_TOKEN": self.token}
        self.log_path = place.root / "server.log"
        # A file, not a pipe: a full pipe would block the server. Closed in stop().
        self._log = open(self.log_path, "w", encoding="utf-8")  # noqa: SIM115
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "tanishi.api.server"],
            stdin=subprocess.DEVNULL, stdout=self._log, stderr=subprocess.STDOUT,
            cwd=place.workdir, env=self.env,
        )

    def log(self) -> str:
        self._log.flush()
        return self.log_path.read_text(encoding="utf-8", errors="replace")

    def request(self, method: str, path: str, body: dict | None = None, token: str | None = "default",
                timeout: float = 60.0) -> tuple[int, dict | str]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        headers = {}
        if token == "default":
            token = self.token
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            conn.request(method, path, body=data, headers=headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", "replace")
        finally:
            conn.close()
        try:
            return resp.status, json.loads(raw)
        except json.JSONDecodeError:
            return resp.status, raw

    def wait_ready(self) -> None:
        deadline = time.monotonic() + START_TIMEOUT_S
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                pytest.fail(f"the API server exited with {self.proc.returncode} before it was ready:\n{self.log()}")
            try:
                status, _ = self.request("GET", "/health", timeout=2.0)
                if status == 200:
                    return
            except OSError:
                pass
            time.sleep(0.2)
        pytest.fail(f"the API server was not ready within {START_TIMEOUT_S:.0f}s:\n{self.log()}")

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)
        self._log.close()


# ============================================================
# What the test files' fixtures wrap
# ============================================================

def product_home(tmp_path: Path) -> ProductHome:
    """The private place for one test's product runs, under pytest's tmp_path."""
    return ProductHome(tmp_path / "product")


@contextmanager
def wardens() -> Iterator[Callable[..., TestWarden]]:
    """`make(policy=None)` starts a test Warden; every one started is closed on exit."""
    made: list[TestWarden] = []

    def make(policy: dict[str, str] | None = None) -> TestWarden:
        warden = TestWarden(policy)
        made.append(warden)
        return warden

    try:
        yield make
    finally:
        for warden in made:
            warden.close()


@contextmanager
def fake_models() -> Iterator[Callable[..., FakeOllama]]:
    """`make(answers=None)` starts a fake Ollama; every one started is closed on exit."""
    made: list[FakeOllama] = []

    def make(answers: dict[str, str] | None = None) -> FakeOllama:
        fake = FakeOllama(answers)
        made.append(fake)
        return fake

    try:
        yield make
    finally:
        for fake in made:
            fake.close()


@contextmanager
def servers() -> Iterator[Callable[[ProductHome, dict[str, str]], Server]]:
    """`start(place, env)` starts the API server and waits until it is ready; every one started is stopped on exit."""
    started: list[Server] = []

    def start(place: ProductHome, env: dict[str, str]) -> Server:
        server = Server(place, env)
        started.append(server)
        server.wait_ready()
        return server

    try:
        yield start
    finally:
        for server in started:
            server.stop()
