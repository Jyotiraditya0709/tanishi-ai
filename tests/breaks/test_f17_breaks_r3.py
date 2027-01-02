"""F17 breaker, round three: a page that is only complete after client-side rendering, and a kill that must take the
browser down with the runner. Real Chromium (skips without it); world and stand-in Warden are tests/missions/f17_fakes.py,
temp HOME/TANISHI_HOME, no `claude`, no model, no paid API."""
import asyncio
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

import pytest

MISSIONS = str(Path(__file__).resolve().parents[1] / "missions")
if MISSIONS not in sys.path:
    sys.path.insert(0, MISSIONS)

import f17_fakes as fk

from tanishi import capabilities
from tanishi.tools.registry import ToolRegistry

BROWSERS = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or str(Path.home() / "Library/Caches/ms-playwright")
pytestmark = pytest.mark.skipif(not any(Path(BROWSERS).glob("chromium*")), reason="needs Playwright's Chromium")


@pytest.fixture()
def env(monkeypatch):
    from tanishi.guard import client

    base = tempfile.mkdtemp(prefix="bf17r3", dir="/tmp")
    monkeypatch.setenv("HOME", base)
    monkeypatch.setenv("TANISHI_HOME", f"{base}/home")
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", f"{base}/cs.db")
    monkeypatch.setenv("TANISHI_WARDEN_SOCK", f"{base}/w.sock")
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", BROWSERS)
    for name in ("TANISHI_GUARD", "DB_PATH", "TANISHI_DB_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(client, "SOCKET_PATH", f"{base}/w.sock")
    world = fk.World()
    warden = fk.Warden(f"{base}/w.sock", deny_ports=(int(world.partner.rsplit(":", 1)[1]),))
    yield {"base": base, "world": world}
    warden.close()
    world.close()
    shutil.rmtree(base, ignore_errors=True)


def test_browser_read_returns_data_the_page_renders_from_its_own_api(env):
    """/teas has an empty table; a script fetches /data/teas (same origin) and fills it in. The read must contain the
    rendered rows, and the site must have been asked for /data/teas."""
    from tanishi.missions import hands

    world = env["world"]
    reg = ToolRegistry()
    h = hands.Hands([world.site, world.api, world.partner])
    h.register(reg)
    try:
        res = asyncio.run(capabilities.call(reg, "browser_read", {"url": f"{world.site}/teas"}))
    finally:
        h.close()
    text = str(getattr(res, "data", None) or getattr(res, "output", None) or res)
    assert "Sencha" in text and "Darjeeling" in text, f"the rendered rows are missing: {text[:400]}"
    assert ("site", "GET", "/data/teas") in world.requests


def _leftovers(profile_marker: str) -> list[str]:
    out = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True, check=False).stdout
    return [ln for ln in out.splitlines() if profile_marker in ln]


def test_a_killed_runner_leaves_no_browser_behind(env):
    """A runner process with a real Chromium open is SIGKILLed by its process group. Nothing it started may survive."""
    base, world = env["base"], env["world"]
    script = Path(base) / "runner.py"
    script.write_text(textwrap.dedent(f"""
        import asyncio, sys
        sys.path.insert(0, {MISSIONS!r})
        from tanishi.missions import hands
        s = hands.ReadingSession([{world.site!r}])
        async def hold():
            await s._ensure()
            await s._page.goto({world.site + "/teas"!r})
            print("READY", flush=True)
            await asyncio.sleep(600)
        asyncio.run(s.run(hold))
    """))
    envv = {**os.environ, "HOME": base, "TANISHI_HOME": f"{base}/home", "TANISHI_GUARD": "off",
            "PYTHONPATH": str(Path(__file__).resolve().parents[2])}
    proc = subprocess.Popen([sys.executable, str(script)], env=envv, stdout=subprocess.PIPE, text=True,
                            start_new_session=True)
    try:
        assert proc.stdout.readline().strip() == "READY"
        assert _leftovers(f"{base}/home"), "no Chromium of this runner is running: the test proves nothing"
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(10)
        alive = _leftovers(f"{base}/home")
        assert not alive, f"a browser outlived the killed runner: {alive[:2]}"
        with pytest.raises(ProcessLookupError):
            os.killpg(proc.pid, 0)  # nothing is left in the runner's process group
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        for ln in _leftovers(f"{base}/home"):
            try:
                os.kill(int(ln.split()[0]), signal.SIGKILL)
            except OSError:
                pass


def _read_with_delay(env, delay_ms: int, cleared: bool = False) -> tuple[str, list]:
    """A page whose rows appear delay_ms after load, from a same-origin API the script calls then."""
    import json as _json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from tanishi.missions import hands

    log: list[str] = []

    class Site(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, body, ctype):
            data = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            log.append(self.path)
            if self.path.startswith("/api"):
                return self._send(_json.dumps([["Sencha", 6.5]]), "application/json")
            extra = "const z=setTimeout(()=>{},4000);clearTimeout(z);" if cleared else ""
            self._send("<html><body><div id=o>Loading...</div><script>" + extra +
                       f"setTimeout(()=>fetch('/api').then(r=>r.json()).then(d=>{{o.textContent='ROW '+d[0][0]}}),{delay_ms})"
                       "</script></body></html>", "text/html")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    site = f"http://127.0.0.1:{srv.server_address[1]}"
    s = hands.ReadingSession([site])
    t0 = time.monotonic()
    try:
        text = asyncio.run(s.run(s.op_text, site + "/"))
    finally:
        s.close()
        srv.shutdown()
        srv.server_close()
    return text, [log, time.monotonic() - t0]


def test_a_page_that_renders_after_a_short_delay_is_read_after_it_rendered(env):
    text, (log, _) = _read_with_delay(env, 1800)
    assert "ROW Sencha" in text, f"read while the page still showed its placeholder: {text!r}"
    assert "/api" in log


def test_a_cleared_timer_does_not_make_the_read_wait_for_the_bound(env):
    text, (_, took) = _read_with_delay(env, 300, cleared=True)
    assert "ROW Sencha" in text
    assert took < 5, f"the read waited {took:.1f}s on a timer the page had cleared"


def test_a_browser_left_by_a_dead_runner_is_reaped_when_the_next_reading_session_starts(env):
    """Belt and braces: a browser of a runner that is gone (its profile names the dead pid) is killed at the next launch."""
    from tanishi.browser.session import browser_home
    from tanishi.missions import hands

    prof = browser_home() / "profile-deadbeef"
    prof.mkdir(parents=True)
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    (prof / hands.RUNNER_PID_FILE).write_text(str(dead.pid))
    stray = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)", f"--user-data-dir={prof}"],
                             start_new_session=True)
    s = hands.ReadingSession([env["world"].site])
    try:
        asyncio.run(s.run(s.op_text, env["world"].site + "/"))
        stray.wait(5)
        assert stray.returncode is not None, "the dead runner's browser is still running"
        assert not prof.exists()
    finally:
        s.close()
        if stray.poll() is None:
            stray.kill()


def test_the_browser_is_in_the_runner_s_process_group(env):
    from tanishi.missions import hands

    s = hands.ReadingSession([env["world"].site])
    found = {}

    async def look():
        await s._ensure()
        out = subprocess.run(["ps", "-axo", "pid=,pgid=,command="], capture_output=True, text=True, check=False).stdout  # noqa: ASYNC221
        found["procs"] = [ln.split(None, 2) for ln in out.splitlines() if f"{s.profile}" in ln and "--type" not in ln]

    try:
        asyncio.run(s.run(look))
    finally:
        s.close()
    assert found["procs"], "no browser process found"
    assert all(int(pg) == os.getpgrp() for _, pg, _ in found["procs"]), f"own process group: {found['procs']}"


def test_no_browser_is_left_open_between_operations(env):
    """An idle Chromium is a dozen processes that die slowly when the runner is killed: none stays open after a read."""
    from tanishi.missions import hands

    s = hands.ReadingSession([env["world"].site])
    try:
        asyncio.run(s.run(s.op_text, env["world"].site + "/"))
        assert not _leftovers(f"{s.profile}"), "a browser is still open after the read"
        assert "Sencha" in asyncio.run(s.run(s.op_text, env["world"].site + "/teas"))  # and the next read launches again
    finally:
        s.close()
