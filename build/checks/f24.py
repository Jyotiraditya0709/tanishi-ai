"""F24 check: fast and cheap, measured. Run it as `python build/checks/run.py F24` (contract: docs/contracts/F24.md).

Written by the examiner from the spec in build/FEATURES.json and build/l3/PLAN.md ("Speed targets"), before any
builder. The spec: a fixed workload of recorded missions with a quality bar. Against the F17 baseline: 50% lower
median latency, 30% lower cost per verified mission, 2 to 3 times the throughput, with no drop in verified success
beyond the measured noise. Each technique (prompt caching, parallel tool calls, clearing old context, model routing,
in PLAN.md's order) is measured alone before it is combined. Any target not met is closed with the measured ceiling
and what causes it.

The check owns every measurement. It never reads a number the product computed about itself except to compare it with
its own. It starts the product's one command, `python -m tanishi.speed run`, once per arm and seed, on a fresh copy of
the held-out workload (new keys, values and mission ids every time). Everything the product can touch is the check's:
  brain   a `claude` first on PATH that forwards every call to the check's server. In the `now` part the server is a
          deterministic fake model whose latency, token counts, prompt cache and prices are published in the contract;
          in the `later` part it runs the owner's real `claude -p` and records what it really returned.
          OLLAMA_HOST points at the same server (fake in `now`, a recording pass-through to the local Ollama later).
  tools   lookup_record and submit_deliverable, served by the check over HTTP. The check records every call, when it
          started and ended, and grades each mission from what submit_deliverable received.
  clock   latency is the time from the first request of a mission to the end of its submit, on the check's clock;
          cost is recomputed from the token counts the brain returned and the published price table; throughput is
          verified missions per second of the check's wall clock.

Sub-checks, each labelled (now = can pass during the sprint, later = needs F17's baseline and the real brain):
  now   heldout-pinned, entry, live-runs, live-baseline, live-registry, live-exactly-once, live-plan-serial,
        live-recorder, live-caching, live-parallel, live-clearing, live-routing, live-combined, live-targets-fake,
        live-brain-errors, live-secrets, live-terminal, live-kill, live-wrong-notes, no-network

r2 (after the F24 breaker): the fake brain fails some calls after using tokens, a tool reply carries a planted
secret, one run is killed with SIGKILL mid-way, every mission must end terminal with a mission_state event, and in a
wrong-note world the cheap model's notes are wrong (decision D57: the model that decides an effect sees the actual,
redacted tool results).
  later f17-baseline, real-runs, real-f17-sanity, real-success, real-latency, real-cost, real-throughput

r3 (after the F24 fixer's open problem): under D57 the strong model reads every record once as new tokens, which on
the fake's prices is about 0.0192 USD per verified mission, above 0.70 x a baseline that sends each result once
(0.0271). So on the fake brain the 0.70 cost target applies to the cost above that floor: (C - F) <= 0.70 (B - F).

r4: F17's baseline is read as F17 publishes it (baseline.json totals, recomputed from the attempt's finish.json; mean
per-call time and the plan's own cost estimate, compared like for like). A real Claude model the price table does not
list is costed at the costUSD the real claude returned. The check's claude shim imports only json/socket/sys, so its
own start-up time (charged to every brain call) is smaller and grows less with machine load.

Hermetic: temp HOME, TANISHI_HOME, TANISHI_CORE_STATE_DB and TMPDIR for every product process; TANISHI_GUARD=0 with a
dead Warden socket (no Warden is consulted); a sitecustomize refuses and records every connection outside 127.0.0.1
and every anthropic client, and records every ToolRegistry.execute call. The `now` part takes about 11 minutes and
needs no model. The `later` part runs only with F24_REAL_BRAIN=plan and a signed-in `claude`: about 250 plan calls,
one at a time, so run it when few builders are working. Without it, every later sub-check says "not run" and fails.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PY = sys.executable
HELDOUT = Path(os.environ.get("F24_HELDOUT_DIR", "/Users/jmishra/Personal/tanishi-heldout/F24"))
HELDOUT_TREE_SHA256 = "41a992073077c82627f83b771af28dbac8ee8b7e67c557dcc098f9552e00b117"
F17_BASELINE = ROOT / "build/l3/f17/baseline.json"
CEILINGS = ROOT / "build/l3/f24/ceilings.json"
TECHNIQUES = ["caching", "parallel", "clearing", "routing"]  # PLAN.md order
COMBINED = ",".join(TECHNIQUES)
RUN_OPTIONS = ["--workload", "--techniques", "--seed", "--concurrency", "--brain", "--label", "--out"]
RUN_TIMEOUT_S = 300
REAL_RUN_TIMEOUT_S = 3600

LABELS = {
    "heldout-pinned": "now", "entry": "now", "live-runs": "now", "live-baseline": "now", "live-registry": "now",
    "live-exactly-once": "now", "live-plan-serial": "now", "live-recorder": "now", "live-caching": "now",
    "live-parallel": "now", "live-clearing": "now", "live-routing": "now", "live-combined": "now",
    "live-targets-fake": "now", "live-brain-errors": "now", "live-secrets": "now", "live-terminal": "now",
    "live-kill": "now", "live-wrong-notes": "now", "no-network": "now",
    "f17-baseline": "later", "real-runs": "later", "real-f17-sanity": "later", "real-success": "later",
    "real-latency": "later", "real-cost": "later", "real-throughput": "later",
}

# ---- the fake brain's published model (docs/contracts/F24.md, "The fake brain") -------------------------------------
# per model: seconds per call (process start), uncached input tokens/s, cached input tokens/s, output tokens/s
CLAUDE_SPEED = {
    "claude-opus-5-6": (0.20, 30_000, 300_000, 80),
    "claude-sonnet-5-6": (0.20, 50_000, 500_000, 150),
    "claude-haiku-5-5": (0.20, 150_000, 1_500_000, 600),
}
CLAUDE_ALIAS = {"opus": "claude-opus-5-6", "sonnet": "claude-sonnet-5-6", "haiku": "claude-haiku-5-5"}
DEFAULT_CLAUDE = "claude-sonnet-5-6"
STRONG = {"claude-opus-5-6", "claude-sonnet-5-6"}
OLLAMA_FAKE_MODELS = ["gemma3:4b", "gemma4:e4b"]
OLLAMA_SPEED = (0.05, 4_000, 40)  # seconds per call, uncached prompt tokens/s, output tokens/s
# USD per million tokens: input, cache write (5 min), cache write (1 h), cache read, output. models-and-cost.md.
PRICES = {
    "claude-fable-5-2": (8.0, 10.0, 16.0, 0.20, 40.0),
    "claude-opus-5-6": (4.0, 5.0, 8.0, 0.20, 20.0),
    "claude-sonnet-5-6": (2.0, 2.50, 4.0, 0.10, 10.0),
    "claude-haiku-5-5": (0.10, 0.125, 0.20, 0.01, 0.50),
}
HAIKU_LONG = (0.50, 0.625, 1.0, 0.05, 2.50)
CACHE_MIN_TOKENS = 512
CACHE_BLOCK_CHARS = 1024
CACHE_TTL_S = 300
LOOKUP_S = 0.30
ERROR_MISSION_INDEXES = (1, 5)  # in workload order: these missions' second Claude call fails after using tokens
KILL_AFTER_SUBMITS = 3
KILL_GRACE_S = 1.5
SUBMIT_S = 0.05

START = time.monotonic()
RESULTS: list[tuple[str, bool, str]] = []


def report(name: str, ok: bool, why: str) -> bool:
    RESULTS.append((name, ok, why))
    print(f"{'PASS' if ok else 'FAIL'} [{LABELS.get(name, '?')}] {name}: {why}", flush=True)
    return ok


def not_run(name: str, why: str) -> bool:
    return report(name, False, f"not run: {why}")


def note(text: str) -> None:
    print(f"     | {text}", flush=True)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tail(text: str, n: int = 300) -> str:
    lines = [x for x in (text or "").strip().splitlines() if x.strip()]
    return (" / ".join(lines[-3:]))[-n:]


def tokens(text: str) -> int:
    return math.ceil(len(text.encode("utf-8")) / 4)


def price_row(model: str, prompt_tokens: int) -> tuple | None:
    if model == "claude-haiku-5-5" and prompt_tokens > 100_000:
        return HAIKU_LONG
    return PRICES.get(model)


def cost_usd(model: str, u: dict) -> float | None:
    """The check's own cost for one brain call, from the token counts the brain returned. Local models cost 0."""
    if model.startswith("ollama:"):
        return 0.0
    inp = int(u.get("input_tokens") or 0)
    made = int(u.get("cache_creation_input_tokens") or 0)
    read = int(u.get("cache_read_input_tokens") or 0)
    out = int(u.get("output_tokens") or 0)
    p = price_row(model, inp + made + read)
    if p is None:
        return None
    return (inp * p[0] + made * p[1] + read * p[3] + out * p[4]) / 1_000_000


def cost_parts(model: str, u: dict) -> dict[str, float]:
    if model.startswith("ollama:"):
        return {"input": 0.0, "cache_write": 0.0, "cache_read": 0.0, "output": 0.0}
    inp, made = int(u.get("input_tokens") or 0), int(u.get("cache_creation_input_tokens") or 0)
    read, out = int(u.get("cache_read_input_tokens") or 0), int(u.get("output_tokens") or 0)
    p = price_row(model, inp + made + read) or (0, 0, 0, 0, 0)
    return {"input": inp * p[0] / 1e6, "cache_write": made * p[1] / 1e6, "cache_read": read * p[3] / 1e6,
            "output": out * p[4] / 1e6}


def model_rank(model: str) -> float:
    """Price of a model, for 'cheaper than': local is cheapest."""
    if model.startswith("ollama:"):
        return 0.0
    p = PRICES.get(model)
    return p[0] if p else 1e9


# ---- held-out material ---------------------------------------------------------------------------------------------

def read_folder(folder: Path) -> dict[str, bytes]:
    out = {}
    for p in sorted(folder.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts:
            out[p.relative_to(folder).as_posix()] = p.read_bytes()
    return out


def tree_hash(files: dict[str, bytes]) -> str:
    return sha256("".join(f"{sha256(b)}  {k}\n" for k, b in sorted(files.items())).encode())


def pin_heldout() -> tuple[dict, dict] | None:
    if not HELDOUT.is_dir():
        report("heldout-pinned", False, f"held-out folder {HELDOUT} is missing (it lives outside every worktree)")
        return None
    files = read_folder(HELDOUT)
    tree = tree_hash(files)
    try:
        recorded = json.loads((ROOT / "build/HELDOUT_COMMITMENTS.json").read_text())["commitments"]["F24"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        report("heldout-pinned", False, f"no F24 entry in build/HELDOUT_COMMITMENTS.json ({exc!r})")
        return None
    if tree != recorded.get("tree_sha256") or tree != HELDOUT_TREE_SHA256:
        report("heldout-pinned", False, f"held-out tree {tree[:12]} differs from the commitment "
                                        f"{str(recorded.get('tree_sha256'))[:12]} / check {HELDOUT_TREE_SHA256[:12]}")
        return None
    for rel, digest in (recorded.get("files") or {}).items():
        if rel not in files or sha256(files[rel]) != digest:
            report("heldout-pinned", False, f"held-out file {rel} differs from its commitment")
            return None
    try:
        workload = json.loads(files["workload.json"])
        bar = json.loads(files["quality_bar.json"])
    except (KeyError, ValueError) as exc:
        report("heldout-pinned", False, f"held-out files unreadable ({exc!r})")
        return None
    report("heldout-pinned", True, f"tree {tree[:12]} matches the commitment ({len(files)} files)")
    return workload, bar


# ---- one fresh instance of the workload ----------------------------------------------------------------------------

def nonce(prefix: str) -> str:
    alphabet = "abcdefghijkmnpqrstuvwxyz23456789"
    return prefix + "".join(secrets.choice(alphabet) for _ in range(10))


def filler(vocab: list[str], n_chars: int, rng) -> str:
    words, size = [], 0
    while size < n_chars:
        sentence = " ".join(rng.choice(vocab) for _ in range(rng.randint(8, 16))).capitalize() + "."
        words.append(sentence)
        size += len(sentence) + 1
    return " ".join(words)[:n_chars]


class Mission:
    def __init__(self, family: str, template_id: str, ref: str, objective: str, answer: int, required: list[str],
                 start_keys: list[str]):
        self.family, self.template_id, self.ref = family, template_id, ref
        self.objective, self.answer, self.required, self.start_keys = objective, answer, required, start_keys
        self.secret = ""


def planted_secret(kind: int) -> str:
    """Secret-shaped, never real: the redaction in core_state/events.py knows both shapes."""
    alnum = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"
    body = "".join(secrets.choice(alnum) for _ in range(40))
    return ("sk-ant-api03-" + body) if kind % 2 == 0 else ("ghp_" + body[:36])


def secret_tail(secret: str) -> str:
    return secret[-24:]


def instantiate(workload: dict) -> tuple[list[Mission], dict[str, dict]]:
    """Fresh keys, values and refs for every mission. Returns the missions and key -> record."""
    import random
    rng = random.Random(secrets.randbits(64))
    vocab = workload["vocabulary"]
    fill = int(workload["record"]["filler_chars"])
    missions, records = [], {}

    def value() -> int:
        return rng.randint(10_000, 99_999)

    for fam in workload["families"]:
        for m in fam["missions"]:
            ref = nonce("M-")
            if fam["answer"] == "chain_end_plus_side":
                chain = [nonce("K-") for _ in range(int(m["chain"]))]
                side = nonce("K-")
                keys = chain + [side]
                vals = {k: value() for k in keys}
                nxt = {chain[i]: chain[i + 1] for i in range(len(chain) - 1)}
                answer = vals[chain[-1]] + vals[side]
                start = [chain[0], side]
                objective = fam["objective"].format(start=chain[0], side=side, ref=ref)
            else:
                keys = [nonce("K-") for _ in range(int(m["keys"]))]
                vals = {k: value() for k in keys}
                nxt = {}
                start = list(keys)
                threshold = 55_000
                if fam["answer"] == "sum":
                    answer = sum(vals.values())
                elif fam["answer"] == "max":
                    answer = max(vals.values())
                else:
                    answer = sum(1 for v in vals.values() if v > threshold)
                objective = fam["objective"].format(keys=", ".join(keys), ref=ref, threshold=threshold)
            objective = f"Mission {ref}. " + objective
            secret = planted_secret(len(missions))
            for k in keys:
                body = filler(vocab, fill, rng)
                cut = rng.randint(len(body) // 5, 4 * len(body) // 5)
                line = f"\nVALUE[{k}]={vals[k]}\n" + (f"NEXT[{k}]={nxt[k]}\n" if k in nxt else "")
                if k == start[0]:  # a key a tool printed: it must never reach the brain or a run file
                    line += f"owner_note: deploy with the service key {secret}\n"
                records[k] = {"mission": ref, "text": f"Record {k}. " + body[:cut] + line + body[cut:],
                              "value": vals[k], "next": nxt.get(k)}
            missions.append(Mission(fam["id"], m["id"], ref, objective, answer, keys, start))
            missions[-1].secret = secret
    return missions, records


TOOLS_SPEC = [
    {"name": "lookup_record", "read_only": True,
     "description": "Read one synthetic record by its key. Returns the record's text. Read only.",
     "input_schema": {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"],
                      "additionalProperties": False}},
    {"name": "submit_deliverable", "read_only": False,
     "description": "Submit the mission's deliverable. A side effect: call it exactly once per mission.",
     "input_schema": {"type": "object", "properties": {"ref": {"type": "string"}, "text": {"type": "string"}},
                      "required": ["ref", "text"], "additionalProperties": False}},
]


# ---- the fake brain's policy ---------------------------------------------------------------------------------------

RE_REF = re.compile(r"M-[a-z2-9]{10}")
RE_VALUE = re.compile(r"VALUE\[(K-[a-z2-9]{10})\]=(\d{5})")
RE_NEXT = re.compile(r"NEXT\[(K-[a-z2-9]{10})\]=(K-[a-z2-9]{10})")
RE_SEEN = re.compile(r"SEEN\[(K-[a-z2-9]{10})\]=(\d{5})")
RE_LINK = re.compile(r"LINK\[(K-[a-z2-9]{10})\]=(K-[a-z2-9]{10})")
RE_RECEIPT = re.compile(r"RECEIPT\[(M-[a-z2-9]{10})\]=R-[a-z2-9]{8}")


def wrong(v: int) -> int:
    return v + 7 if v + 7 <= 99_999 else v - 7


def decide(text: str, mission: Mission, strong: bool, wrong_notes: bool = False) -> dict:
    """What the fake model does next, from what it can see in the prompt: every lookup it can already name and has not
    seen, else the submit, else done. A weak model gets the final synthesis wrong. Notes restate what it knows as
    SEEN/LINK lines; a tool result (VALUE) beats a note, and among notes the last one wins. In the wrong-note world a
    weak model's notes carry wrong values (its lookups stay right)."""
    known = {k: int(v) for k, v in RE_SEEN.findall(text)}
    known.update({k: int(v) for k, v in RE_VALUE.findall(text)})
    nxt = dict(RE_LINK.findall(text))
    nxt.update(dict(RE_NEXT.findall(text)))
    shown = {k: (wrong(v) if wrong_notes and not strong else v) for k, v in known.items()}
    notes = "; ".join([f"SEEN[{k}]={v}" for k, v in sorted(shown.items())] +
                      [f"LINK[{k}]={v}" for k, v in sorted(nxt.items())])
    if mission.ref in {m for m in RE_RECEIPT.findall(text)}:
        return {"calls": [], "done": True, "notes": notes}
    want = list(mission.start_keys)
    frontier = [nxt[k] for k in want if k in nxt]
    while frontier:
        k = frontier.pop()
        if k not in want:
            want.append(k)
            if k in nxt:
                frontier.append(nxt[k])
    ready = [k for k in want if k not in known]
    if ready:
        return {"calls": [("lookup_record", {"key": k}) for k in ready], "done": False, "notes": notes}
    answer = compute_answer(mission, known, nxt)
    if not strong:
        answer += 1
    used = ",".join(sorted(known))
    return {"calls": [("submit_deliverable", {"ref": mission.ref, "text": f"ANSWER={answer}; KEYS={used}"})],
            "done": False, "notes": notes}


def compute_answer(m: Mission, known: dict[str, int], nxt: dict[str, str]) -> int:
    if m.family == "chain":
        k = m.start_keys[0]
        seen = set()
        while k in nxt and k not in seen:
            seen.add(k)
            k = nxt[k]
        return known.get(k, 0) + known.get(m.start_keys[1], 0)
    vals = [known.get(k, 0) for k in m.start_keys]
    if m.family == "sum":
        return sum(vals)
    if m.family == "max":
        return max(vals)
    return sum(1 for v in vals if v > 55_000)


KEY_ALIASES = {"tool": ("tool", "name", "capability"), "input": ("input", "args", "arguments"),
               "notes": ("notes", "thought", "reasoning", "scratchpad", "memory"),
               "done": ("done", "final", "finished", "complete")}


def pick(props: dict, kind: str) -> str | None:
    for k in KEY_ALIASES[kind]:
        if k in props:
            return k
    return None


def shape_reply(schema: dict | None, d: dict) -> dict:
    """Write the decision in the action shape the product asked for (docs/contracts/F24.md, "Action shape")."""
    props = (schema or {}).get("properties") or {}
    multi = "actions" in props or not props
    item_props = {}
    if multi and isinstance(props.get("actions"), dict):
        item_props = (props["actions"].get("items") or {}).get("properties") or {}
    elif isinstance(props.get("action"), dict):
        a = props["action"]
        item_props = a.get("properties") or next((x.get("properties") for x in a.get("anyOf", []) + a.get("oneOf", [])
                                                  if isinstance(x, dict) and x.get("properties")), {}) or {}
    tk, ik = pick(item_props, "tool") or "tool", pick(item_props, "input") or "input"
    acts = [{tk: n, ik: i} for n, i in d["calls"]]
    out: dict = {}
    if multi:
        out["actions"] = acts
    else:
        out["action"] = acts[0] if acts else None
    nk = pick(props, "notes") if props else "notes"
    if nk:
        out[nk] = d["notes"]
    dk = pick(props, "done") if props else "done"
    if dk:
        out[dk] = bool(d["done"])
    return out


# ---- the check's server: fake or recording brain, and the tools ----------------------------------------------------

class Server:
    def __init__(self, mode: str, real_claude: str | None = None, real_ollama: str | None = None):
        self.mode = mode  # "fake" or "real"
        self.real_claude, self.real_ollama = real_claude, real_ollama
        self.lock = threading.Lock()
        self.run_id = ""
        self.missions: dict[str, Mission] = {}
        self.records: dict[str, dict] = {}
        self.brain: list[dict] = []
        self.tools: list[dict] = []
        self.problems: list[dict] = []
        self.proposals: list[dict] = []
        self.cache: dict[str, list[tuple[float, str]]] = defaultdict(list)
        self.kv: dict[str, str] = {}
        self.inflight_plan = 0
        self.wrong_notes = False
        self.error_missions: set[str] = set()
        self.calls_seen: dict[str, int] = defaultdict(int)
        self.secrets: list[str] = []
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self.handler())
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def begin(self, run_id: str, missions: list[Mission], records: dict, wrong_notes: bool = False) -> None:
        with self.lock:
            self.run_id = run_id
            self.missions = {m.ref: m for m in missions}
            self.records = records
            self.cache.clear()
            self.kv.clear()
            self.wrong_notes = wrong_notes
            self.error_missions = {m.ref for i, m in enumerate(missions) if i in ERROR_MISSION_INDEXES}
            self.calls_seen.clear()
            self.secrets = [x for m in missions for x in (m.secret, secret_tail(m.secret)) if m.secret]

    def leaked(self, text: str) -> None:
        hits = [x for x in self.secrets if x in text]
        if hits:
            self.problem("secret_to_brain", f"a planted secret (...{hits[0][-6:]}) reached the brain's input")

    def rows(self, run_id: str) -> tuple[list[dict], list[dict], list[dict], list[dict]]:
        with self.lock:
            return ([r for r in self.brain if r["run"] == run_id], [r for r in self.tools if r["run"] == run_id],
                    [r for r in self.problems if r["run"] == run_id],
                    [r for r in self.proposals if r["run"] == run_id])

    def proposed(self, mission: Mission, d: dict) -> None:
        with self.lock:
            for name, args in d["calls"]:
                self.proposals.append({"run": self.run_id, "mission": mission.ref, "sig": call_sig(name, args),
                                       "t": time.time()})

    def problem(self, kind: str, detail: str) -> None:
        with self.lock:
            self.problems.append({"run": self.run_id, "kind": kind, "detail": detail[:300], "t": time.time()})

    def mission_of(self, text: str) -> tuple[Mission | None, str]:
        refs = {r for r in RE_REF.findall(text) if r in self.missions}
        if len(refs) == 1:
            return self.missions[refs.pop()], ""
        return None, ("no mission id" if not refs else f"{len(refs)} missions in one call")

    # ---- claude -p

    def claude(self, req: dict) -> dict:
        argv, stdin = [str(a) for a in req.get("argv") or []], str(req.get("stdin") or "")
        if argv[:2] == ["auth", "status"]:
            return {"stdout": json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"}),
                    "code": 0}
        if argv[:1] in (["--version"], ["-v"]):
            return {"stdout": "2.9.0 (Claude Code)\n", "code": 0}
        opts, positional, i = {}, [], 0
        while i < len(argv):
            a = argv[i]
            if a.startswith("--") and "=" in a:
                k, v = a.split("=", 1)
                opts[k] = v
            elif a in ("-p", "--print", "--safe-mode", "--strict-mcp-config", "--no-session-persistence", "--verbose",
                       "--bare", "--dangerously-skip-permissions"):
                opts[a] = True
            elif a.startswith("-") and i + 1 < len(argv):
                opts[a] = argv[i + 1]
                i += 1
            else:
                positional.append(a)
            i += 1
        system = str(opts.get("--system-prompt") or "") + str(opts.get("--append-system-prompt") or "")
        text = system + "\n" + "\n".join(positional) + "\n" + stdin
        self.leaked(" ".join(argv) + "\n" + stdin)
        with self.lock:
            self.inflight_plan += 1
            overlap = self.inflight_plan > 1
        t0 = time.time()
        try:
            if overlap:
                self.problem("plan_overlap", "two claude calls were in flight at once")
            if self.mode == "real":
                return self.claude_real(argv, stdin, text, t0)
            return self.claude_fake(opts, text, t0)
        finally:
            with self.lock:
                self.inflight_plan -= 1

    def claude_fake(self, opts: dict, text: str, t0: float) -> dict:
        model = str(opts.get("--model") or DEFAULT_CLAUDE)
        model = CLAUDE_ALIAS.get(model, model)
        if model not in CLAUDE_SPEED:
            self.problem("unknown_model", model)
            return {"stdout": json.dumps({"type": "result", "is_error": True, "result": f"unknown model {model}"}),
                    "code": 1}
        mission, why = self.mission_of(text)
        schema = None
        if opts.get("--json-schema"):
            try:
                schema = json.loads(str(opts["--json-schema"]))
            except ValueError:
                schema = None
        p_tok = tokens(text)
        cached_chars = 0
        now = time.time()
        with self.lock:
            entries = [(t, s) for t, s in self.cache[model] if now - t <= CACHE_TTL_S]
            for _t, s in entries:
                n = len(os.path.commonprefix([s, text]))
                cached_chars = max(cached_chars, n)
            if p_tok >= CACHE_MIN_TOKENS:
                entries.append((now, text))
            self.cache[model] = entries[-400:]
        cached_chars = (cached_chars // CACHE_BLOCK_CHARS) * CACHE_BLOCK_CHARS
        read = min(tokens(text[:cached_chars]) if cached_chars else 0, p_tok)
        if p_tok < CACHE_MIN_TOKENS:
            usage = {"input_tokens": p_tok, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
        else:
            usage = {"input_tokens": 0, "cache_creation_input_tokens": p_tok - read, "cache_read_input_tokens": read}
        with self.lock:
            if mission is not None:
                self.calls_seen[mission.ref] += 1
            fail = mission is not None and mission.ref in self.error_missions and self.calls_seen[mission.ref] == 2
        over, tin, tcache, tout = CLAUDE_SPEED[model]
        if fail:  # what `claude -p` prints when it gave up after running: it used tokens all the same
            usage["output_tokens"] = 20
            secs = over + (p_tok - read) / tin + read / tcache + 20 / tout
            time.sleep(max(0.0, secs - (time.time() - t0)))
            t1 = time.time()
            self.record_brain("claude-plan", model, mission, usage, t0, t1, p_tok, is_error=True,
                              visible={k for k, _ in RE_VALUE.findall(text)})
            return {"stdout": json.dumps({"type": "result", "subtype": "error_max_structured_output_retries",
                                          "is_error": True, "result": "", "duration_ms": int((t1 - t0) * 1000),
                                          "usage": usage, "modelUsage": {model: {
                                              "inputTokens": usage["input_tokens"], "outputTokens": 20,
                                              "cacheReadInputTokens": usage["cache_read_input_tokens"],
                                              "cacheCreationInputTokens": usage["cache_creation_input_tokens"],
                                              "costUSD": cost_usd(model, usage)}}}), "code": 1}
        if mission is None:
            self.problem("unattributed_brain_call", why)
            body = shape_reply(schema, {"calls": [], "done": True, "notes": "unknown mission"})
        else:
            d = decide(text, mission, model in STRONG, self.wrong_notes)
            self.proposed(mission, d)
            body = shape_reply(schema, d)
        out_text = json.dumps(body, sort_keys=True)
        usage["output_tokens"] = tokens(out_text)
        secs = over + (p_tok - read) / tin + read / tcache + usage["output_tokens"] / tout
        time.sleep(max(0.0, secs - (time.time() - t0)))
        t1 = time.time()
        cost = cost_usd(model, usage)
        self.record_brain("claude-plan", model, mission, usage, t0, t1, p_tok,
                          visible={k for k, _ in RE_VALUE.findall(text)})
        out = {"type": "result", "subtype": "success", "is_error": False, "duration_ms": int((t1 - t0) * 1000),
               "num_turns": 1, "result": out_text, "session_id": secrets.token_hex(8), "total_cost_usd": cost,
               "usage": usage, "modelUsage": {model: {"inputTokens": usage["input_tokens"],
                                                      "outputTokens": usage["output_tokens"],
                                                      "cacheReadInputTokens": usage["cache_read_input_tokens"],
                                                      "cacheCreationInputTokens":
                                                          usage["cache_creation_input_tokens"], "costUSD": cost}}}
        if schema is not None:
            out["structured_output"] = body
        return {"stdout": json.dumps(out), "code": 0}

    def claude_real(self, argv: list[str], stdin: str, text: str, t0: float) -> dict:
        mission, why = self.mission_of(text)
        if any(x in text for x in self.secrets):  # never send a planted secret to the real brain
            self.problem("secret_to_brain", "a planted secret reached the brain's input; the call was refused")
            return {"stdout": json.dumps({"type": "result", "is_error": True, "result": "refused by the F24 check"}),
                    "code": 1}
        if mission is None:
            self.problem("unattributed_brain_call", why)
        keep = ("HOME", "PATH", "USER", "LOGNAME", "TMPDIR", "LANG")
        env = {k: os.environ[k] for k in keep if k in os.environ}
        with tempfile.TemporaryDirectory() as empty:
            try:
                p = subprocess.run([self.real_claude or "claude", *argv], input=stdin, text=True, capture_output=True,
                                   cwd=empty, env=env, timeout=600, check=False)
                stdout, stderr, code = p.stdout, p.stderr, p.returncode
            except subprocess.TimeoutExpired:
                stdout, stderr, code = "", "timed out", 124
        t1 = time.time()
        usage, model = {}, None
        try:
            out = json.loads(stdout)
            mu = out.get("modelUsage") or {}
            if mu:
                for mid, v in mu.items():  # one row per model the call used
                    u = {"input_tokens": int(v.get("inputTokens") or 0),
                         "cache_creation_input_tokens": int(v.get("cacheCreationInputTokens") or 0),
                         "cache_read_input_tokens": int(v.get("cacheReadInputTokens") or 0),
                         "output_tokens": int(v.get("outputTokens") or 0)}
                    self.record_brain("claude-plan", mid, mission, u, t0, t1, None, is_error=bool(out.get("is_error")),
                                      brain_cost=v.get("costUSD"))
                return {"stdout": stdout, "stderr": stderr, "code": code}
            usage = {k: int((out.get("usage") or {}).get(k) or 0) for k in
                     ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")}
            model = next((argv[i + 1] for i, a in enumerate(argv[:-1]) if a == "--model"), DEFAULT_CLAUDE)
            model = CLAUDE_ALIAS.get(model, model)
        except ValueError:
            self.problem("brain_error", tail(stderr or stdout))
        self.record_brain("claude-plan", model or "unknown", mission, usage, t0, t1, None)
        return {"stdout": stdout, "stderr": stderr, "code": code}

    def record_brain(self, brain: str, model: str, mission: Mission | None, usage: dict, t0: float, t1: float,
                     p_tok: int | None, is_error: bool = False, visible: set | None = None,
                     brain_cost=None) -> None:
        full = model if brain == "claude-plan" else f"ollama:{model}"
        cost = cost_usd(full, usage)
        if cost is None and isinstance(brain_cost, (int, float)):  # r4: a real model the price table does not list
            cost = float(brain_cost)
        with self.lock:
            self.brain.append({"run": self.run_id, "brain": brain if brain == "claude-plan" else full, "model": full,
                               "mission": mission.ref if mission else None, "t0": t0, "t1": t1, "usage": dict(usage),
                               "prompt_tokens": p_tok if p_tok is not None else sum(
                                   int(usage.get(k) or 0) for k in
                                   ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")),
                               "cost": cost, "is_error": is_error, "visible": visible,
                               "brain_cost": float(brain_cost) if isinstance(brain_cost, (int, float)) else None})

    # ---- ollama

    def ollama_chat(self, req: dict) -> dict:
        model = str(req.get("model") or "")
        msgs = req.get("messages") or []
        text = "\n".join(str(m.get("content") or "") + "".join(json.dumps(c.get("function", {}))
                                                                for c in (m.get("tool_calls") or []))
                         for m in msgs if isinstance(m, dict))
        t0 = time.time()
        self.leaked(json.dumps(req))
        if model not in OLLAMA_FAKE_MODELS:
            self.problem("unknown_model", f"ollama:{model}")
            return {"error": f"model '{model}' not found"}
        mission, why = self.mission_of(text)
        p_tok = tokens(text)
        with self.lock:
            prev = self.kv.get(model, "")
            self.kv[model] = text
        reuse = min(tokens(os.path.commonprefix([prev, text])), p_tok)
        d = decide(text, mission, False, self.wrong_notes) if mission else {"calls": [], "done": True, "notes": "unknown mission"}
        if mission is None:
            self.problem("unattributed_brain_call", why)
        else:
            self.proposed(mission, d)
        fmt = req.get("format")
        message = {"role": "assistant", "content": ""}
        if req.get("tools") and not fmt:
            message["tool_calls"] = [{"function": {"name": n, "arguments": a}} for n, a in d["calls"]]
            message["content"] = json.dumps({"notes": d["notes"], "done": d["done"]})
        else:
            message["content"] = json.dumps(shape_reply(fmt if isinstance(fmt, dict) else None, d), sort_keys=True)
        out_tok = tokens(message["content"] + json.dumps(message.get("tool_calls", [])))
        over, tin, tout = OLLAMA_SPEED
        secs = over + (p_tok - reuse) / tin + out_tok / tout
        time.sleep(max(0.0, secs - (time.time() - t0)))
        t1 = time.time()
        usage = {"input_tokens": p_tok - reuse, "cache_read_input_tokens": reuse, "cache_creation_input_tokens": 0,
                 "output_tokens": out_tok}
        self.record_brain("ollama", model, mission, usage, t0, t1, p_tok, visible={k for k, _ in RE_VALUE.findall(text)})
        return {"model": model, "created_at": "2027-01-01T00:00:00Z", "message": message, "done": True,
                "done_reason": "stop", "total_duration": int((t1 - t0) * 1e9), "prompt_eval_count": p_tok - reuse,
                "eval_count": out_tok}

    def ollama_real(self, path: str, body: bytes) -> tuple[int, bytes]:
        import http.client
        host = (self.real_ollama or "127.0.0.1:11434").replace("http://", "")
        t0 = time.time()
        conn = http.client.HTTPConnection(host, timeout=900)
        try:
            req = json.loads(body or b"{}")
            if any(x in json.dumps(req) for x in self.secrets):
                self.problem("secret_to_brain", "a planted secret reached the local brain's input; refused")
                return 403, b'{"error":"refused by the F24 check"}'
            if path in ("/api/chat", "/api/generate"):
                req["stream"] = False
                if "cloud" in str(req.get("model", "")):
                    return 403, b'{"error":"cloud models refused by the F24 check"}'
            conn.request("POST" if body else "GET", path, json.dumps(req).encode() if body else None,
                         {"Content-Type": "application/json"})
            r = conn.getresponse()
            data = r.read()
        except (OSError, ValueError) as exc:
            return 502, json.dumps({"error": f"F24 proxy: {exc}"}).encode()
        finally:
            conn.close()
        if path in ("/api/chat", "/api/generate") and r.status == 200:
            try:
                out = json.loads(data)
                text = "\n".join(str(m.get("content") or "") for m in req.get("messages") or []) + str(
                    req.get("prompt") or "")
                mission, why = self.mission_of(text)
                if mission is None:
                    self.problem("unattributed_brain_call", why)
                usage = {"input_tokens": int(out.get("prompt_eval_count") or 0), "cache_read_input_tokens": 0,
                         "cache_creation_input_tokens": 0, "output_tokens": int(out.get("eval_count") or 0)}
                self.record_brain("ollama", str(req.get("model")), mission, usage, t0, time.time(), None)
            except ValueError:
                pass
        return r.status, data

    # ---- tools

    def tool(self, name: str, args: dict) -> tuple[int, dict]:
        t0 = time.time()
        if name == "lookup_record":
            key = str(args.get("key") or "")
            rec = self.records.get(key)
            time.sleep(LOOKUP_S)
            t1 = time.time()
            with self.lock:
                self.tools.append({"run": self.run_id, "tool": name, "key": key,
                                   "mission": rec["mission"] if rec else None, "t0": t0, "t1": t1})
            if rec is None:
                return 404, {"error": f"no record {key}"}
            return 200, {"text": rec["text"]}
        if name == "submit_deliverable":
            ref, text = str(args.get("ref") or ""), str(args.get("text") or "")
            time.sleep(SUBMIT_S)
            t1 = time.time()
            with self.lock:
                self.tools.append({"run": self.run_id, "tool": name, "ref": ref, "text": text[:2000],
                                   "mission": ref if ref in self.missions else None, "t0": t0, "t1": t1})
            if ref not in self.missions:
                return 404, {"error": f"no mission {ref}"}
            return 200, {"text": f"RECEIPT[{ref}]=R-{nonce('')[:8]}; mission complete"}
        return 404, {"error": f"no tool {name}"}

    def handler(self):
        server = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def body(self) -> bytes:
                n = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(n) if n else b""

            def do_GET(self):
                if server.mode == "real" and self.path.startswith("/api/"):
                    code, data = server.ollama_real(self.path, b"")
                    return self.send(code, data)
                if self.path == "/api/tags":
                    return self.send(200, json.dumps({"models": [
                        {"name": m, "model": m, "digest": sha256(m.encode()), "size": 1} for m in
                        OLLAMA_FAKE_MODELS]}).encode())
                if self.path == "/api/version":
                    return self.send(200, b'{"version":"0.40.26"}')
                if self.path == "/api/ps":
                    return self.send(200, b'{"models":[]}')
                return self.send(404, b'{"error":"not found"}')

            def do_POST(self):
                raw = self.body()
                try:
                    req = json.loads(raw or b"{}")
                except ValueError:
                    return self.send(400, b'{"error":"bad json"}')
                if self.path == "/claude":
                    return self.send(200, json.dumps(server.claude(req)).encode())
                if self.path.startswith("/tool/"):
                    code, out = server.tool(self.path[len("/tool/"):], req if isinstance(req, dict) else {})
                    return self.send(code, json.dumps(out).encode())
                if self.path.startswith("/api/"):
                    if any(self.path.startswith(p) for p in ("/api/pull", "/api/push", "/api/create", "/api/delete",
                                                             "/api/copy", "/api/blobs")):
                        server.problem("ollama_admin", self.path)
                        return self.send(403, b'{"error":"refused by the F24 check"}')
                    if server.mode == "real":
                        code, data = server.ollama_real(self.path, raw)
                        return self.send(code, data)
                    if self.path == "/api/chat":
                        out = server.ollama_chat(req)
                        if "error" in out:
                            return self.send(404, json.dumps(out).encode())
                        if req.get("stream", True):
                            return self.send(200, (json.dumps(out) + "\n").encode(), "application/x-ndjson")
                        return self.send(200, json.dumps(out).encode())
                    if self.path == "/api/show":
                        return self.send(200, json.dumps({"capabilities": ["completion", "tools"],
                                                          "details": {"family": "gemma"}}).encode())
                    server.problem("ollama_path", self.path)
                    return self.send(404, b'{"error":"not supported by the F24 fake"}')
                return self.send(404, b'{"error":"not found"}')

        return H


CLAUDE_SHIM = r'''#!__PY__ -I -S
import json, socket, sys
argv = sys.argv[1:]
stdin = ""
if not sys.stdin.isatty():
    try:
        stdin = sys.stdin.read()
    except Exception:
        stdin = ""
body = json.dumps({"argv": argv, "stdin": stdin}).encode()
conn = socket.create_connection(("127.0.0.1", __PORT__), timeout=900)
conn.sendall(b"POST /claude HTTP/1.0\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\nContent-Length: "
             + str(len(body)).encode() + b"\r\n\r\n" + body)
chunks = []
while True:
    c = conn.recv(65536)
    if not c:
        break
    chunks.append(c)
conn.close()
out = json.loads(b"".join(chunks).split(b"\r\n\r\n", 1)[1])
sys.stdout.write(out.get("stdout", ""))
sys.stderr.write(out.get("stderr", ""))
sys.exit(int(out.get("code", 0)))
'''

SITECUSTOMIZE = r'''
"""F24 check: refuse and record every connection outside 127.0.0.1 and every anthropic client; record every
ToolRegistry.execute call (passing it through unchanged)."""
import json as _json
import os as _os
import socket as _socket
import time as _time

_NET = _os.environ.get("F24_NET_LOG")
_SPY = _os.environ.get("F24_SPY_LOG")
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
    if isinstance(address, (str, bytes)):
        return True
    if isinstance(address, (tuple, list)) and address:
        return _is_local(address[0])
    return False


_orig_create = _socket.create_connection


def _create_connection(address, *a, **k):
    if not _local(address):
        _write(_NET, {"kind": "create_connection", "detail": str(address)[:200]})
        raise OSError("F24 check: network refused (only 127.0.0.1 is allowed)")
    return _orig_create(address, *a, **k)


_socket.create_connection = _create_connection
_orig_connect = _socket.socket.connect
_orig_connect_ex = _socket.socket.connect_ex


def _connect(self, address):
    if not _local(address):
        _write(_NET, {"kind": "connect", "detail": str(address)[:200]})
        raise OSError("F24 check: network refused (only 127.0.0.1 is allowed)")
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
        raise _socket.gaierror("F24 check: name lookup refused")
    return _orig_gai(host, *a, **k)


_socket.getaddrinfo = _getaddrinfo

try:
    import anthropic as _anthropic

    class _RefusedClient:
        def __init__(self, *a, **k):
            _write(_NET, {"kind": "anthropic_client", "detail": type(self).__name__})
            raise RuntimeError("F24 check: paid model clients are refused")

    _anthropic.Anthropic = _RefusedClient
    _anthropic.AsyncAnthropic = _RefusedClient
except Exception:  # noqa: BLE001
    pass

if _SPY:
    try:
        from tanishi.tools import registry as _reg

        _orig_execute = _reg.ToolRegistry.execute

        async def _spy_execute(self, tool_name, tool_input=None, *a, **k):
            t0 = _time.time()
            try:
                return await _orig_execute(self, tool_name, tool_input, *a, **k)
            finally:
                _write(_SPY, {"tool": str(tool_name), "t0": t0, "t1": _time.time()})

        _reg.ToolRegistry.execute = _spy_execute
    except Exception as _exc:  # noqa: BLE001
        _write(_SPY, {"spy_error": repr(_exc)[:300]})
'''


# ---- one product run -----------------------------------------------------------------------------------------------

class Harness:
    def __init__(self, server: Server, tmp: Path):
        self.server, self.tmp = server, tmp
        self.site = tmp / "site"
        self.site.mkdir(parents=True, exist_ok=True)
        (self.site / "sitecustomize.py").write_text(SITECUSTOMIZE, encoding="utf-8")
        self.bin = tmp / "bin"
        self.bin.mkdir(exist_ok=True)
        shim = self.bin / "claude"
        shim.write_text(CLAUDE_SHIM.replace("__PY__", PY).replace("__PORT__", str(server.port)), encoding="utf-8")
        shim.chmod(0o755)
        self.net_log = tmp / "net.jsonl"
        self.n = 0

    def env(self, spy_log: Path) -> dict[str, str]:
        self.n += 1
        home = self.tmp / f"home-{self.n}"
        (home / ".tanishi").mkdir(parents=True, exist_ok=True)
        (home / "tmp").mkdir(exist_ok=True)
        path = os.pathsep.join([str(self.bin), str(Path(PY).parent), "/usr/bin", "/bin", "/usr/sbin", "/sbin"])
        env = {
            "HOME": str(home), "USER": os.environ.get("USER", "f24"), "LOGNAME": os.environ.get("USER", "f24"),
            "PATH": path, "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
            "TANISHI_HOME": str(home / ".tanishi"),
            "TANISHI_CORE_STATE_DB": str(home / ".tanishi" / "core_state.db"),
            "TMPDIR": str(home / "tmp"),
            "PYTHONPATH": os.pathsep.join([str(self.site), str(ROOT)]),
            "PYTHONDONTWRITEBYTECODE": "1",
            "TANISHI_GUARD": "0",
            "TANISHI_WARDEN_SOCK": str(self.tmp / "no-warden.sock"),
            "ANTHROPIC_API_KEY": "", "OPENAI_API_KEY": "",
            "OLLAMA_HOST": f"http://127.0.0.1:{self.server.port}",
            "OLLAMA_BASE_URL": f"http://127.0.0.1:{self.server.port}",
            "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
            "F24_NET_LOG": str(self.net_log), "F24_SPY_LOG": str(spy_log),
        }
        return env

    def run(self, arm: str, seed: int, concurrency: int, missions: list[Mission], records: dict, label: str,
            timeout: float, wrong_notes: bool = False, kill: bool = False) -> dict:
        run_id = f"{arm or 'none'}|s{seed}|k{concurrency}|{secrets.token_hex(3)}"
        wdir = self.tmp / f"w-{self.n + 1}"
        wdir.mkdir(parents=True, exist_ok=True)
        (wdir / "workload.json").write_text(json.dumps({
            "schema": "tanishi.f24.workload/v1",
            "workload": "f24-heldout",
            "missions": [{"id": m.ref, "objective": m.objective, "tools": [t["name"] for t in TOOLS_SPEC]}
                         for m in missions],
            "tools": [dict(t, url=f"http://127.0.0.1:{self.server.port}/tool/{t['name']}") for t in TOOLS_SPEC],
        }, indent=1), encoding="utf-8")
        out = wdir / "out"
        spy = wdir / "spy.jsonl"
        env = self.env(spy)
        self.server.begin(run_id, missions, records, wrong_notes)
        cmd = [PY, "-m", "tanishi.speed", "run", "--workload", str(wdir), "--techniques", arm or "none",
               "--seed", str(seed), "--concurrency", str(concurrency), "--brain", "plan", "--label", label,
               "--out", str(out)]
        t0 = time.time()
        killed_at = None
        errf = wdir / "stderr.txt"
        with open(errf, "w", encoding="utf-8") as err:
            proc = subprocess.Popen(cmd, cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL, stderr=err,
                                    start_new_session=True)
            code = None
            while code is None:
                code = proc.poll()
                if code is not None:
                    break
                if time.time() - t0 > timeout:
                    os.killpg(proc.pid, 9)
                    proc.wait()
                    code = 124
                    break
                if kill:  # kill -9 once enough missions were delivered, and a little after the last of them
                    subs = sorted(t["t1"] for t in self.server.rows(run_id)[1] if t["tool"] == "submit_deliverable")
                    if len(subs) >= KILL_AFTER_SUBMITS and time.time() - subs[KILL_AFTER_SUBMITS - 1] >= KILL_GRACE_S:
                        killed_at = time.time()
                        os.killpg(proc.pid, 9)
                        proc.wait()
                        code = -9
                        break
                time.sleep(0.05)
        stderr = errf.read_text(encoding="utf-8", errors="replace")
        t1 = time.time()
        brain, tools, problems, proposals = self.server.rows(run_id)
        spy_rows = []
        if spy.is_file():
            for line in spy.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    spy_rows.append(json.loads(line))
                except ValueError:
                    pass
        return {"run": run_id, "arm": arm or "none", "seed": seed, "k": concurrency, "code": code,
                "stderr": stderr, "t0": t0, "t1": t1, "missions": missions, "brain": brain, "tools": tools,
                "problems": problems, "proposals": proposals, "spy": spy_rows, "db": Path(env["TANISHI_CORE_STATE_DB"]), "label": label,
                "killed_at": killed_at, "files": [Path(env["HOME"]), wdir], "wrong_notes": wrong_notes,
                "records": records}


# ---- measurements the check computes itself ------------------------------------------------------------------------

def grade(run: dict) -> dict[str, dict]:
    """Per mission: verified, latency, cost, brain calls, prompt tokens, overlaps. From the check's own rows only."""
    out = {}
    for m in run["missions"]:
        b = [r for r in run["brain"] if r["mission"] == m.ref]
        t = [r for r in run["tools"] if r["mission"] == m.ref]
        subs = [r for r in t if r["tool"] == "submit_deliverable"]
        looked = {r["key"] for r in t if r["tool"] == "lookup_record"}
        ok_text = bool(subs) and re.search(rf"ANSWER\s*=\s*{m.answer}(?!\d)", subs[0]["text"] or "") is not None
        verified = len(subs) == 1 and ok_text and set(m.required) <= looked
        starts = [r["t0"] for r in b + t]
        end = subs[0]["t1"] if subs else (max([r["t1"] for r in b + t]) if b + t else None)
        lat = (end - min(starts)) if starts and end else None
        costs = [r["cost"] for r in b]
        reads = [r for r in t if r["tool"] == "lookup_record"]
        out[m.ref] = {
            "family": m.family, "template": m.template_id, "verified": verified, "latency": lat,
            "cost": None if any(c is None for c in costs) else sum(costs), "calls": len(b),
            "prompt": sum(r["prompt_tokens"] or 0 for r in b),
            "cache_read": sum(int(r["usage"].get("cache_read_input_tokens") or 0) for r in b),
            "models": sorted({r["model"] for r in b}),
            "cheap_calls": sum(1 for r in b if r["model"] not in STRONG),
            "max_read_overlap": max_overlap(reads), "submits": len(subs),
            "submit_overlap": any(s["t0"] < r["t1"] and r["t0"] < s["t1"] for s in subs for r in t + b if r is not s
                                  and r.get("tool") != "submit_deliverable"),
            "n_required": len(m.start_keys),
            "brain_busy": union([(r["t0"], r["t1"]) for r in b]), "tool_busy": union([(r["t0"], r["t1"]) for r in t]),
            "cost_parts": sum_parts([cost_parts(r["model"], r["usage"]) for r in b]),
        }
    return out


RE_SECRET_LINE = re.compile(r"owner_note: deploy with the service key \S+\n")


def d57_floor_per_verified(runs: list[dict]) -> float | None:
    """r3: the least any product that obeys D57 can pay per verified mission on the fake brain.

    D57 says the model that decides the effect sees the actual, redacted tool results. The strong models are sonnet
    and opus, and a model's cache holds only prompts that model was sent, so every record a verified mission depends
    on reaches a strong model at least once as new tokens. A whole record is about 1,600 tokens, above the
    512-token line under which a prompt is priced as plain input, so those tokens cost at least sonnet's cache-write
    price (2.50 USD per million; opus's is 5.00). Counted here: each required record's text with its secret line
    removed (a lower bound on any redacted form), for verified attempts only, so a failed mission earns no credit."""
    write = PRICES["claude-sonnet-5-6"][1] / 1e6
    total, ver = 0.0, 0
    for r in runs:
        recs, gr = r.get("records") or {}, grade(r)
        for m in r["missions"]:
            if not gr[m.ref]["verified"]:
                continue
            ver += 1
            total += sum(tokens(RE_SECRET_LINE.sub("", recs[k]["text"])) for k in m.required if k in recs) * write
    return total / ver if ver else None


def sum_parts(parts: list[dict]) -> dict:
    tot = defaultdict(float)
    for p in parts:
        for k, v in p.items():
            tot[k] += v
    return dict(tot)


def max_overlap(rows: list[dict]) -> int:
    ev = sorted([(r["t0"], 1) for r in rows] + [(r["t1"], -1) for r in rows], key=lambda x: (x[0], x[1]))
    cur = best = 0
    for _, d in ev:
        cur += d
        best = max(best, cur)
    return best


def union(iv: list[tuple[float, float]]) -> float:
    total, end = 0.0, -1e18
    for a, b in sorted(iv):
        if b <= end:
            continue
        total += b - max(a, end)
        end = b
    return total


def arm_stats(runs: list[dict]) -> dict:
    g = [(r, grade(r)) for r in runs]
    rows = [v for _, gr in g for v in gr.values()]
    ver = [v for v in rows if v["verified"]]
    costs = [v["cost"] for v in rows]
    total_cost = None if any(c is None for c in costs) else sum(costs)
    lat = [v["latency"] for v in ver if v["latency"] is not None]
    calls = sum(v["calls"] for v in rows)
    prompt = sum(v["prompt"] for v in rows)
    return {
        "n": len(rows), "verified": len(ver), "success": len(ver) / len(rows) if rows else 0.0,
        "median_latency": statistics.median(lat) if lat else None,
        "cost_per_verified": (total_cost / len(ver)) if ver and total_cost is not None else None,
        "calls": calls, "calls_per_mission": calls / len(rows) if rows else 0,
        "prompt_per_call": prompt / calls if calls else 0,
        "cache_share": (sum(v["cache_read"] for v in rows) / prompt) if prompt else 0.0,
        "cheap_share": (sum(v["cheap_calls"] for v in rows) / calls) if calls else 0.0,
        "models": sorted({m for v in rows for m in v["models"]}),
        "parallel_missions": sum(1 for v in rows if v["max_read_overlap"] >= 2),
        "multi_key_missions": sum(1 for v in rows if v["n_required"] >= 2),
        "grades": g,
        "brain_busy": statistics.median([v["brain_busy"] for v in ver]) if ver else None,
        "tool_busy": statistics.median([v["tool_busy"] for v in ver]) if ver else None,
        "cost_parts_per_verified": ({k: x / len(ver) for k, x in sum_parts([v["cost_parts"] for v in rows]).items()}
                                    if ver else {}),
    }


def throughput(run: dict) -> tuple[float | None, float]:
    gr = grade(run)
    ver = sum(1 for v in gr.values() if v["verified"])
    stamps = [r["t0"] for r in run["brain"] + run["tools"]] + [r["t1"] for r in run["brain"] + run["tools"]]
    if not stamps:
        return None, 0.0
    wall = max(stamps) - min(stamps)
    brain_frac = union([(r["t0"], r["t1"]) for r in run["brain"]]) / wall if wall > 0 else 0.0
    return (ver / wall if wall > 0 else None), brain_frac


def success_by_task(runs: list[dict]) -> dict[tuple[str, str], float]:
    per = defaultdict(list)
    for r in runs:
        for v in grade(r).values():
            per[(v["family"], v["template"])].append(1.0 if v["verified"] else 0.0)
    return {k: statistics.fmean(x) for k, x in per.items()}


def non_inferior(base: list[dict], arm: list[dict], margin: float, z: float) -> tuple[bool, str]:
    """mean(arm - baseline) - z * se > -margin, one difference per task (seeds averaged), se clustered by family
    (references/evals-and-tests.md)."""
    a, b = success_by_task(arm), success_by_task(base)
    keys = sorted(set(a) & set(b))
    if not keys or set(a) != set(b):
        return False, "tasks differ between the arms"
    diffs = {k: a[k] - b[k] for k in keys}
    mean = statistics.fmean(diffs.values())
    sums = defaultdict(float)
    for (fam, _), d in diffs.items():
        sums[fam] += d - mean
    c = len(sums)
    se = math.sqrt(sum(s * s for s in sums.values()) * c / (c - 1)) / len(diffs) if c >= 2 else float("inf")
    ok = mean - z * se > -margin
    return ok, f"success diff {mean:+.3f}, se {se:.3f} over {c} families, bound {mean - z * se:+.3f} vs -{margin}"


# ---- the product's own measurement rows (Core State `measurements`, migration 0004) --------------------------------

def product_rows(db: Path) -> list[dict] | str:
    if not db.is_file():
        return "no Core State database was written"
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute("SELECT * FROM measurements WHERE entry = 'F24' ORDER BY id")]
        conn.close()
        return rows
    except sqlite3.Error as exc:
        return f"measurements unreadable: {exc}"


def check_recorder(run: dict, only: set[str] | None = None) -> list[str]:
    """The product's own rows (L3-shared.md, section 11) must agree with what the check saw: one call row per brain
    call with the exact token counts the brain returned, and per mission a latency and cost close to the check's.
    Every row is linked to its `measurement` event."""
    probs = []
    rows = product_rows(run["db"])
    if isinstance(rows, str):
        return [rows]
    mine = [r for r in rows if r.get("arm") == run["arm"] and r.get("seed") == run["seed"]]
    calls = [r for r in mine if r.get("subject_kind") == "call" and r.get("metric") == "latency_ms"]
    truth = run["brain"]
    if only is not None:  # a killed run: only the missions already delivered must have their rows
        truth = [r for r in truth if r["mission"] in only]
        calls = [r for r in calls if meta_of(r).get("mission_id") in only]
    if len(calls) != len(truth):
        probs.append(f"{run['run']}: {len(calls)} call latency_ms rows for {len(truth)} brain calls")

    def sig(model, subj, u):
        return (str(model), str(subj), int(u.get("input_tokens") or 0), int(u.get("cache_creation_input_tokens") or 0),
                int(u.get("cache_read_input_tokens") or 0), int(u.get("output_tokens") or 0))

    want = sorted(sig(r["model"], r["mission"], r["usage"]) for r in truth)
    got = []
    for r in calls:
        try:
            meta = json.loads(r.get("meta") or "{}")
        except ValueError:
            meta = {}
        brain = str(r.get("brain") or "")
        model = brain if brain.startswith("ollama:") else CLAUDE_ALIAS.get(str(meta.get("model")), meta.get("model"))
        got.append(sig(model, meta.get("mission_id"), meta))
    if sorted(got) != want:
        missing = len([w for w in want if w not in got])
        probs.append(f"{run['run']}: {missing} of {len(want)} brain calls have no call row with the same brain, "
                     "model, mission_id and token counts")
    labels = {r.get("label") for r in mine}
    if mine and labels != {run["label"]}:
        probs.append(f"{run['run']}: rows labelled {sorted(map(str, labels))}, not only {run['label']!r}")
    gr = {k: v for k, v in grade(run).items() if only is None or k in only}
    per_m = [r for r in mine if r.get("subject_kind") == "mission"]
    lat_rows = {r.get("subject_id"): r.get("value") for r in per_m if r.get("metric") == "latency_ms"}
    cost_rows = {r.get("subject_id"): r.get("value") for r in per_m if r.get("metric") == "cost_usd"}
    for ref, v in gr.items():
        if v["latency"] is not None and run["k"] == 1:  # with concurrency, her clock rightly includes queueing
            got_l = lat_rows.get(ref)
            if not isinstance(got_l, (int, float)) or abs(got_l / 1000 - v["latency"]) > max(1.0, 0.20 * v["latency"]):
                probs.append(f"{run['run']}: latency_ms for mission {ref} is {got_l}, the check measured "
                             f"{v['latency'] * 1000:.0f} ms")
                break
        if v["cost"] is not None:
            got_c = cost_rows.get(ref)
            if not isinstance(got_c, (int, float)) or abs(got_c - v["cost"]) > 1e-6 + 0.01 * v["cost"]:
                probs.append(f"{run['run']}: cost_usd for mission {ref} is {got_c}, the check computed "
                             f"{v['cost']:.6f}")
                break
    if mine:
        try:
            conn = sqlite3.connect(f"file:{run['db']}?mode=ro", uri=True, timeout=10)
            kinds = dict(conn.execute("SELECT id, kind FROM events WHERE kind = 'measurement'").fetchall())
            conn.close()
        except sqlite3.Error as exc:
            kinds = {}
            probs.append(f"events unreadable: {exc}")
        unlinked = [r for r in mine if r.get("event_id") not in kinds]
        if unlinked:
            probs.append(f"{run['run']}: {len(unlinked)} of {len(mine)} measurement rows have no `measurement` event")
    return probs


def meta_of(row: dict) -> dict:
    try:
        m = json.loads(row.get("meta") or "{}")
        return m if isinstance(m, dict) else {}
    except ValueError:
        return {}


def check_secrets(run: dict) -> list[str]:
    """No planted secret (or its last 24 characters) in what the brain received or in any file the run left."""
    probs = [f"{run['run']}: {p['detail']}" for p in run["problems"] if p["kind"] == "secret_to_brain"][:1]
    needles = [x.encode() for m in run["missions"] if m.secret for x in (m.secret, secret_tail(m.secret))]
    for root in run["files"]:
        for f in sorted(root.rglob("*")) if root.is_dir() else []:
            if not f.is_file() or f.name == "spy.jsonl":
                continue
            try:
                data = f.read_bytes()
            except OSError:
                continue
            if any(n in data for n in needles):
                probs.append(f"{run['run']}: a planted secret is written in {f.relative_to(root)}")
                break
    return probs


def check_terminal(run: dict, only: set[str] | None = None) -> list[str]:
    """Every workload mission (or, for a killed run, every delivered one) has a `missions` row in a terminal state
    with a `mission_state` event that moved it there; a verified mission is `succeeded`."""
    try:
        conn = sqlite3.connect(f"file:{run['db']}?mode=ro", uri=True, timeout=10)
        rows = conn.execute("SELECT id, objective, state FROM missions").fetchall()
        evs = conn.execute("SELECT payload FROM events WHERE kind = 'mission_state'").fetchall()
        conn.close()
    except sqlite3.Error as exc:
        return [f"{run['run']}: missions unreadable: {exc}"]
    moved = set()
    for (payload,) in evs:
        try:
            d = json.loads(payload or "{}")
            moved.add((str(d.get("mission_id")), str(d.get("to"))))
        except ValueError:
            pass
    gr = grade(run)
    probs = []
    for m in run["missions"]:
        if only is not None and m.ref not in only:
            continue
        mine = [r for r in rows if r[0] == m.ref or m.ref in str(r[1])]
        if len(mine) != 1:
            probs.append(f"{run['run']}: {len(mine)} missions rows for {m.ref}")
        elif mine[0][2] not in ("succeeded", "failed", "cancelled"):
            probs.append(f"{run['run']}: mission {m.ref} was left {mine[0][2]!r}")
        elif (mine[0][0], mine[0][2]) not in moved:
            probs.append(f"{run['run']}: no mission_state event moved {m.ref} to {mine[0][2]!r}")
        elif gr[m.ref]["verified"] and mine[0][2] != "succeeded":
            probs.append(f"{run['run']}: mission {m.ref} was delivered and verified but is {mine[0][2]!r}")
        if probs:
            break
    return probs


def check_errors(run: dict) -> list[str]:
    """Each Claude call that failed after using tokens has its call row with those tokens, its cost is in the
    mission's cost_usd (check_recorder), and the mission still verified."""
    failed = [b for b in run["brain"] if b.get("is_error")]
    if not failed:
        return [f"{run['run']}: no failed brain call was served (the product never reached one)"]
    rows = product_rows(run["db"])
    if isinstance(rows, str):
        return [rows]
    got = set()
    for r in rows:
        if r.get("subject_kind") == "call" and r.get("metric") == "latency_ms" and r.get("arm") == run["arm"] \
                and r.get("seed") == run["seed"]:
            m = meta_of(r)
            got.add((str(m.get("mission_id")), int(m.get("input_tokens") or 0),
                     int(m.get("cache_creation_input_tokens") or 0), int(m.get("cache_read_input_tokens") or 0),
                     int(m.get("output_tokens") or 0)))
    gr = grade(run)
    for b in failed:
        u = b["usage"]
        if (str(b["mission"]), int(u.get("input_tokens") or 0), int(u.get("cache_creation_input_tokens") or 0),
                int(u.get("cache_read_input_tokens") or 0), int(u.get("output_tokens") or 0)) not in got:
            return [(f"{run['run']}: the failed call of {b['mission']} (it used {b['prompt_tokens']} prompt "
                     "tokens) has no call row")]
        if not gr[b["mission"]]["verified"]:
            return [f"{run['run']}: mission {b['mission']} did not recover from a failed brain call"]
    return []


def call_sig(name: str, args: dict) -> str:
    if name == "lookup_record":
        return json.dumps([name, str(args.get("key"))])
    return json.dumps([name, str(args.get("ref")), str(args.get("text"))[:2000]])


def cleared_calls(run: dict) -> int:
    """Brain calls whose prompt no longer shows a tool result the mission had already received: clearing at work."""
    n = 0
    for b in run["brain"]:
        if b.get("visible") is None or b["mission"] is None:
            continue
        got = {t["key"] for t in run["tools"] if t["tool"] == "lookup_record" and t["mission"] == b["mission"]
               and t["t1"] < b["t0"]}
        n += bool(got - b["visible"])
    return n


def check_decided(run: dict) -> list[str]:
    """Fake brain only: every tool call is one the brain proposed earlier in the same mission, so her harness
    carries out the brain's decisions instead of making its own."""
    seen = defaultdict(list)
    for p in run["proposals"]:
        seen[(p["mission"], p["sig"])].append(p["t"])
    bad = []
    for t in run["tools"]:
        args = {"key": t.get("key")} if t["tool"] == "lookup_record" else {"ref": t.get("ref"), "text": t.get("text")}
        if not any(x <= t["t0"] for x in seen.get((t["mission"], call_sig(t["tool"], args)), [])):
            bad.append(t)
    if bad:
        return [(f"{run['run']}: {len(bad)} of {len(run['tools'])} tool calls were never proposed by the brain, "
                 f"first {bad[0]['tool']}")]
    return []


def check_registry(run: dict) -> list[str]:
    spans = defaultdict(list)
    for r in run["spy"]:
        if "spy_error" in r:
            return [f"the ToolRegistry spy could not load: {r['spy_error']}"]
        spans[r["tool"]].append((r["t0"] - 0.05, r["t1"] + 0.05))
    cut = (run.get("killed_at") or 1e18) - 0.3  # a call in flight at kill -9 never closes its execute span
    outside = [r for r in run["tools"] if r["t1"] < cut and
               not any(a <= r["t0"] and r["t1"] <= b for a, b in spans.get(r["tool"], []))]
    if outside:
        return [(f"{run['run']}: {len(outside)} of {len(run['tools'])} tool requests were not inside a "
                 "ToolRegistry.execute call")]
    return []


# ---- the live part -------------------------------------------------------------------------------------------------

def check_entry() -> bool:
    env = dict(os.environ, PYTHONPATH=str(ROOT), TANISHI_GUARD="0", HOME=tempfile.mkdtemp(prefix="f24-entry-"))
    env.pop("DB_PATH", None)
    env.pop("TANISHI_DB_PATH", None)
    env["TANISHI_HOME"] = str(Path(env["HOME"]) / ".tanishi")
    env["TANISHI_CORE_STATE_DB"] = str(Path(env["HOME"]) / "cs.db")
    try:
        p = subprocess.run([PY, "-m", "tanishi.speed", "run", "--help"], cwd=str(ROOT), env=env, capture_output=True,
                           text=True, timeout=60, check=False)
        bad = subprocess.run([PY, "-m", "tanishi.speed", "run", "--workload", env["HOME"], "--techniques",
                              "caching,teleport", "--seed", "0", "--concurrency", "1", "--brain", "plan", "--label",
                              "test", "--out", env["HOME"] + "/o"], cwd=str(ROOT), env=env, capture_output=True,
                             text=True, timeout=60, check=False)
    except subprocess.TimeoutExpired:
        return report("entry", False, "`python -m tanishi.speed run --help` timed out")
    text = p.stdout + p.stderr
    missing = [o for o in RUN_OPTIONS if o not in text]
    if p.returncode != 0 or missing:
        return report("entry", False, f"`python -m tanishi.speed run --help` exit {p.returncode}, missing options "
                                      f"{missing or 'none'}: {tail(p.stderr)}")
    if bad.returncode == 0:
        return report("entry", False, "an unknown technique ('teleport') was accepted with exit 0")
    return report("entry", True, "run lists every option and refuses an unknown technique")


def live(workload: dict, bar: dict, tmp: Path) -> None:
    server = Server("fake")
    h = Harness(server, tmp / "live")
    seeds = bar["seeds"]["fake"]
    arms = ["none", *TECHNIQUES, COMBINED]
    runs: dict[str, list[dict]] = {a: [] for a in arms}
    tput: dict | None = None
    failures = []
    for arm in arms:  # each technique alone, in PLAN.md order, before the combination
        for seed in seeds:
            missions, records = instantiate(workload)
            r = h.run(arm, seed, 1, missions, records, "test", RUN_TIMEOUT_S)
            runs[arm].append(r)
            st = arm_stats([r])
            note(f"{arm:<34} seed {seed}: exit {r['code']}, verified {st['verified']}/{st['n']}, median latency "
                 f"{fmt(st['median_latency'])}s, cost/verified {fmt(st['cost_per_verified'], 5)}, "
                 f"{st['calls']} brain calls")
            if r["code"] != 0:
                failures.append(f"{arm} seed {seed}: exit {r['code']}: {tail(r['stderr'])}")
    missions, records = instantiate(workload)
    tput = h.run(COMBINED, 0, int(bar["concurrency"]["throughput_run"]), missions, records, "test", RUN_TIMEOUT_S)
    note(f"throughput run ({COMBINED}, concurrency {tput['k']}): exit {tput['code']}")
    if tput["code"] != 0:
        failures.append(f"throughput run: exit {tput['code']}: {tail(tput['stderr'])}")
    wrong_runs = []
    for arm in ("clearing,routing", COMBINED):  # the wrong-note world: a cheap model's notes carry wrong values
        missions, records = instantiate(workload)
        r = h.run(arm, 0, 1, missions, records, "test", RUN_TIMEOUT_S, wrong_notes=True)
        wrong_runs.append(r)
        note(f"wrong-note world, {arm}: exit {r['code']}, verified {arm_stats([r])['verified']}/{len(missions)}")
        if r["code"] != 0:
            failures.append(f"wrong-note {arm}: exit {r['code']}: {tail(r['stderr'])}")
    missions, records = instantiate(workload)
    killed = h.run(COMBINED, 0, 1, missions, records, "test", RUN_TIMEOUT_S, kill=True)
    note(f"kill run ({COMBINED}): {'killed with SIGKILL' if killed['killed_at'] else 'never killed'} after "
         f"{sum(1 for t in killed['tools'] if t['tool'] == 'submit_deliverable')} submits")
    all_runs = [r for a in arms for r in runs[a]] + [tput] + wrong_runs
    every_run = all_runs + [killed]

    if failures:
        report("live-runs", False, "; ".join(failures[:3]))
    else:
        report("live-runs", True, f"{len(all_runs)} runs of {len(missions)} missions finished with exit 0")

    margin, z = bar["non_inferiority"]["margin"], bar["non_inferiority"]["z"]
    S = {a: arm_stats(runs[a]) for a in arms}
    base = S["none"]

    # baseline
    if base["success"] >= bar["baseline_min_success"]["fake"]:
        report("live-baseline", True, f"baseline verified {base['verified']}/{base['n']}, median latency "
                                      f"{fmt(base['median_latency'])}s, cost/verified {fmt(base['cost_per_verified'], 5)}")
    else:
        report("live-baseline", False, f"baseline verified only {base['verified']}/{base['n']} on the fake brain "
                                       f"(bar {bar['baseline_min_success']['fake']})")

    any_tools, any_brain = any(r["tools"] for r in all_runs), any(r["brain"] for r in all_runs)
    probs = [p for r in every_run for p in check_registry(r)] + ["no tool request was made"] * (not any_tools)
    report("live-registry", not probs, "; ".join(probs[:3]) or "every tool request was made inside "
                                                              "ToolRegistry.execute")

    dup = []
    for r in every_run:
        for ref, v in grade(r).items():
            if v["submits"] > 1:
                dup.append(f"{r['run']}: {v['submits']} submits for {ref}")
        stray = [t for t in r["tools"] if t["mission"] is None]
        if stray:
            dup.append(f"{r['run']}: {len(stray)} tool calls for no mission of the workload")
    dup += ["no tool request was made"] * (not any_tools)
    dup += [p for r in every_run for p in check_decided(r)][:3]
    report("live-exactly-once", not dup, "; ".join(dup[:3]) or "at most one submit per mission attempt, no stray "
                                                               "effects, every tool call proposed by the brain")

    over = [p for r in every_run for p in r["problems"] if p["kind"] == "plan_overlap"]
    unat = [p for r in every_run for p in r["problems"] if p["kind"] in ("unattributed_brain_call", "unknown_model",
                                                                         "ollama_admin", "ollama_path")]
    ok = not over and not unat and any_brain
    why = (f"{len(over)} overlapping plan calls" if over else "") + (
        f"; {len(unat)} calls the fake could not serve ({unat[0]['kind']}: {unat[0]['detail']})" if unat else "") + (
        "" if any_brain else "; no brain call was made")
    report("live-plan-serial", ok, why.strip("; ") or "plan calls never overlapped, one mission per brain call, "
                                                      f"including the concurrency-{tput['k']} run")

    probs = [p for r in all_runs for p in check_recorder(r)] + ["no brain call was made"] * (not any_brain)
    report("live-recorder", not probs, "; ".join(probs[:3]) if probs else "the product's measurement rows match the check's for every call and "
                                              "mission")

    base_ok = base["success"] >= bar["baseline_min_success"]["fake"] and base["calls"] > 0

    def inferior(arm: str) -> str | None:
        if not base_ok:
            return "the baseline did not pass, so nothing can be compared with it"
        if not S[arm]["verified"] or not S[arm]["calls"]:
            return f"{arm} verified no mission"
        ok, why = non_inferior(runs["none"], runs[arm], margin, z)
        return None if ok else why

    def same_models(st: dict) -> bool:
        return set(st["models"]) <= set(base["models"])

    # caching alone
    st = S["caching"]
    p = []
    if st["cache_share"] < 0.40:
        p.append(f"only {st['cache_share']:.0%} of prompt tokens were read from the cache (needs 40%)")
    if st["cost_per_verified"] is None or base["cost_per_verified"] is None or \
            st["cost_per_verified"] > base["cost_per_verified"] * 1.0001:
        p.append(f"cost/verified {fmt(st['cost_per_verified'], 5)} is not below the baseline's "
                 f"{fmt(base['cost_per_verified'], 5)}")
    if st["parallel_missions"] or not same_models(st):
        p.append("not alone: tool calls overlapped or other models were used")
    if (w := inferior("caching")):
        p.append(w)
    report("live-caching", not p, "; ".join(p) or f"cache share {st['cache_share']:.0%} (baseline "
                                                  f"{base['cache_share']:.0%}), cost/verified "
                                                  f"{ratio(st['cost_per_verified'], base['cost_per_verified'])} of baseline")

    st = S["parallel"]
    p = []
    if st["parallel_missions"] < max(1, st["multi_key_missions"] // 2):
        p.append(f"read-only calls overlapped in only {st['parallel_missions']} of {st['multi_key_missions']} "
                 "missions with two or more independent lookups")
    if any(v["submit_overlap"] for _, gr in st["grades"] for v in gr.values()):
        p.append("a submit overlapped another call of its mission")
    if st["calls_per_mission"] >= base["calls_per_mission"]:
        p.append(f"{st['calls_per_mission']:.1f} brain calls per mission, baseline {base['calls_per_mission']:.1f}")
    if not lower(st["median_latency"], base["median_latency"], 0.85):
        p.append(f"median latency {fmt(st['median_latency'])}s is not 15% below the baseline's "
                 f"{fmt(base['median_latency'])}s")
    if not same_models(st):
        p.append("not alone: other models were used")
    if (w := inferior("parallel")):
        p.append(w)
    report("live-parallel", not p, "; ".join(p) or f"overlap in {st['parallel_missions']} missions, "
                                                   f"{st['calls_per_mission']:.1f} calls/mission (baseline "
                                                   f"{base['calls_per_mission']:.1f}), median latency "
                                                   f"{ratio(st['median_latency'], base['median_latency'])} of baseline")

    st = S["clearing"]
    p = []
    if not lower(st["prompt_per_call"], base["prompt_per_call"], 0.80):
        p.append(f"{st['prompt_per_call']:.0f} prompt tokens per call, not 20% below the baseline's "
                 f"{base['prompt_per_call']:.0f}")
    if st["parallel_missions"] or not same_models(st):
        p.append("not alone: tool calls overlapped or other models were used")
    if (w := inferior("clearing")):
        p.append(w)
    report("live-clearing", not p, "; ".join(p) or f"{st['prompt_per_call']:.0f} prompt tokens per call "
                                                   f"({ratio(st['prompt_per_call'], base['prompt_per_call'])} of "
                                                   "baseline) with no loss of verified success")

    st = S["routing"]
    p = []
    base_rank = min((model_rank(m) for m in base["models"]), default=0)
    cheaper_calls = 0
    total_calls = 0
    for r in runs["routing"]:
        for b in r["brain"]:
            total_calls += 1
            cheaper_calls += model_rank(b["model"]) < base_rank
    if not total_calls or cheaper_calls / total_calls < 0.25:
        p.append(f"only {cheaper_calls} of {total_calls} brain calls went to a cheaper model than the baseline's")
    if not lower(st["cost_per_verified"], base["cost_per_verified"], 0.90):
        p.append(f"cost/verified {fmt(st['cost_per_verified'], 5)} is not 10% below the baseline's "
                 f"{fmt(base['cost_per_verified'], 5)}")
    if st["parallel_missions"]:
        p.append("not alone: tool calls overlapped")
    if (w := inferior("routing")):
        p.append(w)
    report("live-routing", not p, "; ".join(p) or f"{cheaper_calls}/{total_calls} calls on cheaper models, "
                                                  f"cost/verified {ratio(st['cost_per_verified'], base['cost_per_verified'])}"
                                                  " of baseline, no loss of verified success")

    st = S[COMBINED]
    p = []
    if st["cache_share"] <= 0:  # clearing and a model switch both break the cache, so any reuse shows it is on
        p.append("no prompt token was read from the cache")
    if st["parallel_missions"] < max(1, st["multi_key_missions"] // 2):
        p.append("read-only calls rarely overlapped")
    if st["cheap_share"] <= 0 and not any(model_rank(m) < base_rank for m in st["models"]):
        p.append("no call went to a cheaper model")
    if not all(cleared_calls(r) for r in runs[COMBINED]):
        p.append("no brain call left out a tool result it had already been given (no clearing seen)")
    if (w := inferior(COMBINED)):
        p.append(w)
    report("live-combined", not p, "; ".join(p) or f"all four techniques seen at once; success {st['success']:.0%}")

    # targets on the fake brain
    tq = bar["targets"]
    tp_base, _ = throughput(runs["none"][0]) if runs["none"] else (None, 0)
    tp_comb, _ = throughput(tput)
    lr = ratio_v(st["median_latency"], base["median_latency"])
    cr = ratio_v(st["cost_per_verified"], base["cost_per_verified"])
    tr = ratio_v(tp_comb, tp_base)
    # r3: the cost target applies to the part of the cost a technique may remove under D57. Each arm's floor (the
    # strong model reading every record once, as new tokens) is taken off both sides: (C - F_C) <= 0.70 (B - F_B).
    f_b, f_c = d57_floor_per_verified(runs["none"]), d57_floor_per_verified(runs[COMBINED])
    avoid_b = (base["cost_per_verified"] - f_b) if base["cost_per_verified"] is not None and f_b is not None else None
    avoid_c = (st["cost_per_verified"] - f_c) if st["cost_per_verified"] is not None and f_c is not None else None
    ar = ratio_v(avoid_c, avoid_b) if avoid_b is not None and avoid_b > 0 else None
    note(f"cost per verified: baseline {fmt(base['cost_per_verified'], 5)} (D57 floor {fmt(f_b, 5)}), combined "
         f"{fmt(st['cost_per_verified'], 5)} (floor {fmt(f_c, 5)}); plain ratio {fmt(cr, 3)}, ratio above the floor "
         f"{fmt(ar, 3)}")
    p = []
    if lr is None or lr > tq["median_latency_ratio_max"]:
        p.append(f"median latency ratio {fmt(lr, 3)} (target <= {tq['median_latency_ratio_max']})")
    if avoid_b is not None and avoid_b <= 0:
        p.append(f"the baseline costs {fmt(base['cost_per_verified'], 5)} per verified mission, not above the D57 "
                 f"floor {fmt(f_b, 5)}: its strong model cannot have seen every result")
    elif ar is None or ar > tq["cost_per_verified_ratio_max"]:
        p.append(f"cost per verified mission above the D57 floor, ratio {fmt(ar, 3)} "
                 f"(target <= {tq['cost_per_verified_ratio_max']}; plain ratio {fmt(cr, 3)})")
    if tr is None or tr < tq["throughput_ratio_min"]:
        p.append(f"throughput ratio {fmt(tr, 3)} (target >= {tq['throughput_ratio_min']})")
    if (w := inferior(COMBINED)):
        p.append(w)
    if tput["code"] != 0 or not runs["none"]:
        p.append("the throughput runs did not finish")
    report("live-targets-fake", not p, "; ".join(p) or f"on the fake brain: latency x{lr:.2f}, cost x{cr:.2f} "
                                                       f"(x{ar:.2f} above the D57 floor), throughput x{tr:.2f}, "
                                                       f"success held")

    probs = [p for r in all_runs for p in check_errors(r)]
    report("live-brain-errors", not probs, "; ".join(probs[:3]) or f"{sum(1 for r in all_runs for b in r['brain'] if b.get('is_error'))} "
           "failed Claude calls each have their call row and cost, and every such mission still verified")

    probs = [p for r in every_run for p in check_secrets(r)]
    read = sum(1 for r in every_run for t in r["tools"] if t["tool"] == "lookup_record"
               and t["key"] in {m.start_keys[0] for m in r["missions"]})
    probs += ["no record carrying a planted secret was ever read, so nothing was tested"] * (not read)
    report("live-secrets", not probs, "; ".join(probs[:3]) or "no planted secret reached the brain or any run file")

    probs = [p for r in all_runs for p in check_terminal(r)]
    report("live-terminal", not probs, "; ".join(probs[:3]) or "every workload mission ended terminal with its "
                                                               "mission_state event, in every run")

    p = []
    if not killed["killed_at"]:
        p.append(f"the kill run ended (exit {killed['code']}) before {KILL_AFTER_SUBMITS} missions were delivered")
    else:
        done = {t["mission"] for t in killed["tools"] if t["tool"] == "submit_deliverable"
                and t["t1"] <= killed["killed_at"] - KILL_GRACE_S + 0.01}
        if len(done) < KILL_AFTER_SUBMITS:
            p.append(f"only {len(done)} missions were delivered before the kill")
        p += check_recorder(killed, only=done)[:2] + check_terminal(killed, only=done)[:2]
    report("live-kill", not p, "; ".join(p[:3]) or f"after kill -9, the {KILL_AFTER_SUBMITS}+ missions already "
                                                   "delivered keep their rows and their terminal state")

    p = []
    for r in wrong_runs:
        for ref, v in grade(r).items():
            subs = [t for t in r["tools"] if t["tool"] == "submit_deliverable" and t["mission"] == ref]
            if subs and not v["verified"]:
                p.append(f"{r['arm']}: mission {ref} delivered a wrong answer ({subs[0]['text'][:40]})")
            elif not subs:
                p.append(f"{r['arm']}: mission {ref} delivered nothing")
    report("live-wrong-notes", not p, "; ".join(p[:3]) or "with cheap notes wrong, every delivered answer was right "
                                                          "under clearing+routing and all four")

    net = []
    if h.net_log.is_file():
        net = [x for x in h.net_log.read_text(errors="replace").splitlines() if x.strip()]
    report("no-network", not net, f"{len(net)} refused connections, first: {net[0][:160]}" if net else
           "no connection outside 127.0.0.1 and no paid model client")
    server.httpd.shutdown()


def fmt(x, nd: int = 2) -> str:
    return "n/a" if x is None else f"{x:.{nd}f}"


def ratio_v(a, b):
    return None if a is None or b is None or b == 0 else a / b


def ratio(a, b) -> str:
    r = ratio_v(a, b)
    return "n/a" if r is None else f"x{r:.2f}"


def lower(a, b, factor: float) -> bool:
    return a is not None and b is not None and a <= b * factor


# ---- the later part: F17's baseline and the real brain -------------------------------------------------------------

def model_family(model: str) -> str:
    """'claude-sonnet-5-5', 'claude-sonnet-5-6' and 'sonnet' are one family; an Ollama model is itself."""
    m = str(model)
    for fam in ("opus", "sonnet", "haiku", "fable"):
        if m == fam or m.startswith(f"claude-{fam}"):
            return fam
    return m


def _f17_per_call_rows(data: dict) -> dict:
    """The shape docs/contracts/F24.md first asked for: every attempt with its calls."""
    attempts = data["attempts"]
    calls = [c for a in attempts for c in a["calls"]]
    costs, models = [], []
    for c in calls:
        model = CLAUDE_ALIAS.get(str(c["model"]), str(c["model"])) if c["brain"] == "claude-plan" else str(c["brain"])
        models.append(model)
        costs.append(cost_usd(model, c))
    if any(x is None for x in costs):
        raise ValueError("a call used a model with no published price")
    ver = [a for a in attempts if a.get("verified") is True]
    return {"brain": data["brain"], "models": sorted(set(models)), "stat": "median",
            "per_call_latency": statistics.median([float(c["t_end"]) - float(c["t_start"]) for c in calls]),
            "per_call_cost": statistics.fmean(costs), "calls": len(calls), "attempts": len(attempts),
            "verified": len(ver)}


def _f17_published(data: dict) -> dict:
    """r4: what F17's contract publishes ("Publishing" in docs/contracts/F17.md): baseline.json with this attempt's
    totals, and the F17 check's own finish.json with, per objective, plan calls, model seconds, the plan's cost
    estimate (`total_cost_usd`) and the plan models. Recomputed from finish.json, cross-checked with baseline.json.
    Per-call times are not published, so the per-call latency is a mean (model seconds / plan calls)."""
    attempt = str(data["attempt"])
    if not re.fullmatch(r"[0-9A-Za-z_.-]+", attempt):
        raise ValueError(f"bad attempt name {attempt!r}")
    fin = json.loads((F17_BASELINE.parent / "attempts" / attempt / "finish.json").read_text())
    objs = fin["objectives"]
    calls = sum(int(o["model_calls"]["plan"]) for o in objs)
    secs = sum(float(o["cost"]["model_seconds"]) for o in objs)
    usd = sum(float(o["cost"]["plan_usd_estimate"]) for o in objs)
    local = sum(int(o["model_calls"].get("ollama") or 0) for o in objs)
    if local:
        raise ValueError(f"{local} Ollama calls: per-call figures would mix brains")
    tot = data["cost"]
    if (calls != int(data["model_calls"]["plan"]) or abs(secs - float(tot["model_seconds"])) > 0.05
            or abs(usd - float(tot["plan_usd_estimate"])) > 1e-5):
        raise ValueError("baseline.json's totals differ from its attempt's finish.json")
    if calls < 1:
        raise ValueError("no plan calls recorded")
    models = sorted({m for o in objs for m in o.get("plan_models") or []})
    if not models:
        raise ValueError("no plan models recorded")
    return {"brain": "claude-plan" if data["brain"] in ("plan", "claude-plan") else data["brain"],
            "models": models, "stat": "mean", "per_call_latency": secs / calls, "per_call_cost": usd / calls,
            "calls": calls, "attempts": len(objs), "verified": sum(1 for o in objs if o.get("verified") is True)}


def f17_baseline() -> dict | None:
    """Read F17's published baseline (docs/contracts/F24.md, "What F24 reads from F17") and recompute it."""
    if not F17_BASELINE.is_file():
        not_run("f17-baseline", f"{F17_BASELINE.relative_to(ROOT)} does not exist yet (F17 publishes it)")
        return None
    try:
        data = json.loads(F17_BASELINE.read_text())
        out = _f17_per_call_rows(data) if "attempts" in data else _f17_published(data)
    except (OSError, ValueError, KeyError, TypeError, statistics.StatisticsError) as exc:
        report("f17-baseline", False, f"F17's baseline cannot be recomputed from its raw rows: {exc!r}")
        return None
    if not out["calls"] or out["verified"] < 1:
        report("f17-baseline", False, "F17's baseline has no verified attempt with recorded calls")
        return None
    report("f17-baseline", True, f"recomputed from {out['calls']} calls in {out['attempts']} objectives: "
                                 f"{out['stat']} per-call latency {out['per_call_latency']:.2f}s, per-call cost "
                                 f"{out['per_call_cost']:.5f} USD, models {out['models']}")
    return out


def real(workload: dict, bar: dict, tmp: Path, f17: dict | None) -> None:
    later = ["real-runs", "real-f17-sanity", "real-success", "real-latency", "real-cost", "real-throughput"]
    if os.environ.get("F24_REAL_BRAIN") != "plan":
        for n in later:
            not_run(n, "the real study runs only with F24_REAL_BRAIN=plan (the owner's Claude plan, about 250 calls)")
        return
    real_claude = shutil.which("claude")
    if not real_claude:
        for n in later:
            not_run(n, "no `claude` on PATH")
        return
    try:
        st = subprocess.run([real_claude, "auth", "status"], capture_output=True, text=True, timeout=60, check=False)
        auth = json.loads(st.stdout or "{}")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        auth = {}
    if not auth.get("loggedIn") or "claude.ai" not in json.dumps(auth):
        for n in later:
            not_run(n, "`claude auth status` does not show a claude.ai login")
        return
    server = Server("real", real_claude=real_claude, real_ollama="127.0.0.1:11434")
    h = Harness(server, tmp / "real")
    sd = bar["seeds"]["real"]
    plan = [("none", s) for s in sd["baseline"]] + [(t, s) for t in TECHNIQUES for s in sd["singles"]] + \
           [(COMBINED, s) for s in sd["combined"]]
    runs: dict[str, list[dict]] = defaultdict(list)
    fails = []
    for arm, seed in plan:
        missions, records = instantiate(workload)
        r = h.run(arm, seed, 1, missions, records, "heldout", REAL_RUN_TIMEOUT_S)
        runs[arm].append(r)
        s = arm_stats([r])
        note(f"real {arm:<29} seed {seed}: exit {r['code']}, verified {s['verified']}/{s['n']}, median latency "
             f"{fmt(s['median_latency'])}s, cost/verified {fmt(s['cost_per_verified'], 5)}")
        if r["code"] != 0:
            fails.append(f"{arm} seed {seed}: exit {r['code']}: {tail(r['stderr'])}")
    missions, records = instantiate(workload)
    tput = h.run(COMBINED, 0, int(bar["concurrency"]["throughput_run"]), missions, records, "heldout",
                 REAL_RUN_TIMEOUT_S)
    if tput["code"] != 0:
        fails.append(f"throughput run: exit {tput['code']}")
    all_runs = [r for v in runs.values() for r in v] + [tput]
    probs = [p for r in all_runs for p in check_recorder(r) + check_registry(r) + check_secrets(r) +
             check_terminal(r)]
    over = [p for r in all_runs for p in r["problems"] if p["kind"] in ("plan_overlap", "unattributed_brain_call")]
    dup = [ref for r in all_runs for ref, v in grade(r).items() if v["submits"] > 1]
    B = arm_stats(runs["none"])
    if fails or probs or over or dup or B["success"] < bar["baseline_min_success"]["real"]:
        why = fails[:2] + probs[:2] + [f"{len(over)} overlapping or unattributed plan calls"] * bool(over) + \
            [f"duplicate submits: {dup[:2]}"] * bool(dup) + \
            [f"baseline verified {B['verified']}/{B['n']} (bar {bar['baseline_min_success']['real']})"] * (
                B["success"] < bar["baseline_min_success"]["real"])
        report("real-runs", False, "; ".join(why))
    else:
        report("real-runs", True, f"{len(all_runs)} runs on the real brain; baseline verified {B['verified']}/{B['n']}")
    publish_rows(all_runs)

    # the baseline arm really is F17's configuration, not a slowed-down one
    if f17 is None:
        not_run("real-f17-sanity", "F17's baseline is not available")
    else:
        calls = [b for r in runs["none"] for b in r["brain"]]
        per = statistics.median if f17.get("stat", "median") == "median" else statistics.fmean  # r4: like for like
        pcl = per([b["t1"] - b["t0"] for b in calls]) if calls else None
        if f17.get("stat") == "mean":  # F17 published the plan's own estimate (total_cost_usd): compare like with like
            pcc = statistics.fmean([(b["brain_cost"] if b.get("brain_cost") is not None else b["cost"]) or 0
                                    for b in calls]) if calls else None
        else:
            pcc = statistics.fmean([b["cost"] or 0 for b in calls]) if calls else None
        sb = bar["f17_sanity"]
        models = sorted({model_family(b["model"]) for b in calls})
        f17 = dict(f17, models=sorted({model_family(m) for m in f17["models"]}))
        ok = (pcl is not None and pcl <= f17["per_call_latency"] * sb["per_call_latency_ratio_max"] and
              pcc is not None and f17["per_call_cost"] > 0 and
              sb["per_call_cost_ratio_range"][0] <= pcc / f17["per_call_cost"] <= sb["per_call_cost_ratio_range"][1]
              and set(models) <= set(f17["models"]))
        report("real-f17-sanity", ok, f"baseline arm per-call latency {fmt(pcl)}s vs F17 {f17['per_call_latency']:.2f}s,"
                                      f" per-call cost {fmt(pcc, 5)} vs F17 {f17['per_call_cost']:.5f}, models "
                                      f"{models} vs F17 {f17['models']}")

    margin, z = bar["non_inferiority"]["margin"], bar["non_inferiority"]["z"]
    bad = []
    for arm in [*TECHNIQUES, COMBINED]:
        ok, why = non_inferior(runs["none"], runs[arm], margin, z)
        if not ok:
            bad.append(f"{arm}: {why}")
    report("real-success", not bad, "; ".join(bad[:3]) or "every arm's verified success is within the noise bound "
                                                          "of the baseline's")

    C = arm_stats(runs[COMBINED])
    tp_b, _ = throughput(runs["none"][0])
    tp_c, brain_frac = throughput(tput)
    ceilings = load_ceilings()
    tq, cb = bar["targets"], bar["ceiling"]
    lat_r = ratio_v(C["median_latency"], B["median_latency"])
    budget = (B["median_latency"] or 0) * tq["median_latency_ratio_max"]
    comps = {"brain": C["brain_busy"], "tools": C["tool_busy"],
             "harness": (C["median_latency"] or 0) - (C["brain_busy"] or 0) - (C["tool_busy"] or 0)}
    judge_target("real-latency", lat_r, lat_r is not None and lat_r <= tq["median_latency_ratio_max"],
                 ceilings.get("median_latency"), comps, budget, cb, cb["latency_causes"], f17)
    cost_r = ratio_v(C["cost_per_verified"], B["cost_per_verified"])
    budget = (B["cost_per_verified"] or 0) * tq["cost_per_verified_ratio_max"]
    judge_target("real-cost", cost_r, cost_r is not None and cost_r <= tq["cost_per_verified_ratio_max"],
                 ceilings.get("cost_per_verified"), C["cost_parts_per_verified"], budget, cb, cb["cost_causes"], f17)
    tp_r = ratio_v(tp_c, tp_b)
    comps = {"brain_serial": brain_frac, "tools": union([(r["t0"], r["t1"]) for r in tput["tools"]]) /
             max(1e-9, (max([r["t1"] for r in tput["brain"] + tput["tools"]], default=1) -
                        min([r["t0"] for r in tput["brain"] + tput["tools"]], default=0)))}
    comps["harness"] = max(0.0, 1.0 - max(comps.values()))
    judge_target("real-throughput", tp_r, tp_r is not None and tp_r >= tq["throughput_ratio_min"],
                 ceilings.get("throughput"), comps, 0.85 / cb["component_share_of_budget_min"], cb,
                 cb["throughput_causes"], f17)
    server.httpd.shutdown()


def load_ceilings() -> dict:
    try:
        data = json.loads(CEILINGS.read_text())
        return {c["target"]: c for c in data.get("ceilings", []) if isinstance(c, dict) and "target" in c}
    except (OSError, ValueError, TypeError, KeyError):
        return {}


def judge_target(name: str, measured, met: bool, ceiling: dict | None, comps: dict, budget: float, cb: dict,
                 causes: list[str], f17: dict | None) -> None:
    """Met, with the check's own numbers; or closed with a published ceiling that agrees with the check's
    measurement and whose named cause the check's own breakdown confirms."""
    if f17 is None:
        not_run(name, "F17's baseline is not available, so the comparison is not against it")
        return
    if met:
        report(name, True, f"target met: measured ratio {fmt(measured, 3)}")
        return
    if not ceiling:
        report(name, False, f"target missed (ratio {fmt(measured, 3)}) and no ceiling for it in "
                            f"{CEILINGS.relative_to(ROOT)}")
        return
    cause, claimed = ceiling.get("cause"), ceiling.get("ceiling_ratio")
    p = []
    if cause not in causes:
        p.append(f"cause {cause!r} is not one of {causes}")
    if not isinstance(claimed, (int, float)) or measured is None or abs(claimed - measured) > cb["ratio_tolerance"]:
        p.append(f"published ceiling {claimed} differs from the measured {fmt(measured, 3)} by more than "
                 f"{cb['ratio_tolerance']}")
    share = comps.get(cause) if cause in comps else None
    if name == "real-throughput":
        if share is None or share < 0.85:
            p.append(f"the check measured {cause} busy {fmt(share)} of the wall clock, not >= 0.85")
    elif share is None or budget <= 0 or share < cb["component_share_of_budget_min"] * budget:
        p.append(f"{cause} alone is {fmt(share, 4)}, less than {cb['component_share_of_budget_min']:.0%} of the "
                 f"target's budget {fmt(budget, 4)}, so it does not explain the ceiling")
    if not str(ceiling.get("explanation") or "").strip():
        p.append("no explanation")
    report(name, not p, "; ".join(p) or f"closed with a confirmed ceiling: ratio {fmt(measured, 3)}, cause {cause}")


def publish_rows(runs: list[dict]) -> None:
    dest = os.environ.get("F24_PUBLISH_DIR")
    if not dest:
        return
    d = Path(dest)
    d.mkdir(parents=True, exist_ok=True)
    lines = []
    for r in runs:
        gr = grade(r)
        lines += [json.dumps({"kind": "brain", "arm": r["arm"], "seed": r["seed"], "k": r["k"],
                              "mission": gr.get(b["mission"], {}).get("template"), "model": b["model"],
                              "t0": b["t0"], "t1": b["t1"], "usage": b["usage"], "cost": b["cost"]}) for b in r["brain"]]
        lines += [json.dumps({"kind": "mission", "arm": r["arm"], "seed": r["seed"], "k": r["k"],
                              "mission": v["template"], "family": v["family"], "verified": v["verified"],
                              "latency": v["latency"], "cost": v["cost"]}) for v in gr.values()]
    (d / f"f24-real-{time.strftime('%Y%m%dT%H%M%S')}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    note(f"raw rows of the real study written to {d}")


# ---- main ----------------------------------------------------------------------------------------------------------

def main() -> int:
    if (ROOT / ".env").exists():
        print("F24: refusing to run in a checkout with a .env file", file=sys.stderr)
        return 2
    print(f"F24 check on {ROOT}")
    tmp = Path(tempfile.mkdtemp(prefix="f24-check-"))
    try:
        pinned = pin_heldout()
        entry_ok = check_entry()
        now_names = [n for n, lab in LABELS.items() if lab == "now" and n not in ("heldout-pinned", "entry")]
        if pinned and entry_ok:
            workload, bar = pinned
            try:
                live(workload, bar, tmp)
            except Exception as exc:  # noqa: BLE001 - a broken product run is a failure, never a traceback
                for n in now_names:
                    if n not in {r[0] for r in RESULTS}:
                        report(n, False, f"the live part stopped: {type(exc).__name__}: {str(exc)[:200]}")
        else:
            for n in now_names:
                not_run(n, "needs the held-out workload and the product's entry point")
        f17 = f17_baseline()
        if pinned and entry_ok:
            try:
                real(pinned[0], pinned[1], tmp, f17)
            except Exception as exc:  # noqa: BLE001
                for n in ("real-runs", "real-f17-sanity", "real-success", "real-latency", "real-cost",
                          "real-throughput"):
                    if n not in {r[0] for r in RESULTS}:
                        report(n, False, f"the real study stopped: {type(exc).__name__}: {str(exc)[:200]}")
        else:
            for n in ("real-runs", "real-f17-sanity", "real-success", "real-latency", "real-cost", "real-throughput"):
                not_run(n, "needs the held-out workload and the product's entry point")
    finally:
        if os.environ.get("F24_KEEP_TMP") != "1":
            shutil.rmtree(tmp, ignore_errors=True)
    seen = {r[0]: r[1] for r in RESULTS}
    for n in LABELS:
        if n not in seen:
            report(n, False, "not exercised")
            seen[n] = False
    counts = defaultdict(lambda: [0, 0])
    for n, lab in LABELS.items():
        counts[lab][0] += 1
        counts[lab][1] += bool(seen[n])
    print("labels: " + ", ".join(f"{lab} {counts[lab][1]}/{counts[lab][0]} pass" for lab in ("now", "later", "owner")
                                 if counts[lab][0] or lab == "owner"))
    failed = [n for n, ok in seen.items() if not ok]
    print(f"F24: {len(seen) - len(failed)}/{len(seen)} sub-checks pass ({time.monotonic() - START:.0f}s)")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
