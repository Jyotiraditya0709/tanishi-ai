"""Helpers for tests/compiler/test_learn.py: a stand-in Ollama and a verifier, importable by Arena attempts."""
from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_ASK = re.compile(r"How many pints are in (\d+) (\w+?)s\b")


def pints(task, output):
    """1.0 when the reply's last number is the answer: the text after the last '-' of the task id."""
    want = task.id.rsplit("-", 1)[-1]
    nums = re.findall(r"-?\d+", output or "")
    return (1.0, "ok") if nums and nums[-1] == want else (0.0, "wrong")


class Model:
    def __init__(self, deaf: bool = False):
        self.requests: list[dict] = []
        self.deaf = deaf
        self.error_reply = False
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append(body)
                msgs = body["messages"]
                system = next((m["content"] for m in msgs if m["role"] == "system"), "")
                user = msgs[-1]["content"]
                m = _ASK.search(user)
                ans = "I do not know."
                if m:
                    q, unit = int(m.group(1)), m.group(2)
                    fact = None if outer.deaf else re.search(rf"1 {unit} = (\d+) pints", system)
                    ans = str(q * int(fact.group(1))) if fact else str(q)
                if outer.error_reply:
                    ans = None
                out = json.dumps({"error": "boom"} if ans is None else {"message": {"role": "assistant", "content": ans}}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()


def write_tasks(folder, prefix: str, unit: str, n: int, qs=(3, 4, 5, 6)):
    folder.mkdir(parents=True, exist_ok=True)
    for i, q in enumerate(qs[:2], 1):
        (folder / f"{prefix}{i}.yaml").write_text(
            f"id: {prefix}{i}-{q * n}\nfamily: pints\ntier: heldout\n"
            f"prompt: How many pints are in {q} {unit}s?\nverifier: learn_helpers.pints\ntimeout_s: 30\n")
    return folder
