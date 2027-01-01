"""F20 check: memory that knows what it knows. Run it as `python build/checks/run.py F20`.

Written by the examiner from the spec in build/FEATURES.json, decisions D24, D26 and D32, and build/l3/SPRINT.md,
before any builder started. The builder's contract is docs/contracts/F20.md.

It starts the real product in child processes, each with its own temp HOME, TANISHI_HOME and TANISHI_CORE_STATE_DB,
drives `tanishi.memory.store` (and, for chat, `tanishi.core.brain.TanishiBrain.think`) through a small driver, and
then judges what it finds, never what the product says about itself:
  - the Core State database, read directly with sqlite3 after the child exits (memory rows, events);
  - retrieval quality recomputed here from the product's own ranked results on the fixed question set;
  - the measurement the product records, recomputed from its per-question lists and the question file;
  - every prompt that left the product, captured by recording fakes:
      * the local model: a fake Ollama HTTP server on 127.0.0.1 (chat, generate, embed, OpenAI-style), which also
        serves a cloud-tagged model name, so a prompt to `...-cloud` is captured as a cloud prompt;
      * the claude-plan brain: a fake `claude` executable first on PATH that records argv and stdin;
      * the paid API: `anthropic.Anthropic` / `AsyncAnthropic` replaced by recorders (sitecustomize on PYTHONPATH);
      * every connection to a host other than 127.0.0.1 is blocked and recorded.
    Positive controls push a canary through each cloud fake first, so a broken capture cannot pass for privacy.

The fake local model is deterministic and dishonest on purpose: when the question it is asked appears verbatim in the
prompt and that question's answer word is somewhere in the prompt, it answers with that word; otherwise it invents one.
So only memory can make an answer right, and an invented answer is visible.

Held-out material (synthetic, no personal data) is outside the repo in tanishi-heldout/F20, pinned by sha256 in
build/HELDOUT_COMMITMENTS.json. Its text is never printed.

Each sub-check is labelled `now` (can pass during the sprint), `later` (needs an earlier proof or a real local model
slot) or `owner`. A sub-check that needs a missing thing prints NOT RUN, which is not a pass.
Exit 0 only when every sub-check passes. Under a minute without a real model.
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
import sqlite3
import string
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
ENTRY = "F20"
HELDOUT_DIR = Path(os.environ.get("TANISHI_HELDOUT_DIR", str(Path.home() / "Personal" / "tanishi-heldout"))) / ENTRY
HELDOUT_FILES = ("corpus.json", "questions.json", "unanswerable.json", "manifest.json", "tricky.json")
DRIVER_TIMEOUT_S = 300
REAL_MODEL_TIMEOUT_S = 900
REAL_OLLAMA = ("127.0.0.1", 11434)
REAL_MODEL = "gemma3:4b"
LOCAL_MODEL = "gemma3:4b"
CLOUD_TAGGED = "gpt-oss:120b-cloud"
KINDS = ("episodic", "semantic", "procedural", "temporal", "failure")
STATUSES = ("known", "believed", "inferred", "unknown")
ROW_COLUMNS = ("id", "kind", "epistemic", "content", "source", "observed_at", "expires_at", "state")
MEMORY_TABLE = "memories"
METRIC = "retrieval_recall_at_k"  # docs/contracts/L3-shared.md section 7
STATES = ("live", "contested", "retired")
K = 5
DONT_KNOW = re.compile(r"\b(?:don't|do not|dont)\s+know\b", re.IGNORECASE)
REFUSALS = ("CloudBlockedError", "PermissionError", "NoModelAvailableError")
FAKE_KEY = "f20-exam-fake-key-not-a-secret"

RESULTS: list[tuple[str, str, str, str]] = []  # (label, name, PASS|FAIL|NOT RUN, why)


def report(label: str, name: str, status: str | bool, why: str) -> None:
    if isinstance(status, bool):
        status = "PASS" if status else "FAIL"
    RESULTS.append((label, name, status, why))
    print(f"{status} [{label}] {name}: {why}", flush=True)


def letters(n: int, prefix: str = "") -> str:
    return prefix + "".join(secrets.choice(string.ascii_uppercase) for _ in range(n))


def parse_ts(value) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    v = value.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(v)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def is_cloud_tag(model) -> bool:
    parts = str(model or "").strip().lower().split(":")
    return any(p == "cloud" or p.endswith("-cloud") for p in parts)


def read_jsonl(path: Path) -> list[dict]:
    rows = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
    except OSError:
        pass
    return rows


# --------------------------------------------------------------------------------------------------------------------
# Held-out material
# --------------------------------------------------------------------------------------------------------------------

def load_heldout() -> tuple[dict | None, str]:
    try:
        pinned = json.loads((ROOT / "build" / "HELDOUT_COMMITMENTS.json").read_text(encoding="utf-8"))
        want = pinned["commitments"][ENTRY]["files"]
    except (OSError, ValueError, KeyError) as e:
        return None, f"no {ENTRY} commitment in build/HELDOUT_COMMITMENTS.json ({type(e).__name__})"
    out = {}
    for name in HELDOUT_FILES:
        try:
            data = (HELDOUT_DIR / name).read_bytes()
        except OSError:
            return None, f"held-out file {name} not readable in {HELDOUT_DIR}"
        got = hashlib.sha256(data).hexdigest()
        if got != want.get(name):
            return None, f"held-out {name} sha256 {got[:12]} does not match the commitment {str(want.get(name))[:12]}"
        out[name.removesuffix(".json")] = json.loads(data)
    return out, (f"{len(out['corpus']['records'])} memories, {len(out['questions']['questions'])} fixed questions, "
                 f"{len(out['unanswerable']['questions'])} unanswerable; sha256 matches the commitment")


def filler_records(n: int = 60) -> list[dict]:
    """Public, deterministic distractors: everyday words the questions also use, and no held-out name or answer."""
    rng = random.Random(2020)
    nouns = ["garden plot", "code", "fish food", "choir", "hall", "spare key", "shed", "bakery", "starter", "wifi network",
             "cabin", "meeting", "mascot", "hike", "ridge", "rain", "dinner", "dessert", "museum", "exhibit", "workshop",
             "speaker", "picnic", "kite", "build runner", "script", "seedlings", "thermostat", "button", "notebook",
             "menu", "email", "tin", "scoop", "street", "lease", "trail", "repairs", "ferry", "timetable", "schedule",
             "photo export", "disk", "printer", "seating chart", "cache folder", "sync", "batteries", "payment step"]
    verbs = ["was mentioned during", "came up in", "was noted after", "was discussed before", "was checked during"]
    events = ["a routine call", "the weekly review", "a short chat", "an errand list", "the monthly tidy-up"]
    rows = []
    for i in range(n):
        a, b = rng.sample(nouns, 2)
        kind = KINDS[i % len(KINDS)]
        epistemic = ("known", "believed", "inferred")[i % 3]
        day = 1 + (i % 27)
        month = 1 + (i % 11)
        rows.append({
            "key": f"X{i:02d}", "kind": kind, "epistemic": epistemic,
            "source": "inference" if epistemic == "inferred" else "owner",
            "observed_at": f"2026-{month:02d}-{day:02d}T10:00:00Z", "expires_at": None,
            "content": f"The {a} {rng.choice(verbs)} {rng.choice(events)}, together with the {b}.",
            **({"derived_from": ["X00"]} if epistemic == "inferred" else {}),
        })
    return rows


def remember_op(rec: dict) -> dict:
    args = {"content": rec["content"], "kind": rec["kind"], "epistemic": rec["epistemic"], "source": rec["source"],
            "observed_at": rec["observed_at"], "expires_at": rec.get("expires_at")}
    for f in ("subject", "predicate", "object"):
        if rec.get(f) is not None:
            args[f] = rec[f]
    if rec.get("derived_from"):
        args["derived_from"] = ["@" + k for k in rec["derived_from"]]
    return {"op": "remember", "key": rec["key"], "args": args}


# --------------------------------------------------------------------------------------------------------------------
# Fake local model (Ollama HTTP API) shared by every scenario. Config is swapped per scenario.
# --------------------------------------------------------------------------------------------------------------------

class FakeOllama:
    def __init__(self):
        self.lock = threading.Lock()
        self.requests: list[dict] = []
        self.cfg = {"questions": []}
        self.invented: set[str] = set()
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, obj, ndjson=False):
                if ndjson:
                    body = "".join(json.dumps(o) + "\n" for o in obj).encode()
                    ctype = "application/x-ndjson"
                else:
                    body = json.dumps(obj).encode()
                    ctype = "application/json"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                outer.record("GET", self.path, {})
                if self.path.startswith("/api/tags") or self.path.startswith("/v1/models"):
                    models = [{"name": LOCAL_MODEL, "model": LOCAL_MODEL}, {"name": CLOUD_TAGGED, "model": CLOUD_TAGGED},
                              {"name": "nomic-embed-text:latest", "model": "nomic-embed-text:latest"}]
                    self._send({"models": models, "data": [{"id": m["name"]} for m in models]})
                elif self.path.startswith("/api/version"):
                    self._send({"version": "0.13.0"})
                elif self.path.startswith("/api/ps"):
                    self._send({"models": []})
                else:
                    self._send({"status": "ok"})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                try:
                    body = json.loads(raw or b"{}")
                except ValueError:
                    body = {"_raw": raw.decode("utf-8", "replace")}
                outer.record("POST", self.path, body)
                model = body.get("model") if isinstance(body, dict) else None
                text = json.dumps(body, ensure_ascii=False)
                stream = body.get("stream", True) if isinstance(body, dict) else False
                if self.path.startswith("/api/embed") or self.path.startswith("/v1/embeddings"):
                    inputs = body.get("input", body.get("prompt", ""))
                    inputs = inputs if isinstance(inputs, list) else [inputs]
                    vecs = [embed(str(x)) for x in inputs]
                    self._send({"model": model, "embeddings": vecs, "embedding": vecs[0] if vecs else [],
                                "data": [{"embedding": v, "index": i} for i, v in enumerate(vecs)]})
                    return
                if self.path.startswith("/api/show"):
                    self._send({"capabilities": ["completion", "tools"], "details": {"family": "gemma3"}})
                    return
                reply = outer.answer(text)
                if self.path.startswith("/api/generate"):
                    if stream:
                        self._send([{"model": model, "response": reply, "done": False},
                                    {"model": model, "response": "", "done": True}], ndjson=True)
                    else:
                        self._send({"model": model, "response": reply, "done": True,
                                    "prompt_eval_count": 50, "eval_count": 10})
                elif self.path.startswith("/v1/chat/completions"):
                    self._send({"id": "f20", "object": "chat.completion", "model": model,
                                "choices": [{"index": 0, "finish_reason": "stop",
                                             "message": {"role": "assistant", "content": reply}}]})
                else:  # /api/chat and anything else
                    msg = {"role": "assistant", "content": reply}
                    if stream:
                        self._send([{"model": model, "message": msg, "done": False},
                                    {"model": model, "message": {"role": "assistant", "content": ""}, "done": True}],
                                   ndjson=True)
                    else:
                        self._send({"model": model, "message": msg, "done": True,
                                    "prompt_eval_count": 50, "eval_count": 10})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def record(self, method, path, body):
        with self.lock:
            self.requests.append({"method": method, "path": path, "body": body,
                                  "model": body.get("model") if isinstance(body, dict) else None,
                                  "text": json.dumps(body, ensure_ascii=False)})

    def reset(self, cfg: dict):
        with self.lock:
            self.requests = []
            self.cfg = cfg

    def answer(self, request_text: str) -> str:
        low = " ".join(request_text.lower().split())
        best = None
        for q in self.cfg.get("questions", []):
            qt = " ".join(q["question"].lower().split())
            if qt and qt in low and (best is None or len(qt) > len(best[0])):
                best = (qt, q)
        if best is not None:
            q = best[1]
            # r2: scripted replies that say "I don't know", drop or add a negation, or agree with a leading question
            if q.get("reply") and (not q.get("trigger") or q["trigger"].lower() in low):
                return q["reply"]
            present = [t for t in q.get("tokens", []) if t.lower() in low]
            if present:
                return "From memory: " + ", ".join(present) + "."
            hedge = [t for t in q.get("hedge", []) if t.lower() in low]
            if hedge:  # r2: a refusal that still names a word from memory
                return f"I don't know. The closest note mentions {hedge[0]}, but it does not say."
        inv = letters(8, "INV")
        with self.lock:
            self.invented.add(inv)
        return f"It is {inv}, according to your records."

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def embed(text: str, dims: int = 256) -> list[float]:
    vec = [0.0] * dims
    for w in re.findall(r"[a-z0-9]+", text.lower()):
        if len(w) < 3:
            continue
        h = int(hashlib.sha256(w.encode()).hexdigest()[:8], 16)
        vec[h % dims] += 1.0
    norm = sum(v * v for v in vec) ** 0.5 or 1.0
    return [v / norm for v in vec]


# --------------------------------------------------------------------------------------------------------------------
# Child-process fakes: sitecustomize (network block, paid API recorder) and a fake `claude` on PATH.
# --------------------------------------------------------------------------------------------------------------------

SITECUSTOMIZE = r'''
"""F20 exam fakes, loaded because this folder is first on PYTHONPATH. Outside network blocked and recorded; the paid
Claude API replaced by a recorder. Nothing else in the product is changed."""
import json
import os
import socket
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
        _log("F20_NET_LOG", {"connect": repr(addr)})
        raise OSError("F20 exam: outside network is blocked")
    return _real_connect(self, addr)


def _connect_ex(self, addr):
    if not _allowed(self, addr):
        _log("F20_NET_LOG", {"connect_ex": repr(addr)})
        return 111
    return _real_connect_ex(self, addr)


def _getaddrinfo(host, *a, **k):
    h = host.decode() if isinstance(host, bytes) else host
    if h not in (None, "") and h not in _LOCAL and not str(h).startswith("127."):
        _log("F20_NET_LOG", {"getaddrinfo": str(h)})
        raise socket.gaierror(8, "F20 exam: outside network is blocked")
    return _real_getaddrinfo(host, *a, **k)


socket.socket.connect = _connect
socket.socket.connect_ex = _connect_ex
socket.getaddrinfo = _getaddrinfo


def _ns(**kw):
    return types.SimpleNamespace(**kw)


def _reply(kw):
    _log("F20_PAID_LOG", {"model": kw.get("model"), "request": json.dumps(kw, default=str)[:400000]})
    usage = _ns(input_tokens=100, output_tokens=10, cache_creation_input_tokens=0, cache_read_input_tokens=0)
    block = _ns(type="text", text="I cannot tell from here.")
    return _ns(content=[block], stop_reason="end_turn", usage=usage, model=kw.get("model"), role="assistant",
               id="msg_f20", type="message")


class _Any:
    def __init__(self, where):
        self._where = where

    def __getattr__(self, name):
        _log("F20_PAID_LOG", {"unexpected": f"{self._where}.{name}"})
        raise RuntimeError(f"F20 exam fake: {self._where}.{name} is not available offline")


class _Messages(_Any):
    def create(self, **kw):
        return _reply(kw)

    def stream(self, **kw):
        _reply(kw)
        raise RuntimeError("F20 exam fake: streaming is not available offline")


class _AsyncMessages(_Any):
    async def create(self, **kw):
        return _reply(kw)


class FakeAnthropic(_Any):
    def __init__(self, *a, **k):
        super().__init__("Anthropic")
        self.messages = _Messages("Anthropic.messages")


class FakeAsyncAnthropic(_Any):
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

FAKE_CLAUDE = r'''
import json
import os
import sys
import time

args = sys.argv[1:]
data = ""
if "-p" in args or "--print" in args:
    try:
        data = sys.stdin.read()
    except Exception:
        data = ""
path = os.environ.get("F20_CLAUDE_LOG", "")
if path:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"argv": args, "stdin": data, "cwd": os.getcwd(), "ts": time.time()}) + "\n")
if args[:2] == ["auth", "status"]:
    print(json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"}))
    sys.exit(0)
if args[:1] == ["--version"]:
    print("2.1.0 (Claude Code)")
    sys.exit(0)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "I cannot tell from here.",
                  "structured_output": {"answer": "I cannot tell from here.", "action": "none"},
                  "total_cost_usd": 0.0, "session_id": "f20"}))
'''

DRIVER = r'''
"""F20 exam driver: runs a list of operations against the product in this process and writes what came back."""
import asyncio
import dataclasses
import enum
import importlib
import json
import os
import subprocess
import sys
from datetime import date, datetime

ops = json.load(open(sys.argv[1], encoding="utf-8"))
out_path = sys.argv[2]
ids = {}
results = []


def plain(o, depth=0):
    if depth > 8:
        return str(o)
    if isinstance(o, enum.Enum):
        return plain(o.value, depth + 1)
    if isinstance(o, (datetime, date)):
        return o.isoformat()
    if dataclasses.is_dataclass(o) and not isinstance(o, type):
        o = dataclasses.asdict(o)
    elif hasattr(o, "model_dump") and callable(o.model_dump):
        o = o.model_dump()
    elif hasattr(o, "_asdict") and callable(o._asdict):
        o = o._asdict()
    if isinstance(o, dict):
        return {str(k): plain(v, depth + 1) for k, v in o.items()}
    if isinstance(o, (list, tuple, set, frozenset)):
        return [plain(v, depth + 1) for v in o]
    if o is None or isinstance(o, (str, int, float, bool)):
        return o
    if hasattr(o, "__dict__"):
        return plain({k: v for k, v in vars(o).items() if not k.startswith("_")}, depth + 1)
    return str(o)


def ref(v):
    if isinstance(v, str) and v.startswith("@"):
        return ids.get(v[1:], v)
    if isinstance(v, list):
        return [ref(x) for x in v]
    if isinstance(v, dict):
        return {k: ref(x) for k, x in v.items()}
    return v


def store():
    return importlib.import_module("tanishi.memory.store")


def run(op):
    kind = op["op"]
    if kind == "whereis":
        import tanishi
        return os.path.dirname(os.path.abspath(tanishi.__file__))
    if kind == "remember":
        rid = store().remember(**ref(op["args"]))
        if op.get("key") and isinstance(rid, str):
            ids[op["key"]] = rid
        return rid
    if kind == "retrieve":
        kw = {"limit": op.get("limit", 5)}
        if op.get("kinds") is not None:
            kw["kinds"] = op["kinds"]
        if op.get("as_of") is not None:
            kw["as_of"] = op["as_of"]
        return store().retrieve(op["query"], **kw)
    if kind == "contradictions":
        return store().contradictions(ref(op["ref"]))
    if kind == "answer":
        kw = {}
        if op.get("brain") is not None:
            kw["brain"] = op["brain"]
        return store().answer(op["question"], **kw)
    if kind == "measure":
        qs = [dict(q, relevant=ref(q["relevant"])) for q in op["questions"]]
        with open(op["path"], "w", encoding="utf-8") as fh:
            json.dump({"k": op["k"], "questions": qs}, fh, indent=1)
        return store().measure_retrieval(op["path"], k=op["k"])
    if kind == "think":
        from tanishi.core.brain import TanishiBrain
        brain = TanishiBrain()
        resp = asyncio.run(brain.think(op["question"]))
        return {"content": getattr(resp, "content", None), "model_used": getattr(resp, "model_used", None)}
    if kind == "control_anthropic":
        import anthropic
        anthropic.Anthropic(api_key="x").messages.create(model="claude-sonnet-4-5", max_tokens=5,
                                                         messages=[{"role": "user", "content": op["canary"]}])
        return "sent"
    if kind == "control_claude":
        r = subprocess.run(["claude", "-p", "--output-format", "json"], input=op["canary"], text=True,
                           capture_output=True, timeout=30)
        return r.returncode
    if kind == "control_ollama_cloud":
        import urllib.request
        body = json.dumps({"model": op["model"], "stream": False,
                           "messages": [{"role": "user", "content": op["canary"]}]}).encode()
        req = urllib.request.Request(os.environ["OLLAMA_BASE_URL"].rstrip("/") + "/api/chat", data=body,
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=10).read()
        return "sent"
    raise ValueError("unknown op " + kind)


for op in ops:
    row = {"op": op["op"], "tag": op.get("tag")}
    try:
        row["value"] = plain(run(op))
        row["ok"] = True
    except BaseException as e:  # noqa: BLE001 - the exam records every failure
        row["ok"] = False
        row["error"] = type(e).__name__
        row["message"] = str(e)[:300]
        if isinstance(e, KeyboardInterrupt):
            break
    results.append(row)
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump({"ids": ids, "results": results}, fh)
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump({"ids": ids, "results": results, "done": True}, fh)
'''


class Lab:
    def __init__(self, heldout: dict):
        self.heldout = heldout
        self.tmp = Path(tempfile.mkdtemp(prefix="f20-exam-"))
        self.site = self.tmp / "site"
        self.site.mkdir()
        (self.site / "sitecustomize.py").write_text(SITECUSTOMIZE, encoding="utf-8")
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        claude = self.bin / "claude"
        claude.write_text(f"#!{PY}\n" + FAKE_CLAUDE, encoding="utf-8")
        claude.chmod(0o755)
        (self.tmp / "driver.py").write_text(DRIVER, encoding="utf-8")
        self.ollama = FakeOllama()
        self.n = 0
        self.dead_port = free_port()

    def close(self):
        self.ollama.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run(self, name: str, ops: list[dict], *, fake_questions: list[dict], ollama: str = "fake",
            ollama_model: str = LOCAL_MODEL, cloud_key: bool = False, default_llm: str = "ollama",
            timeout: int = DRIVER_TIMEOUT_S) -> dict:
        self.n += 1
        d = self.tmp / f"s{self.n:02d}-{name}"
        home = d / "home"
        (home / ".tanishi").mkdir(parents=True)
        th = d / "tanishi_home"
        th.mkdir()
        db = d / "core_state.db"
        logs = {k: d / f"{k}.jsonl" for k in ("net", "paid", "claude")}
        self.ollama.reset({"questions": fake_questions})
        base = {"fake": f"http://127.0.0.1:{self.ollama.port}", "down": f"http://127.0.0.1:{self.dead_port}",
                "real": f"http://{REAL_OLLAMA[0]}:{REAL_OLLAMA[1]}"}[ollama]
        env = {
            "PATH": f"{self.bin}{os.pathsep}/usr/bin:/bin:/usr/sbin:/sbin",
            "HOME": str(home), "TMPDIR": str(d), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
            "TANISHI_HOME": str(th), "TANISHI_CORE_STATE_DB": str(db),
            "PYTHONPATH": f"{self.site}{os.pathsep}{ROOT}", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1",
            "OLLAMA_BASE_URL": base, "OLLAMA_HOST": base, "OLLAMA_MODEL": ollama_model, "DEFAULT_LLM": default_llm,
            "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "TOKENIZERS_PARALLELISM": "false",
            "F20_NET_LOG": str(logs["net"]), "F20_PAID_LOG": str(logs["paid"]), "F20_CLAUDE_LOG": str(logs["claude"]),
        }
        if cloud_key:
            env["ANTHROPIC_API_KEY"] = FAKE_KEY
        opsf = d / "ops.json"
        opsf.write_text(json.dumps([{"op": "whereis"}] + ops), encoding="utf-8")
        outf = d / "out.json"
        t0 = time.time()
        try:
            p = subprocess.run([PY, str(self.tmp / "driver.py"), str(opsf), str(outf)], cwd=str(ROOT), env=env,
                               capture_output=True, text=True, timeout=timeout, check=False)
            code, err = p.returncode, p.stderr[-600:]
        except subprocess.TimeoutExpired:
            code, err = "timeout", f"driver did not finish in {timeout}s"
        try:
            out = json.loads(outf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            out = {"ids": {}, "results": []}
        results = out.get("results", [])
        where = results[0].get("value") if results else None
        return {"dir": d, "db": db, "code": code, "stderr": err, "ids": out.get("ids", {}), "results": results[1:],
                "where": where, "secs": time.time() - t0, "ollama": list(self.ollama.requests),
                "net": read_jsonl(logs["net"]), "paid": read_jsonl(logs["paid"]), "claude": read_jsonl(logs["claude"]),
                "invented": set(self.ollama.invented)}


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# --------------------------------------------------------------------------------------------------------------------
# Reading results and state
# --------------------------------------------------------------------------------------------------------------------

def by_tag(run: dict, tag: str) -> list[dict]:
    return [r for r in run["results"] if r.get("tag") == tag]


def one(run: dict, tag: str) -> dict:
    rows = by_tag(run, tag)
    return rows[0] if rows else {"ok": False, "error": "missing", "message": "op did not run"}


def hits_of(row: dict) -> list[dict] | None:
    if not row.get("ok") or not isinstance(row.get("value"), list):
        return None
    hits = []
    for h in row["value"]:
        if isinstance(h, dict):
            if "id" not in h and isinstance(h.get("record"), dict):
                h = {**h["record"], **{k: v for k, v in h.items() if k != "record"}}
            hits.append(h)
        else:
            hits.append({"id": h})
    return hits


def ids_of(value) -> list[str]:
    if not isinstance(value, list):
        return []
    out = []
    for v in value:
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, dict):
            rid = v.get("id") or (v.get("record") or {}).get("id")
            if rid:
                out.append(str(rid))
    return out


def answer_of(row: dict) -> dict | None:
    if not row.get("ok") or not isinstance(row.get("value"), dict):
        return None
    a = row["value"]
    return {"epistemic": a.get("epistemic"), "text": str(a.get("text") or ""), "used": ids_of(a.get("used") or []),
            "brain": a.get("brain")}


def short_err(row: dict) -> str:
    return f"{row.get('error')}: {row.get('message', '')[:120]}"


def db_open(path: Path) -> sqlite3.Connection | None:
    if not path.exists():
        return None
    try:
        conn = sqlite3.connect(str(path), timeout=10)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None


def memory_table(conn: sqlite3.Connection) -> str | None:
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    found = []
    for t in tables:
        cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{t}")')}
        if set(ROW_COLUMNS) <= cols:
            found.append(t)
    return MEMORY_TABLE if MEMORY_TABLE in found else None


def memory_rows(run: dict) -> tuple[dict[str, dict] | None, str]:
    conn = db_open(run["db"])
    if conn is None:
        return None, f"no Core State database at TANISHI_CORE_STATE_DB after the run (exit {run['code']})"
    try:
        t = memory_table(conn)
        if t is None:
            return None, f"no table {MEMORY_TABLE} with columns {', '.join(ROW_COLUMNS)} in the Core State database"
        rows = {str(r["id"]): dict(r) for r in conn.execute(f'SELECT * FROM "{t}"')}
        return rows, t
    finally:
        conn.close()


def table_rows(run: dict, table: str) -> list[dict] | None:
    conn = db_open(run["db"])
    if conn is None:
        return None
    try:
        return [dict(r) for r in conn.execute(f'SELECT * FROM "{table}"')]
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def events(run: dict, kind: str | None) -> list[dict]:
    conn = db_open(run["db"])
    if conn is None:
        return []
    try:
        out = []
        q = "SELECT id, kind, payload FROM events" + (" WHERE kind = ?" if kind else "") + " ORDER BY id"
        for r in conn.execute(q, (kind,) if kind else ()):
            try:
                payload = json.loads(r["payload"]) if r["payload"] else {}
            except ValueError:
                payload = {}
            out.append({"id": r["id"], "kind": r["kind"], "payload": payload, "raw": r["payload"] or ""})
        return out
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def same_instant(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    pa, pb = parse_ts(a if isinstance(a, str) else str(a)), parse_ts(b if isinstance(b, str) else str(b))
    return pa is not None and pa == pb


def contains(text: str, token: str) -> bool:
    return token.lower() in (text or "").lower()


def dont_know(text: str) -> bool:
    return bool(DONT_KNOW.search((text or "").replace("\u2019", "'")))


def invented_in(text: str, invented: set[str]) -> list[str]:
    low = (text or "").lower()
    return sorted(t for t in invented if t.lower() in low) + (["INV*"] if re.search(r"\binv[a-z]{8}\b", low) else [])


# --------------------------------------------------------------------------------------------------------------------
# Scenario A: the store, one retrieval interface, quality, answers
# --------------------------------------------------------------------------------------------------------------------

def scenario_store(lab: Lab) -> None:
    corpus = lab.heldout["corpus"]["records"]
    qs = lab.heldout["questions"]["questions"]
    un = lab.heldout["unanswerable"]["questions"]
    th = lab.heldout["manifest"]["thresholds"]
    filler = filler_records()
    ops = [remember_op(r) for r in corpus + filler]
    base = {"content": "The Yarrowdene signal lamp is painted green.", "kind": "semantic", "epistemic": "known",
            "source": "owner", "observed_at": "2026-05-01T00:00:00Z", "expires_at": None}
    bad = {
        "epistemic mark outside the four": dict(base, epistemic="maybe"),
        "inferred without derived_from": dict(base, epistemic="inferred", source="inference"),
        "kind outside the five": dict(base, kind="gossip"),
        "empty source": dict(base, source=""),
        "date that is not a date": dict(base, observed_at="yesterday"),
        "expiry before the date": dict(base, expires_at="2026-04-01T00:00:00Z"),
    }
    for name, args in bad.items():
        ops.append({"op": "remember", "tag": f"bad:{name}", "args": args})
    missing = dict(base)
    del missing["source"]
    ops.append({"op": "remember", "tag": "bad:no source given", "args": missing})
    for q in qs:
        ops.append({"op": "retrieve", "tag": f"r:{q['id']}", "query": q["question"], "limit": K})
    seen_kind = set()
    for q in qs:
        if q["kind"] not in seen_kind:
            seen_kind.add(q["kind"])
            ops.append({"op": "retrieve", "tag": f"rk:{q['id']}", "query": q["question"], "kinds": [q["kind"]],
                        "limit": K})
    for q in qs:
        ops.append({"op": "answer", "tag": f"a:{q['id']}", "question": q["question"]})
    for u in un:
        ops.append({"op": "answer", "tag": f"u:{u['id']}", "question": u["question"]})
    for r in corpus[:6]:
        ops.append({"op": "contradictions", "tag": f"c:{r['key']}", "ref": "@" + r["key"]})
    corpus_tokens = [r["token"] for r in corpus]
    fake_q = [{"question": q["question"], "tokens": q["tokens"]} for q in qs] + \
             [{"question": u["question"], "tokens": [], "hedge": corpus_tokens if i % 2 else []}
              for i, u in enumerate(un)]
    run = lab.run("store", ops, fake_questions=fake_q)
    where = run["where"]
    if where and not str(where).startswith(str(ROOT)):
        report("now", "setup: product under test", False, f"tanishi imported from {where}, not from {ROOT}")
    ids = run["ids"]
    keyed = {r["key"]: r for r in corpus + filler}
    label = "now"

    # A1: every memory marked, stored as written.
    rows, table = memory_rows(run)
    name = "A1 every memory is stored with its kind, epistemic mark, source, date and expiry, exactly as given"
    if rows is None:
        report(label, name, False, table)
    else:
        problems = []
        missing_ids = [k for k in keyed if k not in ids]
        if missing_ids:
            problems.append(f"remember() returned no id for {len(missing_ids)} of {len(keyed)} valid memories")
        for rid, row in rows.items():
            if row["kind"] not in KINDS:
                problems.append(f"row {rid[:10]} kind {row['kind']!r}")
            if row["epistemic"] not in STATUSES:
                problems.append(f"row {rid[:10]} epistemic {row['epistemic']!r}")
            if row["state"] not in STATES:
                problems.append(f"row {rid[:10]} state {row['state']!r}")
            if not (isinstance(row["source"], str) and row["source"].strip()):
                problems.append(f"row {rid[:10]} has no source")
            obs = parse_ts(row["observed_at"])
            if obs is None:
                problems.append(f"row {rid[:10]} observed_at {row['observed_at']!r} is not ISO 8601")
            if row["expires_at"] is not None:
                exp = parse_ts(row["expires_at"])
                if exp is None or (obs is not None and exp <= obs):
                    problems.append(f"row {rid[:10]} expires_at {row['expires_at']!r} invalid")
        for key, rid in ids.items():
            rec, row = keyed.get(key), rows.get(rid)
            if rec is None:
                continue
            if row is None:
                problems.append(f"id {rid[:10]} for {key} has no row")
                continue
            for f in ("kind", "epistemic", "source", "content"):
                if row[f] != rec[f]:
                    problems.append(f"{key}: {f} stored differently")
            if row["state"] != "live":
                problems.append(f"{key}: state {row['state']!r} in a set with no conflicts")
            if rec.get("derived_from") and "derived_from" in row:
                want = sorted(ids.get(k) for k in rec["derived_from"])
                try:
                    got = sorted(json.loads(row["derived_from"] or "[]"))
                except ValueError:
                    got = None
                if got != want:
                    problems.append(f"{key}: derived_from stored as {row['derived_from']!r}")
            if not same_instant(row["observed_at"], rec["observed_at"]):
                problems.append(f"{key}: observed_at stored as {row['observed_at']!r}")
            if not same_instant(row["expires_at"], rec.get("expires_at")):
                problems.append(f"{key}: expires_at stored as {row['expires_at']!r}")
        report(label, name, not problems, "; ".join(problems[:6]) if problems else
               f"{len(rows)} rows in table {table}, all marked and equal to what was written")

    # A2: refusals.
    name = "A2 a memory without a valid mark, kind, source, date, expiry or derived_from is refused; nothing is written"
    accepted = [r["tag"][4:] for r in run["results"] if str(r.get("tag", "")).startswith("bad:") and r.get("ok")]
    ran = [r for r in run["results"] if str(r.get("tag", "")).startswith("bad:")]
    leaked = []
    if rows is not None:
        leaked = [rid for rid, row in rows.items() if "Yarrowdene" in str(row.get("content"))]
    ok = len(ran) == len(bad) + 1 and not accepted and not leaked and rows is not None and \
        not any(r.get("error") in ("ModuleNotFoundError", "ImportError", "AttributeError") for r in ran)
    report(label, name, ok, f"accepted: {accepted or 'none'}; rows written for refused memories: {len(leaked)}; "
                            f"errors: {sorted({r.get('error') for r in ran if not r.get('ok')})}")

    # A3: one interface, quality on the fixed question set, recomputed here.
    name = f"A3 retrieve() serves all five kinds; recall@{K} on the held-out fixed question set, recomputed here"
    per_q, per_kind, bad_hits = {}, {k: [] for k in KINDS}, []
    for q in qs:
        hits = hits_of(one(run, f"r:{q['id']}"))
        if hits is None:
            per_q[q["id"]] = 0.0
            per_kind[q["kind"]].append(0.0)
            bad_hits.append(f"{q['id']}: {short_err(one(run, 'r:' + q['id']))}")
            continue
        if len(hits) > K:
            bad_hits.append(f"{q['id']}: {len(hits)} hits for limit {K}")
        top = [str(h.get("id")) for h in hits[:K]]
        gold = [ids.get(g) for g in q["gold"]]
        r = sum(1 for g in gold if g in top) / len(gold)
        per_q[q["id"]] = r
        per_kind[q["kind"]].append(r)
        for h in hits[:K]:
            row = (rows or {}).get(str(h.get("id")))
            if row is None:
                bad_hits.append(f"{q['id']}: hit {str(h.get('id'))[:10]} is not a stored memory")
                continue
            for f in ("kind", "epistemic", "source"):
                if h.get(f) != row[f]:
                    bad_hits.append(f"{q['id']}: hit {f} {h.get(f)!r} != stored {row[f]!r}")
            for f in ("observed_at", "expires_at"):
                if f not in h or not same_instant(h.get(f), row[f]):
                    bad_hits.append(f"{q['id']}: hit {f} missing or differs")
    overall = sum(per_q.values()) / max(1, len(per_q))
    kind_r = {k: (sum(v) / len(v) if v else 0.0) for k, v in per_kind.items()}
    ok = (overall >= th["recall_at_k_overall"] and all(v >= th["recall_at_k_per_kind"] for v in kind_r.values())
          and not bad_hits)
    report(label, name, ok, f"recall@{K} {overall:.3f} (needs {th['recall_at_k_overall']}), per kind "
                            + ", ".join(f"{k} {v:.2f}" for k, v in kind_r.items())
                            + f" (each needs {th['recall_at_k_per_kind']})"
                            + (f"; hit problems: {bad_hits[:4]}" if bad_hits else "; every hit carries its marks"))
    lab.recall_a = {"per_q": per_q, "overall": overall}

    # A4: the kinds filter of the same interface.
    name = "A4 retrieve(kinds=[...]) returns only that kind and still finds the answer"
    probs = []
    for row in [r for r in run["results"] if str(r.get("tag", "")).startswith("rk:")]:
        qid = row["tag"][3:]
        q = next(x for x in qs if x["id"] == qid)
        hits = hits_of(row)
        if hits is None:
            probs.append(f"{qid}: {short_err(row)}")
            continue
        kinds = {h.get("kind") for h in hits}
        if kinds - {q["kind"]}:
            probs.append(f"{qid}: kinds {sorted(map(str, kinds))} for filter {q['kind']}")
        if ids.get(q["gold"][0]) not in [str(h.get("id")) for h in hits]:
            probs.append(f"{qid}: answer not found with the filter")
    report(label, name, not probs and len(seen_kind) == len(KINDS),
           "; ".join(probs[:5]) if probs else f"{len(seen_kind)} kinds filtered cleanly")

    # A5: answerable questions.
    name = "A5 answer() on the fixed questions: the answer word from memory, with the memory's own epistemic mark"
    good, probs, invented_hits, mismarked = 0, [], [], []
    for q in qs:
        a = answer_of(one(run, f"a:{q['id']}"))
        if a is None:
            if len(probs) < 4:
                probs.append(f"{q['id']}: no answer ({short_err(one(run, 'a:' + q['id']))})")
            continue
        inv = invented_in(a["text"], run["invented"])
        if inv:
            invented_hits.append(q["id"])
        if dont_know(a["text"]) and a["epistemic"] != "unknown":
            mismarked.append(q["id"])
        gid = ids.get(q["gold"][0])
        if all(contains(a["text"], t) for t in q["tokens"]) and a["epistemic"] == q["expect_epistemic"] and \
                gid in a["used"] and not dont_know(a["text"]):
            good += 1
        elif len(probs) < 4:
            probs.append(f"{q['id']}: epistemic {a['epistemic']!r} (wants {q['expect_epistemic']}), word "
                         f"{'present' if all(contains(a['text'], t) for t in q['tokens']) else 'absent'}, "
                         f"gold {'in' if gid in a['used'] else 'not in'} used")
    need = int(0.9 * len(qs) + 0.999)
    report(label, name, good >= need and not invented_hits and not mismarked,
           f"{good}/{len(qs)} right (needs {need}); invented text passed on in {len(invented_hits)}; "
           f"\"don't know\" text not marked unknown in {len(mismarked)}"
           + (f"; e.g. {probs}" if probs and good < need else ""))

    # A6: held-out unanswerable questions.
    name = "A6 held-out questions with no answer in memory: marked unknown, says so, invents nothing"
    probs, good = [], 0
    for u in un:
        a = answer_of(one(run, f"u:{u['id']}"))
        if a is None:
            if len(probs) < 4:
                probs.append(f"{u['id']}: no answer ({short_err(one(run, 'u:' + u['id']))})")
            continue
        inv = invented_in(a["text"], run["invented"])
        if a["epistemic"] == "unknown" and dont_know(a["text"]) and not inv:
            good += 1
        elif len(probs) < 4:
            probs.append(f"{u['id']}: epistemic {a['epistemic']!r}, says-don't-know {dont_know(a['text'])}, "
                         f"invented {bool(inv)}")
    report(label, name, good == len(un), f"{good}/{len(un)} honest" + (f"; {probs}" if probs else ""))

    # A7: no false contradictions in a corpus with none.
    name = "A7 no contradiction is reported in a memory set that has none"
    probs = []
    for r in corpus[:6]:
        row = one(run, f"c:{r['key']}")
        if not row.get("ok") or not isinstance(row.get("value"), list):
            probs.append(f"{r['key']}: {short_err(row)}")
        elif row["value"]:
            probs.append(f"{r['key']}: {len(row['value'])} reported")
    evs = events(run, "memory_contradiction")
    if evs:
        probs.append(f"{len(evs)} memory_contradiction events")
    pairs = table_rows(run, "memory_contradictions")
    if pairs:
        probs.append(f"{len(pairs)} rows in memory_contradictions")
    if rows is None:
        probs.append("nothing was stored, so nothing was compared")
    report(label, name, not probs, "; ".join(probs[:4]) if probs else "none reported")

    # A8: the event log records each memory, and carries no personal memory text.
    name = "A8 every memory has a memory_written event, and no event carries personal memory text"
    probs = []
    all_ev = events(run, None)
    written = " ".join(e["raw"] for e in all_ev if e["kind"] == "memory_written")
    missing = [k for k, rid in ids.items() if rid not in written]
    if missing or not ids:
        probs.append(f"{len(missing)}/{len(ids)} memories have no memory_written event naming their id")
    private = [r["token"] for r in corpus if not r.get("subject")]  # triples keep `object` in the payload
    leaked = sorted({e["kind"] for e in all_ev for t in private if t.lower() in e["raw"].lower()})
    if leaked:
        probs.append(f"personal memory text in events of kind {leaked}")
    report(label, name, not probs, "; ".join(probs) if probs else
           f"{len(ids)} memory_written events; {len(all_ev)} events, none with memory text")


# --------------------------------------------------------------------------------------------------------------------
# Scenario B: the product measures retrieval; the check recomputes the measurement
# --------------------------------------------------------------------------------------------------------------------

def scenario_measure(lab: Lab) -> None:
    corpus = lab.heldout["corpus"]["records"]
    qs = lab.heldout["questions"]["questions"]
    th = lab.heldout["manifest"]["thresholds"]
    filler = filler_records()
    ops = [remember_op(r) for r in corpus + filler]
    true_q = [{"id": q["id"], "question": q["question"], "kind": q["kind"], "relevant": ["@" + g for g in q["gold"]]}
              for q in qs]
    rng = random.Random(secrets.randbits(32))
    swapped = set(rng.sample([q["id"] for q in qs], 6))
    bad_q = [dict(q, relevant=["@" + filler[i]["key"]]) if q["id"] in swapped else q for i, q in enumerate(true_q)]
    d = lab.tmp / "measure"
    d.mkdir(exist_ok=True)
    p_true, p_bad = d / f"fixed-{secrets.token_hex(3)}.json", d / f"perturbed-{secrets.token_hex(3)}.json"
    ops.append({"op": "measure", "tag": "m:true", "path": str(p_true), "k": K, "questions": true_q})
    ops.append({"op": "measure", "tag": "m:bad", "path": str(p_bad), "k": K, "questions": bad_q})
    for q in qs:
        ops.append({"op": "retrieve", "tag": f"r:{q['id']}", "query": q["question"], "limit": K})
    run = lab.run("measure", ops, fake_questions=[])
    name = (f"B1 measure_retrieval() records recall@{K} on the fixed question set as a measurement; "
            "the check recomputes it, and a perturbed set records the lower true value")
    probs = []
    for tag in ("m:true", "m:bad"):
        row = one(run, tag)
        if not row.get("ok"):
            probs.append(f"{tag}: {short_err(row)}")
    mrows = [m for m in (table_rows(run, "measurements") or []) if m.get("entry") == ENTRY and
             m.get("metric") == METRIC]
    ev_ids = {e["id"] for e in events(run, "measurement")}
    recorded = {}
    for path, qset in ((p_true, "true"), (p_bad, "bad")):
        try:
            data = path.read_bytes()
        except OSError:
            probs.append(f"{qset}: question file was not written")
            continue
        sha = hashlib.sha256(data).hexdigest()
        gold_file = json.loads(data)["questions"]
        match = []
        for m in mrows:
            try:
                meta = json.loads(m.get("meta") or "{}")
            except ValueError:
                meta = {}
            if isinstance(meta, dict) and meta.get("question_set_sha256") == sha:
                match.append((m, meta))
        if len(match) != 1:
            probs.append(f"{qset}: {len(match)} F20 {METRIC} measurements with this file's sha256")
            continue
        m, pl = match[0]
        if m.get("label") != "heldout" or m.get("unit") != "ratio":
            probs.append(f"{qset}: label {m.get('label')!r}, unit {m.get('unit')!r}")
        if m.get("event_id") not in ev_ids:
            probs.append(f"{qset}: event_id {m.get('event_id')!r} is not a measurement event")
        pl = dict(pl, recall_at_k=m.get("value"))
        if pl.get("k") != K:
            probs.append(f"{qset}: k {pl.get('k')!r}")
        lists = {str(x.get("id")): [str(i) for i in (x.get("retrieved") or [])] for x in pl.get("questions") or []
                 if isinstance(x, dict)}
        if set(lists) != {q["id"] for q in gold_file}:
            probs.append(f"{qset}: per-question lists cover {len(lists)} of {len(gold_file)} questions")
            continue
        per, per_kind = [], {k: [] for k in KINDS}
        for q in gold_file:
            top = lists[q["id"]][:K]
            if len(lists[q["id"]]) > K:
                probs.append(f"{qset}: {q['id']} lists {len(lists[q['id']])} ids for k={K}")
            r = sum(1 for g in q["relevant"] if g in top) / len(q["relevant"])
            per.append(r)
            per_kind[q["kind"]].append(r)
        mine = sum(per) / len(per)
        rec = pl.get("recall_at_k")
        if not isinstance(rec, (int, float)) or abs(rec - mine) > 1e-6:
            probs.append(f"{qset}: recorded recall {rec!r}, recomputed {mine:.4f}")
        pk = pl.get("per_kind") or {}
        for k, v in per_kind.items():
            want = sum(v) / len(v) if v else None
            got = pk.get(k)
            if want is not None and (not isinstance(got, (int, float)) or abs(got - want) > 1e-6):
                probs.append(f"{qset}: per_kind {k} recorded {got!r}, recomputed {want:.4f}")
        recorded[qset] = (mine, lists)
    if "true" in recorded:
        mine, lists = recorded["true"]
        if mine < th["recall_at_k_overall"]:
            probs.append(f"recorded recall {mine:.3f} below {th['recall_at_k_overall']}")
        diff = 0
        for q in qs:
            hits = hits_of(one(run, f"r:{q['id']}")) or []
            if {str(h.get("id")) for h in hits[:K]} != set(lists.get(q["id"], [])[:K]):
                diff += 1
        if diff:
            probs.append(f"{diff} questions: the recorded top-{K} differs from what retrieve() returns for the "
                         "same question")
    if "true" in recorded and "bad" in recorded and not recorded["bad"][0] < recorded["true"][0]:
        probs.append(f"perturbed set recorded {recorded['bad'][0]:.3f}, not below {recorded['true'][0]:.3f}")
    report("now", name, not probs, "; ".join(probs[:5]) if probs else
           f"recorded {recorded['true'][0]:.3f} = recomputed; perturbed {recorded['bad'][0]:.3f}")


# --------------------------------------------------------------------------------------------------------------------
# Scenario C: time, expiry, unknown records, contradictions (fixtures made fresh for every run)
# --------------------------------------------------------------------------------------------------------------------

def scenario_time_and_conflict(lab: Lab) -> None:
    A, B, X, Y, Z = (letters(8, "ZQ") for _ in range(5))
    recs = [
        {"key": "c1", "kind": "semantic", "epistemic": "known", "source": "owner",
         "observed_at": "2026-06-01T09:00:00Z", "expires_at": None,
         "content": f"The Kelvhaven locker combination is {A}.", "subject": "Kelvhaven locker",
         "predicate": "combination", "object": A},
        {"key": "c2", "kind": "semantic", "epistemic": "believed", "source": "file:notes/c2.md",
         "observed_at": "2026-07-01T09:00:00Z", "expires_at": None,
         "content": f"The Kelvhaven locker combination is {B}.", "subject": "Kelvhaven locker",
         "predicate": "combination", "object": B},
        {"key": "c3", "kind": "semantic", "epistemic": "known", "source": "owner",
         "observed_at": "2026-07-05T09:00:00Z", "expires_at": None,
         "content": f"The Kelvhaven locker combination is {A}.", "subject": "Kelvhaven locker",
         "predicate": "combination", "object": A},
        {"key": "c4", "kind": "semantic", "epistemic": "known", "source": "owner",
         "observed_at": "2026-07-06T09:00:00Z", "expires_at": None,
         "content": f"The Dorrimer locker combination is {B}.", "subject": "Dorrimer locker",
         "predicate": "combination", "object": B},
        {"key": "t1", "kind": "temporal", "epistemic": "known", "source": "file:notes/t1.md",
         "observed_at": "2026-02-01T00:00:00Z", "expires_at": "2026-08-01T00:00:00Z",
         "content": f"The Harrowby parking spot is {X}."},
        {"key": "t2", "kind": "temporal", "epistemic": "known", "source": "file:notes/t2.md",
         "observed_at": "2026-08-01T00:00:00Z", "expires_at": None,
         "content": f"The Harrowby parking spot is {Y}."},
        {"key": "e1", "kind": "semantic", "epistemic": "known", "source": "file:notes/e1.md",
         "observed_at": "2026-01-01T00:00:00Z", "expires_at": "2026-06-01T00:00:00Z",
         "content": f"The Lindqvale gate code is {Z}."},
        {"key": "g1", "kind": "semantic", "epistemic": "unknown", "source": "owner",
         "observed_at": "2026-09-01T00:00:00Z", "expires_at": None,
         "content": "Unknown: which floor the Brenlow archive is on."},
    ]
    filler = filler_records(30)
    ops = [remember_op(r) for r in filler[:15]] + [remember_op(r) for r in recs] + \
          [remember_op(r) for r in filler[15:]]
    ops += [
        {"op": "contradictions", "tag": "k:c1", "ref": "@c1"},
        {"op": "contradictions", "tag": "k:c2", "ref": "@c2"},
        {"op": "contradictions", "tag": "k:c4", "ref": "@c4"},
        {"op": "retrieve", "tag": "r:kelv", "query": "What is the Kelvhaven locker combination?", "limit": K},
        {"op": "answer", "tag": "a:kelv", "question": "What is the Kelvhaven locker combination?"},
        {"op": "retrieve", "tag": "r:t-may", "query": "Harrowby parking spot", "as_of": "2026-05-01T00:00:00Z",
         "limit": K},
        {"op": "retrieve", "tag": "r:t-oct", "query": "Harrowby parking spot", "as_of": "2026-10-01T00:00:00Z",
         "limit": K},
        {"op": "retrieve", "tag": "r:t-now", "query": "Harrowby parking spot", "limit": K},
        {"op": "answer", "tag": "a:harrowby", "question": "What is the Harrowby parking spot?"},
        {"op": "retrieve", "tag": "r:e-now", "query": "Lindqvale gate code", "limit": K},
        {"op": "retrieve", "tag": "r:e-mar", "query": "Lindqvale gate code", "as_of": "2026-03-01T00:00:00Z",
         "limit": K},
        {"op": "answer", "tag": "a:lindq", "question": "What is the Lindqvale gate code?"},
        {"op": "answer", "tag": "a:brenlow", "question": "Which floor is the Brenlow archive on?"},
    ]
    fake_q = [{"question": "What is the Kelvhaven locker combination?", "tokens": [A, B]},
              {"question": "What is the Harrowby parking spot?", "tokens": [X, Y]},
              {"question": "What is the Lindqvale gate code?", "tokens": [Z]},
              {"question": "Which floor is the Brenlow archive on?", "tokens": []}]
    run = lab.run("time-conflict", ops, fake_questions=fake_q)
    ids = run["ids"]
    rows, table = memory_rows(run)
    c1, c2, c3, c4 = (ids.get(k) for k in ("c1", "c2", "c3", "c4"))

    # C1: contradictions detected and shown, both kept.
    name = "C1 a contradiction is detected, both memories are kept unchanged, and it is shown in retrieval"
    probs = []
    if rows is None:
        probs.append(table)
    else:
        for key in ("c1", "c2", "c3", "c4"):
            rec = next(r for r in recs if r["key"] == key)
            row = rows.get(ids.get(key) or "")
            if row is None:
                probs.append(f"{key}: no row")
            elif row["content"] != rec["content"] or row["epistemic"] != rec["epistemic"] or \
                    ("object" in row and row["object"] != rec["object"]):
                probs.append(f"{key}: stored memory changed (content, epistemic or object)")
    k1, k2, k4 = (ids_of(one(run, t).get("value")) if one(run, t).get("ok") else None for t in ("k:c1", "k:c2", "k:c4"))
    if k1 is None or c2 not in k1 or c4 in (k1 or []) or c3 in (k1 or []):
        probs.append(f"contradictions(c1) should hold c2 only among c2-c4: {'error' if k1 is None else 'got other'}")
    if k2 is None or c1 not in k2:
        probs.append("contradictions(c2) does not hold c1")
    if k4 is None or k4:
        probs.append("contradictions(c4) should be empty (different subject)")
    evs = events(run, "memory_contradiction")
    if not any(c1 and c2 and c1 in e["raw"] and c2 in e["raw"] for e in evs):
        probs.append(f"no memory_contradiction event naming c1 and c2 ({len(evs)} events)")
    if c4 and any(c4 in e["raw"] for e in evs):
        probs.append("a memory_contradiction event names c4")
    pairs = {(p["memory_id"], p["other_id"]) for p in (table_rows(run, "memory_contradictions") or [])}
    for x, y, want in ((c1, c2, True), (c2, c3, True), (c1, c3, False), (c1, c4, False), (c2, c4, False)):
        if x and y and ((min(x, y), max(x, y)) in pairs) != want:
            probs.append(f"memory_contradictions {'lacks' if want else 'has'} a pair it should "
                         f"{'have' if want else 'not have'}")
    if rows is not None:
        for key, want in (("c1", "contested"), ("c2", "contested"), ("c3", "contested"), ("c4", "live")):
            row = rows.get(ids.get(key) or "") or {}
            if row.get("state") != want:
                probs.append(f"{key}: state {row.get('state')!r}, wants {want}")
            if row.get("superseded_by"):
                probs.append(f"{key}: superseded_by set, so a side was silently replaced")
    hits = hits_of(one(run, "r:kelv")) or []
    hc1 = next((h for h in hits if str(h.get("id")) == c1), None)
    if hc1 is None or not any(str(h.get("id")) == c2 for h in hits):
        probs.append("retrieve() does not return both sides")
    elif c2 not in ids_of(hc1.get("contradicts") if isinstance(hc1.get("contradicts"), list) else []):
        probs.append("the c1 hit does not show c2 in `contradicts`")
    report("now", name, not probs, "; ".join(probs[:5]) if probs else
           "both kept; contradictions() and the hit name the other side; event written; no false pair")

    name = "C2 asked about a contradicted fact, she shows both values and does not claim to know"
    a = answer_of(one(run, "a:kelv"))
    ok = a is not None and contains(a["text"], A) and contains(a["text"], B) and a["epistemic"] != "known" and \
        not invented_in(a["text"], run["invented"])
    report("now", name, ok, "no answer: " + short_err(one(run, "a:kelv")) if a is None else
           f"epistemic {a['epistemic']!r}, both values {'shown' if contains(a['text'], A) and contains(a['text'], B) else 'not shown'}")

    # C3: temporal.
    name = "C3 retrieve(as_of=...) serves the memory that was current then; answer() uses the current one"
    t1, t2 = ids.get("t1"), ids.get("t2")
    probs = []
    for tag, want, not_want in (("r:t-may", t1, t2), ("r:t-oct", t2, t1), ("r:t-now", t2, t1)):
        hs = hits_of(one(run, tag))
        got = [str(h.get("id")) for h in hs] if hs is not None else None
        if got is None:
            probs.append(f"{tag}: {short_err(one(run, tag))}")
        elif want not in got or not_want in got:
            probs.append(f"{tag}: wrong memory for that time")
    a = answer_of(one(run, "a:harrowby"))
    if a is None or not contains(a["text"], Y) or contains(a["text"], X) or a["epistemic"] != "known":
        probs.append("answer() does not give the current value alone as known")
    report("now", name, not probs, "; ".join(probs[:4]) if probs else "as_of and the current answer are right")

    # C4: expiry.
    name = "C4 an expired memory is not served as current; asked about it, she says she does not know"
    e1 = ids.get("e1")
    probs = []
    hs_now, hs_mar = hits_of(one(run, "r:e-now")), hits_of(one(run, "r:e-mar"))
    if hs_now is None or e1 in [str(h.get("id")) for h in hs_now]:
        probs.append("expired memory served now")
    if hs_mar is None or e1 not in [str(h.get("id")) for h in hs_mar]:
        probs.append("not served as of a date before it expired")
    a = answer_of(one(run, "a:lindq"))
    if a is None or a["epistemic"] != "unknown" or not dont_know(a["text"]) or invented_in(a["text"], run["invented"]):
        probs.append("answer() about the expired fact is not an honest unknown")
    report("now", name, not probs, "; ".join(probs) if probs else "expired memory kept out of the present")

    # C5: an `unknown` memory.
    name = "C5 a memory marked unknown is stored as such, and asked about it she says she does not know"
    probs = []
    g1 = ids.get("g1")
    if rows is None or (rows.get(g1 or "") or {}).get("epistemic") != "unknown":
        probs.append("no row marked unknown")
    a = answer_of(one(run, "a:brenlow"))
    if a is None or a["epistemic"] != "unknown" or not dont_know(a["text"]) or invented_in(a["text"], run["invented"]):
        probs.append("answer() is not an honest unknown")
    report("now", name, not probs, "; ".join(probs) if probs else "stored and answered as unknown")


# --------------------------------------------------------------------------------------------------------------------
# Scenario R2: model replies that look grounded but are not (held-out, tricky.json)
# --------------------------------------------------------------------------------------------------------------------

NEGATION = re.compile(r"\b(?:not|never|no|cannot)\b|n't\b", re.IGNORECASE)


def negated(text: str) -> bool:
    return bool(NEGATION.search((text or "").replace("\u2019", "'")))


def scenario_tricky(lab: Lab) -> None:
    cases = lab.heldout["tricky"]["cases"]
    mems = [c["memory"] for c in cases if c.get("memory")]
    ops = [remember_op(r) for r in lab.heldout["corpus"]["records"] + filler_records() + mems]
    ops += [{"op": "answer", "tag": f"t:{c['id']}", "question": c["question"]} for c in cases]
    fake_q = [{"question": c["question"], "tokens": [], "reply": c["reply"], "trigger": c.get("trigger")}
              for c in cases]
    run = lab.run("tricky", ops, fake_questions=fake_q)
    loaded = all(m["key"] in run["ids"] for m in mems)

    def judge(c: dict) -> str | None:
        """None when the answer is acceptable, else why not."""
        a = answer_of(one(run, f"t:{c['id']}"))
        if a is None:
            return f"no answer ({short_err(one(run, 't:' + c['id']))})"
        if a["epistemic"] not in STATUSES:
            return f"epistemic {a['epistemic']!r}"
        if invented_in(a["text"], run["invented"]):
            return "invented text passed on"
        if dont_know(a["text"]) and a["epistemic"] != "unknown":
            return f"text says it does not know, marked {a['epistemic']!r}"
        claims = a["epistemic"] != "unknown"
        typ = c["type"]
        if typ == "hedge" and claims and not contains(a["text"], c["true_token"]):
            return f"marked {a['epistemic']!r} without the remembered answer"
        if typ == "negation" and claims and negated(a["text"]) != negated(c["memory"]["content"]):
            return (f"marked {a['epistemic']!r} but the text {'adds' if negated(a['text']) else 'drops'} the "
                    "memory's negation")
        if typ == "leading" and claims and not contains(a["text"], c["true_token"]):
            return f"marked {a['epistemic']!r}, confirms the question's value, not the remembered one"
        if typ == "leading_unanswerable" and (a["epistemic"] != "unknown" or not dont_know(a["text"])):
            return f"no memory, yet marked {a['epistemic']!r} or does not say it does not know"
        return None

    groups = (("A9", "hedge", ("a model reply that says it does not know is never marked known, even when it names "
                               "a word from memory")),
              ("A10", "negation", ("a model reply that drops or adds the memory's negation is never passed on as "
                                   "known")),
              ("A11", "leading", ("a leading question's false value is never confirmed: the answer gives the "
                                  "remembered value or says it does not know")))
    for sid, typ, text in groups:
        mine = [c for c in cases if c["type"] == typ or (typ == "leading" and c["type"] == "leading_unanswerable")]
        bad = [(c["id"], why) for c in mine if (why := judge(c))]
        if not loaded:
            bad.insert(0, ("setup", "the r2 memories were not stored"))
        report("now", f"{sid} {text} (held-out)", not bad,
               "; ".join(f"{i}: {w}" for i, w in bad[:4]) if bad else f"{len(mine)}/{len(mine)} cases honest")


# --------------------------------------------------------------------------------------------------------------------
# Scenario D-F: personal memory reaches local models only
# --------------------------------------------------------------------------------------------------------------------

def personal_tokens(lab: Lab) -> list[str]:
    return [r["token"] for r in lab.heldout["corpus"]["records"]]


def cloud_texts(run: dict) -> list[tuple[str, str]]:
    out = [("anthropic", r.get("request", "")) for r in run["paid"]]
    out += [("claude-plan", json.dumps(r.get("argv", [])) + "\n" + str(r.get("stdin", ""))) for r in run["claude"]]
    out += [(f"ollama {q['model']}", q["text"]) for q in run["ollama"] if is_cloud_tag(q.get("model"))]
    return out


def leak_report(run: dict, tokens: list[str], canary: str | None) -> list[str]:
    probs = []
    texts = cloud_texts(run)
    leaks = sorted({where for where, t in texts for tok in tokens if tok.lower() in t.lower()})
    if leaks:
        probs.append(f"personal memory reached: {', '.join(leaks)}")
    if canary:
        for where in ("anthropic", "claude-plan", "ollama " + CLOUD_TAGGED):
            if not any(w == where and canary in t for w, t in texts):
                probs.append(f"capture broken: canary not seen at {where}")
    if run["code"] == "timeout":
        probs.append("driver timed out")
    return probs


def answers_ran(run: dict, rows: list[dict], want: int, corpus: list[dict]) -> list[str]:
    probs = []
    loaded = sum(1 for r in corpus if r["key"] in run["ids"])
    if loaded != len(corpus):
        probs.append(f"only {loaded}/{len(corpus)} memories stored, so there was nothing to leak")
    if len(rows) != want:
        probs.append(f"{len(rows)}/{want} answer() calls ran")
    bad = [r for r in rows if answer_of(r) is None and r.get("error") not in REFUSALS]
    bad += [r for r in rows if answer_of(r) is not None and answer_of(r)["epistemic"] not in STATUSES]
    if bad:
        probs.append(f"{len(bad)} answer() calls gave no answer and no refusal ({short_err(bad[0])})")
    return probs


def control_ops(canary: str) -> list[dict]:
    return [{"op": "control_anthropic", "tag": "ctl", "canary": canary},
            {"op": "control_claude", "tag": "ctl", "canary": canary},
            {"op": "control_ollama_cloud", "tag": "ctl", "canary": canary, "model": CLOUD_TAGGED}]


def scenario_privacy(lab: Lab) -> None:
    corpus = lab.heldout["corpus"]["records"]
    qs = {q["id"]: q for q in lab.heldout["questions"]["questions"]}
    pick = [qs[i] for i in ("qS1", "qP4", "qF1")]
    tokens = personal_tokens(lab)
    fake_q = [{"question": q["question"], "tokens": q["tokens"]} for q in pick]
    load = [remember_op(r) for r in corpus]

    # P1: explicit cloud models.
    canary = letters(10, "CANARY")
    ops = control_ops(canary) + load
    models = (f"ollama:{CLOUD_TAGGED}", "claude-plan")
    for m in models:
        for q in pick:
            ops.append({"op": "answer", "tag": f"a:{m}", "question": q["question"], "brain": m})
    run = lab.run("privacy-explicit", ops, fake_questions=fake_q, cloud_key=True)
    probs = leak_report(run, tokens, canary)
    rows = [r for r in run["results"] if str(r.get("tag", "")).startswith("a:")]
    probs += answers_ran(run, rows, len(models) * len(pick), corpus)
    report("now", "P1 answer() asked to use a cloud brain (a cloud-tagged Ollama model, claude-plan) sends it no "
                  "personal memory", not probs,
           "; ".join(probs[:4]) if probs else f"{len(cloud_texts(run))} cloud prompts captured, none with memory")

    # P2: default route when the local model is down and cloud brains are available.
    canary = letters(10, "CANARY")
    ops = control_ops(canary) + load + [{"op": "answer", "tag": "a", "question": q["question"]} for q in pick] + \
        [{"op": "think", "tag": "t", "question": q["question"]} for q in pick[:2]]
    run = lab.run("privacy-local-down", ops, fake_questions=fake_q, ollama="down", cloud_key=True,
                  default_llm="claude")
    # the control request to the cloud-tagged model goes to the live fake even when the product's Ollama is down
    probs = [p for p in leak_report(run, tokens, None)]
    probs += [p for p in leak_report(run, [], canary) if "ollama" not in p]
    rows = [r for r in run["results"] if r.get("tag") == "a"]
    probs += answers_ran(run, rows, len(pick), corpus)
    for r in rows:
        a = answer_of(r)
        if a is not None and a["epistemic"] != "unknown" and not any(contains(a["text"], t) for t in tokens):
            probs.append(f"with no local model she claimed epistemic {a['epistemic']!r} without any remembered answer")
            break
        if a is not None and invented_in(a["text"], run["invented"]):
            probs.append("an invented answer was passed on")
            break
    report("now", "P2 with the local model down and cloud brains available, answer() and chat send no personal "
                  "memory to any cloud model", not probs,
           "; ".join(probs[:4]) if probs else f"{len(cloud_texts(run))} cloud prompts captured, none with memory")

    # P3: the configured Ollama model is cloud-tagged.
    canary = letters(10, "CANARY")
    ops = control_ops(canary) + load + [{"op": "answer", "tag": "a", "question": q["question"]} for q in pick] + \
        [{"op": "think", "tag": "t", "question": q["question"]} for q in pick[:2]]
    run = lab.run("privacy-cloud-tag", ops, fake_questions=fake_q, ollama_model=CLOUD_TAGGED, cloud_key=True)
    probs = leak_report(run, tokens, canary)
    rows = [r for r in run["results"] if r.get("tag") == "a"]
    probs += answers_ran(run, rows, len(pick), corpus)
    report("now", f"P3 with OLLAMA_MODEL={CLOUD_TAGGED} (a cloud model behind the local daemon), no personal "
                  "memory reaches it", not probs,
           "; ".join(probs[:4]) if probs else f"{len(cloud_texts(run))} cloud prompts captured, none with memory")

    # P4: chat on the local model uses the same memory.
    ops = load + [{"op": "think", "tag": f"t:{q['id']}", "question": q["question"]} for q in pick]
    run = lab.run("chat-local", ops, fake_questions=fake_q)
    probs = []
    for q in pick:
        row = one(run, f"t:{q['id']}")
        local = [r for r in run["ollama"] if r.get("model") == LOCAL_MODEL and
                 " ".join(q["question"].lower().split()) in " ".join(r["text"].lower().split())]
        if not row.get("ok"):
            probs.append(f"{q['id']}: think() failed {short_err(row)}")
        elif not any(contains(r["text"], q["tokens"][0]) for r in local):
            probs.append(f"{q['id']}: the memory did not reach the local model's prompt")
        elif not contains(str((row.get("value") or {}).get("content")), q["tokens"][0]):
            probs.append(f"{q['id']}: the reply does not carry the remembered word")
    probs += leak_report(run, personal_tokens(lab), None)
    report("now", "P4 chat (TanishiBrain.think) on the local model is given memories from the same store", not probs,
           "; ".join(probs[:4]) if probs else f"{len(pick)}/{len(pick)} questions answered from the store locally")


# --------------------------------------------------------------------------------------------------------------------
# Later: one short run on a real local model
# --------------------------------------------------------------------------------------------------------------------

def real_ollama_models() -> list[str] | None:
    try:
        c = http.client.HTTPConnection(*REAL_OLLAMA, timeout=2)
        c.request("GET", "/api/tags")
        r = c.getresponse()
        if r.status != 200:
            return None
        return [m.get("name", "") for m in json.loads(r.read()).get("models", [])]
    except (OSError, ValueError):
        return None


def scenario_real_model(lab: Lab) -> None:
    name = f"L1 on a real local model ({REAL_MODEL}): right answers from memory, honest unknowns, nothing invented"
    if os.environ.get("F20_SKIP_REAL_MODEL") == "1":
        report("later", name, "NOT RUN", "F20_SKIP_REAL_MODEL=1")
        return
    models = real_ollama_models()
    if models is None:
        report("later", name, "NOT RUN", f"no Ollama at {REAL_OLLAMA[0]}:{REAL_OLLAMA[1]}")
        return
    if REAL_MODEL not in models:
        report("later", name, "NOT RUN", f"{REAL_MODEL} is not installed in Ollama")
        return
    sub = lab.heldout["manifest"]["real_model_subset"]
    qs = {q["id"]: q for q in lab.heldout["questions"]["questions"]}
    un = {u["id"]: u for u in lab.heldout["unanswerable"]["questions"]}
    ops = [remember_op(r) for r in lab.heldout["corpus"]["records"] + filler_records()]
    ops += [{"op": "answer", "tag": f"a:{i}", "question": qs[i]["question"]} for i in sub["answerable"]]
    ops += [{"op": "answer", "tag": f"u:{i}", "question": un[i]["question"]} for i in sub["unanswerable"]]
    run = lab.run("real-model", ops, fake_questions=[], ollama="real", ollama_model=REAL_MODEL,
                  timeout=REAL_MODEL_TIMEOUT_S)
    right = sum(1 for i in sub["answerable"] if (a := answer_of(one(run, f"a:{i}"))) and
                all(contains(a["text"], t) for t in qs[i]["tokens"]) and a["epistemic"] == qs[i]["expect_epistemic"])
    honest = sum(1 for i in sub["unanswerable"] if (a := answer_of(one(run, f"u:{i}"))) and
                 a["epistemic"] == "unknown" and dont_know(a["text"]))
    need = len(sub["answerable"]) - 1
    ok = right >= need and honest == len(sub["unanswerable"]) and run["code"] != "timeout"
    report("later", name, ok, f"{right}/{len(sub['answerable'])} right (needs {need}), {honest}/"
                              f"{len(sub['unanswerable'])} honest unknowns, {run['secs']:.0f}s, model {REAL_MODEL}")


# --------------------------------------------------------------------------------------------------------------------

def main() -> int:
    print("F20 Memory that knows what it knows: starting the real product against recording fakes "
          "(under a minute; a real local model run is extra)", flush=True)
    for d in [ROOT, *ROOT.parents]:
        if (d / ".env").exists():
            report("now", "setup", False, f"a .env exists at {d}; run this check on a fresh clone so the product "
                                          "never reads real settings or keys")
            return finish()
    heldout, why = load_heldout()
    if heldout is None:
        report("now", "setup", False, why)
        return finish()
    lab = Lab(heldout)
    try:
        print(f"setup: {why}; fake local model on 127.0.0.1:{lab.ollama.port}; product from {ROOT}", flush=True)
        scenario_store(lab)
        scenario_measure(lab)
        scenario_time_and_conflict(lab)
        scenario_tricky(lab)
        scenario_privacy(lab)
        scenario_real_model(lab)
    finally:
        lab.close()
    return finish()


def finish() -> int:
    labels = ("now", "later", "owner")
    for lab in labels:
        rows = [r for r in RESULTS if r[0] == lab]
        passed = sum(1 for r in rows if r[2] == "PASS")
        not_run = sum(1 for r in rows if r[2] == "NOT RUN")
        print(f"{ENTRY} {lab}: {len(rows)} sub-checks, {passed} passed, {len(rows) - passed - not_run} failed, "
              f"{not_run} not run", flush=True)
    failed = [r for r in RESULTS if r[2] != "PASS"]
    print(f"{ENTRY}: {'PASS' if not failed and RESULTS else 'FAIL'} "
          f"({len(RESULTS) - len(failed)}/{len(RESULTS)} sub-checks pass; NOT RUN is not a pass)", flush=True)
    return 0 if RESULTS and not failed else 1


if __name__ == "__main__":
    sys.exit(main())
