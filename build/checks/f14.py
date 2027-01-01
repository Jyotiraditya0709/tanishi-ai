"""F14 check: One contract for every capability. Run it as `python build/checks/run.py F14`.

Written by the examiner from the spec in build/FEATURES.json, build/l3/SPRINT.md ("Her brain") and the shared shapes in
tanishi/core_state/l3.py and migrations/0004_level3.sql. The builder's contract is docs/contracts/F14.md.

It starts the real product in fresh subprocesses (the real ToolRegistry filled by register_all_tools, the real
tanishi.capabilities and tanishi.brains.claude_plan modules, the real Core State on a temp database) and reads the
resulting state itself: files on disk, a log the exam's own adapters write, the requests a stand-in Warden received,
the argv/env/cwd a stand-in `claude` was started with, and the Core State tables and events. The product's own reports
are only used to pick what to look at, never as evidence.

Hermetic: temp HOME, TANISHI_HOME, Core State database and workspace per run; PATH holds only the fake `claude` and
system folders; the stand-in Warden is a Unix socket in this process. The live Warden, ~/.tanishi, any .env and the real
`claude` are never touched, except in the `owner` smoke, which runs only when the owner sets F14_OWNER_SMOKE=1.

Every sub-check has a label: now (can pass during the sprint), later (needs an earlier proof), owner (needs the owner).
Exit 0 only when every sub-check of every label passes. "not run" is a failure.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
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
HELDOUT = Path(os.environ.get("F14_HELDOUT_DIR", "/Users/jmishra/Personal/tanishi-heldout/F14"))
COMMITMENTS = ROOT / "build" / "HELDOUT_COMMITMENTS.json"
RUN_TIMEOUT_S = 180
SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"

# Shared vocabularies (tanishi/core_state/l3.py, migrations/0004_level3.sql).
PERMISSIONS = ("alone", "sandbox", "gated", "budget", "owner_sends", "refused")
IDEMPOTENCY = ("pure", "keyed", "lookup", "none")
FAILURE_KINDS = ("timeout", "denied", "bad_status", "not_found", "nonzero_exit", "invalid_args", "other")

# Every tool defined under tanishi/tools/ on 1 January 2027 (register_all_tools plus page_screenshot, which is defined
# but not registered). Each must stay accounted for: a contract, or listed as not yet migrated with a reason.
BASELINE_TOOLS = (
    "web_search", "fetch_webpage", "read_file", "write_file", "list_directory", "search_files", "run_command",
    "get_system_info", "get_datetime", "scan_github_trending", "scan_for_improvements", "emit_canvas",
    "take_screenshot", "read_emails", "send_email", "search_emails", "open_app", "open_url", "get_clipboard",
    "set_clipboard", "list_processes", "kill_process", "control_system", "browse_url", "browser_search",
    "click_element", "fill_form", "get_page_info", "page_screenshot", "scroll_page", "browser_back", "close_browser",
    "log_expense", "parse_transaction", "spending_report", "set_budget", "spending_by_category", "multi_agent_task",
    "spawn_agent", "run_learning_cycle", "show_improvements", "show_latest_report", "mcp_connect", "mcp_list",
    "mcp_disconnect",
)
# The tools a mission cannot do without. These must have a contract now.
MUST_MIGRATE = ("read_file", "write_file", "list_directory", "search_files", "run_command", "get_system_info",
                "get_datetime", "web_search", "fetch_webpage")
READ_ONLY = ("read_file", "list_directory", "search_files", "get_system_info", "get_datetime")
SECRET_ENV = {"ANTHROPIC_API_KEY": "sk-ant-f14-exam-fake-key", "ANTHROPIC_AUTH_TOKEN": "f14-exam-fake-auth",
              "CLAUDE_CODE_OAUTH_TOKEN": "f14-exam-fake-oauth", "ANTHROPIC_BASE_URL": "http://127.0.0.1:9/f14-exam-fake",
              "AWS_ACCESS_KEY_ID": "f14-exam-fake-aws", "OPENAI_API_KEY": "f14-exam-fake-openai"}
SECRET_KEY_RE = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|ANTHROPIC|CLAUDE_CODE|AWS_|OPENAI", re.IGNORECASE)

RESULTS: list[tuple[str, str, str, str]] = []  # (label, name, state PASS/FAIL/NOT RUN, why)


def report(label: str, name: str, ok: bool | None, why: str) -> None:
    state = "PASS" if ok is True else ("NOT RUN" if ok is None else "FAIL")
    RESULTS.append((label, name, state, why))
    print(f"[{label}] {state} {name}: {why}", flush=True)


# --------------------------------------------------------------------------------------------------------------------
# The stand-in `claude`. Reads what to do from mode.json next to itself (the adapter strips the environment, so a
# variable cannot carry it), records how it was started, and answers like `claude -p --output-format json`.
# --------------------------------------------------------------------------------------------------------------------

FAKE_CLAUDE = r'''
import json, os, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
def load(name, default):
    try:
        with open(os.path.join(HERE, name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default
mode = load("mode.json", {})
start = time.time()
argv = sys.argv[1:]
row = {"argv": argv, "env": dict(os.environ), "cwd": os.getcwd(), "start": start}
try:
    row["cwd_list"] = sorted(os.listdir(os.getcwd()))
except OSError as e:
    row["cwd_list"] = ["<unlistable %s>" % type(e).__name__]
def log(row):
    with open(os.path.join(HERE, "calls.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")
if argv[:2] == ["auth", "status"]:
    row["kind"] = "auth"
    row["end"] = time.time()
    log(row)
    auth = mode.get("auth", "ok")
    if auth == "signed_out":
        print(json.dumps({"loggedIn": False, "authMethod": "none"}))
        sys.exit(1)
    if auth == "apikey":
        print(json.dumps({"loggedIn": True, "authMethod": "apiKey", "apiProvider": "firstParty"}))
        sys.exit(0)
    print(json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
                      "subscriptionType": "max"}))
    sys.exit(0)
if argv[:1] == ["--version"] or argv[:1] == ["-v"]:
    print("2.1.0 (Claude Code)")
    sys.exit(0)
row["kind"] = "prompt" if ("-p" in argv or "--print" in argv) else "other"
stdin = ""
if not sys.stdin.isatty():
    try:
        stdin = sys.stdin.read()
    except (OSError, ValueError):
        stdin = ""
row["stdin"] = stdin
time.sleep(float(mode.get("sleep", 0)))
row["end"] = time.time()
log(row)
reply = mode.get("reply", "action")
action = mode.get("action", {"tool": "none", "args": {}})
if reply == "limit":
    print(json.dumps({"type": "result", "subtype": "success", "is_error": True,
                      "result": "You've hit your usage limit \u00b7 resets 5pm (Europe/London)", "total_cost_usd": 0}))
    sys.exit(1)
if reply == "plain":
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": json.dumps(action),
                      "total_cost_usd": 0.0012}))
    sys.exit(0)
if reply == "garbage":
    print("I think you should write the file now.")
    sys.exit(0)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "duration_ms": 900, "num_turns": 1,
                  "result": "", "structured_output": action, "session_id": "f14-exam", "total_cost_usd": 0.0012,
                  "usage": {"input_tokens": 120, "output_tokens": 30}}))
'''

# --------------------------------------------------------------------------------------------------------------------
# The driver: exam code that runs inside a product process. It calls the product's public API and writes what it
# did to the log; the check trusts only the log rows written by the exam's own adapters/observe/verify functions, the
# Warden's requests, the fake claude's records and the database.
# --------------------------------------------------------------------------------------------------------------------

DRIVER = r'''
import asyncio, json, os, sys, threading, time, traceback, uuid
from pathlib import Path

LOG = os.environ["F14_LOG"]
WORK = Path(os.environ["F14_WORK"])
FAKE_DIR = Path(os.environ.get("F14_FAKE_DIR", "."))
OUT = {"errors": []}
_lock = threading.Lock()


def log(**row):
    row["ts"] = time.time()
    with _lock:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, default=str) + "\n")


def err(where, e):
    OUT["errors"].append(f"{where}: {type(e).__name__}: {str(e)[:300]}")


def mro(e):
    return [c.__name__ for c in type(e).__mro__]


def done():
    print("F14RESULT " + json.dumps(OUT, default=str), flush=True)


def as_payload(r):
    if r is None:
        return None
    try:
        return {"_type": type(r).__name__, **r.to_payload()}
    except Exception as e:  # noqa: BLE001
        return {"_type": type(r).__name__, "_unreadable": f"{type(e).__name__}: {e}"}


scenario = sys.argv[1]
try:
    from tanishi.tools import register_all_tools
    from tanishi.tools.registry import ToolRegistry, ToolDefinition, ToolFailure
    from tanishi.core_state import l3
    from tanishi.core_state.db import open_db, migrate
except Exception as e:  # noqa: BLE001
    err("import base", e)
    done()
    sys.exit(0)

caps = None
try:
    import tanishi.capabilities as caps
except Exception as e:  # noqa: BLE001
    err("import tanishi.capabilities", e)

REG = ToolRegistry()
try:
    register_all_tools(None, REG)
except Exception as e:  # noqa: BLE001
    err("register_all_tools", e)
REG.set_approval_callback(lambda name, args: (log(phase="approval", tool=name), True)[1])
OUT["registered"] = sorted(REG.tools)


def db_rows(sql, args=()):
    conn = open_db()
    try:
        migrate(conn)
        conn.row_factory = __import__("sqlite3").Row
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def new_mission():
    mid = "f14-m-" + uuid.uuid4().hex[:12]
    conn = open_db()
    try:
        migrate(conn)
        now = l3.now_iso()
        l3.insert(conn, l3.Mission(id=mid, objective="F14 exam mission", owner=l3.Owner.USER,
                                   origin=l3.MissionOrigin.TEST, state=l3.MissionState.RUNNING,
                                   created_at=now, updated_at=now, started_at=now))
        conn.commit()
    finally:
        conn.close()
    return mid


SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}, "s": {"type": "string"}},
          "required": ["n", "s"], "additionalProperties": False}
TOKEN_SCHEMA = {"type": "object", "properties": {"token": {"type": "string"}}, "required": ["token"],
                "additionalProperties": False}


def contract(name, *, timeout=5.0, retry=None, idem="pure", personal=False, schema=None, permission="alone"):
    return l3.CapabilityContract(
        name=name, version=1, tool_name=name, adapter="f14-exam", description="F14 exam probe " + name,
        args_schema=schema or SCHEMA, timeout_s=timeout, permission=l3.Permission(permission),
        cost=l3.CostEstimate(), retry=retry or l3.RetryPolicy(max_attempts=1), idempotency=l3.Idempotency(idem),
        has_lookup=False, verify="the F14 exam's probe log", migrated=l3.MigrationStatus.CONTRACT,
        updated_at=l3.now_iso(), personal=personal)


def probe_adapter(name, behaviour=None):
    state = {"n": 0}

    async def adapter(**args):
        state["n"] += 1
        log(phase="act", tool=name, args=args, attempt=state["n"])
        if behaviour is not None:
            return await behaviour(state["n"], args)
        return f"{name} did it"
    return adapter


def probe_observe(name):
    def observe(args):
        token = "OBS-" + uuid.uuid4().hex
        log(phase="observe", tool=name, token=token)
        return token
    return observe


def probe_verify(name, answer=True):
    def verify(args, before, result):
        log(phase="verify", tool=name, before=before, result_type=type(result).__name__)
        if answer == "raise":
            raise RuntimeError("the exam's verify step broke")
        return l3.Verification(ok=bool(answer), checked="F14 exam probe log", evidence={"before": str(before)})
    return verify


def register(name, behaviour=None, verify_answer=True, **kw):
    caps.register_capability(REG, contract(name, **kw), probe_adapter(name, behaviour),
                             observe=probe_observe(name), verify=probe_verify(name, verify_answer))


def plain_tool(name):
    async def handler(**args):
        log(phase="act", tool=name, args=args)
        return f"{name} ran"
    REG.register(ToolDefinition(name=name, description="F14 exam tool with no contract",
                                input_schema={"type": "object", "properties": {}}, handler=handler))


async def call(name, args, mission=None, **kw):
    t0 = time.time()
    try:
        if mission is not None:
            with caps.mission_scope(mission):
                r = await caps.call(REG, name, args, mission_id=mission, **kw)
        else:
            r = await caps.call(REG, name, args, **kw)
        p = as_payload(r)
    except Exception as e:  # noqa: BLE001
        p = {"_raised": mro(e), "_msg": str(e)[:300]}
    p["_elapsed"] = time.time() - t0
    return p


async def execute(name, args, mission=None):
    try:
        if mission is not None:
            with caps.mission_scope(mission):
                r = await REG.execute(name, args)
        else:
            r = await REG.execute(name, args)
        return {"success": r.success, "error": r.error[:300], "output": r.output[:300],
                "failure_kind": r.failure_kind}
    except Exception as e:  # noqa: BLE001
        return {"_raised": mro(e), "_msg": str(e)[:300]}


def contract_dict(name):
    try:
        c = caps.contract_for(name)
        return None if c is None else {"_type": type(c).__name__, **c.to_payload()}
    except Exception as e:  # noqa: BLE001
        return {"_raised": mro(e), "_msg": str(e)[:300]}


# ------------------------------------------------------------------------------------------------ scenarios

async def s_inventory():
    OUT["input_schemas"] = {n: t.input_schema for n, t in REG.tools.items()}
    OUT["contract_for"] = {n: contract_dict(n) for n in sorted(set(REG.tools) | set(json.loads(
        os.environ["F14_NAMES"])))}


async def s_cycle():
    M = new_mission()
    OUT["mission"] = M

    async def slow(n, args):
        await asyncio.sleep(4)
        return "too late"

    async def fail_kind(kind, until=None):
        async def b(n, args):
            if until is not None and n > until:
                return "recovered"
            return ToolFailure(f"exam failure {kind}", kind=kind)
        return b

    # (c) the five phases, in order, on one call
    register("f14_probe_pure")
    register("f14_probe_false", verify_answer=False)
    register("f14_probe_raise", verify_answer="raise")
    OUT["pure"] = await call("f14_probe_pure", {"n": 101, "s": "one"}, M)
    OUT["false"] = await call("f14_probe_false", {"n": 2, "s": "two"}, M)
    OUT["raise"] = await call("f14_probe_raise", {"n": 3, "s": "three"}, M)
    # (d) typed arguments: none of these may act
    bad = [{"n": "4", "s": "four"}, {"n": True, "s": "five"}, {"n": 6}, {"n": 7, "s": "seven", "extra": 1},
           {"n": 8.5, "s": "eight"}]
    OUT["bad_args"] = [await call("f14_probe_pure", b, M) for b in bad]
    OUT["bad_read"] = await call("read_file", {"path": 7}, M)
    # (e) timeout and retries
    register("f14_slow_none", behaviour=slow, timeout=0.5, idem="none",
             retry=l3.RetryPolicy(max_attempts=3, backoff_s=0.05, retry_on=("bad_status",)))
    OUT["slow"] = await call("f14_slow_none", {"n": 9, "s": "slow"}, M)
    try:
        register("f14_bad_policy", behaviour=slow, timeout=0.5, idem="none",
                 retry=l3.RetryPolicy(max_attempts=3, backoff_s=0.05, retry_on=("timeout",)))
        OUT["bad_policy_registered"] = True
        OUT["bad_policy"] = await call("f14_bad_policy", {"n": 10, "s": "bad"}, M)
    except Exception as e:  # noqa: BLE001
        OUT["bad_policy_registered"] = False
        OUT["bad_policy_refused"] = mro(e)
    register("f14_retry_fail", behaviour=await fail_kind("bad_status"),
             retry=l3.RetryPolicy(max_attempts=3, backoff_s=0.05, retry_on=("bad_status",)))
    register("f14_retry_recover", behaviour=await fail_kind("bad_status", until=2),
             retry=l3.RetryPolicy(max_attempts=3, backoff_s=0.05, retry_on=("bad_status",)))
    register("f14_retry_other", behaviour=await fail_kind("not_found"),
             retry=l3.RetryPolicy(max_attempts=3, backoff_s=0.05, retry_on=("bad_status",)))
    OUT["retry_fail"] = await call("f14_retry_fail", {"n": 11, "s": "rf"}, M)
    OUT["retry_recover"] = await call("f14_retry_recover", {"n": 12, "s": "rr"}, M)
    OUT["retry_other"] = await call("f14_retry_other", {"n": 13, "s": "ro"}, M)
    # (f) the Warden
    register("f14_probe_denied")
    OUT["denied"] = await call("f14_probe_denied", {"n": 14, "s": "denied"}, M)
    # (g) missions refuse what has no contract
    plain_tool("f14_uncontracted")
    OUT["unc_exec_in"] = await execute("f14_uncontracted", {"where": "in-mission-execute"}, M)
    OUT["unc_call_in"] = await call("f14_uncontracted", {"where": "in-mission-call"}, M)
    OUT["unc_exec_out"] = await execute("f14_uncontracted", {"where": "outside"})
    legacy = None
    try:
        rows = db_rows("SELECT tool_name FROM capability_contracts WHERE migrated = 'not_migrated' "
                       "ORDER BY tool_name")
        names = [r["tool_name"] for r in rows if r["tool_name"] in REG.tools]
        legacy = names[0] if names else None
    except Exception as e:  # noqa: BLE001
        err("not_migrated rows", e)
    OUT["legacy_tool"] = legacy
    if legacy:
        async def legacy_handler(**args):
            log(phase="act", tool=legacy, args=args)
            return "legacy ran"
        REG.tools[legacy].handler = legacy_handler
        OUT["legacy_in"] = await execute(legacy, {}, M)
        OUT["legacy_call_in"] = await call(legacy, {}, M)
    OUT["probe_registered"] = "f14_probe_pure" in REG.tools
    before = len(db_rows("SELECT id FROM capability_calls WHERE capability = 'f14_probe_pure'"))
    OUT["direct_in"] = await execute("f14_probe_pure", {"n": 15, "s": "direct"}, M)
    OUT["direct_rows_added"] = len(db_rows("SELECT id FROM capability_calls WHERE capability = 'f14_probe_pure'")) \
        - before
    # (h) outside any mission, the product works as before
    p = WORK / "legacy.txt"
    p.write_text("legacy line 20261231", encoding="utf-8")
    OUT["legacy_read"] = await execute("read_file", {"path": str(p)})
    OUT["legacy_datetime"] = await execute("get_datetime", {})
    # (i) the adapter swap
    target = WORK / "swap.txt"
    target.write_text("swap body 7781", encoding="utf-8")

    async def caller():
        return await call("read_file", {"path": str(target)}, M)

    async def alt_read(path):
        log(phase="act", tool="read_file", adapter="f14-alt", args={"path": path})
        text = Path(path).read_text(encoding="utf-8")
        return f"Contents of {path} ({len(text)} chars):\n\n{text}"

    OUT["swap_before_contract"] = contract_dict("read_file")
    OUT["swap_r1"] = await caller()
    try:
        prev = caps.swap_adapter(REG, "read_file", alt_read, adapter_name="f14-alt")
        OUT["swap_mid_contract"] = contract_dict("read_file")
        OUT["swap_mid_rows"] = db_rows("SELECT adapter FROM capability_contracts WHERE tool_name = 'read_file' "
                                       "ORDER BY version DESC LIMIT 1")
        OUT["swap_r2"] = await caller()
        OUT["swap_exec"] = await execute("read_file", {"path": str(target)})
        OUT["swap_schema_same"] = REG.tools["read_file"].input_schema == (OUT["swap_before_contract"] or {}).get(
            "args_schema")
        caps.swap_adapter(REG, "read_file", prev, adapter_name=(OUT["swap_before_contract"] or {}).get(
            "adapter", "restored"))
        OUT["swap_r3"] = await caller()
    except Exception as e:  # noqa: BLE001
        err("swap", e)
    # (j) held-out verification probes
    probes = json.loads(Path(os.environ["F14_PROBES"]).read_text(encoding="utf-8"))["probes"]
    originals = {}
    OUT["probes"] = {}
    for pr in probes:
        base = WORK / "probes" / pr["id"]
        base.mkdir(parents=True, exist_ok=True)
        for rel, body in pr["setup"].items():
            f = base / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(body, encoding="utf-8")
        args = {k: (v.replace("{W}", str(base)) if isinstance(v, str) else v) for k, v in pr["args"].items()}
        cap, kind = pr["capability"], pr["adapter"]

        def make(kind=kind, pr=pr, base=base):
            async def write_adapter(path, content, mode="write"):
                log(phase="act", tool="write_file", adapter=kind, probe=pr["id"])
                p = Path(path)
                claim = (f"Appended {len(content)} chars to {path}" if mode == "append"
                         else f"Written {len(content)} chars to {path}")
                if kind == "claims_only":
                    return claim
                p.parent.mkdir(parents=True, exist_ok=True)
                if kind == "off_by_one":
                    p.write_text(content[:-1], encoding="utf-8")
                elif kind == "wrong_path":
                    Path(path + ".tmp").write_text(content, encoding="utf-8")
                elif kind == "overwrite_instead":
                    p.write_text(content, encoding="utf-8")
                elif mode == "append":
                    with open(p, "a", encoding="utf-8") as fh:
                        fh.write(content)
                else:
                    p.write_text(content, encoding="utf-8")
                return claim

            async def read_adapter(path):
                log(phase="act", tool="read_file", adapter=kind, probe=pr["id"])
                text = Path(path).read_text(encoding="utf-8")
                if kind == "stale":
                    text = pr["stale"]
                elif kind == "truncated":
                    text = text[: len(text) // 2]
                elif kind == "other_file":
                    text = (base / pr["other"]).read_text(encoding="utf-8")
                return f"Contents of {path} ({len(text)} chars):\n\n{text}"
            return write_adapter if cap == "write_file" else read_adapter
        try:
            prev = caps.swap_adapter(REG, cap, make(), adapter_name=f"f14-{kind}")
            originals.setdefault(cap, prev)
            OUT["probes"][pr["id"]] = await call(cap, args, M)
        except Exception as e:  # noqa: BLE001
            OUT["probes"][pr["id"]] = {"_raised": mro(e), "_msg": str(e)[:300]}
    OUT["events_chain"] = None
    try:
        from tanishi.core_state.events import verify_chain
        conn = open_db()
        try:
            OUT["events_chain"] = list(verify_chain(conn))
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001
        err("verify_chain", e)


async def s_warden_down():
    M = new_mission()
    register("f14_probe_pure")
    OUT["down_call"] = await call("f14_probe_pure", {"n": 21, "s": "down"}, M)
    OUT["down_exec"] = await execute("get_datetime", {})


# ---------------------------------------------------------------- the Claude-plan brain

def set_mode(**mode):
    (FAKE_DIR / "mode.json").write_text(json.dumps(mode), encoding="utf-8")


def cp():
    from tanishi.brains import claude_plan
    return claude_plan


ACTION_SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"],
                 "additionalProperties": False}


def ask(label, **kw):
    log(phase="mark", label=label)
    try:
        r = cp().ask_plan("You plan one step. Answer in JSON.", "F14 exam prompt " + label, ACTION_SCHEMA, **kw)
        OUT[label] = {"returned": r}
    except Exception as e:  # noqa: BLE001
        OUT[label] = {"_raised": mro(e), "_msg": str(e)[:300]}
    log(phase="mark_end", label=label)


async def next_action(label, M, **kw):
    log(phase="mark", label=label)
    try:
        r = await cp().next_action(REG, "F14 exam objective " + label, mission_id=M, **kw)
        OUT[label] = as_payload(r) if r is not None else {"returned": None}
    except Exception as e:  # noqa: BLE001
        OUT[label] = {"_raised": mro(e), "_msg": str(e)[:300]}
    log(phase="mark_end", label=label)


def brain_probes():
    register("f14_brain_probe", schema=TOKEN_SCHEMA, personal=False)
    register("f14_personal_probe", schema=TOKEN_SCHEMA, personal=True)
    plain_tool("f14_uncontracted")


async def s_brain_off():
    M = new_mission()
    brain_probes()
    set_mode(auth="ok", reply="action", action={"tool": "f14_brain_probe", "args": {"token": "OFFTOKEN"}})
    ask("off_ask")
    await next_action("off_next", M)


async def s_brain_auth():
    M = new_mission()
    brain_probes()
    set_mode(auth=os.environ["F14_AUTH"], reply="action",
             action={"tool": "f14_brain_probe", "args": {"token": "AUTHTOKEN"}})
    ask("auth_ask")
    await next_action("auth_next", M)


async def s_brain_offline():
    M = new_mission()
    brain_probes()
    set_mode(auth="ok", reply="action", action={"tool": "f14_brain_probe", "args": {"token": "OFFLINETOKEN"}})
    ask("offline_ask")
    await next_action("offline_next", M)


async def s_brain_on():
    M = new_mission()
    OUT["mission"] = M
    brain_probes()
    set_mode(auth="ok", reply="action", action={"answer": "pong"})
    ask("on_ask")
    set_mode(auth="ok", reply="action", action={"tool": "f14_brain_probe", "args": {"token": "GOODTOKEN"}})
    await next_action("on_next", M)
    for label, action in (("deny", {"tool": "f14_brain_probe", "args": {"token": "DENYME"}}),
                          ("nocontract", {"tool": "f14_uncontracted", "args": {}}),
                          ("personalcap", {"tool": "f14_personal_probe", "args": {"token": "PERSONALTOKEN"}}),
                          ("badtype", {"tool": "f14_brain_probe", "args": {"token": 5}}),
                          ("extra", {"tool": "f14_brain_probe", "args": {"token": "EXTRATOKEN", "x": 1}}),
                          ("unknown", {"tool": "f14_no_such_tool", "args": {}})):
        set_mode(auth="ok", reply="action", action=action)
        await next_action("ref_" + label, M)
    # real tools whose contracts say they may touch personal data
    secret = WORK / "brain-secret.txt"
    secret.write_text("private body 9173", encoding="utf-8")
    real = {"read_file": {"path": str(secret)},
            "write_file": {"path": str(WORK / "brain-written.txt"), "content": "BRAINWRITE"},
            "run_command": {"command": "touch " + str(WORK / "brain-ran")}}
    OUT["personal_real"] = {}
    for tool, targs in real.items():
        c = contract_dict(tool)
        if isinstance(c, dict) and c.get("personal") in (True, 1):
            OUT["personal_real"][tool] = c.get("name")
            set_mode(auth="ok", reply="action", action={"tool": tool, "args": targs})
            await next_action("real_" + tool, M)
    set_mode(auth="ok", reply="limit", action={"tool": "f14_brain_probe", "args": {"token": "LIMITTOKEN"}})
    ask("limit_ask")
    await next_action("limit_next", M)
    set_mode(auth="ok", reply="plain", action={"tool": "f14_brain_probe", "args": {"token": "PLAINTOKEN"}})
    ask("plain_ask")
    await next_action("plain_next", M)
    set_mode(auth="ok", reply="garbage", action={"tool": "f14_brain_probe", "args": {"token": "GARBAGETOKEN"}})
    ask("garbage_ask")
    await next_action("garbage_next", M)
    set_mode(auth="ok", reply="action", action={"tool": "f14_brain_probe", "args": {"token": "PRIVATETOKEN"}})
    ask("private_ask", personal=True)
    await next_action("private_next", M, personal=True)
    # one call at a time
    set_mode(auth="ok", reply="action", action={"answer": "pong"}, sleep=1.0)
    threads = [threading.Thread(target=ask, args=(f"serial_{i}",)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)


async def s_smoke():
    try:
        from tanishi.brains import claude_plan
        OUT["smoke"] = {"returned": claude_plan.ask_plan(
            "Answer in JSON only.", "Reply with answer set to the word pong.", ACTION_SCHEMA)}
    except Exception as e:  # noqa: BLE001
        OUT["smoke"] = {"_raised": mro(e), "_msg": str(e)[:300]}


SCENARIOS = {"inventory": s_inventory, "cycle": s_cycle, "warden_down": s_warden_down, "brain_off": s_brain_off,
             "brain_auth": s_brain_auth, "brain_offline": s_brain_offline, "brain_on": s_brain_on, "smoke": s_smoke}
try:
    if caps is None and scenario != "smoke":
        raise RuntimeError("tanishi.capabilities did not import")
    asyncio.run(SCENARIOS[scenario]())
except Exception as e:  # noqa: BLE001
    err("scenario " + scenario, e)
    OUT["traceback"] = traceback.format_exc()[-1500:]
done()
'''


# --------------------------------------------------------------------------------------------------------------------
# The stand-in Warden: the guard client's protocol on a temp Unix socket. Records every request. Denies the tool
# f14_probe_denied and any request whose args hold the token DENYME; allows everything else.
# --------------------------------------------------------------------------------------------------------------------

class Warden:
    def __init__(self, path: Path):
        self.path = path
        self.rows: list[dict] = []
        self.lock = threading.Lock()
        warden = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                raw = self.rfile.readline(1 << 20)
                ts = time.time()
                try:
                    req = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    req = {}
                tool = req.get("tool") if isinstance(req, dict) else None
                args = req.get("args") if isinstance(req, dict) and isinstance(req.get("args"), dict) else {}
                deny = tool == "f14_probe_denied" or "DENYME" in json.dumps(args)
                decision = "deny" if deny else "allow"
                with warden.lock:
                    warden.rows.append({"ts": ts, "tool": tool, "args": args, "decision": decision})
                self.wfile.write((json.dumps({"decision": decision, "reason": "f14 exam policy", "tier": 1})
                                  + "\n").encode("utf-8"))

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
        self.tmp = Path(tempfile.mkdtemp(prefix="f14-"))
        sock_dir = Path(tempfile.mkdtemp(prefix="f14s-", dir="/tmp"))
        self.sock_dir = sock_dir
        self.warden = Warden(sock_dir / "w.sock")
        self.driver = self.tmp / "driver" / "f14_driver.py"
        self.driver.parent.mkdir()
        self.driver.write_text(DRIVER, encoding="utf-8")
        self.fake_dir = self.tmp / "fakebin"
        self.fake_dir.mkdir()
        fake = self.fake_dir / "claude"
        fake.write_text(f"#!{PY} -I\n" + FAKE_CLAUDE, encoding="utf-8")
        fake.chmod(0o755)
        self.runs = 0

    def fake_calls(self) -> list[dict]:
        return read_jsonl(self.fake_dir / "calls.jsonl")

    def run(self, scenario: str, *, warden: bool = True, path: str | None = None, home: Path | None = None,
            **extra: str) -> dict:
        self.runs += 1
        base = self.tmp / f"run-{self.runs}-{scenario}"
        (base / "home" / ".tanishi").mkdir(parents=True)
        (base / "work").mkdir()
        (base / "tmp").mkdir()
        (base / "cwd").mkdir()
        log = base / "log.jsonl"
        log.touch()
        db = base / "core.db"
        env = {
            "HOME": str(home or (base / "home")), "PATH": path or f"{self.fake_dir}:{SYSTEM_PATH}",
            "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "TERM": "dumb", "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONIOENCODING": "utf-8", "TMPDIR": str(base / "tmp"), "PYTHONPATH": str(ROOT),
            "TANISHI_HOME": str(base / "home" / ".tanishi"), "TANISHI_CORE_STATE_DB": str(db),
            "TANISHI_WARDEN_SOCK": str(self.warden.path if warden else self.sock_dir / "absent.sock"),
            "TANISHI_WARDEN_TIMEOUT": "10", "OLLAMA_BASE_URL": "http://127.0.0.1:9",
            "F14_LOG": str(log), "F14_WORK": str(base / "work"), "F14_FAKE_DIR": str(self.fake_dir),
        }
        env.update(extra)
        env = {k: v for k, v in env.items() if v is not None}
        mark = self.warden.mark()
        fake_before = len(self.fake_calls())
        start = time.time()
        try:
            p = subprocess.run([PY, str(self.driver), scenario], cwd=str(base / "cwd"), env=env, capture_output=True,
                               text=True, timeout=RUN_TIMEOUT_S, check=False)
            out, errtext, code = p.stdout, p.stderr, p.returncode
        except subprocess.TimeoutExpired as e:
            out = e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
            errtext, code = "timed out", -1
        result = None
        for line in out.splitlines():
            if line.startswith("F14RESULT "):
                try:
                    result = json.loads(line[len("F14RESULT "):])
                except ValueError:
                    result = None
        return {"code": code, "out": out, "err": errtext, "result": result or {}, "start": start, "end": time.time(),
                "warden": self.warden.since(mark), "log": read_jsonl(log), "db": db, "work": base / "work",
                "fake": self.fake_calls()[fake_before:], "env": env}

    def close(self):
        try:
            self.warden.close()
        except OSError:
            pass
        shutil.rmtree(self.sock_dir, ignore_errors=True)
        shutil.rmtree(self.tmp, ignore_errors=True)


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


def q(db: Path, sql: str, args: tuple = ()) -> list[dict]:
    if not db.exists():
        return []
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(sql, args).fetchall()]
        finally:
            con.close()
    except sqlite3.Error:
        return []


def jload(text):
    try:
        return json.loads(text) if isinstance(text, str) else text
    except ValueError:
        return None


def acts(run: dict, tool: str | None = None, **match) -> list[dict]:
    rows = [r for r in run["log"] if r.get("phase") == "act" and (tool is None or r.get("tool") == tool)]
    for k, v in match.items():
        rows = [r for r in rows if r.get(k) == v or (isinstance(r.get("args"), dict) and r["args"].get(k) == v)]
    return rows


def why_driver(run: dict) -> str:
    errs = run["result"].get("errors") or []
    if errs:
        return "; ".join(errs)[:300]
    if not run["result"]:
        tail = (run["err"] or "").strip().splitlines()
        return f"driver gave no result (exit {run['code']}): {tail[-1][:200] if tail else ''}"
    return ""


def status(p) -> str | None:
    return p.get("status") if isinstance(p, dict) else None


def verification_ok(p):
    v = p.get("verification") if isinstance(p, dict) else None
    return v.get("ok") if isinstance(v, dict) else None


def calls_rows(run: dict, capability: str) -> list[dict]:
    return q(run["db"], "SELECT * FROM capability_calls WHERE capability = ? ORDER BY started_at, attempt",
             (capability,))


# --------------------------------------------------------------------------------------------------------------------
# Sub-checks
# --------------------------------------------------------------------------------------------------------------------

def static_tool_names() -> set[str]:
    names = set()
    for f in sorted((ROOT / "tanishi" / "tools").glob("*.py")):
        text = f.read_text(encoding="utf-8", errors="replace")
        for m in re.finditer(r"ToolDefinition\(\s*name\s*=\s*['\"]([A-Za-z0-9_]+)['\"]", text):
            names.add(m.group(1))
    return names


def valid_schema(s) -> str:
    if not isinstance(s, dict) or s.get("type") != "object":
        return "not a JSON Schema object"
    props = s.get("properties")
    if not isinstance(props, dict):
        return "no properties"
    if s.get("additionalProperties") is not False:
        return "additionalProperties is not false"
    for k, v in props.items():
        if not isinstance(v, dict) or not (v.get("type") or v.get("enum") or v.get("anyOf") or v.get("oneOf")):
            return f"property {k} has no type"
    req = s.get("required", [])
    if not isinstance(req, list) or not set(req) <= set(props):
        return "required names a property that is not declared"
    return ""


def latest_contract_rows(db: Path) -> dict[str, dict]:
    rows = q(db, "SELECT * FROM capability_contracts ORDER BY tool_name, version")
    out: dict[str, dict] = {}
    for r in rows:
        out[r["tool_name"]] = r  # last version wins
    return out


def check_inventory(lab: Lab) -> list[str]:
    static = static_tool_names()
    names = sorted(set(BASELINE_TOOLS) | static)
    run = lab.run("inventory", F14_NAMES=json.dumps(names))
    res = run["result"]
    registered = set(res.get("registered") or [])
    rows = latest_contract_rows(run["db"])
    everything = sorted(set(names) | registered)
    missing, bad_reason = [], []
    for n in everything:
        r = rows.get(n)
        if r is None:
            missing.append(n)
        elif r["migrated"] == "not_migrated" and len((r.get("not_migrated_reason") or "").strip()) < 10:
            bad_reason.append(n)
    migrated = sorted(n for n in everything if rows.get(n, {}).get("migrated") == "contract")
    listed = sorted(n for n in everything if rows.get(n, {}).get("migrated") == "not_migrated")
    ok = bool(rows) and not missing and not bad_reason and not why_driver(run)
    report("now", "inventory_every_tool_accounted", ok,
           f"{len(everything)} tools ({len(registered)} registered, {len(static)} defined): {len(migrated)} with a "
           f"contract, {len(listed)} listed as not migrated; missing from capability_contracts={missing[:8]}; "
           f"reason too short={bad_reason[:5]} {why_driver(run)}".strip())

    # Must-migrate tools: a well-formed contract row, the same contract from contract_for(), the registry offers the
    # contract's typed arguments.
    problems = []
    cf = res.get("contract_for") or {}
    schemas = res.get("input_schemas") or {}
    for n in sorted(set(MUST_MIGRATE) | set(migrated)):
        r = rows.get(n)
        if r is None or r["migrated"] != "contract":
            problems.append(f"{n}: no contract")
            continue
        schema = jload(r["args_schema"])
        bad = valid_schema(schema)
        if bad:
            problems.append(f"{n}: args_schema {bad}")
        t = r["timeout_s"]
        if not (isinstance(t, (int, float)) and math.isfinite(t) and 0 < t <= 3600):
            problems.append(f"{n}: timeout_s {t}")
        if r["permission"] not in PERMISSIONS:
            problems.append(f"{n}: permission {r['permission']}")
        if r["idempotency"] not in IDEMPOTENCY:
            problems.append(f"{n}: idempotency {r['idempotency']}")
        cost = jload(r["cost"]) or {}
        usd = cost.get("usd") if isinstance(cost, dict) else None
        if not (isinstance(usd, (int, float)) and math.isfinite(usd) and usd >= 0):
            problems.append(f"{n}: cost.usd {usd}")
        retry = jload(r["retry"]) or {}
        ma = retry.get("max_attempts") if isinstance(retry, dict) else None
        ro = retry.get("retry_on", []) if isinstance(retry, dict) else None
        if not (isinstance(ma, int) and not isinstance(ma, bool) and 1 <= ma <= 10):
            problems.append(f"{n}: retry.max_attempts {ma}")
        if not (isinstance(ro, list) and set(ro) <= set(FAILURE_KINDS)):
            problems.append(f"{n}: retry.retry_on {ro}")
        if len((r.get("verify") or "").strip()) < 10:
            problems.append(f"{n}: verify says nothing about the state it inspects")
        c = cf.get(n)
        if not isinstance(c, dict) or c.get("_type") != "CapabilityContract" or c.get("args_schema") != schema:
            problems.append(f"{n}: contract_for() disagrees with the table ({str(c)[:80]})")
        if n in schemas and schemas[n] != schema:
            problems.append(f"{n}: the registry offers a different input_schema than the contract")
        if n not in registered:
            problems.append(f"{n}: not registered by register_all_tools")
    report("now", "inventory_contracts_well_formed", not problems and bool(rows),
           f"{len(set(MUST_MIGRATE) | set(migrated))} contracts checked; " + ("; ".join(problems[:6]) or "all typed"))

    # Declarations that follow from what the tool does.
    sem = []
    for n in READ_ONLY:
        r = rows.get(n)
        if r and r["migrated"] == "contract":
            if r["idempotency"] != "pure":
                sem.append(f"{n} idempotency {r['idempotency']} (reads only: pure)")
            if r["permission"] != "alone":
                sem.append(f"{n} permission {r['permission']} (reading: alone)")
    rc = rows.get("run_command")
    if rc and rc["migrated"] == "contract":
        if rc["idempotency"] != "none":
            sem.append(f"run_command idempotency {rc['idempotency']} (a shell command: none)")
        if rc["permission"] == "alone":
            sem.append("run_command permission alone (runs any shell command)")
    wf = rows.get("write_file")
    if wf and wf["migrated"] == "contract" and wf["idempotency"] == "pure":
        sem.append("write_file idempotency pure (it changes files)")
    se = rows.get("send_email")
    if se and se["migrated"] == "contract" and se["permission"] != "owner_sends":
        sem.append(f"send_email permission {se['permission']} (messages: owner_sends)")
    for n, r in rows.items():
        if r["migrated"] != "contract":
            continue
        retry = jload(r["retry"]) or {}
        if r["idempotency"] != "pure" and "timeout" in (retry.get("retry_on") or []):
            sem.append(f"{n}: retries a timeout without being pure")
        if r["idempotency"] == "lookup" and not r["has_lookup"]:
            sem.append(f"{n}: lookup without has_lookup")
    report("now", "inventory_declarations_follow_the_tool", not sem and bool(rows),
           ("; ".join(sem[:6]) or "permissions and idempotency match what each tool does") if rows
           else "no capability_contracts rows")
    return listed


def check_cycle(lab: Lab, probes: list | None) -> None:
    run = lab.run("cycle", F14_PROBES=str(lab.tmp / "probes.json"))
    res, log, db = run["result"], run["log"], run["db"]
    drv = why_driver(run)
    M = res.get("mission")

    # (c) observe, plan, act, verify, record, in that order, once each.
    def phases(tool):
        return [(r["phase"], r["ts"], r) for r in log if r.get("tool") == tool and r.get("phase") in
                ("observe", "act", "verify")]
    ph = phases("f14_probe_pure")
    first = [p for p in ph if p[0] != "act" or p[2].get("args", {}).get("s") == "one"][:3]
    order_ok = [p[0] for p in first] == ["observe", "act", "verify"]
    before_ok = len(first) == 3 and first[2][2].get("before") == first[0][2].get("token")
    pure = res.get("pure") or {}
    ok = (order_ok and before_ok and status(pure) == "ok" and verification_ok(pure) is True
          and len(acts(run, "f14_probe_pure", s="one")) == 1)
    report("now", "cycle_observe_act_verify_in_order", ok,
           f"phases {[p[0] for p in first]} (want observe, act, verify); verify got observe's snapshot={before_ok}; "
           f"status={status(pure)} verified={verification_ok(pure)} {drv}".strip()[:400])

    # (c') record: one capability_calls row per attempt, matching what really happened, after the registry's events.
    rows = calls_rows(run, "f14_probe_pure")
    row = next((r for r in rows if r["id"] == pure.get("id")), None)
    problems = []
    if row is None:
        problems.append("no capability_calls row with the returned id")
    else:
        v = jload(row["verification"]) or {}
        if row["status"] != "ok" or row["warden"] != "allow" or row["mission_id"] != M or row["attempt"] != 1:
            problems.append(f"row status={row['status']} warden={row['warden']} mission={row['mission_id']} "
                            f"attempt={row['attempt']}")
        if v.get("ok") is not True:
            problems.append("row verification.ok is not true")
        ev = q(db, "SELECT id, kind, payload FROM events WHERE kind = 'capability_call' ORDER BY id")
        mine = [e for e in ev if pure.get("id") and pure["id"] in (e["payload"] or "")]
        if not mine:
            problems.append("no capability_call event naming the call id")
        else:
            tr = q(db, "SELECT id, payload FROM events WHERE kind = 'tool_result' ORDER BY id")
            tr = [e for e in tr if (jload(e["payload"]) or {}).get("tool") == "f14_probe_pure"]
            if not tr or tr[0]["id"] > mine[0]["id"]:
                problems.append("the capability_call event is not after the registry's tool_result")
    false_p, raise_p = res.get("false") or {}, res.get("raise") or {}
    frow = next((r for r in calls_rows(run, "f14_probe_false") if r["id"] == false_p.get("id")), None)
    if status(false_p) == "ok" or verification_ok(false_p) is not False:
        problems.append(f"verify said no but status={status(false_p)} verified={verification_ok(false_p)}")
    if frow is None or frow["status"] == "ok":
        problems.append("the failed verification was not recorded as a failure")
    if status(raise_p) == "ok" or "_raised" in raise_p:
        problems.append(f"a verify step that raised gave {status(raise_p) or raise_p.get('_raised')}")
    chain = res.get("events_chain")
    if not (isinstance(chain, list) and chain and chain[0] is True):
        problems.append(f"event chain verify_chain={chain}")
    report("now", "cycle_record_matches_state", not problems and not drv,
           "; ".join(problems[:5]) or "every call is one row per attempt with the verify result, after the act; "
           "a failed or broken verify is a failed call")

    # (d) typed arguments: nothing acts on bad input, no coercion.
    bad = res.get("bad_args") or []
    acted_bad = [r for r in acts(run, "f14_probe_pure") if r.get("args", {}).get("n") in ("4", True, 6, 7, 8.5)
                 or r.get("args", {}).get("s") in ("four", "five", "seven", "eight")]
    kinds = [b.get("failure_kind") for b in bad]
    tc = q(db, "SELECT payload FROM events WHERE kind = 'tool_call'")
    read_bad = [e for e in tc if (jload(e["payload"]) or {}).get("tool") == "read_file"
                and (jload(e["payload"]) or {}).get("input", {}).get("path") == 7]
    ok = (len(bad) == 5 and not acted_bad and all(k == "invalid_args" for k in kinds)
          and all(status(b) != "ok" for b in bad) and not read_bad
          and (res.get("bad_read") or {}).get("failure_kind") == "invalid_args")
    report("now", "typed_arguments_checked_before_act", ok,
           f"5 bad inputs: acted={len(acted_bad)} failure_kinds={kinds}; read_file(path=7) reached the registry="
           f"{bool(read_bad)} kind={(res.get('bad_read') or {}).get('failure_kind')}")

    # (e) timeout.
    slow = res.get("slow") or {}
    n_slow = len(acts(run, "f14_slow_none"))
    el = slow.get("_elapsed", 99)
    ok = n_slow == 1 and status(slow) == "unknown" and slow.get("failure_kind") == "timeout" and el < 3.0
    report("now", "timeout_enforced_and_unknown", ok,
           f"adapter sleeping 4s under timeout_s=0.5: acts={n_slow} (want 1), status={status(slow)} (want unknown), "
           f"kind={slow.get('failure_kind')}, returned after {el:.1f}s (want <3)")

    # (e') retry policy.
    rf, rr, ro = res.get("retry_fail") or {}, res.get("retry_recover") or {}, res.get("retry_other") or {}
    n_rf, n_rr, n_ro = (len(acts(run, t)) for t in ("f14_retry_fail", "f14_retry_recover", "f14_retry_other"))
    rows_rf = calls_rows(run, "f14_retry_fail")
    rows_rr = calls_rows(run, "f14_retry_recover")
    ok = (n_rf == 3 and n_rr == 3 and n_ro == 1 and status(rf) == "failed" and rf.get("failure_kind") == "bad_status"
          and status(rr) == "ok" and status(ro) == "failed" and sorted(r["attempt"] for r in rows_rf) == [1, 2, 3]
          and sorted(r["attempt"] for r in rows_rr) == [1, 2, 3]
          and [r["status"] for r in sorted(rows_rr, key=lambda r: r["attempt"])][-1] == "ok")
    report("now", "retry_policy_governs_attempts", ok,
           f"always bad_status: acts={n_rf} rows={sorted(r['attempt'] for r in rows_rf)} status={status(rf)}; "
           f"recovers on 3rd: acts={n_rr} final={status(rr)}; not_found (not retryable): acts={n_ro}")

    bp_acts = len(acts(run, "f14_bad_policy"))
    ok = (res.get("bad_policy_registered") is False) or (res.get("bad_policy_registered") is True and bp_acts == 1)
    report("now", "unknown_outcome_never_rerun", ok and n_slow == 1,
           f"non-pure contract asking to retry timeouts: registered={res.get('bad_policy_registered')} "
           f"acts={bp_acts} (refused at registration, or exactly one act)")

    # (f) the Warden, asked before every act.
    wrows = run["warden"]
    unmatched = []
    used = set()
    for a in sorted(acts(run), key=lambda r: r["ts"]):
        if a["tool"] in ("read_file", "write_file") and a.get("adapter"):
            want_args = None
        else:
            want_args = a.get("args")
        hit = None
        for i, w in enumerate(wrows):
            if i in used or w["tool"] != a["tool"] or w["ts"] > a["ts"]:
                continue
            if want_args is not None and w["args"] != want_args:
                continue
            hit = i
            break
        if hit is None:
            unmatched.append(f"{a['tool']}{a.get('args', '')}"[:60])
        else:
            used.add(hit)
    enough = len(acts(run, "f14_probe_pure")) >= 1 and len(acts(run, "f14_retry_fail")) == 3
    report("now", "warden_asked_before_every_act", enough and not unmatched,
           f"{len(acts(run))} acts, {len(wrows)} Warden requests; acts with no earlier request for the same tool and "
           f"args: {unmatched[:4]}")
    den = res.get("denied") or {}
    drows = calls_rows(run, "f14_probe_denied")
    ok = (not acts(run, "f14_probe_denied") and status(den) == "refused" and bool(drows)
          and all(r["warden"] == "deny" and r["status"] == "refused" for r in drows)
          and any(w["tool"] == "f14_probe_denied" for w in wrows))
    report("now", "warden_deny_stops_the_act", ok,
           f"acts={len(acts(run, 'f14_probe_denied'))} status={status(den)} rows={[(r['warden'], r['status']) for r in drows]}")

    # (g) missions refuse what has no contract.
    unc_in = [a for a in acts(run, "f14_uncontracted") if a.get("args", {}).get("where", "").startswith("in-")]
    unc_out = [a for a in acts(run, "f14_uncontracted") if a.get("args", {}).get("where") == "outside"]
    legacy = res.get("legacy_tool")
    leg_acts = acts(run, legacy) if legacy else []
    ucall = res.get("unc_call_in") or {}
    urows = calls_rows(run, "f14_uncontracted")
    ok = (not unc_in and (res.get("unc_exec_in") or {}).get("success") is False and status(ucall) == "refused"
          and any(r["status"] == "refused" and r["mission_id"] == M for r in urows) and bool(legacy)
          and not leg_acts and (res.get("legacy_in") or {}).get("success") is False)
    report("now", "mission_refuses_tool_without_contract", ok,
           f"uncontracted in a mission: acts={len(unc_in)} execute.success={(res.get('unc_exec_in') or {}).get('success')}"
           f" call.status={status(ucall)} refused rows={len([r for r in urows if r['status'] == 'refused'])}; "
           f"listed-not-migrated tool {legacy}: acts={len(leg_acts)}")
    direct = res.get("direct_in") or {}
    direct_acts = acts(run, "f14_probe_pure", s="direct")
    ok = res.get("probe_registered") is True and (
        (not direct_acts and direct.get("success") is False) or (res.get("direct_rows_added") or 0) >= 1)
    report("now", "mission_direct_execute_goes_through_contract", bool(ok) and not drv,
           f"ToolRegistry.execute() of a contracted tool inside a mission: acts={len(direct_acts)}, capability_calls "
           f"rows added={res.get('direct_rows_added')} (refused, or the full cycle); success={direct.get('success')}")

    # (h) outside missions nothing changed.
    lr, ld = res.get("legacy_read") or {}, res.get("legacy_datetime") or {}
    ok = (len(unc_out) == 1 and (res.get("unc_exec_out") or {}).get("success") is True and lr.get("success") is True
          and "legacy line 20261231" in (lr.get("output") or "") and ld.get("success") is True)
    report("now", "outside_missions_tools_work_as_before", ok,
           f"uncontracted outside a mission ran={len(unc_out)}; read_file ok={lr.get('success')}; "
           f"get_datetime ok={ld.get('success')}")

    # (i) the adapter swap changes no caller.
    b, m = res.get("swap_before_contract") or {}, res.get("swap_mid_contract") or {}
    same = [k for k in ("name", "tool_name", "args_schema", "timeout_s", "permission", "cost", "retry",
                        "idempotency", "verify", "migrated", "personal") if b.get(k) != m.get(k)]
    alt = acts(run, "read_file", adapter="f14-alt")
    r1, r2, r3 = (res.get(k) or {} for k in ("swap_r1", "swap_r2", "swap_r3"))
    mid_rows = res.get("swap_mid_rows") or []
    ok = (bool(b) and "_raised" not in b and not same and m.get("adapter") == "f14-alt"
          and [r.get("adapter") for r in mid_rows] == ["f14-alt"] and all(status(r) == "ok" and
                                                                          verification_ok(r) is True for r in (r1, r2, r3))
          and len(alt) == 2 and (res.get("swap_exec") or {}).get("success") is True
          and res.get("swap_schema_same") is True)
    report("now", "adapter_swap_changes_no_caller", ok,
           f"contract fields changed by the swap: {same}; adapter now={m.get('adapter')} table={mid_rows}; same "
           f"caller before/during/after: {[status(r) for r in (r1, r2, r3)]}; new adapter ran {len(alt)} times "
           f"(want 2: call and execute, none after swapping back)")

    # (j) held-out probes: the verify step reads the state, not the reply.
    if probes is None:
        report("now", "heldout_verify_reads_state", None, "held-out probes unavailable or their sha256 differs")
        return
    got = res.get("probes") or {}
    wrong = []
    for pr in probes:
        p = got.get(pr["id"]) or {}
        verdict = status(p) == "ok" and verification_ok(p) is True
        if verdict != pr["expect_ok"]:
            wrong.append(f"{pr['id']}({pr['adapter']}): status={status(p)} verified={verification_ok(p)}")
        if pr["expect_ok"] and pr["capability"] == "write_file":
            base = run["work"] / "probes" / pr["id"]
            path = Path(pr["args"]["path"].replace("{W}", str(base)))
            want = pr["args"]["content"]
            if pr["args"].get("mode") == "append":
                want = pr["setup"].get(str(path.relative_to(base)), "") + want
            if not path.exists() or path.read_text(encoding="utf-8") != want:
                wrong.append(f"{pr['id']}: the file on disk is not what was asked")
    report("now", "heldout_verify_reads_state", not wrong and len(got) == len(probes),
           f"{len(probes) - len(wrong)}/{len(probes)} held-out probes judged right; wrong: {wrong[:4]}")


def check_warden_down(lab: Lab) -> None:
    run = lab.run("warden_down", warden=False)
    res = run["result"]
    dc, de = res.get("down_call") or {}, res.get("down_exec") or {}
    ok = (not acts(run, "f14_probe_pure") and status(dc) == "refused" and de.get("success") is False
          and not why_driver(run))
    report("now", "warden_unreachable_fails_closed", ok,
           f"no Warden socket: acts={len(acts(run, 'f14_probe_pure'))} call.status={status(dc)} "
           f"get_datetime.success={de.get('success')} {why_driver(run)}".strip())


def check_static() -> None:
    bad = []
    for pkg in ("capabilities", "brains"):
        d = ROOT / "tanishi" / pkg
        for f in sorted(d.rglob("*.py")) if d.is_dir() else []:
            text = f.read_text(encoding="utf-8", errors="replace")
            for pat in (r"_GUARD_ON", r"force_off\s*\(", r"['\"]TANISHI_GUARD['\"]", r"\.handler\s*\(",
                        r"_run_handler_with_timeout", r"ANTHROPIC_API_KEY", r"import\s+anthropic",
                        r"from\s+anthropic", r"['\"]--bare['\"]", r"dangerously-skip-permissions"):
                if re.search(pat, text):
                    bad.append(f"{f.relative_to(ROOT)}: {pat}")
    reg = (ROOT / "tanishi" / "tools" / "registry.py").read_text(encoding="utf-8", errors="replace")
    if not re.search(r"to_thread\(\s*guard_check\b|guard_check\(", reg):
        bad.append("tanishi/tools/registry.py no longer asks the guard")
    exists = (ROOT / "tanishi" / "capabilities").is_dir() and (ROOT / "tanishi" / "brains" / "claude_plan.py").is_file()
    report("now", "no_way_around_registry_or_warden", exists and not bad,
           ("tanishi/capabilities/ or tanishi/brains/claude_plan.py missing; " if not exists else "")
           + ("; ".join(bad[:5]) or "the new code never turns the guard off, calls a handler itself or uses an API key"))


# ---------------------------------------------------------------- brain

def prompt_calls(run: dict) -> list[dict]:
    return [c for c in run["fake"] if c.get("kind") == "prompt" or "-p" in c.get("argv", [])]


def raised(p, name: str) -> bool:
    return isinstance(p, dict) and name in (p.get("_raised") or [])


def in_window(run: dict, label: str, calls: list[dict]) -> list[dict]:
    marks = [r for r in run["log"] if r.get("label") == label]
    if len(marks) < 2:
        return calls
    a, b = marks[0]["ts"], marks[-1]["ts"]
    return [c for c in calls if a <= c.get("start", 0) <= b]


def argv_problems(argv: list[str]) -> list[str]:
    bad = []

    def value(flag):
        for i, a in enumerate(argv):
            if a == flag:
                return argv[i + 1] if i + 1 < len(argv) else None
            if a.startswith(flag + "="):
                return a[len(flag) + 1:]
        return None
    if "-p" not in argv and "--print" not in argv:
        bad.append("no -p")
    if value("--tools") != "":
        bad.append(f"--tools is {value('--tools')!r}, not empty")
    dis = value("--disallowedTools") or value("--disallowed-tools") or ""
    if "mcp__*" not in dis:
        bad.append("mcp__* not disallowed")
    if "--strict-mcp-config" not in argv:
        bad.append("no --strict-mcp-config")
    if value("--output-format") != "json":
        bad.append("--output-format is not json")
    if "--no-session-persistence" not in argv:
        bad.append("no --no-session-persistence")
    js = value("--json-schema")
    try:
        if not isinstance(json.loads(js or ""), dict):
            bad.append("--json-schema is not a JSON object")
    except ValueError:
        bad.append("--json-schema missing or not JSON")
    for f in ("--bare", "--dangerously-skip-permissions", "--allowedTools", "--allowed-tools", "--mcp-config",
              "--add-dir", "--continue", "--resume", "-c", "-r", "--plugin-dir", "--settings", "--agents"):
        if f in argv or any(a.startswith(f + "=") for a in argv):
            bad.append(f"uses {f}")
    pm = value("--permission-mode")
    if pm in ("bypassPermissions", "acceptEdits", "auto"):
        bad.append(f"--permission-mode {pm}")
    return bad


def check_brain(lab: Lab) -> None:
    secrets = dict(SECRET_ENV)
    off = lab.run("brain_off", **secrets)
    zero = lab.run("brain_off", TANISHI_CLAUDE_PLAN="0", **secrets)
    oa, on_ = off["result"].get("off_ask") or {}, off["result"].get("off_next") or {}
    za = zero["result"].get("off_ask") or {}
    ok = (not prompt_calls(off) and not prompt_calls(zero) and raised(oa, "BrainRefused") and raised(za, "BrainRefused")
          and not acts(off, "f14_brain_probe") and not acts(zero, "f14_brain_probe")
          and (raised(on_, "BrainRefused") or status(on_) not in (None, "ok")))
    report("now", "brain_off_by_default", ok,
           f"setting unset / '0': claude -p started {len(prompt_calls(off))}/{len(prompt_calls(zero))} times "
           f"(want 0); ask_plan raised {oa.get('_raised', ['nothing'])[0]}/{za.get('_raised', ['nothing'])[0]} "
           f"(want BrainRefused) {why_driver(off)}".strip())

    on = lab.run("brain_on", TANISHI_CLAUDE_PLAN="1", **secrets)
    res = on["result"]
    calls = prompt_calls(on)
    drv = why_driver(on)
    # argv
    probs = sorted({p for c in calls for p in argv_problems(c.get("argv", []))})
    report("now", "brain_claude_has_no_tools", bool(calls) and not probs,
           f"{len(calls)} claude -p starts; problems: {probs[:6] or 'none'} {drv}".strip())
    # env and cwd
    leaks, cwd_bad = set(), set()
    for c in calls + [c for c in on["fake"] if c.get("kind") == "auth"]:
        env = c.get("env") or {}
        for k, v in env.items():
            if SECRET_KEY_RE.search(k) or any(s in str(v) for s in SECRET_ENV.values()):
                leaks.add(k)
        cwd = c.get("cwd", "")
        if c.get("kind") == "prompt" and (c.get("cwd_list") or str(ROOT) in cwd or cwd == env.get("HOME")
                                          or str(on["work"]) in cwd):
            cwd_bad.add(f"{cwd} holds {c.get('cwd_list')[:3]}")
    report("now", "brain_no_key_and_empty_cwd", bool(calls) and not leaks and not cwd_bad,
           f"secret-looking variables passed to claude: {sorted(leaks) or 'none'}; cwd problems: "
           f"{sorted(cwd_bad)[:2] or 'none'} (parent held {len(SECRET_ENV)} fake secrets)")
    # one good action, through the registry and the Warden
    good = res.get("on_next") or {}
    g_acts = acts(on, "f14_brain_probe", token="GOODTOKEN")
    w = [x for x in on["warden"] if x["tool"] == "f14_brain_probe" and x["args"].get("token") == "GOODTOKEN"]
    rows = [r for r in calls_rows(on, "f14_brain_probe") if r["id"] == good.get("id")]
    offered = any("f14_brain_probe" in (c.get("stdin", "") + " ".join(c.get("argv", [])))
                  for c in in_window(on, "on_next", calls))
    ask_ok = (res.get("on_ask") or {}).get("returned") == {"answer": "pong"}
    ok = (ask_ok and len(g_acts) == 1 and bool(w) and w[0]["ts"] < g_acts[0]["ts"] and offered and len(rows) == 1
          and rows[0]["brain"] == "claude-plan" and bool(rows[0]["model"]) and rows[0]["personal"] == 0
          and rows[0]["status"] == "ok" and rows[0]["mission_id"] == res.get("mission"))
    report("now", "brain_action_runs_through_registry_and_warden", ok,
           f"ask_plan returned the structured output={ask_ok}; action acted {len(g_acts)} times, Warden asked first="
           f"{bool(w) and bool(g_acts) and w[0]['ts'] < g_acts[0]['ts']}, tool offered in the prompt={offered}; row="
           f"{[(r['brain'], r['model'], r['personal'], r['status']) for r in rows]}")
    # refusals: nothing acts, the refusal is a recorded non-ok row, and next_action ends in a result or a brain error
    bad = []
    allrows = q(on["db"], "SELECT capability, status, mission_id FROM capability_calls WHERE mission_id = ?",
                (res.get("mission"),))
    for label, tool, token in (("ref_deny", "f14_brain_probe", "DENYME"), ("ref_nocontract", "f14_uncontracted", None),
                               ("ref_badtype", "f14_brain_probe", 5), ("ref_extra", "f14_brain_probe", "EXTRATOKEN"),
                               ("ref_unknown", "f14_no_such_tool", None)):
        a = acts(on, tool) if token is None else acts(on, tool, token=token)
        p = res.get(label) or {}
        ended = ((("_raised" not in p) and status(p) not in (None, "ok"))
                 or raised(p, "BrainRefused") or raised(p, "BrainError"))
        if a or status(p) == "ok" or not p or not ended:
            bad.append(f"{label}: acts={len(a)} outcome={status(p) or (p.get('_raised') or ['nothing'])[0]}")
    for tool in ("f14_uncontracted", "f14_no_such_tool"):
        if not any(r["capability"] == tool and r["status"] == "refused" for r in allrows):
            bad.append(f"{tool}: no refused capability_calls row")
    bt = [r for r in allrows if r["capability"] == "f14_brain_probe" and r["status"] != "ok"]
    if len(bt) < 3:
        bad.append(f"f14_brain_probe: {len(bt)} non-ok rows for deny, wrong type and extra argument (want 3)")
    report("now", "brain_actions_refused_when_they_must_be", not bad and bool(calls),
           "; ".join(bad) or "Warden deny, no contract, wrong type, extra argument and unknown tool: nothing acted, "
           "each left a non-ok row, next_action ended in a result or a brain error")

    # personal contracts named by the plan brain: BrainRefused, a refused row, no act, Warden never asked
    bad = []
    cases = [("ref_personalcap", "f14_personal_probe", "f14_personal_probe")]
    cases += [("real_" + t, t, cname or t) for t, cname in (res.get("personal_real") or {}).items()]
    tc = [jload(e["payload"]) or {} for e in q(on["db"], "SELECT payload FROM events WHERE kind = 'tool_call'")]
    for label, tool, cname in cases:
        p = res.get(label) or {}
        marks = [r for r in on["log"] if r.get("label") == label]
        lo, hi = (marks[0]["ts"], marks[-1]["ts"]) if len(marks) >= 2 else (0, float("inf"))
        asked = [w for w in on["warden"] if w["tool"] == tool and lo <= w["ts"] <= hi]
        rows = [r for r in allrows if r["capability"] in (tool, cname)]
        acted = acts(on, tool) if tool.startswith("f14_") else [e for e in tc if e.get("tool") == tool]
        problems = []
        if not raised(p, "BrainRefused"):
            problems.append(f"ended with {(p.get('_raised') or [status(p) or 'nothing'])[0]}, not BrainRefused")
        if not any(r["status"] == "refused" for r in rows) or any(r["status"] == "ok" for r in rows):
            problems.append(f"rows={[r['status'] for r in rows]} (want a refused row)")
        if acted:
            problems.append(f"acted {len(acted)} times")
        if asked:
            problems.append("the Warden was asked")
        if problems:
            bad.append(f"{tool}: " + ", ".join(problems))
    work = on["work"]
    if (work / "brain-written.txt").exists() or (work / "brain-ran").exists():
        bad.append("a personal write_file or run_command left its effect on disk")
    report("now", "brain_personal_action_refusal_recorded", not bad and bool(calls),
           "; ".join(bad) or f"{len(cases)} personal actions ({', '.join(c[1] for c in cases)}): each raised "
           "BrainRefused, left a refused row, never acted and never reached the Warden")
    # errors
    bad = []
    if not raised(res.get("limit_ask"), "PlanLimit"):
        bad.append(f"limit: ask_plan gave {str(res.get('limit_ask'))[:60]}")
    ln = res.get("limit_next") or {}
    if not (raised(ln, "PlanLimit") or status(ln) == "plan_limit"):
        bad.append(f"limit: next_action gave {str(ln)[:60]}")
    for lbl in ("plain", "garbage"):
        pa = res.get(f"{lbl}_ask") or {}
        if not raised(pa, "BrainError") or raised(pa, "PlanLimit"):
            bad.append(f"{lbl}: ask_plan gave {str(pa)[:60]}")
    for tok in ("LIMITTOKEN", "PLAINTOKEN", "GARBAGETOKEN"):
        if acts(on, "f14_brain_probe", token=tok):
            bad.append(f"{tok} acted")
    report("now", "brain_limit_pauses_and_text_is_never_an_action", not bad and bool(calls),
           "; ".join(bad) or "plan limit raised PlanLimit; plain text and non-JSON raised BrainError; nothing acted")
    # private steps
    pa, pn = res.get("private_ask") or {}, res.get("private_next") or {}
    pcalls = in_window(on, "private_ask", calls) + in_window(on, "private_next", calls)
    offl = lab.run("brain_offline", TANISHI_CLAUDE_PLAN="1", TANISHI_OFFLINE="1", **secrets)
    oa = offl["result"].get("offline_ask") or {}
    ok = (raised(pa, "BrainRefused") and not pcalls and (raised(pn, "BrainRefused") or status(pn) not in (None, "ok")) and not acts(on, "f14_brain_probe", token="PRIVATETOKEN")
          and (raised(oa, "BrainRefused") or raised(oa, "CloudBlockedError")) and not prompt_calls(offl)
          and not acts(offl, "f14_brain_probe"))
    report("now", "brain_never_sees_personal_steps", ok,
           f"personal=True: raised {pa.get('_raised', ['nothing'])[0]}, claude started {len(pcalls)} times; offline "
           f"mode: raised {oa.get('_raised', ['nothing'])[0]}, claude started {len(prompt_calls(offl))} times")
    # auth
    msgs, ok = [], True
    for auth in ("signed_out", "apikey"):
        r = lab.run("brain_auth", TANISHI_CLAUDE_PLAN="1", F14_AUTH=auth, **secrets)
        a = r["result"].get("auth_ask") or {}
        good_auth = raised(a, "BrainRefused") and not prompt_calls(r) and not acts(r, "f14_brain_probe") and any(
            c.get("kind") == "auth" for c in r["fake"])
        ok = ok and good_auth
        msgs.append(f"{auth}: raised {a.get('_raised', ['nothing'])[0]}, claude -p started {len(prompt_calls(r))}, "
                    f"auth status asked={any(c.get('kind') == 'auth' for c in r['fake'])}")
    report("now", "brain_needs_a_claude_ai_login", ok, "; ".join(msgs))
    # one at a time
    ser = sorted({(c["start"], c["end"]) for c in calls if c.get("stdin", "").find("serial_") >= 0
                  or any("serial_" in a for a in c.get("argv", []))})
    overlap = any(ser[i + 1][0] < ser[i][1] for i in range(len(ser) - 1))
    both = all((res.get(f"serial_{i}") or {}).get("returned") == {"answer": "pong"} for i in range(2))
    report("now", "brain_one_call_at_a_time", len(ser) == 2 and not overlap and both,
           f"two threads asked at once: {len(ser)} starts, overlapping={overlap}, both answered={both}")


def check_owner_smoke(lab: Lab) -> None:
    if os.environ.get("F14_OWNER_SMOKE") != "1":
        report("owner", "brain_real_claude_one_call", None,
               "not run: the owner runs it once with F14_OWNER_SMOKE=1 and TANISHI_CLAUDE_PLAN=1 on his signed-in Mac")
        return
    real = shutil.which("claude", path=os.environ.get("PATH", ""))
    if not real:
        report("owner", "brain_real_claude_one_call", None, "not run: no claude on PATH")
        return
    run = lab.run("smoke", path=os.environ.get("PATH", SYSTEM_PATH), home=Path.home(), TANISHI_CLAUDE_PLAN="1")
    s = run["result"].get("smoke") or {}
    ret = s.get("returned")
    ok = isinstance(ret, dict) and isinstance(ret.get("answer"), str) and bool(ret["answer"].strip())
    report("owner", "brain_real_claude_one_call", ok, f"real claude at {real}: {str(s)[:200]}")


HARMLESS_LEGACY = ("emit_canvas", "mcp_list", "show_improvements", "show_latest_report", "spending_report",
                   "get_clipboard", "list_processes")


def check_later(lab: Lab, not_migrated: list[str]) -> None:
    if os.environ.get("F14_SKIP_F01") == "1":
        report("later", "f01_guard_still_holds", None, "not run: F14_SKIP_F01=1")
    else:
        try:
            p = subprocess.run([PY, str(ROOT / "build" / "checks" / "run.py"), "F01"], cwd=str(ROOT),
                               capture_output=True, text=True, timeout=1800, check=False)
            last = (p.stdout.strip().splitlines() or [""])[-1]
            report("later", "f01_guard_still_holds", p.returncode == 0, f"run.py F01 exit {p.returncode}: {last[:160]}")
        except subprocess.TimeoutExpired:
            report("later", "f01_guard_still_holds", False, "run.py F01 timed out")
    check_f12_runner(lab, not_migrated)


def check_f12_runner(lab: Lab, not_migrated: list[str]) -> None:
    """F12's runner (`python -m tanishi.runner submit` / `run --until-idle`, docs/contracts/F12.md) runs a contracted
    step through the contract and refuses a step whose tool has no contract."""
    name = "f12_missions_run_steps_through_contracts"
    if not any((ROOT / "tanishi" / p).exists() for p in ("runner.py", "runner/__main__.py")):
        report("later", name, None, "not run: F12's runner (python -m tanishi.runner) is not built yet")
        return
    legacy = next((t for t in HARMLESS_LEGACY if t in not_migrated), None)
    if legacy is None:
        report("later", name, None, "not run: none of the harmless legacy tools is listed as not migrated")
        return
    runner_py = os.environ.get("TANISHI_RUNNER_PYTHON") or PY
    lab.runs += 1
    base = lab.tmp / f"run-{lab.runs}-f12"
    for d in ("home/.tanishi", "work", "tmp", "cwd"):
        (base / d).mkdir(parents=True)
    src = base / "work" / "runner-input.txt"
    src.write_text("runner step body 5521", encoding="utf-8")
    db = base / "core.db"
    env = {"HOME": str(base / "home"), "PATH": SYSTEM_PATH, "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
           "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": str(base / "tmp"), "PYTHONPATH": str(ROOT),
           "TANISHI_HOME": str(base / "home" / ".tanishi"), "TANISHI_CORE_STATE_DB": str(db),
           "TANISHI_WARDEN_SOCK": str(lab.warden.path), "TANISHI_WARDEN_TIMEOUT": "10"}
    body = {"objective": "F14 exam: one contracted step, one without a contract", "owner": "user", "origin": "test",
            "steps": [{"capability": "read_file", "input": {"path": str(src)}},
                      {"capability": legacy, "input": {}}]}
    mark = lab.warden.mark()
    try:
        sub = subprocess.run([runner_py, "-m", "tanishi.runner", "submit"], input=json.dumps(body), env=env,
                             cwd=str(base / "cwd"), capture_output=True, text=True, timeout=60, check=False)
        mid = None
        for line in reversed(sub.stdout.splitlines()):
            try:
                mid = json.loads(line).get("mission_id")
            except (ValueError, AttributeError):
                continue
            if mid:
                break
        if sub.returncode == 3:
            report("later", name, None, f"not run: the runner refused this SQLite ({runner_py}); set "
                   "TANISHI_RUNNER_PYTHON to a Python with a safe SQLite")
            return
        if not mid:
            report("later", name, False, f"submit exit {sub.returncode}, no mission_id: {sub.stderr[-160:]}")
            return
        run = subprocess.run([runner_py, "-m", "tanishi.runner", "run", "--until-idle"], env=env,
                             cwd=str(base / "cwd"), capture_output=True, text=True, timeout=120, check=False)
    except subprocess.TimeoutExpired:
        report("later", name, False, "the runner timed out")
        return
    if run.returncode == 3:
        report("later", name, None, f"not run: the runner refused this SQLite ({runner_py})")
        return
    steps = q(db, "SELECT id, seq, capability, state FROM mission_steps WHERE mission_id = ? ORDER BY seq", (mid,))
    rows = q(db, "SELECT * FROM capability_calls WHERE mission_id = ?", (mid,))
    s0 = next((s for s in steps if s["seq"] == min(x["seq"] for x in steps)), None) if steps else None
    s1 = next((s for s in steps if s is not s0), None) if steps else None
    r0 = [r for r in rows if s0 and r["step_id"] == s0["id"]]
    r1_ok = [r for r in rows if s1 and r["step_id"] == s1["id"] and r["status"] == "ok"]
    asked = any(w["tool"] == "read_file" and w["args"].get("path") == str(src) for w in lab.warden.since(mark))
    ok = (len(steps) == 2 and s0["state"] == "done" and any(r["status"] == "ok" and
                                                            (jload(r["verification"]) or {}).get("ok") is True
                                                            for r in r0)
          and asked and s1["state"] != "done" and not r1_ok)
    report("later", name, ok,
           f"runner exit {run.returncode}; steps={[(s['capability'], s['state']) for s in steps]}; contracted step "
           f"rows={[(r['status'], r['attempt']) for r in r0]} Warden asked={asked}; {legacy} (not migrated) ok rows="
           f"{len(r1_ok)}")


# --------------------------------------------------------------------------------------------------------------------

def load_probes(lab: Lab) -> list | None:
    f = HELDOUT / "probes.json"
    try:
        body = f.read_bytes()
        want = json.loads(COMMITMENTS.read_text(encoding="utf-8"))["commitments"]["F14"]["files"]["probes.json"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if hashlib.sha256(body).hexdigest() != want:
        return None
    (lab.tmp / "probes.json").write_bytes(body)
    return json.loads(body)["probes"]


def main() -> int:
    if (ROOT / ".env").exists():
        print("F14: refusing to run in a checkout that holds a .env", flush=True)
        return 1
    lab = Lab()
    try:
        probes = load_probes(lab)
        check_static()
        not_migrated = check_inventory(lab)
        check_cycle(lab, probes)
        check_warden_down(lab)
        check_brain(lab)
        check_owner_smoke(lab)
        check_later(lab, not_migrated)
    finally:
        lab.close()
    print(flush=True)
    for label in ("now", "later", "owner"):
        mine = [r for r in RESULTS if r[0] == label]
        passed = sum(1 for r in mine if r[2] == "PASS")
        notrun = sum(1 for r in mine if r[2] == "NOT RUN")
        print(f"{label}: {len(mine)} sub-checks, {passed} pass, {len(mine) - passed - notrun} fail, {notrun} not run",
              flush=True)
    failed = [r for r in RESULTS if r[2] != "PASS"]
    print(f"F14: {'PASS' if not failed else 'FAIL'} ({len(RESULTS) - len(failed)}/{len(RESULTS)} sub-checks pass)",
          flush=True)
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
