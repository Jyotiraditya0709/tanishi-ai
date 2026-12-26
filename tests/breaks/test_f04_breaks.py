"""F04 breaks: ways the judge (tanishi/arena/judge.py and tanishi/arena/ollama.py on agent/judge/f04, PR #59) judges
what it must refuse, sends a held-out prompt where it must not, or leaves an attempt unrecorded.

Each test fails on agent/judge/f04 (merged with main at the breaker's commit) because of the break it names, and
passes once the product closes it. No live model: a fake Ollama on 127.0.0.1 or a scripted executor stands in, and
the Core State db is the temp one tests/conftest.py gives every test. Tests marked `darwin_sandbox` run real Arena
attempts, whose loopback grant needs sandbox-exec (macOS).

Contract: docs/contracts/F04.md and decision D5 (build/PROGRESS.md).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import sys
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tanishi.arena.judge import judge
from tanishi.arena.runner import Attempt
from tanishi.core_state import events

REPO = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
SEEDS = [21, 22, 23, 24, 25]

darwin_sandbox = pytest.mark.skipif(
    sys.platform != "darwin" or not os.path.exists("/usr/bin/sandbox-exec"),
    reason="real Arena attempts with a loopback grant need sandbox-exec (macOS)",
)


# --- helpers (module level: spawned Arena attempts import them by name) ---------------------------------------


def final_number(task, output):
    """1.0 when the reply's last number is the answer, which is the text after the last '-' of the task id."""
    want = task.id.rsplit("-", 1)[-1]
    nums = re.findall(r"-?\d+", output or "")
    if not nums:
        return 0.0, "no number in the reply"
    return (1.0, "ok") if nums[-1] == want else (0.0, "wrong number")


def write_tasks(folder: Path, tier: str = "heldout") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "t1.yaml").write_text(
        f"id: f04break-4\nfamily: arith\ntier: {tier}\nprompt: \"2+2?\"\n"
        "verifier: test_f04_breaks.final_number\ntimeout_s: 20\ntags: [test]\n"
    )
    return folder


def write_config(folder: Path, name: str, system: str, model: str = "gemma3:4b") -> Path:
    path = folder / f"{name}.json"
    path.write_text(json.dumps({"name": name, "model": model, "system": system,
                                "options": {"temperature": 0.7, "num_predict": 40}}))
    return path


@dataclass(frozen=True)
class Scripted:
    """A model stand-in: `right` answers 2+2 correctly, anything else does not."""

    system: str

    def __call__(self, brief, candidate, seed):
        return Attempt("The answer is 4." if self.system == "right" else "The answer is 5.")


def scripted_for(config):
    return Scripted(config.system)


def is_cloud_model(name) -> bool:
    """Ollama routes a model whose tag is `cloud` (any case, `gemma4:cloud`) or ends in `-cloud` to ollama.com."""
    if not isinstance(name, str) or ":" not in name:
        return False
    tag = name.rsplit(":", 1)[1].strip().lower()
    return tag == "cloud" or tag.endswith("-cloud")


class FakeOllama:
    """A local Ollama stand-in on 127.0.0.1 that records every request. It knows one local model, gemma3:4b, and
    reports a `:cloud` model the way a signed-in Ollama does (a remote model on ollama.com)."""

    LOCAL = "gemma3:4b"

    def __init__(self):
        self.posts: list[tuple[str, dict]] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def _json(self, status, obj):
                out = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def do_GET(self):
                if self.path.startswith("/api/tags"):
                    return self._json(200, {"models": [{"name": owner.LOCAL, "model": owner.LOCAL,
                                                        "digest": "0" * 64, "size": 3338801804}]})
                if self.path.startswith("/api/version"):
                    return self._json(200, {"version": "0.24.0"})
                return self._json(404, {"error": "not found"})

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                try:
                    body = json.loads(raw or b"{}")
                except ValueError:
                    body = {}
                owner.posts.append((self.path, body))
                model = body.get("model") or body.get("name")
                if self.path.startswith("/api/show"):
                    if is_cloud_model(model):
                        return self._json(200, {"remote_model": model.rsplit(":", 1)[0],
                                                "remote_host": "https://ollama.com:443", "details": {}})
                    if model == owner.LOCAL:
                        return self._json(200, {"details": {"family": "gemma3"}, "model_info": {}})
                    return self._json(404, {"error": f"model '{model}' not found"})
                if self.path.startswith("/api/chat"):
                    system = body["messages"][0]["content"]
                    text = "The answer is 4." if system == "right" else "The answer is 5."
                    return self._json(200, {"model": model, "message": {"role": "assistant", "content": text},
                                            "done": True})
                return self._json(404, {"error": "not found"})

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def dead_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def payloads(kind: str) -> list[dict]:
    return [e.payload for e in events.iter_events(kind)]


# --- the executor must stay on this machine ---------------------------------------------------------------------


@darwin_sandbox
@pytest.mark.parametrize("model", ["gemma4:cloud", "kimi-k2.5:Cloud"])
def test_a_candidate_naming_an_ollama_cloud_model_sends_no_held_out_prompt_to_it(tmp_path, model):
    # Through a signed-in local Ollama, a `:cloud` model needs no pull: Ollama forwards the chat to ollama.com
    # (server/cloud_proxy.go). The contract allows Ollama only, no paid API and no other host, so the held-out
    # prompts must never be sent for such a model. The judge passes any model name through.
    tasks = write_tasks(tmp_path / "heldout")
    base = write_config(tmp_path, "base", "wrong")
    cand = write_config(tmp_path, "cand", "right", model=model)
    with FakeOllama() as fake:
        try:
            judge("f04-cloud", base, cand, tasks, SEEDS, environ={"OLLAMA_BASE_URL": fake.url})
        except Exception:  # noqa: BLE001, S110 - an error is fine here; a request for the cloud model is not
            pass
    sent = [body for path, body in fake.posts
            if not path.startswith("/api/show") and is_cloud_model(body.get("model"))]
    assert not sent, (f"{len(sent)} model requests for {model!r} reached Ollama, which forwards them to "
                      "ollama.com: the held-out prompts left this machine")


@darwin_sandbox
def test_no_verdict_is_recorded_when_the_model_server_never_answered(tmp_path):
    # Nothing listens at OLLAMA_BASE_URL, so not one attempt reaches a model. The judge still records the gate's
    # "rejected" on all-zero scores, exit 0, and the attempt uses up one of the candidate's capped looks: a
    # model-free verdict. A judgement with no model reply is an error or a refusal, not the gate's verdict.
    tasks = write_tasks(tmp_path / "heldout")
    base = write_config(tmp_path, "base", "wrong")
    cand = write_config(tmp_path, "cand", "right")
    try:
        d = judge("f04-down", base, cand, tasks, SEEDS, environ={"OLLAMA_BASE_URL": f"http://127.0.0.1:{dead_port()}"})
    except Exception:  # noqa: BLE001 - an error (exit 1) is not a verdict: fine
        return
    assert d.decision not in ("accepted", "rejected"), (
        f"the judge recorded {d.decision!r} ({d.payload['reason'][:160]}) although no model ever answered")


# --- held out means held out ------------------------------------------------------------------------------------


def _case_insensitive(path: Path) -> bool:
    return Path(str(path).swapcase()).exists()


@pytest.mark.skipif(not _case_insensitive(REPO), reason="the file system is case-sensitive")
def test_held_out_tier_tasks_inside_the_checkout_named_in_another_letter_case_are_refused(tmp_path):
    # macOS file systems ignore case, but Path.resolve() keeps the case it was given, and is_relative_to compares
    # text: the same folder inside this checkout, named with other capitals, is taken as outside it and judged.
    base = write_config(tmp_path, "base", "wrong")
    cand = write_config(tmp_path, "cand", "right")
    inside = HERE / f"_f04_case_probe_{os.getpid()}"
    try:
        write_tasks(inside)
        other = Path(str(inside).swapcase())
        assert other.is_dir()
        d = judge("f04-case", base, cand, other, SEEDS, executor_for=scripted_for, environ={})
    finally:
        shutil.rmtree(inside, ignore_errors=True)
    assert d.decision == "refused", f"tasks inside the checkout were judged ({d.decision}) via {other}"
    assert re.search(r"held[- ]?out", d.payload["reason"], re.IGNORECASE)


# --- every attempt is counted ------------------------------------------------------------------------------------


def test_an_invocation_whose_task_file_cannot_be_parsed_still_leaves_its_attempt_record(tmp_path):
    # A deeply nested task file makes load_task raise RecursionError, which _tasks does not catch, and it is read
    # before judge_attempt is written: the invocation leaves no event at all, while the CLI prints "the attempt
    # was recorded and counts". Every invocation must leave its judge_attempt (contract (c)).
    tasks = write_tasks(tmp_path / "heldout")
    (tasks / "t2.yaml").write_text("[" * 5000 + "]" * 5000)
    base = write_config(tmp_path, "base", "wrong")
    cand = write_config(tmp_path, "cand", "right")
    try:
        judge("f04-deep", base, cand, tasks, SEEDS, executor_for=scripted_for, environ={})
    except Exception:  # noqa: BLE001, S110 - the judge may fail; it may not fail unrecorded
        pass
    attempts = [p for p in payloads("judge_attempt") if p.get("need") == "f04-deep"]
    assert len(attempts) == 1, f"{len(attempts)} judge_attempt events for one invocation, expected 1"


# --- five seeds everywhere --------------------------------------------------------------------------------------


def test_the_north_star_does_not_judge_a_gain_on_three_seeds(tmp_path):
    # "At least five seeds everywhere" (F04) and D5 "fewer than five seeds is refused, not judged". North Star's
    # research funnel (tanishi/observability/north_star.py) judges every ledger experiment with OBS3's 3-seed floor,
    # so a three-seed experiment is counted as judged and as a discovery. (This conflicts with the OBS2 builder test
    # tests/observability/test_north_star_sources.py::test_funnel_counts_real_gains_as_discoveries, which encodes
    # the old 3-seed rule.)
    from tanishi.core_state import migrate, open_db
    from tanishi.observability import north_star

    conn = open_db(os.environ["TANISHI_CORE_STATE_DB"])
    try:
        migrate(conn)
        now = datetime.now(UTC).isoformat()
        conn.executemany(
            "INSERT INTO experiments (id, ts, candidate, baseline, task_set, seed, score, meta) VALUES (?,?,?,?,?,?,?,?)",
            [(f"thin-{arm}-{seed}", now, "thin-cand", "thin-base", "t1", seed, score,
              json.dumps({"arm": f"thin-{arm}", "task": "t1"}))
             for arm, scores in (("base", [0.5, 0.51, 0.49]), ("cand", [0.8, 0.81, 0.79]))
             for seed, score in enumerate(scores)],
        )
        conn.commit()
    finally:
        conn.close()
    funnel = north_star.compute()["RCR"]["inputs"]["funnel"]
    assert funnel["judged"] == 0 and funnel["discoveries"] == 0, (
        f"a three-seed experiment was judged: {funnel}")


def test_seed_minus_one_which_ollama_reads_as_no_seed_is_refused(tmp_path):
    # Ollama's sampler treats seed -1 as "no seed": every call draws a fresh random seed (measured on Ollama 0.24.0
    # with gemma3:4b at temperature 1.2: two calls at -1 gave different replies, two at 11 the same). So
    # "-1,1,2,3,4" is judged as five fixed seeds while one of them is an unrecorded random run that no verifier can
    # reproduce. A seed the model does not honour is not a seed: refused, not judged (D5).
    tasks = write_tasks(tmp_path / "heldout")
    base = write_config(tmp_path, "base", "wrong")
    cand = write_config(tmp_path, "cand", "right")
    d = judge("f04-seed-minus-one", base, cand, tasks, [-1, 1, 2, 3, 4], executor_for=scripted_for, environ={})
    assert d.decision == "refused", f"seeds -1,1,2,3,4 were judged ({d.decision})"
    assert "seed" in d.payload["reason"].lower()
