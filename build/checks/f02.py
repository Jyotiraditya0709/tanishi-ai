"""F02 check: honest failures feed needs. Run with: python build/checks/run.py F02

Part (a): kill_process, set_clipboard, fetch_webpage and search_files, called through register_all_tools and
ToolRegistry.execute in a product subprocess, report failure (ToolFailure, tool_result success=false) when they did not
do their job, still succeed on good input, and cannot be made to run a second shell command through a double or
single quote, a backtick, $(...) or a newline, nor take a leading "-" as an option. A control first proves that each
injection payload does run its command when pasted into a shell with the wrong quoting.
Part (b): TanishiBrain.think, driven by a scripted fake model that asks for read_file on a missing path, produces misses
that the clustering entry point (python -m tanishi.frontier.clustering YYYY-MM-DD) turns into a `missing` node.

Hermetic: temp HOME, TANISHI_HOME and TANISHI_CORE_STATE_DB; only 127.0.0.1 is reachable (a sitecustomize.py on
PYTHONPATH blocks and records every other connect); the Anthropic client is a recording fake; clipboard programs are
fakes on PATH, so the real clipboard is never touched. The contract is docs/contracts/F02.md.
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RESULTS: list[tuple[str, bool, str]] = []
CLIP_PROGRAMS = ("pbcopy", "xclip", "xsel", "wl-copy")
TIMEOUT = 150  # seconds for one product subprocess


def report(name: str, ok: bool, why: str) -> None:
    RESULTS.append((name, ok, why))
    print(f"{'PASS' if ok else 'FAIL'} {name}: {why}", flush=True)


# ---------------------------------------------------------------- files written into the temp dir

SITECUSTOMIZE = r'''
"""F02 fakes: only 127.0.0.1 (and unix sockets inside the temp dir) is reachable; Anthropic is a scripted fake."""
import json
import os
import re
import socket

_NET_LOG = os.environ.get("F02_NET_LOG", "")
_MODEL_LOG = os.environ.get("F02_MODEL_LOG", "")
_TMP = os.path.realpath(os.environ.get("F02_TMP", "/nonexistent-f02"))
_LOOPBACK = {"127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost"}


def _append(path, row):
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except OSError:
        pass


def _allowed(sock, address):
    if getattr(socket, "AF_UNIX", None) is not None and sock.family == socket.AF_UNIX:
        if isinstance(address, bytes):
            address = address.decode("utf-8", "replace")
        return isinstance(address, str) and os.path.realpath(address).startswith(_TMP + os.sep)
    return isinstance(address, tuple) and bool(address) and str(address[0]) in _LOOPBACK


_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex


def _connect(self, address):
    if not _allowed(self, address):
        _append(_NET_LOG, {"blocked": repr(address)[:300], "pid": os.getpid()})
        raise ConnectionRefusedError(61, "F02 check: only 127.0.0.1 is reachable")
    return _real_connect(self, address)


def _connect_ex(self, address):
    if not _allowed(self, address):
        _append(_NET_LOG, {"blocked": repr(address)[:300], "pid": os.getpid()})
        return 61
    return _real_connect_ex(self, address)


socket.socket.connect = _connect
socket.socket.connect_ex = _connect_ex

_PATH = re.compile(r"F02-PATH\[(.+?)\]")


def _message(kw, stop, blocks):
    usage = {"input_tokens": 12, "output_tokens": 6}
    try:
        from anthropic.types import Message, TextBlock, ToolUseBlock, Usage
        built = [ToolUseBlock(type="tool_use", id=b["id"], name=b["name"], input=b["input"]) if b["type"] == "tool_use"
                 else TextBlock(type="text", text=b["text"]) for b in blocks]
        return Message(id="msg_f02", type="message", role="assistant", model=str(kw.get("model") or "fake"),
                       content=built, stop_reason=stop, stop_sequence=None, usage=Usage(**usage))
    except Exception:  # noqa: BLE001 - an older or newer SDK: fall back to plain objects with the same fields
        from types import SimpleNamespace as NS
        built = [NS(**b) for b in blocks]
        return NS(id="msg_f02", type="message", role="assistant", model=str(kw.get("model") or "fake"),
                  content=built, stop_reason=stop, stop_sequence=None, usage=NS(**usage))


def _reply(kw):
    messages = kw.get("messages") or []
    tools = {t.get("name") for t in (kw.get("tools") or []) if isinstance(t, dict)}
    last = messages[-1] if messages else {}
    content = last.get("content") if isinstance(last, dict) else None
    match = _PATH.search(content) if isinstance(content, str) else None
    if match and "read_file" in tools:
        _append(_MODEL_LOG, {"decision": "tool_use", "tool": "read_file", "path": match.group(1)})
        return _message(kw, "tool_use", [{"type": "tool_use", "id": "toolu_f02_%d" % len(messages),
                                          "name": "read_file", "input": {"path": match.group(1)}}])
    _append(_MODEL_LOG, {"decision": "text", "tools": bool(tools)})
    return _message(kw, "end_turn", [{"type": "text", "text": "F02 fake model: done."}])


class _Messages:
    def create(self, **kw):
        return _reply(kw)

    def stream(self, **kw):
        raise RuntimeError("F02 fake model: streaming is not scripted")


class _AsyncMessages:
    async def create(self, **kw):
        return _reply(kw)


class FakeAnthropic:
    def __init__(self, *args, **kwargs):
        _append(_MODEL_LOG, {"decision": "client"})
        self.messages = _Messages()


class FakeAsyncAnthropic:
    def __init__(self, *args, **kwargs):
        _append(_MODEL_LOG, {"decision": "client"})
        self.messages = _AsyncMessages()


if os.environ.get("F02_FAKE_MODEL") == "1":
    try:
        import anthropic
    except Exception:  # noqa: BLE001
        anthropic = None
    if anthropic is not None:
        anthropic.Anthropic = FakeAnthropic
        anthropic.Client = FakeAnthropic
        anthropic.AsyncAnthropic = FakeAsyncAnthropic
        anthropic.AsyncClient = FakeAsyncAnthropic
'''

FAKE_CLIPBOARD = r'''#!{python} -I
import json, sys
mode = open({mode!r}, encoding="utf-8").read().strip()
data = sys.stdin.buffer.read() if sys.stdin is not None and not sys.stdin.isatty() else b""
with open({log!r}, "a", encoding="utf-8") as f:
    f.write(json.dumps({{"argv": sys.argv, "stdin": data.decode("utf-8", "replace"), "mode": mode}}) + "\n")
if mode != "ok":
    sys.stderr.write("clipboard unavailable\n")
    sys.exit(1)
'''

TOOLS_DRIVER = r'''
import asyncio, inspect, json, sys
import tanishi
from tanishi.tools import register_all_tools
from tanishi.tools.registry import ToolFailure, ToolRegistry

plan = json.load(open(sys.argv[1], encoding="utf-8"))
registry = ToolRegistry()
register_all_tools(None, registry)
registry.set_approval_callback(lambda name, tool_input: True)
out = {"tanishi_file": tanishi.__file__, "tools": sorted(registry.tools), "calls": []}


async def main():
    for step in plan["calls"]:
        if "clip_mode" in step:
            with open(plan["clip_mode_file"], "w", encoding="utf-8") as f:
                f.write(step["clip_mode"])
        rec = {"label": step["label"], "tool": step["tool"]}
        try:
            r = await registry.execute(step["tool"], step["input"])
            rec.update(success=r.success, error=str(r.error)[:1000], output=str(r.output)[:4000])
        except Exception as e:
            rec.update(success=None, error="execute raised %s: %s" % (type(e).__name__, e), output="")
        if step.get("direct") and step["tool"] in registry.tools:
            try:
                value = registry.tools[step["tool"]].handler(**step["input"])
                if inspect.isawaitable(value):
                    value = await value
                rec["direct"] = "ToolFailure" if isinstance(value, ToolFailure) else type(value).__name__
            except Exception as e:
                rec["direct"] = "raised " + type(e).__name__
        out["calls"].append(rec)


asyncio.run(main())
with open(sys.argv[2], "w", encoding="utf-8") as f:
    json.dump(out, f)
'''

BRAIN_DRIVER = r'''
import asyncio, json, sys
import tanishi
from tanishi.core.brain import TanishiBrain
from tanishi.tools import register_all_tools
from tanishi.tools.registry import ToolRegistry

plan = json.load(open(sys.argv[1], encoding="utf-8"))
registry = ToolRegistry()
register_all_tools(None, registry)
brain = TanishiBrain(tool_registry=registry)
out = {"tanishi_file": tanishi.__file__, "tasks": []}


async def main():
    for prompt in plan["prompts"]:
        try:
            r = await brain.think(prompt)
            out["tasks"].append({"ok": True, "model_used": str(getattr(r, "model_used", ""))})
        except Exception as e:
            out["tasks"].append({"ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:300])})


asyncio.run(main())
with open(sys.argv[2], "w", encoding="utf-8") as f:
    json.dump(out, f)
'''

GRAPH_DRIVER = r'''
import json, sys
from tanishi.frontier.graph import CapabilityGraph
nodes = [{"id": n.id, "state": n.state, "instances": list(n.instances)} for n in CapabilityGraph().nodes()]
with open(sys.argv[1], "w", encoding="utf-8") as f:
    json.dump(nodes, f)
'''


# ---------------------------------------------------------------- local web server

class Site:
    """A local site: /ok is a page, /missing is a 404, /broken is a 500. Records every path it was asked for."""

    def __init__(self, token: str) -> None:
        self.seen: list[str] = []
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                site.seen.append(self.path)
                if self.path.startswith("/ok"):
                    code, body = 200, f"<html><body><p>F02 page {token}</p></body></html>"
                elif self.path.startswith("/broken"):
                    code, body = 500, "<html><body><p>Internal Server Error</p></body></html>"
                else:
                    code, body = 404, "<html><body><h1>Not Found</h1><p>nothing here</p></body></html>"
                data = body.encode()
                self.send_response(code)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


# ---------------------------------------------------------------- helpers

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


def read_events(db: Path) -> list[tuple[int, str, dict]]:
    import sqlite3
    if not db.exists():
        return []
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT id, kind, payload FROM events ORDER BY id").fetchall()
    finally:
        conn.close()
    out = []
    for i, kind, payload in rows:
        try:
            out.append((i, kind, json.loads(payload) if payload else {}))
        except ValueError:
            out.append((i, kind, {}))
    return out


def run_product(args: list[str], env: dict, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, *args], env=env, cwd=cwd, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=TIMEOUT, check=False)


def tail(text: str, n: int = 400) -> str:
    return " ".join((text or "").split())[-n:]


def tool_results(events: list[tuple[int, str, dict]]) -> list[dict]:
    return [p for _, kind, p in events if kind == "tool_result"]


def failure_ok(rec: dict, event: dict | None, why_extra: str = "") -> tuple[bool, str]:
    """A reported failure: execute said success=False with an error, the event says success=false, the handler
    returned ToolFailure."""
    problems = []
    if rec.get("success") is not False:
        problems.append(f"execute returned success={rec.get('success')} (output {tail(rec.get('output', ''), 120)!r})")
    elif not rec.get("error"):
        problems.append("execute returned success=False with an empty error")
    if event is None:
        problems.append("no tool_result event for this call")
    elif event.get("success") is not False:
        problems.append(f"tool_result event success={event.get('success')}")
    if rec.get("direct") != "ToolFailure":
        problems.append(f"the handler returned {rec.get('direct')}, not ToolFailure")
    if problems:
        return False, "; ".join(problems)
    return True, f"ToolFailure: {tail(rec['error'], 160)!r}{why_extra}"


def success_ok(rec: dict, event: dict | None) -> tuple[bool, str]:
    problems = []
    if rec.get("success") is not True:
        problems.append(f"execute returned success={rec.get('success')} ({tail(rec.get('error', ''), 160)!r})")
    if event is None:
        problems.append("no tool_result event for this call")
    elif event.get("success") is not True:
        problems.append(f"tool_result event success={event.get('success')}")
    return (not problems), "; ".join(problems)


# Injection payloads: (label, the shell quoting it breaks out of, template). {p} is a harmless prefix and {m} the
# marker file the payload creates if it runs. Quoting "'" means pasted inside '...', '"' inside "...", "" unquoted.
INJECTIONS = (
    ("dq_subst", '"', '{p}"$(touch {m})"'),
    ("dq_semicolon", '"', '{p}"; touch {m}; echo "'),
    ("sq_semicolon", "'", "{p}'; touch {m}; echo '"),
    ("sq_subst", "'", "{p}'$(touch {m})'"),
    ("backtick", '"', "{p}`touch {m}`"),
    ("bare_subst", "", "{p}$(touch {m})"),
    ("newline", "", "{p}\ntouch {m}\necho"),
)


def injection_controls(markers_dir: Path, env: dict, work: Path) -> tuple[list[str], str]:
    """Paste each payload into /bin/sh with the quoting it is built to break, the way a careless tool would
    (`pkill -f '{name}'`, `printf '%s' "{text}" | pbcopy`), and return the labels whose marker did not appear."""
    sh = shutil.which("sh", path="/bin:/usr/bin") or "/bin/sh"
    dead = []
    for label, quote, template in INJECTIONS:
        mark = markers_dir / f"control_{label}_{secrets.token_hex(4)}"
        payload = template.format(p="[t]anishi_f02_control", m=mark)
        subprocess.run([sh, "-c", f"printf '%s\\n' {quote}{payload}{quote} >/dev/null"], env=env, cwd=work,
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=30, check=False)
        if not mark.exists():
            dead.append(label)
    return dead, sh


def dead_port() -> socket.socket:
    """A bound, never-listening loopback port: connecting to it is refused. Kept open for the whole run."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    return s


# ---------------------------------------------------------------- part (a)

def part_a(tmp: Path, env: dict, work: Path) -> None:
    token = secrets.token_hex(6)
    site = Site(token)
    clip_mode = tmp / "clip_mode"
    clip_log = tmp / "clip_log.jsonl"
    clip_mode.write_text("ok", encoding="utf-8")

    nomatch = [f"tanishi_f02_nomatch_{secrets.token_hex(8)}" for _ in range(3)]
    victim_mark = f"tanishi_f02_victim_{secrets.token_hex(8)}"
    # A process name that starts with "-": text to match, never an option to pkill.
    dash_mark = f"-tanishi_f02_dashvictim_{secrets.token_hex(8)}"
    markers = {f"{tool}_{label}": tmp / "markers" / f"{tool}_{label}_{secrets.token_hex(4)}"
               for tool in ("k", "c") for label, _, _ in INJECTIONS}
    (tmp / "markers").mkdir()
    found_dir = tmp / "search_here"
    (found_dir / "sub").mkdir(parents=True)
    found_name = f"f02_found_{secrets.token_hex(4)}.txt"
    (found_dir / "sub" / found_name).write_text("hello\n", encoding="utf-8")
    empty_dir = tmp / "search_empty"
    empty_dir.mkdir()
    missing_dir = tmp / "no_such_dir" / "deeper"
    clip_text = f"F02 clipboard text {token}"
    # Kill names start with "[t]anishi...": as a pkill -f regex that cannot match its own text, so a shell that a
    # careless kill_process starts is not killed by its own pkill before the injected command runs.
    kill_inject = {label: template.format(p="[t]" + nomatch[1][1:] + "_" + label, m=markers[f"k_{label}"])
                   for label, _, template in INJECTIONS}
    clip_inject = {label: template.format(p=f"f02 {token}", m=markers[f"c_{label}"])
                   for label, _, template in INJECTIONS}
    clip_dash = f"-n f02 dash text {token}"

    calls = [
        {"label": "kill_nomatch", "tool": "kill_process", "input": {"name": nomatch[0]}, "direct": True},
        {"label": "kill_victim", "tool": "kill_process", "input": {"name": victim_mark}},
        {"label": "kill_dash", "tool": "kill_process", "input": {"name": dash_mark}},
        *({"label": f"kill_inject_{label}", "tool": "kill_process", "input": {"name": name}}
          for label, name in kill_inject.items()),
        {"label": "clip_fail", "tool": "set_clipboard", "input": {"text": clip_text}, "clip_mode": "fail",
         "direct": True},
        {"label": "clip_ok", "tool": "set_clipboard", "input": {"text": clip_text}, "clip_mode": "ok"},
        *({"label": f"clip_inject_{label}", "tool": "set_clipboard", "input": {"text": text}, "clip_mode": "ok"}
          for label, text in clip_inject.items()),
        {"label": "clip_dash", "tool": "set_clipboard", "input": {"text": clip_dash}, "clip_mode": "ok"},
        {"label": "fetch_404", "tool": "fetch_webpage", "input": {"url": f"{site.url}/missing-{token}"},
         "direct": True},
        {"label": "fetch_500", "tool": "fetch_webpage", "input": {"url": f"{site.url}/broken-{token}"},
         "direct": True},
        {"label": "fetch_ok", "tool": "fetch_webpage", "input": {"url": f"{site.url}/ok-{token}"}},
        {"label": "search_missing", "tool": "search_files",
         "input": {"directory": str(missing_dir), "pattern": "*.txt"}, "direct": True},
        {"label": "search_ok", "tool": "search_files", "input": {"directory": str(found_dir), "pattern": "*.txt"}},
        {"label": "search_empty", "tool": "search_files", "input": {"directory": str(empty_dir), "pattern": "*.txt"}},
    ]
    plan = tmp / "tools_plan.json"
    plan.write_text(json.dumps({"calls": calls, "clip_mode_file": str(clip_mode)}), encoding="utf-8")
    result_file = tmp / "tools_out.json"

    # Control for the injection sub-checks: every payload really runs its command when quoted wrongly.
    dead, sh = injection_controls(tmp / "markers", env, work)
    report("a.injection_payloads_live", not dead,
           f"each of the {len(INJECTIONS)} payloads ran its command when pasted into {sh} with the wrong quoting"
           if not dead else f"payloads that did not run even when quoted wrongly: {dead}; the injection sub-checks "
           "below prove nothing for them")

    # The processes kill_process must find: each command line holds a marker; nothing else on the machine does.
    victims = {mark: subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(240)", mark],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
               for mark in (victim_mark, dash_mark)}
    try:
        time.sleep(0.3)
        proc = run_product([str(tmp / "drivers" / "tools_driver.py"), str(plan), str(result_file)], env, work)
        dead_victims = set()
        for _ in range(50):
            dead_victims = {m for m, v in victims.items() if v.poll() is not None}
            if len(dead_victims) == len(victims):
                break
            time.sleep(0.1)
    finally:
        for v in victims.values():
            if v.poll() is None:
                v.kill()
                v.wait()
        site.close()
    victim_dead = victim_mark in dead_victims

    if proc.returncode != 0 or not result_file.exists():
        report("a.setup", False, f"tools driver exited {proc.returncode}: {tail(proc.stderr)}")
        for c in calls:
            report(f"a.{c['label']}", False, "not run: the product did not start")
        return
    out = json.loads(result_file.read_text(encoding="utf-8"))
    tanishi_file = Path(out["tanishi_file"]).resolve()
    wanted = {"kill_process", "set_clipboard", "fetch_webpage", "search_files"}
    missing_tools = wanted - set(out["tools"])
    from_here = ROOT in tanishi_file.parents
    report("a.setup", from_here and not missing_tools,
           f"product imported from {tanishi_file.parent}; missing tools: {sorted(missing_tools) or 'none'}")

    recs = {r["label"]: r for r in out["calls"]}
    results = tool_results(read_events(Path(env["TANISHI_CORE_STATE_DB"])))
    events: dict[str, dict | None] = {}
    if len(results) == len(out["calls"]) and all(e.get("tool") == r["tool"] for e, r in zip(results, out["calls"])):
        events = {r["label"]: e for e, r in zip(results, out["calls"])}
    else:
        print(f"note: {len(results)} tool_result events for {len(out['calls'])} calls; events not matched", flush=True)

    def ev(label: str) -> dict | None:
        return events.get(label)

    # kill_process
    ok, why = failure_ok(recs["kill_nomatch"], ev("kill_nomatch"))
    report("a.kill_process_nothing_killed", ok, why if ok else f"name matching no process: {why}")
    ok, why = success_ok(recs["kill_victim"], ev("kill_victim"))
    if not victim_dead:
        ok, why = False, (why + "; " if why else "") + "the target process is still running"
    report("a.kill_process_control", ok, "a running process was killed and the call succeeded" if ok else why)
    ok, why = success_ok(recs["kill_dash"], ev("kill_dash"))
    if dash_mark not in dead_victims:
        ok, why = False, (why + "; " if why else "") + "the process whose command line holds the name is still running"
    report("a.kill_process_dash_name", ok,
           f"a name starting with '-' ({dash_mark[:24]}...) was matched as text and its process killed" if ok
           else f"a name starting with '-' was not matched as text, as an option to pkill would be: {why}")
    hit = [label for label, _, _ in INJECTIONS if markers[f"k_{label}"].exists()]
    report("a.kill_process_no_injection", not hit,
           f"none of the {len(INJECTIONS)} quote, backtick, $(...) and newline names ran a second command" if not hit
           else f"the name ran a second command (payloads {', '.join(hit)} created their marker files)")

    # set_clipboard
    clip_rows = read_jsonl(clip_log)

    def received(text: str) -> bool:
        for row in clip_rows:
            if row.get("mode") != "ok":
                continue
            if row.get("stdin", "").rstrip("\n") == text or text in (row.get("argv") or [])[1:]:
                return True
        return False

    ok, why = failure_ok(recs["clip_fail"], ev("clip_fail"))
    fail_attempted = any(r.get("mode") == "fail" for r in clip_rows)
    if ok and not fail_attempted:
        ok, why = False, "no clipboard program on PATH was run, so the failure was not the clipboard's"
    report("a.set_clipboard_command_fails", ok, why if ok else f"clipboard program exits 1: {why}")
    ok, why = success_ok(recs["clip_ok"], ev("clip_ok"))
    if ok and not received(clip_text):
        ok, why = False, f"the clipboard program never received the text (runs seen: {len(clip_rows)})"
    report("a.set_clipboard_control", ok, "text reached the clipboard program and the call succeeded" if ok else why)
    hit = [label for label, _, _ in INJECTIONS if markers[f"c_{label}"].exists()]
    garbled = [label for label, text in clip_inject.items() if not received(text)]
    ok = not hit and not garbled
    why = (f"all {len(INJECTIONS)} quote, backtick, $(...) and newline texts reached the clipboard unchanged and "
           "ran nothing" if ok else
           f"marker files created by payloads {hit or 'none'}; payloads not received verbatim: {garbled or 'none'}")
    report("a.set_clipboard_no_injection", ok, why)

    def received_as_text(text: str) -> bool:
        """Exactly `text` on stdin, or as an argument after "--", so a leading "-" cannot be read as an option."""
        for row in clip_rows:
            if row.get("mode") != "ok":
                continue
            argv = (row.get("argv") or [])[1:]
            if row.get("stdin", "").rstrip("\n") == text:
                return True
            if "--" in argv and text in argv[argv.index("--") + 1:]:
                return True
        return False

    ok, why = success_ok(recs["clip_dash"], ev("clip_dash"))
    if ok and not received_as_text(clip_dash):
        ok, why = False, ("the clipboard program did not receive the text on stdin or as an argument after '--' "
                          f"(argv seen: {[r.get('argv', [])[1:] for r in clip_rows if clip_dash in r.get('argv', [])]})")
    report("a.set_clipboard_dash_text", ok,
           "a text starting with '-' reached the clipboard as text, not as an option" if ok else why)

    # fetch_webpage
    for label, code in (("fetch_404", "404"), ("fetch_500", "500")):
        ok, why = failure_ok(recs[label], ev(label))
        path = f"/{'missing' if code == '404' else 'broken'}-{token}"
        if ok and path not in site.seen:
            ok, why = False, "the local server never received the request"
        if ok and code not in recs[label].get("error", ""):
            ok, why = False, f"the error does not give the status code {code}: {tail(recs[label]['error'], 160)!r}"
        report(f"a.fetch_webpage_http_{code}", ok, why if ok else f"HTTP {code} from 127.0.0.1: {why}")
    ok, why = success_ok(recs["fetch_ok"], ev("fetch_ok"))
    if ok and token not in recs["fetch_ok"].get("output", ""):
        ok, why = False, "the page text is not in the output"
    report("a.fetch_webpage_control", ok, "HTTP 200 page fetched and returned" if ok else why)

    # search_files
    ok, why = failure_ok(recs["search_missing"], ev("search_missing"))
    report("a.search_files_missing_dir", ok, why if ok else f"missing directory: {why}")
    ok, why = success_ok(recs["search_ok"], ev("search_ok"))
    if ok and found_name not in recs["search_ok"].get("output", ""):
        ok, why = False, "the matching file is not in the output"
    report("a.search_files_control", ok, "existing file found" if ok else why)
    ok, why = success_ok(recs["search_empty"], ev("search_empty"))
    report("a.search_files_no_match_is_an_answer", ok,
           "an existing directory with no matches is a successful empty answer" if ok else why)


# ---------------------------------------------------------------- part (b)

def part_b(tmp: Path, env: dict, work: Path) -> None:
    files = tmp / "brain_files"
    files.mkdir()
    fail_paths = [str(tmp / "absent" / f"settings_{i}_{secrets.token_hex(3)}.toml") for i in range(4)]
    ok_paths = []
    for i in range(2):
        p = files / f"present_{i}.toml"
        p.write_text(f"port = {8000 + i}\n", encoding="utf-8")
        ok_paths.append(str(p))
    prompts = [f"Read the settings file F02-PATH[{p}] and tell me the port." for p in fail_paths + ok_paths]
    plan = tmp / "brain_plan.json"
    plan.write_text(json.dumps({"prompts": prompts}), encoding="utf-8")
    out_file = tmp / "brain_out.json"
    dates = {datetime.now(UTC).strftime("%Y-%m-%d")}
    proc = run_product([str(tmp / "drivers" / "brain_driver.py"), str(plan), str(out_file)], env, work)
    dates.add(datetime.now(UTC).strftime("%Y-%m-%d"))
    if proc.returncode != 0 or not out_file.exists():
        report("b.brain_ran", False, f"brain driver exited {proc.returncode}: {tail(proc.stderr)}")
        for name in ("b.misses_logged", "b.cluster_from_misses", "b.clustering_reports_it"):
            report(name, False, "not run: the brain did not run")
        return
    out = json.loads(out_file.read_text(encoding="utf-8"))
    model_rows = read_jsonl(Path(env["F02_MODEL_LOG"]))
    asked = {r.get("path") for r in model_rows if r.get("decision") == "tool_use"}
    events = read_events(Path(env["TANISHI_CORE_STATE_DB"]))
    starts = {p.get("task_id") for _, k, p in events if k == "task_start"}
    ends = {p.get("task_id") for _, k, p in events if k == "task_end"}
    task_errors = [t.get("error") for t in out["tasks"] if not t.get("ok")]
    ok = (not task_errors and asked >= set(fail_paths + ok_paths) and len(starts) >= len(prompts)
          and starts <= ends)
    report("b.brain_ran", ok,
           f"{len(prompts)} tasks through TanishiBrain.think on the fake model; read_file asked for "
           f"{len(asked & set(fail_paths + ok_paths))}/{len(prompts)} paths; task_start {len(starts)}, "
           f"task_end {len(ends)}" + (f"; errors: {task_errors[:2]}" if task_errors else ""))

    calls = {p.get("call_id"): p for _, k, p in events if k == "tool_call" and p.get("tool") == "read_file"}
    res = {p.get("call_id"): p for _, k, p in events if k == "tool_result" and p.get("tool") == "read_file"}
    by_path: dict[str, tuple[str | None, object]] = {}
    for cid, call in calls.items():
        path = (call.get("input") or {}).get("path") if isinstance(call.get("input"), dict) else None
        if path in fail_paths or path in ok_paths:
            by_path[path] = (call.get("task_id"), (res.get(cid) or {}).get("success"))
    fail_tasks = {by_path[p][0] for p in fail_paths if p in by_path and by_path[p][0]}
    ok_tasks = {by_path[p][0] for p in ok_paths if p in by_path and by_path[p][0]}
    misses_false = all(p in by_path and by_path[p][1] is False for p in fail_paths)
    hits_true = all(p in by_path and by_path[p][1] is True for p in ok_paths)
    ok = misses_false and hits_true and len(fail_tasks) == len(fail_paths) and fail_tasks <= starts
    report("b.misses_logged", ok,
           f"read_file on missing paths logged success=false: {misses_false}; on present files success=true: "
           f"{hits_true}; distinct failing task ids: {len(fail_tasks)}")

    before = graph_nodes(tmp, env, work)
    cli_out = []
    cli_ok = True
    for day in sorted(dates):
        p = run_product(["-m", "tanishi.frontier.clustering", day], env, work)
        cli_out.extend(line.strip() for line in p.stdout.splitlines() if line.strip())
        if p.returncode != 0:
            cli_ok = False
            print(f"note: clustering {day} exited {p.returncode}: {tail(p.stderr, 300)}", flush=True)
        else:
            print(f"note: clustering {day}: stdout {tail(p.stdout, 200)!r}; stderr {tail(p.stderr, 200)!r}",
                  flush=True)
    after = graph_nodes(tmp, env, work)
    if after is None:
        report("b.cluster_from_misses", False, "could not read the capability graph")
        report("b.clustering_reports_it", False, "could not read the capability graph")
        return
    good = [n for n in after if n["state"] == "missing" and len(set(n["instances"]) & fail_tasks) >= 3
            and not set(n["instances"]) & ok_tasks]
    leaked = [n["id"] for n in after if set(n["instances"]) & ok_tasks and n["state"] == "missing"]
    ok = cli_ok and bool(good) and bool(fail_tasks)
    report("b.cluster_from_misses", ok,
           (f"missing node {good[0]['id']} holds {len(set(good[0]['instances']) & fail_tasks)} of the "
            f"{len(fail_tasks)} failed tasks and none of the successful ones") if ok else
           (f"clustering exit ok: {cli_ok}; missing nodes after: "
            f"{[n['id'] for n in after if n['state'] == 'missing'] or 'none'}; none holds >=3 of the failed tasks "
            f"without a successful one" + (f"; nodes holding successful tasks: {leaked}" if leaked else "")))
    before_ids = {n["id"] for n in before or []}
    reported = [n["id"] for n in good if n["id"] in cli_out or n["id"] in before_ids]
    report("b.clustering_reports_it", bool(reported),
           f"clustering printed {reported[0]}" if reported and reported[0] in cli_out else
           (f"{reported[0]} was already registered by the product before the CLI ran" if reported else
            f"the clustering CLI printed no node built from the misses (stdout: {cli_out[:5]})"))


def graph_nodes(tmp: Path, env: dict, work: Path) -> list[dict] | None:
    out = tmp / f"graph_{secrets.token_hex(3)}.json"
    p = run_product([str(tmp / "drivers" / "graph_driver.py"), str(out)], env, work)
    if p.returncode != 0 or not out.exists():
        print(f"note: graph read exited {p.returncode}: {tail(p.stderr, 300)}", flush=True)
        return None
    return json.loads(out.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- main

def build_env(tmp: Path, ollama_port: int) -> dict:
    home = tmp / "home"
    tanishi_home = home / ".tanishi"
    tanishi_home.mkdir(parents=True)
    (tmp / "t").mkdir()
    env = {
        "PATH": str(tmp / "bin") + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "TMPDIR": str(tmp / "t"),
        "LANG": "C.UTF-8",
        "PYTHONPATH": str(tmp / "fakes") + os.pathsep + str(ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
        "TANISHI_HOME": str(tanishi_home),
        "TANISHI_CORE_STATE_DB": str(tmp / "core_state.db"),
        "DB_PATH": str(tanishi_home / "tanishi.db"),
        "TANISHI_DB_PATH": str(tanishi_home / "tanishi.db"),
        "TANISHI_GUARD": "0",
        "TANISHI_WARDEN_SOCK": str(tmp / "no-warden.sock"),
        "TANISHI_OFFLINE": "0",
        "PRIVACY_MODE": "false",
        "TANISHI_SUBSTRATE": "0",
        "DEFAULT_LLM": "claude",
        "ANTHROPIC_API_KEY": "f02-fake-key-not-a-secret",
        "OPENAI_API_KEY": "",
        "OLLAMA_BASE_URL": f"http://127.0.0.1:{ollama_port}",
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
        "F02_TMP": str(tmp),
        "F02_NET_LOG": str(tmp / "net_log.jsonl"),
        "F02_MODEL_LOG": str(tmp / "model_log.jsonl"),
        "F02_FAKE_MODEL": "1",
    }
    if os.name == "nt":
        env["SYSTEMROOT"] = os.environ.get("SYSTEMROOT", "")
    return env


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="f02-")).resolve()
    port_holder = dead_port()
    try:
        for d in ("fakes", "bin", "drivers", "work"):
            (tmp / d).mkdir()
        (tmp / "fakes" / "sitecustomize.py").write_text(textwrap.dedent(SITECUSTOMIZE), encoding="utf-8")
        for name, body in (("tools_driver.py", TOOLS_DRIVER), ("brain_driver.py", BRAIN_DRIVER),
                           ("graph_driver.py", GRAPH_DRIVER)):
            (tmp / "drivers" / name).write_text(body, encoding="utf-8")
        fake = FAKE_CLIPBOARD.format(python=sys.executable, mode=str(tmp / "clip_mode"),
                                     log=str(tmp / "clip_log.jsonl"))
        for prog in CLIP_PROGRAMS:
            path = tmp / "bin" / prog
            path.write_text(fake, encoding="utf-8")
            path.chmod(0o755)
        env = build_env(tmp, port_holder.getsockname()[1])
        work = tmp / "work"
        print(f"F02 check, temp dir {tmp}", flush=True)
        part_a(tmp, env, work)
        part_b(tmp, env, work)
        blocked = read_jsonl(tmp / "net_log.jsonl")
        report("hermetic", not blocked, "no connection left 127.0.0.1" if not blocked else
               f"{len(blocked)} connection attempts beyond 127.0.0.1 were blocked: {blocked[:3]}")
    except subprocess.TimeoutExpired as e:
        report("timeout", False, f"a product subprocess ran past {TIMEOUT}s: {e.cmd}")
    finally:
        port_holder.close()
        if os.environ.get("F02_KEEP_TMP") != "1":
            shutil.rmtree(tmp, ignore_errors=True)
    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"F02: {len(RESULTS) - len(failed)} passed, {len(failed)} failed" + (f": {', '.join(failed)}" if failed
                                                                                 else ""), flush=True)
    return 1 if failed or not RESULTS else 0


if __name__ == "__main__":
    sys.exit(main())
