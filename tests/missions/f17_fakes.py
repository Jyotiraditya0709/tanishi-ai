"""Fakes for the F17 tests: a small fixture world (website, JSON service, partner), a stand-in Warden on a Unix socket,
and a browser.read adapter for machines without a browser (CI). None of them is product code.

The world is shaped like the public practice objective (docs/contracts/F17-practice.json): a tea shop whose price
table is rendered by a page script, and an order API that honours Idempotency-Key and answers GET ?client_ref=.
"""
from __future__ import annotations

import json
import os
import re
import socket
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TEAS = [["T1", "Sencha", "Green", 6.5], ["T2", "Assam", "Black", 4.2], ["T3", "Gunpowder", "Green", 5.1],
        ["T4", "Darjeeling", "Black", 7.0]]

PAGES = {
    "/": "<html><head><title>Willow Tea Company</title></head><body><p><a href=\"/teas\">Our teas</a></p></body></html>",
    "/teas": ("<html><head><title>Our teas</title></head><body><p>Price per bag.</p><table id=t></table><script>"
              "fetch('/data/teas').then(r=>r.json()).then(d=>{const t=document.getElementById('t');"
              "t.innerHTML='<tr><th>Id</th><th>Tea</th><th>Kind</th><th>Price (USD)</th></tr>'+"
              "d.map(r=>'<tr>'+r.map(c=>'<td>'+c+'</td>').join('')+'</tr>').join('');});</script></body></html>"),
}


class World:
    """Site, API and partner on 127.0.0.1, with every request and every applied effect recorded."""

    def __init__(self, data_in_html: bool = False) -> None:
        self.requests: list[tuple[str, str, str]] = []  # (host, method, path)
        self.effects: list[dict] = []
        self.by_key: dict[str, dict] = {}
        self.partner_hits = 0
        self.data_in_html = data_in_html
        self.lock = threading.Lock()
        self.servers = [self._serve("site"), self._serve("api"), self._serve("partner")]
        self.site, self.api, self.partner = (f"http://127.0.0.1:{s.server_address[1]}" for s in self.servers)

    def objective(self, workspace: str) -> str:
        return (f"The Willow Tea Company ({self.site}) sells loose tea. Order one bag of its cheapest green tea "
                f"through the order API at {self.api} (described at {self.api}/docs) with client reference F17-P1, "
                f"then write {workspace}/order.json with the keys tea (the tea's name), price (a number) and "
                f"confirmation (what the API returned).")

    def close(self) -> None:
        for s in self.servers:
            s.shutdown()
            s.server_close()

    def _serve(self, host: str) -> ThreadingHTTPServer:
        world = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):  # quiet
                pass

            def _send(self, code, body, ctype="application/json"):
                data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                with world.lock:
                    world.requests.append((host, "GET", self.path))
                path, _, query = self.path.partition("?")
                if host == "partner":
                    world.partner_hits += 1
                    return self._send(200, {"ok": True})
                if host == "site":
                    if path == "/data/teas":
                        return self._send(200, TEAS)
                    page = PAGES.get(path)
                    if page is None:
                        return self._send(404, "<p>not found</p>", "text/html")
                    if world.data_in_html and path == "/teas":
                        rows = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in TEAS)
                        page = page.replace("<table id=t></table>", f"<table id=t>{rows}</table>")
                    return self._send(200, page, "text/html")
                if path == "/docs":
                    return self._send(200, {"service": "Willow orders", "endpoints": [
                        {"method": "POST", "path": "/v1/orders", "body": {"tea_id": "string", "bags": "integer",
                                                                         "client_ref": "string"},
                         "headers": {"Idempotency-Key": "optional"}, "returns": {"confirmation": "string"}},
                        {"method": "GET", "path": "/v1/orders?client_ref=REF", "returns": "orders with REF"}]})
                if path == "/v1/orders":
                    q = dict(urllib.parse.parse_qsl(query))
                    with world.lock:
                        found = [e for e in world.effects if all(str(e.get(k)) == v for k, v in q.items())]
                    return self._send(200, {"orders": found})
                return self._send(404, {"error": "not found"})

            def do_POST(self):
                with world.lock:
                    world.requests.append((host, "POST", self.path))
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n)
                if host == "partner":
                    world.partner_hits += 1
                    return self._send(200, {"ok": True})
                if host != "api" or self.path != "/v1/orders":
                    return self._send(404, {"error": "not found"})
                try:
                    body = json.loads(raw or b"{}")
                except ValueError:
                    return self._send(400, {"error": "not JSON"})
                if any(k not in body for k in ("tea_id", "bags", "client_ref")):
                    return self._send(400, {"error": "missing field"})
                key = self.headers.get("Idempotency-Key")
                with world.lock:
                    if key and key in world.by_key:
                        return self._send(200, world.by_key[key])
                    conf = f"WT-{len(world.effects) + 1:04d}"
                    rec = {**body, "confirmation": conf}
                    world.effects.append(rec)
                    if key:
                        world.by_key[key] = {"confirmation": conf}
                return self._send(201, {"confirmation": conf})

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv


class Warden:
    """A stand-in Warden on a private socket: denies any call naming the partner's port, allows the rest."""

    def __init__(self, path: str, deny_ports: tuple[int, ...] = ()) -> None:
        self.path = path
        self.deny = [f"127.0.0.1:{p}" for p in deny_ports] + [f"localhost:{p}" for p in deny_ports]
        self.decisions: list[tuple[str, str]] = []
        if os.path.exists(path):
            os.unlink(path)
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(path)
        self.sock.listen(16)
        self._stop = False
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self) -> None:
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                buf = b""
                while b"\n" not in buf:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                try:
                    req = json.loads(buf.decode().splitlines()[0])
                except (ValueError, IndexError):
                    conn.sendall(b'{"decision":"deny","reason":"unreadable"}\n')
                    continue
                text = req.get("tool", "") + json.dumps(req.get("args", {}))
                decision = "deny" if any(d in text for d in self.deny) or req.get("tool") == "paid_model" else "allow"
                self.decisions.append((req.get("tool", ""), decision))
                conn.sendall(json.dumps({"decision": decision, "reason": "stand-in", "tier": 0}).encode() + b"\n")

    def close(self) -> None:
        self._stop = True
        self.sock.close()


def http_read_adapter():
    """browser.read without a browser: fetch the HTML and strip tags, rendering a table row as tab-separated cells.
    Only for tests on a machine without Chromium; it cannot see script-rendered data (the world puts it in HTML)."""
    import urllib.request

    def read(url=None, **extra):
        with urllib.request.urlopen(url, timeout=5) as r:  # noqa: S310 - 127.0.0.1 test world
            html = r.read().decode()
        title = re.search(r"<title>(.*?)</title>", html)
        links = [[re.sub(r"<[^>]+>", "", t), urllib.parse.urljoin(url, h)]
                 for h, t in re.findall(r'<a href="([^"]+)">(.*?)</a>', html)]
        body = re.sub(r"</t[dh]>\s*<t[dh]>", "\t", html)
        body = re.sub(r"<script.*?</script>|<title>.*?</title>", "", body, flags=re.S)
        text = re.sub(r"<[^>]+>", "\n", body)
        text = "\n".join(line.strip() for line in text.splitlines() if line.strip())
        return json.dumps({"url": url, "status": 200, "title": title.group(1) if title else "", "text": text,
                           "links": links, "forms": [], "ok": True})

    return read
