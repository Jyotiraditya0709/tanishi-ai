"""F17 breaker, round five (breaker round three): against the guard proxy, the per-operation browser and the render
wait of agent/land/sprint-12 (0ec7519). Real Chromium (skips without it); the world and the stand-in Warden are
tests/missions/f17_fakes.py plus small sites here, all on 127.0.0.1 and a private socket. The plan brain is a scripted
in-process planner: no real `claude`, no model, no paid API. HOME, TANISHI_HOME, the Core State and the workspace are
temp, and the guard client's socket is pinned to the stand-in, so the live Warden is never reached."""
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

MISSIONS = str(Path(__file__).resolve().parents[1] / "missions")
if MISSIONS not in sys.path:
    sys.path.insert(0, MISSIONS)

import f17_fakes as fk

from tanishi.missions.safety import sqlite_is_fixed
from tanishi.tools.registry import ToolRegistry

BROWSERS = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or str(Path.home() / "Library/Caches/ms-playwright")
pytestmark = [
    pytest.mark.skipif(not any(Path(BROWSERS).glob("chromium*")), reason="needs Playwright's Chromium"),
    pytest.mark.skipif(not sqlite_is_fixed(tuple(sqlite3.sqlite_version_info[:3])),
                       reason="SQLite can corrupt WAL: the runner refuses to start"),
]


@pytest.fixture()
def env(monkeypatch):
    from tanishi.guard import client

    base = tempfile.mkdtemp(prefix="bf17r5", dir="/tmp")
    monkeypatch.setenv("HOME", base)
    monkeypatch.setenv("TANISHI_HOME", f"{base}/home")
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", f"{base}/cs.db")
    monkeypatch.setenv("TANISHI_WORKSPACE", f"{base}/ws")
    monkeypatch.setenv("TANISHI_WARDEN_SOCK", f"{base}/w.sock")
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", BROWSERS)
    for name in ("TANISHI_GUARD", "DB_PATH", "TANISHI_DB_PATH", "TANISHI_PLAN_BRAIN", "TANISHI_CLAUDE_PLAN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(client, "SOCKET_PATH", f"{base}/w.sock")  # never the live Warden's socket
    os.makedirs(f"{base}/ws")
    world = fk.World()
    port = int(world.partner.rsplit(":", 1)[1])
    warden = fk.Warden(f"{base}/w.sock", deny_ports=(port,))
    assert client.SOCKET_PATH.startswith(base)
    yield {"base": base, "world": world, "warden": warden, "port": port}
    warden.close()
    world.close()
    shutil.rmtree(base, ignore_errors=True)


def _serve(handler_cls):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


class _Planner:
    def __new__(cls, reply):
        from tanishi.plans import brain as brains

        class P(brains.Planner):
            name = None

            def __init__(self):
                self.asks = []

            def _ask(self, request):
                self.asks.append(request)
                return reply(request)

        return P()


def _run(env, text, planner):
    from tanishi.missions import hands, objective, serve

    path = Path(env["base"]) / "objective.txt"
    path.write_text(text)
    mid = objective.start(str(path), origin="heldout")
    reg = ToolRegistry()
    h = hands.Hands(hands.origins_in(text))
    h.register(reg)
    try:
        code = serve._objective_runner_class()(reg, planner=planner).resume(mid)
    finally:
        h.close()
    return mid, code


def _docs(world):
    return {"capability": "http_get", "args": {"url": f"{world.api}/docs"}, "expect": {"status": 200}}


SLOW_POST_S = 34  # longer than the guard proxy's 30 s upstream timeout


def _slow_booking_site(entries, delay, scripted=False):
    class Site(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, body):
            data = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path.startswith("/bookings"):
                self._send("<html><body><h1>Bookings</h1>" + "".join(f"<p>{e}</p>" for e in entries) + "</body></html>")
            else:
                js = ("<script>document.forms[0].onsubmit = e => { e.preventDefault();"
                      " o.textContent = 'Booking...'; fetch('/book', {method: 'POST', body: 'name=' +"
                      " encodeURIComponent(e.target.name.value)}).then(r => r.text()).then(t => { o.textContent = t; });"
                      " };</script>") if scripted else ""
                self._send("<html><body><form method=post action=/book><input name=name>"
                           "<button>Book</button></form><div id=o></div>" + js + "</body></html>")

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n).decode()
            time.sleep(delay)  # a slow booking system: the booking is made, the answer comes late
            entries.append(body.split("=", 1)[1].replace("+", " "))
            try:
                self._send("<html><body>Booked.</body></html>")
            except OSError:
                pass

    return _serve(Site)


@pytest.mark.parametrize(("scripted", "delay"), [(False, SLOW_POST_S), (True, 9)], ids=["form-post-34s", "fetch-9s"])
def test_a_form_whose_answer_outlasts_the_guard_proxy_is_unknown_not_failed(env, scripted, delay):
    """The booking site takes 34 s to answer its form (it books, then answers). The guard proxy gives up on the
    upstream after 30 s and answers Chromium 403; op_submit reads whatever page is left and returns it as an ordinary
    result, the browser is closed, and verify_submit (run at once) finds no booking: the step fails as verify_failed,
    though the POST was sent and the booking lands seconds later (seen: the first step failed/verify_failed, the
    brain's replacement found it done). The same with a form a script sends with fetch() (no navigation): the render
    wait gives up on the pending fetch after RENDER_WAIT_S (6 s), so an API that answers in 9 s is enough. A form whose
    answer never came must be an unknown outcome, looked up, never FAILED: a brain that replans with another match or
    key books twice (GATE_BREAKS rows 220, 222)."""
    world = env["world"]
    entries: list[str] = []
    srv, site = _slow_booking_site(entries, delay, scripted)
    text = (f"Book a table for Ann Lee on the booking page of {site} (the bookings are listed at {site}/bookings). "
            f"The order API at {world.api} is described at {world.api}/docs.")
    task = {"key": "book", "title": "book the table", "capability": "browser_submit_form",
            "args": {"url": f"{site}/", "fields": {"name": "Ann Lee"}, "listing_url": f"{site}/bookings",
                     "match": ["Ann Lee"]},
            "done_check": _docs(world), "depends_on": []}
    sent = {"n": 0}

    def reply(req):
        if req["kind"] == "plan":
            return {"objective_check": _docs(world), "tasks": [task]}
        if (req.get("trigger") or {}).get("type") == "task_failed" and sent["n"] < 1:
            sent["n"] += 1
            return {"tasks": [task], "drop": []}
        return {"tasks": [], "drop": []}

    try:
        mid, _ = _run(env, text, _Planner(reply))
        time.sleep(delay + 3)  # let every booking that was sent land
        conn = sqlite3.connect(f"{env['base']}/cs.db")
        conn.row_factory = sqlite3.Row
        steps = [dict(r) for r in conn.execute(
            "SELECT capability, state, error FROM mission_steps WHERE mission_id=? ORDER BY rowid", (mid,))]
        conn.close()
    finally:
        srv.shutdown()
        srv.server_close()
    forms = [s for s in steps if s["capability"] == "browser_submit_form"]
    assert len(entries) <= 1, f"the table was booked {len(entries)} times; form steps: {forms}"
    assert not any(s["state"] == "failed" and "verify" in (s["error"] or "") for s in forms) or not entries, (
        f"a form whose answer never came was recorded as failed, yet the booking exists: {forms}")


def _session_booking_site(bookings):
    """A booking site that keeps a visitor's bookings in their session (a cookie set on the first page): the
    listing at /bookings shows the bookings of this visitor, as "my reservations" pages do. Every booking is kept."""
    import http.cookies
    import itertools

    ids = itertools.count(1)

    class Site(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _sid(self):
            jar = http.cookies.SimpleCookie(self.headers.get("Cookie") or "")
            return jar["sid"].value if "sid" in jar else None

        def _send(self, body, sid=None):
            data = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            if sid:
                self.send_header("Set-Cookie", f"sid={sid}; Path=/; HttpOnly")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            sid = self._sid()
            new = None if sid else f"s{next(ids)}"
            sid = sid or new
            if self.path.startswith("/bookings"):
                mine = [b["name"] for b in bookings if b["sid"] == sid]
                self._send("<html><body><h1>My reservations</h1>" + "".join(f"<p>{m}</p>" for m in mine)
                           + "</body></html>", new)
            else:
                self._send("<html><body><form method=post action=/book><input name=name>"
                           "<button>Book</button></form></body></html>", new)

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n).decode()
            bookings.append({"sid": self._sid(), "name": body.split("=", 1)[1].replace("+", " ")})
            self._send("<html><body>Booked. See your reservations.</body></html>")

    return _serve(Site)


def test_a_booking_listed_in_the_visitor_s_session_is_not_reported_as_not_done(env):
    """Round 3 closes the browser after every operation and keeps no cookies, so the listing that verifies a form is
    read as a new visitor. On a site whose reservations page shows the visitor's own bookings (a session cookie), the
    booking is made, verify_submit sees an empty page and fails it as verify_failed, the brain's replacement is refused,
    and the mission fails with a report that says the booking was not done, while the site holds it (a brain that
    words the replacement differently books it again, GATE_BREAKS rows 220, 222). Before round 3 the one browser kept
    its cookies across operations."""
    world = env["world"]
    bookings: list[dict] = []
    srv, site = _session_booking_site(bookings)
    text = (f"Book a table for Ann Lee on the booking page of {site} (your reservations are listed at "
            f"{site}/bookings). The order API at {world.api} is described at {world.api}/docs.")
    task = {"key": "book", "title": "book the table", "capability": "browser_submit_form",
            "args": {"url": f"{site}/", "fields": {"name": "Ann Lee"}, "listing_url": f"{site}/bookings",
                     "match": ["Ann Lee"]},
            "done_check": _docs(world), "depends_on": []}
    replans = {"n": 0}

    def reply(req):
        if req["kind"] == "plan":
            return {"objective_check": _docs(world), "tasks": [task]}
        if (req.get("trigger") or {}).get("type") == "task_failed" and replans["n"] < 2:
            replans["n"] += 1
            return {"tasks": [task], "drop": []}
        return {"tasks": [], "drop": []}

    try:
        mid, _ = _run(env, text, _Planner(reply))
        conn = sqlite3.connect(f"{env['base']}/cs.db")
        conn.row_factory = sqlite3.Row
        forms = [dict(r) for r in conn.execute(
            "SELECT state, error FROM mission_steps WHERE mission_id=? AND capability='browser_submit_form' "
            "ORDER BY rowid", (mid,))]
        mission = dict(conn.execute("SELECT * FROM missions WHERE id=?", (mid,)).fetchone())
        conn.close()
    finally:
        srv.shutdown()
        srv.server_close()
    assert len(bookings) <= 1, f"the table was booked {len(bookings)} times; form steps: {forms}"
    failed = [f for f in forms if f["state"] == "failed" and "verify_failed" in (f["error"] or "")]
    assert not (bookings and failed), (
        f"the table is booked ({bookings}) but its form step failed as verify_failed and the mission says "
        f"{mission['state']}: {str(mission['report'])[:300]}")


def test_keep_in_group_js_ships_with_the_package():
    """The driver is started with NODE_OPTIONS=--require tanishi/browser/keep_in_group.js, but package-data does not
    list it: a wheel (non-editable) install has no such file, Node refuses to start and no browser operation works."""
    import fnmatch
    import tomllib

    root = Path(__file__).resolve().parents[2]
    data = tomllib.loads((root / "pyproject.toml").read_text())["tool"]["setuptools"].get("package-data", {})
    globs = list(data.get("tanishi.browser", [])) + list(data.get("*", [])) + list(data.get("", []))
    assert any(fnmatch.fnmatch("keep_in_group.js", g) for g in globs), f"package-data for tanishi.browser: {globs}"
