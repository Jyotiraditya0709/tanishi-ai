"""F17 rule 3: ReadingSession (the page reader and the form filler) over a fake page and a fake clock. No Chromium,
no subprocess and no sleeping: time and asyncio.sleep are replaced inside tanishi.missions.hands."""
import asyncio
import json
import os
import types
import typing

import pytest

from tanishi.browser import origins as origin_rules
from tanishi.browser.session import BrowserSession, Failed, Refused
from tanishi.missions import hands

ORIGIN = "http://127.0.0.1:9"
URL = ORIGIN + "/form"


class Clock:
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []
        self.hook = None

    def monotonic(self):
        return self.now

    async def sleep(self, s):
        self.sleeps.append(s)
        self.now += s
        if self.hook:
            self.hook(len(self.sleeps))


class AsyncioProxy:
    """The real asyncio, except sleep: it advances the fake clock at once."""

    def __init__(self, clock):
        self.sleep = clock.sleep

    def __getattr__(self, name):
        return getattr(asyncio, name)


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(hands, "time", types.SimpleNamespace(monotonic=c.monotonic))
    monkeypatch.setattr(hands, "asyncio", AsyncioProxy(c))
    return c


def go(coro):
    return asyncio.run(coro)


def session():
    return hands.ReadingSession([ORIGIN])


# ---------------------------------------------------------------- construction, profile, proxy


def test_the_session_allows_only_what_the_objective_names_and_the_warden_allows(monkeypatch):
    s = session()
    assert isinstance(s.allowed, hands._WardenedOrigins)
    assert frozenset(s.allowed) == frozenset({("http", "127.0.0.1", 9)})
    assert hands.ReadingSession.BROWSER_SENDS is True and issubclass(hands.ReadingSession, BrowserSession)
    assert origin_rules.is_allowed(URL, s.allowed) is True
    assert origin_rules.is_allowed("http://127.0.0.1:10/x", s.allowed) is False


def test_profile_ready_marks_the_profile_with_the_runner_pid(tmp_path):
    s = session()
    s.profile = tmp_path
    s._profile_ready()
    assert (tmp_path / hands.RUNNER_PID_FILE).read_text() == str(os.getpid())
    assert hands.RUNNER_PID_FILE == "runner.pid"
    s.profile = tmp_path / "missing"
    s._profile_ready()  # a folder that is not there: nothing written, nothing raised
    assert not (tmp_path / "missing").exists()


class FakeProxy:
    made: typing.ClassVar[list] = []

    def __init__(self, allowed):
        self.allowed = allowed
        self.port = 4321
        self.stopped = 0
        FakeProxy.made.append(self)

    def stop(self):
        self.stopped += 1


def test_start_proxy_makes_one_and_points_chromium_at_it(monkeypatch):
    FakeProxy.made = []
    monkeypatch.setattr(hands, "_GuardProxy", FakeProxy)
    s = session()
    s._start_proxy()
    s._start_proxy()
    assert len(FakeProxy.made) == 1 and FakeProxy.made[0].allowed is s.allowed
    assert s.EXTRA_LAUNCH_ARGS == ("--proxy-server=http://127.0.0.1:4321", "--proxy-bypass-list=<-loopback>")
    s.close()
    assert FakeProxy.made[0].stopped == 1 and s._proxy is None
    s.close()  # safe twice
    assert FakeProxy.made[0].stopped == 1
    s._start_proxy()
    assert len(FakeProxy.made) == 2


def test_close_of_a_session_that_never_started_is_quiet():
    s = session()
    s.close()
    assert s._proxy is None


# ---------------------------------------------------------------- _ensure


class Ctx:
    def __init__(self, pages=()):
        self.pages = list(pages)
        self.cookies_added = []
        self.scripts = []
        self.fail_cookies = False

    async def add_cookies(self, jar):
        if self.fail_cookies:
            raise RuntimeError("no")
        self.cookies_added.append(jar)

    async def add_init_script(self, script):
        self.scripts.append(script)

    async def cookies(self):
        return [{"name": "a"}]


class Pg:
    def __init__(self, closed=False, fail=False):
        self.closed = closed
        self.fail = fail
        self.evaluated = []

    def is_closed(self):
        return self.closed

    async def evaluate(self, expr):
        self.evaluated.append(expr)
        if self.fail:
            raise RuntimeError("navigating")
        return 0


@pytest.fixture
def ensure_env(monkeypatch):
    """A session whose browser launch is replaced; records what ran around it."""
    log = []
    monkeypatch.setattr(hands, "_reap_browsers_of_dead_runners", lambda: log.append("reap") or 0)
    monkeypatch.setattr(hands, "_GuardProxy", FakeProxy)
    FakeProxy.made = []
    monkeypatch.delenv("NODE_OPTIONS", raising=False)
    box = {"ctx": None, "node": None, "fail": None}

    async def fake_ensure(self):
        log.append("launch")
        box["node"] = os.environ.get("NODE_OPTIONS")
        if box["fail"]:
            raise box["fail"]
        if box["ctx"] is not None:
            self._ctx = box["ctx"]
            self._page = box["ctx"].pages[0] if box["ctx"].pages else Pg()

    monkeypatch.setattr(BrowserSession, "_ensure", fake_ensure)
    return log, box


def test_ensure_on_first_launch_reaps_starts_the_proxy_and_prepares_the_browser(ensure_env):
    log, box = ensure_env
    box["ctx"] = Ctx([Pg()])
    s = session()
    go(s._ensure())
    assert log == ["reap", "launch"] and len(FakeProxy.made) == 1
    assert box["node"] == f"--require {hands._KEEP_IN_GROUP}"
    assert "NODE_OPTIONS" not in os.environ
    ctx = box["ctx"]
    assert ctx.scripts == [hands._PENDING_PROBE] and ctx._tanishi_pending_probe is True
    assert ctx.pages[0].evaluated == [hands._PENDING_PROBE]
    assert ctx.cookies_added == []
    assert s.EXTRA_LAUNCH_ARGS[0] == "--proxy-server=http://127.0.0.1:4321"


def test_ensure_appends_to_the_node_options_and_restores_them(ensure_env, monkeypatch):
    _log, box = ensure_env
    monkeypatch.setenv("NODE_OPTIONS", "--max-old-space-size=64")
    box["ctx"] = Ctx()
    go(session()._ensure())
    assert box["node"] == f"--max-old-space-size=64 --require {hands._KEEP_IN_GROUP}"
    assert os.environ["NODE_OPTIONS"] == "--max-old-space-size=64"


def test_ensure_restores_the_environment_when_the_launch_fails(ensure_env, monkeypatch):
    _log, box = ensure_env
    box["fail"] = RuntimeError("no chromium")
    with pytest.raises(RuntimeError, match="no chromium"):
        go(session()._ensure())
    assert "NODE_OPTIONS" not in os.environ
    monkeypatch.setenv("NODE_OPTIONS", "--keep")
    with pytest.raises(RuntimeError):
        go(session()._ensure())
    assert os.environ["NODE_OPTIONS"] == "--keep"


def test_ensure_of_a_live_page_does_not_launch_again(ensure_env, monkeypatch):
    log, box = ensure_env
    ctx = Ctx([Pg()])
    box["ctx"] = ctx
    s = session()
    go(s._ensure())
    log.clear()
    s._jar = [{"name": "j"}]
    monkeypatch.setenv("NODE_OPTIONS", "--keep")
    go(s._ensure())
    assert log == ["launch"] and len(FakeProxy.made) == 1
    assert box["node"] == "--keep"  # untouched: nothing is starting
    assert ctx.scripts == [hands._PENDING_PROBE]  # the probe is added once per context
    assert ctx.cookies_added == []


def test_ensure_relaunches_when_the_page_is_closed_or_the_context_is_gone(ensure_env):
    log, box = ensure_env
    box["ctx"] = Ctx([Pg()])
    s = session()
    go(s._ensure())
    log.clear()
    s._page.closed = True
    box["ctx"] = Ctx([Pg()])
    go(s._ensure())
    assert log == ["reap", "launch"]
    log.clear()
    s._ctx = None
    box["ctx"] = Ctx([Pg()])
    go(s._ensure())
    assert log == ["reap", "launch"]
    log.clear()
    s._page = None
    go(s._ensure())
    assert log == ["reap", "launch"] and len(FakeProxy.made) == 1  # one proxy for the session's life


def test_ensure_puts_the_cookie_jar_back_into_a_new_browser(ensure_env):
    _log, box = ensure_env
    box["ctx"] = Ctx()
    s = session()
    s._jar = [{"name": "sid", "value": "1"}]
    go(s._ensure())
    assert box["ctx"].cookies_added == [[{"name": "sid", "value": "1"}]]
    box["ctx"] = Ctx()
    s2 = session()
    s2._jar = []
    go(s2._ensure())
    assert box["ctx"].cookies_added == []


def test_ensure_survives_a_browser_that_refuses_cookies_or_scripts(ensure_env):
    _log, box = ensure_env
    ctx = Ctx([Pg(fail=True)])
    ctx.fail_cookies = True
    box["ctx"] = ctx
    s = session()
    s._jar = [{"name": "sid"}]
    go(s._ensure())
    assert ctx.scripts == [hands._PENDING_PROBE] and ctx._tanishi_pending_probe is True


def test_ensure_without_a_context_adds_nothing(ensure_env):
    log, _box = ensure_env
    s = session()
    s._jar = [{"name": "x"}]
    go(s._ensure())
    assert log == ["reap", "launch"] and s._ctx is None


# ---------------------------------------------------------------- _serialised


class Teardown:
    def __init__(self, s):
        self.calls = 0
        s._teardown = self

    async def __call__(self, *a):
        self.calls += 1


def _locked(s):
    s._lock = asyncio.Lock()


def test_serialised_runs_the_operation_keeps_the_cookies_and_closes_the_browser(monkeypatch):
    seen = {}

    async def main():
        s = session()
        _locked(s)
        td = Teardown(s)
        s._ctx = Ctx()

        async def op(a, b):
            assert td.calls == 0
            return (a, b)

        real_wait = asyncio.wait_for

        async def wait_for(aw, timeout):
            seen["timeout"] = timeout
            return await real_wait(aw, timeout)

        monkeypatch.setattr(hands, "asyncio", types.SimpleNamespace(wait_for=wait_for, sleep=asyncio.sleep))
        r = await s._serialised(op, 1, 2)
        return r, s._jar, td.calls

    assert go(main()) == ((1, 2), [{"name": "a"}], 1)
    assert seen["timeout"] == 5


def test_serialised_closes_the_browser_even_when_the_operation_fails():
    async def main():
        s = session()
        _locked(s)
        td = Teardown(s)
        s._ctx = Ctx()

        async def op():
            raise Failed("x")

        with pytest.raises(Failed):
            await s._serialised(op)
        return s._jar, td.calls

    assert go(main()) == ([{"name": "a"}], 1)


def test_serialised_without_a_browser_or_with_a_failing_jar_still_closes():
    async def main():
        s = session()
        _locked(s)
        td = Teardown(s)

        async def op():
            return "ok"

        assert await s._serialised(op) == "ok"
        assert not hasattr(s, "_jar")
        ctx = Ctx()

        async def bad():
            raise RuntimeError("closed")

        ctx.cookies = bad
        s._ctx = ctx
        assert await s._serialised(op) == "ok"
        return td.calls

    assert go(main()) == 2


def test_serialised_runs_one_operation_at_a_time():
    async def main():
        s = session()
        _locked(s)
        Teardown(s)
        order = []

        async def op(n):
            order.append(("start", n))
            await asyncio.sleep(0.01)
            order.append(("end", n))

        await asyncio.gather(s._serialised(op, 1), s._serialised(op, 2))
        return order

    order = go(main())
    assert order[0][0] == "start" and order[1] == ("end", order[0][1])


# ---------------------------------------------------------------- _settled_text


class Body:
    def __init__(self, page):
        self.page = page

    async def inner_text(self, timeout=None):
        self.page.timeouts.append(timeout)
        return self.page.next("texts")


class ScriptPage:
    """A page whose body text and pending-work counter follow a script (the last value repeats)."""

    def __init__(self, texts=("x",), pendings=(0,)):
        self.scripts = {"texts": list(texts), "pendings": list(pendings)}
        self.timeouts = []
        self.exprs = []
        self.url = URL

    def next(self, which):
        lst = self.scripts[which]
        v = lst.pop(0) if len(lst) > 1 else lst[0]
        if isinstance(v, BaseException):
            raise v
        return v

    def locator(self, sel):
        assert sel == "body"
        return Body(self)

    async def evaluate(self, expr):
        self.exprs.append(expr)
        return self.next("pendings")


def _settle(page):
    s = session()
    s._page = page
    return go(s._settled_text())


def test_settled_text_waits_for_three_equal_reads(clock):
    page = ScriptPage(texts=["a", "b", "b", "b", "b", "z"])
    assert _settle(page) == "b"
    assert len(page.timeouts) == 5 and clock.sleeps == [0.25] * 4  # a, b, b, b, b: three equal after the first b
    assert set(page.timeouts) == {2000}
    assert page.exprs == ["() => (window.__tanishiPending || 0)"] * 5


def test_settled_text_of_an_unchanging_page_takes_four_reads(clock):
    page = ScriptPage(texts=["same"])
    assert _settle(page) == "same"
    assert len(page.timeouts) == 4 and clock.sleeps == [0.25] * 3


def test_settled_text_gives_up_at_the_render_deadline(clock):
    texts = [f"t{i}" for i in range(100)]
    assert _settle(ScriptPage(texts=texts)) == "t24"  # 24 sleeps of a quarter second is six seconds
    assert clock.sleeps == [0.25] * 24 and hands.RENDER_WAIT_S == 6.0 and clock.now == 1006.0


def test_settled_text_is_not_settled_while_work_is_pending(clock):
    page = ScriptPage(texts=["loaded"], pendings=[1, 1, 0])
    assert _settle(page) == "loaded"
    assert len(page.timeouts) == 5  # pending twice, then the third read is the first quiet one: three more agree
    page = ScriptPage(texts=["loaded"], pendings=[1])
    clock.sleeps.clear()
    assert _settle(page) == "loaded" and len(clock.sleeps) == 24  # never settles: the deadline ends it


def test_settled_text_never_settles_on_an_empty_page(clock):
    assert _settle(ScriptPage(texts=[""])) == ""
    assert len(clock.sleeps) == 24


def test_settled_text_treats_a_failing_read_as_not_settled(clock):
    page = ScriptPage(texts=[RuntimeError("navigating"), "ok"])
    assert _settle(page) == "ok"
    assert len(page.timeouts) == 5 and clock.sleeps == [0.25] * 4
    page = ScriptPage(texts=["ok"], pendings=[RuntimeError("navigating"), 0])
    assert _settle(page) == "ok" and len(page.timeouts) == 4
    assert _settle(ScriptPage(texts=[RuntimeError("x")])) == ""


def test_settled_text_is_not_settled_while_the_counter_cannot_be_read(clock):
    page = ScriptPage(texts=["stable"], pendings=[RuntimeError("navigating")])
    assert _settle(page) == "stable"
    assert len(clock.sleeps) == 24  # an unreadable counter counts as work in flight: only the deadline ends it


def test_settled_text_resets_the_count_when_the_text_changes(clock):
    page = ScriptPage(texts=["A", "A", "B", "B", "B", "B"])
    assert _settle(page) == "B" and len(page.timeouts) == 6


def test_settled_text_reads_the_pending_counter_as_a_number(clock):
    page = ScriptPage(texts=["t"], pendings=["0"])
    assert _settle(page) == "t"
    assert _settle(ScriptPage(texts=["t"], pendings=["2"])) == "t" and len(clock.sleeps) >= 24


# ---------------------------------------------------------------- _goto, op_read, op_text


class Resp:
    def __init__(self, status):
        self.status = status


class GotoPage:
    def __init__(self, status=200, final="http://127.0.0.1:9/ok", fail=None, idle_fail=False, title="Title",
                 shape=None):
        self.status, self.url, self.fail, self.idle_fail, self._title = status, final, fail, idle_fail, title
        self.calls = []
        self.shape = shape

    async def goto(self, url, wait_until=None, timeout=None):
        self.calls.append(("goto", url, wait_until, timeout))
        if self.fail:
            raise self.fail
        return None if self.status is None else Resp(self.status)

    async def wait_for_load_state(self, state, timeout=None):
        self.calls.append(("load_state", state, timeout))
        if self.idle_fail:
            raise TimeoutError("polling page")

    async def title(self):
        return self._title

    async def evaluate(self, expr):
        self.calls.append(("evaluate", expr))
        if isinstance(self.shape, BaseException):
            raise self.shape
        return self.shape


@pytest.fixture
def opened(monkeypatch):
    """A session whose browser start is replaced by handing it a page; records `_blank`."""
    box = {"page": None, "blanked": 0, "ensured": 0}
    s = session()

    async def ensure():
        box["ensured"] += 1
        s._page = box["page"]

    async def blank():
        box["blanked"] += 1

    monkeypatch.setattr(s, "_ensure", ensure)
    monkeypatch.setattr(s, "_blank", blank)
    return s, box


def test_goto_opens_the_page_and_waits_for_it(opened):
    s, box = opened
    box["page"] = GotoPage(status=201)
    assert go(s._goto(URL)) == 201
    assert box["page"].calls == [("goto", URL, "load", 15_000), ("load_state", "networkidle", 5_000)]
    assert s._epoch == 2 and box["ensured"] == 1 and box["blanked"] == 0


def test_goto_a_page_that_keeps_polling_is_still_read(opened):
    s, box = opened
    box["page"] = GotoPage(idle_fail=True)
    assert go(s._goto(URL)) == 200 and s._epoch == 2


def test_goto_without_a_response_has_no_status(opened):
    s, box = opened
    box["page"] = GotoPage(status=None)
    assert go(s._goto(URL)) is None


def test_goto_refuses_an_origin_the_objective_does_not_name_before_any_browser(opened):
    s, box = opened
    box["page"] = GotoPage()
    with pytest.raises(Refused, match="Origin not allowed: only the origins the objective names can be opened."):
        go(s._goto("http://127.0.0.1:10/x"))
    assert box["ensured"] == 0 and s._epoch == 0


def test_goto_that_fails_is_a_failure_with_the_reason_kept_out_of_the_text(opened):
    s, box = opened
    box["page"] = GotoPage(fail=TimeoutError("secret detail"))
    with pytest.raises(Failed) as e:
        go(s._goto(URL))
    assert str(e.value) == "Could not open the page (TimeoutError)." and e.value.kind == "other"
    assert e.value.__suppress_context__ is True and s._epoch == 1


def test_goto_that_ends_on_another_origin_blanks_the_page(opened):
    s, box = opened
    box["page"] = GotoPage(final="http://127.0.0.1:10/elsewhere")
    with pytest.raises(Failed) as e:
        go(s._goto(URL))
    assert str(e.value) == "The page did not load on an allowed origin." and e.value.kind == "denied"
    assert box["blanked"] == 1 and s._epoch == 2


def test_op_read_returns_the_page_and_its_shape(opened, clock):
    s, box = opened
    shape = {"links": [["Home", "http://127.0.0.1:9/"]], "forms": [{"action": "x"}]}
    box["page"] = GotoPage(status=200, final=URL, title="T", shape=shape)
    out = go(s.op_read(URL))
    assert out == {"url": URL, "status": 200, "title": "T", "text": "", "links": shape["links"], "forms": shape["forms"]}
    assert ("evaluate", hands._DESCRIBE) in box["page"].calls


def test_op_read_survives_a_page_it_cannot_describe(opened, clock):
    s, box = opened
    box["page"] = GotoPage(final=URL, shape=RuntimeError("x"))
    out = go(s.op_read(URL))
    assert out["links"] == [] and out["forms"] == []
    box["page"] = GotoPage(final=URL, shape={})
    out = go(s.op_read(URL))
    assert out["links"] == [] and out["forms"] == []
    box["page"] = GotoPage(final=URL, shape={"links": None, "forms": None})
    assert go(s.op_read(URL))["links"] == []


def test_op_read_refuses_an_error_status_but_not_a_missing_one(opened, clock):
    s, box = opened
    for status in (400, 404, 500):
        box["page"] = GotoPage(status=status, final=URL)
        with pytest.raises(Failed) as e:
            go(s.op_read(URL))
        assert str(e.value) == f"The site answered HTTP {status}." and e.value.kind == "bad_status"
        assert e.value.evidence == {"status": status}
    for status in (399, None):
        box["page"] = GotoPage(status=status, final=URL, shape={})
        assert go(s.op_read(URL))["status"] == status


def test_op_text_returns_the_settled_text_or_fails_on_an_error_status(opened, clock, monkeypatch):
    s, box = opened

    async def settled():
        return "the text"

    monkeypatch.setattr(s, "_settled_text", settled)
    box["page"] = GotoPage(status=200, final=URL)
    assert go(s.op_text(URL)) == "the text"
    box["page"] = GotoPage(status=None, final=URL)
    assert go(s.op_text(URL)) == "the text"
    box["page"] = GotoPage(status=399, final=URL)
    assert go(s.op_text(URL)) == "the text"
    for status in (400, 503):
        box["page"] = GotoPage(status=status, final=URL)
        with pytest.raises(Failed) as e:
            go(s.op_text(URL))
        assert str(e.value) == f"The site answered HTTP {status}." and e.value.kind == "bad_status"
        assert e.value.evidence == {"status": status}


# ---------------------------------------------------------------- op_submit over a fake form


class FakeReq:
    def __init__(self, method):
        self.method = method


class FakeResp:
    def __init__(self, request, guard=None):
        self.request = request
        self.url = URL
        self.headers = {} if guard is None else {"x-tanishi-guard": guard}


class FakeForm:
    def __init__(self, page):
        self.page = page

    def get_by_role(self, role, name=None):
        self.page.log.append(("role", role, name))
        return Btn(self.page, name in self.page.buttons)

    def locator(self, sel):
        self.page.log.append(("form.locator", sel))
        if sel.startswith("input[type=submit]"):
            return Btn(self.page, sel in self.page.submit_inputs)
        raise AssertionError(sel)

    async def evaluate(self, js):
        self.page.log.append(("form.evaluate", js))
        self.page.act()


class Btn:
    def __init__(self, page, exists):
        self.page, self.exists = page, exists

    async def count(self):
        return 1 if self.exists else 0

    @property
    def first(self):
        return self

    async def click(self):
        self.page.log.append(("click",))
        self.page.act()


class Field:
    def __init__(self, page, name, value=None):
        self.page, self.name, self.value = page, name, value
        self.info = page.elements.get(name)

    async def count(self):
        return 1 if self.info is not None else 0

    @property
    def first(self):
        return self

    def locator(self, sel):
        assert sel == "xpath=ancestor::form[1]"
        self.page.log.append(("ancestor", self.name))
        return FakeForm(self.page)

    async def evaluate(self, js):
        assert js == "e => e.tagName"
        return self.info["tag"].upper()

    async def get_attribute(self, attr):
        assert attr == "type"
        return self.info.get("type")

    async def fill(self, v):
        self.page.log.append(("fill", self.name, v))

    async def select_option(self, v):
        self.page.log.append(("select", self.name, v))

    async def check(self):
        self.page.log.append(("check", self.name, self.value))

    async def uncheck(self):
        self.page.log.append(("uncheck", self.name))


class FormPage:
    def __init__(self, elements=None, buttons=("Send",), submit_inputs=()):
        self.elements = elements or {}
        self.buttons = set(buttons)
        self.submit_inputs = set(submit_inputs)
        self.url = URL
        self.log = []
        self.handlers = {}
        self.clicks = []  # what happens when the form goes out: a list of callables(page)
        self.load_fail = False
        self.after_title = "Thanks"

    def locator(self, sel):
        self.log.append(("locator", sel))
        if "][value=" in sel:
            name = sel.split("[name=")[1].split("]")[0]
            value = json.loads(sel.split("[value=")[1][:-1])
            return Field(self, json.loads(name), value)
        assert sel.startswith("form [name=")
        return Field(self, json.loads(sel[len("form [name="):-1]))

    def on(self, event, cb):
        self.handlers.setdefault(event, []).append(cb)

    def emit(self, event, *a):
        for cb in self.handlers.get(event, []):
            cb(*a)

    def act(self):
        for f in self.clicks:
            f(self)

    async def wait_for_load_state(self, state, timeout=None):
        self.log.append(("load_state", state, timeout))
        if self.load_fail:
            raise TimeoutError("no navigation")

    async def title(self):
        return self.after_title


@pytest.fixture
def submitting(monkeypatch, clock):
    s = session()
    box = {"page": None, "status": 200, "texts": ["Listing after"], "goto": []}

    async def goto(url):
        box["goto"].append(url)
        return box["status"]

    async def settled():
        box["settled"] = box.get("settled", 0) + 1
        return box["texts"][-1]

    monkeypatch.setattr(s, "_goto", goto)
    monkeypatch.setattr(s, "_settled_text", settled)
    s._page = None

    def attach(page):
        box["page"] = page
        s._page = page

    s.attach = attach
    return s, box


def test_op_submit_fills_each_kind_of_field_and_sends_the_form(submitting):
    s, box = submitting
    page = FormPage(elements={
        "name": {"tag": "input", "type": "text"}, "note": {"tag": "textarea"}, "tea": {"tag": "select"},
        "agree": {"tag": "input", "type": "checkbox"}, "news": {"tag": "input", "type": "checkbox"},
        "size": {"tag": "input", "type": "radio"}, "age": {"tag": "input", "type": "number"},
        "blank": {"tag": "input", "type": "text"}})
    s.attach(page)
    sent = []
    page.clicks.append(lambda p: (sent.append(FakeReq("POST")), p.emit("request", sent[-1])))
    page.clicks.append(lambda p: [p.emit("requestfinished", r) for r in sent])
    fields = {"name": "Ann", "note": "é", "tea": "sencha", "agree": True, "news": "no", "size": "L", "age": 5, "blank": None}
    out = go(s.op_submit(URL, fields, "Send"))
    log = page.log
    assert ("fill", "name", "Ann") in log and ("fill", "note", "é") in log and ("fill", "age", "5") in log
    assert ("fill", "blank", "") in log and ("select", "tea", "sencha") in log
    assert ("check", "agree", None) in log and ("uncheck", "news") in log
    assert ("check", "size", "L") in log
    assert ("locator", 'form [name="name"]') in log and ("locator", 'form [name="size"][value="L"]') in log
    assert ("ancestor", "name") in log and [e for e in log if e[0] == "ancestor"] == [("ancestor", "name")]
    assert ("role", "button", "Send") in log and ("click",) in log
    assert box["goto"] == [URL] and box["settled"] == 2
    assert out == {"url": URL, "navigated": False, "title": "Thanks", "text": "Listing after"}
    assert log[-1][0] == "load_state" or ("load_state", "load", 10_000) in log


def test_op_submit_reports_a_navigation(submitting):
    s, _box = submitting
    page = FormPage(elements={"a": {"tag": "input", "type": "text"}})
    s.attach(page)

    def nav(p):
        p.url = URL + "/done"

    page.clicks.append(nav)
    out = go(s.op_submit(URL, {"a": "1"}, None))
    assert out["navigated"] is True and out["url"] == URL + "/done"
    assert ("form.evaluate", "f => f.requestSubmit ? f.requestSubmit() : f.submit()") in page.log
    assert not any(e[0] in ("role", "click") for e in page.log)


def test_op_submit_refuses_a_bad_page_or_field(submitting):
    s, box = submitting
    s.attach(FormPage(elements={"a": {"tag": "input", "type": "text"}}))
    for status in (400, 404, 500):
        box["status"] = status
        with pytest.raises(Failed) as e:
            go(s.op_submit(URL, {"a": "1"}, None))
        assert str(e.value) == f"The site answered HTTP {status}." and e.value.kind == "bad_status"
        assert e.value.evidence == {"status": status}
    assert box.get("settled", 0) == 0
    box["status"] = 399
    page = FormPage(elements={"a": {"tag": "input", "type": "text"}})
    s.attach(page)
    go(s.op_submit(URL, {"a": "1"}, None))
    box["status"] = None
    go(s.op_submit(URL, {"a": "1"}, None))
    with pytest.raises(Failed) as e:
        go(s.op_submit(URL, {"a": "1", "ghost": "x"}, None))
    assert str(e.value) == "The page has no form field named 'ghost'." and e.value.kind == "invalid_args"
    with pytest.raises(Failed) as e:
        go(s.op_submit(URL, {}, None))
    assert str(e.value) == "No form field was given." and e.value.kind == "invalid_args"


def test_op_submit_never_fills_a_password_field(submitting):
    s, _box = submitting
    page = FormPage(elements={"user": {"tag": "input", "type": "text"}, "pw": {"tag": "input", "type": "PASSWORD"}})
    s.attach(page)
    with pytest.raises(Refused, match="Password fields are never filled."):
        go(s.op_submit(URL, {"user": "u", "pw": "secret"}, None))
    assert not any(e[0] == "fill" and e[1] == "pw" for e in page.log)
    assert not any(e[0] in ("click", "form.evaluate") for e in page.log)


def test_op_submit_checkbox_is_checked_only_for_a_yes(submitting):
    s, _box = submitting
    page = FormPage(elements={"c": {"tag": "input", "type": "checkbox"}})
    s.attach(page)
    for value, checked in ((True, True), ("true", True), ("on", True), ("yes", True), ("1", True), (1, True),
                           (False, False), ("false", False), ("off", False), ("no", False), (0, False), ("True", False),
                           ("", False), (None, False), ("0", False)):
        page.log.clear()
        go(s.op_submit(URL, {"c": value}, None))
        assert (("check", "c", None) in page.log) is checked, value
        assert (("uncheck", "c") in page.log) is (not checked), value


def test_op_submit_field_names_are_quoted_in_the_selector(submitting):
    s, _box = submitting
    page = FormPage(elements={'we"ird': {"tag": "input", "type": "text"}})
    s.attach(page)
    go(s.op_submit(URL, {'we"ird': "v"}, None))
    assert ("locator", 'form [name="we\\"ird"]') in page.log
    page = FormPage(elements={"7": {"tag": "input", "type": "text"}})
    s.attach(page)
    go(s.op_submit(URL, {7: "v"}, None))
    assert ("locator", 'form [name="7"]') in page.log


def test_op_submit_finds_the_button_by_role_then_by_its_value(submitting):
    s, _box = submitting
    page = FormPage(elements={"a": {"tag": "input", "type": "text"}}, buttons=(), submit_inputs=('input[type=submit][value="Go"]',))
    s.attach(page)
    go(s.op_submit(URL, {"a": "1"}, "Go"))
    assert ("role", "button", "Go") in page.log and ("form.locator", 'input[type=submit][value="Go"]') in page.log
    assert ("click",) in page.log
    page = FormPage(elements={"a": {"tag": "input", "type": "text"}}, buttons=(), submit_inputs=())
    s.attach(page)
    with pytest.raises(Failed) as e:
        go(s.op_submit(URL, {"a": "1"}, "Nope"))
    assert str(e.value) == "The form has no button 'Nope'." and e.value.kind == "invalid_args"
    assert ("click",) not in page.log
    page = FormPage(elements={"a": {"tag": "input", "type": "text"}}, buttons=("Send",))
    s.attach(page)
    go(s.op_submit(URL, {"a": "1"}, "Send"))
    assert not any(e[0] == "form.locator" for e in page.log)


def test_op_submit_bumps_the_epoch_and_reads_the_page_after_the_wait(submitting):
    s, _box = submitting
    page = FormPage(elements={"a": {"tag": "input", "type": "text"}})
    s.attach(page)
    go(s.op_submit(URL, {"a": "1"}, None))
    assert s._epoch == 1
    assert ("load_state", "load", 10_000) in page.log
    page.load_fail = True
    go(s.op_submit(URL, {"a": "1"}, None))  # a form that does not navigate: no error


def _sending(page, method="POST", finish_after=None, fail_after=None, guard_header=None, answer_after=None):
    """When the form goes out, a request leaves; it finishes, fails or gets a response after N quarter seconds."""
    req = FakeReq(method)

    def out(p):
        p.emit("request", req)

    page.clicks.append(out)
    return req


def test_op_submit_waits_for_the_answer_to_the_request_it_sent(submitting, clock):
    s, _box = submitting
    page = FormPage(elements={"a": {"tag": "input", "type": "text"}})
    s.attach(page)
    req = _sending(page)

    def hook(n):
        if n == 5:
            page.emit("response", FakeResp(req))
            page.emit("requestfinished", req)

    clock.hook = hook
    out = go(s.op_submit(URL, {"a": "1"}, None))
    assert out["title"] == "Thanks" and clock.sleeps == [0.25] * 5


def test_op_submit_a_request_that_never_answers_is_an_unknown_outcome(submitting, clock):
    s, box = submitting
    page = FormPage(elements={"a": {"tag": "input", "type": "text"}})
    s.attach(page)
    _sending(page)
    with pytest.raises(TimeoutError, match="the form was sent and no answer came back"):
        go(s.op_submit(URL, {"a": "1"}, None))
    assert len(clock.sleeps) == 200 and set(clock.sleeps) == {0.25} and hands.POST_WAIT_S == 50
    assert box.get("settled", 0) == 1  # the page is not read after an unanswered send


@pytest.mark.parametrize("method", ["PUT", "DELETE", "PATCH", "post"])
def test_op_submit_every_method_that_changes_something_is_waited_for(submitting, clock, method):
    s, _box = submitting
    page = FormPage(elements={"a": {"tag": "input", "type": "text"}})
    s.attach(page)
    _sending(page, method)
    with pytest.raises(TimeoutError):
        go(s.op_submit(URL, {"a": "1"}, None))


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
def test_op_submit_a_read_only_request_is_not_waited_for(submitting, clock, method):
    s, _box = submitting
    page = FormPage(elements={"a": {"tag": "input", "type": "text"}})
    s.attach(page)
    _sending(page, method)
    out = go(s.op_submit(URL, {"a": "1"}, None))
    assert out["text"] == "Listing after" and clock.sleeps == []


def test_op_submit_an_answer_that_names_an_upstream_error_is_an_unknown_outcome(submitting, clock):
    s, _box = submitting
    page = FormPage(elements={"a": {"tag": "input", "type": "text"}})
    s.attach(page)
    req = _sending(page)
    page.clicks.append(lambda p: (p.emit("response", FakeResp(req, "upstream-error")), p.emit("requestfinished", req)))
    with pytest.raises(TimeoutError, match="the form was sent and no answer came back"):
        go(s.op_submit(URL, {"a": "1"}, None))


def test_op_submit_a_guard_header_of_another_kind_or_on_another_request_is_no_error(submitting, clock):
    s, _box = submitting
    page = FormPage(elements={"a": {"tag": "input", "type": "text"}})
    s.attach(page)
    req = _sending(page)
    page.clicks.append(lambda p: (p.emit("response", FakeResp(req, "something-else")), p.emit("response", FakeResp(FakeReq("POST"), "upstream-error")),
                                  p.emit("requestfinished", req)))
    assert go(s.op_submit(URL, {"a": "1"}, None))["text"] == "Listing after"


def test_op_submit_a_failed_request_is_no_longer_waited_for(submitting, clock):
    s, _box = submitting
    page = FormPage(elements={"a": {"tag": "input", "type": "text"}})
    s.attach(page)
    req = _sending(page)
    page.clicks.append(lambda p: p.emit("requestfailed", req))
    assert go(s.op_submit(URL, {"a": "1"}, None))["text"] == "Listing after"
    assert clock.sleeps == []


def test_op_submit_finishing_or_failing_a_request_it_did_not_track_changes_nothing(submitting, clock):
    s, _box = submitting
    page = FormPage(elements={"a": {"tag": "input", "type": "text"}})
    s.attach(page)
    req = _sending(page)
    other = FakeReq("POST")
    page.clicks.append(lambda p: (p.emit("requestfinished", other), p.emit("requestfailed", other)))
    with pytest.raises(TimeoutError):
        go(s.op_submit(URL, {"a": "1"}, None))
    assert req is not other
