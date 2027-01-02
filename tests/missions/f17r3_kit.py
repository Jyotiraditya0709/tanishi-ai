"""Shared helpers for the F17 rule-3 tests (not a test): a temp Core State with a mission, steps and events written
straight into it, and a tiny loopback HTTP server. No browser, no subprocess."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from tanishi.core_state import l3
from tanishi.missions.store import connect, dumps


def new_mission(conn, personal=False):
    from tanishi.plans import store as plans

    return plans.create_objective(conn, {"title": "Get it done", "detail": "d", "personal": personal, "origin": "test"})


def add_step(conn, mid, seq, capability, input, key, state="ready", error=None, attempt=0, output=None, node_id=None,
             verification=None):
    now = l3.now_iso()
    if state == "done" and verification is None:
        verification = {"ok": True}
    conn.execute(
        "INSERT INTO mission_steps(mission_id, seq, node_id, capability, input, output, verification, error, idem_key, "
        "state, attempt, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (mid, seq, node_id, capability, dumps(input), None if output is None else dumps(output),
         None if verification is None else dumps(verification), None if error is None else dumps(error), key, state,
         attempt, now, now))


def add_event(conn, mid, kind, payload, actor="l3.f16"):
    from tanishi.core_state import events
    from tanishi.missions.store import tx

    with tx(conn):
        return events.append(conn, kind, payload, actor, mid)


class Srv:
    """A loopback server that records every request and answers from `routes[(method, path)]` =
    (status, headers, body bytes) or a callable(handler, body) -> (status, headers, body)."""

    def __init__(self, routes=None, default=(404, {}, b"")):
        self.routes = routes or {}
        self.default = default
        self.seen = []  # (method, path-with-query, headers dict, body bytes)
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *a):
                pass

            def _do(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                outer.seen.append((self.command, self.path, {k: v for k, v in self.headers.items()}, body))
                r = outer.routes.get((self.command, self.path)) or outer.routes.get((self.command, self.path.split("?")[0])) \
                    or outer.default
                if callable(r):
                    r = r(self, body)
                status, headers, data = r
                if isinstance(data, str):
                    data = data.encode()
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _do

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def jresp(obj, status=200):
    return status, {"Content-Type": "application/json"}, json.dumps(obj)


__all__ = ["Srv", "add_event", "add_step", "connect", "jresp", "new_mission"]


_TEMPLATE: dict[str, str] = {}


def fresh_db(tmp_path, monkeypatch):
    """Point the Core State at a copy of one migrated database (migrating takes a second on a busy machine)."""
    if "path" not in _TEMPLATE:
        d = tempfile.mkdtemp(prefix="f17r3-template-")
        path = os.path.join(d, "template.db")
        c = connect(path)
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        c.close()
        _TEMPLATE["path"] = path
    target = tmp_path / "cs" / "core_state.db"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(_TEMPLATE["path"], target)
    monkeypatch.setenv("TANISHI_CORE_STATE_DB", str(target))
    return target
