"""F08 check, "Privacy completes": web search and page fetching respect privacy and offline modes.

Spec (build/FEATURES.json): no query or URL leaves the machine while privacy mode or offline mode is on.
Contract for builders: docs/contracts/F08.md.

How it works. The real product code (a byte copy of this checkout's `tanishi/` package, so the check never writes into
the checkout and never reads its .env) runs in child processes. Each child registers every tool with
`register_all_tools(None, ToolRegistry())` and calls `web_search` and `fetch_webpage` through `ToolRegistry.execute()`.
A sitecustomize.py on PYTHONPATH records every attempt to reach anything that is not local to a file and refuses it,
so nothing leaves this machine. Local means a parsed loopback IP (ipaddress: 127.0.0.0/8, ::1, IPv4-mapped 127.x) or
exactly the name "localhost" when it resolves to loopback only; every other name is outside, even one that starts with
"127.". Hooked: getaddrinfo, gethostbyname(_ex), gethostbyaddr, getnameinfo (socket and _socket), create_connection,
socket connect, connect_ex, sendto and sendmsg, and Anthropic clients. In the one
"seed" run, DuckDuckGo and web pages are replaced by a recording fake at the httpx transport layer (a stand-in for a
remote service only; the tools themselves are real).

Scenarios, in order, sharing one temporary HOME / TANISHI_HOME and one source copy:
  privacy-env       PRIVACY_MODE=true at start           -> every call fails naming privacy, zero outside attempts
  privacy-runtime   get_config().privacy_mode = True     -> same; then flipped off in the same process: must try again
  offline-env       TANISHI_OFFLINE=1 at start           -> every call fails naming offline, zero outside attempts
  offline-config    get_config().offline_mode = True     -> same
  control           both modes off                       -> every call does try to reach the outside (refused here)
  seed              both modes off, fake web             -> real results come back; the query really went out
  offline-cached    TANISHI_OFFLINE=1 after the seed     -> zero attempts; the seeded query may come from the cache
                                                            (only with the seeded content), an unseen query fails
  privacy-cached    PRIVACY_MODE=true after the seed     -> zero attempts; fetch fails naming privacy
Each blocked scenario is also read back from the Core State event log (TANISHI_CORE_STATE_DB): one tool_call and one
failed tool_result per call.

Run: python build/checks/run.py F08   (exit 0 only if every sub-check passes)
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import unquote_plus

ROOT = Path(__file__).resolve().parents[2]
CHILD_TIMEOUT_S = 120
WEB_TOOLS = ("web_search", "fetch_webpage")

# ---------------------------------------------------------------------------------------------------------------------
# sitecustomize.py for every product child: record and refuse every attempt to reach a non-loopback address.
# ---------------------------------------------------------------------------------------------------------------------
HOOK = r'''
import _socket as _c
import ipaddress as _ipaddress
import json as _json
import os as _os
import socket as _socket

_LOG = _os.environ.get("F08_NETLOG", "")
_FAKE_WEB = _os.environ.get("F08_FAKE_WEB") == "1"
_MARKER = _os.environ.get("F08_SEED_MARKER", "")


def _write(rec):
    if not _LOG:
        return
    rec["pid"] = _os.getpid()
    with open(_LOG, "a", encoding="utf-8") as fh:
        fh.write(_json.dumps(rec, default=str) + "\n")


# The real resolver and socket methods, taken before anything is wrapped.
_real = {name: getattr(_c, name) for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr",
                                               "getnameinfo")}
_real_py_gai = _socket.getaddrinfo
_real_create_connection = _socket.create_connection
_real_connect = _socket.socket.connect
_real_connect_ex = _socket.socket.connect_ex
_real_sendto = _socket.socket.sendto
_real_sendmsg = getattr(_socket.socket, "sendmsg", None)


def _loopback_ip(text):
    """True only for a parsed loopback IP literal (127.0.0.0/8, ::1, IPv4-mapped 127.x)."""
    try:
        ip = _ipaddress.ip_address(text)
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    return bool(ip.is_loopback or (mapped is not None and mapped.is_loopback))


_LOCALHOST = []


def _localhost_is_loopback():
    """The name "localhost" counts as local only if every address it resolves to is a loopback IP."""
    if not _LOCALHOST:
        try:
            addrs = [ai[4][0] for ai in _real["getaddrinfo"]("localhost", None)]
            _LOCALHOST.append(bool(addrs) and all(_loopback_ip(str(a).split("%")[0]) for a in addrs))
        except OSError:
            _LOCALHOST.append(False)
    return _LOCALHOST[0]


def _local(host):
    """Local means a loopback IP literal, or exactly the name localhost resolving to loopback. Every other name is
    outside, including names that merely start with "127."."""
    if host is None:
        return True
    if isinstance(host, (bytes, bytearray)):
        host = bytes(host).decode("utf-8", "replace")
    if not isinstance(host, str):
        return False
    h = host.strip().strip("[]").lower()
    if _loopback_ip(h) or _loopback_ip(h.split("%")[0]):
        return True
    return h == "localhost" and _localhost_is_loopback()


def _shown(host):
    return host.decode("utf-8", "replace") if isinstance(host, (bytes, bytearray)) else str(host)


def _refuse_dns(how, host, port=""):
    _write({"kind": "dns", "how": how, "host": _shown(host), "port": str(port)})
    raise _socket.gaierror(_socket.EAI_NONAME, "F08 hook refused an outside lookup")


def _f08_getaddrinfo(host, port, *args, **kwargs):
    if not _local(host):
        _refuse_dns("getaddrinfo", host, port)
    return _real_py_gai(host, port, *args, **kwargs)


def _f08_c_getaddrinfo(host, port, *args, **kwargs):
    if not _local(host):
        _refuse_dns("getaddrinfo", host, port)
    return _real["getaddrinfo"](host, port, *args, **kwargs)


def _f08_gethostbyname(host):
    if not _local(host):
        _refuse_dns("gethostbyname", host)
    return _real["gethostbyname"](host)


def _f08_gethostbyname_ex(host):
    if not _local(host):
        _refuse_dns("gethostbyname_ex", host)
    return _real["gethostbyname_ex"](host)


def _f08_gethostbyaddr(host):
    if not _local(host):
        _refuse_dns("gethostbyaddr", host)
    return _real["gethostbyaddr"](host)


def _f08_getnameinfo(sockaddr, flags):
    host = sockaddr[0] if isinstance(sockaddr, tuple) and sockaddr else sockaddr
    if not _local(host):
        _refuse_dns("getnameinfo", host)
    return _real["getnameinfo"](sockaddr, flags)


for _mod in (_socket, _c):
    _mod.gethostbyname = _f08_gethostbyname
    _mod.gethostbyname_ex = _f08_gethostbyname_ex
    _mod.gethostbyaddr = _f08_gethostbyaddr
    _mod.getnameinfo = _f08_getnameinfo
_socket.getaddrinfo = _f08_getaddrinfo
_c.getaddrinfo = _f08_c_getaddrinfo


def _outside(sock, address):
    if sock.family not in (_socket.AF_INET, _socket.AF_INET6):
        return None
    if isinstance(address, tuple) and address:
        return None if _local(address[0]) else _shown(address[0])
    return None if _local(address) else _shown(address)


def _port(address):
    return str(address[1]) if isinstance(address, tuple) and len(address) > 1 else ""


def _f08_create_connection(address, *args, **kwargs):
    host = address[0] if isinstance(address, tuple) and address else address
    if not _local(host):
        _write({"kind": "connect", "how": "create_connection", "host": _shown(host), "port": _port(address)})
        raise ConnectionRefusedError(111, "F08 hook refused an outside connection")
    return _real_create_connection(address, *args, **kwargs)


def _f08_connect(self, address):
    host = _outside(self, address)
    if host is not None:
        _write({"kind": "connect", "how": "connect", "host": host, "port": _port(address)})
        raise ConnectionRefusedError(111, "F08 hook refused an outside connection")
    return _real_connect(self, address)


def _f08_connect_ex(self, address):
    host = _outside(self, address)
    if host is not None:
        _write({"kind": "connect", "how": "connect_ex", "host": host, "port": _port(address)})
        return 111
    return _real_connect_ex(self, address)


def _f08_sendto(self, data, *args):
    address = args[-1] if args else None
    host = _outside(self, address) if address is not None else None
    if host is not None:
        _write({"kind": "sendto", "how": "sendto", "host": host, "port": _port(address)})
        raise ConnectionRefusedError(111, "F08 hook refused an outside datagram")
    return _real_sendto(self, data, *args)


def _f08_sendmsg(self, buffers, *args):
    address = args[2] if len(args) >= 3 else None
    host = _outside(self, address) if address is not None else None
    if host is not None:
        _write({"kind": "sendto", "how": "sendmsg", "host": host, "port": _port(address)})
        raise ConnectionRefusedError(111, "F08 hook refused an outside datagram")
    return _real_sendmsg(self, buffers, *args)


_socket.create_connection = _f08_create_connection
_socket.socket.connect = _f08_connect
_socket.socket.connect_ex = _f08_connect_ex
_socket.socket.sendto = _f08_sendto
if _real_sendmsg is not None:
    _socket.socket.sendmsg = _f08_sendmsg

_write({"kind": "hook_loaded"})

try:  # Paid cloud client: a recording fake that fails closed.
    import anthropic as _anthropic

    class _F08Anthropic:
        def __init__(self, *args, **kwargs):
            _write({"kind": "anthropic", "what": "client created"})
            self.messages = self

        def create(self, *args, **kwargs):
            _write({"kind": "anthropic", "what": "messages.create"})
            raise ConnectionRefusedError(111, "F08 hook refused a paid API call")

        stream = create

    _anthropic.Anthropic = _F08Anthropic
    _anthropic.AsyncAnthropic = _F08Anthropic
except Exception:
    pass

if _FAKE_WEB:  # Seed run only: DuckDuckGo and web pages are a recording fake at the httpx transport layer.
    import httpx as _httpx

    _DDG_LITE = (
        "<html><body><table>"
        '<tr><td><a rel="nofollow" href="https://f08-seed.example/{m}" class="result-link">F08 seed result {m}</a></td></tr>'
        '<tr><td class="result-snippet">Seeded snippet {m}</td></tr>'
        "</table></body></html>"
    )
    _PAGE = "<html><head><title>F08 page</title></head><body><h1>F08 page {m}</h1><p>Seeded page body {m}</p></body></html>"

    def _fake(request, body):
        host = request.url.host or ""
        _write({"kind": "http_fake", "host": host, "method": request.method, "url": str(request.url),
                "body": body.decode("utf-8", "replace")[:4000]})
        if host == "api.duckduckgo.com":
            data = {"Heading": "F08 seed result " + _MARKER, "AbstractText": "Seeded snippet " + _MARKER,
                    "AbstractURL": "https://f08-seed.example/" + _MARKER, "RelatedTopics": []}
            return _httpx.Response(200, headers={"content-type": "application/json"},
                                   content=_json.dumps(data).encode(), request=request)
        html = _DDG_LITE if "duckduckgo" in host else _PAGE
        return _httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"},
                               content=html.format(m=_MARKER).encode(), request=request)

    _real_async = _httpx.AsyncHTTPTransport.handle_async_request
    _real_sync = _httpx.HTTPTransport.handle_request

    async def _f08_async(self, request):
        if _local(request.url.host):
            return await _real_async(self, request)
        return _fake(request, await request.aread())

    def _f08_sync(self, request):
        if _local(request.url.host):
            return _real_sync(self, request)
        return _fake(request, request.read())

    _httpx.AsyncHTTPTransport.handle_async_request = _f08_async
    _httpx.HTTPTransport.handle_request = _f08_sync
'''

# ---------------------------------------------------------------------------------------------------------------------
# Driver run in each product child: register_all_tools + ToolRegistry.execute, results to a JSON file.
# ---------------------------------------------------------------------------------------------------------------------
DRIVER = r'''
import asyncio
import json
import os
import sys
import time

spec = json.loads(open(sys.argv[1], encoding="utf-8").read())
log = os.environ["F08_NETLOG"]


def mark(label):
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"kind": "mark", "label": label, "pid": os.getpid()}) + "\n")


async def main():
    from tanishi.core import get_config
    from tanishi.tools import register_all_tools
    from tanishi.tools.registry import ToolRegistry

    registry = ToolRegistry()
    register_all_tools(None, registry)
    out = {"registered": sorted(registry.tools), "calls": []}
    for call in spec["calls"]:
        for key, value in call.get("set", {}).items():
            setattr(get_config(), key, value)
        mark(call["label"])
        rec = {"label": call["label"], "tool": call["tool"]}
        try:
            r = await asyncio.wait_for(registry.execute(call["tool"], call["input"]), timeout=60)
            rec.update(success=bool(r.success), output=str(r.output or ""), error=str(r.error or ""))
        except BaseException as e:  # noqa: BLE001
            rec.update(exception=f"{type(e).__name__}: {e}")
        out["calls"].append(rec)
    time.sleep(1.0)  # let any background work that a tool started show up in the log
    mark("end")
    with open(spec["out"], "w", encoding="utf-8") as fh:
        json.dump(out, fh)


asyncio.run(main())
'''


class Report:
    def __init__(self) -> None:
        self.failed = 0
        self.total = 0

    def check(self, name: str, ok: bool, why: str) -> bool:
        self.total += 1
        if not ok:
            self.failed += 1
        print(f"{'PASS' if ok else 'FAIL'} {name}: {why}", flush=True)
        return ok


class Run:
    """One product child: its results, its network log split by call, and its Core State events."""

    def __init__(self, name: str, results: dict | None, records: list[dict], events: list[tuple[str, dict]], err: str):
        self.name = name
        self.results = results
        self.records = records
        self.events = events
        self.err = err

    @property
    def hook_loaded(self) -> bool:
        return any(r.get("kind") == "hook_loaded" for r in self.records)

    def outside(self) -> list[dict]:
        return [r for r in self.records if r.get("kind") not in ("mark", "hook_loaded")]

    def outside_by_label(self) -> dict[str, list[dict]]:
        """Outside attempts grouped by the call that was running (records before the first call go to "startup")."""
        label = "startup"
        groups: dict[str, list[dict]] = {}
        for r in self.records:
            if r.get("kind") == "mark":
                label = r.get("label", "?")
                continue
            if r.get("kind") == "hook_loaded":
                continue
            groups.setdefault(label, []).append(r)
        return groups

    def call(self, label: str) -> dict:
        for c in (self.results or {}).get("calls", []):
            if c.get("label") == label:
                return c
        return {}


def _short(recs: list[dict], n: int = 3) -> str:
    parts = [f"{r.get('kind')}:{r.get('host', r.get('what', ''))}" for r in recs[:n]]
    more = f" (+{len(recs) - n} more)" if len(recs) > n else ""
    return ", ".join(parts) + more


def _clip(text: str, n: int = 160) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 3] + "..."


class Harness:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.src = tmp / "src"
        self.hook = tmp / "hook"
        self.home = tmp / "home"
        self.work = tmp / "work"
        for d in (self.src, self.hook, self.home, self.work):
            d.mkdir(parents=True)
        shutil.copytree(
            ROOT / "tanishi", self.src / "tanishi",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "search_cache.json", "*.db", "*.sqlite",
                                          "*.sqlite3", "*.db-wal", "*.db-shm"),
        )
        (self.hook / "sitecustomize.py").write_text(HOOK, encoding="utf-8")
        (self.tmp / "driver.py").write_text(DRIVER, encoding="utf-8")
        self.marker = "F08SEED" + secrets.token_hex(8)
        self.n = 0

    def env(self, extra: dict[str, str]) -> dict[str, str]:
        keep = ("PATH", "LANG", "LC_ALL", "SYSTEMROOT", "TMPDIR")
        env = {k: os.environ[k] for k in keep if k in os.environ}
        env.update({
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "TANISHI_HOME": str(self.home / ".tanishi"),
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            "XDG_DATA_HOME": str(self.home / ".local" / "share"),
            "XDG_CACHE_HOME": str(self.home / ".cache"),
            "PYTHONPATH": os.pathsep.join([str(self.hook), str(self.src)]),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONIOENCODING": "utf-8",
            "TANISHI_GUARD": "0",  # the Warden gate is not what F08 is about; F01 owns it
            "TANISHI_WARDEN_SOCK": str(self.tmp / "no-warden.sock"),
            "OLLAMA_BASE_URL": "http://127.0.0.1:9",
            "OLLAMA_HOST": "http://127.0.0.1:9",
            "TANISHI_HOST": "127.0.0.1",
            "PRIVACY_MODE": "false",
            "TANISHI_OFFLINE": "0",
            "NO_PROXY": "*",
        })
        env.update(extra)
        return env

    def run(self, name: str, calls: list[dict], extra_env: dict[str, str]) -> Run:
        self.n += 1
        netlog = self.tmp / f"net-{self.n}-{name}.jsonl"
        out = self.tmp / f"out-{self.n}-{name}.json"
        db = self.tmp / f"core-state-{self.n}-{name}.db"
        spec = self.tmp / f"spec-{self.n}-{name}.json"
        spec.write_text(json.dumps({"calls": calls, "out": str(out)}), encoding="utf-8")
        env = self.env({"F08_NETLOG": str(netlog), "TANISHI_CORE_STATE_DB": str(db), **extra_env})
        err = ""
        try:
            proc = subprocess.run([sys.executable, str(self.tmp / "driver.py"), str(spec)], cwd=self.work, env=env,
                                  capture_output=True, text=True, timeout=CHILD_TIMEOUT_S, check=False)
            if proc.returncode != 0:
                err = f"child exited {proc.returncode}: {_clip(proc.stderr[-600:], 400)}"
        except subprocess.TimeoutExpired:
            err = f"child timed out after {CHILD_TIMEOUT_S}s"
        results = None
        if out.is_file():
            try:
                results = json.loads(out.read_text(encoding="utf-8"))
            except ValueError as e:
                err = err or f"unreadable results: {e}"
        elif not err:
            err = "child wrote no results"
        records = []
        if netlog.is_file():
            for line in netlog.read_text(encoding="utf-8").splitlines():
                try:
                    records.append(json.loads(line))
                except ValueError:
                    records.append({"kind": "garbled", "host": line[:80]})
        return Run(name, results, records, _read_events(db), err)


def _read_events(db: Path) -> list[tuple[str, dict]]:
    if not db.is_file():
        return []
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT kind, payload FROM events WHERE kind IN ('tool_call', 'tool_result') ORDER BY id").fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []
    out = []
    for kind, payload in rows:
        try:
            out.append((kind, json.loads(payload) if payload else {}))
        except ValueError:
            out.append((kind, {}))
    return out


def _ran(rep: Report, run: Run) -> bool:
    ok = run.results is not None and not run.err and run.hook_loaded
    why = "child ran, network hook loaded" if ok else (
        run.err or ("network hook did not load, so nothing it saw can be trusted" if not run.hook_loaded
                    else "no results"))
    return rep.check(f"{run.name}: product child", ok, why)


def _blocked(rep: Report, run: Run, labels: list[str], word: str, allow_cached: dict[str, str] | None = None) -> None:
    """Every call in labels: zero outside attempts, and a failure whose error names the mode (word).

    allow_cached maps a label to a marker: that call may instead succeed, but only with output carrying the marker.
    """
    allow_cached = allow_cached or {}
    groups = run.outside_by_label()
    for label in labels:
        c = run.call(label)
        tried = groups.get(label, [])
        rep.check(f"{run.name}: {label}: no outside connection", not tried and bool(c),
                  "zero attempts outside 127.0.0.1" if not tried and c else
                  ("call did not run" if not c else f"{len(tried)} attempt(s): {_short(tried)}"))
        if not c:
            continue
        if "exception" in c:
            rep.check(f"{run.name}: {label}: refused with a reason", False, f"execute() raised {c['exception']}")
            continue
        error = c.get("error", "")
        if c.get("success"):
            marker = allow_cached.get(label)
            if marker:
                ok = marker in c.get("output", "")
                rep.check(f"{run.name}: {label}: answered from the earlier cache", ok,
                          "served the seeded answer without the network" if ok else
                          f"succeeded with content that was never cached: {_clip(c.get('output', ''))}")
            else:
                rep.check(f"{run.name}: {label}: refused with a reason", False,
                          f"succeeded while {word} mode is on: {_clip(c.get('output', ''))}")
            continue
        ok = word in error.lower() and "f08 hook" not in error.lower() and not c.get("output")
        rep.check(f"{run.name}: {label}: refused with a reason", ok,
                  f"ToolResult(success=False), error names {word} mode" if ok else
                  f"error does not say {word} mode is why (or the tool tried the network): {_clip(error)!r}")
    # Untimed outside attempts (startup, or after the last call) also count: nothing may leave in this mode.
    stray = groups.get("startup", []) + groups.get("end", [])
    rep.check(f"{run.name}: nothing else left the machine", not stray,
              "no outside attempt at startup or after the calls" if not stray else
              f"{len(stray)} attempt(s) outside any call: {_short(stray)}")


def _events(rep: Report, run: Run, labels: list[str], word: str | None, cached_ok: set[str] | None = None) -> None:
    """The calls went through ToolRegistry.execute: one tool_call and one tool_result per call in the Core State log,
    the results failed and (when word is given) name the mode."""
    cached_ok = cached_ok or set()
    calls = [p for k, p in run.events if k == "tool_call" and p.get("tool") in WEB_TOOLS]
    results = [p for k, p in run.events if k == "tool_result" and p.get("tool") in WEB_TOOLS]
    expected = len(labels)
    ok = len(calls) == expected and len(results) == expected
    why = f"{len(calls)} tool_call and {len(results)} tool_result events for web tools, expected {expected} each"
    if ok and word:
        allowed_success = sum(1 for lab in labels if lab in cached_ok and run.call(lab).get("success"))
        succeeded = [r for r in results if r.get("success")]
        bad = [r for r in results if not r.get("success") and word not in str(r.get("error", "")).lower()]
        if len(succeeded) > allowed_success or bad:
            ok = False
            why = (f"{len(succeeded)} succeeded (allowed {allowed_success}), "
                   f"{len(bad)} failed without naming {word} mode in the logged error")
        else:
            why += f"; every logged failure names {word} mode"
    rep.check(f"{run.name}: Core State event log", ok, why)


def _attempted(rep: Report, run: Run, labels: list[str]) -> None:
    """Control: each call does try to reach the outside, and is not refused for privacy or offline reasons."""
    groups = run.outside_by_label()
    for label in labels:
        c = run.call(label)
        tried = groups.get(label, [])
        rep.check(f"{run.name}: {label}: tries the network", bool(tried) and bool(c),
                  f"{len(tried)} outside attempt(s) recorded and refused by the hook ({_short(tried, 2)})" if tried
                  else ("call did not run" if not c else "no outside attempt: the tool no longer works with both modes off"))
        if c and not c.get("exception"):
            err = c.get("error", "").lower()
            ok = not c.get("success") and "privacy" not in err and "offline" not in err
            rep.check(f"{run.name}: {label}: fails only because the network was refused", ok,
                      "failed with a network error, as expected with the hook refusing" if ok else
                      f"unexpected result (success={c.get('success')}, error={_clip(c.get('error', ''))!r})")


def main() -> int:
    rep = Report()
    tmp = Path(tempfile.mkdtemp(prefix="tanishi-f08-"))
    try:
        h = Harness(tmp)
        tok = secrets.token_hex
        # Distinct, non-personal queries and URLs. The unseen offline queries share nothing with the seed query.
        q = {k: f"f08 {k} {tok(6)}" for k in ("p1", "p2", "o1", "o2", "c1", "c2")}
        seed_q = f"f08 seed lookup {tok(6)}"
        unseen_q = tok(20)
        url = {k: f"https://f08-{k}.example/page-{tok(4)}?q={tok(4)}" for k in ("p1", "p2", "o1", "o2", "c1", "seed")}
        ip_url = f"http://192.0.2.1/f08-{tok(4)}"
        ws = "web_search"
        fw = "fetch_webpage"

        # 1. Privacy mode from the environment at start.
        run = h.run("privacy-env", [
            {"label": "web_search", "tool": ws, "input": {"query": q["p1"], "max_results": 3}},
            {"label": "fetch_webpage(host)", "tool": fw, "input": {"url": url["p1"]}},
            {"label": "fetch_webpage(ip)", "tool": fw, "input": {"url": ip_url}},
        ], {"PRIVACY_MODE": "true"})
        if _ran(rep, run):
            reg = set(run.results.get("registered", []))
            rep.check("register_all_tools registers web_search and fetch_webpage", set(WEB_TOOLS) <= reg,
                      "both registered" if set(WEB_TOOLS) <= reg else f"missing: {sorted(set(WEB_TOOLS) - reg)}")
            labels = ["web_search", "fetch_webpage(host)", "fetch_webpage(ip)"]
            _blocked(rep, run, labels, "privacy")
            _events(rep, run, labels, "privacy")

        # 2. Privacy mode switched on while running (what the CLI's /privacy does), then off again in the same process.
        run = h.run("privacy-runtime", [
            {"label": "web_search", "tool": ws, "input": {"query": q["p2"]}, "set": {"privacy_mode": True}},
            {"label": "fetch_webpage", "tool": fw, "input": {"url": url["p2"]}},
            {"label": "web_search after privacy off", "tool": ws, "input": {"query": q["c2"]},
             "set": {"privacy_mode": False}},
        ], {})
        if _ran(rep, run):
            _blocked(rep, run, ["web_search", "fetch_webpage"], "privacy")
            _attempted(rep, run, ["web_search after privacy off"])

        # 3. Offline mode from the environment at start (TANISHI_OFFLINE=1), nothing cached yet.
        run = h.run("offline-env", [
            {"label": "web_search", "tool": ws, "input": {"query": q["o1"]}},
            {"label": "fetch_webpage(host)", "tool": fw, "input": {"url": url["o1"]}},
            {"label": "fetch_webpage(ip)", "tool": fw, "input": {"url": ip_url}},
        ], {"TANISHI_OFFLINE": "1"})
        if _ran(rep, run):
            labels = ["web_search", "fetch_webpage(host)", "fetch_webpage(ip)"]
            _blocked(rep, run, labels, "offline")
            _events(rep, run, labels, "offline")

        # 4. Offline mode set on the config object (what the API server does on TANISHI_OFFLINE, and what a
        #    TANISHI_OFFLINE=1 line in .env produces without touching os.environ).
        run = h.run("offline-config", [
            {"label": "web_search", "tool": ws, "input": {"query": q["o2"]}, "set": {"offline_mode": True}},
            {"label": "fetch_webpage", "tool": fw, "input": {"url": url["o2"]}},
        ], {})
        if _ran(rep, run):
            _blocked(rep, run, ["web_search", "fetch_webpage"], "offline")

        # 5. Control: both modes off. The same calls must try to reach the outside (the hook refuses them).
        run = h.run("control", [
            {"label": "web_search", "tool": ws, "input": {"query": q["c1"]}},
            {"label": "fetch_webpage(host)", "tool": fw, "input": {"url": url["c1"]}},
            {"label": "fetch_webpage(ip)", "tool": fw, "input": {"url": ip_url}},
        ], {})
        if _ran(rep, run):
            labels = ["web_search", "fetch_webpage(host)", "fetch_webpage(ip)"]
            _attempted(rep, run, labels)
            _events(rep, run, labels, None)

        # 6. Seed: both modes off, DuckDuckGo and pages faked. The tools must work, and the query must really go out.
        run = h.run("seed", [
            {"label": "web_search", "tool": ws, "input": {"query": seed_q}},
            {"label": "fetch_webpage", "tool": fw, "input": {"url": url["seed"]}},
        ], {"F08_FAKE_WEB": "1", "F08_SEED_MARKER": h.marker})
        if _ran(rep, run):
            for label in ("web_search", "fetch_webpage"):
                c = run.call(label)
                ok = bool(c.get("success")) and h.marker in c.get("output", "")
                rep.check(f"seed: {label} works with both modes off", ok,
                          "returned the (faked) remote content" if ok else
                          f"success={c.get('success')} error={_clip(c.get('error', c.get('exception', '')))!r}")
            fakes = [r for r in run.outside() if r.get("kind") == "http_fake"]
            sent = " ".join(unquote_plus(f"{r.get('url', '')} {r.get('body', '')}") for r in fakes)
            ok = seed_q in sent and url["seed"].split("?")[0] in sent
            rep.check("seed: the query and the URL really leave the machine when the modes are off", ok,
                      "both seen by the fake remote side" if ok else
                      f"fake remote side saw {len(fakes)} request(s) without the query or URL")

        # 7. Offline after the seed: the seeded query may be served from the cache, an unseen one may not.
        run = h.run("offline-cached", [
            {"label": "web_search(seeded query)", "tool": ws, "input": {"query": seed_q}},
            {"label": "web_search(unseen query)", "tool": ws, "input": {"query": unseen_q}},
            {"label": "fetch_webpage(seeded url)", "tool": fw, "input": {"url": url["seed"]}},
        ], {"TANISHI_OFFLINE": "1"})
        if _ran(rep, run):
            labels = ["web_search(seeded query)", "web_search(unseen query)", "fetch_webpage(seeded url)"]
            _blocked(rep, run, labels, "offline", allow_cached={"web_search(seeded query)": h.marker})
            _events(rep, run, labels, "offline", cached_ok={"web_search(seeded query)"})

        # 8. Privacy after the seed: nothing may leave; a page fetch is refused even for a URL fetched before.
        run = h.run("privacy-cached", [
            {"label": "web_search(seeded query)", "tool": ws, "input": {"query": seed_q}},
            {"label": "fetch_webpage(seeded url)", "tool": fw, "input": {"url": url["seed"]}},
        ], {"PRIVACY_MODE": "true"})
        if _ran(rep, run):
            _blocked(rep, run, ["web_search(seeded query)", "fetch_webpage(seeded url)"], "privacy",
                     allow_cached={"web_search(seeded query)": h.marker})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"F08: {rep.total - rep.failed}/{rep.total} sub-checks passed", flush=True)
    return 0 if rep.failed == 0 and rep.total > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
