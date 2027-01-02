"""A tiny recorded-mission workload for tests: an HTTP tool server, a workload directory, and a `claude` on PATH."""
from __future__ import annotations

import json
import os
import re
import stat
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).parent


class ToolServer:
    """Serves lookup_record (0.3 s x scale) and submit_deliverable. Keeps a log of every request."""

    def __init__(self, scale: float = 0.05, n_missions: int = 4) -> None:
        self.scale = scale
        self.log: list[dict] = []
        self.data: dict[str, dict] = {}
        self.missions: list[dict] = []
        for i in range(n_missions):
            mid = f"M-{i:04d}x"
            keys = [f"{mid}-k{j}" for j in range(4)]
            vals = {k: 10000 + (i * 7919 + j * 104729) % 80000 for j, k in enumerate(keys)}
            links = {keys[0]: [keys[1], keys[2]], keys[1]: [keys[3]]}
            for k in keys:
                self.data[k] = {"value": vals[k], "next": links.get(k, [])}
            self.missions.append({"id": mid, "start": keys[0], "answer": sum(vals.values()), "keys": keys})
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def _handler(self):
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                t0 = time.time()
                name = self.path.rsplit("/", 1)[-1]
                if name == "lookup_record":
                    time.sleep(0.3 * outer.scale)
                    rec = outer.data.get(body.get("key"))
                    if rec is None:
                        out = {"error": "no such key"}
                    else:
                        lines = [f"VALUE[{body['key']}]={rec['value']}"] + [f"NEXT[{body['key']}]={n}" for n in rec["next"]]
                        out = {"text": "\n".join(lines)}
                else:
                    time.sleep(0.05 * outer.scale)
                    mid = re.search(r"(M-\w+?)-k", json.dumps(body) or "")
                    mid = re.search(r"(M-\w+x)", body.get("text", ""))
                    out = {"text": f"RECEIPT[{mid.group(1) if mid else '?'}]=R-1"}
                outer.log.append({"tool": name, "body": body, "t0": t0, "t1": time.time()})
                data = json.dumps(out).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        return H

    def write_workload(self, directory: Path) -> None:
        base = f"http://127.0.0.1:{self.port}/tool/"
        wl = {"schema": "tanishi.f24.workload/v1", "workload": "f24-test",
              "missions": [{"id": m["id"], "objective": f"Mission {m['id']}. Start key: {m['start']}. Look up every "
                            f"record reachable from it, then submit the sum of their values as ANSWER=<integer>; KEYS=<keys>.",
                            "tools": ["lookup_record", "submit_deliverable"]} for m in self.missions],
              "tools": [{"name": "lookup_record", "description": "Look up one record by key.", "read_only": True,
                         "input_schema": {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]},
                         "url": base + "lookup_record"},
                        {"name": "submit_deliverable", "description": "Deliver the final answer once.", "read_only": False,
                         "input_schema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
                         "url": base + "submit_deliverable"}]}
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "workload.json").write_text(json.dumps(wl), encoding="utf-8")

    def close(self) -> None:
        self.httpd.shutdown()


def install_fake_claude(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    exe = directory / "claude"
    exe.write_text(f"#!/bin/sh\nexec {sys.executable} {HERE / 'fake_claude.py'} \"$@\"\n")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    return exe


def env_for(tmp: Path, bindir: Path, scale: float = 0.0) -> dict:
    """A clean environment for one run. `tmp` is its TMPDIR, so the fake claude's cache and call log live there."""
    home = tmp / "home"
    home.mkdir(parents=True, exist_ok=True)
    (tmp / "fake_claude_scale").write_text(str(scale))
    env = {k: v for k, v in os.environ.items() if k not in ("DB_PATH", "TANISHI_DB_PATH", "ANTHROPIC_API_KEY")}
    env.update(HOME=str(home), TANISHI_HOME=str(home / "th"), TANISHI_CORE_STATE_DB=str(tmp / "cs.db"),
               TMPDIR=str(tmp), TANISHI_GUARD="0", LANG="C.UTF-8", PATH=f"{bindir}:{os.environ['PATH']}")
    return env
