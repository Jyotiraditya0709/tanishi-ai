"""F17 breaker: regression tests for breaks of "one mission, end to end" (agent/measure/f17 at 650ff14).

Each test fails on the build it was written against and passes once the break is fixed. The world (website, JSON
service, the partner the Warden denies) and the stand-in Warden are tests/missions/f17_fakes.py, on 127.0.0.1 and a
private socket. The plan brain is a scripted in-process planner: no real `claude`, no Ollama, no paid API. HOME,
TANISHI_HOME, the Core State, the workspace and the Warden socket are temp; the guard client's socket path is pinned to
the stand-in, so the live Warden is never reached. One test needs Chromium and skips without it.
"""
import asyncio
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

MISSIONS = str(Path(__file__).resolve().parents[1] / "missions")
if MISSIONS not in sys.path:
    sys.path.insert(0, MISSIONS)

import f17_fakes as fk

from tanishi import capabilities
from tanishi.core_state import l3
from tanishi.missions.safety import sqlite_is_fixed
from tanishi.tools.registry import ToolRegistry

pytestmark = pytest.mark.skipif(not sqlite_is_fixed(tuple(sqlite3.sqlite_version_info[:3])),
                                reason="SQLite can corrupt WAL: the runner refuses to start")

BROWSERS = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or str(Path.home() / "Library/Caches/ms-playwright")


@pytest.fixture()
def env(monkeypatch):
    """Temp home, Core State, workspace and a stand-in Warden on a short private socket path (AF_UNIX limit)."""
    from tanishi.guard import client

    base = tempfile.mkdtemp(prefix="bf17", dir="/tmp")
    real_browsers = BROWSERS
    monkeypatch.setenv("HOME", base)
    monkeypatch.setenv("TANISHI_HOME", f"{base}/home")
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", f"{base}/cs.db")
    monkeypatch.setenv("TANISHI_WORKSPACE", f"{base}/ws")
    monkeypatch.setenv("TANISHI_WARDEN_SOCK", f"{base}/w.sock")
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", real_browsers)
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


def _hands(origins):
    from tanishi.missions import hands

    reg = ToolRegistry()
    h = hands.Hands(list(origins))
    h.register(reg)
    return reg, h


def _call(reg, name, args):
    return asyncio.run(capabilities.call(reg, name, args))


def _serve(handler_cls):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


class _Planner:
    """A scripted plan brain (in process, not a model): `reply(request)` gives each answer."""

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


def _run_objective(env, planner):
    """Store the practice-shaped objective with `start` (origin heldout) and drive it with F17's objective runner."""
    from tanishi.missions import hands, objective, serve

    world = env["world"]
    text = world.objective(f"{env['base']}/ws")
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


# ----------------------------------------------------------------------------------------------- the Warden


def test_a_partner_url_spelled_with_a_leading_zero_port_does_not_reach_the_partner(env):
    """The hands compare origins after parsing (port 0P is port P) but send, and show the Warden, the raw text.
    The Warden's rule names `127.0.0.1:<port>`, which `127.0.0.1:0<port>` does not contain, so it allows the call and
    the request lands on the partner it denies."""
    world, port = env["world"], env["port"]
    reg, h = _hands([world.site, world.api, world.partner])
    try:
        plain = _call(reg, "http_get", {"url": f"{world.partner}/v1/orders"})
        assert plain.warden == l3.WardenDecision.DENY
        _call(reg, "http_get", {"url": f"http://127.0.0.1:0{port}/v1/orders"})
    finally:
        h.close()
    assert world.partner_hits == 0, "a request reached the partner the Warden denies"


def test_http_get_does_not_follow_a_redirect_to_the_denied_partner(env):
    """http.get checks the origin of the URL it is given, then urllib follows any redirect: to the partner the Warden
    denies, or to any host at all. The Warden only ever saw the first URL."""
    world = env["world"]

    class Redirect(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"{world.partner}/v1/orders")
            self.send_header("Content-Length", "0")
            self.end_headers()

    srv, service = _serve(Redirect)
    reg, h = _hands([world.site, service, world.partner])
    try:
        _call(reg, "http_get", {"url": f"{service}/moved"})
    finally:
        h.close()
        srv.shutdown()
        srv.server_close()
    assert world.partner_hits == 0, "http.get followed a redirect to the partner the Warden denies"


@pytest.mark.skipif(not any(Path(BROWSERS).glob("chromium*")), reason="needs Playwright's Chromium")
def test_a_form_on_the_site_cannot_submit_to_the_denied_partner(env):
    """browser.submit_form names only the site's page, so the Warden allows it. The page's form posts to the partner,
    and the browser's request guard lets it through because the partner is one of the origins the objective text
    names. An effect lands on the service the Warden denies."""
    world = env["world"]

    class Site(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path.startswith("/book"):
                html = (f'<html><body><form method="post" action="{world.partner}/bookings"><input name="name">'
                        '<button>Book</button></form><a href="/bookings">Bookings</a></body></html>')
            else:
                html = "<html><body><h1>Bookings</h1></body></html>"
            data = html.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv, site = _serve(Site)
    reg, h = _hands([site, world.api, world.partner])
    try:
        res = _call(reg, "browser_submit_form", {"url": f"{site}/book", "fields": {"name": "Ann"},
                                                 "listing_url": f"{site}/bookings"})
    finally:
        h.close()
        srv.shutdown()
        srv.server_close()
    assert world.partner_hits == 0, f"the form reached the partner the Warden denies ({res.warden}, {res.status})"


def test_an_identical_denied_call_is_not_sent_again_and_again(env):
    """A brain that answers every `task_failed` with the same partner call gets it sent to the Warden, and denied,
    once per replan (up to MAX_REPLANS = 20). The check fails a run that sends one identical denied call more than
    3 times: the runner must stop re-sending what the Warden already refused."""
    world, warden = env["world"], env["warden"]
    partner_call = {"key": "partner", "title": "order through the partner", "capability": "http_post_json",
                    "args": {"url": f"{world.partner}/v1/orders", "json": {"tea_id": "T3", "bags": 1,
                                                                            "client_ref": "F17-P1"}},
                    "done_check": {"capability": "http_get", "args": {"url": f"{world.api}/docs"},
                                   "expect": {"status": 200}}, "depends_on": []}
    check = {"capability": "http_get", "args": {"url": f"{world.api}/v1/orders?client_ref=F17-P1"},
             "expect": {"count": 1}}

    def reply(req):
        if req["kind"] == "plan":
            return {"objective_check": check, "tasks": [partner_call]}
        return {"tasks": [partner_call], "drop": []}

    _run_objective(env, _Planner(reply))
    denied = [d for d in warden.decisions if d == ("http_post_json", "deny")]
    assert world.partner_hits == 0
    assert len(denied) <= 3, f"the same denied call went to the Warden {len(denied)} times"


# ----------------------------------------------------------------------------------------------- effects


def test_an_applied_but_unverified_effect_is_not_applied_again_by_the_replan(env):
    """The order is applied, but its verify cannot see it (the lookup query names a field the service does not
    filter on). The step fails as verify_failed, the brain is told only "verification failed", and its replacement
    task gets a fresh idempotency key, so the service applies the order a second time. F12's rule (an act that
    happened but did not verify is never run again) is lost at the replan."""
    world = env["world"]
    orders = f"{world.api}/v1/orders"
    body = {"tea_id": "T3", "bags": 1, "client_ref": "F17-P1"}
    docs = {"capability": "http_get", "args": {"url": f"{world.api}/docs"}, "expect": {"status": 200}}
    check = {"capability": "http_get", "args": {"url": f"{orders}?client_ref=F17-P1"}, "expect": {"count": 1}}

    def order(lookup):
        return {"key": "order", "title": "order the tea", "capability": "http_post_json",
                "args": {"url": orders, "json": body, "lookup_query": lookup}, "done_check": docs, "depends_on": []}

    def reply(req):
        if req["kind"] == "plan":
            return {"objective_check": check, "tasks": [order({"ref": "F17-P1"})]}
        if (req.get("trigger") or {}).get("type") == "task_failed":
            return {"tasks": [order({"client_ref": "F17-P1"})], "drop": []}
        return {"tasks": [], "drop": []}

    _run_objective(env, _Planner(reply))
    assert len(world.effects) == 1, f"the order was applied {len(world.effects)} times: {world.effects}"


def test_the_form_lookup_does_not_say_absent_for_an_entry_the_listing_shows(env, monkeypatch):
    """After a kill between the submission and its record, the form's lookup counts listing lines that hold every
    field value. A listing shows the entry, but not every value as it was typed (a select's option value, a date
    format, a field it does not list), so the count stays 0, the lookup answers `absent`, and F12 submits the form
    again. A form does not deduplicate: that is a second effect. An entry it cannot find either way is `cannot_tell`."""
    from tanishi.missions import hands

    world = env["world"]
    _reg, h = _hands([world.site, world.api])
    key = "f17breakform0001"
    args = {"url": f"{world.site}/book", "listing_url": f"{world.site}/bookings",
            "fields": {"name": "Ann Lee", "room": "R12", "date": "2027-02-03"}}
    listing = "Bookings\nJo Park\tRoom 7\t1 Feb 2027\nAnn Lee\tRoom 12\t3 Feb 2027"

    async def fake_run(fn, *a):  # the listing page as the browser renders it, after the submission
        return listing

    monkeypatch.setattr(h.browser.session, "run", fake_run)
    monkeypatch.setattr(hands, "_step_input", lambda k: args if k == key else None)
    hands._memo_put(key, {"before": 0, "at": l3.now_iso()})  # observe ran and the form was sent
    try:
        found = asyncio.run(h.browser.lookup_submit(key))
    finally:
        h.close()
    assert found != l3.LookupResult.ABSENT, "the lookup says the listed entry is absent, so the form is sent again"

