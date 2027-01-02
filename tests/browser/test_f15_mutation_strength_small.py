"""F15 strengthening: fast tests of documented behaviour for the small browser modules (origins, snapshot, brain,
contracts, the package's register/close) and for the two lines F15 changed outside the package. No browser, no
network beyond a loopback fake of the local model."""
# ruff: noqa: RUF012
import asyncio
import http.server
import json
import logging
import sqlite3
import sys
import threading

import pytest

import tanishi
from tanishi import browser
from tanishi.browser import brain, contracts, origins, snapshot
from tanishi.core_state import l3
from tanishi.tools import register_all_tools, windows_auto
from tanishi.tools.registry import ToolRegistry

ORIGIN = "http://127.0.0.1:9"


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------------------------- origins

@pytest.mark.parametrize(("url", "want"), [
    ("http://h/", ("http", "h", 80)), ("https://h/", ("https", "h", 443)),
    ("ws://h/", ("http", "h", 80)), ("wss://h/", ("https", "h", 443)),
    ("HTTP://Example.COM./x", ("http", "example.com", 80)), ("  http://h:81/  ", ("http", "h", 81)),
    ("http://h:0/", ("http", "h", 0))])
def test_origin_of_reads_scheme_host_and_default_port(url, want):
    assert origins.origin_of(url) == want


@pytest.mark.parametrize("url", ["http://127.0.0.1:99999/", "http://[::1/", "ftp://h/", "ftp://h:21/", "http:///x",
                                 "http://u:p@h/", "http://:p@h/", "http://u@h/", "mailto:a@b", "h", "  ", "\t",
                                 "http://h/\n", "http://h/\r", "http://h/\x00", "http://h/\ta"])
def test_origin_of_refuses_what_is_not_a_plain_web_origin(url):
    assert origins.origin_of(url) is None
    assert not origins.is_allowed(url, origins.normalize(["http://h:80", "https://h", "http://127.0.0.1:9"]))


@pytest.mark.parametrize("bad", [5, None, 1.5, ("http://h/",), b"http://h/", ["http://h/"]])
def test_origin_of_refuses_non_strings_without_raising(bad):
    assert origins.origin_of(bad) is None
    assert origins.is_allowed(bad, origins.normalize(["http://h"])) is False


def test_normalize_keeps_plain_origins_and_drops_the_rest():
    assert origins.normalize(["http://h", "HTTP://H:80/", "https://h:8443", "nonsense", "", 5, None]) == frozenset(
        {("http", "h", 80), ("https", "h", 8443)})
    assert origins.normalize([]) == frozenset() and origins.normalize(None) == frozenset()


def test_a_scheme_or_port_difference_is_a_different_origin():
    allowed = origins.normalize(["http://h:80"])
    assert origins.is_allowed("http://h/x", allowed) and origins.is_allowed("ws://h/x", allowed)
    assert not origins.is_allowed("https://h/x", allowed) and not origins.is_allowed("http://h:81/", allowed)
    assert not origins.is_allowed("http://other/", allowed) and not origins.is_allowed("wss://h/", allowed)


# ---------------------------------------------------------------------------------------------- snapshot

def test_a_snapshot_is_clipped_only_past_the_limit():
    assert snapshot.MAX_SNAPSHOT_CHARS == 20_000
    exact = "a" * 20_000
    assert snapshot.mangle(exact, 1) == exact
    assert snapshot.mangle("a" * 20_001, 1) == exact + "\n... (snapshot clipped)"
    assert snapshot.mangle("a" * 19_999, 1) == "a" * 19_999


def test_refs_in_a_clipped_snapshot_still_carry_the_generation():
    raw = '- button "Go" [ref=e1]\n' + "x" * 25_000
    shown = snapshot.mangle(raw, 3)
    assert shown.startswith('- button "Go" [ref=e1v3]\n') and shown.endswith("(snapshot clipped)")


# ---------------------------------------------------------------------------------------------- the local brain

class _Ollama(http.server.BaseHTTPRequestHandler):
    reply: dict = {}
    seen: list = []

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        type(self).seen.append((self.path, json.loads(self.rfile.read(n))))
        body = json.dumps(type(self).reply).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture
def ollama(monkeypatch):
    handler = type("H", (_Ollama,), {"reply": {}, "seen": []})
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    monkeypatch.setenv("OLLAMA_BASE_URL", f"http://127.0.0.1:{srv.server_port}")
    monkeypatch.delenv("TANISHI_BROWSER_MODEL", raising=False)
    yield handler
    srv.shutdown()
    srv.server_close()


def test_chat_sends_one_non_streaming_json_request_and_returns_text_and_model(ollama):
    ollama.reply = {"model": "gemma3:4b", "message": {"role": "assistant", "content": '{"finish": 1}'}}
    msgs = [{"role": "user", "content": "hi"}]
    assert brain.chat(msgs) == ('{"finish": 1}', "gemma3:4b")
    (path, body), = ollama.seen
    assert path == "/api/chat"
    assert body == {"model": "gemma3:4b", "messages": msgs, "stream": False, "format": "json",
                    "options": {"temperature": 0}}


def test_chat_names_the_model_that_really_answered(ollama, monkeypatch):
    monkeypatch.setenv("TANISHI_BROWSER_MODEL", " qwen3:8b ")
    ollama.reply = {"model": "other:1b", "message": {"content": "x"}}
    assert brain.chat([]) == ("x", "other:1b")
    assert ollama.seen[0][1]["model"] == "qwen3:8b"


@pytest.mark.parametrize("named", [None, "", 5, ["m"]])
def test_chat_falls_back_to_the_asked_model_when_the_reply_names_none(ollama, monkeypatch, named):
    monkeypatch.setenv("TANISHI_BROWSER_MODEL", "qwen3:8b")
    ollama.reply = {"message": {"content": "x"}} if named is None else {"model": named, "message": {"content": "x"}}
    assert brain.chat([]) == ("x", "qwen3:8b")


def test_chat_falls_back_when_the_named_model_is_not_a_valid_brain_name(ollama):
    ollama.reply = {"model": "has space", "message": {"content": "x"}}
    assert brain.chat([]) == ("x", "gemma3:4b")


@pytest.mark.parametrize("content", [5, None, ["a"], {"a": 1}])
def test_chat_refuses_a_reply_without_text(ollama, content):
    ollama.reply = {"message": {"content": content}}
    with pytest.raises(brain.BrainError, match="no text"):
        brain.chat([])


def test_chat_reports_a_reply_of_the_wrong_shape_as_no_answer(ollama):
    ollama.reply = {"nothing": 1}
    with pytest.raises(brain.BrainError, match=r"did not answer \(KeyError\)"):
        brain.chat([])


def test_chat_reports_an_unreachable_model_as_no_answer(monkeypatch):
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:1")
    with pytest.raises(brain.BrainError, match=r"did not answer \(URLError\)"):
        brain.chat([])


@pytest.mark.parametrize("url", ["http://example.com:11434", "ftp://127.0.0.1:1", "http://127.0.0.1:1/path",
                                 "http://127.0.0.1:notaport"])
def test_chat_turns_a_bad_endpoint_into_a_brain_error(monkeypatch, url):
    monkeypatch.setenv("OLLAMA_BASE_URL", url)
    with pytest.raises(brain.BrainError) as e:
        brain.chat([])
    assert not isinstance(e.value.__cause__, ValueError) and "did not answer" not in str(e.value)


def test_chat_uses_the_documented_timeout_and_reply_cap(monkeypatch):
    seen = {}

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n):
            seen["n"] = n
            return b'{"message": {"content": "ok"}}'

    def fake_urlopen(req, timeout=None):
        seen["timeout"], seen["url"] = timeout, req.full_url
        return Resp()

    monkeypatch.setattr(brain.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:4321")
    assert brain.chat([]) == ("ok", "gemma3:4b")
    assert seen == {"n": 1_000_000, "timeout": 120, "url": "http://127.0.0.1:4321/api/chat"}
    assert brain.TIMEOUT_S == 120 and brain.MAX_REPLY_BYTES == 1_000_000


def test_model_name_is_the_env_model_or_the_default_and_never_a_cloud_one(monkeypatch):
    monkeypatch.delenv("TANISHI_BROWSER_MODEL", raising=False)
    assert brain.model_name() == "gemma3:4b"
    monkeypatch.setenv("TANISHI_BROWSER_MODEL", "  llama3:8b ")
    assert brain.model_name() == "llama3:8b"
    monkeypatch.setenv("TANISHI_BROWSER_MODEL", "")
    assert brain.model_name() == "gemma3:4b"
    for cloud in ("gpt-oss:120b-cloud", "minimax-m2:cloud"):
        monkeypatch.setenv("TANISHI_BROWSER_MODEL", cloud)
        with pytest.raises(brain.BrainError, match="local model"):
            brain.model_name()


def test_chat_refuses_a_cloud_model_before_any_request(monkeypatch):
    monkeypatch.setenv("TANISHI_BROWSER_MODEL", "gpt-oss:120b-cloud")
    monkeypatch.setattr(brain.urllib.request, "urlopen", lambda *a, **k: pytest.fail("a request was made"))
    with pytest.raises(brain.BrainError, match="local model"):
        brain.chat([])


def test_parse_reply_finds_the_first_json_object_amid_chatter():
    assert brain.parse_reply('sure: {"tool": "browser_snapshot", "args": {}} done') == {
        "tool": "browser_snapshot", "args": {}}
    assert brain.parse_reply('{{"a": 1}') == {"a": 1}
    assert brain.parse_reply('{ bad {"a": 1}') == {"a": 1}
    assert brain.parse_reply('{"a": 1} {"b": 2}') == {"a": 1}
    assert brain.parse_reply('x {"a": {"b": [1, 2]}}') == {"a": {"b": [1, 2]}}


@pytest.mark.parametrize("text", ["", "no json", "{ bad", "{", "}{", "[1, 2]", "{'a': 1}"])
def test_parse_reply_is_none_without_an_object(text):
    assert brain.parse_reply(text) is None


# ---------------------------------------------------------------------------------------------- contracts

_EXPECT = {"type": "object", "properties": {"text": {"type": "string"}, "url": {"type": "string"}},
           "additionalProperties": False}
_S = {"type": "string"}


def _schema(props, required):
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


_WANT = {
    "browser_open": ("browser.open", 30, l3.Permission.ALONE, 5, (1, 0.0, ()), l3.Idempotency.NONE,
                     _schema({"url": _S}, ["url"])),
    "browser_snapshot": ("browser.snapshot", 15, l3.Permission.ALONE, 1, (2, 0.5, ("timeout",)),
                         l3.Idempotency.PURE, _schema({}, [])),
    "browser_click": ("browser.click", 30, l3.Permission.GATED, 6, (1, 0.0, ()), l3.Idempotency.NONE,
                      _schema({"ref": _S, "expect": _EXPECT}, ["ref"])),
    "browser_fill": ("browser.fill", 30, l3.Permission.GATED, 6, (1, 0.0, ()), l3.Idempotency.NONE,
                     _schema({"ref": _S, "value": _S, "expect": _EXPECT}, ["ref", "value"])),
}


def test_the_four_contracts_are_exactly_as_documented():
    cs = contracts.browser_contracts("2027-01-01T00:00:00Z")
    assert [c.tool_name for c in cs] == list(contracts.TOOL_NAMES) == list(_WANT)
    for c in cs:
        name, timeout, perm, secs, (attempts, backoff, retry_on), idem, schema = _WANT[c.tool_name]
        assert (c.name, c.timeout_s, c.permission, c.cost.seconds, c.idempotency) == (name, timeout, perm, secs, idem)
        assert (c.retry.max_attempts, c.retry.backoff_s, c.retry.retry_on) == (attempts, backoff, retry_on)
        assert c.args_schema == schema
        assert (c.version, c.adapter, c.has_lookup, c.personal, c.migrated) == (
            1, "playwright", False, True, l3.MigrationStatus.CONTRACT)
        assert c.updated_at == "2027-01-01T00:00:00Z"
        assert c.cost.usd == 0 and c.cost.tokens == 0 and c.cost.brain_calls == 0
        assert len(c.verify) > 20 and len(c.description) > 20 and c.not_migrated_reason is None
    assert contracts.ADAPTER == "playwright"


def test_contracts_default_their_timestamp_to_now():
    before = l3.now_iso()
    cs = contracts.browser_contracts()
    assert all(before <= c.updated_at <= l3.now_iso() for c in cs)


def _rows(tmp_path, sql):
    conn = sqlite3.connect(str(tmp_path / "cs.db"))
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _record(monkeypatch, tmp_path, **kw):
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    monkeypatch.setattr(contracts, "RECORD_CALLS", True)
    base = {"capability": "browser.click", "status": "ok", "warden": "allow", "started_at": "2027-01-01T00:00:00Z",
                "finished_at": "2027-01-01T00:00:01Z", "duration_ms": 1234.5678}
    base.update(kw)
    contracts.record_call(**base)


def test_a_recorded_ok_call_keeps_every_field(tmp_path, monkeypatch):
    _record(monkeypatch, tmp_path, output={"url": "u", "snapshot": "abcde", "verified": True}, failure_kind="other",
            verification={"ok": 1, "checked": "saw it", "evidence": {"k": "v"}}, brain=l3.ollama("gemma3:4b"),
            model="gemma3:4b")
    (row,) = _rows(tmp_path, "select capability, contract_version, status, failure_kind, warden, output, "
                             "verification, cost, duration_ms, brain, model, personal, started_at, finished_at, "
                             "mission_id, attempt from capability_calls")
    assert row[:5] == ("browser.click", 1, "ok", None, "allow")  # an ok call never carries a failure kind
    assert json.loads(row[5]) == {"url": "u", "verified": True, "snapshot_chars": 5}  # the snapshot text is left out
    ver = json.loads(row[6])
    assert ver["ok"] is True and ver["checked"] == "saw it" and ver["evidence"] == {"k": "v"}
    assert ver["at"] == "2027-01-01T00:00:01Z"
    assert json.loads(row[7])["seconds"] == 1.235  # milliseconds to seconds, 3 places
    assert row[8:] == (1234.5678, "ollama:gemma3:4b", "gemma3:4b", 1, "2027-01-01T00:00:00Z", "2027-01-01T00:00:01Z",
                       None, 1)


def test_a_recorded_failed_call_keeps_its_failure_kind_and_no_verification(tmp_path, monkeypatch):
    _record(monkeypatch, tmp_path, status="failed", failure_kind="denied", output={"url": "u"})
    (row,) = _rows(tmp_path, "select status, failure_kind, output, verification, brain, model from capability_calls")
    assert row[:2] == ("failed", "denied") and row[3:] == (None, None, None)
    assert json.loads(row[2]) == {"url": "u"}


def test_a_recorded_call_without_evidence_gets_an_empty_evidence_dict(tmp_path, monkeypatch):
    _record(monkeypatch, tmp_path, verification={"ok": False, "checked": "c"})
    (row,) = _rows(tmp_path, "select verification, output from capability_calls")
    assert json.loads(row[0]) == {"ok": False, "checked": "c", "evidence": {}, "at": "2027-01-01T00:00:01Z"}
    assert row[1] is None


def test_a_non_dict_output_is_recorded_as_it_is(tmp_path, monkeypatch):
    _record(monkeypatch, tmp_path, output=["a", 1])
    assert json.loads(_rows(tmp_path, "select output from capability_calls")[0][0]) == ["a", 1]
    assert contracts._trim("text") == "text" and contracts._trim({"a": 1}) == {"a": 1}
    assert contracts._trim({"snapshot": "xyz", "b": 2}) == {"b": 2, "snapshot_chars": 3}


def test_each_recorded_call_is_also_one_event(tmp_path, monkeypatch):
    _record(monkeypatch, tmp_path, output={"url": "u"})
    (ev,) = _rows(tmp_path, "select kind, actor, payload from events where kind = 'capability_call'")
    assert ev[:2] == ("capability_call", "l3.f15")
    assert json.loads(ev[2])["capability"] == "browser.click"


def test_nothing_is_recorded_when_recording_is_off(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "cs.db"))
    monkeypatch.setattr(contracts, "RECORD_CALLS", False)
    contracts.record_call(capability="browser.click", status="ok", warden="allow", started_at="a", finished_at="b",
                          duration_ms=1.0)
    assert not (tmp_path / "cs.db").exists()


def test_a_broken_event_write_does_not_lose_the_call_row_and_is_logged(tmp_path, monkeypatch, caplog):
    from tanishi.core_state import events

    def boom(*a, **k):
        raise RuntimeError("no event")

    monkeypatch.setattr(events, "emit", boom)
    with caplog.at_level(logging.WARNING, logger=contracts.logger.name):
        _record(monkeypatch, tmp_path)
    assert len(_rows(tmp_path, "select id from capability_calls")) == 1
    assert [r.getMessage() for r in caplog.records] == ["capability_call event not written: RuntimeError"]


def test_a_broken_record_never_raises_and_says_so(tmp_path, monkeypatch, caplog):
    from tanishi.capabilities import store

    def boom(rec):
        raise RuntimeError("disk full")

    monkeypatch.setattr(store, "record_call", boom)
    with caplog.at_level(logging.WARNING, logger=contracts.logger.name):
        _record(monkeypatch, tmp_path)
    assert [r.getMessage() for r in caplog.records] == ["capability call not recorded: RuntimeError: disk full"]


def test_a_bad_status_is_swallowed_and_logged(tmp_path, monkeypatch, caplog):
    with caplog.at_level(logging.WARNING, logger=contracts.logger.name):
        _record(monkeypatch, tmp_path, status="nonsense")
    assert len(caplog.records) == 1 and "not recorded" in caplog.records[0].getMessage()
    assert not (tmp_path / "cs.db").exists() or _rows(tmp_path, "select id from capability_calls") == []


# ---------------------------------------------------------------------------------------------- the package

def test_register_takes_its_origins_by_keyword_only():
    with pytest.raises(TypeError):
        browser.register(ToolRegistry(), [ORIGIN])  # type: ignore[misc]


def test_current_is_the_newest_registration_and_a_new_one_closes_the_old(monkeypatch):
    closed = []
    monkeypatch.setattr(browser, "_CURRENT", (None, None))
    r1, r2 = ToolRegistry(), ToolRegistry()
    assert browser.current() == (None, None)
    browser.close()  # nothing registered: nothing to close, and no error
    browser.register(r1, allowed_origins=[ORIGIN])
    reg, h1 = browser.current()
    assert reg is r1 and h1.allowed_origins == [ORIGIN]
    monkeypatch.setattr(h1, "close", lambda: closed.append("h1"))
    browser.register(r2, allowed_origins=[ORIGIN + "1"])
    reg, h2 = browser.current()
    assert reg is r2 and h2 is not h1 and closed == ["h1"]
    monkeypatch.setattr(h2, "close", lambda: closed.append("h2"))
    browser.close()
    assert closed == ["h1", "h2"]
    assert sorted(browser.__all__) == ["close", "current", "register", "run_task"]


def test_the_first_registration_closes_nothing(monkeypatch):
    monkeypatch.setattr(browser, "_CURRENT", (None, None))
    browser.register(ToolRegistry(), allowed_origins=[])
    browser.close()


# ---------------------------------------------------------------------------------------------- tools/__init__

def test_a_missing_browser_package_is_listed_not_raised(monkeypatch):
    monkeypatch.delattr(tanishi, "browser")
    monkeypatch.setitem(sys.modules, "tanishi.browser", None)
    info = register_all_tools(None, ToolRegistry())
    assert "browser" in info["missing_packs"] and "browser" not in info["loaded_packs"]


def test_the_owners_origins_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("TANISHI_BROWSER_ORIGINS", " http://127.0.0.1:7 , ,http://127.0.0.1:8,")
    monkeypatch.delenv("TANISHI_OFFLINE", raising=False)
    info = register_all_tools(None, ToolRegistry())
    assert "browser" in info["loaded_packs"]
    _, hands = browser.current()
    assert hands.allowed_origins == ["http://127.0.0.1:7", "http://127.0.0.1:8"]
    browser.close()


def test_a_failure_registering_contracts_is_logged_with_its_traceback_and_tools_still_load(monkeypatch, caplog):
    from tanishi.capabilities import builtin

    def boom(registry):
        raise RuntimeError("no contracts")

    monkeypatch.setattr(builtin, "register_builtin", boom)
    with caplog.at_level(logging.WARNING):
        info = register_all_tools(None, ToolRegistry())
    assert info["tools_registered"] > 4
    (rec,) = [r for r in caplog.records if "capability contracts could not be registered" in r.getMessage()]
    assert rec.exc_info and rec.exc_info[0] is RuntimeError
    browser.close()


# ---------------------------------------------------------------------------------------------- windows_auto

def test_open_app_reports_a_slow_start_as_still_loading_on_windows(monkeypatch):
    class Proc:
        async def communicate(self):
            raise TimeoutError

    async def fake_shell(cmd, **kw):
        fake_shell.cmd = cmd
        return Proc()

    monkeypatch.setattr(windows_auto.platform, "system", lambda: "Windows")
    monkeypatch.setattr(asyncio, "create_subprocess_shell", fake_shell)
    assert run(windows_auto.open_app("Notepad")) == "Opened Notepad (still loading)"
    assert fake_shell.cmd == windows_auto.WINDOWS_APPS["notepad"]


def test_open_app_reports_any_other_failure_as_a_failure(monkeypatch):
    async def fake_shell(cmd, **kw):
        raise OSError("no shell")

    monkeypatch.setattr(windows_auto.platform, "system", lambda: "Windows")
    monkeypatch.setattr(asyncio, "create_subprocess_shell", fake_shell)
    res = run(windows_auto.open_app("Notepad"))
    assert type(res).__name__ == "ToolFailure" and "Failed to open Notepad: no shell" in res


def test_open_app_says_opened_when_the_shell_returns(monkeypatch):
    class Proc:
        async def communicate(self):
            return b"", b""

    async def fake_shell(cmd, **kw):
        return Proc()

    monkeypatch.setattr(windows_auto.platform, "system", lambda: "Windows")
    monkeypatch.setattr(asyncio, "create_subprocess_shell", fake_shell)
    assert run(windows_auto.open_app("Notepad")) == "Opened Notepad"

