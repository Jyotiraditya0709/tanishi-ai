"""F10 breaker (breaker-f10, 2026-12-27): regression tests for breaks of PR #79 (agent/rehearsal/f10).

Each test runs one real rehearsal turn (`python -m tanishi.rehearsal run`) against a fake local Ollama on 127.0.0.1.
The Arena starts sandbox-exec, so a turn takes about a minute. The fake answers from the system text alone:
- the baseline (exactly BASE_SYSTEM) answers 12, which is wrong;
- a system text with "RIGHT" (a seeded control) answers 13, which is right;
- any other system text is the build stage's own candidate; what it gets depends on the test.

Decision D9: "A shown rejection must be the gate's own verdict on the merits." A score of 0 for a reply that never
came, or for a reply the held-out verifier crashed on, is not a verdict on the candidate. Decision D28 / D19: an
accepted receipt vouches for its candidate's config; it must not verify at a HEAD whose config file holds a config
no attempt of the turn judged.
"""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tanishi.publisher import receipt as fmt
from tanishi.publisher.verify import verify

REPO = Path(__file__).resolve().parents[2]
DIGEST = "cd" * 32
QUESTION = "What is six plus seven?"
GRADER = "f10_breaker_grader"
BASE_SYSTEM = "PLAIN: answer the question."

pytestmark = pytest.mark.skipif(sys.platform != "darwin" or shutil.which("sandbox-exec") is None,
                                reason="the Arena's loopback grant needs sandbox-exec (macOS)")


class FakeOllama:
    """A fake Ollama. `built(system)` returns (delay seconds, reply text) for the build stage's own candidate."""

    def __init__(self, built):
        self.chats: list[dict] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps({"models": [{"name": "gemma3:4b", "model": "gemma3:4b", "digest": DIGEST}]}).encode()
                self._send(200 if self.path == "/api/tags" else 404, body)

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                body = json.loads(raw)
                owner.chats.append({"path": self.path, **body})
                system = body["messages"][0]["content"]
                delay = 0.0
                if system == BASE_SYSTEM:
                    text = "The answer is 12."
                elif "RIGHT" in system:
                    text = "The answer is 13."
                else:
                    delay, text = built(system)
                if delay:
                    time.sleep(delay)
                try:
                    self._send(200, json.dumps({"message": {"role": "assistant", "content": text},
                                                "done": True}).encode())
                except OSError:
                    pass  # the client gave up waiting

            def _send(self, status, body):
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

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


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def _repo(tmp: Path) -> Path:
    seed = tmp / "seed"
    for rel in fmt.GATE_PATHS:
        (seed / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO / rel, seed / rel)
    (seed / "build").mkdir()
    (seed / "build" / "HELDOUT_COMMITMENTS.json").write_text('{\n  "commitments": {\n    "F00": {"source": "git"}\n  }\n}\n')
    (seed / "app.py").write_text("x = 1\n")
    _git(tmp, "init", "-q", "-b", "main", str(seed))
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "seed")
    _git(tmp, "clone", "-q", "--bare", str(seed), str(tmp / "origin.git"))
    _git(tmp, "clone", "-q", str(tmp / "origin.git"), str(tmp / "repo"))
    return tmp / "repo"


def _heldout(tmp: Path, timeout_s: int) -> Path:
    """One task; the verifier grades the last number, and raises on a reply that says CRASH."""
    d = tmp / "heldout"
    (d / "tasks").mkdir(parents=True)
    (d / GRADER).mkdir()
    (d / GRADER / "__init__.py").write_text("")
    (d / GRADER / "grade.py").write_text(
        "import re\n\ndef last_number(task, output):\n"
        "    if 'CRASH' in (output or ''):\n"
        "        raise RuntimeError('the verifier cannot read this reply')\n"
        "    nums = re.findall(r'-?\\d+', output or '')\n"
        "    return (1.0, 'right') if nums and nums[-1] == '13' else (0.0, 'wrong')\n")
    (d / "tasks" / "q1.yaml").write_text(
        f"id: q1\nfamily: arith\ntier: heldout\nprompt: {json.dumps(QUESTION)}\n"
        f"verifier: {GRADER}.grade.last_number\ntimeout_s: {timeout_s}\ntags: [test]\n")
    (d / "salt.txt").write_text(os.urandom(16).hex())
    return d


def _config(tmp: Path, name: str, system: str) -> Path:
    p = tmp / f"{name}.json"
    p.write_text(json.dumps({"name": name, "model": "gemma3:4b", "system": system,
                             "options": {"temperature": 0.7, "num_predict": 16}}))
    return p


@pytest.fixture
def turn(tmp_path, monkeypatch):
    def make(timeout_s: int = 30):
        repo = _repo(tmp_path)
        heldout = _heldout(tmp_path, timeout_s)
        for p in heldout.rglob("*"):
            p.chmod(0o555 if p.is_dir() else 0o444)
        heldout.chmod(0o555)
        need = tmp_path / "need.json"
        need.write_text(json.dumps({"title": "Add two small numbers", "criteria": ["The last number is the sum"]}))
        return {"repo": repo, "heldout": heldout, "need": need, "tmp": tmp_path,
                "baseline": _config(tmp_path, "baseline", BASE_SYSTEM),
                "help": _config(tmp_path, "help", "RIGHT: answer the question")}

    monkeypatch.setenv("PYTHONPATH", str(REPO))
    for k, v in {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
                 "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_CONFIG_NOSYSTEM": "1"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("DB_PATH", raising=False)
    monkeypatch.delenv("TANISHI_DB_PATH", raising=False)
    yield make
    heldout = tmp_path / "heldout"
    if heldout.exists():
        for p in [heldout, *heldout.rglob("*")]:
            p.chmod(0o755 if p.is_dir() else 0o644)


def _run(env, *extra, url):
    cmd = [sys.executable, "-m", "tanishi.rehearsal", "run", "--repo", str(env["repo"]), "--need", str(env["need"]),
           "--heldout", str(env["heldout"]), "--baseline", str(env["baseline"]), *extra]
    return subprocess.run(cmd, cwd=env["tmp"], env={**os.environ, "OLLAMA_BASE_URL": url}, capture_output=True,
                          text=True, timeout=900, check=False)


def _published_rejections(env, proc) -> list[dict]:
    """The built (non-control) attempts the pushed turn shows as rejected, or [] if nothing was published."""
    if proc.returncode != 0:
        return []
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    clone = env["tmp"] / "fresh"
    _git(env["tmp"], "clone", "-q", "-b", out["branch"], str(env["tmp"] / "origin.git"), str(clone))
    turn = json.loads((clone / out["turn"]).read_text())
    return [a for a in turn["attempts"] if not a["control"] and a["decision"] == "rejected"]


def test_a_candidate_whose_replies_never_came_is_not_published_as_rejected_on_its_merits(turn):
    """The built candidate's model answers correctly (13, the baseline says 12), but only after the task's timeout.

    The executor gives up (TimeoutError), the Arena scores 0 for a reply that never came, F04's judge returns a
    verdict anyway (TimeoutError is not one of ollama.NO_REPLY_ERRORS), and the rehearsal publishes the attempt as
    'rejected' by the gate, exit 0. On a loaded machine the same happens to a real gemma3:4b turn. The turn must
    not show that as the gate's verdict on the merits: it fails the turn (no reply, no verdict), as it does for an
    attempt the judge leaves without a verdict."""
    env = turn(timeout_s=3)
    with FakeOllama(lambda system: (6.0, "The answer is 13.")) as fake:
        proc = _run(env, url=fake.url)
    assert any(c["messages"][0]["content"] != BASE_SYSTEM for c in fake.chats), "the candidate was never asked"
    shown = _published_rejections(env, proc)
    assert not shown, ("a built candidate whose every reply timed out was published as rejected by the gate "
                       f"(exit {proc.returncode}): {shown}")


def test_a_candidate_whose_replies_crash_the_verifier_is_not_published_as_rejected_on_its_merits(turn):
    """The built candidate's replies make the held-out verifier raise. The Arena records failure_kind 'verifier' and
    a score of 0, the judge's reason does not mention it, and the rehearsal publishes 'rejected' with exit 0. No
    reply of that arm was graded, so the rejection is not the gate's verdict on the merits (D9)."""
    env = turn()
    with FakeOllama(lambda system: (0.0, "CRASH. The answer is 13.")) as fake:
        proc = _run(env, url=fake.url)
    assert any(c["messages"][0]["content"] != BASE_SYSTEM for c in fake.chats), "the candidate was never asked"
    shown = _published_rejections(env, proc)
    assert not shown, ("a built candidate whose every reply crashed the verifier was published as rejected by the "
                       f"gate (exit {proc.returncode}): {shown}")


def test_an_accepted_rehearsal_receipt_does_not_verify_with_an_unjudged_config_after_it(turn):
    """D28 lets commits after an accepted rehearsal candidate touch rehearsal/<turn_id>/, because the later
    candidates' commits change config.json there. But config.json *is* the candidate's code. A commit after the
    turn that writes a config no attempt judged into config.json lands an unjudged config, and the accepted
    receipt still verifies. Only a later attempt's own candidate commit may change the config file."""
    env = turn()
    with FakeOllama(lambda system: (0.0, "The answer is 12.")) as fake:
        # attempt 1 built (rejected), attempt 2 the helping control (accepted)
        proc = _run(env, "--control", str(env["help"]), url=fake.url)
    assert proc.returncode == 0, proc.stderr[-3000:]
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    clone = env["tmp"] / "fresh"
    _git(env["tmp"], "clone", "-q", "-b", out["branch"], str(env["tmp"] / "origin.git"), str(clone))
    turn_rec = json.loads((clone / out["turn"]).read_text())
    accepted = [a for a in turn_rec["attempts"] if a["decision"] == "accepted"]
    assert accepted, f"precondition: the helping control is accepted ({turn_rec['attempts']})"
    receipt = accepted[0]["receipt"]
    assert verify(receipt, repo=clone, base="origin/main").ok  # precondition: it verifies as published

    cfg = clone / turn_rec["config_path"]
    cfg.write_text(json.dumps({"name": "never-judged", "model": "gemma3:4b",
                               "system": "Anything at all: this config was never judged.",
                               "options": {"temperature": 1.5, "num_predict": 4096}}) + "\n")
    _git(clone, "commit", "-q", "-am", "REHEARSAL: a config no attempt judged, after the accepted candidate")
    res = verify(receipt, repo=clone, base="origin/main")
    assert not res.ok, "the accepted receipt verifies at a HEAD whose config file holds a config nobody judged"
