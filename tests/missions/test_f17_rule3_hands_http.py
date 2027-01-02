"""F17 rule 3: the HTTP hands of tanishi.missions.hands (http.get, http.post_json), the request helper under them, the
step key lookups and the effect memo. In-process loopback servers and a temporary Core State; no browser."""
import json
import sqlite3

import f17r3_kit as kit
import pytest

from tanishi.browser import origins as origin_rules
from tanishi.core_state import l3
from tanishi.missions import hands, runner
from tanishi.missions.store import connect
from tanishi.tools.registry import ToolFailure


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


@pytest.fixture
def conn(home, tmp_path, monkeypatch):
    kit.fresh_db(tmp_path, monkeypatch)
    c = connect()
    yield c
    c.close()


@pytest.fixture
def srv():
    s = kit.Srv()
    yield s
    s.close()


def http_for(origin):
    return hands.Http(origin_rules.normalize([origin]))


# ---------------------------------------------------------------- _http (a real loopback server)


def test_http_get_returns_status_type_and_text(srv):
    srv.routes[("GET", "/a")] = (200, {"Content-Type": "text/plain; charset=utf-8"}, "héllo")
    assert hands._http("GET", srv.origin + "/a") == (200, "text/plain; charset=utf-8", "héllo")
    method, path, headers, body = srv.seen[0]
    assert (method, path, body) == ("GET", "/a", b"")
    assert headers["Accept"] == "application/json, text/plain, */*"
    assert "Content-Type" not in headers


def test_http_post_sends_json_with_its_headers(srv):
    srv.routes[("POST", "/p")] = kit.jresp({"ok": True}, 201)
    status, ctype, text = hands._http("POST", srv.origin + "/p", {"a": "é", "n": 1}, {"Idempotency-Key": "k1",
                                                                                 "Accept": "text/x"})
    assert (status, ctype, json.loads(text)) == (201, "application/json", {"ok": True})
    _m, _p, headers, body = srv.seen[0]
    assert json.loads(body) == {"a": "é", "n": 1}
    assert headers["Content-Type"] == "application/json"
    assert headers["Idempotency-Key"] == "k1"
    assert headers["Accept"] == "text/x"  # a caller's header wins over the default


def test_http_post_of_an_empty_object_still_sends_a_body(srv):
    hands._http("POST", srv.origin + "/p", {})
    assert srv.seen[0][3] == b"{}" and srv.seen[0][2]["Content-Type"] == "application/json"


def test_http_error_status_is_a_result_with_its_body(srv):
    srv.routes[("GET", "/e")] = (404, {"Content-Type": "application/json"}, '{"error": "nope"}')
    assert hands._http("GET", srv.origin + "/e") == (404, "application/json", '{"error": "nope"}')
    srv.routes[("GET", "/n")] = (500, {}, "")
    status, _ctype, text = hands._http("GET", srv.origin + "/n")
    assert (status, text) == (500, "")


def test_http_never_follows_a_redirect(srv):
    other = kit.Srv({("GET", "/target"): (200, {}, "reached")})
    try:
        srv.routes[("GET", "/r")] = (302, {"Location": other.origin + "/target"}, "moved")
        status, _ctype, text = hands._http("GET", srv.origin + "/r")
        assert status == 302 and text == "moved"
        assert other.seen == []
        srv.routes[("POST", "/r")] = (307, {"Location": other.origin + "/target"}, "")
        assert hands._http("POST", srv.origin + "/r", {"a": 1})[0] == 307
        assert other.seen == []
    finally:
        other.close()


def test_http_ignores_a_proxy_in_the_environment(srv, monkeypatch):
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    srv.routes[("GET", "/a")] = (200, {}, "direct")
    assert hands._http("GET", srv.origin + "/a")[2] == "direct"


def test_http_reads_at_most_two_million_bytes_of_a_reply_and_200_thousand_of_an_error(srv):
    srv.routes[("GET", "/big")] = (200, {}, b"a" * 2_100_000)
    assert len(hands._http("GET", srv.origin + "/big")[2]) == 2_000_000
    srv.routes[("GET", "/bigerr")] = (500, {}, b"b" * 300_000)
    assert len(hands._http("GET", srv.origin + "/bigerr")[2]) == 200_000


def test_http_replaces_bytes_that_are_not_utf8(srv):
    srv.routes[("GET", "/x")] = (200, {}, b"ok \xff\xfe")
    assert hands._http("GET", srv.origin + "/x")[2] == "ok \ufffd\ufffd"
    srv.routes[("GET", "/y")] = (400, {}, b"bad \xff")
    assert hands._http("GET", srv.origin + "/y")[2] == "bad \ufffd"


def test_http_uses_the_timeout_constant(monkeypatch):
    seen = {}

    class Opener:
        def open(self, req, timeout=None):
            seen["timeout"] = timeout
            seen["method"] = req.get_method()
            raise OSError("stop")

    monkeypatch.setattr(hands.urllib.request, "build_opener", lambda *h: (seen.setdefault("handlers", h), Opener())[1])
    with pytest.raises(OSError):
        hands._http("GET", "http://127.0.0.1:9/x")
    assert seen["timeout"] == hands.HTTP_TIMEOUT_S == 15.0
    assert seen["method"] == "GET"
    assert len(seen["handlers"]) == 2 and seen["handlers"][1] is hands._NoRedirect


def test_http_an_error_reply_that_cannot_be_read_has_an_empty_text(monkeypatch):
    class Err(hands.urllib.error.HTTPError):
        def read(self, n=-1):
            raise OSError("broken")

    class Opener:
        def open(self, req, timeout=None):
            raise Err("http://x/", 502, "bad", {"Content-Type": "text/x"}, None)

    monkeypatch.setattr(hands.urllib.request, "build_opener", lambda *h: Opener())
    assert hands._http("GET", "http://x/") == (502, "text/x", "")


def test_http_an_error_without_headers_has_an_empty_type(monkeypatch):
    class Err(hands.urllib.error.HTTPError):
        headers = None

        def read(self, n=-1):
            return b"body"

    class Opener:
        def open(self, req, timeout=None):
            raise Err("http://x/", 503, "bad", None, None)

    monkeypatch.setattr(hands.urllib.request, "build_opener", lambda *h: Opener())
    assert hands._http("GET", "http://x/") == (503, "", "body")


def test_no_redirect_handler_refuses_every_redirect():
    h = hands._NoRedirect()
    assert h.redirect_request(object(), object(), 302, "Found", {}, "http://elsewhere/") is None


# ---------------------------------------------------------------- the step key


def _step(conn, key="k1", args=None, cap="http.post_json", state="ready", mid=None, seq=0, **kw):
    mid = mid or kit.new_mission(conn)
    kit.add_step(conn, mid, seq, cap, args if args is not None else {"url": "http://x"}, key, state=state, **kw)
    return mid


def test_step_input_is_the_arguments_of_the_step_with_that_key(conn):
    mid = _step(conn, "k1", {"url": "http://x/a", "json": {"n": 1}})
    _step(conn, "k2", {"other": 1}, mid=mid, seq=1)
    assert hands._step_input("k1") == {"url": "http://x/a", "json": {"n": 1}}
    assert hands._step_input("k2") == {"other": 1}
    assert hands._step_input("missing") is None


def test_step_input_does_not_migrate_the_database(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "bare.db"))
    with pytest.raises(sqlite3.OperationalError):
        hands._step_input("k")
    raw = sqlite3.connect(tmp_path / "bare.db")
    assert raw.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0] == 0
    raw.close()


def test_step_key_is_the_one_the_runner_set_else_the_call_in_progress(home):
    assert hands._step_key() is None
    tok = runner._CURRENT.set(runner.Call(idem_key="from-call"))
    try:
        assert hands._step_key() == "from-call"
        t2 = hands.CURRENT_KEY.set("from-var")
        try:
            assert hands._step_key() == "from-var"
        finally:
            hands.CURRENT_KEY.reset(t2)
        t3 = hands.CURRENT_KEY.set("")
        try:
            assert hands._step_key() == "from-call"  # an empty key is no key
        finally:
            hands.CURRENT_KEY.reset(t3)
    finally:
        runner._CURRENT.reset(tok)
    assert hands._step_key() is None


def test_effective_key_follows_the_inheritance_event(conn):
    mid = kit.new_mission(conn)
    kit.add_event(conn, mid, "step_key_inherited", {"mission_id": mid, "step_key": "k2", "inherits": "k1", "from_step": 1})
    assert hands._effective("k2") == "k1"
    assert hands._effective("k1") == "k1"
    assert hands._effective("other") == "other"
    assert hands._effective(None) is None
    assert hands._effective("") == ""
    kit.add_event(conn, mid, "step_key_inherited", {"mission_id": mid, "step_key": "k2", "inherits": "k0", "from_step": 1})
    assert hands._effective("k2") == "k0"  # the latest


def test_effective_key_is_the_key_itself_when_the_database_has_no_events_table(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(tmp_path / "bare.db"))
    assert hands._effective("k") == "k"
    raw = sqlite3.connect(tmp_path / "bare.db")
    assert raw.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0] == 0  # not migrated
    raw.close()


def test_current_key_is_the_effective_step_key(conn):
    assert hands._current_key() is None
    mid = kit.new_mission(conn)
    kit.add_event(conn, mid, "step_key_inherited", {"mission_id": mid, "step_key": "k2", "inherits": "k1", "from_step": 1})
    tok = hands.CURRENT_KEY.set("k2")
    try:
        assert hands._current_key() == "k1"
        assert hands._step_key() == "k2"
    finally:
        hands.CURRENT_KEY.reset(tok)


# ---------------------------------------------------------------- http.get


def _fake(monkeypatch, status, text, ctype="application/json"):
    calls = []

    def fake(method, url, body=None, headers=None):
        calls.append((method, url, body, headers))
        return status, ctype, text

    monkeypatch.setattr(hands, "_http", fake)
    return calls


def test_get_refuses_an_unknown_argument_before_anything_else(monkeypatch):
    calls = _fake(monkeypatch, 200, "{}")
    h = http_for("http://127.0.0.1:9")
    r = h.get("http://127.0.0.1:9/x", zeta=1, alpha=2)
    assert isinstance(r, ToolFailure) and r.kind == "invalid_args" and str(r) == "Unknown argument: alpha, zeta"
    assert calls == []


def test_get_refuses_an_origin_the_objective_does_not_name(monkeypatch):
    calls = _fake(monkeypatch, 200, "{}")
    h = http_for("http://127.0.0.1:9")
    for bad in ("http://127.0.0.1:10/x", "http://127.0.0.1:09/x", None, 5, "file:///etc/passwd"):
        r = h.get(bad)
        assert isinstance(r, ToolFailure) and r.kind == "denied" and str(r) == "that origin is not one the objective names"
    assert h.get().kind == "denied"
    assert calls == []


def test_get_of_a_list_of_records(monkeypatch):
    calls = _fake(monkeypatch, 200, json.dumps([{"a": 1}, {"a": 2}, 7]))
    out = json.loads(http_for("http://127.0.0.1:9").get("http://127.0.0.1:9/v1/o?x=1"))
    assert out == {"url": "http://127.0.0.1:9/v1/o?x=1", "status": 200, "ok": True, "json": [{"a": 1}, {"a": 2}, 7], "count": 2}
    assert calls == [("GET", "http://127.0.0.1:9/v1/o?x=1", None, None)]


def test_get_counts_an_empty_list_and_a_list_of_non_records_as_zero(monkeypatch):
    for body in ("[]", "[1, 2]"):
        _fake(monkeypatch, 200, body)
        out = json.loads(http_for("http://127.0.0.1:9").get("http://127.0.0.1:9/v"))
        assert out["count"] == 0 and out["json"] == json.loads(body)


def test_get_of_an_object_counts_only_when_it_holds_records(monkeypatch):
    _fake(monkeypatch, 200, json.dumps({"orders": [{"a": 1}], "n": 1}))
    out = json.loads(http_for("http://127.0.0.1:9").get("http://127.0.0.1:9/v"))
    assert out["count"] == 1
    _fake(monkeypatch, 200, json.dumps({"orders": [], "n": 1}))
    assert "count" not in json.loads(http_for("http://127.0.0.1:9").get("http://127.0.0.1:9/v"))
    _fake(monkeypatch, 200, json.dumps({"a": 1}))
    out = json.loads(http_for("http://127.0.0.1:9").get("http://127.0.0.1:9/v"))
    assert "count" not in out and out["json"] == {"a": 1}
    _fake(monkeypatch, 200, "5")
    out = json.loads(http_for("http://127.0.0.1:9").get("http://127.0.0.1:9/v"))
    assert "count" not in out and out["json"] == 5


def test_get_of_text_keeps_the_text_and_the_bare_content_type(monkeypatch):
    _fake(monkeypatch, 200, "plain words", "text/plain; charset=utf-8")
    out = json.loads(http_for("http://127.0.0.1:9").get("http://127.0.0.1:9/v"))
    assert out == {"url": "http://127.0.0.1:9/v", "status": 200, "ok": True, "text": "plain words", "content_type": "text/plain"}
    _fake(monkeypatch, 200, "x", "")
    assert json.loads(http_for("http://127.0.0.1:9").get("http://127.0.0.1:9/v"))["content_type"] == ""


def test_get_status_boundaries(monkeypatch):
    h = http_for("http://127.0.0.1:9")
    for status in (200, 204, 299):
        _fake(monkeypatch, status, "{}")
        out = json.loads(h.get("http://127.0.0.1:9/v"))
        assert out["status"] == status and out["ok"] is True
    for status in (300, 301, 302, 399):
        _fake(monkeypatch, status, "moved")
        r = h.get("http://127.0.0.1:9/v")
        assert isinstance(r, ToolFailure) and r.kind == "bad_status"
        assert str(r) == f"HTTP {status}: a redirect is not followed; call the address it names as a new call"
    for status in (400, 401, 404, 500, 503):
        _fake(monkeypatch, status, "bad " + "x" * 400)
        r = h.get("http://127.0.0.1:9/v")
        assert isinstance(r, ToolFailure) and r.kind == "bad_status"
        assert str(r) == f"HTTP {status}: bad " + "x" * 296
    _fake(monkeypatch, 404, '{"error": "no such order"}')
    assert str(h.get("http://127.0.0.1:9/v")) == 'HTTP 404: {"error": "no such order"}'


def test_get_clips_a_long_reply_to_the_output_budget(monkeypatch):
    _fake(monkeypatch, 200, "w" * 9000, "text/plain")
    text = http_for("http://127.0.0.1:9").get("http://127.0.0.1:9/v")
    out = json.loads(text)
    assert len(text) <= hands.OUTPUT_BUDGET and out["clipped"] is True and out["text"].endswith(" ...[clipped]")
    assert out["status"] == 200


def test_get_over_a_real_socket(srv):
    srv.routes[("GET", "/docs")] = kit.jresp({"orders": [{"client_ref": "R1"}]})
    out = json.loads(http_for(srv.origin).get(srv.origin + "/docs"))
    assert out["count"] == 1 and out["status"] == 200
    srv.routes[("GET", "/moved")] = (302, {"Location": srv.origin + "/docs"}, "")
    r = http_for(srv.origin).get(srv.origin + "/moved")
    assert isinstance(r, ToolFailure) and str(r).startswith("HTTP 302: a redirect is not followed")
    assert [s[1] for s in srv.seen] == ["/docs", "/moved"]


def _res(output):
    class R:
        pass

    r = R()
    r.output = output
    return r


def test_verify_get_reads_the_reply_back():
    h = http_for("http://127.0.0.1:9")
    v = h.verify_get({}, None, _res(json.dumps({"status": 200})))
    assert v.ok is True and v.evidence == {"status": 200}
    assert v.checked == "the resource answered with a status below 400 and its body was read"
    assert h.verify_get({}, None, _res(json.dumps({"status": 399}))).ok is True
    v = h.verify_get({}, None, _res(json.dumps({"status": 400})))
    assert v.ok is False and v.evidence == {"status": 400}
    assert h.verify_get({}, None, _res(json.dumps({"status": "200"}))).ok is False
    assert h.verify_get({}, None, _res(json.dumps({"url": "x"}))).ok is False
    v = h.verify_get({}, None, _res(json.dumps([1])))
    assert v.ok is False and v.evidence == {"status": None}
    v = h.verify_get({}, None, _res(json.dumps({"status": True})))
    assert v.ok is True  # bool is an int: the reply was still below 400
    v = h.verify_get({}, None, _res("<html>"))
    assert v.ok is False and v.checked == "the reply could not be read" and v.evidence == {}
    assert v.at


# ---------------------------------------------------------------- http.post_json


def test_post_refuses_an_unknown_argument_and_a_foreign_origin(monkeypatch):
    calls = _fake(monkeypatch, 200, "{}")
    h = http_for("http://127.0.0.1:9")
    r = h.post("http://127.0.0.1:9/o", {"a": 1}, bogus=1, aaa=2)
    assert r.kind == "invalid_args" and str(r) == "Unknown argument: aaa, bogus"
    for bad in ("http://127.0.0.1:10/o", None, "http://127.0.0.1:09/o"):
        r = h.post(bad, {"a": 1})
        assert r.kind == "denied" and str(r) == "that origin is not one the objective names"
    assert calls == []


def test_post_sends_the_body_once_with_the_idempotency_key(monkeypatch, conn):
    calls = _fake(monkeypatch, 201, json.dumps({"id": 7, "client_ref": "R1"}))
    h = http_for("http://127.0.0.1:9")
    out = json.loads(h.post("http://127.0.0.1:9/o", {"client_ref": "R1", "qty": 1}, idem_key="key-1"))
    assert out == {"url": "http://127.0.0.1:9/o", "status": 201, "response": {"id": 7, "client_ref": "R1"},
                   "idempotency_key": "key-1"}
    assert calls == [("POST", "http://127.0.0.1:9/o", {"client_ref": "R1", "qty": 1}, {"Idempotency-Key": "key-1"})]


def test_post_sends_the_key_of_the_step_in_progress_and_the_inherited_one(monkeypatch, conn):
    calls = _fake(monkeypatch, 200, "{}")
    h = http_for("http://127.0.0.1:9")
    tok = hands.CURRENT_KEY.set("step-key")
    try:
        assert json.loads(h.post("http://127.0.0.1:9/o", {"a": 1}))["idempotency_key"] == "step-key"
        mid = kit.new_mission(conn)
        kit.add_event(conn, mid, "step_key_inherited", {"mission_id": mid, "step_key": "step-key", "inherits": "first-key",
                                                        "from_step": 1})
        assert json.loads(h.post("http://127.0.0.1:9/o", {"a": 1}))["idempotency_key"] == "first-key"
        assert json.loads(h.post("http://127.0.0.1:9/o", {"a": 1}, idem_key="step-key"))["idempotency_key"] == "first-key"
        assert json.loads(h.post("http://127.0.0.1:9/o", {"a": 1}, idem_key="explicit"))["idempotency_key"] == "explicit"
    finally:
        hands.CURRENT_KEY.reset(tok)
    assert [c[3] for c in calls] == [{"Idempotency-Key": "step-key"}, {"Idempotency-Key": "first-key"},
                                     {"Idempotency-Key": "first-key"}, {"Idempotency-Key": "explicit"}]


def test_post_without_any_key_sends_no_key_header(monkeypatch, home):
    calls = _fake(monkeypatch, 200, "{}")
    out = json.loads(http_for("http://127.0.0.1:9").post("http://127.0.0.1:9/o", {"a": 1}))
    assert calls[0][3] == {} and out["idempotency_key"] is None


def test_post_sends_an_empty_object_when_the_body_is_not_one(monkeypatch, home):
    calls = _fake(monkeypatch, 200, "{}")
    h = http_for("http://127.0.0.1:9")
    h.post("http://127.0.0.1:9/o", [1, 2])
    h.post("http://127.0.0.1:9/o")
    h.post("http://127.0.0.1:9/o", "text")
    assert [c[2] for c in calls] == [{}, {}, {}]


def test_post_reply_is_json_or_the_first_1500_characters_of_text(monkeypatch, home):
    h = http_for("http://127.0.0.1:9")
    _fake(monkeypatch, 200, "y" * 1600, "text/plain")
    out = json.loads(h.post("http://127.0.0.1:9/o", {"a": 1}))
    assert out["response"] == "y" * 1500
    _fake(monkeypatch, 200, "y" * 1500, "text/plain")
    assert json.loads(h.post("http://127.0.0.1:9/o", {"a": 1}))["response"] == "y" * 1500
    _fake(monkeypatch, 200, "y" * 10, "text/plain")
    assert json.loads(h.post("http://127.0.0.1:9/o", {"a": 1}))["response"] == "y" * 10


def test_post_failure_statuses(monkeypatch, home):
    h = http_for("http://127.0.0.1:9")
    for status in (400, 401, 409, 500):
        _fake(monkeypatch, status, json.dumps({"error": "e" * 400}))
        r = h.post("http://127.0.0.1:9/o", {"a": 1})
        assert isinstance(r, ToolFailure) and r.kind == "bad_status"
        assert str(r) == f"HTTP {status}: " + str({"error": "e" * 400})[:300]
    for status in (200, 201, 202, 302, 399):  # a 3xx is a reply, not an error, for a POST
        _fake(monkeypatch, status, "{}")
        out = h.post("http://127.0.0.1:9/o", {"a": 1})
        assert not isinstance(out, ToolFailure) and json.loads(out)["status"] == status
    _fake(monkeypatch, 503, "down " * 100, "text/plain")
    assert str(h.post("http://127.0.0.1:9/o", {"a": 1})) == "HTTP 503: " + ("down " * 100)[:300]


def test_post_that_may_have_been_sent_is_an_unknown_outcome(monkeypatch, home):
    def boom(*a, **k):
        raise ConnectionResetError("reset")

    monkeypatch.setattr(hands, "_http", boom)
    with pytest.raises(TimeoutError) as e:
        http_for("http://127.0.0.1:9").post("http://127.0.0.1:9/o", {"a": 1})
    assert str(e.value) == "the POST may have been sent (ConnectionResetError): outcome unknown"
    assert e.value.__cause__ is None and e.value.__suppress_context__ is True


def test_post_over_a_real_socket_sends_the_header_and_the_json(srv, home):
    srv.routes[("POST", "/orders")] = kit.jresp({"order_id": 1}, 201)
    out = json.loads(http_for(srv.origin).post(srv.origin + "/orders", {"client_ref": "R1"}, idem_key="k-77"))
    assert out["response"] == {"order_id": 1}
    _m, _p, headers, body = srv.seen[0]
    assert headers["Idempotency-Key"] == "k-77" and json.loads(body) == {"client_ref": "R1"}


# ---------------------------------------------------------------- the count before the act


def _world(records_by_query, calls=None):
    """_http that answers a lookup from a mutable dict query -> list of records (404 when absent)."""

    def fake(method, url, body=None, headers=None):
        if calls is not None:
            calls.append((method, url))
        if url in records_by_query:
            v = records_by_query[url]
            if isinstance(v, Exception):
                raise v
            return 200, "application/json", json.dumps(v)
        return 404, "", ""

    return fake


BODY = {"client_ref": "R1", "qty": 2}
URL = "http://127.0.0.1:9/orders"
Q = URL + "?client_ref=R1"


def test_observe_post_counts_what_is_there_and_keeps_it_on_disk_before_the_act(monkeypatch, home):
    monkeypatch.setattr(hands, "_http", _world({Q: [{"client_ref": "R1", "qty": 2}, {"client_ref": "R2"}]}))
    h = http_for("http://127.0.0.1:9")
    tok = hands.CURRENT_KEY.set("k-obs")
    try:
        memo = h.observe_post({"url": URL, "json": BODY})
    finally:
        hands.CURRENT_KEY.reset(tok)
    assert memo["before"] == 1 and memo["url"] == URL and memo["query"] == Q and memo["at"]
    assert hands._memo_get("k-obs") == memo


def test_observe_post_without_a_key_uses_no_key(monkeypatch, home):
    monkeypatch.setattr(hands, "_http", _world({Q: []}))
    memo = http_for("http://127.0.0.1:9").observe_post({"url": URL, "json": BODY})
    assert memo["before"] == 0
    assert hands._memo_get("no-key") == memo


def test_observe_post_refuses_a_foreign_origin_and_writes_nothing(monkeypatch, home):
    calls = []
    monkeypatch.setattr(hands, "_http", _world({}, calls))
    h = http_for("http://127.0.0.1:9")
    assert h.observe_post({"url": "http://127.0.0.1:10/orders", "json": BODY}) == {"before": None}
    assert h.observe_post({"json": BODY}) == {"before": None}
    assert calls == [] and hands._memo_get("no-key") is None


def test_observe_post_that_cannot_count_records_an_unknown_before(monkeypatch, home):
    monkeypatch.setattr(hands, "_http", _world({}))
    memo = http_for("http://127.0.0.1:9").observe_post({"url": URL, "json": BODY})
    assert memo["before"] is None and memo["query"] is None
    assert hands._memo_get("no-key")["before"] is None


def test_observe_post_uses_the_lookup_query_it_was_given(monkeypatch, home):
    calls = []
    monkeypatch.setattr(hands, "_http", _world({URL + "?order=A+1": [{"client_ref": "R1"}]}, calls))
    memo = http_for("http://127.0.0.1:9").observe_post({"url": URL, "json": BODY, "lookup_query": {"order": "A 1"}})
    assert memo["before"] == 1 and calls == [("GET", URL + "?order=A+1")]


def test_observe_post_treats_a_missing_json_as_an_empty_body(monkeypatch, home):
    calls = []
    monkeypatch.setattr(hands, "_http", _world({}, calls))
    memo = http_for("http://127.0.0.1:9").observe_post({"url": URL, "json": None})
    assert memo["before"] is None and calls == []  # no scalar field: no address to read
    memo = http_for("http://127.0.0.1:9").observe_post({"url": URL})
    assert memo["before"] is None


def test_observe_post_of_a_replacement_keeps_what_the_first_act_saw(monkeypatch, conn):
    mid = kit.new_mission(conn)
    kit.add_event(conn, mid, "step_key_inherited", {"mission_id": mid, "step_key": "k2", "inherits": "k1", "from_step": 1})
    hands._memo_put("k1", {"before": 3, "url": URL, "query": Q})
    calls = []
    monkeypatch.setattr(hands, "_http", _world({Q: [{"client_ref": "R1"}] * 5}, calls))
    tok = hands.CURRENT_KEY.set("k2")
    try:
        kept = http_for("http://127.0.0.1:9").observe_post({"url": URL, "json": BODY})
    finally:
        hands.CURRENT_KEY.reset(tok)
    assert kept == {"before": 3, "url": URL, "query": Q}
    assert calls == []  # it did not count again, and did not overwrite
    assert hands._memo_get("k1")["before"] == 3


def test_observe_post_of_a_replacement_with_no_memo_counts_and_writes_under_the_first_key(monkeypatch, conn):
    mid = kit.new_mission(conn)
    kit.add_event(conn, mid, "step_key_inherited", {"mission_id": mid, "step_key": "k2", "inherits": "k1", "from_step": 1})
    monkeypatch.setattr(hands, "_http", _world({Q: [{"client_ref": "R1"}]}))
    tok = hands.CURRENT_KEY.set("k2")
    try:
        memo = http_for("http://127.0.0.1:9").observe_post({"url": URL, "json": BODY})
    finally:
        hands.CURRENT_KEY.reset(tok)
    assert memo["before"] == 1
    assert hands._memo_get("k1") == memo and hands._memo_get("k2") is None


def test_observe_post_of_the_same_key_counts_again_even_if_a_memo_exists(monkeypatch, home):
    hands._memo_put("kk", {"before": 9})
    monkeypatch.setattr(hands, "_http", _world({Q: []}))
    tok = hands.CURRENT_KEY.set("kk")
    try:
        memo = http_for("http://127.0.0.1:9").observe_post({"url": URL, "json": BODY})
    finally:
        hands.CURRENT_KEY.reset(tok)
    assert memo["before"] == 0 and hands._memo_get("kk")["before"] == 0


# ---------------------------------------------------------------- verify_post


def test_verify_post_needs_more_effects_than_before(monkeypatch, home):
    h = http_for("http://127.0.0.1:9")
    args = {"url": URL, "json": BODY}
    rec = {"client_ref": "R1", "qty": 2}
    cases = [(0, 1, True), (1, 2, True), (1, 1, False), (2, 1, False), (0, 0, False), (5, 6, True), (None, 1, True),
             (None, 0, False)]
    for prior, n, ok in cases:
        monkeypatch.setattr(hands, "_http", _world({Q: [rec] * n}))
        v = h.verify_post(args, {"before": prior, "query": Q}, None)
        assert v.ok is ok, (prior, n)
        assert v.evidence == {"before": prior, "after": n, "records": [rec] * min(n, 5)}
        assert v.checked == "the service's lookup shows the effect, and it was not there before the act"


def test_verify_post_reads_the_count_at_the_address_the_count_before_used(monkeypatch, home):
    calls = []
    monkeypatch.setattr(hands, "_http", _world({URL + "?qty=2": [{"qty": 2, "client_ref": "R1"}]}, calls))
    v = http_for("http://127.0.0.1:9").verify_post({"url": URL, "json": BODY}, {"before": 0, "query": URL + "?qty=2"}, None)
    assert v.ok is True and calls == [("GET", URL + "?qty=2")]


def test_verify_post_cannot_read_the_lookup(monkeypatch, home):
    monkeypatch.setattr(hands, "_http", _world({}))
    v = http_for("http://127.0.0.1:9").verify_post({"url": URL, "json": BODY}, {"before": 0}, None)
    assert v.ok is False and v.checked == "the service's lookup could not be read after the act" and v.evidence == {}


def test_verify_post_takes_the_memo_from_disk_when_before_is_not_given(monkeypatch, home):
    monkeypatch.setattr(hands, "_http", _world({Q: [{"client_ref": "R1"}]}))
    hands._memo_put("kv", {"before": 1, "query": Q})
    h = http_for("http://127.0.0.1:9")
    tok = hands.CURRENT_KEY.set("kv")
    try:
        assert h.verify_post({"url": URL, "json": BODY}, None, None).ok is False  # one before, one after
        assert h.verify_post({"url": URL, "json": BODY}, {"unrelated": 1}, None).ok is False
        assert h.verify_post({"url": URL, "json": BODY}, "text", None).ok is False
        hands._memo_put("kv", {"before": 0, "query": Q})
        v = h.verify_post({"url": URL, "json": BODY}, None, None)
        assert v.ok is True and v.evidence["before"] == 0
    finally:
        hands.CURRENT_KEY.reset(tok)


def test_verify_post_without_any_memo_accepts_the_first_effect(monkeypatch, home):
    monkeypatch.setattr(hands, "_http", _world({Q: [{"client_ref": "R1"}]}))
    v = http_for("http://127.0.0.1:9").verify_post({"url": URL, "json": BODY}, None, None)
    assert v.ok is True and v.evidence["before"] is None


def test_verify_post_an_empty_json_has_no_address_to_read(monkeypatch, home):
    calls = []
    monkeypatch.setattr(hands, "_http", _world({}, calls))
    v = http_for("http://127.0.0.1:9").verify_post({"url": URL, "json": None}, {"before": 0}, None)
    assert v.ok is False and calls == []
    v = http_for("http://127.0.0.1:9").verify_post({"url": URL}, {"before": 0}, None)
    assert v.ok is False


# ---------------------------------------------------------------- lookup_post


def _post_step(conn, key="k1", args=None):
    return _step(conn, key, args if args is not None else {"url": URL, "json": BODY}, state="unknown")


def test_lookup_post_cannot_tell_for_a_key_with_no_step(conn):
    assert http_for("http://127.0.0.1:9").lookup_post("nope") == l3.LookupResult.CANNOT_TELL


def test_lookup_post_cannot_tell_for_a_step_with_empty_arguments(conn):
    _step(conn, "k1", {})
    assert http_for("http://127.0.0.1:9").lookup_post("k1") == l3.LookupResult.CANNOT_TELL


def test_lookup_post_no_memo_means_the_act_was_never_sent(conn, monkeypatch):
    _post_step(conn)
    calls = []
    monkeypatch.setattr(hands, "_http", _world({Q: [{"client_ref": "R1"}]}, calls))
    assert http_for("http://127.0.0.1:9").lookup_post("k1") == l3.LookupResult.ABSENT
    assert calls == []


def test_lookup_post_done_when_there_are_more_than_before(conn, monkeypatch):
    _post_step(conn)
    hands._memo_put("k1", {"before": 1, "query": Q})
    monkeypatch.setattr(hands, "_http", _world({Q: [{"client_ref": "R1"}] * 2}))
    assert http_for("http://127.0.0.1:9").lookup_post("k1") == l3.LookupResult.DONE


def test_lookup_post_absent_when_the_count_did_not_move(conn, monkeypatch):
    _post_step(conn)
    hands._memo_put("k1", {"before": 1})  # no address was kept
    monkeypatch.setattr(hands, "_http", _world({Q: [{"client_ref": "R1"}]}))
    assert http_for("http://127.0.0.1:9").lookup_post("k1") == l3.LookupResult.ABSENT
    monkeypatch.setattr(hands, "_http", _world({Q: []}))
    assert http_for("http://127.0.0.1:9").lookup_post("k1") == l3.LookupResult.ABSENT  # fewer than before


def test_lookup_post_cannot_tell_when_the_lookup_or_the_before_count_is_unknown(conn, monkeypatch):
    _post_step(conn)
    hands._memo_put("k1", {"before": 1, "query": Q})
    monkeypatch.setattr(hands, "_http", _world({}))
    assert http_for("http://127.0.0.1:9").lookup_post("k1") == l3.LookupResult.CANNOT_TELL
    hands._memo_put("k1", {"before": None, "query": Q})
    monkeypatch.setattr(hands, "_http", _world({Q: [{"client_ref": "R1"}] * 3}))
    assert http_for("http://127.0.0.1:9").lookup_post("k1") == l3.LookupResult.CANNOT_TELL
    hands._memo_put("k1", {"query": Q})
    assert http_for("http://127.0.0.1:9").lookup_post("k1") == l3.LookupResult.CANNOT_TELL
    hands._memo_put("k1", {"before": 0, "query": Q})
    assert http_for("http://127.0.0.1:9").lookup_post("k1") == l3.LookupResult.DONE


def test_lookup_post_of_a_replacement_that_finds_more_another_way_cannot_tell(conn, monkeypatch):
    _post_step(conn)
    hands._memo_put("k1", {"before": 1, "query": URL + "?qty=2"})
    # the address of the first count shows nothing new; the service's other lookup shows more: not attributable
    world = {URL + "?qty=2": [{"qty": 2}], Q: [{"client_ref": "R1", "qty": 2}] * 2}
    monkeypatch.setattr(hands, "_http", _world(world))
    assert http_for("http://127.0.0.1:9").lookup_post("k1") == l3.LookupResult.CANNOT_TELL


def test_lookup_post_of_a_replacement_with_the_same_count_either_way_is_absent(conn, monkeypatch):
    _post_step(conn)
    hands._memo_put("k1", {"before": 1, "query": URL + "?qty=2"})
    monkeypatch.setattr(hands, "_http", _world({URL + "?qty=2": [{"qty": 2}], Q: [{"client_ref": "R1", "qty": 2}]}))
    assert http_for("http://127.0.0.1:9").lookup_post("k1") == l3.LookupResult.ABSENT
    # the other way showing fewer is not "more": absent
    monkeypatch.setattr(hands, "_http", _world({URL + "?qty=2": [{"qty": 2}] * 2, Q: []}))
    hands._memo_put("k1", {"before": 2, "query": URL + "?qty=2"})
    assert http_for("http://127.0.0.1:9").lookup_post("k1") == l3.LookupResult.ABSENT
    # the other way cannot be read: cannot tell
    monkeypatch.setattr(hands, "_http", _world({URL + "?custom=1": [{"qty": 2}]}))
    hands._memo_put("k1", {"before": 1, "query": URL + "?custom=1"})
    assert http_for("http://127.0.0.1:9").lookup_post("k1") == l3.LookupResult.CANNOT_TELL


def test_lookup_post_uses_the_lookup_query_of_the_step_and_the_memo_of_the_first_key(conn, monkeypatch):
    _step(conn, "k2", {"url": URL, "json": BODY, "lookup_query": {"ref": "R1"}}, state="unknown")
    kit.add_event(conn, kit.new_mission(conn), "step_key_inherited", {"step_key": "k2", "inherits": "k1", "from_step": 1})
    hands._memo_put("k1", {"before": 0, "query": URL + "?ref=R1"})
    calls = []
    monkeypatch.setattr(hands, "_http", _world({URL + "?ref=R1": [{"client_ref": "R1"}]}, calls))
    assert http_for("http://127.0.0.1:9").lookup_post("k2") == l3.LookupResult.DONE
    assert calls == [("GET", URL + "?ref=R1")]
    assert hands._memo_get("k2") is None
