"""F17 breaker, round five (breaker round three): against the guard proxy, the per-operation browser and the render
wait of agent/land/sprint-12 (0ec7519). Real Chromium (skips without it); the world and the stand-in Warden are
tests/missions/f17_fakes.py plus small sites here, all on 127.0.0.1 and a private socket. The plan brain is a scripted
in-process planner: no real `claude`, no model, no paid API. HOME, TANISHI_HOME, the Core State and the workspace are
temp, and the guard client's socket is pinned to the stand-in, so the live Warden is never reached."""
import asyncio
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


def _slow_booking_site(entries, delay):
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
                self._send("<html><body><form method=post action=/book><input name=name>"
                           "<button>Book</button></form></body></html>")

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


def test_a_form_whose_answer_outlasts_the_guard_proxy_is_unknown_not_failed(env):
    """The booking site takes 34 s to answer its form (it books, then answers). The guard proxy gives up on the
    upstream after 30 s and answers Chromium 403; op_submit reads whatever page is left and returns it as an ordinary
    result, the browser is closed, and verify_submit (run at once) finds no booking: the step fails as verify_failed,
    though the POST was sent and the booking lands seconds later (seen: the first step failed/verify_failed, the
    brain's replacement found it done). A form whose answer never came must be an unknown outcome, looked up, never
    FAILED: a brain that replans with another match or key books twice (GATE_BREAKS rows 220, 222)."""
    world = env["world"]
    entries: list[str] = []
    srv, site = _slow_booking_site(entries, SLOW_POST_S)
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
        time.sleep(SLOW_POST_S + 3)  # let every booking that was sent land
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
