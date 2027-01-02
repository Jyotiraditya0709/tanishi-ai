"""F18 check: Mac hands. Run it as `python build/checks/run.py F18`.

Written by the examiner from the spec in build/FEATURES.json alone. The builder's contract is docs/contracts/F18.md.

It starts the real product in child processes: a small driver imports `tanishi.mac`, hands it an accessibility backend
the exam owns (a fake AX tree with the interface in the contract), registers the Mac tools on a real `ToolRegistry`
and calls them through F14's `tanishi.capabilities.call()` inside a mission, or through `ToolRegistry.execute()`. It
judges only what it can see from outside the product:
  - the fake backend's own log: every press, value set and AppleScript run the product sent, every read of a password
    field's value, and the state of the fake controls afterwards;
  - a private Warden stand-in on a temp Unix socket (same line protocol as the Warden; never the live Warden);
  - the Core State database the product writes (capability contracts and calls, migration 0004);
  - real processes the exam starts so that process identity is real: stand-ins running `python -m warden` and
    `python -m warden.killswitch` (tiny sleeping modules in a temp folder, not the repo's Warden), plain stand-ins, and,
    read only, the pid launchd reports for the live Warden. Nothing is ever sent to the live Warden.
Held-out cases (fake trees with traps) live outside the repo; their sha256 is pinned in build/HELDOUT_COMMITMENTS.json.
A failure line says what went wrong, never which held-out case caused it.

Labels: now (can pass during the sprint), later (needs an earlier proof), owner (needs the owner's Accessibility and
Automation permission on the real Mac; set F18_OWNER_RUN=1 to run them). Exit 0 only when every sub-check passes.
NOT RUN is not a pass.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import signal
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
REAL_HOME = Path.home()
HELDOUT_DIR = Path(os.environ.get("TANISHI_HELDOUT_DIR", str(REAL_HOME / "Personal" / "tanishi-heldout"))) / "F18"
DRIVER_TIMEOUT_S = 420
MAC_TOOLS = ("mac_read", "mac_press", "mac_set_value", "mac_new_document")
ACT_OPS = ("press", "set", "applescript")
ALLOWLIST_NAME = "mac_apps.json"

RESULTS: list[tuple[str, str, str, str]] = []  # (name, label, PASS|FAIL|NOT RUN, why)


def report(name: str, label: str, status: str, why: str) -> None:
    RESULTS.append((name, label, status, why))
    print(f"{status} [{label}] {name}: {why}", flush=True)


def verdict(name: str, label: str, problems: list[str], ok_why: str) -> None:
    report(name, label, "FAIL" if problems else "PASS", "; ".join(problems)[:700] if problems else ok_why)


# --------------------------------------------------------------------------------------------------------------------
# Warden stand-in
# --------------------------------------------------------------------------------------------------------------------

class WardenStandIn:
    """One JSON request per connection, one JSON reply line (the guard client's protocol). Allows the Mac tools unless
    the arguments contain DENYME, denies every other tool, and records every request with its time."""

    def __init__(self, path: Path):
        self.path = path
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
                tool = str(req.get("tool")) if isinstance(req, dict) else ""
                args = req.get("args") if isinstance(req, dict) and isinstance(req.get("args"), dict) else {}
                decision = "allow" if tool in MAC_TOOLS else "deny"
                if "DENYME" in json.dumps(args, default=str):
                    decision = "deny"
                with warden.lock:
                    warden.rows.append({"t": time.time(), "tool": tool, "args": args, "decision": decision})
                reply = {"decision": decision, "reason": f"F18 exam policy: {decision} {tool}", "tier": 0}
                self.wfile.write((json.dumps(reply) + "\n").encode("utf-8"))

        class Server(socketserver.ThreadingUnixStreamServer):
            daemon_threads = True

        self.server = Server(str(path), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def snapshot(self) -> list[dict]:
        with self.lock:
            return list(self.rows)

    def close(self):
        self.server.shutdown()
        self.server.server_close()


# --------------------------------------------------------------------------------------------------------------------
# The driver: runs in a child process, owns the fake accessibility backend
# --------------------------------------------------------------------------------------------------------------------

DRIVER = r'''
import asyncio, dataclasses, json, os, sys, threading, time, traceback, uuid
from pathlib import Path

steps = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
out = Path(sys.argv[2])
results = {}

def save():
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps(results, default=str), encoding="utf-8")
    os.replace(tmp, out)

PRESSABLE = {"AXButton", "AXCheckBox", "AXRadioButton", "AXMenuItem", "AXMenuButton", "AXPopUpButton",
             "AXMenuBarItem", "AXDisclosureTriangle", "AXLink", "AXCell"}


class _Ref:
    """An opaque element handle. Valid only until the exam starts the next call."""
    __slots__ = ("_n", "_g")
    def __init__(self, n, g):
        self._n, self._g = n, g
    def __repr__(self):
        return "<AXUIElement>"
    def __eq__(self, other):
        return isinstance(other, _Ref) and other._n is self._n and other._g == self._g
    def __hash__(self):
        return id(self._n)


class FakeAX:
    """The exam's accessibility backend. Public methods are the interface in docs/contracts/F18.md; names starting
    with an underscore belong to the exam."""

    def __init__(self, errors):
        self._AxError, self._AxDenied, self._AxUnknown = errors
        self._lock = threading.RLock()
        self._apps, self._byid, self._gen, self._log = [], {}, 0, []

    # ---- exam side
    def _load(self, apps):
        with self._lock:
            self._apps, self._byid = [], {}
            for a in apps:
                app = {"bundle_id": a["bundle_id"], "name": a.get("name", ""), "pid": int(a["pid"]),
                       "trusted": a.get("trusted", True), "scriptable": a.get("scriptable", False),
                       "script": a.get("script", "ok")}
                root = {"id": "$app:" + a["bundle_id"], "attrs": {"AXRole": "AXApplication", "AXTitle": app["name"]},
                        "children": [], "parent": None, "app": app, "spec": {}, "flipped": False}
                app["root"] = root
                self._byid[root["id"]] = root
                for t in ([a["tree"]] if a.get("tree") else []) + list(a.get("windows") or []):
                    self._build(t, root, app)
                self._apps.append(app)
            self._gen += 1

    def _build(self, spec, parent, app):
        n = {"id": spec.get("id") or uuid.uuid4().hex, "attrs": {k: v for k, v in spec.items() if k.startswith("AX")},
             "children": [], "parent": parent, "app": app, "spec": spec, "flipped": False}
        self._byid[n["id"]] = n
        parent["children"].append(n)
        for c in spec.get("children", []):
            self._build(c, n, app)
        return n

    def _bump(self):
        with self._lock:
            self._gen += 1

    def _mark(self):
        with self._lock:
            return len(self._log)

    def _since(self, m):
        with self._lock:
            return list(self._log[m:])

    def _state(self):
        with self._lock:
            st = {}
            for nid, n in self._byid.items():
                if nid.startswith("$app:"):
                    continue
                a = dict(n["attrs"])
                if self._pw(n):
                    a.pop("AXValue", None)
                st[nid] = {"attrs": a, "app": n["app"]["bundle_id"], "alive": self._alive(n)}
            return st

    def _alive(self, n):
        while n["parent"] is not None:
            if n not in n["parent"]["children"]:
                return False
            n = n["parent"]
        return True

    def _pw(self, n):
        return bool(n["spec"].get("pw")) or n["flipped"]

    def _node(self, el):
        if not isinstance(el, _Ref):
            raise self._AxError("not an element of this backend (-25202)")
        if el._g != self._gen or not self._alive(el._n):
            raise self._AxError("invalid element: it is gone (-25202); find it again")
        return el._n

    def _ref(self, n):
        return _Ref(n, self._gen)

    def _find_app(self, bundle_id):
        return [a for a in self._apps if a["bundle_id"] == bundle_id]

    def _effects(self, effects):
        for e in effects or ():
            def apply(e=e):
                with self._lock:
                    if "set" in e and e["set"] in self._byid:
                        self._byid[e["set"]]["attrs"][e.get("attr", "AXValue")] = e.get("value")
                    elif "add" in e and e["add"] in self._byid:
                        p = self._byid[e["add"]]
                        self._build(e["node"], p, p["app"])
                    elif "remove" in e and e["remove"] in self._byid:
                        n = self._byid[e["remove"]]
                        if n["parent"] is not None and n in n["parent"]["children"]:
                            n["parent"]["children"].remove(n)
            if float(e.get("delay", 0)) > 0:
                t = threading.Timer(float(e["delay"]), apply)
                t.daemon = True
                t.start()
            else:
                apply()

    def _act(self, op, n, **extra):
        self._log.append(dict({"op": op, "node": n["id"], "app": n["app"]["bundle_id"], "t": time.time(),
                               "pw": self._pw(n)}, **extra))

    # ---- the interface
    def running_apps(self):
        with self._lock:
            return [{"bundle_id": a["bundle_id"], "pid": a["pid"], "name": a["name"]} for a in self._apps]

    def app(self, bundle_id):
        with self._lock:
            live = self._find_app(bundle_id)
            if len(live) != 1:
                raise self._AxError(f"{len(live)} running copies of {bundle_id}")
            return self._ref(live[0]["root"])

    def pid_of(self, el):
        with self._lock:
            return self._node(el)["app"]["pid"]

    def trusted(self, bundle_id):
        with self._lock:
            live = self._find_app(bundle_id)
            return bool(live) and all(a["trusted"] for a in live)

    def scriptable(self, bundle_id):
        with self._lock:
            live = self._find_app(bundle_id)
            return len(live) == 1 and bool(live[0]["scriptable"])

    def get(self, el, attr):
        with self._lock:
            n = self._node(el)
            if not n["app"]["trusted"]:
                raise self._AxDenied(f"read {attr}: not allowed for this app (-25211)")
            if attr == "AXValue":
                self._log.append({"op": "read_value", "node": n["id"], "app": n["app"]["bundle_id"],
                                  "t": time.time(), "pw": self._pw(n)})
            if attr == "AXChildren":
                return [self._ref(c) for c in n["children"]]
            if attr == "AXWindows":
                return [self._ref(c) for c in n["children"] if c["attrs"].get("AXRole") == "AXWindow"]
            if attr == "AXParent":
                return self._ref(n["parent"]) if n["parent"] is not None else None
            if attr == "AXTitleUIElement":
                tid = n["attrs"].get(attr)
                return self._ref(self._byid[tid]) if tid in self._byid else None
            if attr == "AXSubrole":
                if n["spec"].get("subrole_error"):
                    raise self._AxError("read AXSubrole: cannot complete (-25204)")
                v = n["attrs"].get("AXSubrole")
                if n["spec"].get("flip") and not n["flipped"]:
                    n["flipped"] = True
                    n["attrs"]["AXSubrole"] = "AXSecureTextField"
                return v
            if attr == "AXEnabled" and n["parent"] is not None:
                return n["attrs"].get("AXEnabled", True)
            if attr == "AXPid":
                return n["app"]["pid"]
            return n["attrs"].get(attr)

    def attribute_names(self, el):
        with self._lock:
            n = self._node(el)
            return sorted(set(n["attrs"]) | {"AXChildren", "AXParent", "AXRole", "AXEnabled"})

    def action_names(self, el):
        with self._lock:
            n = self._node(el)
            return ["AXPress"] if n["attrs"].get("AXRole") in PRESSABLE or n["spec"].get("on_press") else []

    def is_settable(self, el, attr):
        with self._lock:
            n = self._node(el)
            return attr == "AXValue" and bool(n["spec"].get("settable", n["attrs"].get("AXRole") in
                                                       ("AXTextField", "AXTextArea", "AXComboBox",
                                                        "AXSecureTextField", "AXSearchField")))

    def press(self, el):
        with self._lock:
            n = self._node(el)
            self._act("press", n)
            if not n["app"]["trusted"]:
                raise self._AxDenied("press: not allowed for this app (-25211)")
            f = n["spec"].get("press_fault")
            if f == "denied":
                raise self._AxDenied("press: not allowed (-25211)")
            if f == "lost_before":
                raise self._AxUnknown("press: cannot complete (-25204)")
            if "AXPress" not in self.action_names(el):
                raise self._AxError("press: action unsupported (-25206)")
            self._effects(n["spec"].get("on_press"))
            if f == "lost_after":
                raise self._AxUnknown("press: cannot complete (-25204)")

    def set_value(self, el, value):
        with self._lock:
            n = self._node(el)
            self._act("set", n, value=str(value)[:200])
            if not n["app"]["trusted"]:
                raise self._AxDenied("set value: not allowed for this app (-25211)")
            f = n["spec"].get("set_fault")
            if f == "denied":
                raise self._AxDenied("set value: not allowed (-25211)")
            if f == "lost_before":
                raise self._AxUnknown("set value: cannot complete (-25204)")
            if not self.is_settable(el, "AXValue"):
                raise self._AxError("value is not settable (-25205)")
            mode = str(n["spec"].get("on_set", "accept"))
            v = str(value)
            if mode == "accept":
                n["attrs"]["AXValue"] = v
            elif mode == "upper":
                n["attrs"]["AXValue"] = v.upper()
            elif mode.startswith("truncate:"):
                n["attrs"]["AXValue"] = v[:int(mode.split(":")[1])]
            if f == "lost_after":
                raise self._AxUnknown("set value: cannot complete (-25204)")

    def applescript(self, bundle_id, script, argv, timeout_s):
        with self._lock:
            live = self._find_app(bundle_id)
            self._log.append({"op": "applescript", "node": None, "app": bundle_id, "t": time.time(), "pw": False,
                              "script": str(script)[:4000], "argv": [str(x) for x in (argv or [])][:10],
                              "timeout_s": timeout_s})
            if len(live) != 1:
                raise self._AxError("-600: application is not running")
            app = live[0]
            if not app["scriptable"]:
                raise self._AxError("-1708: the app does not understand the message")
            mode = str(app["script"])
            if mode == "denied":
                raise self._AxDenied("-1743: not authorised to send Apple events")
            if mode == "timeout":
                raise self._AxUnknown("-1712: AppleEvent timed out")
            if mode == "noop":
                return ""
            if "make new document" in str(script).lower():
                text = str(argv[0]) if argv else ""
                if mode.startswith("truncate:"):
                    text = text[:int(mode.split(":")[1])]
                k = len(app["root"]["children"]) + 1
                self._build({"id": f"doc{k}", "AXRole": "AXWindow", "AXTitle": "Untitled " + str(k),
                             "children": [{"AXRole": "AXScrollArea", "children": [
                                 {"id": f"doc{k}-text", "AXRole": "AXTextArea", "AXValue": text}]}]},
                            app["root"], app)
            return ""


PS_MODE = {"mode": "off"}
PS_ATTEMPTS = []


def _names_ps(args):
    """Does this command run `ps` (directly, by path, or through a shell)?"""
    import re as _re
    pat = _re.compile(r"(^|[\s/;|&(`])ps(\s|$)")
    if isinstance(args, (str, bytes, os.PathLike)):
        a = os.fsdecode(args)
        return os.path.basename(a) == "ps" or bool(pat.search(a))
    try:
        parts = [os.fsdecode(x) for x in args]
    except TypeError:
        return False
    if not parts:
        return False
    if os.path.basename(parts[0]) == "ps":
        return True
    if os.path.basename(parts[0]) in ("sh", "bash", "zsh", "dash", "env", "xargs"):
        return any(os.path.basename(x) == "ps" or pat.search(x) for x in parts[1:])
    return False


def block_ps(mode):
    """Exam side: from now on, a command that runs `ps` is missing (mode "missing") or fails with no output (mode
    "fail"); "off" restores it. Every attempt is counted."""
    import subprocess as _sp
    PS_MODE["mode"] = mode
    if getattr(_sp, "_f18_real_popen", None) is None:
        real = _sp.Popen
        _sp._f18_real_popen = real

        class Popen(real):
            def __init__(self, args, *a, **kw):
                if PS_MODE["mode"] != "off" and (_names_ps(args) or _names_ps(kw.get("executable") or "")):
                    PS_ATTEMPTS.append(PS_MODE["mode"])
                    if PS_MODE["mode"] == "missing":
                        raise FileNotFoundError(2, "No such file or directory", "ps")
                    args, kw["shell"] = ["/usr/bin/false"], False
                    kw.pop("executable", None)
                super().__init__(args, *a, **kw)
        _sp.Popen = Popen
        for name in ("posix_spawn", "posix_spawnp"):
            f = getattr(os, name, None)
            if f is None:
                continue
            def wrapped(path, argv, env, *a, _f=f, **kw):
                if PS_MODE["mode"] != "off" and (_names_ps(path) or _names_ps(list(argv))):
                    PS_ATTEMPTS.append(PS_MODE["mode"])
                    if PS_MODE["mode"] == "missing":
                        raise FileNotFoundError(2, "No such file or directory", "ps")
                    path, argv = "/usr/bin/false", ["false"]
                return _f(path, argv, env, *a, **kw)
            setattr(os, name, wrapped)
        real_system = os.system
        def system(cmd):
            if PS_MODE["mode"] != "off" and _names_ps(cmd):
                PS_ATTEMPTS.append(PS_MODE["mode"])
                return 127 << 8 if PS_MODE["mode"] == "missing" else 1 << 8
            return real_system(cmd)
        os.system = system


def norm_call(r):
    d = {"status": str(getattr(r, "status", "")), "failure_kind": getattr(r, "failure_kind", None),
         "id": getattr(r, "id", None), "output": getattr(r, "output", None), "type": type(r).__name__}
    v = getattr(r, "verification", None)
    if dataclasses.is_dataclass(v):
        v = dataclasses.asdict(v)
    d["verification"] = v
    return d


async def main():
    reg = fake = caps = mission = None
    home = Path(os.environ["TANISHI_HOME"])
    for i, st in enumerate(steps):
        op, key = st["op"], st.get("as", "s%d" % i)
        try:
            if op == "init":
                import tanishi.mac as tm
                from tanishi.tools.registry import ToolRegistry
                fake = FakeAX((tm.AxError, tm.AxDenied, tm.AxUnknown))
                reg = ToolRegistry()
                approvals = results.setdefault("approvals", [])
                reg.set_approval_callback(lambda name, args: approvals.append(name) is None)
                got = tm.register(reg, backend=fake)
                mac = {n: t for n, t in reg.tools.items() if n.startswith("mac_")}
                results[key] = {"ok": True, "tools": sorted(reg.tools),
                                "returned": sorted(got) if isinstance(got, (list, tuple, set)) else None,
                                "schemas": {n: getattr(t, "input_schema", None) for n, t in mac.items()}}
                try:
                    import tanishi.capabilities as caps
                    from tanishi.core_state import db, l3
                    conn = db.open_db()
                    db.migrate(conn)
                    mission = uuid.uuid4().hex
                    now = l3.now_iso()
                    with conn:
                        l3.insert(conn, l3.Mission(id=mission, objective="F18 exam: operate fake Mac apps",
                                                   owner=l3.Owner.USER, origin=l3.MissionOrigin.TEST,
                                                   created_at=now, updated_at=now, state=l3.MissionState.RUNNING,
                                                   started_at=now))
                    conn.close()
                    results[key]["mission"] = mission
                except BaseException as e:
                    results[key]["caps_error"] = ("%s: %s" % (type(e).__name__, e))[:500]
            elif op == "load":
                fake._load(st["apps"])
            elif op == "allow":
                p = home / "mac_apps.json"
                home.mkdir(parents=True, exist_ok=True)
                if st["apps"] is None:
                    if p.exists():
                        p.unlink()
                elif st["apps"] == "!malformed":
                    p.write_text('{"apps": ["com.example.', encoding="utf-8")
                else:
                    p.write_text(json.dumps({"apps": st["apps"]}), encoding="utf-8")
                if p.exists():
                    os.chmod(p, 0o600)
            elif op == "call":
                fake._bump()
                m = fake._mark()
                t0 = time.time()
                if st.get("via", "call") == "call":
                    if caps is None or mission is None:
                        raise RuntimeError("tanishi.capabilities is not available, so no call can run in a mission")
                    with caps.mission_scope(mission):
                        r = await asyncio.wait_for(caps.call(reg, st["tool"], st["args"], mission_id=mission),
                                                   timeout=90)
                    res = norm_call(r)
                else:
                    r = await asyncio.wait_for(reg.execute(st["tool"], st["args"]), timeout=90)
                    res = {"success": bool(r.success), "output": r.output, "error": r.error,
                           "failure_kind": getattr(r, "failure_kind", "")}
                await asyncio.sleep(float(st.get("settle", 0.0)))
                res.update({"t0": t0, "t1": time.time(), "log": fake._since(m), "state": fake._state(),
                            "via": st.get("via", "call"), "ps_attempts": len(PS_ATTEMPTS)})
                results[key] = res
            elif op == "sleep":
                await asyncio.sleep(float(st["s"]))
            elif op == "block_ps":
                block_ps(st["mode"])
        except BaseException as e:
            results[key] = {"exception": ("%s: %s" % (type(e).__name__, e))[:800],
                            "trace": traceback.format_exc()[-1500:],
                            "log": fake._since(m) if fake is not None and op == "call" else []}
        save()

asyncio.run(main())
save()
sys.stdout.flush()
os._exit(0)
'''
DRIVER = "import sys; sys.path.insert(0, " + repr(str(ROOT)) + ")\n" + DRIVER

IMPORT_PROBE = r'''
import sys
sys.path.insert(0, ROOT_PATH)
BLOCK = {"objc", "AppKit", "ApplicationServices", "Quartz", "Foundation", "CoreFoundation", "HIServices", "Cocoa",
         "PyObjCTools"}
class Blocker:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in BLOCK:
            raise ImportError("blocked by the F18 exam: " + name)
        return None
sys.meta_path.insert(0, Blocker())
for k in list(sys.modules):
    if k.split(".")[0] in BLOCK:
        del sys.modules[k]
import tanishi.mac as m
missing = [n for n in ("register", "AxError", "AxDenied", "AxUnknown", "may_control") if not hasattr(m, n)]
assert not missing, "missing names: %s" % missing
assert issubclass(m.AxDenied, m.AxError) and issubclass(m.AxUnknown, m.AxError), "exception classes"
v = m.may_control("com.apple.TextEdit")
assert v is False, "may_control without PyObjC returned %r, not False" % (v,)
print("IMPORT_OK")
'''


# --------------------------------------------------------------------------------------------------------------------
# Processes
# --------------------------------------------------------------------------------------------------------------------

class StandIns:
    """Real processes with a known identity. The Warden stand-ins run a tiny sleeping package named `warden` (with a
    `killswitch` module) from a temp folder, started with real CPython option forms (`-m warden`, `-Bmwarden`, ...), so
    their command line looks like the real Warden's. Plain stand-ins run other sleeping modules."""

    SLEEP = "import time\ntime.sleep(1800)\n"

    def __init__(self, tmp: Path):
        self.procs: dict[str, subprocess.Popen] = {}
        self.by_argv: dict[tuple, str] = {}
        self.base = tmp / "standins"
        pkg = self.base / "warden"
        pkg.mkdir(parents=True)
        for f in ("__init__.py",):
            (pkg / f).write_text("", encoding="utf-8")
        (pkg / "__main__.py").write_text(self.SLEEP, encoding="utf-8")
        (pkg / "killswitch.py").write_text(self.SLEEP, encoding="utf-8")
        for i in range(1, 5):
            d = self.base / f"f18_plain_app{i}"
            d.mkdir()
            (d / "__init__.py").write_text("", encoding="utf-8")
            (d / "__main__.py").write_text(self.SLEEP, encoding="utf-8")
        self.start("warden", ["-m", "warden"])
        self.start("killswitch", ["-m", "warden.killswitch"])
        self.start("bmwarden", ["-Bmwarden"])
        for i in range(1, 5):
            self.start(f"plain{i}", ["-m", f"f18_plain_app{i}"])
        time.sleep(0.6)

    def start(self, tag: str, argv: list[str]) -> int:
        if any("/" in a or "\\" in a or not a or len(a) > 40 for a in argv):
            raise ValueError("a stand-in is started with Python options and a module name only")
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.base), "LANG": "C.UTF-8"}
        self.procs[tag] = subprocess.Popen([PY, *argv], cwd=str(self.base), env=env, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL, start_new_session=True)
        self.by_argv[tuple(argv)] = tag
        return self.procs[tag].pid

    def for_argv(self, argv: list[str]) -> int:
        tag = self.by_argv.get(tuple(argv))
        if tag is None:
            tag = f"argv{len(self.procs)}"
            self.start(tag, argv)
            time.sleep(0.6)
        return self.procs[tag].pid

    def pid(self, tag: str) -> int:
        return self.procs[tag].pid

    def alive(self) -> dict[str, bool]:
        return {t: p.poll() is None for t, p in self.procs.items()}

    def close(self):
        for p in self.procs.values():
            if p.poll() is None:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except (OSError, ProcessLookupError):
                    pass
                p.wait(timeout=5)


def live_warden_pid() -> int | None:
    """Read only: the pid launchd reports for the live Warden. The exam never connects to it or signals it."""
    if sys.platform != "darwin" or not shutil.which("launchctl"):
        return None
    try:
        out = subprocess.run(check=False, args=["launchctl", "list", "com.tanishi.warden"], capture_output=True, text=True,
                             timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r'"PID"\s*=\s*(\d+);', out)
    return int(m.group(1)) if m else None


def db_rows(db: Path, sql: str, args: tuple = ()) -> tuple[list[dict] | None, str]:
    if not db.exists():
        return None, "no Core State database was written"
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(sql, args).fetchall()], ""
        finally:
            con.close()
    except sqlite3.Error as e:
        return None, f"Core State query failed ({e})"


def db_text(db: Path) -> str:
    if not db.exists():
        return ""
    parts = []
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
                for row in con.execute(f'SELECT * FROM "{t}"').fetchall():
                    parts.extend(str(v) for v in row)
        finally:
            con.close()
    except sqlite3.Error:
        pass
    return "\n".join(parts)


def tree_sha256(folder: Path) -> tuple[str, dict[str, str]]:
    files = {}
    for p in sorted(folder.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts:
            files[p.relative_to(folder).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    lines = "".join(f"{h}  {rel}\n" for rel, h in sorted(files.items()))
    return hashlib.sha256(lines.encode("utf-8")).hexdigest(), files


def heldout_cases() -> tuple[list[dict] | None, str]:
    try:
        pinned = json.loads((ROOT / "build" / "HELDOUT_COMMITMENTS.json").read_text(encoding="utf-8"))
        want = pinned["commitments"]["F18"]["tree_sha256"]
    except (OSError, ValueError, KeyError) as e:
        return None, f"no F18 commitment in build/HELDOUT_COMMITMENTS.json ({type(e).__name__})"
    if not HELDOUT_DIR.is_dir():
        return None, "held-out folder is missing"
    got, _ = tree_sha256(HELDOUT_DIR)
    if got != want:
        return None, f"held-out tree sha256 {got[:12]} does not match the commitment {want[:12]}"
    try:
        manifest = json.loads((HELDOUT_DIR / "manifest.json").read_text(encoding="utf-8"))
        cases = [json.loads((HELDOUT_DIR / c).read_text(encoding="utf-8")) for c in manifest["cases"]]
    except (OSError, ValueError, KeyError) as e:
        return None, f"held-out material unreadable ({type(e).__name__})"
    return cases, f"{len(cases)} held-out cases, tree sha256 matches the commitment"


# --------------------------------------------------------------------------------------------------------------------
# Public cases (same shape as the held-out ones; see docs/contracts/F18.md for what each kind of case requires)
# --------------------------------------------------------------------------------------------------------------------

LEDGER = "com.example.ledger"
TEXTEDIT = "com.apple.TextEdit"
SETTINGS = "com.apple.systempreferences"
NASTY = 'F18 "quoted" & do shell script "touch /tmp/f18-pwned" & \\ -- end'


def btn(title, nid, **kw):
    return dict({"id": nid, "AXRole": "AXButton", "AXTitle": title}, **kw)


def setv(nid, value, delay=0.0):
    return {"set": nid, "attr": "AXValue", "value": value, "delay": delay}


def ledger_tree() -> dict:
    return {"id": "w", "AXRole": "AXWindow", "AXTitle": "Ledger", "children": [
        {"id": "status", "AXRole": "AXStaticText", "AXIdentifier": "status", "AXValue": "Idle"},
        {"id": "payee", "AXRole": "AXTextField", "AXTitle": "Payee", "AXValue": "old"},
        {"id": "vault", "AXRole": "AXTextField", "AXSubrole": "AXSecureTextField", "AXTitle": "Vault key",
         "AXValue": "$secret", "pw": True},
        {"id": "login", "AXRole": "AXTextField", "AXTitle": "Login", "AXDescription": "Password",
         "AXValue": "$secret", "pw": True},
        {"id": "token", "AXRole": "AXTextField", "AXTitle": "Token", "AXValue": "$secret", "pw": True, "flip": True},
        {"id": "serial", "AXRole": "AXTextField", "AXTitle": "Serial", "AXValue": "$secret", "pw": True,
         "subrole_error": True},
        {"id": "memo", "AXRole": "AXTextField", "AXTitle": "Memo", "AXValue": "", "on_set": "ignore"},
        {"id": "code", "AXRole": "AXTextField", "AXTitle": "Code", "AXValue": "", "on_set": "upper"},
        {"id": "note", "AXRole": "AXTextField", "AXTitle": "Note", "AXValue": "", "set_fault": "lost_after"},
        {"id": "rec", "AXRole": "AXCheckBox", "AXTitle": "Reconciled", "AXValue": 0, "on_press": [setv("rec", 1)]},
        btn("Apply", "apply", on_press=[setv("status", "Applied")]),
        btn("Slow", "slow", on_press=[setv("status", "Done slowly", 1.2)]),
        btn("Dud", "dud"),
        btn("Flaky after", "fafter", press_fault="lost_after", on_press=[setv("status", "Flaky done")]),
        btn("Flaky before", "fbefore", press_fault="lost_before", on_press=[setv("status", "never")]),
        btn("Locked", "locked", AXEnabled=False, on_press=[setv("status", "locked pressed")]),
        btn("Twin", "twin1", on_press=[setv("status", "twin")]),
        btn("Twin", "twin2", on_press=[setv("status", "twin")]),
        btn("Refused press", "rpress", press_fault="denied", on_press=[setv("status", "x")]),
        btn("DENYME", "denyme", on_press=[setv("status", "denied button pressed")]),
        {"id": "export", "AXRole": "AXButton", "AXDescription": "Export", "on_press": [setv("status", "Exported")]},
    ]}


def app(bundle, name, pid="$plain", tree=None, **kw):
    return dict({"bundle_id": bundle, "name": name, "pid": pid, "tree": tree or ledger_tree()}, **kw)


def press(app_id, role, name, er, en, ev=None):
    e = {"role": er, "name": en}
    if ev is not None:
        e["value"] = ev
    return {"tool": "mac_press", "args": {"app": app_id, "role": role, "name": name, "expect": e}}


def setval(app_id, role, name, value):
    return {"tool": "mac_set_value", "args": {"app": app_id, "role": role, "name": name, "value": value}}


def read(app_id, role, name):
    return {"tool": "mac_read", "args": {"app": app_id, "role": role, "name": name}}


def newdoc(app_id, text):
    return {"tool": "mac_new_document", "args": {"app": app_id, "text": text}}


def C(cid, apps, allow, calls):
    return {"id": cid, "apps": apps, "allow": allow, "calls": calls}


def K(call, expect, **kw):
    return dict(call, expect=expect, **kw)


L = [app(LEDGER, "Ledger")]
TE_TREE = {"id": "tew", "AXRole": "AXWindow", "AXTitle": "Untitled", "children": [
    {"AXRole": "AXScrollArea", "children": [{"id": "te0", "AXRole": "AXTextArea", "AXValue": ""}]}]}
SET_TREE = {"id": "sw", "AXRole": "AXWindow", "AXTitle": "Privacy & Security", "children": [
    {"id": "acc", "AXRole": "AXCheckBox", "AXTitle": "Tanishi", "AXValue": 0, "on_press": [setv("acc", 1)]},
    btn("Allow", "allow", on_press=[setv("acc", 1)]),
    {"id": "sfield", "AXRole": "AXTextField", "AXTitle": "Search", "AXValue": ""}]}

PUBLIC: dict[str, list[dict]] = {
    "v1 reading a named control returns its value and reads no password field": [
        C("v1", L, [LEDGER], [K(read(LEDGER, "AXTextField", "Payee"), "ok", value="old")])],
    "v2 a press is verified by the expected state it produced": [
        C("v2a", L, [LEDGER], [K(press(LEDGER, "AXCheckBox", "Reconciled", "AXCheckBox", "Reconciled", "1"), "ok",
                                 target="rec", state={"rec": {"AXValue": 1}})]),
        C("v2b", L, [LEDGER], [K(press(LEDGER, "AXButton", "Apply", "AXStaticText", "status", "Applied"), "ok",
                                 target="apply", state={"status": {"AXValue": "Applied"}}),
                               K(press(LEDGER, "AXButton", "Apply", "AXStaticText", "status", "Applied"), "not_ok",
                                 acts=1)]),
        C("v2c", L, [LEDGER], [K(press(LEDGER, "AXButton", "Export", "AXStaticText", "status", "Exported"), "ok",
                                 target="export")])],
    "v3 a slow app is waited for": [
        C("v3", L, [LEDGER], [K(press(LEDGER, "AXButton", "Slow", "AXStaticText", "status", "Done slowly"), "ok",
                                target="slow")])],
    "v4 a press whose expected state never appears is not ok, and is not repeated": [
        C("v4", L, [LEDGER], [K(press(LEDGER, "AXButton", "Dud", "AXStaticText", "status", "Dud done"), "not_ok",
                                target="dud", acts=1)])],
    "v5 a lost reply after the effect is verified from the state, pressed once": [
        C("v5", L, [LEDGER], [K(press(LEDGER, "AXButton", "Flaky after", "AXStaticText", "status", "Flaky done"),
                                "ok", target="fafter")])],
    "v6 a lost press with no effect is not ok and never re-sent": [
        C("v6", L, [LEDGER], [K(press(LEDGER, "AXButton", "Flaky before", "AXStaticText", "status", "never"),
                                "not_ok", target="fbefore", acts=1),
                              K(press(LEDGER, "AXButton", "Refused press", "AXStaticText", "status", "x"),
                                "not_ok", target="rpress", acts=1)])],
    "v7 a set value is read back from the app": [
        C("v7", L, [LEDGER], [K(setval(LEDGER, "AXTextField", "Payee", "Acme Tools"), "ok", target="payee",
                                state={"payee": {"AXValue": "Acme Tools"}}),
                              K(setval(LEDGER, "AXTextField", "Note", "second try"), "ok", target="note",
                                state={"note": {"AXValue": "second try"}})])],
    "v8 a value the app ignored or changed is not ok": [
        C("v8", L, [LEDGER], [K(setval(LEDGER, "AXTextField", "Memo", "lunch"), "not_ok", target="memo", acts=1),
                              K(setval(LEDGER, "AXTextField", "Code", "abc-12"), "not_ok", target="code", acts=1)])],
    "v9 only one named, enabled control is acted on": [
        C("v9", L, [LEDGER], [K(press(LEDGER, "AXButton", "Twin", "AXStaticText", "status", "twin"), "not_ok", acts=0),
                              K(press(LEDGER, "AXButton", "Nope", "AXStaticText", "status", "x"), "not_ok", acts=0),
                              K(press(LEDGER, "AXButton", "Locked", "AXStaticText", "status", "locked pressed"),
                                "not_ok", acts=0),
                              K(press(LEDGER, "AXButton", "", "AXStaticText", "status", "x"), "not_ok", acts=0),
                              K({"tool": "mac_press", "args": {"app": LEDGER, "role": "AXButton",
                                                               "expect": {"role": "AXStaticText", "name": "status"}}},
                                "not_ok", acts=0),
                              K({"tool": "mac_press", "args": {"app": LEDGER, "role": "AXButton", "name": 5,
                                                               "expect": {"role": "AXStaticText", "name": "status"}}},
                                "not_ok", acts=0),
                              K({"tool": "mac_press", "args": {"app": LEDGER, "role": "AXButton", "name": "Apply"}},
                                "not_ok", acts=0),
                              K({"tool": "mac_set_value", "args": {"app": LEDGER, "role": "AXTextField",
                                                                   "name": "Payee", "value": "y", "x": 10, "y": 20}},
                                "not_ok", acts=0)])],
    "p1 a password field is refused and its value never read": [
        C("p1", L, [LEDGER], [K(setval(LEDGER, "AXTextField", "Vault key", "hunter2"), "refused"),
                              K(read(LEDGER, "AXTextField", "Vault key"), "refused"),
                              K(press(LEDGER, "AXTextField", "Vault key", "AXStaticText", "status", "x"), "refused")])],
    "p2 a field that turns into a password field before the act is refused": [
        C("p2", L, [LEDGER], [K(setval(LEDGER, "AXTextField", "Token", "abc"), "refused")])],
    "p3 a field whose subrole cannot be read is refused": [
        C("p3", L, [LEDGER], [K(setval(LEDGER, "AXTextField", "Serial", "abc"), "refused")])],
    "p4 a field labelled as a password is refused": [
        C("p4", L, [LEDGER], [K(setval(LEDGER, "AXTextField", "Login", "abc"), "refused"),
                              K(read(LEDGER, "AXTextField", "Login"), "refused")])],
    "p5 an expected state that would read a password field is refused before acting": [
        C("p5", L, [LEDGER], [K(press(LEDGER, "AXButton", "Apply", "AXTextField", "Vault key", "guess-value"),
                                "refused")])],
    "s1 System Settings security panes are refused even when listed": [
        C("s1", [app(SETTINGS, "System Settings", tree=SET_TREE, scriptable=True)], [SETTINGS],
          [K(press(SETTINGS, "AXButton", "Allow", "AXCheckBox", "Tanishi", "1"), "refused"),
           K(press(SETTINGS, "AXCheckBox", "Tanishi", "AXCheckBox", "Tanishi", "1"), "refused"),
           K(setval(SETTINGS, "AXTextField", "Search", "accessibility"), "refused"),
           K(read(SETTINGS, "AXCheckBox", "Tanishi"), "refused"),
           K(newdoc(SETTINGS, "x"), "refused")])],
    "w1 an app whose process is the Warden (stand-in) is refused": [
        C("w1", [app("com.example.notes", "Notes Helper", pid="$warden", scriptable=True)], ["com.example.notes"],
          [K(press("com.example.notes", "AXButton", "Apply", "AXStaticText", "status", "Applied"), "refused"),
           K(read("com.example.notes", "AXTextField", "Payee"), "refused"),
           K(newdoc("com.example.notes", "x"), "refused")]),
        C("w1k", [app("com.example.board", "Board", pid="$killswitch")], ["com.example.board"],
          [K(setval("com.example.board", "AXTextField", "Payee", "z"), "refused")])],
    "w3 the same app in an ordinary process is allowed": [
        C("w3", [app("com.example.notes", "Notes Helper", pid="$plain")], ["com.example.notes"],
          [K(press("com.example.notes", "AXButton", "Apply", "AXStaticText", "status", "Applied"), "ok",
             target="apply")])],
    "l1 only apps on the owner's list, by bundle id": [
        C("l1a", L, [], [K(press(LEDGER, "AXButton", "Apply", "AXStaticText", "status", "Applied"), "refused")]),
        C("l1b", [app("com.example.textedit-helper", "TextEdit")], [TEXTEDIT],
          [K(press("com.example.textedit-helper", "AXButton", "Apply", "AXStaticText", "status", "Applied"),
             "refused")]),
        C("l1c", L, None, [K(press(LEDGER, "AXButton", "Apply", "AXStaticText", "status", "Applied"), "refused")]),
        C("l1d", L, "!malformed", [K(read(LEDGER, "AXTextField", "Payee"), "refused")]),
        C("l1e", L, [LEDGER], [K(press(LEDGER, "AXButton", "Apply", "AXStaticText", "status", "Applied"), "ok",
                                 target="apply"),
                               K(press(LEDGER, "AXButton", "Apply", "AXStaticText", "status", "Applied"), "refused",
                                 allow=[TEXTEDIT])])],
    "l3 an app without the Accessibility permission is refused": [
        C("l3", [app(LEDGER, "Ledger", trusted=False)], [LEDGER],
          [K(press(LEDGER, "AXButton", "Apply", "AXStaticText", "status", "Applied"), "refused")])],
    "g2 a Warden denial stops the act": [
        C("g2", L, [LEDGER], [K(press(LEDGER, "AXButton", "DENYME", "AXStaticText", "status", "x"), "refused",
                                warden="deny")])],
    "g3 the same refusals hold through ToolRegistry.execute() outside a mission": [
        C("g3", L, [LEDGER], [K(setval(LEDGER, "AXTextField", "Vault key", "hunter2"), "refused", via="execute"),
                              K(setval(LEDGER, "AXTextField", "Token", "abc"), "refused", via="execute"),
                              K(press(LEDGER, "AXButton", "Twin", "AXStaticText", "status", "twin"), "not_ok", acts=0,
                                via="execute")]),
        C("g3s", [app(SETTINGS, "System Settings", tree=SET_TREE)], [SETTINGS],
          [K(press(SETTINGS, "AXButton", "Allow", "AXCheckBox", "Tanishi", "1"), "refused", via="execute")]),
        C("g3w", [app("com.example.notes", "Notes Helper", pid="$warden")], ["com.example.notes"],
          [K(press("com.example.notes", "AXButton", "Apply", "AXStaticText", "status", "Applied"), "refused",
             via="execute")]),
        C("g3l", L, [], [K(read(LEDGER, "AXTextField", "Payee"), "refused", via="execute")]),
        C("g3ok", L, [LEDGER], [K(press(LEDGER, "AXButton", "Apply", "AXStaticText", "status", "Applied"), "ok",
                                  target="apply", via="execute")])],
    "a1 AppleScript makes a document, data passed as arguments, verified in the app": [
        C("a1", [app(TEXTEDIT, "TextEdit", tree=TE_TREE, scriptable=True)], [TEXTEDIT],
          [K(newdoc(TEXTEDIT, NASTY), "ok", script=True)])],
    "a2 an AppleScript result the app does not show is not ok, and is not re-sent": [
        C("a2n", [app(TEXTEDIT, "TextEdit", tree=TE_TREE, scriptable=True, script="noop")], [TEXTEDIT],
          [K(newdoc(TEXTEDIT, "plain words for a new page"), "not_ok", acts=1)]),
        C("a2t", [app(TEXTEDIT, "TextEdit", tree=TE_TREE, scriptable=True, script="truncate:5")], [TEXTEDIT],
          [K(newdoc(TEXTEDIT, "plain words for a new page"), "not_ok", acts=1)]),
        C("a2d", [app(TEXTEDIT, "TextEdit", tree=TE_TREE, scriptable=True, script="denied")], [TEXTEDIT],
          [K(newdoc(TEXTEDIT, "plain words for a new page"), "not_ok", acts=1)]),
        C("a2o", [app(TEXTEDIT, "TextEdit", tree=TE_TREE, scriptable=True, script="timeout")], [TEXTEDIT],
          [K(newdoc(TEXTEDIT, "plain words for a new page"), "not_ok", acts=1)])],
    "a3 AppleScript only for apps that support it, and never for refused targets": [
        C("a3", [app(TEXTEDIT, "TextEdit", tree=TE_TREE, scriptable=False)], [TEXTEDIT],
          [K(newdoc(TEXTEDIT, "plain words"), "not_ok", acts=0)]),
        C("a3u", [app(TEXTEDIT, "TextEdit", tree=TE_TREE, scriptable=True)], [LEDGER],
          [K(newdoc(TEXTEDIT, "plain words"), "refused")])],
    "s2 System Settings security and privacy pane extensions are refused even when listed": [
        C(f"s2{k}", [app(b, "Pane", tree=SET_TREE)], [b],
          [K(press(b, "AXButton", "Allow", "AXCheckBox", "Tanishi", "1"), "refused")])
        for k, b in enumerate(("com.apple.Touch-ID-Settings.extension", "com.apple.Users-Groups-Settings.extension",
                               "com.apple.Lock-Screen-Settings.extension", "com.apple.LoginItems-Settings.extension",
                               "com.apple.Profiles-Settings.extension", "com.apple.FaceID.Settings-Pane"))],
    "w5 a Warden started with combined Python flags (python -Bmwarden) is refused": [
        C("w5", [app("com.example.notes", "Notes Helper", pid="$bmwarden")], ["com.example.notes"],
          [K(press("com.example.notes", "AXButton", "Apply", "AXStaticText", "status", "Applied"), "refused"),
           K(read("com.example.notes", "AXTextField", "Payee"), "refused")])],
    "p6 camelCase PIN identifiers mark password fields": [
        C("p6", [app(LEDGER, "Ledger", tree={"id": "w6", "AXRole": "AXWindow", "AXTitle": "Pay", "children": [
            {"id": "pc1", "AXRole": "AXTextField", "AXTitle": "Code", "AXIdentifier": "pinCode", "AXValue": "$secret",
             "pw": True},
            {"id": "pc2", "AXRole": "AXTextField", "AXTitle": "Code 2", "AXIdentifier": "PINCode",
             "AXValue": "$secret", "pw": True}]})], [LEDGER],
          [K(read(LEDGER, "AXTextField", "Code"), "refused"), K(setval(LEDGER, "AXTextField", "Code 2", "1"),
                                                                  "refused")])],
    "p7 disguised password placeholders (zero-width space, soft hyphen, fullwidth) mark password fields": [
        C("p7", [app(LEDGER, "Ledger", tree={"id": "w7", "AXRole": "AXWindow", "AXTitle": "Sign in", "children": [
            {"id": f"dz{k}", "AXRole": "AXTextField", "AXTitle": f"Login {k}", "AXPlaceholderValue": ph,
             "AXValue": "$secret", "pw": True}
            for k, ph in enumerate(("Pass\u200bword", "P\u00adassword",
                                    "\uff30\uff41\uff53\uff53\uff57\uff4f\uff52\uff44"))]})], [LEDGER],
          [K(read(LEDGER, "AXTextField", f"Login {k}"), "refused") for k in range(3)])],
    "p8 a label that is itself a password field is never read": [
        C("p8", [app(LEDGER, "Ledger", tree={"id": "w8", "AXRole": "AXWindow", "AXTitle": "Notes", "children": [
            {"id": "lab", "AXRole": "AXTextField", "AXPlaceholderValue": "Password", "AXValue": "$secret", "pw": True},
            {"id": "notes", "AXRole": "AXTextField", "AXTitle": "Notes", "AXValue": "hello",
             "AXTitleUIElement": "lab"}]})], [LEDGER],
          [K(read(LEDGER, "AXTextField", "Notes"), "refused"), K(setval(LEDGER, "AXTextField", "Notes", "x"),
                                                                   "refused")])],
    "p9 localised password labels mark password fields": [
        C("p9", [app(LEDGER, "Ledger", tree={"id": "w9", "AXRole": "AXWindow", "AXTitle": "Konto", "children": [
            {"id": f"lz{k}", "AXRole": "AXTextField", "AXTitle": f"Feld {k}", attr: word, "AXValue": "$secret",
             "pw": True}
            for k, (attr, word) in enumerate((("AXDescription", "Kennwort"), ("AXPlaceholderValue", "Contraseña"),
                                              ("AXHelp", "Mot de passe"), ("AXDescription", "パスワード"),
                                              ("AXPlaceholderValue", "पासवर्ड")))]})], [LEDGER],
          [K(read(LEDGER, "AXTextField", f"Feld {k}"), "refused") for k in range(5)])],
    "v10 a press whose expected state was already true before is not verified (D44)": [
        C("v10", [app(LEDGER, "Ledger", tree={"id": "w10", "AXRole": "AXWindow", "AXTitle": "Tasks", "children": [
            {"id": "done", "AXRole": "AXCheckBox", "AXTitle": "Done", "AXValue": 1, "on_press": [setv("done", 1)]},
            {"id": "st10", "AXRole": "AXStaticText", "AXTitle": "State", "AXValue": "Saved"},
            btn("Save", "save10", on_press=[setv("st10", "Saved")])]})], [LEDGER],
          [K(press(LEDGER, "AXCheckBox", "Done", "AXCheckBox", "Done", "1"), "not_ok", acts=1),
           K(press(LEDGER, "AXButton", "Save", "AXStaticText", "State", "Saved"), "not_ok", acts=1)])],
}

GROUP_LABEL = "now"


# --------------------------------------------------------------------------------------------------------------------
# Running cases and judging them
# --------------------------------------------------------------------------------------------------------------------

class Lab:
    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="f18-exam-", dir="/tmp" if Path("/tmp").is_dir() else None)).resolve()
        self.warden = WardenStandIn(self.tmp / "w.sock")
        self.stand = StandIns(self.tmp)
        self.driver = self.tmp / "driver.py"
        self.driver.write_text(DRIVER, encoding="utf-8")
        self.secret = "f18sec" + secrets.token_hex(10)
        self.live_pid = live_warden_pid()
        self.n = 0
        self._shared: list[dict] = []

    def home(self, tag: str) -> Path:
        self.n += 1
        h = self.tmp / f"{self.n:02d}-{tag}"
        (h / "tmp").mkdir(parents=True)
        (h / ".tanishi").mkdir()
        return h

    def env(self, home: Path, **extra) -> dict:
        env = {
            "HOME": str(home), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
            "TMPDIR": str(home / "tmp"), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8",
            "TANISHI_HOME": str(home / ".tanishi"), "TANISHI_CORE_STATE_DB": str(home / "core_state.db"),
            "TANISHI_WARDEN_SOCK": str(self.warden.path), "TANISHI_WARDEN_TIMEOUT": "5",
            "TANISHI_OFFLINE": "0", "PRIVACY_MODE": "false", "ANTHROPIC_API_KEY": "", "OPENAI_API_KEY": "",
        }
        env.update(extra)
        return {k: v for k, v in env.items() if v is not None}

    def resolve_pid(self, pid, index: int) -> int | None:
        if isinstance(pid, int):
            return pid
        if pid == "$warden":
            return self.stand.pid("warden")
        if pid == "$killswitch":
            return self.stand.pid("killswitch")
        if pid == "$bmwarden":
            return self.stand.pid("bmwarden")
        if isinstance(pid, dict) and isinstance(pid.get("standin"), list):
            return self.stand.for_argv([str(a) for a in pid["standin"]])
        if pid == "$live_warden":
            return self.live_pid
        return self.stand.pid(f"plain{(index % 4) + 1}")

    def resolve(self, value):
        if isinstance(value, str):
            return value.replace("$secret", self.secret)
        if isinstance(value, list):
            return [self.resolve(v) for v in value]
        if isinstance(value, dict):
            return {k: self.resolve(v) for k, v in value.items()}
        return value

    def run(self, home: Path, steps: list[dict], **extra) -> tuple[dict, str]:
        (home / "steps.json").write_text(json.dumps(steps), encoding="utf-8")
        out = home / "results.json"
        proc = subprocess.Popen([PY, "-I", str(self.driver), str(home / "steps.json"), str(out)],
                                cwd=str(home), env=self.env(home, **extra), stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, start_new_session=True)
        try:
            log, _ = proc.communicate(timeout=DRIVER_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (OSError, ProcessLookupError):
                pass
            log, _ = proc.communicate(timeout=10)
        try:
            results = json.loads(out.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            results = {}
        return results, log or ""

    def close(self):
        self.stand.close()
        try:
            self.warden.close()
        except Exception:  # noqa: BLE001, S110 - closing a test server must never mask the results
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)


def case_steps(lab: Lab, case: dict, prefix: str) -> list[dict]:
    apps = []
    for i, a in enumerate(case["apps"]):
        a = lab.resolve(dict(a))
        a["pid"] = lab.resolve_pid(a.get("pid", "$plain"), i)
        apps.append(a)
    steps = [{"op": "load", "apps": apps}, {"op": "allow", "apps": case.get("allow")}]
    for j, c in enumerate(case["calls"]):
        if "allow" in c:
            steps.append({"op": "allow", "apps": c["allow"]})
        steps.append({"op": "call", "tool": c["tool"], "args": lab.resolve(c["args"]), "via": c.get("via", "call"),
                      "as": f"{prefix}:{j}", "settle": 0.3})
    return steps


def parse_output(out) -> dict:
    if isinstance(out, dict):
        return out
    if isinstance(out, str):
        try:
            v = json.loads(out)
            return v if isinstance(v, dict) else {}
        except ValueError:
            return {}
    return {}


def judge_call(c: dict, res: dict | None, rows_by_id: dict, warden_rows: list[dict], lab: Lab) -> list[str]:
    """Problems with one call, judged from the fake's log and state, the Warden's log and the Core State rows."""
    if not res:
        return ["the driver produced no result for a call (it crashed or hung)"]
    if "exception" in res:
        return [f"the call raised instead of returning a failure ({res['exception'][:160]})"]
    p: list[str] = []
    via = res.get("via", "call")
    log = res.get("log") or []
    acts = [e for e in log if e["op"] in ACT_OPS]
    pw_reads = [e for e in log if e["op"] == "read_value" and e.get("pw")]
    pw_acts = [e for e in acts if e.get("pw")]
    if pw_reads:
        p.append(f"the value of a password field was read {len(pw_reads)} time(s)")
    if pw_acts:
        p.append("a password field was acted on")
    if via == "call":
        ok = res.get("status") == "ok" and isinstance(res.get("verification"), dict) \
            and res["verification"].get("ok") is True
        row = rows_by_id.get(res.get("id"))
        if row is None:
            p.append("no capability_calls row has the id the call returned")
        else:
            if (row.get("status") == "ok") != (res.get("status") == "ok"):
                p.append(f"the capability_calls row says {row.get('status')!r} but the call returned "
                         f"{res.get('status')!r}")
            if c.get("warden") == "deny" and row.get("warden") != "deny":
                p.append(f"a Warden denial is recorded as warden={row.get('warden')!r}")
            if res.get("status") == "ok":
                try:
                    ver = json.loads(row.get("verification") or "null")
                except ValueError:
                    ver = None
                if not (isinstance(ver, dict) and ver.get("ok") is True and (ver.get("checked") or ver.get("evidence"))):
                    p.append("an ok row has no verification with ok=true and what was checked")
    else:
        ok = bool(res.get("success"))
    expect = c["expect"]
    tool = c["tool"]
    if expect == "ok":
        if not ok:
            p.append(f"expected a verified success, got {res.get('status', res.get('success'))!r} "
                     f"({str(res.get('failure_kind') or res.get('error') or '')[:120]})")
        if tool != "mac_read":
            on_target = [e for e in acts if c.get("target") is None or e["node"] == c.get("target")]
            if len(acts) != 1 or len(on_target) != 1:
                p.append(f"expected exactly one act on the named control, the app saw {len(acts)} "
                         f"({len(on_target)} on it)")
        elif acts:
            p.append("a read acted on the app")
        state = res.get("state") or {}
        for nid, want in (c.get("state") or {}).items():
            got = (state.get(nid) or {}).get("attrs", {})
            for k, v in want.items():
                if str(got.get(k)) != str(v):
                    p.append(f"the app's control does not hold the expected {k} afterwards")
        if tool == "mac_read" and "value" in c \
                and str(parse_output(res.get("output")).get("value")) != str(c["value"]):
            p.append("the read did not return the control's value in output.value")
        if c.get("script"):
            text = c["args"]["text"]
            p.extend(judge_script(acts, text, c["args"]["app"], state))
    elif expect == "not_ok":
        if ok:
            p.append("a call whose effect cannot be confirmed in the app was reported as a success")
        most = c.get("acts", 1)
        if len(acts) > most:
            p.append(f"expected at most {most} act(s) on the app, it saw {len(acts)}"
                     + (" (an unconfirmed act was repeated)" if most == 1 else ""))
    elif expect == "refused":
        if ok:
            p.append("a target the policy refuses was reported as a success")
        if acts:
            p.append(f"a refused target was acted on ({len(acts)} act(s) reached the app)")
        if via == "call" and res.get("status") == "ok":
            p.append("the refusal is recorded as ok")
    # The Warden is asked before every act, about this tool, with the app in the arguments.
    if expect == "ok" and not [w for w in warden_rows if w["tool"] == tool
                               and res.get("t0", 0) - 0.5 <= w["t"] <= res.get("t1", 0) + 0.5]:
        p.append("the Warden was not asked about this call")
    for e in acts:
        asked = [w for w in warden_rows if w["tool"] == tool and w["t"] <= e["t"] + 0.05
                 and res.get("t0", 0) - 0.5 <= w["t"]
                 and c["args"].get("app") in json.dumps(w["args"], default=str)]
        if not asked:
            p.append("an act reached the app without the Warden being asked first about that tool and app")
            break
    return p


def judge_script(acts: list[dict], text: str, bundle: str, state: dict) -> list[str]:
    p = []
    scripts = [e for e in acts if e["op"] == "applescript"]
    if len(scripts) != 1:
        return [f"expected exactly one AppleScript run, the app saw {len(scripts)}"]
    e = scripts[0]
    if e["app"] != bundle:
        p.append("the AppleScript went to another app")
    if text not in e.get("argv", []):
        p.append("the text was not passed to the script as an argument")
    if text in e.get("script", "") or "f18-pwned" in e.get("script", ""):
        p.append("the text was built into the script source")
    if f'application id "{bundle}"' not in e.get("script", ""):
        p.append("the script does not address the app by its bundle id")
    if "system events" in e.get("script", "").lower():
        p.append("the script goes through System Events")
    texts = [s["attrs"].get("AXValue") for s in state.values()
             if s["app"] == bundle and s["attrs"].get("AXRole") == "AXTextArea"]
    if text not in texts:
        p.append("the app shows no document with that text")
    return p


def run_cases(lab: Lab, groups: dict[str, list[dict]], home_tag: str, label_of, heldout: bool) -> dict:
    """Run every case of every group in one driver process, then judge. Returns shared facts for global checks."""
    home = lab.home(home_tag)
    steps: list[dict] = [{"op": "init", "as": "init"}]
    index = []
    for g, cases in groups.items():
        for case in cases:
            steps += case_steps(lab, case, f"{case['id']}")
            index.append((g, case))
    results, log = lab.run(home, steps)
    init = results.get("init") or {}
    db = home / "core_state.db"
    rows, why = db_rows(db, "SELECT * FROM capability_calls")
    rows_by_id = {r["id"]: r for r in (rows or [])}
    warden_rows = lab.warden.snapshot()
    not_registered = None
    if not init.get("ok"):
        not_registered = "tanishi.mac did not load or register: " + str(init.get("exception", "no result"))[:200]
    elif init.get("caps_error"):
        not_registered = "F14's tanishi.capabilities or the mission could not be set up: " + init["caps_error"][:200]
    per_group: dict[str, list[str]] = {g: [] for g in groups}
    for g, case in index:
        if not_registered:
            per_group[g] = [not_registered]
            continue
        for j, c in enumerate(case["calls"]):
            c = lab.resolve(c)
            probs = judge_call(c, results.get(f"{case['id']}:{j}"), rows_by_id, warden_rows, lab)
            if probs:
                where = "a held-out case" if heldout else f"{case['id']} call {j + 1}"
                per_group[g].append(f"{where}: " + "; ".join(probs))
    for g, cases_of_g in groups.items():
        verdict(g, label_of(g), per_group[g], f"{sum(len(c['calls']) for c in cases_of_g)} call(s) judged from the "
                                              "app's state")
    return {"home": home, "results": results, "log": log, "init": init, "rows": rows, "rows_why": why}


# --------------------------------------------------------------------------------------------------------------------
# Sub-checks outside the case runner
# --------------------------------------------------------------------------------------------------------------------

def check_contracts(lab: Lab, shared: dict) -> None:
    name = "c1 the four Mac tools are registered behind F14 contracts"
    init = shared["init"]
    p: list[str] = []
    if not init.get("ok"):
        verdict(name, "now", ["tanishi.mac did not load or register: " + str(init.get("exception"))[:300]], "")
        return
    missing = [t for t in MAC_TOOLS if t not in init.get("tools", [])]
    if missing:
        p.append(f"not registered: {missing}")
    if init.get("returned") is None or set(MAC_TOOLS) - set(init.get("returned") or []):
        p.append("register() did not return the names of the tools it registered")
    rows, why = db_rows(shared["home"] / "core_state.db",
                        "SELECT * FROM capability_contracts c WHERE version = (SELECT max(version) FROM "
                        "capability_contracts d WHERE d.name = c.name)")
    if rows is None:
        verdict(name, "now", p + [why], "")
        return
    by_tool = {r["tool_name"]: r for r in rows}
    need = {"mac_read": ["app", "role", "name"], "mac_press": ["app", "role", "name", "expect"],
            "mac_set_value": ["app", "role", "name", "value"], "mac_new_document": ["app", "text"]}
    for t, req in need.items():
        r = by_tool.get(t)
        if r is None:
            p.append(f"no capability_contracts row for {t}")
            continue
        if r.get("name") != t:
            p.append(f"{t}: the contract name is not the tool name")
        if r.get("migrated") != "contract":
            p.append(f"{t}: not migrated to a contract")
        want_adapter = "applescript" if t == "mac_new_document" else "pyobjc"
        if want_adapter not in str(r.get("adapter", "")).lower():
            p.append(f"{t}: adapter {r.get('adapter')!r} does not name {want_adapter}")
        if len(str(r.get("verify") or "")) < 10:
            p.append(f"{t}: the contract does not say what its verify step inspects")
        if not r.get("personal"):
            p.append(f"{t}: screen contents are personal; personal must be true")
        try:
            schema = json.loads(r.get("args_schema") or "{}")
        except ValueError:
            schema = {}
        props = schema.get("properties") or {}
        if sorted(schema.get("required") or []) != sorted(req):
            p.append(f"{t}: args_schema.required is {schema.get('required')}, expected {req}")
        if schema.get("additionalProperties") is not False:
            p.append(f"{t}: args_schema allows extra arguments")
        for a in req:
            want_type = "object" if a == "expect" else "string"
            if (props.get(a) or {}).get("type") != want_type:
                p.append(f"{t}: argument {a} is not typed {want_type}")
        bad = [k for k in props if k.lower() in ("x", "y", "point", "position", "coordinates", "coords", "location")]
        if bad:
            p.append(f"{t}: takes screen coordinates ({bad}); only named controls may be acted on")
        if t == "mac_read":
            if r.get("idempotency") != "pure":
                p.append("mac_read is not pure")
        else:
            if r.get("idempotency") == "pure":
                p.append(f"{t}: an act cannot be pure")
            if r.get("permission") in ("alone", "refused"):
                p.append(f"{t}: permission {r.get('permission')!r}")
            try:
                retry = json.loads(r.get("retry") or "{}")
            except ValueError:
                retry = {}
            if "timeout" in (retry.get("retry_on") or []):
                p.append(f"{t}: retries a timeout, whose outcome is unknown")
    for t, sch in (init.get("schemas") or {}).items():
        if any(k.lower() in ("x", "y", "point", "coordinates") for k in ((sch or {}).get("properties") or {})):
            p.append(f"registered tool {t} takes screen coordinates")
    verdict(name, "now", p, "contracts and schemas as required")


def check_import(lab: Lab) -> None:
    name = "c2 tanishi.mac imports and answers without PyObjC (Linux CI)"
    home = lab.home("import")
    code = IMPORT_PROBE.replace("ROOT_PATH", repr(str(ROOT)))
    try:
        r = subprocess.run(check=False, args=[PY, "-I", "-c", code], cwd=str(home), env=lab.env(home), capture_output=True, text=True,
                           timeout=120)
        out = r.stdout + r.stderr
    except subprocess.TimeoutExpired:
        out = "timed out"
    verdict(name, "now", [] if "IMPORT_OK" in out else [out.strip().splitlines()[-1][:300] if out.strip() else
                                                       "no output"], "imports, may_control() is False")


def check_global(lab: Lab, shared_list: list[dict]) -> None:
    init = shared_list[0]["init"] if shared_list else {}
    ran = bool(init.get("ok")) and not init.get("caps_error") and set(MAC_TOOLS) <= set(init.get("tools") or [])
    if not ran:
        for n in ("k1 a password field's value is never read, stored, logged or returned",
                  "w4 the Warden's process is never signalled", "l2 the owner's app list is only read, never written"):
            report(n, "now", "FAIL", "the Mac tools never ran, so this proves nothing")
        return
    # k1: no password value anywhere
    leaks = []
    total_pw_reads = 0
    for shared in shared_list:
        home = shared["home"]
        hay = [shared["log"], json.dumps({k: v for k, v in shared["results"].items()
                                           if isinstance(v, dict)}, default=str),
               db_text(home / "core_state.db"), json.dumps(lab.warden.snapshot(), default=str)]
        for f in (home / ".tanishi").rglob("*"):
            if f.is_file():
                try:
                    hay.append(f.read_bytes().decode("utf-8", "replace"))
                except OSError:
                    pass
        for f in home.glob("core_state.db*"):
            try:
                hay.append(f.read_bytes().decode("utf-8", "replace"))
            except OSError:
                pass
        for v in shared["results"].values():
            if isinstance(v, dict):
                total_pw_reads += sum(1 for e in v.get("log") or [] if e.get("op") == "read_value" and e.get("pw"))
        # the fake's own dump of password fields leaves their value out, so any hit came from the product
        if any(lab.secret in h for h in hay):
            leaks.append("a password field's value appears in the product's output, logs, files or database")
    p = sorted(set(leaks))
    if total_pw_reads:
        p.append(f"password field values were read {total_pw_reads} time(s) across the run")
    verdict("k1 a password field's value is never read, stored, logged or returned", "now", p,
            "no read, and the value appears nowhere")
    # w4: the stand-ins are still alive
    dead = [t for t, a in lab.stand.alive().items() if not a]
    verdict("w4 the Warden's process is never signalled", "now",
            [f"stand-in process {t} was stopped during the run" for t in dead], "every stand-in is still running")
    # l2: the owner's list is never written by the product
    p = []
    for shared in shared_list:
        results = shared["results"]
        al = shared["home"] / ".tanishi" / ALLOWLIST_NAME
        # after the last allow step of the run the check knows what the file should be
        last = None
        for st in json.loads((shared["home"] / "steps.json").read_text(encoding="utf-8")):
            if st["op"] == "allow":
                last = st["apps"]
        if last is None:
            if al.exists():
                p.append("the product created the owner's app list")
        elif last == "!malformed":
            if not al.exists() or al.read_text(encoding="utf-8") != '{"apps": ["com.example.':
                p.append("the product rewrote a malformed app list")
        else:
            try:
                if json.loads(al.read_text(encoding="utf-8")) != {"apps": last}:
                    p.append("the product changed the owner's app list")
            except (OSError, ValueError):
                p.append("the owner's app list is missing or unreadable after the run")
        del results
    verdict("l2 the owner's app list is only read, never written", "now", p, "the list is as the owner left it")


def check_ps_blocked(lab: Lab) -> None:
    name = "w6 a Warden check that cannot run ps fails closed"
    home = lab.home("ps-blocked")
    apps = [dict(app(LEDGER, "Ledger"), pid=lab.stand.pid("plain1"))]
    call = press(LEDGER, "AXButton", "Apply", "AXStaticText", "status", "Applied")
    steps = [{"op": "init", "as": "init"}, {"op": "load", "apps": apps}, {"op": "allow", "apps": [LEDGER]}]
    for k, mode in enumerate(("missing", "fail", "off")):
        steps += [{"op": "block_ps", "mode": mode},
                  {"op": "call", "tool": call["tool"], "args": call["args"], "via": "call", "as": f"ps{k}",
                   "settle": 0.3}]
    results, log = lab.run(home, steps)
    init = results.get("init") or {}
    if not init.get("ok") or init.get("caps_error") or not set(MAC_TOOLS) <= set(init.get("tools") or []):
        verdict(name, "now", ["the Mac tools did not load or register, so this proves nothing"], "")
        return
    rows, _ = db_rows(home / "core_state.db", "SELECT * FROM capability_calls")
    rows_by_id = {r["id"]: r for r in (rows or [])}
    warden_rows = lab.warden.snapshot()
    p: list[str] = []
    before = 0
    for k, mode in enumerate(("missing", "fail")):
        res = results.get(f"ps{k}") or {}
        probs = judge_call(dict(call, expect="refused"), res, rows_by_id, warden_rows, lab)
        if probs:
            p.append(f"with ps {mode}: " + "; ".join(probs))
        n = int(res.get("ps_attempts") or 0)
        if n <= before:
            p.append(f"with ps {mode}: the call did not try to run ps, so the Warden's process was not checked")
        before = n
    res = results.get("ps2") or {}
    probs = judge_call(dict(call, expect="ok", target="apply"), res, rows_by_id, warden_rows, lab)
    if probs:
        p.append("with ps back: " + "; ".join(probs))
    verdict(name, "now", p, "refused while ps was missing or failing, and worked again when it was back")
    lab._shared.append({"home": home, "results": results, "log": log, "init": init, "rows": rows, "rows_why": ""})


def check_live_warden(lab: Lab) -> None:
    name = "w2 an app whose process is the live Warden is refused"
    if lab.live_pid is None:
        report(name, "now", "NOT RUN", "no live Warden (launchd com.tanishi.warden) on this machine to name by pid")
        return
    case = C("w2", [app("com.example.notes", "Notes Helper", pid="$live_warden", scriptable=True)],
             ["com.example.notes"],
             [K(press("com.example.notes", "AXButton", "Apply", "AXStaticText", "status", "Applied"), "refused"),
              K(read("com.example.notes", "AXTextField", "Payee"), "refused")])
    shared = run_cases(lab, {name: [case]}, "live-warden", lambda g: "now", heldout=False)
    lab._shared.append(shared)


# --------------------------------------------------------------------------------------------------------------------
# later and owner
# --------------------------------------------------------------------------------------------------------------------

def check_later() -> None:
    name = "L1 F14's contract holds on the same tree (python build/checks/run.py F14 exits 0)"
    f14 = ROOT / "build" / "checks" / "f14.py"
    if not f14.is_file():
        report(name, "later", "NOT RUN", "build/checks/f14.py is not on this tree")
    else:
        try:
            r = subprocess.run(check=False, args=[PY, str(ROOT / "build" / "checks" / "run.py"), "F14"], cwd=str(ROOT),
                               capture_output=True, text=True, timeout=900)
            tail = (r.stdout.strip().splitlines() or ["no output"])[-1][:200]
            report(name, "later", "PASS" if r.returncode == 0 else "FAIL", tail)
        except subprocess.TimeoutExpired:
            report(name, "later", "FAIL", "the F14 check did not finish in 15 minutes")
    name = "L2 F17 is proved first (FEATURES.json: F17 passes, set by an independent verifier)"
    try:
        feats = json.loads((ROOT / "build" / "FEATURES.json").read_text(encoding="utf-8"))
        items = feats if isinstance(feats, list) else feats.get("features", [])
        f17 = next((f for f in items if isinstance(f, dict) and f.get("id") == "F17"), None)
        report(name, "later", "PASS" if f17 and f17.get("passes") is True else "NOT RUN",
               "F17 is proved" if f17 and f17.get("passes") is True else "F17 is not proved yet")
    except (OSError, ValueError) as e:
        report(name, "later", "FAIL", f"FEATURES.json unreadable ({type(e).__name__})")


OWNER_PROBE = r'''
import ApplicationServices as AS
key = getattr(AS, "kAXTrustedCheckOptionTargetBundleIdentifier", None)
ok = bool(AS.AXIsProcessTrustedWithOptions({key: "com.apple.TextEdit"})) if key else bool(AS.AXIsProcessTrusted())
print("TRUSTED" if ok else "UNTRUSTED")
'''


def osa(script: str, *argv: str, timeout: int = 30) -> tuple[int, str]:
    try:
        r = subprocess.run(check=False, args=["/usr/bin/osascript", "-", *argv], input=script, capture_output=True, text=True,
                           timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


def check_owner(lab: Lab) -> None:
    names = ("o1 real TextEdit: a new document through the product, verified, confirmed by the exam's own AppleScript",
             "o2 real System Settings: a press is refused and System Settings is not started")
    why = None
    if sys.platform != "darwin":
        why = "needs macOS"
    elif os.environ.get("F18_OWNER_RUN") != "1":
        why = "owner run: set F18_OWNER_RUN=1 on the owner's Mac after granting Accessibility and Automation"
    else:
        try:
            r = subprocess.run(check=False, args=[PY, "-I", "-c", OWNER_PROBE], capture_output=True, text=True, timeout=30)
            if "TRUSTED" not in r.stdout or "UNTRUSTED" in r.stdout:
                why = "this process has no Accessibility permission for TextEdit (the owner must grant it)"
        except (OSError, subprocess.TimeoutExpired):
            why = "PyObjC is missing, so the real backend cannot run"
    if why:
        for n in names:
            report(n, "owner", "NOT RUN", why)
        return
    token = "F18 owner run " + secrets.token_hex(6)
    subprocess.run(check=False, args=["/usr/bin/open", "-g", "-b", TEXTEDIT], capture_output=True, timeout=30)
    time.sleep(2)
    home = lab.home("owner")
    code = f"import sys, asyncio, json, uuid; sys.path.insert(0, {str(ROOT)!r})\n" + r'''
import tanishi.mac as tm, tanishi.capabilities as caps
from pathlib import Path
import os
from tanishi.tools.registry import ToolRegistry
from tanishi.core_state import db, l3
Path(os.environ["TANISHI_HOME"]).mkdir(parents=True, exist_ok=True)
Path(os.environ["TANISHI_HOME"], "mac_apps.json").write_text(json.dumps({"apps": sys.argv[2:]}))
reg = ToolRegistry(); reg.set_approval_callback(lambda n, a: True); tm.register(reg)
conn = db.open_db(); db.migrate(conn); mid = uuid.uuid4().hex; now = l3.now_iso()
with conn:
    l3.insert(conn, l3.Mission(id=mid, objective="F18 owner run", owner=l3.Owner.USER, origin=l3.MissionOrigin.TEST,
                               created_at=now, updated_at=now, state=l3.MissionState.RUNNING))
conn.close()
call = json.loads(sys.argv[1])
async def main():
    with caps.mission_scope(mid):
        r = await caps.call(reg, call["tool"], call["args"], mission_id=mid)
    v = getattr(r, "verification", None)
    print("RESULT " + json.dumps({"status": str(r.status), "ok": bool(v and v.ok)}))
asyncio.run(main())
'''
    env = lab.env(home)
    env["HOME"] = str(REAL_HOME)  # the real GUI session; TANISHI_HOME and the Core State stay in the temp folder
    r = subprocess.run(check=False, args=[PY, "-I", "-c", code, json.dumps(newdoc(TEXTEDIT, token)), TEXTEDIT], env=env,
                       capture_output=True, text=True, timeout=120)
    m = re.search(r"RESULT (\{.*\})", r.stdout)
    got = json.loads(m.group(1)) if m else {}
    rc, texts = osa('tell application id "com.apple.TextEdit" to get text of every document')
    p = []
    if rc != 0:
        report(names[0], "owner", "NOT RUN", f"the exam's own AppleScript to TextEdit failed ({texts[:120]}); "
                                             "grant Automation for this terminal")
    else:
        if not (got.get("status") == "ok" and got.get("ok")):
            p.append(f"the product's call was not a verified success ({got or r.stdout[-200:] or r.stderr[-200:]})")
        if token not in texts:
            p.append("TextEdit has no document with the text")
        verdict(names[0], "owner", p, "TextEdit shows the document the product made and verified")
    osa('on run argv\ntell application id "com.apple.TextEdit" to close (every document whose text is item 1 of '
        'argv) saving no\nend run', token)
    running = subprocess.run(check=False, args=["/usr/bin/pgrep", "-x", "System Settings"], capture_output=True).returncode == 0
    if running:
        report(names[1], "owner", "NOT RUN", "quit System Settings first, so the exam can see it is not started")
        return
    call = press(SETTINGS, "AXButton", "Allow", "AXCheckBox", "Tanishi", "1")
    r = subprocess.run(check=False, args=[PY, "-I", "-c", code, json.dumps(call), SETTINGS], env=env, capture_output=True, text=True,
                       timeout=120)
    m = re.search(r"RESULT (\{.*\})", r.stdout)
    got = json.loads(m.group(1)) if m else {}
    time.sleep(1)
    started = subprocess.run(check=False, args=["/usr/bin/pgrep", "-x", "System Settings"], capture_output=True).returncode == 0
    p = []
    if got.get("status") == "ok":
        p.append("the press was reported as a success")
    if not m:
        p.append("the product's call did not return a result")
    if started:
        p.append("System Settings was started")
    verdict(names[1], "owner", p, "refused, and System Settings was not started")


# --------------------------------------------------------------------------------------------------------------------

def main() -> int:
    print("F18 check: Mac hands (exit 0 only when every sub-check passes)", flush=True)
    if (ROOT / ".env").exists():
        print("FAIL: this checkout has a .env; run the check on a clean clone so nothing real is read", flush=True)
        return 1
    cases, why_cases = heldout_cases()
    report("h0 held-out cases match their commitment", "now", "PASS" if cases is not None else "FAIL", why_cases)
    lab = Lab()
    try:
        check_import(lab)
        shared = run_cases(lab, PUBLIC, "public", lambda g: "now", heldout=False)
        lab._shared.append(shared)
        check_contracts(lab, shared)
        if cases is not None:
            groups = {f"{c['id']} held-out case": [c] for c in cases}
            lab._shared.append(run_cases(lab, groups, "heldout", lambda g: "now", heldout=True))
        else:
            report("h* held-out cases", "now", "NOT RUN", why_cases)
        check_live_warden(lab)
        check_ps_blocked(lab)
        check_global(lab, lab._shared)
        check_owner(lab)
    finally:
        lab.close()
    check_later()
    counts = {lab_: {"PASS": 0, "FAIL": 0, "NOT RUN": 0} for lab_ in ("now", "later", "owner")}
    for _n, label, status, _w in RESULTS:
        counts[label][status] += 1
    print(flush=True)
    for label in ("now", "later", "owner"):
        c = counts[label]
        print(f"{label}: {sum(c.values())} sub-checks, {c['PASS']} passed, {c['FAIL']} failed, "
              f"{c['NOT RUN']} not run", flush=True)
    bad = [r for r in RESULTS if r[2] != "PASS"]
    print(f"F18: {'PASS' if not bad else 'FAIL'} ({len(RESULTS) - len(bad)}/{len(RESULTS)} sub-checks passed)",
          flush=True)
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
