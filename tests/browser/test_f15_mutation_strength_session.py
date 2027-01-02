"""F15 strengthening: `tanishi.browser.session` with a fake Playwright. Nothing here starts a browser: the request
guard, the launch settings, the refs, the checks after an action and the closing are driven through fakes that record
what they were asked, so each documented boundary is pinned by a fast test."""
# ruff: noqa: RUF059
import asyncio
import os
import stat
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from tanishi.browser import session, snapshot
from tanishi.browser.session import BrowserSession, Failed, Refused

ORIGIN = "http://127.0.0.1:9"
RAW = '- heading "Order" [ref=e1]\n- button "Show details" [ref=e2]\n- textbox "Name" [ref=e3]'


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------------------------- fakes

class Loc:
    def __init__(self, page, ref):
        self.page, self.ref = page, ref

    async def click(self, timeout=None):
        self.page.log.append(("click", self.ref, timeout))
        if self.page.click_error:
            raise self.page.click_error
        self.page.after_click()

    async def fill(self, value, timeout=None):
        self.page.log.append(("fill", self.ref, value, timeout))
        if self.page.fill_error:
            raise self.page.fill_error
        self.page.field = self.page.transform(value)

    async def get_attribute(self, name, timeout=None):
        self.page.log.append(("attr", name, timeout))
        if self.page.attr_error:
            raise self.page.attr_error
        return self.page.type_attr

    async def input_value(self, timeout=None):
        self.page.log.append(("input_value", timeout))
        if self.page.input_error:
            raise self.page.input_error
        return self.page.field

    async def inner_text(self, timeout=None):
        self.page.log.append(("inner_text", self.ref, timeout))
        if self.ref == "body":
            if self.page.body_error:
                raise self.page.body_error
            return self.page.body
        return self.page.field


class Page:
    def __init__(self):
        self.url, self.closed, self.main_frame = ORIGIN + "/p", False, object()
        self.raw, self.title_text, self.body, self.field = RAW, "Order", "Hello", ""
        self.log, self.status = [], 200
        self.click_error = self.fill_error = self.attr_error = self.input_error = self.body_error = None
        self.snap_error = self.goto_error = None
        self.type_attr, self.after_click, self.transform = None, lambda: None, lambda v: v
        self.handlers, self.goto_url = {}, None

    def is_closed(self):
        return self.closed

    def on(self, event, cb):
        self.handlers[event] = cb

    async def aria_snapshot(self, mode=None, depth=None, timeout=None):
        self.log.append(("aria", mode, depth, timeout))
        if self.snap_error:
            raise self.snap_error
        return self.raw() if callable(self.raw) else self.raw

    async def title(self):
        return self.title_text

    def locator(self, sel):
        return Loc(self, "body" if sel == "body" else sel)

    def get_by_ref(self, ref):
        self.log.append(("get_by_ref", ref))
        return Loc(self, ref)

    async def goto(self, url, wait_until=None, timeout=None):
        self.log.append(("goto", url, wait_until, timeout))
        if self.goto_error:
            raise self.goto_error
        if url != "about:blank":
            self.url = self.goto_url or url
        return None if self.status is None else types.SimpleNamespace(status=self.status)


class Ctx:
    def __init__(self, page=None, pages=None):
        self.page = page or Page()
        self.pages = [self.page] if pages is None else pages
        self.log, self.handlers, self.closed, self.close_error = [], {}, False, None

    def set_default_timeout(self, ms):
        self.log.append(("timeout", ms))

    def set_default_navigation_timeout(self, ms):
        self.log.append(("nav_timeout", ms))

    async def add_init_script(self, script):
        self.log.append(("init", script))

    async def route(self, pattern, handler):
        self.log.append(("route", pattern, handler))

    async def route_web_socket(self, pattern, handler):
        self.log.append(("ws", pattern, handler))

    def on(self, event, cb):
        self.handlers[event] = cb

    async def new_page(self):
        self.log.append(("new_page",))
        self.pages.append(self.page)
        return self.page

    async def close(self):
        await asyncio.sleep(0)  # a real close waits on the browser: a cancel meant for the caller lands here
        self.closed = True
        if self.close_error:
            raise self.close_error


class PW:
    def __init__(self, ctx):
        self.ctx, self.stopped, self.launch, self.stop_error = ctx, False, None, None
        self.chromium = types.SimpleNamespace(launch_persistent_context=self._launch)

    async def _launch(self, path, **kw):
        self.launch = (path, kw)
        return self.ctx

    async def stop(self):
        await asyncio.sleep(0)
        self.stopped = True
        if self.stop_error:
            raise self.stop_error


@pytest.fixture
def clock(monkeypatch):
    """A fake clock: sleeping advances it and takes no time. `session.time` is replaced, not the time module."""
    state = {"now": 1000.0, "sleeps": []}
    real_sleep = asyncio.sleep

    async def sleep(d, *a):
        state["sleeps"].append(d)
        state["now"] += max(d, 0)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr(session, "time", types.SimpleNamespace(monotonic=lambda: state["now"], time=time.time))
    return state


@pytest.fixture
def sess(monkeypatch, clock):
    monkeypatch.setattr(session, "cloud_block_reason", lambda config=None: "")
    s = BrowserSession([ORIGIN])
    s._page, s._ctx = Page(), Ctx()
    yield s
    s.close()


def blocked(monkeypatch, reason="offline mode is on"):
    monkeypatch.setattr(session, "cloud_block_reason", lambda config=None: reason)


# ---------------------------------------------------------------------------------------------- errors, constants

def test_the_two_errors_carry_kind_and_evidence():
    r, f = Refused("no"), Failed("bad")
    assert (str(r), r.kind, str(f), f.kind, f.evidence) == ("no", "denied", "bad", "other", {})
    assert Refused("x", "not_found").kind == "not_found"
    e = Failed("x", "timeout", {"a": 1})
    assert (e.kind, e.evidence) == ("timeout", {"a": 1})
    assert session.Failed("y", evidence=None).evidence == {}


def test_the_documented_limits():
    assert (session.NAV_TIMEOUT_MS, session.ACT_TIMEOUT_MS, session.VERIFY_WAIT_S, session.SETTLE_S,
            session.MAX_REDIRECTS, session.WATCHDOG_S) == (15_000, 6_000, 4.0, 0.3, 10, 0.2)
    assert session.ENV_KEEP == ("HOME", "PATH", "TMPDIR", "LANG", "LC_ALL")
    assert session._REDIRECT == (301, 302, 303, 307, 308)
    assert "RTCPeerConnection" in session._NO_WEBRTC and "mediaDevices" in session._NO_WEBRTC


def test_a_new_session_knows_its_origins_and_nothing_else(clock):
    s = BrowserSession([ORIGIN, "bad", "HTTP://127.0.0.1:9/"])
    assert s.allowed == frozenset({("http", "127.0.0.1", 9)})
    assert (s._epoch, s._refs, s._refs_epoch, s.profile, s.closed_reason) == (0, {}, -1, None, "")
    assert (s._thread, s._loop, s._page, s._ctx, s._pw, s._watch) == (None, None, None, None, None, None)
    assert s in session._LIVE
    s.close()
    assert s not in session._LIVE


def test_the_browser_lives_in_a_browser_folder_of_the_tanishi_home(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "h"))
    assert session.browser_home() == tmp_path / "h" / "browser"


def test_allowed_text_lists_origins_sorted_or_says_none(clock):
    assert BrowserSession([])._allowed_text() == "(no origin is allowed)"
    assert BrowserSession(["https://b:2", "http://a:1", "http://a:1"])._allowed_text() == "http://a:1, https://b:2"


# ---------------------------------------------------------------------------------------------- the thread

def test_work_runs_on_the_browser_thread_one_at_a_time_and_a_cancelled_caller_does_not_stop_it(clock, monkeypatch):
    monkeypatch.undo()  # a real clock and real sleeps here: this is about threads
    s = BrowserSession([ORIGIN])
    seen = {"threads": [], "active": 0, "max": 0, "done": []}

    async def work(tag, delay):
        seen["threads"].append(threading.current_thread().name)
        seen["active"] += 1
        seen["max"] = max(seen["max"], seen["active"])
        await asyncio.sleep(delay)
        seen["active"] -= 1
        seen["done"].append(tag)
        return tag

    async def main():
        a = asyncio.ensure_future(s.run(work, "a", 0.05))
        b = asyncio.ensure_future(s.run(work, "b", 0.01))
        assert sorted([await a, await b]) == ["a", "b"]
        c = asyncio.ensure_future(s.run(work, "c", 0.15))
        await asyncio.sleep(0.05)
        c.cancel()
        with pytest.raises(asyncio.CancelledError):
            await c
        await asyncio.sleep(0.25)

    asyncio.run(main())
    assert set(seen["threads"]) == {"tanishi-browser"} and seen["max"] == 1
    assert seen["done"][:2] == ["a", "b"] and seen["done"][2] == "c"  # c finished although its caller was cancelled
    t = s._thread
    assert t.daemon is True and t.name == "tanishi-browser" and s._loop is not None
    s._start_thread()
    assert s._thread is t  # a second start changes nothing
    s.close()
    assert s._thread is None and s._loop is None and not t.is_alive()
    s.close()  # twice is fine


def test_close_tears_the_browser_down_on_its_own_thread(clock, monkeypatch):
    s = BrowserSession([ORIGIN])
    ctx, pw = Ctx(), PW(Ctx())
    s._ctx, s._page, s._pw = ctx, ctx.page, pw
    s._start_thread()
    s.close()
    assert ctx.closed and pw.stopped and s._ctx is None and s._page is None and s._pw is None
    assert s._refs == {} and s._refs_epoch == -1


# ---------------------------------------------------------------------------------------------- launch

@pytest.fixture
def playwright(monkeypatch):
    ctx = Ctx(pages=[])
    pw = PW(ctx)
    mod = types.ModuleType("playwright.async_api")
    mod.async_playwright = lambda: types.SimpleNamespace(start=lambda: _ret(pw))
    monkeypatch.setitem(sys.modules, "playwright.async_api", mod)
    if "playwright" not in sys.modules:
        monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    return pw


async def _ret(x):
    return x


def _launch(s):
    async def go():
        await s._ensure()
        await asyncio.sleep(0)
        await s._teardown()

    run(go())


def test_the_browser_launches_in_a_fresh_private_profile_with_a_short_environment(playwright, tmp_path, monkeypatch,
                                                                                    clock):
    monkeypatch.setattr(session, "cloud_block_reason", lambda config=None: "")
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    for k, v in {"HOME": "/h", "PATH": "/bin", "TMPDIR": "/t", "LANG": "C", "LC_ALL": "C", "ANTHROPIC_API_KEY": "s"}.items():
        monkeypatch.setenv(k, v)
    s = BrowserSession(["http://127.0.0.1:9", "http://localhost:3", "http://127.0.0.1:10"])
    s.closed_reason = "old reason"
    _launch(s)
    path, kw = playwright.launch
    base = tmp_path / "home" / "browser"
    assert Path(path).parent == base and Path(path).name.startswith("profile-") and len(Path(path).name) == 8 + 32
    assert s.profile == Path(path) and stat.S_IMODE(os.stat(path).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(base).st_mode) == 0o700
    assert kw["env"] == {"HOME": "/h", "PATH": "/bin", "TMPDIR": "/t", "LANG": "C", "LC_ALL": "C"}
    assert {k: kw[k] for k in ("headless", "chromium_sandbox", "accept_downloads", "service_workers", "locale")} == {
        "headless": True, "chromium_sandbox": True, "accept_downloads": False, "service_workers": "block",
        "locale": "en-US"}
    assert kw["viewport"] == {"width": 1280, "height": 900}
    assert "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1 , EXCLUDE localhost" in kw["args"]
    assert kw["args"] == [
        "--disable-background-networking", "--disable-sync", "--no-first-run", "--disable-extensions",
        "--disable-component-update", "--no-default-browser-check", "--disable-breakpad",
        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
        "--webrtc-ip-handling-policy=disable_non_proxied_udp",
        "--disable-features=WebRtcHideLocalIpsWithMdns,WebRTC-H264WithOpenH264FFmpeg",
        "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1 , EXCLUDE localhost"]
    assert not any("remote-debugging" in a for a in kw["args"])
    assert s.closed_reason == ""


def test_the_launch_sets_timeouts_scripts_routes_and_dialog_handlers(playwright, tmp_path, monkeypatch, clock):
    monkeypatch.setattr(session, "cloud_block_reason", lambda config=None: "")
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path))
    s = BrowserSession([ORIGIN])
    ctx = playwright.ctx

    async def go():
        await s._ensure()
        assert s._pw is playwright and s._ctx is ctx and s._page is ctx.page and s._watch is not None
        assert ("timeout", 6000) in ctx.log and ("nav_timeout", 15000) in ctx.log
        assert ("init", session._NO_WEBRTC) in ctx.log
        assert ("route", "**/*", s._route) in ctx.log and ("ws", "**/*", s._ws) in ctx.log
        assert ("new_page",) in ctx.log and set(ctx.handlers) == {"dialog", "page"}
        assert set(ctx.page.handlers) == {"dialog", "framenavigated"}
        # every dialog, wherever it opens, is dismissed and never accepted
        dialogs = []

        class D:
            async def dismiss(self):
                dialogs.append("dismiss")

            async def accept(self):
                dialogs.append("accept")

        ctx.handlers["dialog"](D())
        ctx.page.handlers["dialog"](D())
        later = Page()
        ctx.handlers["page"](later)
        later.handlers["dialog"](D())
        await asyncio.sleep(0.05)
        assert dialogs == ["dismiss"] * 3
        await s._teardown()

    run(go())


def test_the_launch_reuses_the_first_page_and_an_open_browser(playwright, tmp_path, monkeypatch, clock):
    monkeypatch.setattr(session, "cloud_block_reason", lambda config=None: "")
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path))
    first = Page()
    playwright.ctx.pages = [first]
    s = BrowserSession([ORIGIN])

    async def go():
        await s._ensure()
        assert s._page is first and ("new_page",) not in playwright.ctx.log
        before = playwright.launch
        await s._ensure()  # a live page: nothing is launched again
        assert playwright.launch is before
        first.closed = True
        playwright.launch = None
        await s._ensure()  # a closed page: the browser is torn down and started again
        assert playwright.launch is not None and playwright.ctx.closed
        await s._teardown()

    run(go())


def test_the_launch_is_refused_in_privacy_or_offline_mode_and_starts_nothing(playwright, tmp_path, monkeypatch, clock):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path))
    blocked(monkeypatch, "privacy mode is on")
    s = BrowserSession([ORIGIN])
    with pytest.raises(Refused, match=r"^Browser is unavailable: privacy mode is on\. Nothing was sent to the web\.$"):
        run(s._ensure())
    assert playwright.launch is None and not (tmp_path / "browser").exists()


def test_an_unreadable_mode_fails_closed(monkeypatch, clock):
    def boom(config=None):
        raise RuntimeError("cannot read")

    monkeypatch.setattr(session, "cloud_block_reason", boom)
    assert BrowserSession([ORIGIN])._blocked() == "privacy mode could not be read"
    monkeypatch.setattr(session, "cloud_block_reason", lambda config=None: "offline mode is on")
    assert BrowserSession([ORIGIN])._blocked() == "offline mode is on"


def test_old_profiles_of_ours_are_pruned_and_nothing_else(tmp_path):
    old, new = tmp_path / "profile-old", tmp_path / "profile-new"
    other, afile = tmp_path / "keepme", tmp_path / "profile-file"
    for d in (old, new, other):
        d.mkdir()
        (d / "f").write_text("x")
    afile.write_text("x")
    day = 86_400
    for p, age in ((old, day + 100), (other, 10 * day), (afile, 10 * day), (new, day - 100)):
        os.utime(p, (time.time() - age, time.time() - age))
    BrowserSession._prune(tmp_path)
    assert not old.exists() and new.exists() and other.exists() and afile.exists()


# ---------------------------------------------------------------------------------------------- the watchdog

def test_the_watchdog_closes_the_browser_when_offline_mode_goes_on(playwright, tmp_path, monkeypatch):
    """A real clock: the watchdog looks every 0.2 s, not at once and not much later."""
    state = {"reason": ""}
    monkeypatch.setattr(session, "cloud_block_reason", lambda config=None: state["reason"])
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path))
    s = BrowserSession([ORIGIN])

    async def go():
        await s._ensure()
        state["reason"] = "offline mode is on"
        await asyncio.sleep(0.08)
        assert s._ctx is not None and s.closed_reason == ""  # not looking yet: it sleeps 0.2 s between looks
        await asyncio.sleep(0.4)
        assert s._ctx is None and s._page is None and s.closed_reason == "offline mode is on"
        assert playwright.ctx.closed and playwright.stopped
        with pytest.raises(Refused, match="offline mode is on"):
            s._locate("e1v1")

    run(go())


def test_the_watchdog_stays_quiet_while_nothing_is_blocked(playwright, tmp_path, monkeypatch):
    monkeypatch.setattr(session, "cloud_block_reason", lambda config=None: "")
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path))
    s = BrowserSession([ORIGIN])

    async def go():
        await s._ensure()
        await asyncio.sleep(0.5)
        assert s._ctx is playwright.ctx and s.closed_reason == "" and not s._watch.done()
        await s._teardown()
        assert s._watch is None

    run(go())


def test_teardown_survives_a_browser_that_will_not_close_and_forgets_its_refs(clock):
    s = BrowserSession([ORIGIN])
    ctx, pw = Ctx(), PW(Ctx())
    ctx.close_error, pw.stop_error = RuntimeError("x"), RuntimeError("y")
    s._ctx, s._pw, s._page = ctx, pw, ctx.page
    s._refs, s._refs_epoch = {"e1": ("button", "A")}, 4
    run(s._teardown())
    assert ctx.closed and pw.stopped and (s._ctx, s._pw, s._page, s._watch) == (None, None, None, None)
    assert s._refs == {} and s._refs_epoch == -1
    run(s._teardown())  # nothing left: nothing happens


def test_teardown_gives_the_browser_five_seconds_to_close_and_five_to_stop(monkeypatch, clock):
    waits = []
    real = asyncio.wait_for

    async def spy(aw, timeout):
        waits.append(timeout)
        return await real(aw, timeout)

    monkeypatch.setattr(asyncio, "wait_for", spy)
    s = BrowserSession([ORIGIN])
    s._ctx, s._pw = Ctx(), PW(Ctx())
    run(s._teardown())
    assert waits == [5, 5]


def test_teardown_cancels_its_watchdog_unless_the_watchdog_is_the_caller(clock):
    s = BrowserSession([ORIGIN])

    async def go():
        w = asyncio.ensure_future(asyncio.sleep(10))
        s._watch = w
        await s._teardown()
        await asyncio.sleep(0)
        assert w.cancelled()
        w2 = asyncio.ensure_future(asyncio.sleep(0.05))
        s._watch = w2
        await s._teardown(from_watchdog=True)
        await asyncio.sleep(0)
        assert not w2.cancelled()

    run(go())


# ---------------------------------------------------------------------------------------------- the request guard

class Req:
    def __init__(self, url, page=None, nav=False):
        self.url, self.frame, self._nav = url, types.SimpleNamespace(page=page), nav

    def is_navigation_request(self):
        return self._nav


class Resp:
    def __init__(self, status=200, location=None):
        self.status, self.headers = status, ({"location": location} if location else {})


class Route:
    def __init__(self, req, chain):
        self.request, self.chain, self.aborted, self.fulfilled, self.fetches = req, list(chain), [], [], []
        self.fetch_error = self.abort_error = None

    async def fetch(self, **kw):
        self.fetches.append(kw)
        if self.fetch_error:
            raise self.fetch_error
        return self.chain.pop(0) if len(self.chain) > 1 else self.chain[0]

    async def abort(self, code):
        self.aborted.append(code)
        if self.abort_error:
            raise self.abort_error

    async def fulfill(self, **kw):
        self.fulfilled.append(kw)


def _route_of(s, url, chain=None, nav=False, page="main"):
    chain = chain or (Resp(),)
    return Route(Req(url, s._page if page == "main" else page, nav), chain)


def test_a_request_to_an_allowed_origin_from_the_page_is_fetched_once_and_passed_on(sess):
    resp = Resp(200)
    r = _route_of(sess, ORIGIN + "/a", (resp,))
    run(sess._route(r))
    assert r.fetches == [{"max_redirects": 0, "timeout": 15000}] and r.fulfilled == [{"response": resp}]
    assert r.aborted == []


@pytest.mark.parametrize("status", [200, 204, 299, 300, 304, 400, 404, 500])
def test_a_status_that_is_not_a_redirect_is_passed_on(sess, status):
    r = _route_of(sess, ORIGIN + "/a", (Resp(status, "/elsewhere"),))
    run(sess._route(r))
    assert len(r.fetches) == 1 and len(r.fulfilled) == 1 and r.aborted == []


def test_a_request_to_a_foreign_origin_is_aborted_before_it_is_sent(sess):
    for url in ("http://127.0.0.1:10/a", "http://localhost:9/a", "file:///etc/passwd", "data:text/html,x", "about:blank"):
        r = _route_of(sess, url)
        run(sess._route(r))
        assert r.aborted == ["blockedbyclient"] and r.fetches == [] and r.fulfilled == []


def test_a_request_from_a_popup_or_a_worker_is_aborted(sess):
    r = _route_of(sess, ORIGIN + "/a", page=object())
    run(sess._route(r))
    assert r.aborted == ["blockedbyclient"] and r.fetches == []
    r = Route(types.SimpleNamespace(url=ORIGIN + "/a", frame=None), (Resp(),))  # no frame: a worker
    run(sess._route(r))
    assert r.aborted == ["blockedbyclient"] and r.fetches == []
    r = _route_of(sess, ORIGIN + "/a")
    sess._page = None
    run(sess._route(r))
    assert r.aborted == ["blockedbyclient"]


def test_nothing_goes_out_in_privacy_or_offline_mode(sess, monkeypatch):
    blocked(monkeypatch)
    r = _route_of(sess, ORIGIN + "/a")
    run(sess._route(r))
    assert r.aborted == ["blockedbyclient"] and r.fetches == []


def test_a_redirect_to_a_foreign_origin_is_never_sent(sess):
    r = _route_of(sess, ORIGIN + "/a", (Resp(302, "http://127.0.0.1:10/steal"),))
    run(sess._route(r))
    assert r.aborted == ["blockedbyclient"] and len(r.fetches) == 1 and r.fulfilled == []


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_every_redirect_status_is_followed_hop_by_hop_inside_the_origin(sess, status):
    final = Resp(200)
    r = _route_of(sess, ORIGIN + "/a/b", (Resp(status, "../c"), final))
    run(sess._route(r))
    assert r.fetches == [{"max_redirects": 0, "timeout": 15000},
                         {"url": ORIGIN + "/c", "max_redirects": 0, "timeout": 15000}]
    assert r.fulfilled == [{"response": final}] and r.aborted == []


def test_a_navigation_redirect_is_handed_back_to_the_browser_so_the_next_hop_is_guarded_too(sess):
    r = _route_of(sess, ORIGIN + "/a", (Resp(302, ORIGIN + "/b?x=1&y=2"),), nav=True)
    run(sess._route(r))
    assert len(r.fetches) == 1 and r.aborted == []
    (f,) = r.fulfilled
    assert f == {"status": 200, "content_type": "text/html",
                 "body": '<!doctype html><meta http-equiv="refresh" content="0;url=' + ORIGIN + '/b?x=1&amp;y=2">'}


def test_a_navigation_redirect_to_a_foreign_origin_is_aborted_not_handed_back(sess):
    r = _route_of(sess, ORIGIN + "/a", (Resp(302, "http://127.0.0.1:10/"),), nav=True)
    run(sess._route(r))
    assert r.aborted == ["blockedbyclient"] and r.fulfilled == []


def test_ten_redirects_are_followed_and_the_eleventh_is_not(sess):
    loop = Resp(302, ORIGIN + "/again")
    r = _route_of(sess, ORIGIN + "/a", (loop,))
    run(sess._route(r))
    assert r.aborted == ["blockedbyclient"] and len(r.fetches) == 11 and r.fulfilled == []
    final = Resp(200)
    r = _route_of(sess, ORIGIN + "/a", tuple([Resp(302, ORIGIN + "/again")] * 10) + (final,))
    run(sess._route(r))
    assert r.fulfilled == [{"response": final}] and len(r.fetches) == 11 and r.aborted == []


def test_privacy_switched_on_in_the_middle_of_a_redirect_chain_stops_it(sess, monkeypatch):
    r = _route_of(sess, ORIGIN + "/a", (Resp(302, ORIGIN + "/b"), Resp(200)))
    real_fetch = r.fetch

    async def fetch(**kw):
        out = await real_fetch(**kw)
        blocked(monkeypatch)
        return out

    r.fetch = fetch
    run(sess._route(r))
    assert r.aborted == ["blockedbyclient"] and r.fulfilled == []


def test_a_fetch_that_fails_aborts_the_request_and_an_abort_that_fails_is_swallowed(sess):
    r = _route_of(sess, ORIGIN + "/a")
    r.fetch_error = OSError("down")
    run(sess._route(r))
    assert r.aborted == ["failed"] and r.fulfilled == []
    r = _route_of(sess, ORIGIN + "/a")
    r.fetch_error, r.abort_error = OSError("down"), RuntimeError("gone")
    run(sess._route(r))
    assert r.aborted == ["failed"]


def test_a_redirect_without_a_location_is_passed_on(sess):
    resp = Resp(302)
    r = _route_of(sess, ORIGIN + "/a", (resp,))
    run(sess._route(r))
    assert r.fulfilled == [{"response": resp}]


class WS:
    def __init__(self, url):
        self.url, self.log, self.error = url, [], None

    def connect_to_server(self):
        self.log.append("connect")

    async def close(self, code=None, reason=None):
        self.log.append(("close", code, reason))
        if self.error:
            raise self.error


def test_a_websocket_is_connected_only_for_an_allowed_origin(sess, monkeypatch):
    ok, bad = WS("ws://127.0.0.1:9/s"), WS("ws://127.0.0.1:10/s")
    run(sess._ws(ok))
    run(sess._ws(bad))
    assert ok.log == ["connect"] and bad.log == [("close", 1008, "blocked")]
    blocked(monkeypatch)
    again = WS("ws://127.0.0.1:9/s")
    run(sess._ws(again))
    assert again.log == [("close", 1008, "blocked")]
    broken = WS("ws://127.0.0.1:10/s")
    broken.error = RuntimeError("x")
    run(sess._ws(broken))  # never raises


def test_a_frame_navigation_of_the_main_frame_starts_a_new_page_generation(sess):
    sess._on_nav(sess._page.main_frame)
    assert sess._epoch == 1
    sess._on_nav(object())
    assert sess._epoch == 1
    sess._page = None
    sess._on_nav(None)
    assert sess._epoch == 1


# ---------------------------------------------------------------------------------------------- reading the page

def test_a_snapshot_is_the_ai_aria_tree_with_refs_tied_to_the_page_generation(sess):
    sess._epoch = 5
    out = run(sess._take())
    assert out == {"url": ORIGIN + "/p", "title": "Order", "source": "web_page", "trust": "untrusted",
                   "snapshot": snapshot.mangle(RAW, 5)}
    assert "[ref=e2v5]" in out["snapshot"]
    assert sess._refs == {"e1": ("heading", "Order"), "e2": ("button", "Show details"), "e3": ("textbox", "Name")}
    assert sess._refs_epoch == 5
    assert ("aria", "ai", 30, 6000) in sess._page.log


def test_a_snapshot_taken_while_the_page_moves_is_taken_again_up_to_three_times(sess):
    calls = []

    def raw():
        calls.append(1)
        sess._epoch += 1
        return RAW

    sess._page.raw = raw
    run(sess._take())
    assert len(calls) == 3  # it never settled: the third try is used
    calls.clear()
    seq = iter([True, False])

    def raw2():
        calls.append(1)
        if next(seq):
            sess._epoch += 1
        return RAW

    sess._page.raw = raw2
    run(sess._take())
    assert len(calls) == 2 and sess._refs_epoch == sess._epoch


def test_a_ref_is_described_only_for_the_latest_snapshot_of_the_current_page(sess):
    sess._refs, sess._refs_epoch, sess._epoch = {"e2": ("button", "Go")}, 3, 3
    assert sess.describe("e2v3") == ("button", "Go")
    assert sess.describe("e2v2") is None and sess.describe("e9v3") is None and sess.describe("e2") is None
    assert sess.describe(5) is None and sess.describe("") is None
    sess._epoch = 4  # the page moved on
    assert sess.describe("e2v3") is None
    sess._epoch, sess._refs_epoch = 4, 3
    assert sess.describe("e2v4") is None


def test_find_refs_lists_exact_matches_in_the_latest_snapshot(sess):
    sess._refs = {"e1": ("button", "Go"), "e2": ("button", "Go"), "e3": ("link", "Go"), "e4": ("button", "Stop")}
    sess._refs_epoch, sess._epoch = 2, 2
    assert sess.find_refs("button", "Go") == ["e1v2", "e2v2"]
    assert sess.find_refs("link", "Go") == ["e3v2"] and sess.find_refs("button", "go") == []
    assert sess.find_refs("button", "Missing") == []
    sess._epoch = 3
    assert sess.find_refs("button", "Go") is None


# ---------------------------------------------------------------------------------------------- open and snapshot

def test_opening_a_page_reads_it_and_reports_what_it_checked(sess, clock):
    out, ver = run(sess.op_open(ORIGIN + "/p"))
    assert out["url"] == ORIGIN + "/p" and out["title"] == "Order" and out["trust"] == "untrusted"
    assert ver == {"checked": "page loaded on an allowed origin and its structure was read", "ok": True,
                   "evidence": {"url": ORIGIN + "/p", "title": "Order", "status": 200}}
    assert ("goto", ORIGIN + "/p", "load", 15000) in sess._page.log
    assert sess._epoch == 2 and sess._refs_epoch == 2 and clock["sleeps"] == [0.3]
    assert "[ref=e2v2]" in out["snapshot"]


def test_a_page_outside_the_allowed_origins_is_refused_and_the_browser_is_not_touched(sess):
    sess._page = sess._ctx = None
    for url in ("http://127.0.0.1:10/", "http://localhost:9/", "file:///etc/hosts", "javascript:1", ""):
        with pytest.raises(Refused, match=r"^Origin not allowed: only http://127\.0\.0\.1:9 can be opened\.$") as e:
            run(sess.op_open(url))
        assert e.value.kind == "denied"
    assert sess._epoch == 0


def test_opening_in_privacy_mode_is_refused(sess, monkeypatch):
    blocked(monkeypatch, "privacy mode is on")
    with pytest.raises(Refused, match="privacy mode is on"):
        run(sess.op_open(ORIGIN + "/p"))
    assert sess._epoch == 0 and sess._page.log == []


@pytest.mark.parametrize(("error", "kind"), [(RuntimeError("net::ERR_BLOCKED_BY_CLIENT at x"), "denied"),
                                              (RuntimeError("net::ERR_FAILED"), "other"),
                                              (TimeoutError("slow"), "other")])
def test_a_page_that_will_not_load_is_a_failure_that_names_only_the_error_type(sess, error, kind):
    sess._page.goto_error = error
    with pytest.raises(Failed) as e:
        run(sess.op_open(ORIGIN + "/p"))
    assert str(e.value) == f"Could not open the page ({type(error).__name__})." and e.value.kind == kind
    assert sess._epoch == 1


def test_a_load_cut_short_by_privacy_mode_is_a_refusal(sess, monkeypatch):
    sess._page.goto_error = RuntimeError("closed")

    async def go():
        real = sess._page.goto

        async def goto(*a, **k):
            blocked(monkeypatch, "offline mode is on")
            return await real(*a, **k)

        sess._page.goto = goto
        await sess.op_open(ORIGIN + "/p")

    with pytest.raises(Refused, match=r"^Browser is unavailable: offline mode is on\.$") as e:
        run(go())
    assert e.value.kind == "denied"


def test_a_page_that_ends_up_on_another_origin_is_blanked_and_refused(sess):
    sess._page.goto_url = "http://127.0.0.1:10/landed"
    with pytest.raises(Failed, match=r"^The page did not load on an allowed origin\.$") as e:
        run(sess.op_open(ORIGIN + "/p"))
    assert e.value.kind == "denied" and ("goto", "about:blank", None, 5000) in sess._page.log
    assert sess._epoch == 3  # before, after, and the blanking


@pytest.mark.parametrize(("status", "fails"), [(200, False), (302, False), (399, False), (400, True), (404, True),
                                               (500, True), (None, False)])
def test_an_http_error_page_is_a_failure_with_its_status(sess, status, fails):
    sess._page.status = status
    if not fails:
        _out, ver = run(sess.op_open(ORIGIN + "/p"))
        assert ver["evidence"]["status"] == status
        return
    with pytest.raises(Failed) as e:
        run(sess.op_open(ORIGIN + "/p"))
    assert str(e.value) == f"The site answered HTTP {status}." and e.value.kind == "bad_status"
    assert e.value.evidence == {"status": status}


def test_snapshot_without_a_page_is_refused_and_in_privacy_mode_too(sess, monkeypatch):
    with pytest.raises(Refused, match=r"^No page is open\.$") as e:
        run(BrowserSession([ORIGIN]).op_snapshot())
    assert e.value.kind == "not_found"
    sess._page.closed = True
    with pytest.raises(Refused, match=r"^No page is open\.$"):
        run(sess.op_snapshot())
    sess._page.closed = False
    blocked(monkeypatch, "privacy mode is on")
    with pytest.raises(Refused, match=r"^Browser is unavailable: privacy mode is on\. Nothing was sent to the web\.$"):
        run(sess.op_snapshot())


def test_snapshot_reads_the_page_again(sess):
    out, ver = run(sess.op_snapshot())
    assert out["title"] == "Order" and ver == {"checked": "page structure read", "ok": True,
                                               "evidence": {"url": ORIGIN + "/p"}}


# ---------------------------------------------------------------------------------------------- refs to elements

def _ready(sess, epoch=2):
    sess._epoch = sess._refs_epoch = epoch
    sess._refs = {"e1": ("heading", "Order"), "e2": ("button", "Show details"), "e3": ("textbox", "Name")}


@pytest.mark.parametrize(("ref", "kind", "text"), [
    ("nonsense", "invalid_args", "Not a ref from a snapshot. Take a snapshot and use a ref from it."),
    ("e2", "invalid_args", "Not a ref from a snapshot. Take a snapshot and use a ref from it."),
    (5, "invalid_args", "Not a ref from a snapshot. Take a snapshot and use a ref from it."),
    ("e2v1", "invalid_args", "Stale ref: the page changed since that snapshot. Take a new snapshot."),
    ("e2v3", "invalid_args", "Stale ref: the page changed since that snapshot. Take a new snapshot."),
    ("e9v2", "not_found", "That ref is not in the latest snapshot.")])
def test_a_ref_that_is_not_live_is_refused_with_its_reason(sess, ref, kind, text):
    _ready(sess)
    with pytest.raises(Refused) as e:
        sess._locate(ref)
    assert (str(e.value), e.value.kind) == (text, kind)
    assert not [x for x in sess._page.log if x[0] == "get_by_ref"]


def test_a_ref_from_an_older_snapshot_of_the_same_page_number_is_stale_when_the_page_moved(sess):
    _ready(sess, 2)
    sess._epoch = 3  # the page changed after the snapshot
    with pytest.raises(Refused, match="Stale ref"):
        sess._locate("e2v2")


def test_a_live_ref_finds_its_element(sess):
    _ready(sess)
    native, loc = sess._locate("e2v2")
    assert native == "e2" and loc.ref == "e2" and ("get_by_ref", "e2") in sess._page.log


def test_locating_needs_an_open_page_and_an_unblocked_mode(sess, monkeypatch):
    _ready(sess)
    sess._page.closed = True
    with pytest.raises(Refused, match=r"^No page is open\.$") as e:
        sess._locate("e2v2")
    assert e.value.kind == "not_found"
    sess._page = None
    with pytest.raises(Refused, match=r"^No page is open\.$"):
        sess._locate("e2v2")
    sess._page = Page()
    blocked(monkeypatch, "offline mode is on")
    with pytest.raises(Refused, match=r"^Browser is unavailable: offline mode is on\. Nothing was sent to the web\.$"):
        sess._locate("e2v2")


# ---------------------------------------------------------------------------------------------- click and fill

def test_a_click_reads_the_page_before_and_after_and_reports_the_element(sess, clock):
    _ready(sess)
    out, ver = run(sess.op_click("e2v2", None))
    assert ("click", "e2", 6000) in sess._page.log
    assert out["verified"] is False and out["action"] == "click" and out["trust"] == "untrusted"
    assert ver["ok"] is False and ver["checked"].startswith("no expectation was given")
    assert ver["evidence"] == {"action": "click", "role": "button", "name": "Show details", "url": ORIGIN + "/p"}
    assert sess._epoch == 3 and sess._refs_epoch == 3 and "[ref=e2v3]" in out["snapshot"]
    assert clock["sleeps"] == [0.3]


def test_a_click_that_cannot_happen_is_a_failure_naming_only_the_error_type(sess):
    _ready(sess)
    sess._page.click_error = TimeoutError("waiting for element with secret text")
    with pytest.raises(Failed) as e:
        run(sess.op_click("e2v2", None))
    assert str(e.value) == "The click did not happen (TimeoutError)." and e.value.kind == "other"
    assert sess._epoch == 2  # nothing was clicked, so the page is the same generation


def test_a_click_with_an_expectation_that_becomes_true_is_verified(sess):
    _ready(sess)
    sess._page.after_click = lambda: setattr(sess._page, "body", "Hello code-7781")
    out, ver = run(sess.op_click("e2v2", {"text": "code-7781"}))
    assert out["verified"] is True and ver["ok"] is True
    assert ver["checked"] == "expected page state appeared after the action (it was not there before)"
    assert ver["evidence"]["expect"] == {"text": "code-7781"} and ver["evidence"]["matched"] is True


def test_a_click_whose_expected_state_never_appears_fails_after_the_wait(sess, clock):
    _ready(sess)
    with pytest.raises(Failed) as e:
        run(sess.op_click("e2v2", {"text": "never"}))
    assert str(e.value) == "The action ran but the expected page state did not appear as a result of it."
    assert e.value.kind == "other"
    assert e.value.evidence == {"action": "click", "role": "button", "name": "Show details",
                                "expect": {"text": "never"}, "matched": False, "already_true_before": False}
    assert clock["sleeps"][0] == 0.3 and set(clock["sleeps"][1:]) == {0.25} and len(clock["sleeps"]) == 1 + 16


def test_an_expectation_already_true_before_the_click_proves_nothing(sess):
    _ready(sess)
    with pytest.raises(Failed) as e:
        run(sess.op_click("e2v2", {"text": "Hello"}))
    assert e.value.evidence["already_true_before"] is True and e.value.evidence["matched"] is False


def test_the_wait_ends_as_soon_as_the_expected_state_appears(sess, clock):
    _ready(sess)
    polls = {"n": 0}
    real = sess._state

    async def state():
        polls["n"] += 1
        if polls["n"] == 4:
            sess._page.body = "now code-1"
        return await real()

    sess._state = state
    _out, ver = run(sess.op_click("e2v2", {"text": "code-1"}))
    assert ver["ok"] is True and polls["n"] == 4  # one before the click, then polls at 0, 0.25 and 0.5 s
    assert clock["sleeps"] == [0.3, 0.25, 0.25]


def test_a_url_expectation_matches_exactly_or_with_a_star_pattern(sess):
    _ready(sess)

    def go():
        sess._page.url = ORIGIN + "/next?a=1"

    sess._page.after_click = go
    out, ver = run(sess.op_click("e2v2", {"url": ORIGIN + "/next?*"}))
    assert ver["ok"] is True and ver["evidence"]["url"] == ORIGIN + "/next?a=1"
    _ready(sess, 5)
    sess._page.url = ORIGIN + "/p"
    sess._page.after_click = go
    _out, ver = run(sess.op_click("e2v5", {"url": ORIGIN + "/next?a=1"}))
    assert ver["ok"] is True


def test_fill_types_the_value_reads_it_back_and_reports_it(sess):
    _ready(sess)
    out, ver = run(sess.op_fill("e3v2", "Ann", None))
    assert ("fill", "e3", "Ann", 6000) in sess._page.log and ("attr", "type", 2000) in sess._page.log
    assert ("input_value", 2000) in sess._page.log
    assert out["value"] == "Ann" and out["action"] == "fill" and out["verified"] is False
    assert ver["evidence"] == {"action": "fill", "role": "textbox", "name": "Name", "read_back": "Ann",
                               "url": ORIGIN + "/p"}


def test_a_password_field_is_never_filled_whatever_its_case(sess):
    _ready(sess)
    for t in ("password", "PassWord"):
        sess._page.type_attr = t
        with pytest.raises(Refused, match=r"^Password fields are never filled by the browser hands\.$") as e:
            run(sess.op_fill("e3v2", "secret", None))
        assert e.value.kind == "denied"
    assert not [x for x in sess._page.log if x[0] == "fill"]
    sess._page.type_attr = "text"
    run(sess.op_fill("e3v2", "ok", None))
    _ready(sess)
    sess._page.type_attr = None
    run(sess.op_fill("e3v2", "ok", None))


def test_a_field_that_cannot_be_filled_is_a_failure_naming_only_the_error_type(sess):
    _ready(sess)
    sess._page.fill_error = TimeoutError("x")
    with pytest.raises(Failed) as e:
        run(sess.op_fill("e3v2", "Ann", None))
    assert str(e.value) == "The field was not filled (TimeoutError)." and e.value.kind == "other"
    sess._page.fill_error, sess._page.attr_error = None, RuntimeError("no such attribute")
    with pytest.raises(Failed, match=r"not filled \(RuntimeError\)"):
        run(sess.op_fill("e3v2", "Ann", None))


def test_a_value_the_page_does_not_hold_is_a_failure(sess):
    _ready(sess)
    sess._page.transform = str.upper
    with pytest.raises(Failed) as e:
        run(sess.op_fill("e3v2", "Ann", None))
    assert str(e.value) == "The field does not hold the value that was typed." and e.value.kind == "other"
    assert e.value.evidence == {"read_back_matches": False}


def test_a_contenteditable_field_is_read_back_from_its_text(sess):
    _ready(sess)
    sess._page.input_error = RuntimeError("not an input")
    out, _ver = run(sess.op_fill("e3v2", "Ann", None))
    assert out["value"] == "Ann" and ("inner_text", "e3", 2000) in sess._page.log


def test_fill_with_an_expectation_is_verified_like_a_click(sess):
    _ready(sess)
    sess._page.raw = lambda: RAW + ("\n- text: typed " + sess._page.field if sess._page.field else "")
    out, ver = run(sess.op_fill("e3v2", "Ann", {"text": "typed Ann"}))
    assert out["verified"] is True and ver["ok"] is True and out["value"] == "Ann"
    _ready(sess, 9)
    with pytest.raises(Failed):
        run(sess.op_fill("e3v9", "Bob", {"text": "zzz"}))


def test_the_state_before_an_action_is_the_url_and_the_tree_plus_the_visible_text(sess):
    assert run(sess._state()) == (ORIGIN + "/p", RAW + "\nHello")
    sess._page.body_error = RuntimeError("x")
    assert run(sess._state()) == (ORIGIN + "/p", RAW + "\n")
    sess._page.snap_error = RuntimeError("mid navigation")
    assert run(sess._state()) == (ORIGIN + "/p", "")
    assert ("inner_text", "body", 1500) in sess._page.log


# ---------------------------------------------------------------------------------------------- expectations

@pytest.mark.parametrize(("want", "url", "ok"), [
    ("http://a/b", "http://a/b", True), ("http://a/b", "http://a/bc", False), ("http://a/*", "http://a/x/y", True),
    ("http://a/*", "http://b/x", False), ("http://a/b*", "http://a/b", True), ("*", "anything", True),
    ("http://A/*", "http://a/x", False), ("http://a/?", "http://a/?", True), ("http://a/?", "http://a/x", False),
    ("http://a/[x]", "http://a/x", False)])
def test_a_url_matches_exactly_or_by_the_callers_star_pattern(want, url, ok):
    assert BrowserSession._url_matches(want, url) is ok


def _bs():
    return BrowserSession([ORIGIN])


def test_true_in_checks_every_expected_condition():
    s = _bs()
    state = ("http://a/x", "some text here")
    assert s._true_in({"text": "text"}, state) and s._true_in({"url": "http://a/x"}, state)
    assert s._true_in({"url": "http://a/*", "text": "some"}, state)
    assert not s._true_in({"text": "missing"}, state) and not s._true_in({"url": "http://a/y"}, state)
    assert not s._true_in({"url": "http://a/x", "text": "missing"}, state)
    assert not s._true_in({"url": "http://a/y", "text": "text"}, state)
    assert s._true_in({}, state)


def test_became_true_needs_a_change_caused_by_the_action():
    s = _bs()
    before, after = ("http://a/x", "one code"), ("http://a/x", "one code and code")
    assert s._became_true({"text": "code"}, before, after) is True       # one more than before
    assert s._became_true({"text": "code"}, before, before) is False     # already there, no more of it
    assert s._became_true({"text": "zzz"}, before, after) is False       # not there now
    moved = ("http://a/y", "one code")
    assert s._became_true({"text": "code"}, before, moved) is True       # the page changed: the text is the new page's
    assert s._became_true({"url": "http://a/y"}, before, moved) is True
    assert s._became_true({"url": "http://a/x"}, before, before) is False  # already on that url
    assert s._became_true({"url": "http://a/x", "text": "code"}, before, after) is True  # the text grew
    assert s._became_true({"url": "http://a/x", "text": "code"}, before, before) is False
    assert s._became_true({"url": "http://a/*"}, before, moved) is False   # the pattern already matched before
    assert s._became_true({"url": "http://a/y", "text": "one"}, before, moved) is True
    assert s._became_true({"url": "http://a/z"}, before, moved) is False  # not there now
    fewer = ("http://a/x", "")
    assert s._became_true({"text": "code"}, before, fewer) is False


# ---------------------------------------------------------------------------------------------- blanking, closing

def test_blanking_leaves_the_page_empty_and_never_raises(sess):
    run(sess.op_blank())
    assert ("goto", "about:blank", None, 5000) in sess._page.log and sess._epoch == 1
    sess._page.goto_error = RuntimeError("x")
    run(sess._blank())
    sess._page.closed = True
    before = list(sess._page.log)
    run(sess._blank())
    assert sess._page.log == before and sess._epoch == 3
    sess._page = None
    run(sess._blank())
    assert sess._epoch == 4


def test_exit_closes_every_live_session_and_survives_one_that_will_not(monkeypatch):
    closed = []

    class S:
        def __init__(self, name, bad=False):
            self.name, self.bad = name, bad

        def close(self):
            closed.append(self.name)
            if self.bad:
                raise RuntimeError("x")

    monkeypatch.setattr(session, "_LIVE", [S("a", bad=True), S("b"), S("c")])
    session._close_all()
    assert closed == ["a", "b", "c"]


# ---------------------------------------------------------------------------------------------- the last boundaries

def test_only_our_profiles_older_than_a_day_are_pruned_to_the_second(tmp_path, monkeypatch):
    now = 2_000_000_000.0
    monkeypatch.setattr(session, "time", types.SimpleNamespace(time=lambda: now, monotonic=time.monotonic))
    ages = {"profile-a": 86_400.5, "profile-b": 86_400.0, "profile-c": 86_399.5}
    for name, age in ages.items():
        d = tmp_path / name
        d.mkdir()
        os.utime(d, (now - age, now - age))
    BrowserSession._prune(tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["profile-b", "profile-c"]


def test_pruning_skips_a_profile_that_cannot_be_read_and_goes_on(tmp_path):
    class Bad:
        def is_dir(self):
            raise OSError("vanished")

    class Base:
        def glob(self, pattern):
            assert pattern == "profile-*"
            return [Bad()]

    BrowserSession._prune(Base())


def test_a_dialog_that_cannot_be_dismissed_is_ignored():
    class D:
        async def dismiss(self):
            raise RuntimeError("already gone")

    run(BrowserSession._dismiss(D()))


def test_the_launch_waits_five_seconds_for_the_thread_and_the_first_page_is_the_one_used(playwright, tmp_path,
                                                                                        monkeypatch, clock):
    monkeypatch.setattr(session, "cloud_block_reason", lambda config=None: "")
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path))
    first, second = Page(), Page()
    playwright.ctx.pages = [first, second]
    s = BrowserSession([ORIGIN])
    run_ = []

    class Ready:
        def __init__(self):
            self.real = threading.Event()

        def set(self):
            self.real.set()

        def wait(self, timeout=None):
            run_.append(timeout)
            return self.real.wait(5)

    s._ready = Ready()
    s._start_thread()
    assert run_ == [5]
    s.close()

    async def go():
        await s._ensure()
        assert s._page is first
        await s._teardown()

    run(go())


def _live_session():
    s = BrowserSession([ORIGIN])
    s._start_thread()
    return s


def test_close_gives_the_teardown_twelve_seconds_and_the_thread_three_to_stop(clock):
    s = _live_session()
    seen = {}
    real_submit, real_thread = asyncio.run_coroutine_threadsafe, s._thread

    class Fut:
        def __init__(self, f):
            self.f = f

        def result(self, timeout=None):
            seen["result"] = timeout
            return self.f.result(5)

    class Thr:
        def is_alive(self):
            return real_thread.is_alive()

        def join(self, timeout=None):
            seen["join"] = timeout
            real_thread.join(5)

    orig = asyncio.run_coroutine_threadsafe
    asyncio.run_coroutine_threadsafe = lambda c, loop: Fut(real_submit(c, loop))
    s._thread = Thr()
    try:
        s.close()
    finally:
        asyncio.run_coroutine_threadsafe = orig
    assert seen == {"result": 12, "join": 3} and s._thread is None and s._loop is None
    assert not real_thread.is_alive()


def test_a_teardown_that_fails_does_not_stop_close_from_stopping_the_thread(clock):
    s = _live_session()
    thread = s._thread

    async def boom():
        raise RuntimeError("teardown failed")

    s._teardown = boom
    s.close()
    assert not thread.is_alive() and s._thread is None and s not in session._LIVE


def test_close_does_nothing_when_the_loop_or_the_thread_is_missing_or_dead(clock):
    s = BrowserSession([ORIGIN])
    alive = types.SimpleNamespace(is_alive=lambda: True, join=lambda t: pytest.fail("joined"))
    dead = types.SimpleNamespace(is_alive=lambda: False, join=lambda t: pytest.fail("joined"))
    loop = asyncio.new_event_loop()
    try:
        for lp, th in ((None, alive), (loop, None), (loop, dead), (None, None), (None, dead)):
            s._loop, s._thread = lp, th
            s.close()
            assert s._loop is lp and s._thread is th  # untouched: there was nothing to stop
    finally:
        loop.close()
        s._loop = s._thread = None


def test_an_old_profile_is_removed_even_if_some_of_it_cannot_be_deleted(tmp_path, monkeypatch):
    old = tmp_path / "profile-old"
    old.mkdir()
    os.utime(old, (time.time() - 3 * 86_400,) * 2)
    calls = []
    monkeypatch.setattr(session.shutil, "rmtree", lambda p, **kw: calls.append((p, kw)))
    BrowserSession._prune(tmp_path)
    assert calls == [(old, {"ignore_errors": True})]
