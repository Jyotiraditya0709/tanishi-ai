"""F17 rule 3: the guard proxy (allow, deny 403, refuse 400, upstream error 504), the Warden check on every origin, and
the reaper of browsers left by a dead runner. Loopback servers in this process; nothing leaves the machine."""
import http.client
import socket
import subprocess
import types
import typing

import f17r3_kit as kit
import pytest

from tanishi.browser import origins as origin_rules
from tanishi.missions import hands
from tanishi.tools import registry as registry_mod

RealConn = http.client.HTTPConnection


@pytest.fixture
def upstream():
    s = kit.Srv({("GET", "/hello"): (200, {"Content-Type": "text/plain", "X-Up": "1", "Set-Cookie": "a=b"}, "hi there"),
                 ("POST", "/post"): (201, {"Content-Type": "application/json"}, '{"ok": true}'),
                 ("GET", "/teapot"): (418, {}, "short and stout")})
    yield s
    s.close()


def proxy_for(*origins, warden=False):
    allowed = origin_rules.normalize(list(origins))
    if warden:
        allowed = hands._WardenedOrigins(allowed)
    return hands._GuardProxy(allowed)


def ask(proxy, method, url, headers=None, body=None):
    c = RealConn("127.0.0.1", proxy.port, timeout=10)
    try:
        c.request(method, url, body, headers or {})
        r = c.getresponse()
        return r.status, r.reason, r.getheaders(), r.read()
    finally:
        c.close()


def hdr(headers, name):
    return [v for k, v in headers if k.lower() == name.lower()]


@pytest.fixture
def proxy(upstream):
    p = proxy_for(upstream.origin)
    yield p
    p.stop()


# ---------------------------------------------------------------- the proxy forwards what is allowed


def test_the_proxy_forwards_an_allowed_request_and_its_answer(proxy, upstream):
    status, reason, headers, body = ask(proxy, "GET", upstream.origin + "/hello?x=1&y=%20z", {"X-Keep": "yes"})
    assert (status, reason, body) == (200, "OK", b"hi there")
    assert hdr(headers, "X-Up") == ["1"] and hdr(headers, "Set-Cookie") == ["a=b"]
    assert hdr(headers, "Content-Length") == [str(len(b"hi there"))]
    method, path, sent, _b = upstream.seen[0]
    assert (method, path) == ("GET", "/hello?x=1&y=%20z")
    assert sent["Host"] == f"127.0.0.1:{upstream.port}" and sent["X-Keep"] == "yes"


def test_the_proxy_keeps_the_upstream_status_and_reason(proxy, upstream):
    status, reason, _h, body = ask(proxy, "GET", upstream.origin + "/teapot")
    assert (status, reason, body) == (418, "I'm a Teapot", b"short and stout")
    status, _r, _h, _b = ask(proxy, "GET", upstream.origin + "/absent")
    assert status == 404


def test_the_proxy_sends_the_body_and_the_method_it_was_given(proxy, upstream):
    status, _r, _h, body = ask(proxy, "POST", upstream.origin + "/post", {"Content-Type": "application/json",
                                                                              "Idempotency-Key": "k-1"}, b'{"a": 1}')
    assert status == 201 and body == b'{"ok": true}'
    method, path, sent, got = upstream.seen[0]
    assert (method, path, got) == ("POST", "/post", b'{"a": 1}')
    assert sent["Idempotency-Key"] == "k-1" and sent["Content-Length"] == "8"
    for m in ("PUT", "DELETE", "PATCH", "OPTIONS"):
        assert ask(proxy, m, upstream.origin + "/any", {}, b"x" if m in ("PUT", "PATCH") else None)[0] == 404
    assert [s[0] for s in upstream.seen[1:]] == ["PUT", "DELETE", "PATCH", "OPTIONS"]
    status, _r, _headers, body = ask(proxy, "HEAD", upstream.origin + "/hello")
    assert status == 404 and body == b"" and upstream.seen[-1][0] == "HEAD"


def test_the_proxy_replaces_the_host_the_client_wrote(proxy, upstream):
    ask(proxy, "GET", upstream.origin + "/hello", {"Host": "evil.test"})
    assert upstream.seen[0][2]["Host"] == f"127.0.0.1:{upstream.port}"


def test_the_proxy_drops_hop_by_hop_headers_both_ways(upstream, monkeypatch):
    hops = {"Connection": "keep-alive", "Proxy-Connection": "keep-alive", "Keep-Alive": "5", "TE": "trailers",
            "Trailer": "X", "Upgrade": "h2c", "Proxy-Authorization": "Basic eA==", "Proxy-Authenticate": "x",
            "Transfer-Encoding": "chunked"}
    assert hands._GuardProxy.HOP == frozenset(k.lower() for k in hops)

    class Up:
        log: typing.ClassVar[list] = []

        def __init__(self, host, port, timeout=None):
            self.args = (host, port, timeout)

        def request(self, method, path, body, headers):
            Up.log.append((self.args, method, path, body, dict(headers)))

        def getresponse(self):
            r = types.SimpleNamespace(status=200, reason="OK", read=lambda: b"data")
            r.getheaders = lambda: [("Connection", "close"), ("Transfer-Encoding", "chunked"), ("Keep-Alive", "1"),
                                    ("Content-Length", "999"), ("Set-Cookie", "a=1"), ("Set-Cookie", "b=2"), ("X-Up", "y"),
                                    ("Proxy-Authenticate", "z"), ("Upgrade", "x")]
            return r

        def close(self):
            Up.closed = True

    Up.log = []
    monkeypatch.setattr(http.client, "HTTPConnection", Up)
    p = proxy_for(upstream.origin)
    try:
        plain = {k: v for k, v in hops.items() if k not in ("Connection", "Transfer-Encoding")}
        status, _line, headers, body = _ask_raw(p, upstream.origin + "/hello", {**plain, "X-Keep": "1"})
    finally:
        p.stop()
    (host, port, timeout), method, path, _body, sent = Up.log[0]
    assert (host, port, timeout) == ("127.0.0.1", upstream.port, hands.UPSTREAM_TIMEOUT_S) and hands.UPSTREAM_TIMEOUT_S == 45
    assert method == "GET" and path == "/hello"
    lowered = {k.lower() for k in sent}
    assert "x-keep" in lowered and not (lowered & hands._GuardProxy.HOP)
    assert sent["Host"] == f"127.0.0.1:{upstream.port}" and "host" not in {k for k in sent if k != "Host"}
    assert status == 200 and body == b"data"
    names = [k.lower() for k, _v in headers]
    assert names.count("set-cookie") == 2 and sorted(hdr(headers, "set-cookie")) == ["a=1", "b=2"]
    assert hdr(headers, "x-up") == ["y"] and hdr(headers, "content-length") == ["4"]
    for dropped in ("keep-alive", "upgrade", "proxy-authenticate", "transfer-encoding"):
        assert dropped not in names
    assert Up.closed is True


def _ask_raw(proxy, url, headers):
    sock = socket.create_connection(("127.0.0.1", proxy.port), timeout=10)
    try:
        head = f"GET {url} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items()) + "\r\n"
        sock.sendall(head.encode())
        buf = b""
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf += chunk
    finally:
        sock.close()
    raw_head, _, body = buf.partition(b"\r\n\r\n")
    lines = raw_head.decode().split("\r\n")
    status = int(lines[0].split()[1])
    return status, lines[0], [tuple(x.split(": ", 1)) for x in lines[1:]], body


def _fake_upstream(monkeypatch, status=200, reason="OK", body=b"", headers=(), boom=None):
    log = []

    class Up:
        def __init__(self, host, port, timeout=None):
            log.append(("conn", host, port, timeout))

        def request(self, method, path, body_, headers_):
            log.append(("request", method, path, body_, dict(headers_)))
            if boom == "request":
                raise ConnectionRefusedError("down")

        def getresponse(self):
            if boom == "response":
                raise TimeoutError("slow")
            return types.SimpleNamespace(status=status, reason=reason, read=lambda: body, getheaders=lambda: list(headers))

        def close(self):
            log.append(("close",))

    monkeypatch.setattr(http.client, "HTTPConnection", Up)
    return log


def test_the_proxy_asks_upstream_for_the_path_and_the_default_port(monkeypatch):
    log = _fake_upstream(monkeypatch)
    p = proxy_for("http://127.0.0.1:80", "http://127.0.0.1:81")
    try:
        ask(p, "GET", "http://127.0.0.1")
        ask(p, "GET", "http://127.0.0.1/a/b?q=1&r=2")
        ask(p, "GET", "http://127.0.0.1:81?only=query")
        ask(p, "GET", "http://127.0.0.1:81/x?")
    finally:
        p.stop()
    reqs = [e for e in log if e[0] == "request"]
    conns = [e for e in log if e[0] == "conn"]
    assert [r[2] for r in reqs] == ["/", "/a/b?q=1&r=2", "/?only=query", "/x"]
    assert [(c[1], c[2], c[3]) for c in conns] == [("127.0.0.1", 80, 45), ("127.0.0.1", 80, 45), ("127.0.0.1", 81, 45),
                                                   ("127.0.0.1", 81, 45)]
    assert [r[4]["Host"] for r in reqs] == ["127.0.0.1", "127.0.0.1", "127.0.0.1:81", "127.0.0.1:81"]


def test_the_proxy_reads_a_body_only_when_a_length_is_given(monkeypatch):
    log = _fake_upstream(monkeypatch)
    p = proxy_for("http://127.0.0.1:80")
    try:
        ask(p, "POST", "http://127.0.0.1/a", {}, b"")
        ask(p, "POST", "http://127.0.0.1/a", {}, b"12345")
        ask(p, "GET", "http://127.0.0.1/a")
    finally:
        p.stop()
    bodies = [e[3] for e in log if e[0] == "request"]
    assert bodies == [None, b"12345", None]


def test_the_proxy_sends_the_upstream_reason_and_each_header_once(monkeypatch):
    _fake_upstream(monkeypatch, status=202, reason="Taken", body=b"xyz", headers=[("X-A", "1"), ("X-A", "2"), ("Content-Length", "77")])
    p = proxy_for("http://127.0.0.1:80")
    try:
        status, reason, headers, body = ask(p, "GET", "http://127.0.0.1/a")
    finally:
        p.stop()
    assert (status, reason, body) == (202, "Taken", b"xyz")
    assert hdr(headers, "X-A") == ["1", "2"] and hdr(headers, "Content-Length") == ["3"]


# ---------------------------------------------------------------- the proxy refuses the rest


def test_the_proxy_refuses_an_origin_nobody_named_with_403_and_does_not_send(proxy, upstream):
    other = kit.Srv({("GET", "/x"): (200, {}, "reached")})
    try:
        status, reason, headers, body = ask(proxy, "GET", other.origin + "/x")
        assert (status, reason, body) == (403, "Forbidden", b"") and hdr(headers, "Content-Length") == ["0"]
        assert other.seen == []
        for bad in (f"http://localhost:{upstream.port}/hello", f"http://127.0.0.1:{upstream.port}@evil.test/"):
            assert ask(proxy, "GET", bad)[0] == 403
        assert upstream.seen == []
    finally:
        other.close()


def test_the_proxy_refuses_https_a_bare_path_and_an_upper_case_scheme(proxy, upstream):
    assert ask(proxy, "GET", f"https://127.0.0.1:{upstream.port}/hello")[0] == 403
    assert ask(proxy, "GET", "/hello")[0] == 403
    assert ask(proxy, "GET", f"HTTP://127.0.0.1:{upstream.port}/hello")[0] == 403
    assert ask(proxy, "GET", f"ftp://127.0.0.1:{upstream.port}/hello")[0] == 403
    assert upstream.seen == []


def test_the_proxy_never_tunnels(proxy, upstream):
    status, _reason, headers, body = ask(proxy, "CONNECT", f"127.0.0.1:{upstream.port}")
    assert status == 403 and body == b"" and hdr(headers, "Content-Length") == ["0"]
    assert upstream.seen == []


def test_the_proxy_refuses_two_content_lengths_with_400(proxy, upstream):
    url = upstream.origin + "/post"
    raw = (f"POST {url} HTTP/1.1\r\nHost: a\r\nContent-Length: 3\r\nContent-Length: 3\r\n\r\nabc").encode()
    status, _line, headers, body = _raw(proxy, raw)
    assert status == 400 and hdr(headers, "Content-Length") == ["0"] and body == b""
    assert upstream.seen == []
    one = f"POST {url} HTTP/1.1\r\nHost: a\r\nContent-Length: 3\r\n\r\nabc".encode()
    assert _raw(proxy, one)[0] == 201
    assert upstream.seen[0][3] == b"abc"


def test_a_foreign_origin_with_two_lengths_is_a_403_first(proxy, upstream):
    raw = b"POST http://127.0.0.1:1/x HTTP/1.1\r\nHost: a\r\nContent-Length: 1\r\nContent-Length: 1\r\n\r\nx"
    assert _raw(proxy, raw)[0] == 403


def _raw(proxy, data):
    sock = socket.create_connection(("127.0.0.1", proxy.port), timeout=10)
    try:
        sock.sendall(data)
        buf = b""
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf += chunk
    finally:
        sock.close()
    raw_head, _, body = buf.partition(b"\r\n\r\n")
    lines = raw_head.decode().split("\r\n")
    return int(lines[0].split()[1]), lines[0], [tuple(x.split(": ", 1)) for x in lines[1:]], body


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_an_upstream_that_is_down_is_a_504_the_browser_can_tell_from_a_refusal():
    port = _free_port()
    p = proxy_for(f"http://127.0.0.1:{port}")
    try:
        status, _reason, headers, body = ask(p, "POST", f"http://127.0.0.1:{port}/x", {}, b"data")
    finally:
        p.stop()
    assert status == 504 and body == b""
    assert hdr(headers, hands.GUARD_HEADER) == ["upstream-error"] and hdr(headers, "Content-Length") == ["0"]
    assert hands.GUARD_HEADER == "X-Tanishi-Guard"


def test_any_upstream_failure_is_a_504(monkeypatch):
    for boom in ("request", "response"):
        _fake_upstream(monkeypatch, boom=boom)
        p = proxy_for("http://127.0.0.1:80")
        try:
            status, _r, headers, _b = ask(p, "GET", "http://127.0.0.1/x")
        finally:
            p.stop()
        assert status == 504 and hdr(headers, hands.GUARD_HEADER) == ["upstream-error"]


def test_a_broken_length_is_a_504_and_nothing_is_sent(monkeypatch):
    log = _fake_upstream(monkeypatch)
    p = proxy_for("http://127.0.0.1:80")
    try:
        status = _raw(p, b"POST http://127.0.0.1/x HTTP/1.1\r\nHost: a\r\nContent-Length: abc\r\n\r\n")[0]
    finally:
        p.stop()
    assert status == 504 and [e for e in log if e[0] == "request"] == []


def test_the_proxy_asks_the_warden_about_the_origin_each_time(upstream, monkeypatch):
    asked = []
    verdict = {"d": "allow"}

    def check(tool, args, actor=None):
        asked.append((tool, args, actor))
        return types.SimpleNamespace(decision=verdict["d"])

    monkeypatch.setattr(registry_mod, "guard_on", lambda: True)
    monkeypatch.setattr(registry_mod, "guard_check", check)
    p = proxy_for(upstream.origin, warden=True)
    try:
        assert ask(p, "GET", upstream.origin + "/hello")[0] == 200
        verdict["d"] = "deny"
        assert ask(p, "GET", upstream.origin + "/hello")[0] == 403
        verdict["d"] = "allow"
        assert ask(p, "GET", upstream.origin + "/hello")[0] == 200
    finally:
        p.stop()
    assert len(asked) == 3
    assert asked[0] == ("http_get", {"url": f"http://127.0.0.1:{upstream.port}/"}, "tanishi")
    assert len(upstream.seen) == 2


def test_stop_ends_the_proxy_and_is_safe_twice(upstream):
    p = proxy_for(upstream.origin)
    assert ask(p, "GET", upstream.origin + "/hello")[0] == 200
    port = p.port
    p.stop()
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=2).close()
    p.stop()


def test_the_proxy_listens_on_loopback_only_on_a_port_of_its_own(upstream):
    a, b = proxy_for(upstream.origin), proxy_for(upstream.origin)
    try:
        assert a.port != b.port and a._srv.server_address[0] == "127.0.0.1" and a._srv.daemon_threads is True
    finally:
        a.stop()
        b.stop()


# ---------------------------------------------------------------- the Warden asked about every origin


def test_wardened_origins_are_in_the_set_and_allowed_by_the_warden(monkeypatch):
    seen = []
    verdict = {"v": "allow"}

    def check(tool, args, actor=None):
        seen.append((tool, args, actor))
        if verdict["v"] == "boom":
            raise RuntimeError("warden unreachable")
        return types.SimpleNamespace(decision=verdict["v"])

    monkeypatch.setattr(registry_mod, "guard_on", lambda: True)
    monkeypatch.setattr(registry_mod, "guard_check", check)
    origins = hands._WardenedOrigins({("http", "127.0.0.1", 9)})
    assert isinstance(origins, frozenset)
    assert ("http", "127.0.0.1", 9) in origins
    assert seen == [("http_get", {"url": "http://127.0.0.1:9/"}, "tanishi")]
    assert ("http", "127.0.0.1", 10) not in origins
    assert len(seen) == 1  # not named by the objective: the Warden is not even asked
    assert ("http", "127.0.0.1", 9) in origins and len(seen) == 2  # nothing is remembered
    verdict["v"] = "deny"
    assert ("http", "127.0.0.1", 9) not in origins
    verdict["v"] = "ask"
    assert ("http", "127.0.0.1", 9) not in origins
    verdict["v"] = "boom"
    assert ("http", "127.0.0.1", 9) not in origins  # fail closed
    verdict["v"] = "allow"
    assert ("http", "127.0.0.1", 9) in origins
    assert origin_rules.is_allowed("http://127.0.0.1:9/x", origins) is True
    verdict["v"] = "deny"
    assert origin_rules.is_allowed("http://127.0.0.1:9/x", origins) is False


def test_wardened_origins_with_no_guard_are_the_named_origins(monkeypatch):
    monkeypatch.setattr(registry_mod, "guard_on", lambda: False)

    def never(*a, **k):
        raise AssertionError("asked")

    monkeypatch.setattr(registry_mod, "guard_check", never)
    origins = hands._WardenedOrigins({("http", "127.0.0.1", 9)})
    assert ("http", "127.0.0.1", 9) in origins and ("http", "127.0.0.1", 8) not in origins
    assert hands._WardenedOrigins._ask(("https", "a.test", 443)) is True


def test_wardened_origins_ask_builds_the_url_from_the_origin(monkeypatch):
    seen = []
    monkeypatch.setattr(registry_mod, "guard_on", lambda: True)
    monkeypatch.setattr(registry_mod, "guard_check", lambda tool, args, actor=None: seen.append(args["url"]) or
                        types.SimpleNamespace(decision="allow"))
    assert hands._WardenedOrigins._ask(("https", "a.test", 8443)) is True
    assert seen == ["https://a.test:8443/"]


# ---------------------------------------------------------------- the reaper of dead runners' browsers


@pytest.fixture
def profiles(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "home"))
    base = tmp_path / "home" / "browser"
    base.mkdir(parents=True)
    return base


def _profile(base, name, pid=None, text=None):
    d = base / name
    d.mkdir()
    if pid is not None or text is not None:
        (d / hands.RUNNER_PID_FILE).write_text(text if text is not None else f"{pid}\n")
    return d


def _ps(monkeypatch, out, alive=(), killed=None):
    killed = [] if killed is None else killed
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: types.SimpleNamespace(stdout=out))
    monkeypatch.setattr(hands.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr(hands, "_pid_alive", lambda pid: pid in alive)
    return killed


def test_the_reaper_kills_a_dead_runners_browser_and_removes_its_profile(profiles, monkeypatch):
    import signal

    dead = _profile(profiles, "profile-dead", 4001)
    live = _profile(profiles, "profile-live", 4002)
    mine = _profile(profiles, "profile-mine", hands.os.getpid())
    nopid = _profile(profiles, "profile-nopid")
    junk = _profile(profiles, "profile-junk", text="not a pid")
    other = _profile(profiles, "other-dir", 4003)
    out = (f"  111 /x/chromium --user-data-dir={dead}/ --flag\n 222 /x/chromium --user-data-dir={live}\n"
           f" 333 /usr/bin/other\n abc /x/{dead}/weird\n 444\n 555 /x/headless-shell {dead}/renderer\n")
    killed = _ps(monkeypatch, out, alive=(4002,))
    assert hands._reap_browsers_of_dead_runners() == 2
    assert killed == [(111, signal.SIGKILL), (555, signal.SIGKILL)]
    assert not dead.exists()
    assert live.exists() and mine.exists() and nopid.exists() and junk.exists() and other.exists()


def test_the_reaper_does_nothing_when_no_runner_is_dead(profiles, monkeypatch):
    _profile(profiles, "profile-live", 4002)
    _profile(profiles, "profile-mine", hands.os.getpid())
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append(a) or types.SimpleNamespace(stdout=""))
    monkeypatch.setattr(hands, "_pid_alive", lambda pid: True)
    assert hands._reap_browsers_of_dead_runners() == 0
    assert calls == []


def test_the_reaper_keeps_the_profile_of_a_process_it_cannot_list(profiles, monkeypatch):
    dead = _profile(profiles, "profile-dead", 4001)
    monkeypatch.setattr(hands, "_pid_alive", lambda pid: False)

    def boom(*a, **k):
        raise OSError("no ps")

    monkeypatch.setattr(subprocess, "run", boom)
    assert hands._reap_browsers_of_dead_runners() == 0 and dead.exists()

    def timeout(*a, **k):
        raise subprocess.TimeoutExpired("ps", 10)

    monkeypatch.setattr(subprocess, "run", timeout)
    assert hands._reap_browsers_of_dead_runners() == 0 and dead.exists()


def test_the_reaper_asks_ps_for_every_process_with_a_timeout(profiles, monkeypatch):
    _profile(profiles, "profile-dead", 4001)
    seen = []
    monkeypatch.setattr(hands, "_pid_alive", lambda pid: False)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: seen.append((a, k)) or types.SimpleNamespace(stdout=""))
    hands._reap_browsers_of_dead_runners()
    assert seen == [((["ps", "-axo", "pid=,command="],), {"capture_output": True, "text": True, "timeout": 10, "check": False})]


def test_the_reaper_counts_only_what_it_killed_and_survives_a_process_that_is_gone(profiles, monkeypatch):
    dead = _profile(profiles, "profile-dead", 4001)
    monkeypatch.setattr(hands, "_pid_alive", lambda pid: False)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: types.SimpleNamespace(stdout=f"10 {dead}/a\n11 {dead}/b\n"))

    def kill(pid, sig):
        if pid == 10:
            raise ProcessLookupError()

    monkeypatch.setattr(hands.os, "kill", kill)
    assert hands._reap_browsers_of_dead_runners() == 1 and not dead.exists()


def test_the_reaper_without_a_browser_folder_reaps_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "nothing-here"))
    assert hands._reap_browsers_of_dead_runners() == 0


def test_the_reaper_reads_the_pid_even_with_spaces_around_it(profiles, monkeypatch):
    dead = _profile(profiles, "profile-dead", text="  4001 \n")
    _ps(monkeypatch, "")
    hands._reap_browsers_of_dead_runners()
    assert not dead.exists()


def test_the_browser_keep_in_group_script_is_the_one_shipped_with_the_browser_package():
    import os
    from pathlib import Path

    assert hands._KEEP_IN_GROUP == str(Path(hands.__file__).resolve().parents[1] / "browser" / "keep_in_group.js")
    assert os.path.isfile(hands._KEEP_IN_GROUP) and hands._KEEP_IN_GROUP.endswith(os.path.join("tanishi", "browser", "keep_in_group.js"))


def test_the_reaper_reaps_nothing_when_the_browser_folder_cannot_be_listed(monkeypatch):
    import tanishi.browser.session as session_mod

    class Broken:
        def glob(self, pattern):
            raise OSError("no access")

    monkeypatch.setattr(session_mod, "browser_home", lambda: Broken())
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("ps must not run"))
    assert hands._reap_browsers_of_dead_runners() == 0


def test_the_reaper_removes_a_profile_even_when_a_file_in_it_cannot_be_removed(profiles, monkeypatch):
    import shutil

    dead = _profile(profiles, "profile-dead", 4001)
    monkeypatch.setattr(hands, "_pid_alive", lambda pid: False)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: types.SimpleNamespace(stdout=""))
    seen = []
    monkeypatch.setattr(shutil, "rmtree", lambda path, **kw: seen.append((path, kw)))
    hands._reap_browsers_of_dead_runners()
    assert seen == [(dead, {"ignore_errors": True})]


def test_the_proxy_thread_does_not_keep_the_runner_alive(upstream):
    import threading

    p = proxy_for(upstream.origin)
    try:
        [t] = [t for t in threading.enumerate() if t.name == "tanishi-guard-proxy" and t.is_alive()][-1:]
        assert t.daemon is True
    finally:
        p.stop()


def test_a_proxy_that_cannot_even_send_its_504_stays_quiet(upstream, monkeypatch, capsys):
    port = _free_port()
    p = proxy_for(f"http://127.0.0.1:{port}")
    try:
        def fail(self):
            raise RuntimeError("the client is gone")

        monkeypatch.setattr(p._srv.RequestHandlerClass, "_upstream_failed", fail)
        c = RealConn("127.0.0.1", p.port, timeout=10)
        try:
            c.request("GET", f"http://127.0.0.1:{port}/x")
            with pytest.raises(OSError):
                c.getresponse().read()
        finally:
            c.close()
    finally:
        p.stop()
    assert capsys.readouterr().err == ""


def test_stopping_a_proxy_that_is_already_broken_does_not_raise(upstream):
    p = proxy_for(upstream.origin)
    real = p._srv

    class Broken:
        def shutdown(self):
            raise RuntimeError("already down")

        def server_close(self):
            raise RuntimeError("already closed")

    p._srv = Broken()
    try:
        p.stop()
    finally:
        p._srv = real
        p.stop()
