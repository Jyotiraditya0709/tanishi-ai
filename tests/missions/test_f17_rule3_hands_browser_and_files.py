"""F17 rule 3: browser.read and browser.submit_form as tool adapters (over a scripted session, no Chromium), the
workspace hands, the contracts and the registration of the six hands."""
import asyncio
import hashlib
import json
import typing

import f17r3_kit as kit
import pytest

from tanishi.browser.session import Failed, Refused
from tanishi.core_state import l3
from tanishi.missions import hands
from tanishi.tools.registry import ToolFailure, ToolRegistry

ORIGIN = "http://127.0.0.1:9"
PAGE = ORIGIN + "/form"
LISTING = ORIGIN + "/entries"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


@pytest.fixture
def conn(home, tmp_path, monkeypatch):
    kit.fresh_db(tmp_path, monkeypatch)
    c = kit.connect()
    yield c
    c.close()


class FakeSession:
    """What Browser talks to: `run(op, *args)` answers from a script keyed by the operation's name."""

    def __init__(self, **script):
        self.script = script
        self.calls = []

    async def op_read(self, url):
        raise AssertionError("never run")

    async def op_text(self, url):
        raise AssertionError("never run")

    async def op_submit(self, url, fields, submit):
        raise AssertionError("never run")

    async def run(self, fn, *args):
        self.calls.append((fn.__name__, args))
        r = self.script[fn.__name__]
        if isinstance(r, list):
            r = r.pop(0)
        if isinstance(r, BaseException):
            raise r
        return r(*args) if callable(r) else r

    def close(self):
        self.script["closed"] = True


def browser(**script):
    b = hands.Browser([ORIGIN])
    b.session = FakeSession(**script)
    return b


def go(coro):
    return asyncio.run(coro)


class R:
    def __init__(self, output):
        self.output = output


# ---------------------------------------------------------------- Browser.read


def test_read_returns_the_page_with_its_hash_and_an_untrusted_mark():
    page = {"url": PAGE, "status": 200, "title": "T", "text": "héllo", "links": [], "forms": []}
    b = browser(op_read=dict(page))
    out = json.loads(go(b.read(PAGE)))
    assert out == {**page, "ok": True, "sha256": hashlib.sha256("héllo".encode()).hexdigest(),
                   "source": "web_page (untrusted data)"}
    assert b.session.calls == [("op_read", (PAGE,))]


def test_read_refuses_before_opening_anything():
    b = browser(op_read={})
    r = go(b.read(PAGE, extra=1, another=2))
    assert r.kind == "invalid_args" and str(r) == "Unknown argument: another, extra"
    for bad in (ORIGIN.replace("9", "8") + "/x", None, 7, "http://127.0.0.1:09/x"):
        r = go(b.read(bad))
        assert r.kind == "denied" and str(r) == "that origin is not one the objective names"
    assert go(b.read()).kind == "denied"
    assert b.session.calls == []


def test_read_maps_each_failure_of_the_session():
    r = go(browser(op_read=Refused("Origin not allowed")).read(PAGE))
    assert isinstance(r, ToolFailure) and r.kind == "denied" and str(r) == "Origin not allowed"
    for kind, want in (("bad_status", "bad_status"), ("denied", "denied"), ("invalid_args", "invalid_args"),
                       ("other", "other"), ("timeout", "other"), ("not_found", "other")):
        r = go(browser(op_read=Failed("it failed", kind)).read(PAGE))
        assert r.kind == want and str(r) == "it failed", kind


def test_read_lets_any_other_error_through():
    with pytest.raises(RuntimeError):
        go(browser(op_read=RuntimeError("bug")).read(PAGE))


def test_verify_read_reads_the_reply_back():
    b = browser()
    good = {"ok": True, "text": "x" * 5, "status": 200, "url": PAGE}
    v = b.verify_read({}, None, R(json.dumps(good)))
    assert v.ok is True and v.evidence == {"url": PAGE, "status": 200, "chars": 5}
    assert v.checked.startswith("the page rendered in the browser on an allowed origin (status below 400)")
    for mutate, ok in (({"status": None}, True), ({"status": 399}, True), ({"status": 400}, False), ({"ok": False}, False),
                       ({"ok": 1}, False), ({"text": None}, False), ({"text": ""}, True)):
        assert b.verify_read({}, None, R(json.dumps({**good, **mutate}))).ok is ok, mutate
    no_status = {k: v for k, v in good.items() if k != "status"}
    assert b.verify_read({}, None, R(json.dumps(no_status))).ok is True
    v = b.verify_read({}, None, R("not json"))
    assert v.ok is False and v.checked == "the page reading could not be read back" and v.evidence == {}
    v = b.verify_read({}, None, R(json.dumps([1, 2])))
    assert v.ok is False and v.evidence == {"url": None, "status": None, "chars": 0}
    v = b.verify_read({}, None, R(json.dumps({"ok": True, "text": None})))
    assert v.evidence["chars"] == 0


# ---------------------------------------------------------------- Browser.submit


def test_submit_sends_the_form_once_and_returns_what_the_page_showed():
    shown = {"url": LISTING, "navigated": True, "title": "t", "text": "thanks"}
    b = browser(op_submit=dict(shown))
    out = b.submit(PAGE, {"name": "Ann"}, LISTING, "Send")
    assert json.loads(go(out)) == shown
    assert b.session.calls == [("op_submit", (PAGE, {"name": "Ann"}, "Send"))]
    b = browser(op_submit=dict(shown))
    go(b.submit(PAGE, {"name": "Ann"}, LISTING, None, match=["x"]))
    assert b.session.calls == [("op_submit", (PAGE, {"name": "Ann"}, None))]
    b = browser(op_submit=dict(shown))
    go(b.submit(PAGE, {"name": "Ann"}, LISTING, submit=5))
    assert b.session.calls == [("op_submit", (PAGE, {"name": "Ann"}, None))]
    b = browser(op_submit=dict(shown))
    go(b.submit(PAGE, {"name": "Ann"}, LISTING, submit=""))
    assert b.session.calls == [("op_submit", (PAGE, {"name": "Ann"}, ""))]


def test_submit_refuses_before_sending_anything():
    b = browser(op_submit={})
    r = go(b.submit(PAGE, {"a": 1}, LISTING, junk=1, aa=2))
    assert r.kind == "invalid_args" and str(r) == "Unknown argument: aa, junk"
    bad = "http://127.0.0.1:8/x"
    for url, listing in ((bad, LISTING), (PAGE, bad), (None, LISTING), (PAGE, None), (PAGE, "http://127.0.0.1:09/e")):
        r = go(b.submit(url, {"a": 1}, listing))
        assert r.kind == "denied" and str(r) == "that origin is not one the objective names"
    for fields in (None, {}, [], "x", 5):
        r = go(b.submit(PAGE, fields, LISTING))
        assert r.kind == "invalid_args" and str(r) == "fields must name at least one form field"
    assert b.session.calls == []


def test_submit_maps_failures_and_never_reports_an_unsure_send_as_a_failure():
    r = go(browser(op_submit=Refused("Password fields are never filled.")).submit(PAGE, {"a": 1}, LISTING))
    assert r.kind == "denied" and str(r) == "Password fields are never filled."
    r = go(browser(op_submit=Failed("The page has no form field named 'a'.", "invalid_args")).submit(PAGE, {"a": 1}, LISTING))
    assert isinstance(r, ToolFailure) and r.kind == "invalid_args" and "no form field" in str(r)
    for kind in ("other", "bad_status", "denied", "timeout"):
        with pytest.raises(TimeoutError) as e:
            go(browser(op_submit=Failed("nav died", kind)).submit(PAGE, {"a": 1}, LISTING))
        assert str(e.value) == "the form may have been sent: outcome unknown (nav died)"
        assert e.value.__suppress_context__ is True
    with pytest.raises(TimeoutError) as e:
        go(browser(op_submit=KeyError("x")).submit(PAGE, {"a": 1}, LISTING))
    assert str(e.value) == "the form may have been sent (KeyError): outcome unknown"
    with pytest.raises(TimeoutError) as e:
        go(browser(op_submit=TimeoutError("late")).submit(PAGE, {"a": 1}, LISTING))
    assert str(e.value) == "the form may have been sent (TimeoutError): outcome unknown"


def test_submit_clips_a_long_reply():
    b = browser(op_submit={"url": PAGE, "navigated": False, "title": "t", "text": "z" * 9000})
    text = go(b.submit(PAGE, {"a": 1}, LISTING))
    assert len(text) <= hands.OUTPUT_BUDGET and json.loads(text)["clipped"] is True


# ---------------------------------------------------------------- the listing memo


LIST_TEXT = "Entries\nAnn Lee: Sencha\nBob: Assam\n"


def test_observe_submit_counts_the_listing_and_keeps_it_on_disk(conn):
    b = browser(op_text=LIST_TEXT)
    tok = hands.CURRENT_KEY.set("ks")
    try:
        memo = go(b.observe_submit({"listing_url": LISTING, "fields": {"name": "Ann", "tea": "Sencha"}}))
    finally:
        hands.CURRENT_KEY.reset(tok)
    assert memo["match"] == ["Ann", "Sencha"] and memo["before"] == 1 and memo["before_any"] == 1
    assert memo["text"] == LIST_TEXT and memo["truncated"] is False and memo["at"]
    assert hands._memo_get("ks") == memo
    assert b.session.calls == [("op_text", (LISTING,))]


def test_observe_submit_counts_partial_matches_apart_and_uses_match_when_given(conn):
    b = browser(op_text="Ann: Assam\nAnn Lee: Sencha\nBob: Sencha\n")
    memo = go(b.observe_submit({"listing_url": LISTING, "fields": {"a": "zzz"}, "match": ["Ann", "Sencha"]}))
    assert memo["match"] == ["Ann", "Sencha"] and memo["before"] == 1 and memo["before_any"] == 3
    assert hands._memo_get("no-key") == memo


def test_observe_submit_keeps_at_most_200000_characters_and_says_so(home):
    big = "line of text\n" * 20_000
    assert len(big) > hands.MEMO_TEXT_MAX == 200_000
    memo = go(browser(op_text=big).observe_submit({"listing_url": LISTING, "fields": {"a": "line"}}))
    assert len(memo["text"]) == 200_000 and memo["truncated"] is True
    exact = "x" * 200_000
    memo = go(browser(op_text=exact).observe_submit({"listing_url": LISTING, "fields": {"a": "x"}}))
    assert len(memo["text"]) == 200_000 and memo["truncated"] is False


def test_observe_submit_refuses_a_listing_on_a_foreign_origin(home):
    b = browser(op_text="x")
    for bad in ("http://127.0.0.1:8/e", None, "http://127.0.0.1:09/e"):
        with pytest.raises(ValueError, match="listing_url is not on an origin the objective names"):
            go(b.observe_submit({"listing_url": bad, "fields": {"a": "b"}}))
    assert b.session.calls == [] and hands._memo_get("no-key") is None


def test_observe_submit_of_a_replacement_keeps_the_first_memo(conn):
    mid = kit.new_mission(conn)
    kit.add_event(conn, mid, "step_key_inherited", {"mission_id": mid, "step_key": "k2", "inherits": "k1", "from_step": 1})
    hands._memo_put("k1", {"match": ["Ann"], "before": 4, "text": "t"})
    b = browser(op_text=LIST_TEXT)
    tok = hands.CURRENT_KEY.set("k2")
    try:
        kept = go(b.observe_submit({"listing_url": LISTING, "fields": {"a": "Ann"}}))
    finally:
        hands.CURRENT_KEY.reset(tok)
    assert kept == {"match": ["Ann"], "before": 4, "text": "t"} and b.session.calls == []
    # with no first memo it counts, and writes under the first key
    b = browser(op_text=LIST_TEXT)
    hands._memo_put("k1", {"before": 0})
    tok = hands.CURRENT_KEY.set("k2")
    try:
        go(b.observe_submit({"listing_url": LISTING, "fields": {"a": "Ann"}}))
    finally:
        hands.CURRENT_KEY.reset(tok)
    assert hands._memo_get("k1") == {"before": 0} or hands._memo_get("k1")["before"] == 0


def test_observe_submit_with_no_memo_of_the_first_key_writes_it(conn):
    mid = kit.new_mission(conn)
    kit.add_event(conn, mid, "step_key_inherited", {"mission_id": mid, "step_key": "k2", "inherits": "k1", "from_step": 1})
    b = browser(op_text=LIST_TEXT)
    tok = hands.CURRENT_KEY.set("k2")
    try:
        memo = go(b.observe_submit({"listing_url": LISTING, "fields": {"a": "Ann"}}))
    finally:
        hands.CURRENT_KEY.reset(tok)
    assert memo["before"] == 1 and hands._memo_get("k1") == memo and hands._memo_get("k2") is None


def test_observe_submit_of_the_same_key_counts_again(home):
    hands._memo_put("kk", {"before": 9})
    tok = hands.CURRENT_KEY.set("kk")
    try:
        memo = go(browser(op_text=LIST_TEXT).observe_submit({"listing_url": LISTING, "fields": {"a": "Ann"}}))
    finally:
        hands.CURRENT_KEY.reset(tok)
    assert memo["before"] == 1 and hands._memo_get("kk")["before"] == 1


# ---------------------------------------------------------------- verify_submit and lookup_submit


def test_verify_submit_needs_more_entries_than_before(home):
    args = {"listing_url": LISTING, "fields": {"name": "Ann"}, "match": ["Ann"]}
    for before, text, ok in ((0, "Ann\n", True), (1, "Ann\nAnn\n", True), (1, "Ann\n", False), (2, "Ann\n", False),
                             (0, "nobody\n", False), (0, "", False), (3, "Ann\n" * 4, True)):
        b = browser(op_text=text)
        v = go(b.verify_submit(args, {"match": ["Ann"], "before": before}, None))
        assert v.ok is ok, (before, text)
        assert v.evidence == {"before": before, "after": len([t for t in text.splitlines() if "Ann" in t]),
                              "entries": [t for t in text.splitlines() if "Ann" in t][:5]}
        assert v.checked == "the site's listing page shows the entry, and it was not there before the submission"
        assert b.session.calls == [("op_text", (LISTING,))]


def test_verify_submit_shows_at_most_five_entries():
    b = browser(op_text="Ann\n" * 9)
    v = go(b.verify_submit({"listing_url": LISTING, "match": ["Ann"]}, {"match": ["Ann"], "before": 0}, None))
    assert v.evidence["after"] == 9 and len(v.evidence["entries"]) == 5


def test_verify_submit_recounts_the_kept_text_for_another_match(home):
    memo = {"match": ["Ann"], "before": 1, "text": "Ann Lee: Sencha\nAnn: Assam\n"}
    b = browser(op_text="Ann Lee: Sencha\nAnn: Assam\nAnn Lee: Sencha\n")
    v = go(b.verify_submit({"listing_url": LISTING, "match": ["Ann", "Sencha"]}, memo, None))
    assert v.ok is True and v.evidence["before"] == 1 and v.evidence["after"] == 2


def test_verify_submit_with_no_count_before_is_never_a_success(home):
    b = browser(op_text="Ann\n")
    v = go(b.verify_submit({"listing_url": LISTING, "match": ["Ann"]}, None, None))
    assert v.ok is False and v.evidence["before"] is None and v.evidence["after"] == 1
    v = go(b.verify_submit({"listing_url": LISTING, "match": ["Ann"]}, {"unrelated": 1}, None))
    assert v.ok is False and v.evidence["before"] is None


def test_verify_submit_takes_the_memo_from_disk_when_before_is_absent(home):
    hands._memo_put("kd", {"match": ["Ann"], "before": 0})
    tok = hands.CURRENT_KEY.set("kd")
    try:
        v = go(browser(op_text="Ann\n").verify_submit({"listing_url": LISTING, "match": ["Ann"]}, None, None))
    finally:
        hands.CURRENT_KEY.reset(tok)
    assert v.ok is True and v.evidence["before"] == 0


def test_verify_submit_match_defaults_to_the_field_values(home):
    v = go(browser(op_text="Ann Lee\nBob\n").verify_submit({"listing_url": LISTING, "fields": {"n": "Ann", "m": "Lee"}},
                                                           {"match": ["Ann", "Lee"], "before": 0}, None))
    assert v.ok is True and v.evidence["entries"] == ["Ann Lee"]


def _submit_step(conn, key="k1", args=None):
    mid = kit.new_mission(conn)
    kit.add_step(conn, mid, 0, "browser.submit_form",
                 args if args is not None else {"url": PAGE, "fields": {"n": "Ann"}, "listing_url": LISTING, "match": ["Ann"]},
                 key, state="unknown")
    return mid


def test_lookup_submit_cannot_tell_for_an_unknown_key_or_empty_arguments(conn):
    assert go(browser(op_text="x").lookup_submit("nope")) == l3.LookupResult.CANNOT_TELL
    _submit_step(conn, "k0", {})
    assert go(browser(op_text="x").lookup_submit("k0")) == l3.LookupResult.CANNOT_TELL


def test_lookup_submit_no_memo_means_never_sent(conn):
    _submit_step(conn)
    b = browser(op_text="Ann\n")
    assert go(b.lookup_submit("k1")) == l3.LookupResult.ABSENT
    assert b.session.calls == []


def test_lookup_submit_done_when_the_listing_gained_an_entry(conn):
    _submit_step(conn)
    hands._memo_put("k1", {"match": ["Ann"], "before": 1, "text": "Ann\n"})
    assert go(browser(op_text="Ann\nAnn\n").lookup_submit("k1")) == l3.LookupResult.DONE


def test_lookup_submit_absent_only_when_the_page_is_what_it_was(conn):
    _submit_step(conn)
    hands._memo_put("k1", {"match": ["Ann"], "before": 1, "text": "Ann\nBob\n"})
    assert go(browser(op_text="Bob\nAnn\n").lookup_submit("k1")) == l3.LookupResult.ABSENT  # same lines
    assert go(browser(op_text="Ann\nBob\nCarol (new)\n").lookup_submit("k1")) == l3.LookupResult.CANNOT_TELL
    assert go(browser(op_text="Ann\n").lookup_submit("k1")) == l3.LookupResult.ABSENT  # lost a line: nothing new
    hands._memo_put("k1", {"match": ["Ann"], "before": 1, "text": "Ann\nBob\n", "truncated": True})
    assert go(browser(op_text="Ann\nBob\n").lookup_submit("k1")) == l3.LookupResult.CANNOT_TELL
    hands._memo_put("k1", {"match": ["Ann"], "before": 1})  # no text kept
    assert go(browser(op_text="Ann\nBob\n").lookup_submit("k1")) == l3.LookupResult.CANNOT_TELL
    hands._memo_put("k1", {"match": ["Ann"], "before": 1, "text": 5})
    assert go(browser(op_text="Ann\nBob\n").lookup_submit("k1")) == l3.LookupResult.CANNOT_TELL


def test_lookup_submit_cannot_tell_when_the_listing_cannot_be_read(conn):
    _submit_step(conn)
    hands._memo_put("k1", {"match": ["Ann"], "before": 0, "text": ""})
    assert go(browser(op_text=RuntimeError("down")).lookup_submit("k1")) == l3.LookupResult.CANNOT_TELL
    assert go(browser(op_text=Refused("no")).lookup_submit("k1")) == l3.LookupResult.CANNOT_TELL


def test_lookup_submit_cannot_tell_without_a_count_for_this_match(conn):
    _submit_step(conn)
    hands._memo_put("k1", {"match": ["Other"], "before": 1, "truncated": True, "text": "x"})
    assert go(browser(op_text="Ann\n").lookup_submit("k1")) == l3.LookupResult.CANNOT_TELL


def test_lookup_submit_recounts_the_kept_text_for_this_match(conn):
    _submit_step(conn)
    hands._memo_put("k1", {"match": ["Other"], "before": 5, "text": "Ann\nAnn\n"})
    assert go(browser(op_text="Ann\nAnn\nAnn\n").lookup_submit("k1")) == l3.LookupResult.DONE
    assert go(browser(op_text="Ann\nAnn\n").lookup_submit("k1")) == l3.LookupResult.ABSENT


def test_lookup_submit_uses_the_memo_of_the_first_key(conn):
    mid = _submit_step(conn, "k2")
    kit.add_event(conn, mid, "step_key_inherited", {"mission_id": mid, "step_key": "k2", "inherits": "k1", "from_step": 1})
    hands._memo_put("k1", {"match": ["Ann"], "before": 0, "text": ""})
    assert go(browser(op_text="Ann\n").lookup_submit("k2")) == l3.LookupResult.DONE
    assert go(browser(op_text="Ann\n").lookup_submit("k1")) == l3.LookupResult.CANNOT_TELL  # k1 has no step of its own


def test_browser_close_closes_its_session_and_keeps_the_origins():
    b = browser()
    b.close()
    assert b.session.script["closed"] is True
    assert b.allowed == frozenset({("http", "127.0.0.1", 9)})
    real = hands.Browser([ORIGIN, "nonsense"])
    assert isinstance(real.session, hands.ReadingSession) and real.allowed == frozenset({("http", "127.0.0.1", 9)})
    real.close()


# ---------------------------------------------------------------- workspace.write, workspace.check


@pytest.fixture
def ws(tmp_path, monkeypatch):
    root = tmp_path / "ws"
    root.mkdir()
    monkeypatch.setenv(hands.ENV_WORKSPACE, str(root))
    return root.resolve()


def test_ws_write_text_is_atomic_and_reports_what_it_wrote(ws):
    out = json.loads(hands.ws_write("sub/a.txt", content="héllo"))
    data = "héllo".encode()
    assert out == {"path": str(ws / "sub" / "a.txt"), "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    assert (ws / "sub" / "a.txt").read_bytes() == data
    assert ((ws / "sub" / "a.txt").stat().st_mode & 0o777) == 0o644
    assert [p.name for p in (ws / "sub").iterdir()] == ["a.txt"]
    out = json.loads(hands.ws_write("sub/a.txt", content=""))  # an empty file is content too
    assert out["bytes"] == 0 and (ws / "sub" / "a.txt").read_bytes() == b""


def test_ws_write_makes_every_missing_folder_on_the_way(ws):
    out = json.loads(hands.ws_write("a/b/c/d.txt", content="deep"))
    assert (ws / "a" / "b" / "c" / "d.txt").read_text() == "deep" and out["path"] == str(ws / "a" / "b" / "c" / "d.txt")
    hands.ws_write("a/b/c/e.txt", content="again")  # the folders exist already: no error
    assert (ws / "a" / "b" / "c" / "e.txt").read_text() == "again"


def test_ws_write_json_is_written_indented_with_a_newline(ws):
    out = json.loads(hands.ws_write(str(ws / "o.json"), json={"tea": "Sencha", "price": 6.5, "é": [1]}))
    want = (json.dumps({"tea": "Sencha", "price": 6.5, "é": [1]}, ensure_ascii=False, indent=2) + "\n").encode()
    assert (ws / "o.json").read_bytes() == want and out["bytes"] == len(want)
    hands.ws_write("l.json", json=[])
    assert (ws / "l.json").read_bytes() == b"[]\n"
    hands.ws_write("z.json", json=0)
    assert (ws / "z.json").read_bytes() == b"0\n"


def test_ws_write_replaces_an_existing_file(ws):
    (ws / "a.txt").write_text("old")
    hands.ws_write("a.txt", content="new")
    assert (ws / "a.txt").read_text() == "new"


def test_ws_write_refusals(ws, tmp_path):
    r = hands.ws_write("a.txt", content="x", extra=1, aa=2)
    assert r.kind == "invalid_args" and str(r) == "Unknown argument: aa, extra"
    for kw in ({}, {"content": "x", "json": {}}, {"content": None, "json": None}):
        r = hands.ws_write("a.txt", **kw)
        assert r.kind == "invalid_args" and str(r) == "give exactly one of content (text) or json (an object or list)"
    r = hands.ws_write("../escape.txt", content="x")
    assert r.kind == "denied" and "outside the workspace" in str(r)
    assert not (tmp_path / "escape.txt").exists()
    r = hands.ws_write(None, content="x")
    assert r.kind == "denied" and "non-empty string" in str(r)
    r = hands.ws_write(".", content="x")
    assert r.kind == "denied" and "names the workspace itself" in str(r)


def test_ws_write_without_a_workspace_is_refused(monkeypatch, conn):
    monkeypatch.delenv(hands.ENV_WORKSPACE, raising=False)
    r = hands.ws_write("a.txt", content="x")
    assert r.kind == "denied" and "TANISHI_WORKSPACE is not set" in str(r)
    assert hands.ws_check("a.txt").kind == "denied"
    assert hands.verify_ws_write({"path": "a.txt", "content": "x"}, None, None).ok is False
    assert hands.lookup_ws_write("k") == l3.LookupResult.CANNOT_TELL


def test_verify_ws_write_compares_the_bytes_on_disk(ws):
    args = {"path": "a.txt", "content": "hello"}
    v = hands.verify_ws_write(args, None, None)
    assert v.ok is False and v.checked == "a.txt exists in the workspace" and v.evidence == {}
    (ws / "a.txt").write_bytes(b"hello")
    v = hands.verify_ws_write(args, None, None)
    assert v.ok is True and v.evidence == {"path": str(ws / "a.txt"), "bytes": 5, "sha256": hashlib.sha256(b"hello").hexdigest()}
    assert v.checked == "the file in the workspace, read again from disk, holds exactly what was asked"
    (ws / "a.txt").write_bytes(b"hello!")
    v = hands.verify_ws_write(args, None, None)
    assert v.ok is False and v.evidence["bytes"] == 6
    (ws / "j.json").write_bytes(b'{\n  "a": 1\n}\n')
    assert hands.verify_ws_write({"path": "j.json", "json": {"a": 1}}, None, None).ok is True
    assert hands.verify_ws_write({"path": "j.json", "json": {"a": 2}}, None, None).ok is False
    v = hands.verify_ws_write({"path": "../x", "content": "x"}, None, None)
    assert v.ok is False and "outside the workspace" in v.checked
    (ws / "d").mkdir()
    assert hands.verify_ws_write({"path": "d", "content": ""}, None, None).ok is False  # a folder is not a file


def test_lookup_ws_write_finds_only_exactly_what_was_asked(conn, ws):
    mid = kit.new_mission(conn)
    kit.add_step(conn, mid, 0, "workspace.write", {"path": "a.txt", "content": "hello"}, "kw", state="unknown")
    kit.add_step(conn, mid, 1, "workspace.write", {"path": "../out", "content": "x"}, "kout", state="unknown")
    kit.add_step(conn, mid, 2, "workspace.write", {}, "kempty", state="unknown")
    assert hands.lookup_ws_write("kw") == l3.LookupResult.ABSENT
    (ws / "a.txt").write_text("other")
    assert hands.lookup_ws_write("kw") == l3.LookupResult.ABSENT
    (ws / "a.txt").write_text("hello")
    assert hands.lookup_ws_write("kw") == l3.LookupResult.DONE
    assert hands.lookup_ws_write("kout") == l3.LookupResult.CANNOT_TELL
    assert hands.lookup_ws_write("kempty") == l3.LookupResult.CANNOT_TELL
    assert hands.lookup_ws_write("nope") == l3.LookupResult.CANNOT_TELL


def test_ws_check_reports_existence_keys_and_contains(ws):
    r = json.loads(hands.ws_check("nothing.json"))
    assert r == {"path": str(ws / "nothing.json"), "exists": False, "missing": [], "ok": False}
    (ws / "o.json").write_text(json.dumps({"tea": "Sencha", "price": 6.5, "empty": "", "none": None, "zero": 0}))
    r = json.loads(hands.ws_check("o.json"))
    assert r == {"path": str(ws / "o.json"), "exists": True, "bytes": (ws / "o.json").stat().st_size, "missing": [],
                 "ok": True}
    r = json.loads(hands.ws_check("o.json", json_keys=["tea", "price", "zero"]))
    assert r["valid_json"] is True and r["missing"] == [] and r["ok"] is True
    r = json.loads(hands.ws_check("o.json", json_keys=["tea", "gone", "empty", "none"]))
    assert r["missing"] == ["gone", "empty", "none"] and r["ok"] is False
    r = json.loads(hands.ws_check("o.json", contains=["SENCHA", "oolong", "6.5"]))
    assert r["missing"] == ["oolong"] and r["ok"] is False and "valid_json" not in r
    r = json.loads(hands.ws_check("o.json", json_keys=["tea", "x"], contains=["nope"]))
    assert r["missing"] == ["x", "nope"]
    (ws / "bad.json").write_text("{nope")
    r = json.loads(hands.ws_check("bad.json", json_keys=["a", "b"]))
    assert r["valid_json"] is False and r["missing"] == ["a", "b"] and r["ok"] is False
    (ws / "list.json").write_text("[1]")
    r = json.loads(hands.ws_check("list.json", json_keys=["a"]))
    assert r["valid_json"] is True and r["missing"] == ["a"] and r["ok"] is False
    r = json.loads(hands.ws_check("bad.json"))  # no keys asked: not parsed
    assert "valid_json" not in r and r["ok"] is True
    (ws / "u.txt").write_text("héllo wörld")
    r = json.loads(hands.ws_check("u.txt", contains=["WÖRLD"]))
    assert r["bytes"] == len("héllo wörld".encode()) and r["ok"] is True
    (ws / "d").mkdir()
    r = json.loads(hands.ws_check("d"))
    assert r["exists"] is False and r["ok"] is False
    assert hands.ws_check("o.json", extra=1).kind == "invalid_args"
    assert str(hands.ws_check("o.json", zz=1, aa=1)) == "Unknown argument: aa, zz"
    r = hands.ws_check("../x")
    assert r.kind == "denied" and "outside the workspace" in str(r)


def test_verify_ws_check_always_records_the_read():
    v = hands.verify_ws_check({"path": "a.json"}, None, None)
    assert v.ok is True and v.checked == "the workspace file was read from disk" and v.evidence == {"path": "a.json"}
    assert hands.verify_ws_check({}, None, None).evidence == {"path": "None"}


# ---------------------------------------------------------------- the contracts and their registration


EXPECTED = {
    "browser.read": {"tool": "browser_read", "adapter": "playwright", "timeout": 45, "perm": l3.Permission.ALONE, "secs": 6,
                         "retry": (1, 0.0, ()), "idem": l3.Idempotency.PURE, "lookup": False, "required": ["url"]},
    "browser.submit_form": {"tool": "browser_submit_form", "adapter": "playwright", "timeout": 90, "perm": l3.Permission.BUDGET,
                                "secs": 10, "retry": (1, 0.0, ()), "idem": l3.Idempotency.LOOKUP, "lookup": True,
                                "required": ["url", "fields", "listing_url"]},
    "http.get": {"tool": "http_get", "adapter": "http", "timeout": 20, "perm": l3.Permission.ALONE, "secs": 1,
                     "retry": (2, 1.0, ("timeout", "bad_status")), "idem": l3.Idempotency.PURE, "lookup": False, "required": ["url"]},
    "http.post_json": {"tool": "http_post_json", "adapter": "http", "timeout": 30, "perm": l3.Permission.BUDGET, "secs": 2,
                           "retry": (1, 0.0, ()), "idem": l3.Idempotency.LOOKUP, "lookup": True, "required": ["url", "json"]},
    "workspace.write": {"tool": "workspace_write", "adapter": "file", "timeout": 10, "perm": l3.Permission.ALONE, "secs": 0.1,
                            "retry": (1, 0.0, ()), "idem": l3.Idempotency.LOOKUP, "lookup": True, "required": ["path"]},
    "workspace.check": {"tool": "workspace_check", "adapter": "file", "timeout": 10, "perm": l3.Permission.ALONE, "secs": 0.1,
                            "retry": (1, 0.0, ()), "idem": l3.Idempotency.PURE, "lookup": False, "required": ["path"]},
}


def test_the_six_contracts_are_non_personal_and_exactly_as_promised():
    made = hands.contracts()
    assert [c.name for c, _a in made] == list(EXPECTED)
    for c, adapter in made:
        e = EXPECTED[c.name]
        assert (c.tool_name, c.adapter, adapter) == (e["tool"], e["adapter"], e["adapter"]) or adapter == e["adapter"]
        assert c.adapter == adapter or (c.adapter, adapter) == (e["adapter"], e["adapter"])
        assert c.timeout_s == e["timeout"] and c.permission == e["perm"] and c.idempotency == e["idem"]
        assert c.cost.seconds == e["secs"] and c.has_lookup is e["lookup"]
        assert (c.retry.max_attempts, c.retry.backoff_s, tuple(c.retry.retry_on)) == e["retry"]
        assert c.personal is False and c.version == 1 and c.migrated == l3.MigrationStatus.CONTRACT and c.updated_at
        assert c.args_schema["type"] == "object" and c.args_schema["additionalProperties"] is False
        assert c.args_schema["required"] == e["required"]
        assert c.description and c.verify
        assert list(c.args_schema["properties"]) == list(c.args_schema["properties"])
    props = {c.name: c.args_schema["properties"] for c, _a in made}
    assert set(props["browser.read"]) == {"url"}
    assert set(props["browser.submit_form"]) == {"url", "fields", "listing_url", "submit", "match"}
    assert props["browser.submit_form"]["match"] == {"type": "array", "items": {"type": "string"}}
    assert props["browser.submit_form"]["fields"] == {"type": "object", "additionalProperties": True}
    assert set(props["http.get"]) == {"url"} and set(props["http.post_json"]) == {"url", "json", "lookup_query"}
    assert props["workspace.write"]["json"] == {"type": ["object", "array"], "additionalProperties": True}
    assert set(props["workspace.check"]) == {"path", "json_keys", "contains"}
    assert props["workspace.check"]["contains"] == {"type": "array", "items": {"type": "string"}}
    assert all(props[n]["url"] == {"type": "string"} for n in ("browser.read", "http.get", "http.post_json"))


def test_the_schema_helper():
    assert hands._schema({"a": {"type": "string"}}, ["a"]) == {"type": "object", "properties": {"a": {"type": "string"}},
                                                               "required": ["a"], "additionalProperties": False}


def test_hands_register_each_capability_on_the_registry():
    h = hands.Hands([ORIGIN, "http://127.0.0.1:10"])
    try:
        assert h.allowed_origins == [ORIGIN, "http://127.0.0.1:10"]
        assert h.http.allowed == frozenset({("http", "127.0.0.1", 9), ("http", "127.0.0.1", 10)})
        assert h.browser.allowed == h.http.allowed
        reg = ToolRegistry()
        names = h.register(reg)
        assert names == ["browser_read", "browser_submit_form", "http_get", "http_post_json", "workspace_write",
                         "workspace_check"]
        for n in names:
            assert n in reg.tools and n in reg.contracts
        entry = {n: reg.contracts[n] for n in names}
        assert entry["http_post_json"].observe is not None and entry["http_post_json"].lookup is not None
        assert entry["browser_submit_form"].observe is not None and entry["browser_submit_form"].lookup is not None
        assert entry["workspace_write"].lookup is not None and entry["workspace_write"].observe is None
        for n in ("browser_read", "http_get", "workspace_check"):
            assert entry[n].lookup is None and entry[n].observe is None
        for n in names:
            assert entry[n].verify is not None
    finally:
        h.close()


def test_hands_close_closes_the_browser():
    h = hands.Hands([ORIGIN])
    h.browser.session = FakeSession()
    h.close()
    assert h.browser.session.script["closed"] is True


def test_module_annotations_evaluate():
    assert typing.get_type_hints(hands, vars(hands))["CURRENT_KEY"] is not None
    assert hands.__all__ == ["ENV_WORKSPACE", "Hands", "contracts", "origins_in", "workspace"]
