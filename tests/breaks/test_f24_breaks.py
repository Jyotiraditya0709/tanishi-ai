"""F24 breaker: regression tests for breaks of "Fast and cheap, measured" (tanishi/speed/).

Each test fails on agent/measure/f24 at 09ee475 and should pass once the break is fixed. Everything runs on a temp
TANISHI_HOME and Core State, a tiny tool server on 127.0.0.1 and a stand-in `claude` written into the test's own temp
directory (never the real one; no network, no Ollama, no Warden: TANISHI_GUARD=0).
"""
from __future__ import annotations

import json
import os
import re
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SECRET = "sk-ant-api03-" + "Q7vN2xK9pL4mR8tW1yZ6bC3dF5gH0jS"  # secret-shaped (events.redact knows it), not a real key

FAKE_CLAUDE = r'''
import json, math, os, re, signal, sys, time
argv = sys.argv[1:]
tmp = os.environ.get("TMPDIR", "/tmp")
if argv[:2] == ["auth", "status"]:
    print(json.dumps({"authMethod": "claude.ai", "loggedIn": True}))
    raise SystemExit(0)
opts, i = {}, 0
while i < len(argv):
    if argv[i] in ("--model", "--system-prompt", "--json-schema", "--append-system-prompt"):
        opts[argv[i]] = argv[i + 1]; i += 2
    else:
        i += 1
stdin = sys.stdin.read()
mode = json.load(open(os.path.join(tmp, "fake_mode.json")))
model = opts.get("--model", "sonnet")
schema = json.loads(opts.get("--json-schema", "{}"))
props = schema.get("properties", {})
mid = re.search(r"Mission (M-\w+)", stdin).group(1)
start = re.search(r"Start key: (\S+?)[.\s]", stdin).group(1)
values = dict(re.findall(r"VALUE\[([^\]]+)\]=(\d{5})", stdin))
links = list(dict.fromkeys(re.findall(r"NEXT\[([^\]]+)\]=(\S+)", stdin)))
receipt = ("RECEIPT[" + mid + "]=R-") in stdin
logp = os.path.join(tmp, "fake_calls.jsonl")
n_before = sum(1 for _ in open(logp)) if os.path.exists(logp) else 0
tok = math.ceil(len((opts.get("--system-prompt", "") + "\n" + " ".join(argv) + "\n" + stdin).encode()) / 4)
usage = {"input_tokens": tok, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 50}
with open(logp, "a") as f:
    f.write(json.dumps({"mid": mid, "model": model, "stdin": stdin, "argv": argv, "usage": usage}) + "\n")
if mode.get("kill_runner_on_mission") == mid:
    os.kill(os.getppid(), signal.SIGKILL)  # the runner is killed while this mission asks its first question
    time.sleep(5)
if mode.get("error_on_call") == n_before:
    # What `claude -p` prints when it gave up (for example, no valid structured output): it used tokens all the same.
    print(json.dumps({"type": "result", "subtype": "error_max_structured_output_retries", "is_error": True,
                      "result": "", "usage": usage, "modelUsage": {model: usage}}))
    raise SystemExit(1)
wanted = [k for k in dict.fromkeys([start] + [b for _, b in links]) if k not in values]
multi = "actions" in props
acts, done = [], False
if receipt:
    done = True
elif wanted:
    acts = [{"tool": "lookup_record", "input": {"key": k}} for k in wanted]
    acts = acts if multi else acts[:1]
else:
    total = sum(int(v) for v in values.values())
    acts = [{"tool": "submit_deliverable", "input": {"text": f"ANSWER={total}; KEYS={','.join(sorted(values))} {mid}"}}]
notes_vals = dict(values)
if model == "haiku" and mode.get("haiku_misreads") and notes_vals:
    # A weak model's typical slip: it copies one value with two digits swapped. Its lookups are still right.
    k = sorted(notes_vals)[-1]
    v = notes_vals[k]
    notes_vals[k] = v[:3] + v[4] + v[3] if v[3] != v[4] else v[:4] + str((int(v[4]) + 1) % 10)
seen = "\n".join(f"VALUE[{k}]={v}" for k, v in notes_vals.items()) + "\n" + "\n".join(f"NEXT[{a}]={b}" for a, b in links)
reply = {}
if multi:
    reply["actions"] = acts
else:
    reply["action"] = acts[0] if acts else None
if "notes" in props:
    reply["notes"] = seen
if "done" in props:
    reply["done"] = done
print(json.dumps({"type": "result", "is_error": False, "result": json.dumps(reply), "structured_output": reply,
                  "usage": usage, "modelUsage": {model: usage}}))
'''


class ToolServer:
    """lookup_record and submit_deliverable for two missions of three keys each. Logs every request."""

    def __init__(self, *, secret_in: str | None = None) -> None:
        self.log: list[dict] = []
        self.data: dict[str, dict] = {}
        self.missions: list[dict] = []
        for i in range(2):
            mid = f"M-{i:04d}x"
            keys = [f"{mid}-k{j}" for j in range(3)]
            vals = {k: 10000 + (i * 7919 + j * 104729) % 80000 for j, k in enumerate(keys)}
            links = {keys[0]: [keys[1], keys[2]]}
            for k in keys:
                self.data[k] = {"value": vals[k], "next": links.get(k, [])}
            self.missions.append({"id": mid, "start": keys[0], "answer": sum(vals.values()), "keys": keys})
        self.secret_in = secret_in
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def _handler(self):
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                name = self.path.rsplit("/", 1)[-1]
                if name == "lookup_record":
                    time.sleep(0.02)
                    rec = outer.data.get(body.get("key"))
                    if rec is None:
                        out = {"error": "no such key"}
                    else:
                        lines = [f"VALUE[{body['key']}]={rec['value']}"]
                        lines += [f"NEXT[{body['key']}]={n}" for n in rec["next"]]
                        if outer.secret_in == body["key"]:
                            lines.append(f"owner_note: deploy with ANTHROPIC key {SECRET}")
                        out = {"text": "\n".join(lines)}
                else:
                    m = re.search(r"(M-\w+x)", body.get("text", ""))
                    out = {"text": f"RECEIPT[{m.group(1) if m else '?'}]=R-1"}
                outer.log.append({"tool": name, "body": body})
                data = json.dumps(out).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        return H

    def write_workload(self, directory: Path) -> Path:
        base = f"http://127.0.0.1:{self.port}/tool/"
        wl = {"schema": "tanishi.f24.workload/v1", "workload": "f24-break",
              "missions": [{"id": m["id"], "objective": f"Mission {m['id']}. Start key: {m['start']}. Look up every "
                            "record reachable from it, then submit the sum of their values as ANSWER=<integer>; "
                            "KEYS=<keys>.", "tools": ["lookup_record", "submit_deliverable"]} for m in self.missions],
              "tools": [{"name": "lookup_record", "description": "Look up one record by key.", "read_only": True,
                         "input_schema": {"type": "object", "properties": {"key": {"type": "string"}},
                                          "required": ["key"]}, "url": base + "lookup_record"},
                        {"name": "submit_deliverable", "description": "Deliver the final answer once.",
                         "read_only": False,
                         "input_schema": {"type": "object", "properties": {"text": {"type": "string"}},
                                          "required": ["text"]}, "url": base + "submit_deliverable"}]}
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "workload.json").write_text(json.dumps(wl), encoding="utf-8")
        return directory

    def submits(self) -> list[dict]:
        return [x for x in self.log if x["tool"] == "submit_deliverable"]

    def close(self) -> None:
        self.httpd.shutdown()


@pytest.fixture()
def world(tmp_path):
    servers: list[ToolServer] = []

    def make(mode: dict, *, secret_in: str | None = None):
        srv = ToolServer(secret_in=secret_in)
        servers.append(srv)
        wl = srv.write_workload(tmp_path / "wl")
        bindir = tmp_path / "bin"
        bindir.mkdir(exist_ok=True)
        (bindir / "fake_claude.py").write_text(FAKE_CLAUDE, encoding="utf-8")
        exe = bindir / "claude"
        exe.write_text(f"#!/bin/sh\nexec {sys.executable} {bindir / 'fake_claude.py'} \"$@\"\n")
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
        run_tmp = tmp_path / "t"
        run_tmp.mkdir(exist_ok=True)
        (run_tmp / "fake_mode.json").write_text(json.dumps(mode))
        home = tmp_path / "home"
        home.mkdir(exist_ok=True)
        env = {k: v for k, v in os.environ.items()
               if k not in ("DB_PATH", "TANISHI_DB_PATH", "ANTHROPIC_API_KEY", "TANISHI_CLAUDE_PLAN")}
        env.update(HOME=str(home), TANISHI_HOME=str(home / "th"), TANISHI_CORE_STATE_DB=str(tmp_path / "cs.db"),
                   TMPDIR=str(run_tmp), TANISHI_GUARD="0", LANG="C.UTF-8", PATH=f"{bindir}:/usr/bin:/bin")
        return srv, wl, env

    yield make
    for s in servers:
        s.close()


def _run(wl: Path, env: dict, techniques: str, out: Path, *, timeout: float = 120) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "tanishi.speed", "run", "--workload", str(wl), "--techniques",
                           techniques, "--seed", "0", "--concurrency", "1", "--brain", "plan", "--label", "test",
                           "--out", str(out)], capture_output=True, text=True, cwd=ROOT, env=env, timeout=timeout,
                          check=False)


def _calls(env: dict) -> list[dict]:
    p = Path(env["TMPDIR"]) / "fake_calls.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines() if x] if p.exists() else []


def _db(env: dict) -> sqlite3.Connection:
    return sqlite3.connect(env["TANISHI_CORE_STATE_DB"])


# ------------------------------------------------------------------------------------------------ measurements


def test_a_brain_call_that_fails_after_using_tokens_still_has_its_call_row_and_its_cost(world, tmp_path):
    """The contract: exactly one `call` row per brain call served, and each mission's cost_usd is every call's cost.
    A `claude -p` call that ends in an error (is_error, a schema failure, a plan limit, a timeout) has run and used
    tokens, but `Runner._ask` appends a BrainCall only on success: the failed call has no row and costs nothing."""
    _srv, wl, env = world({"error_on_call": 2})  # the third brain call of the run fails, with usage
    r = _run(wl, env, "none", tmp_path / "out")
    assert r.returncode == 0, r.stderr[-1500:]
    served = _calls(env)
    conn = _db(env)
    rows = conn.execute("SELECT meta FROM measurements WHERE entry = 'F24' AND subject_kind = 'call'").fetchall()
    assert len(rows) == len(served), f"{len(served)} brain calls served, {len(rows)} call rows written"
    from tanishi.speed.pricing import call_cost
    for mid, cost in conn.execute("SELECT subject_id, value FROM measurements WHERE entry = 'F24' AND "
                                  "subject_kind = 'mission' AND metric = 'cost_usd'"):
        want = sum(call_cost(c["model"], c["usage"]["input_tokens"], c["usage"]["cache_creation_input_tokens"],
                             c["usage"]["cache_read_input_tokens"], c["usage"]["output_tokens"]) for c in served if c["mid"] == mid)
        assert cost == pytest.approx(want, rel=0.01), f"mission {mid}: cost row {cost}, brain calls cost {want}"


def test_a_kill_mid_run_keeps_the_rows_of_the_missions_already_delivered(world, tmp_path):
    """Rows are written only after every mission has finished (cli.cmd_run -> meter.write). A kill while the second
    mission runs leaves the first mission's delivery made and its brain calls spent, with no measurement row at all."""
    srv, wl, env = world({})
    import random  # the order is Random(seed).shuffle of the workload's missions (Runner.run_all)
    order = [m["id"] for m in srv.missions]
    random.Random(0).shuffle(order)
    (Path(env["TMPDIR"]) / "fake_mode.json").write_text(json.dumps({"kill_runner_on_mission": order[1]}))
    r = _run(wl, env, "none", tmp_path / "out")
    assert r.returncode == -signal.SIGKILL, (r.returncode, r.stderr[-800:])
    delivered = [s for s in srv.submits() if order[0] in s["body"]["text"]]
    assert len(delivered) == 1  # the first mission's effect happened
    conn = _db(env)
    n = conn.execute("SELECT COUNT(*) FROM measurements WHERE entry = 'F24' AND subject_kind = 'call' AND "
                     "json_extract(meta, '$.mission_id') = ?", (order[0],)).fetchone()[0]
    first_calls = [c for c in _calls(env) if c["mid"] == order[0]]
    assert n == len(first_calls), f"mission {order[0]} delivered after {len(first_calls)} brain calls; {n} call rows"


# ------------------------------------------------------------------------------------------------ state


def test_after_a_run_no_workload_mission_is_left_running(world, tmp_path):
    """meter.ensure_missions inserts each workload mission as `running` and nothing ever moves it on: after the run
    says "2 missions attempted, 2 delivered", the Core State still shows both running (L3-shared section 1:
    running -> succeeded / failed / cancelled), with no mission_state event."""
    srv, wl, env = world({})
    r = _run(wl, env, "none", tmp_path / "out")
    assert r.returncode == 0, r.stderr[-1500:]
    assert len(srv.submits()) == 2
    states = dict(_db(env).execute("SELECT id, state FROM missions").fetchall())
    assert states and all(s != "running" for s in states.values()), states


# ------------------------------------------------------------------------------------------------ secrets


def test_a_secret_in_a_tool_reply_does_not_reach_the_cloud_brain_or_the_run_files(world, tmp_path):
    """The lookup's raw text (workload.RAW_TEXT) goes to `claude -p` as it is, not the redacted copy that
    capabilities.call() records; the trace file under --out keeps it too. A key a tool printed leaves the machine."""
    srv, wl, env = world({}, secret_in="M-0000x-k1")
    out = tmp_path / "out"
    r = _run(wl, env, "none", out)
    assert r.returncode == 0, r.stderr[-1500:]
    assert any(x["body"].get("key") == "M-0000x-k1" for x in srv.log)  # the record holding the secret was read
    leaked = [c["mid"] for c in _calls(env) if SECRET in c["stdin"] or any(SECRET in a for a in c["argv"])]
    assert not leaked, f"the secret reached claude's prompt in {len(leaked)} calls"
    files = [p.name for p in out.rglob("*") if p.is_file() and SECRET in p.read_text(errors="replace")]
    assert not files, f"the secret is written unredacted in {files}"


# ------------------------------------------------------------------------------------------------ routing


def test_with_routing_and_clearing_the_effect_is_not_decided_from_the_cheap_models_notes_alone(world, tmp_path):
    """Routing promises that anything with an effect is decided by the strong model. With clearing on, sonnet is asked
    only from haiku's notes (runner._decide), never from the results: it never sees what the tool returned. A haiku
    that copies one value wrong (its lookups all right) makes sonnet deliver a wrong answer, once and for good."""
    srv, wl, env = world({"haiku_misreads": True})
    r = _run(wl, env, "clearing,routing", tmp_path / "out")
    assert r.returncode == 0, r.stderr[-1500:]
    subs = srv.submits()
    assert len(subs) == 2
    for m in srv.missions:
        mine = [s["body"]["text"] for s in subs if m["id"] in s["body"]["text"]]
        assert mine and f"ANSWER={m['answer']};" in mine[0], f"{m['id']}: delivered {mine}, answer {m['answer']}"
