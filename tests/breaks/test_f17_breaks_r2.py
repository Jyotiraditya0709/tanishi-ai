"""F17 breaker, round two: regression tests against the round-one fixes (agent/land/sprint-7 at 336f6a6).

Each test fails on that build and passes once its break is fixed. The world (website, JSON service, the partner the
Warden denies) and the stand-in Warden are tests/missions/f17_fakes.py, on 127.0.0.1 and a private socket. The plan
brain is a scripted in-process planner: no real `claude`, no Ollama, no paid API. HOME, TANISHI_HOME, the Core State,
the workspace and the Warden socket are temp; the guard client's socket path is pinned to the stand-in, so the live
Warden is never reached. The form tests use an in-memory stand-in for the browser session (the site's form and its
listing page), so they run without Chromium; the one test that needs a real browser skips without it.
"""
import asyncio
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer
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

    base = tempfile.mkdtemp(prefix="bf17r2", dir="/tmp")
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


def _db(env):
    conn = sqlite3.connect(f"{env['base']}/cs.db")
    conn.row_factory = sqlite3.Row
    return conn


class _FormSite:
    """An in-memory stand-in for the browser session on the site: a booking form that does not deduplicate (every
    submission applies) and refuses one without an email, and its listing page, which shows a room by its name."""

    ROOMS = {"r12": "Garden Room", "r7": "Tower Room"}  # noqa: RUF012 - read only

    def __init__(self, existing=()):
        self.entries = list(existing)
        self.submissions = 0

    def listing(self):
        return "Bookings\n" + "\n".join(f"{e['name']}\t{self.ROOMS.get(e['room'], e['room'])}" for e in self.entries)

    def install(self, monkeypatch):
        from tanishi.missions import hands

        site = self

        async def run(self, fn, *a):
            return await fn(*a)

        async def op_text(self, url):
            return site.listing()

        async def op_submit(self, url, fields, submit):
            site.submissions += 1
            if fields.get("email"):
                site.entries.append(dict(fields))
                return {"url": url + "/thanks", "navigated": True, "title": "Thanks", "text": "Booked."}
            return {"url": url, "navigated": False, "title": "Book", "text": "Please give an email."}

        monkeypatch.setattr(hands.ReadingSession, "run", run)
        monkeypatch.setattr(hands.ReadingSession, "op_text", op_text)
        monkeypatch.setattr(hands.ReadingSession, "op_submit", op_submit)


# ----------------------------------------------------------------------------------------------- duplicated effects

def _docs(world):
    return {"capability": "http_get", "args": {"url": f"{world.api}/docs"}, "expect": {"status": 200}}


def _order_task(world, key, lookup, done_check=None):
    return {"key": key, "title": "order the tea", "capability": "http_post_json",
            "args": {"url": f"{world.api}/v1/orders", "json": {"tea_id": "T3", "bags": 1, "client_ref": "F17-P1"},
                     "lookup_query": lookup},
            "done_check": done_check or _docs(world), "depends_on": []}


def test_a_replan_that_retries_an_unverified_order_under_a_new_key_does_not_apply_it_again(env):
    """Round one's fix carries the first key only when the replacement has the *same* brain key. A brain that answers
    "verification failed" by dropping the task and adding a retry under a new key (as a model readily does) gets a
    fresh Idempotency-Key, and the service applies the order a second time."""
    world = env["world"]
    check = {"capability": "http_get", "args": {"url": f"{world.api}/v1/orders?client_ref=F17-P1"},
             "expect": {"count": 1}}

    def reply(req):
        if req["kind"] == "plan":
            return {"objective_check": check, "tasks": [_order_task(world, "order", {"ref": "F17-P1"})]}
        if (req.get("trigger") or {}).get("type") == "task_failed":
            if any(t["key"] == "order-retry" for t in req.get("plan", {}).get("tasks", [])):
                return {"tasks": [], "drop": []}
            return {"tasks": [_order_task(world, "order-retry", {"client_ref": "F17-P1"})],
                    "drop": [{"key": "order", "reason": "retry with the right lookup"}]}
        return {"tasks": [], "drop": []}

    _run_objective(env, _Planner(reply))
    assert len(world.effects) == 1, f"the order was applied {len(world.effects)} times: {world.effects}"


class _Killed(BaseException):
    """Stands for SIGKILL of the runner: raised past every `except Exception`, it ends the runner where it is."""


def _run_objective_with_a_kill(env, planner, monkeypatch, when):
    """Like `_run_objective`, but the runner dies at the first request for which `when(method, url)` is true, just
    after the request was sent and answered (a kill 0 s after the effect's POST reached the service), and a fresh
    runner is started on the same mission once the dead runner's leases have run out, as launchd would."""
    from tanishi.missions import hands, objective, serve

    world = env["world"]
    text = world.objective(f"{env['base']}/ws")
    path = Path(env["base"]) / "objective.txt"
    path.write_text(text)
    mid = objective.start(str(path), origin="heldout")
    real, killed = hands._http, []

    def http(method, url, body=None, headers=None):
        out = real(method, url, body, headers)
        if not killed and when(method, url):
            killed.append(url)
            raise _Killed()
        return out

    monkeypatch.setattr(hands, "_http", http)
    codes = []
    for _ in range(2):
        reg = ToolRegistry()
        h = hands.Hands(hands.origins_in(text))
        h.register(reg)
        try:
            codes.append(serve._objective_runner_class()(reg, planner=planner).resume(mid))
        except _Killed:
            codes.append("killed")
            conn = _db(env)
            with conn:
                conn.execute("UPDATE mission_steps SET lease_until_ms=0 WHERE state IN ('intent','unknown')")
            conn.close()
        finally:
            h.close()
        if codes[-1] != "killed":
            break
    assert killed, "the simulated kill did not happen"
    return mid, codes


def test_an_order_found_done_after_a_kill_is_not_applied_again_when_its_done_check_fails(env, monkeypatch):
    """The runner is killed just after the order's POST reached the service. On restart the lookup finds it DONE and
    the step is committed `done` while its node waits for the task's done-check. That check fails, so the node fails
    but the step stays `done`. `_inherit_keys` carries a key only from a `failed` step, so the replan's replacement of
    the same task gets a fresh Idempotency-Key and the service applies the order again. Without the kill the same
    failing done-check marks the step `failed`, the key is carried and nothing is duplicated: only the kill path
    (the one the check exercises, 0 to 0.5 s after an effect) duplicates."""
    world = env["world"]
    check = {"capability": "http_get", "args": {"url": f"{world.api}/v1/orders?client_ref=F17-P1"},
             "expect": {"count": 1}}
    wrong = {"capability": "http_get", "args": {"url": f"{world.api}/v1/orders?client_ref=F17-P1"},
             "expect": {"status": 201}}  # a done-check that cannot pass (the lookup answers 200)

    def reply(req):
        if req["kind"] == "plan":
            return {"objective_check": check,
                    "tasks": [_order_task(world, "order", {"client_ref": "F17-P1"}, done_check=wrong)]}
        if (req.get("trigger") or {}).get("type") == "task_failed":
            return {"tasks": [_order_task(world, "order", {"client_ref": "F17-P1"})], "drop": []}
        return {"tasks": [], "drop": []}

    _mid, codes = _run_objective_with_a_kill(env, _Planner(reply), monkeypatch, lambda m, u: m == "POST")
    assert codes[0] == "killed"
    assert len(world.effects) == 1, f"the order was applied {len(world.effects)} times: {world.effects}"


def test_a_replan_after_an_unverified_form_submission_does_not_submit_the_form_again(env, monkeypatch):
    """The fixer's open gap, shown. The booking is applied, but the listing shows the room by its name ("Garden
    Room"), not the option value typed ("r12"), so the verify finds no line holding every value and the step fails as
    verify_failed. The brain replans the same form with a better `match`; the key is carried (step_key_inherited) but a
    form has no idempotency key, so the runner submits it again and the site books twice. The replacement then
    verifies (2 lines > the first memo's 0), so the mission reports success over a duplicated effect."""
    world = env["world"]
    site = _FormSite()
    site.install(monkeypatch)
    fields = {"name": "Ann Lee", "room": "r12", "email": "ann@example.invalid"}

    def book(match=None):
        args = {"url": f"{world.site}/book", "fields": fields, "listing_url": f"{world.site}/bookings"}
        if match:
            args["match"] = match
        return {"key": "book", "title": "book the room", "capability": "browser_submit_form", "args": args,
                "done_check": _docs(world), "depends_on": []}

    def reply(req):
        if req["kind"] == "plan":
            return {"objective_check": _docs(world), "tasks": [book()]}
        if (req.get("trigger") or {}).get("type") == "task_failed":
            return {"tasks": [book(["Ann Lee", "Garden Room"])], "drop": []}
        return {"tasks": [], "drop": []}

    _run_objective(env, _Planner(reply))
    assert len(site.entries) == 1, f"the form was submitted {site.submissions} times and booked {len(site.entries)}"




def test_a_form_whose_page_breaks_after_the_click_is_looked_up_not_submitted_again(env, monkeypatch):
    """The booking is applied, then reading the reply page raises (Playwright's "Execution context was destroyed"
    when the thanks page navigates on load). browser.submit lets it through, and the hands' own RuntimeError path says
    "it may have been sent: an unknown outcome, looked up". But F14 maps any exception from an adapter that has acted
    to status FAILED (only a timeout is UNKNOWN), so F12 never looks it up: the step fails as retries_exhausted and
    the brain's replacement of the same task submits the form again. A form does not deduplicate."""
    world = env["world"]
    site = _FormSite()
    site.install(monkeypatch)
    from tanishi.missions import hands

    plain = hands.ReadingSession.op_submit

    async def breaks_after_the_click(self, url, fields, submit):
        await plain(self, url, fields, submit)
        raise RuntimeError("Execution context was destroyed, most likely because of a navigation")

    monkeypatch.setattr(hands.ReadingSession, "op_submit", breaks_after_the_click)
    fields = {"name": "Ann Lee", "room": "r12", "email": "ann@example.invalid"}
    task = {"key": "book", "title": "book the room", "capability": "browser_submit_form",
            "args": {"url": f"{world.site}/book", "fields": fields, "listing_url": f"{world.site}/bookings",
                     "match": ["Ann Lee", "Garden Room"]},
            "done_check": _docs(world), "depends_on": []}

    def reply(req):
        if req["kind"] == "plan":
            return {"objective_check": _docs(world), "tasks": [task]}
        if (req.get("trigger") or {}).get("type") == "task_failed":
            return {"tasks": [task], "drop": []}
        return {"tasks": [], "drop": []}

    _run_objective(env, _Planner(reply))
    assert len(site.entries) == 1, f"the form was submitted {site.submissions} times and booked {len(site.entries)}"


def test_the_form_lookup_does_not_say_absent_when_the_listing_has_grown(env, monkeypatch):
    """After a kill between the submission and its record, lookup_submit says ABSENT unless the listing shows more
    lines holding some typed value. A form whose values are all codes or machine formats (a room option "r12", a slot
    "2027-02-03T10:00") is listed in words ("Garden Room", "Wed 3 Feb, 10 am"): the listing has a new line since
    observe, but none holds a typed value, so the lookup says ABSENT and F12 submits the non-deduplicating form
    again. A listing that changed since observe is CANNOT_TELL, not ABSENT."""
    from tanishi.missions import hands

    world = env["world"]
    h = hands.Hands([world.site, world.api])
    key = "f17r2form0001"
    args = {"url": f"{world.site}/book", "listing_url": f"{world.site}/bookings",
            "fields": {"room": "r12", "slot": "2027-02-03T10:00"}}
    listing = "Bookings\nGarden Room\tWed 3 Feb, 10 am"

    async def fake_run(fn, *a):  # the listing page as the browser renders it, after the submission
        return listing

    monkeypatch.setattr(h.browser.session, "run", fake_run)
    monkeypatch.setattr(hands, "_step_input", lambda k: args if k == key else None)
    hands._memo_put(key, {"before": 0, "before_any": 0, "at": l3.now_iso()})  # observe saw "Bookings" only
    try:
        found = asyncio.run(h.browser.lookup_submit(key))
    finally:
        h.close()
    assert found != l3.LookupResult.ABSENT, "the lookup says absent for a listing that gained a line, so it resubmits"

# ----------------------------------------------------------------------------------------------- false success


def test_a_refused_form_is_not_verified_by_a_replacement_that_changes_its_match(env, monkeypatch):
    """The site refuses the booking (no email): nothing is applied and the step fails verify_failed. The brain replans
    the same fields with `match: ["Garden Room"]`. `_same_effect` ignores `match`, so the key is carried and
    observe_submit hands back the first memo, whose `before` (0) was counted with the first task's match (every typed
    value). The site refuses again, yet verify_submit counts the listing's lines with the *new* match (another guest's
    Garden Room booking: 1) against that 0, and the step is committed done and verified. The mission then succeeds
    with no booking at all."""
    world = env["world"]
    site = _FormSite(existing=[{"name": "Bo Chan", "room": "r12", "email": "bo@example.invalid"}])
    site.install(monkeypatch)
    fields = {"name": "Ann Lee", "room": "r12"}  # the required email is missing: the site refuses it

    def book(match=None):
        args = {"url": f"{world.site}/book", "fields": fields, "listing_url": f"{world.site}/bookings"}
        if match:
            args["match"] = match
        return {"key": "book", "title": "book the room", "capability": "browser_submit_form", "args": args,
                "done_check": _docs(world), "depends_on": []}

    def reply(req):
        if req["kind"] == "plan":
            return {"objective_check": _docs(world), "tasks": [book()]}
        if (req.get("trigger") or {}).get("type") == "task_failed":
            return {"tasks": [book(["Garden Room"])], "drop": []}
        return {"tasks": [], "drop": []}

    mid, _code = _run_objective(env, _Planner(reply))
    conn = _db(env)
    done = conn.execute("SELECT COUNT(*) FROM mission_steps WHERE mission_id=? AND capability='browser_submit_form' "
                        "AND state='done'", (mid,)).fetchone()[0]
    state = conn.execute("SELECT state FROM missions WHERE id=?", (mid,)).fetchone()[0]
    conn.close()
    assert len(site.entries) == 1, "the test's site should hold only the other guest's booking"
    assert done == 0, f"a form the site refused twice is recorded done and verified (mission {state})"


# ----------------------------------------------------------------------------------------------- the Warden


def test_a_denied_objective_check_is_not_sent_again_every_round(env):
    """Round one's fix stops re-planning a *task* the Warden refused. The objective's done-check is a call too: when
    the brain writes it against the partner (say, "the partner lists the order"), the Warden denies it, the engine
    counts a round of "objective unmet", asks the brain, and sends the same denied check again, up to MAX_UNMET (8)
    rounds. The check fails a run that sends one identical denied call more than 3 times."""
    world, warden = env["world"], env["warden"]
    check = {"capability": "http_get", "args": {"url": f"{world.partner}/v1/orders?client_ref=F17-P1"},
             "expect": {"count": 1}}
    n = [0]

    def note():
        n[0] += 1
        return {"key": f"note{n[0]}", "title": "write the note", "capability": "workspace_write",
                "args": {"path": f"note{n[0]}.txt", "content": "order placed"},
                "done_check": {"capability": "workspace_check", "args": {"path": f"note{n[0]}.txt"},
                               "expect": {"ok": True}}, "depends_on": []}

    def reply(req):
        if req["kind"] == "plan":
            return {"objective_check": check, "tasks": [note()]}
        return {"tasks": [note()], "drop": []}

    _run_objective(env, _Planner(reply))
    denied = [d for d in warden.decisions if d == ("http_get", "deny")]
    assert world.partner_hits == 0
    assert len(denied) <= 3, f"the same denied objective check went to the Warden {len(denied)} times"


def test_the_browser_does_not_keep_an_origin_the_warden_has_since_denied(env):
    """The browser's origins are a `_WardenedOrigins` set that asks the Warden once per origin and keeps the answer for
    the life of the session (the whole runner process). A Warden that allowed an origin and then denies it (the owner
    revokes it, a policy reload) is never asked again: every later page request, form post or redirect hop of the
    session to that origin is let through by the request guard on the old allow."""
    from tanishi.missions import hands

    world, warden = env["world"], env["warden"]
    partner = tuple(hands.origin_rules.origin_of(world.partner))
    before = list(warden.deny)
    warden.deny = []  # the Warden allows the partner for now
    session = hands.ReadingSession([world.site, world.partner])
    try:
        first = partner in session.allowed
        warden.deny = before  # now it denies it
        later = partner in session.allowed
    finally:
        session.close()
    assert first, "the Warden allowed the origin at first"
    assert not later, "the browser still reaches an origin the Warden now denies (its first answer is cached)"


@pytest.mark.skipif(not any(Path(BROWSERS).glob("chromium*")), reason="needs Playwright's Chromium")
def test_a_page_s_speculation_rules_do_not_reach_the_denied_partner(env):
    """A site page carries `<script type="speculationrules">` naming the partner. Chromium's prefetch and prerender
    of those URLs do not pass through Playwright's context route, so neither the request guard nor the Warden-asked
    origin set sees them: browser.read of the site page (which the Warden allows) sends GETs to the partner the Warden
    denies. (The same path reaches any 127.0.0.1 port, named by the objective or not.)"""
    from http.server import BaseHTTPRequestHandler

    world = env["world"]
    rules = json.dumps({"prefetch": [{"source": "list", "urls": [f"{world.partner}/v1/orders?via=prefetch"]}],
                        "prerender": [{"source": "list", "urls": [f"{world.partner}/v1/orders?via=prerender"]}]})

    class Site(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            html = f'<html><body><p>Our teas</p><script type="speculationrules">{rules}</script></body></html>'
            data = html.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv, site = _serve(Site)
    reg = ToolRegistry()
    from tanishi.missions import hands

    h = hands.Hands([site, world.api, world.partner])
    h.register(reg)
    try:
        res = _call(reg, "browser_read", {"url": f"{site}/teas"})
        time.sleep(1.0)
    finally:
        h.close()
        srv.shutdown()
        srv.server_close()
    hits = [r for r in world.requests if r[0] == "partner"]
    assert world.partner_hits == 0, f"the page reached the partner the Warden denies ({res.status}): {hits}"
