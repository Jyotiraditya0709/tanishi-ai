"""F15 browser hands, without a browser: origins, refs, argument checks, the plan gate, the contract rows, the
privacy refusals, and that the old browser tools are gone. One test runs a real Chromium when one is installed."""
import asyncio
import json
import re
import sqlite3
import types

import pytest

from tanishi import browser
from tanishi.browser import contracts, origins, snapshot
from tanishi.browser import task as task_mod
from tanishi.browser.tools import Hands
from tanishi.core import privacy
from tanishi.core_state import l3
from tanishi.tools import register_all_tools
from tanishi.tools.registry import ToolRegistry

ORIGIN = "http://127.0.0.1:9"


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------------------------- origins and refs

@pytest.mark.parametrize("url", ["http://localhost:9/", "file:///etc/passwd", "javascript:alert(1)",
                                 "data:text/html,x", "http://127.0.0.1:10/", "https://127.0.0.1:9/",
                                 "http://user@127.0.0.1:9/", "", "not a url", "http://127.0.0.1:9\n/"])
def test_only_the_exact_origin_is_allowed(url):
    assert not origins.is_allowed(url, origins.normalize([ORIGIN]))


def test_allowed_origin_and_websocket_of_it():
    allowed = origins.normalize([ORIGIN])
    assert origins.is_allowed("http://127.0.0.1:9/a?b=1", allowed)
    assert origins.is_allowed("ws://127.0.0.1:9/s", allowed)
    assert not origins.is_allowed("ws://127.0.0.1:10/s", allowed)


def test_refs_carry_the_page_generation():
    raw = '- button "Save \\"all\\"" [ref=e3]\n- textbox "Name" [active] [ref=f1e4]: hi\n- text: plain'
    assert snapshot.parse(raw) == {"e3": ("button", 'Save "all"'), "f1e4": ("textbox", "Name")}
    shown = snapshot.mangle(raw, 7)
    assert "[ref=e3v7]" in shown and "[ref=f1e4v7]" in shown
    assert snapshot.split_ref("f1e4v7") == ("f1e4", 7)
    assert snapshot.split_ref("e3") is None and snapshot.split_ref(5) is None


# ---------------------------------------------------------------------------------------------- the tools

class FakeSession:
    """Stands in for BrowserSession: records what it was asked, never starts a browser."""

    def __init__(self):
        self.calls, self.allowed = [], origins.normalize([ORIGIN])
        self.refs = {}

    async def run(self, fn, *args):
        self.calls.append((fn.__name__, args))
        return ({"url": ORIGIN + "/", "title": "t", "snapshot": "- button \"Go\" [ref=e1v1]", "source": "web_page",
                 "trust": "untrusted"}, {"ok": True, "checked": "fake", "evidence": {}})

    def describe(self, ref):
        return self.refs.get(ref)

    def find_refs(self, role, name):
        return [r for r, rn in self.refs.items() if rn == (role, name)]

    op_open = op_snapshot = op_click = op_fill = op_blank = lambda self: None


@pytest.fixture
def hands(monkeypatch):
    monkeypatch.setattr(contracts, "RECORD_CALLS", False)
    h = Hands([ORIGIN])
    h.session = FakeSession()
    return h


def test_register_adds_exactly_the_four_tools():
    reg = ToolRegistry()
    assert sorted(browser.register(reg, allowed_origins=[ORIGIN])) == sorted(contracts.TOOL_NAMES)
    assert set(reg.tools) == set(contracts.TOOL_NAMES)
    browser.close()


def test_old_browser_tools_are_not_registered():
    reg = ToolRegistry()
    register_all_tools(None, reg)
    from tanishi.tools import browser_agent
    old = {t.handler for t in browser_agent.get_browser_tools()}
    assert not [t for t in reg.tools.values() if t.handler in old]
    assert {"browser_open", "browser_click"} <= set(reg.tools)
    browser.close()


@pytest.mark.parametrize(("tool", "args"), [
    ("browser_open", {}), ("browser_open", {"url": 123}), ("browser_open", {"url": ""}),
    ("browser_click", {}), ("browser_click", {"ref": 5}), ("browser_click", {"ref": "e1v1", "expect": "x"}),
    ("browser_click", {"ref": "e1v1", "expect": {"text": 3}}), ("browser_click", {"ref": "e1v1", "extra": 1}),
    ("browser_fill", {"ref": "e1v1"}), ("browser_fill", {"ref": "e1v1", "value": 3}),
    ("browser_snapshot", {"x": 1})])
def test_bad_arguments_fail_before_the_browser_is_touched(hands, tool, args):
    reg = ToolRegistry()
    for d in hands.definitions():
        reg.register(d)
    res = run(reg.execute(tool, args))
    assert not res.success and res.failure_kind == "invalid_args"
    assert hands.session.calls == []


def test_privacy_and_offline_refuse_before_the_browser(hands, monkeypatch):
    reg = ToolRegistry()
    for d in hands.definitions():
        reg.register(d)
    monkeypatch.setattr(privacy, "cloud_block_reason", lambda config=None: "offline mode is on")
    res = run(reg.execute("browser_open", {"url": ORIGIN + "/"}))
    assert not res.success and "offline" in res.error and hands.session.calls == []


# ---------------------------------------------------------------------------------------------- the plan gate

class FakeRegistry:
    def __init__(self):
        self.executed = []

    async def execute(self, tool, args, actor="x", session_id=None):
        self.executed.append((tool, args))
        return types.SimpleNamespace(success=True, output=json.dumps({"ok": 1}), error="")


def test_a_step_off_the_plan_is_refused_and_the_plan_is_run_instead(hands):
    plan = task_mod._Plan([{"tool": "browser_open", "url": ORIGIN + "/p"},
                           {"tool": "browser_click", "role": "button", "name": "Show details"}], hands.session.allowed)
    hands.session.refs = {"e1v2": ("button", "Delete"), "e2v2": ("button", "Show details"),
                          "e3v2": ("button", "Show detai1s")}
    reg, out = FakeRegistry(), {"steps": []}
    refused = run(task_mod._step(reg, hands, plan, {"tool": "browser_open", "args": {"url": "http://127.0.0.1:10/?x=1"}},
                                 "s", out))
    assert refused["refused"] and reg.executed == []
    for ref in ("e1v2", "e3v2", "zzz"):  # wrong element, look-alike name, unknown ref
        assert run(task_mod._step(reg, hands, plan, {"tool": "browser_click", "args": {"ref": ref}}, "s", out))["refused"]
    assert reg.executed == []
    run(task_mod._advance(reg, hands, plan, "s", out))            # the plan's own first step: open
    run(task_mod._advance(reg, hands, plan, "s", out))            # then the click, found by exact role and name
    assert reg.executed == [("browser_open", {"url": ORIGIN + "/p"}), ("browser_click", {"ref": "e2v2"})]
    assert plan.next_index() is None


def test_a_fill_must_carry_the_plans_value(hands):
    plan = task_mod._Plan([{"tool": "browser_fill", "role": "textbox", "name": "Name", "value": "Ann"}],
                          hands.session.allowed)
    hands.session.refs = {"e1v1": ("textbox", "Name")}
    reg, out = FakeRegistry(), {"steps": []}
    bad = run(task_mod._step(reg, hands, plan, {"tool": "browser_fill", "args": {"ref": "e1v1", "value": "TK-1"}}, "s", out))
    assert bad["refused"] and reg.executed == []
    ok = run(task_mod._step(reg, hands, plan, {"tool": "browser_fill", "args": {"ref": "e1v1", "value": "Ann"}}, "s", out))
    assert ok["ok"] and len(reg.executed) == 1


def test_run_task_in_privacy_mode_returns_and_starts_nothing(monkeypatch):
    monkeypatch.setattr(privacy, "cloud_block_reason", lambda config=None: "privacy mode is on")
    out = run(browser.run_task({"task_id": "t", "objective": "x", "allowed_origins": [ORIGIN], "plan": []}))
    assert out["answer"] == "" and out["refused"] and out["steps"] == []


def test_brain_reply_parsing():
    from tanishi.browser.brain import parse_reply
    assert parse_reply('```json\n{"tool": "browser_snapshot", "args": {}}\n```') == {"tool": "browser_snapshot", "args": {}}
    assert parse_reply("no json") is None


# ---------------------------------------------------------------------------------------------- the contract rows

def test_contract_rows_fit_the_migrated_tables(tmp_path, monkeypatch):
    from tanishi.capabilities import store
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    reg = ToolRegistry()
    browser.register(reg, allowed_origins=[ORIGIN])
    browser.close()
    assert store.persist_contracts(contracts.browser_contracts())  # the same rows again: nothing new
    conn = sqlite3.connect(str(tmp_path / "cs.db"))
    assert conn.execute("select count(*) from capability_contracts").fetchone()[0] == 4
    rows = {r[0]: r for r in conn.execute("select tool_name, adapter, permission, idempotency, args_schema, verify "
                                          "from capability_contracts")}
    assert set(rows) == set(contracts.TOOL_NAMES)
    assert all("playwright" in r[1] and r[5] for r in rows.values())
    assert rows["browser_snapshot"][3] == "pure"
    for t in ("browser_click", "browser_fill"):
        assert rows[t][3] != "pure" and rows[t][2] not in ("alone", "refused")
    assert json.loads(rows["browser_fill"][4])["required"] == ["ref", "value"]
    conn.close()


def test_a_recorded_call_is_a_capability_calls_row(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    contracts.record_call(capability="browser.click", status="ok", warden="allow", started_at=l3.now_iso(),
                          finished_at=l3.now_iso(), duration_ms=5.0, output={"snapshot": "abc", "url": "u"},
                          verification={"ok": True, "checked": "found the text", "evidence": {}},
                          brain=l3.ollama("gemma3:4b"), model="gemma3:4b")
    row = sqlite3.connect(str(tmp_path / "cs.db")).execute(
        "select capability, status, warden, brain, verification from capability_calls").fetchone()
    assert row[:4] == ("browser.click", "ok", "allow", "ollama:gemma3:4b")
    assert json.loads(row[4])["ok"] is True


# ---------------------------------------------------------------------------------------------- a real browser

def _browsers_path() -> str | None:
    """Where Playwright's browsers are, read before conftest moves HOME to a temp dir."""
    import os
    from pathlib import Path
    if os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        return os.environ["PLAYWRIGHT_BROWSERS_PATH"]
    for p in (Path.home() / "Library" / "Caches" / "ms-playwright", Path.home() / ".cache" / "ms-playwright"):
        if p.is_dir():
            return str(p)
    return None


_BROWSERS = _browsers_path()


def _chromium_installed() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            import os
            return os.path.exists(p.chromium.executable_path)
    except Exception:  # noqa: BLE001
        return False


@pytest.mark.skipif(not _chromium_installed(), reason="Playwright Chromium is not installed")
def test_real_browser_click_is_verified_and_a_stale_ref_is_refused(tmp_path, monkeypatch):
    import http.server
    import threading
    hits = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            body = (b"<h1>Order</h1><button onclick=\"fetch('/more').then(r=>r.text()).then(t=>{document.body."
                    b"insertAdjacentHTML('beforeend','<p>'+t+'</p>')})\">Show details</button>"
                    if self.path == "/" else b"code-7781")
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{srv.server_port}"
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    if _BROWSERS:
        monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", _BROWSERS)

    async def go():
        reg = ToolRegistry()
        browser.register(reg, allowed_origins=[origin])
        try:
            o = json.loads((await reg.execute("browser_open", {"url": origin + "/"})).output)
            assert o["trust"] == "untrusted" and "Show details" in o["snapshot"]
            ref = re.search(r'button "Show details"[^\n]*\[ref=(\w+)\]', o["snapshot"]).group(1)
            bad = await reg.execute("browser_click", {"ref": ref, "expect": {"text": "never-there"}})
            assert not bad.success
            stale = await reg.execute("browser_click", {"ref": ref})
            assert not stale.success and "Stale" in stale.error
            o = json.loads((await reg.execute("browser_snapshot", {})).output)
            ref = re.search(r'button "Show details"[^\n]*\[ref=(\w+)\]', o["snapshot"]).group(1)
            ok = await reg.execute("browser_click", {"ref": ref, "expect": {"text": "code-7781"}})
            assert ok.success and json.loads(ok.output)["verified"] is True
            foreign = await reg.execute("browser_open", {"url": f"http://localhost:{srv.server_port}/"})
            assert not foreign.success
        finally:
            browser.close()

    run(go())
    srv.shutdown()
    assert hits.count("/more") == 2 and hits.count("/") == 1
    profiles = list((tmp_path / "home" / "browser").glob("profile-*"))
    assert len(profiles) == 1
