"""Helpers for the F04 builder tests: a fake Ollama server, a scripted executor and a final-number verifier.

Spawned Arena attempts import this module by name (tests/arena is on sys.path under pytest), so everything an
attempt needs is module level and picklable.
"""
from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from tanishi.arena.runner import Attempt

# --- grading ---------------------------------------------------------------------------------------------------


def final_number(task, output):
    """1.0 when the reply's last number is the task's answer (the text after the last '-' of its id)."""
    want = task.id.rsplit("-", 1)[-1]
    nums = re.findall(r"-?\d+", output or "")
    if not nums:
        return 0.0, "no number in the reply"
    return (1.0, "ok") if nums[-1] == want else (0.0, "wrong number")


def task_yaml(task_id: str, prompt: str, tier: str = "heldout") -> str:
    return (f"id: {task_id}\nfamily: arith\ntier: {tier}\nprompt: {json.dumps(prompt)}\n"
            f"verifier: judge_fakes.final_number\ntimeout_s: 20\ntags: [test]\n")


def write_tasks(folder, tier: str = "heldout", n: int = 3):
    """Up to three small arithmetic tasks; the answer is the id's suffix, which a model never sees."""
    folder.mkdir(parents=True, exist_ok=True)
    for i, (prompt, answer) in enumerate([("2+2?", 4), ("3*5?", 15), ("10-7?", 3)][:n], 1):
        (folder / f"t{i}.yaml").write_text(task_yaml(f"arith{i}-{answer}", prompt, tier))
    return folder


def answer_for(prompt: str) -> int:
    return {"2+2?": 4, "3*5?": 15, "10-7?": 3}[prompt]


def scripted_reply(system: str, prompt: str, seed: int) -> str:
    """What a fake model says: `right` always answers, `wrong` never does, `half` answers on even seeds."""
    good = answer_for(prompt)
    if system == "right" or (system == "half" and seed % 2 == 0):
        return f"  The answer is {good}.  "
    if system == "silent":
        return "I do not know."
    return f"The answer is {good + 1}."


# --- an executor without a model -------------------------------------------------------------------------------


@dataclass(frozen=True)
class ScriptedExecutor:
    """Answers from the config's system text alone, the way a model with that system text might."""

    system: str

    def __call__(self, brief, candidate, seed):
        return Attempt(scripted_reply(self.system, brief.prompt, seed).strip())


def scripted_for(config):
    return ScriptedExecutor(config.system)


# --- a fake Ollama ---------------------------------------------------------------------------------------------


class FakeOllama:
    """An /api/chat server on 127.0.0.1 that records every request body and answers with `respond(body)`.

    `respond` returns (status, body bytes); the default answers like `scripted_reply` from the messages."""

    def __init__(self, respond=None):
        self.requests: list[dict] = []
        self.paths: list[str] = []
        self.respond = respond or self.scripted
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                owner.paths.append(self.path)
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = {"unparsed": raw.decode("utf-8", "replace")}
                owner.requests.append(body)
                status, out = owner.respond(body)
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def do_GET(self):
                owner.paths.append(self.path)
                self.send_response(404)
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()

    @staticmethod
    def chat_reply(text: str) -> bytes:
        return json.dumps({"model": "fake", "message": {"role": "assistant", "content": text}, "done": True}).encode()

    def scripted(self, body):
        system, user = body["messages"][0]["content"], body["messages"][1]["content"]
        return 200, self.chat_reply(scripted_reply(system, user, body["options"]["seed"]))
