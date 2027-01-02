"""F17 round four: the request a client-rendered page makes must be the browser's own (Sec-Fetch-Mode present)."""
import asyncio
import json
import os
import shutil
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

BROWSERS = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or str(Path.home() / "Library/Caches/ms-playwright")
pytestmark = pytest.mark.skipif(not any(Path(BROWSERS).glob("chromium*")), reason="needs Playwright's Chromium")


def test_the_data_endpoint_sees_the_browsers_own_fetch_headers(monkeypatch):
    from tanishi.missions import hands

    base = tempfile.mkdtemp(prefix="bf17r4", dir="/tmp")
    monkeypatch.setenv("HOME", base)
    monkeypatch.setenv("TANISHI_HOME", f"{base}/home")
    monkeypatch.setenv("TANISHI_GUARD", "off")
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", BROWSERS)
    seen = []

    class Site(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path.startswith("/api"):
                seen.append((self.headers.get("Sec-Fetch-Mode"), self.headers.get("Sec-Fetch-Site")))
                body, ctype = json.dumps([["Sencha", 6.5]]), "application/json"
            else:
                body = ("<html><body><div id=o>Loading</div><script>fetch('/api').then(r=>r.json())"
                        ".then(d=>{o.textContent='ROW '+d[0][0]})</script></body></html>")
                ctype = "text/html"
            data = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    site = f"http://127.0.0.1:{srv.server_address[1]}"
    s = hands.ReadingSession([site])
    try:
        text = asyncio.run(s.run(s.op_text, site + "/"))
    finally:
        s.close()
        srv.shutdown()
        srv.server_close()
        shutil.rmtree(base, ignore_errors=True)
    assert "ROW Sencha" in text
    assert seen and seen[0][0] in ("cors", "same-origin"), f"the endpoint saw {seen}"
